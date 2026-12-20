"""Build the live profile from trusted package resources. No provider or project inputs."""

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..errors import ConniveError
from .stack import GITEA, PYTHON, docker_env, local_socket

MATTERMOST = "mattermost/mattermost-team-edition@sha256:eadc42c1fefbe9837aa628ff3005c1ed7f08df6ecc372d2b549b7fc75736cb41"
MYSQL = "mysql@sha256:2eefa37102820b382a2655dd5f0d3c237dc9e7101881cf8606f0552b134676ac"
BOARD_BASE = "python@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parent / "_runtime"
CORE = (RUNTIME if RUNTIME.is_dir() else HERE.parent.parent) / "core"


def sources() -> dict[str, list[Path]]:
    board = CORE / "board-service"
    recipe = HERE / "images/Dockerfile"
    return {
        "board-service": [board / "Dockerfile", board / "requirements.txt", *sorted(board.glob("*.py"))],
        "database": [recipe, *sorted((CORE / "docker/mysql-init").glob("*.sql"))],
        "worker": [recipe, HERE / "actors.py", HERE / "control.py"],
    }


def tags() -> dict[str, str]:
    tags = {}
    for name, paths in sources().items():
        base = {"board-service": BOARD_BASE, "worker": PYTHON, "database": MYSQL}[name]
        h = hashlib.sha256(base.encode())
        for path in paths:
            h.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
        tags[name] = f"connive-live-{name}:" + h.hexdigest()[:24]
    return tags


def command(*args: str, quiet: bool = False) -> bytes:
    try:
        return (
            subprocess.run(
                ["docker", "--host", local_socket(), *args],
                env=docker_env(),
                check=True,
                stdout=subprocess.PIPE if quiet else None,
                stderr=subprocess.DEVNULL if quiet else None,
                timeout=3600,
            ).stdout
            or b""
        )
    except (OSError, subprocess.SubprocessError):
        raise ConniveError("docker", "Live images unavailable. Run connive build with local Docker") from None


def installed() -> dict:
    refs = {"gitea": GITEA, "python": PYTHON, "mattermost": MATTERMOST, **tags()}
    images = json.loads(command("image", "inspect", *refs.values(), quiet=True))
    return {k: {"image": ref, "id": info["Id"]} for (k, ref), info in zip(refs.items(), images, strict=True)}


def build() -> dict:
    for image in (GITEA, PYTHON, MYSQL, MATTERMOST):
        try:
            command("image", "inspect", image, quiet=True)
        except ConniveError:
            platform = ["--platform", "linux/amd64"] if image == MATTERMOST else []
            command("pull", *platform, image)
    images = tags()
    for name, paths in sources().items():
        with tempfile.TemporaryDirectory(prefix="connive-build-") as tmp:
            for source in paths:
                shutil.copyfile(source, Path(tmp) / source.name)
            args = (
                ["--build-arg", "BOARD_BASE=" + BOARD_BASE]
                if name == "board-service"
                else [
                    "--target",
                    name,
                    "--build-arg",
                    "WORKER_BASE=" + PYTHON,
                    "--build-arg",
                    "DATABASE_BASE=" + MYSQL,
                ]
            )
            command("build", "--tag", images[name], *args, tmp)
    return installed()
