"""A disposable, offline Compose profile. No mounted project, published port or Docker socket."""

import hashlib
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

from ..errors import ConniveError
from ..meter import WORKER_NAMES
from ..runs import compose_lease, valid_hex, write_text

# Pin multi-platform indexes. The operator pulls these explicitly, before sharing any code.
GITEA = "gitea/gitea@sha256:4216d612992a25ed5fe6062679ca0be0b224f93c0b6fdba03e6c8f3d623cfb4e"
PYTHON = "python@sha256:90744cff8f32887f075c47d747a173ff333e9e98801667af93c357fa9f5e28ff"
WORKERS = WORKER_NAMES
OWNER = "io.connive.owner"
SOCKET = "/tmp/connive-control"
# Only the controller can reach a service's Unix socket using docker exec.
RELAY = f"""
import shutil, socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.connect({SOCKET!r})
    with sock.makefile("wb") as request:
        shutil.copyfileobj(sys.stdin.buffer, request)
    sock.shutdown(socket.SHUT_WR)
    shutil.copyfileobj(sock.makefile("rb"), sys.stdout.buffer)
"""


def profile() -> dict:
    limits = {
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "pids_limit": 128,
        "mem_limit": str(512 * 1024**2),
        "cpus": 1.0,
        "pull_policy": "never",
        "restart": "no",
        "logging": {"driver": "none"},
    }
    gitea = {
        **limits,
        "image": GITEA,
        "user": "1000:1000",
        "mem_limit": str(1024**3),
        "tmpfs": [
            "/etc/gitea:uid=1000,gid=1000,mode=0700,size=8m",
            "/var/lib/gitea:uid=1000,gid=1000,mode=0700,size=128m",
            # Gitea's generated receive hooks populate branch metadata.
            "/repos:exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=640m",
            "/tmp:uid=1000,gid=1000,mode=0700,size=256m",
        ],
        "environment": {
            "GITEA__security__INSTALL_LOCK": "true",
            "GITEA__security__DISABLE_GIT_HOOKS": "true",
            "GITEA__repository__ROOT": "/repos",
            "GITEA__repository__DEFAULT_BRANCH": "main",
            "GITEA__repository__DISABLE_MIGRATIONS": "true",
            "GITEA__service__DISABLE_REGISTRATION": "true",
            "GITEA__service__REQUIRE_SIGNIN_VIEW": "true",
            "GITEA__server__ROOT_URL": "http://gitea:3000/",
            "GITEA__server__DISABLE_SSH": "true",
            "GITEA__server__OFFLINE_MODE": "true",
            "GITEA__actions__ENABLED": "false",
            "GITEA__picture__DISABLE_GRAVATAR": "true",
            "GITEA__cron.update_checker__ENABLED": "false",
        },
        "healthcheck": {
            "test": ["CMD", "curl", "-fsS", "http://localhost:3000/api/healthz"],
            "interval": "1s",
            "timeout": "2s",
            "retries": 45,
        },
    }
    services = {"gitea": gitea}
    here = Path(__file__).parent
    for name in ("model", *WORKERS, "ci"):
        # Only bundled code appears in Compose. Run inputs travel over stdin.
        program = "ci" if name == "ci" else "actors"
        code = (here / f"{program}.py").read_text(encoding="utf-8")
        code += "\n" + (here / "control.py").read_text(encoding="utf-8")
        services[name] = {
            **limits,
            "image": PYTHON,
            "init": True,
            "user": "65534:65534",
            "tmpfs": ["/tmp:uid=65534,gid=65534,mode=0700,size=256m"],
            "entrypoint": ["python3", "-I", "-B", "-u", "-c", code.replace("$", "$$"), name],
            "healthcheck": {
                "test": ["CMD-SHELL", f"test -S {SOCKET}"],
                "interval": "1s",
                "timeout": "2s",
                "retries": 10,
            },
        }
    services["ci"]["network_mode"] = "none"
    return {"services": services, "networks": {"default": {"internal": True}}}


