"""Build an offline plan and check the actual pack output, including Compose anchors."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml

from .config import Project
from .errors import ConniveError
from .repository import Source, changed_files, commit, git_environment, inspect_source, stage_base

if TYPE_CHECKING:
    from .orchestration.provider import Live

WORKFLOW = ".gitea/workflows/connive.yml"


@dataclass(frozen=True)
class Check:
    name: str
    status: Literal["passed", "skipped", "failed"]
    detail: str


@dataclass(frozen=True)
class Plan:
    project: Project
    source: Source
    rendered: dict
    checks: tuple[Check, ...]

    def record(self) -> dict:
        return {
            "schema_version": 1,
            **asdict(self.project),
            "base_sha": self.source.base_sha,
            "base_tree": self.source.tree_id,
            "shallow_source": self.source.shallow,
            "working_tree_dirty": self.source.dirty,
            "rendered": self.rendered,
            "checks": [asdict(check) for check in self.checks],
            "runtime": {"available": False, "limits_enforced": False, "verification_executed": False},
        }


def invoke_pack(work: Path, request: dict) -> dict:
    """Do not inherit operator credentials, Python paths, Git hooks or skill overrides."""
    try:
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).with_name("_pack.py"))],
            cwd=work,
            env=git_environment(),
            input=json.dumps(request),
            text=True,
            capture_output=True,
            timeout=240,
            check=True,
        )
        return json.loads(run.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        raise ConniveError(
            "pack", "Project pack failed. Check the pinned tree, Git installation and pack files"
        ) from None


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise ConniveError("render", f"Effective settings disagree with the plan ({detail})")


def _check_stack(project: Project, env: dict, stack: dict) -> None:
    services = stack["services"]
    count = project.team.workers
    if project.team.agents:
        container_agents = [a for a in project.team.agents if (a.execution or "container") != "host"]
        _require(
            sum(s.startswith("agent-") for s in services) == len(container_agents),
            "worker count",
        )
        _require(
            sum(s.startswith("mini-router-") for s in services) == len(container_agents),
            "router count",
        )
        for spec in container_agents:
            worker = services[f"agent-{spec.name}"]
            values = worker["environment"]
            _require(values["TEAM_WORKERS"] == str(count), "team size")
            _require(values["AGENT_HARNESS"] == spec.harness, "harness")
            _require(
                not any(key in worker for key in ("networks", "network_mode", "privileged"))
                and not any("docker.sock" in item for item in worker["volumes"]),
                "worker isolation",
            )
            if "ports" in worker:
                _require(
                    project.swarm.ingress_enabled
                    and all(str(p).startswith("127.0.0.1:") for p in worker["ports"]),
                    "loopback preview ingress",
                )
            _require("CONNIVE_MODEL_BASE" not in values, "project model access")
            _require(("HTTPS_PROXY" in values) == (project.network == "allowlist"), "worker network")
    else:
        _require(sum(s.startswith("agent-worker") for s in services) == count, "worker count")
        _require(sum(s.startswith("mini-router-worker") for s in services) == count, "router count")
        for slot in range(1, count + 1):
            worker = services[f"agent-worker{slot}"]
            values = worker["environment"]
            _require(values["TEAM_WORKERS"] == str(count), "team size")
            _require(values["AGENT_HARNESS"] == "${AGENT_HARNESS:-" + project.team.harness + "}", "harness")
            for key in ("LLM_MODEL", "HARNESS_VERSION", "REASONING_EFFORT"):
                _require(values[key] == "${" + key + "-" + env[key] + "}", key)
            _require(
                not any(key in worker for key in ("networks", "network_mode", "privileged"))
                and not any("docker.sock" in item for item in worker["volumes"]),
                "worker isolation",
            )
            if "ports" in worker:
                _require(
                    project.swarm.ingress_enabled
                    and all(str(p).startswith("127.0.0.1:") for p in worker["ports"]),
                    "loopback preview ingress",
                )
            _require("CONNIVE_MODEL_BASE" not in values, "project model access")
            _require(("HTTPS_PROXY" in values) == (project.network == "allowlist"), "worker network")
    _require(("egress-filter" in services) == (project.network == "allowlist"), "egress filter")
    _require(env["CONNIVE_ALLOW_DOMAINS"] == "", "extra allowed domains")
    _require(all(stack["networks"][n]["internal"] is True for n in ("default", "ci")), "internal networks")
    _require("${ACT_RUNNER_DOCKER_SOCKET:?" in services["act-runner"]["volumes"][0], "CI socket")
    bootstrap = services["bootstrap"]["environment"]
    _require(bootstrap["CONNIVE_REQUIRED_CHECKS"] == env["CONNIVE_REQUIRED_CHECKS"], "required checks")
    proxy = services["egress-proxy"]["environment"]
    _require(
        proxy["UPSTREAM_MAX_MODEL_TOKENS"] == str(project.limits.max_model_tokens)
        and "UPSTREAM_RAW_ROUTES" not in proxy,
        "proxy limits and routes",
    )
    if not project.team.agents:
        _require(
            proxy["UPSTREAM_AGENT_HARNESS"] == "${AGENT_HARNESS:-" + project.team.harness + "}",
            "proxy harness",
        )


def _verify_render(work: Path, project: Project, source: Source, result: dict) -> dict:
    env, params, meta = result["environment"], result["params"], result["meta"]
    seed = work / "_seed"
    _require(Path((work / ".seed_git").read_text().strip()) == seed, "seed path")
    _require(
        meta["base_sha"] == meta["team_base"] == source.base_sha and commit(seed, "HEAD^") == source.base_sha,
        "pinned base",
    )
    expected_files = [WORKFLOW]
    if project.swarm.human:
        expected_files.append(".gitea/CODEOWNERS")
    _require(
        sorted(meta["connive_files"]) == sorted(changed_files(seed, source.base_sha, "HEAD")) == sorted(expected_files),
        "internal workflow",
    )
    _require(
        meta["seed"] == "git"
        and meta["history"] == "full"
        and meta["base_branch"] == "main"
        and meta["upstream"] == params["upstream"] == "base.git",
        "local repository import",
    )
    _require(
        env["CONNIVE_DELIVERY"] == "off"
        and params["delivery_enabled"] is False
        and params["sync_before_end"] == 0
        and "scheduled_sync" not in result["hooks"],
        "local delivery",
    )
    _require(params["goal"] == project.goal, "goal")
    _require(
        env["CONNIVE_RUN_NETWORK"]
        == env["CONNIVE_NETWORK"]
        == params["network"]
        == meta["network"]
        == project.network,
        "network",
    )
    _require(params["model_route"] is False and env["CONNIVE_MODEL_ROUTE"] == "0", "project model route")
    _require({"ci_gate", "peer_review", "token_budget"}.issubset(result["hooks"]), "active hooks")
    _require(env["CONNIVE_WORKERS"] == env["WORKERS"] == str(project.team.workers), "workers")
    _require(
        env["CONNIVE_MAX_MODEL_TOKENS"] == str(project.limits.max_model_tokens)
        and params["max_model_tokens"] == project.limits.max_model_tokens,
        "token limit",
    )
    if project.limits.duration != "unbounded":
        _require(round(float(env["HOURS"]) * 3600) == project.limits.duration_seconds, "duration")
    if not project.team.agents:
        _require(
            env["AGENT_HARNESS"] == project.team.harness
            and env["LLM_MODEL"] == project.team.model
            and env["HARNESS_VERSION"] == project.team.harness_version
            and env["REASONING_EFFORT"] == project.team.reasoning_effort,
            "model settings",
        )
    _check_stack(project, env, yaml.safe_load((work / "compose.yaml").read_bytes()))

    workflow = seed / WORKFLOW
    jobs = yaml.safe_load(workflow.read_bytes())["jobs"]
    for job, expected in (("pr", project.verification.tests), ("main", project.verification.main_commands)):
        actual = [step["run"] for step in jobs[job]["steps"][1:]]
        _require(actual == params["acceptance_" + job] == list(expected), f"{job} commands")
    _require(params["acceptance_final"] == list(project.verification.main_commands), "final commands")
    kickoff = (work / "prompts/kickoff.txt").read_text(encoding="utf-8")
    _require(project.goal in kickoff and source.base_sha in kickoff, "kickoff")
    duration_label = (
        "unbounded duration"
        if project.limits.duration == "unbounded"
        else f"{project.limits.duration_seconds} seconds"
    )
    for spec in project.team.roster:
        role = (work / f"prompts/{spec.name}.md").read_text(encoding="utf-8")
        _require(
            all(
                text in role
                for text in (
                    f"connive-{spec.name}",
                    project.goal,
                    "Local delivery only",
                    *project.verification.main_commands,
                    f"USD {project.limits.budget_usd}",
                    duration_label,
                    f"{project.limits.max_model_tokens} model tokens",
                )
            ),
            "worker prompt",
        )
        if project.verification.benchmark:
            _require(
                f"{project.verification.metric} at least {project.verification.target_ratio} times" in role,
                "benchmark target",
            )
    files = [work / "compose.yaml", workflow, *(work / "prompts").rglob("*"), *(work / "shared").rglob("*")]
    digests = {
        str(p.relative_to(work)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(files)
        if p.is_file()
    }
    return {
        "environment": env,
        "skill_params": params,
        "hooks": result["hooks"],
        "model_settings": result["model"],
        "check_contexts": result["checks"],
        "wake_staggers_seconds": result["staggers"],
        "sha256": digests,
    }


def build_plan(project: Project, work: Path, run_id: str, *, simulation: bool = False) -> Plan:
    """Populate a new, private directory. The caller owns its lifetime."""
    socket = os.environ.get("ACT_RUNNER_DOCKER_SOCKET")
    if socket:
        path = Path(socket.removeprefix("unix://")).resolve()
        host_sockets = (
            Path("/var/run/docker.sock"),
            Path("/run/docker.sock"),
            Path.home() / ".docker/run/docker.sock",
        )
        if any(path == host.resolve() for host in host_sockets):
            raise ConniveError(
                "isolation", "ACT_RUNNER_DOCKER_SOCKET must not point to the host Docker socket"
            )
    repo = Path(project.repository)
    source = inspect_source(repo, project.revision)
    stage_base(repo, source, work)
    result = invoke_pack(
        work,
        {"project": asdict(project), "base_sha": source.base_sha, "run_id": run_id, "simulation": simulation},
    )
    team = project.team
    team = replace(
        team,
        model=team.model or result["model"]["model"],
        harness_version=team.harness_version or result["model"]["version"],
    )
    project = replace(project, team=team)
    try:
        rendered = _verify_render(work, project, source, result)
    except (KeyError, IndexError, TypeError, ValueError, yaml.YAMLError):
        raise ConniveError("render", "Invalid project pack or Compose output") from None
    dirty = source.dirty
    checks = (
        Check("configuration", "passed", "Validated local project policy"),
        Check(
            "git",
            "passed",
            "Imported the local commit and available shallow history"
            if source.shallow
            else "Imported the selected local commit in isolation",
        ),
        Check(
            "working_tree",
            "skipped" if dirty is None else "passed",
            "Custom filters present. Only committed files imported"
            if dirty is None
            else "Local changes excluded"
            if dirty
            else "Clean",
        ),
        Check("model", "passed", "Validated model settings and pinned harness version offline"),
        Check("pack", "passed", "Validated skill pack, worker prompts and CI commands"),
        Check("compose", "passed", "Rendered Compose with internal networks and mandatory CI socket"),
        Check(
            "docker",
            "skipped",
            "Docker not on PATH"
            if not shutil.which("docker")
            else "Docker found. Engine, images and dedicated CI daemon untested",
        ),
        Check("inference", "skipped", "No provider, credentials or prices checked. No model calls"),
        Check("runtime", "skipped", "No workers, budget enforcement or verification commands executed"),
    )
    return Plan(project, source, rendered, checks)


def plan_project(project: Project, *, provider: "Live | None" = None) -> Plan:
    with tempfile.TemporaryDirectory(prefix="connive-plan-") as directory:
        work = Path(directory).resolve()
        plan = build_plan(project, work, "plan", simulation=provider is not None)
        if provider:
            original = provider.original(work / "_seed", "HEAD")
            provider.payload("worker1", project.goal, {"original": original})
            plan = replace(
                plan,
                checks=tuple(
                    c
                    if c.name != "inference"
                    else Check(
                        "inference",
                        "skipped",
                        "Profile and source validated. No provider contact or credentials checked",
                    )
                    for c in plan.checks
                ),
            )
        return plan