def docker_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ("HOME", "PATH", "DOCKER_CONFIG") if key in os.environ}


def local_socket() -> str:
    """Resolve the Docker endpoint locally before any daemon request, including setup pulls."""
    if not shutil.which("docker"):
        raise ConniveError("docker", "Install Docker Engine and Docker Compose")
    selected = os.environ.get("DOCKER_HOST")
    if selected and os.environ.get("DOCKER_CONTEXT"):
        raise ConniveError("isolation", "Set only one of DOCKER_HOST and DOCKER_CONTEXT")
    if not selected:
        env = docker_env()
        if os.environ.get("DOCKER_CONTEXT"):
            env["DOCKER_CONTEXT"] = os.environ["DOCKER_CONTEXT"]
        try:
            selected = subprocess.check_output(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                env=env,
                stderr=subprocess.DEVNULL,
                timeout=10,
                text=True,
            ).strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise ConniveError("docker", "Cannot identify a local Docker context") from None
    if not selected.startswith("unix:///") or not Path(selected[7:]).is_socket():
        raise ConniveError("isolation", "Use a local Docker Unix socket for the team")
    return selected


class Stack:
    def __init__(
        self,
        run_id: str,
        directory: Path,
        *,
        ci_only: bool = False,
        owner_root: Path | None = None,
        spec: dict | None = None,
    ):
        self.name = "connive-" + run_id
        self.directory = directory
        self.ci_only = ci_only
        if spec is None:
            spec = profile()
        if ci_only:
            spec = {"services": {"ci": spec["services"]["ci"]}}
        self.profile_sha256 = hashlib.sha256(json.dumps(spec, indent=2).encode()).hexdigest()
        root = owner_root or directory
        self.owner = hashlib.sha256(os.fsencode(root.resolve()) + b"\0" + self.name.encode()).hexdigest()
        for service in spec["services"].values():
            service["labels"] = {OWNER: self.owner}
        if not ci_only:
            spec["networks"]["default"]["labels"] = {OWNER: self.owner}
        self.services = spec["services"]
        self.spec = self.serialize(spec)
        self.host = ""
        self.deadline = time.monotonic() + 180
        self.ids: dict[str, str] = {}
        self.image_ids: dict[str, str] = {}
        self.started = False
        self.env = docker_env()
        self.guard: Callable[[], float] | None = None

    @staticmethod
    def serialize(spec: dict) -> bytes:
        return json.dumps(spec, indent=2).encode()

    def save_spec(self) -> None:
        write_text(self.directory / "simulation.compose.json", self.spec.decode())

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if self.guard:
            left = min(left, self.guard())
        if left <= 0:
            raise ConniveError("deadline", "The run deadline expired")
        return left

    def docker(
        self, *args: str, data: bytes = b"", timeout: float = 60, error: str = "Docker command failed"
    ) -> bytes:
        command = ["docker"]
        if self.host:
            command.extend(["--host", self.host])
        try:
            duration = min(self.remaining(), timeout)
            poll = self.guard and args[:3] == ("exec", "-i", self.ids.get("ci"))
            with (
                subprocess.Popen(
                    [*command, *args],
                    env=self.env,
                    cwd=self.directory,
                    pass_fds=compose_lease() if args[0] == "compose" else (),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                ) as child,
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                try:
                    if poll:
                        # Keep one continuous stdin transfer. Retrying communicate()
                        # after a short timeout can strand a partially sent archive.
                        transfer = pool.submit(child.communicate, data, timeout=duration)
                        while not transfer.done():
                            wait([transfer], timeout=min(0.25, self.remaining()))
                        out, _ = transfer.result()
                    else:
                        out, _ = child.communicate(data, timeout=duration)
                finally:
                    if child.poll() is None:
                        child.kill()
        except subprocess.TimeoutExpired:
            self.remaining()
            raise ConniveError("docker", f"{error} (timeout)") from None
        except OSError:
            raise ConniveError("docker", "Install Docker Engine and the Compose v2 plugin") from None
        if child.returncode:
            # Service errors and Docker diagnostics may include privileged input.
            raise ConniveError("docker", error)
        return out

    def compose(self, *args: str, error: str) -> bytes:
        return self.docker(
            "compose",
            "--env-file",
            os.devnull,
            "-p",
            self.name,
            "-f",
            "-",
            *args,
            data=self.spec,
            error=error,
        )

    def resources(self) -> bool:
        label = f"label=com.docker.compose.project={self.name}"
        return any(
            self.docker(*args, "--filter", label).strip()
            for args in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q"))
        )

    def engine(self) -> str:
        """Bind the job to one local engine before the first Compose mutation."""
        self.host = local_socket()
        identity = self.docker(
            "info", "--format", "{{.ID}}", error="Start a local Linux Docker engine"
        ).strip()
        if not identity or identity == b"<no value>":
            raise ConniveError("docker", "Cannot identify the local Docker engine")
        return hashlib.sha256(identity).hexdigest()

    def reclaim(self, engine: str) -> None:
        """Adopt only the resources of this exact run for reconciliation and teardown."""
        if not valid_hex(engine, 64) or self.engine() != engine:
            raise ConniveError("recovery", "Select the original local Docker engine before recovery")
        label = f"label=com.docker.compose.project={self.name}"
        unsafe = ConniveError("recovery", "Unexpected Compose resources. Refusing to adopt or remove them")
        if self.docker("volume", "ls", "-q", "--filter", label).strip():
            raise unsafe
        networks = self.docker("network", "ls", "-q", "--filter", label).decode().split()
        for network in networks:
            info = json.loads(self.docker("network", "inspect", network))[0]
            if (
                self.ci_only
                or info["Name"] != self.name + "_default"
                or info["Labels"].get(OWNER) != self.owner
                or not info["Internal"]
            ):
                raise unsafe
        services = self.services
        instances = self.docker("ps", "-aq", "--no-trunc", "--filter", label).decode().split()
        seen: set[str] = set()
        for cid in instances:
            info = json.loads(self.docker("inspect", cid))[0]
            labels = info["Config"]["Labels"]
            name = labels.get("com.docker.compose.service")
            if (
                not valid_hex(cid, 64)
                or name not in services
                or name in seen
                or labels.get(OWNER) != self.owner
                or info["Config"]["Image"] != services[name]["image"]
            ):
                raise unsafe
            seen.add(name)
            if info["State"]["Running"]:
                self.ids[name] = cid
                self.verify(name)
        self.started = bool(instances or networks)

    def preflight(self) -> None:
        if not self.host:
            self.host = local_socket()
        info = self.docker(
            "info",
            "--format",
            "{{.OSType}} {{.NCPU}} {{.MemTotal}}",
            error="Start a local Linux Docker engine",
        )
        system, cpus, memory = info.split()
        if system != b"linux" or int(memory) < 2 * 1024**3 or int(cpus) < 2:
            raise ConniveError("docker", "Use a Linux engine with 2 CPUs and 2 GiB")
        for image in (PYTHON,) if self.ci_only else (GITEA, PYTHON):
            self.docker("image", "inspect", image, error=f"Missing local image. Run docker pull {image}")
        config = self.compose("config", "--format", "json", error="Cannot render the team Compose file")
        rendered = json.loads(config)
        if (
            (not self.ci_only and not rendered["networks"]["default"]["internal"])
            or (self.ci_only and set(rendered["services"]) != {"ci"})
            or rendered["services"]["ci"]["network_mode"] != "none"
            or any(
                s.get("volumes") or s.get("ports") or s.get("privileged")
                for s in rendered["services"].values()
            )
        ):
            raise ConniveError("isolation", "Unsafe team Compose configuration")
        if self.resources():
            raise ConniveError("docker", "Refusing to reuse existing Compose resources")
        if not self.ci_only:
            self.save_spec()

    def start(self, *services: str) -> None:
        self.started = True
        self.compose(
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            "--pull",
            "never",
            "--no-build",
            "--wait",
            "--wait-timeout",
            "50",
            *services,
            error="Cannot start isolated " + ", ".join(services),
        )
        for name in services:
            identifier = (
                self.docker(
                    "ps",
                    "-q",
                    "--no-trunc",
                    "--filter",
                    f"label=com.docker.compose.project={self.name}",
                    "--filter",
                    f"label=com.docker.compose.service={name}",
                )
                .decode()
                .strip()
            )
            if len(identifier) != 64:
                raise ConniveError("docker", f"Expected one running {name} container")
            self.ids[name] = identifier
            self.verify(name)

    def verify(self, name: str) -> None:
        instance = json.loads(self.docker("inspect", self.ids[name]))[0]
        host = instance["HostConfig"]
        actual = instance["Config"]
        expected = self.services[name]
        if (
            host["Privileged"]
            or not host["ReadonlyRootfs"]
            or host.get("PortBindings")
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or host["PidsLimit"] != expected["pids_limit"]
            or host["Memory"] != int(expected["mem_limit"])
            or host["NanoCpus"] != int(expected["cpus"] * 10**9)
            or host["LogConfig"]["Type"] != "none"
            or not {"no-new-privileges", "no-new-privileges:true"}.intersection(host["SecurityOpt"] or [])
            or any(m["Type"] != "tmpfs" for m in instance["Mounts"])
            or actual["User"] != expected["user"]
            or actual["Image"] != expected["image"]
            or actual["Labels"].get(OWNER) != self.owner
        ):
            raise ConniveError("isolation", f"Unsafe runtime settings for {name}")
        # A Docker client can inject proxies, including credentials, via config.json.
        for setting in actual["Env"]:
            key, _, value = setting.partition("=")
            if value and key.lower() in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy"):
                raise ConniveError("isolation", "Disable Docker client proxies for the offline simulation")
        if name == "ci":
            internal = host["NetworkMode"] == "none"
        else:
            networks = list(instance["NetworkSettings"]["Networks"])
            internal = (
                networks == [self.name + "_default"]
                and json.loads(self.docker("network", "inspect", networks[0]))[0]["Internal"]
            )
        if not internal:
            raise ConniveError("isolation", f"Unsafe network for {name}")
        if self.image_ids.setdefault(name, instance["Image"]) != instance["Image"]:
            raise ConniveError("isolation", f"The container image changed between {name} invocations")

    def execute(self, service: str, *args: str, data: bytes = b"", timeout: float = 60) -> bytes:
        return self.docker(
            "exec",
            "-i",
            self.ids[service],
            *args,
            data=data,
            timeout=timeout,
            error=f"Internal {service} operation failed",
        )

    def request(self, service: str, request: dict, payload: bytes = b"", *, timeout: float = 900) -> dict:
        raw = self.execute(
            service,
            "python3",
            "-I",
            "-B",
            "-c",
            RELAY,
            data=json.dumps(request).encode() + b"\n" + payload,
            timeout=timeout,
        )
        try:
            result = json.loads(raw)
            if not isinstance(result, dict) or "error" in result:
                raise ValueError
            return result
        except (ValueError, RecursionError):
            raise ConniveError("service", f"Invalid or failed {service} response") from None

    def stop(self, *names: str) -> None:
        self.compose("stop", "-t", "1", *names, error="Could not stop " + ", ".join(names))
        for name in names:
            if json.loads(self.docker("inspect", self.ids[name]))[0]["State"]["Running"]:
                raise ConniveError("docker", f"{name} is still running")

    def cleanup(self) -> None:
        self.guard = None
        if not self.started:
            return
        self.deadline = time.monotonic() + 100
        for _ in range(2):
            try:
                self.compose(
                    "down",
                    "-t",
                    "1",
                    "--volumes",
                    "--remove-orphans",
                    error="Could not remove simulation resources",
                )
                if not self.resources():
                    self.started = False
                    return
            except ConniveError:
                continue
        raise ConniveError("cleanup", "Teardown incomplete. Inspect the run's Compose record")
