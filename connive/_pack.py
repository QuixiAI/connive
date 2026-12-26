"""Isolated entry point for the inherited pack and stack generator.

Run with -IB, a private cwd and a scrubbed environment. The pack shells out to
Git and loads Python by path. Only bundled code is loaded, never project code.
The public CLI reads the JSON result and validates the files independently.
"""

import json
import os
import subprocess
import sys
from dataclasses import asdict
from functools import partial
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "_runtime"
ROOT = RUNTIME if RUNTIME.is_dir() else HERE.parent
sys.path[:0] = [str(ROOT), str(ROOT / "core/agent")]
from harness_config import VERIFIED_VERSIONS, load_config, mcp_tool_prefixes

from core.common import wake_schedule
from core.tools import gen_compose_prod as compose
from skills import SkillConfig, load_config_file
from skills.library.ci_gate import HEALTH_CHECK, MAIN_CHECK, PR_CHECK, check_state
from skills.library.peer_review import REVIEW_CHECK
from tasks.deepswe.scripts.util import write_binary_patch

PACK = ROOT / "tasks/software_project_example/skill_pack.py"


def _prefix_for_harness(harness: str) -> dict[str, str]:
    if harness in VERIFIED_VERSIONS:
        return mcp_tool_prefixes(harness)
    return {
        "MCP_BOARD": "mcp__connive-swarm__",
        "MCP_GITEA": "mcp__connive-swarm__",
        "MCP_MATTERMOST": "mcp__connive-swarm__",
    }


def prepare(project: dict, base_sha: str, run_id: str, simulation: bool = False) -> dict:
    team, limits, checks = project["team"], project["limits"], project["verification"]
    swarm = project.get("swarm") or {}
    roster = team.get("agents") or []
    harness = team["harness"] if team["harness"] in VERIFIED_VERSIONS else "codex"
    # Never hit a registry to resolve "latest". The bundled defaults are planning
    # inputs, not evidence that the provider or an image is available.
    settings = load_config(
        overrides={
            "harness": harness,
            "version": team["harness_version"] or VERIFIED_VERSIONS[harness],
            "model": team["model"] or ("claude-opus-5.5" if harness == "claude" else None),
            "reasoning_effort": team["reasoning_effort"],
        },
        environ={},
        resolve=False,
    )
    main = checks["tests"] + ([checks["benchmark"]] if checks["benchmark"] else [])
    shared = {
        "network": project["network"],
        "max_model_tokens": limits["max_model_tokens"],
        "model_route": False,
        "allow_domains": [],
    }
    params = dict(
        shared,
        goal=project["goal"],
        project_name="local-project",
        upstream="base.git",
        sync_before_end=0,
        delivery_enabled=False,
        acceptance_pr=checks["tests"],
        acceptance_main=main,
        acceptance_final=main,
        ci_gate_enabled=True,
    )
    if swarm.get("human"):
        params["human"] = swarm["human"]
    if simulation:
        params["review_paths"] = ["**"]
    cfg = load_config_file(PACK, params=params, validate=False)
    setup_duration = limits["duration"] if limits["duration"] != "unbounded" else "24h"
    cfg.setup(
        **shared,
        workers=team["workers"],
        hours=setup_duration,
        harness=harness,
        harness_version=settings.version,
        model=settings.model,
        reasoning_effort=settings.reasoning_effort,
        ci_gate=True,
        import_history=True,
        human=swarm.get("human") or None,
    )
    cfg.prompt(
        "deadline_15m", "Only work on main will be exported locally. Merge ready changes before the deadline."
    )
    cfg.validate()
    work = Path.cwd()
    context = {"task_out": str(work), "run_id": run_id, "delivery_enabled": False}
    (meta,) = cfg.run_lifecycle("prepare", context)
    env = cfg.setup_env() | compose.read_env_file(work / "compose.env")
    if Path(env["CONNIVE_TASK_PROMPTS"]) != work / "prompts":
        raise ValueError("unexpected prompt directory")
    cfg.add_prompt_dir(env["CONNIVE_TASK_PROMPTS"])
    cfg.validate()
    render_workers(cfg, project, base_sha, env)
    env.update(settings.environment())
    env.update(CONNIVE_WORKERS=env["WORKERS"], ORG_NAME="connive", CONNIVE_DELIVERY="off")
    if swarm.get("shared_volumes"):
        env["CONNIVE_EXTRA_MOUNTS"] = ";".join(swarm["shared_volumes"])
    stack = compose.build(
        benchmark="software_project_example",
        settings=settings,
        environ=env,
        require_ci_socket=True,
        roster=roster if roster else None,
        ingress_enabled=bool(swarm.get("ingress_enabled")),
    )
    Path("compose.yaml").write_text(stack, encoding="utf-8")
    env["CONNIVE_TASK_PROMPTS"] = "prompts"
    return {
        "meta": meta,
        "params": {key: cfg.get(key) for key in params},
        "hooks": [h.name for h in cfg.active_hooks()],
        "environment": env,
        "model": asdict(settings),
        "checks": {"main": MAIN_CHECK, "pr": PR_CHECK, "health": HEALTH_CHECK, "review": REVIEW_CHECK},
        "staggers": wake_schedule.staggers(
            wake_schedule.parse(env["CONNIVE_WAKE_SCHEDULE"]), team["workers"]
        ),
    }


def render_workers(cfg: SkillConfig, project: dict, base_sha: str, env: dict) -> None:
    team, limits, checks = project["team"], project["limits"], project["verification"]
    brief = Path("prompts/benchmark_brief.txt").read_text(encoding="utf-8")
    duration_text = (
        "unbounded duration" if limits["duration"] == "unbounded" else f"{limits['duration_seconds']} seconds"
    )
    brief += (
        f"\nPlanned limits: {duration_text}, {limits['max_model_tokens']} "
        f"model tokens and USD {limits['budget_usd']}. Coordination: {team['coordination']}.\n"
    )
    if checks["benchmark"]:
        brief += f"Target: {checks['metric']} at least {checks['target_ratio']} times the baseline.\n"
    Path("prompts/benchmark_brief.txt").write_text(brief, encoding="utf-8")
    cfg.export_prompts("shared")
    ids = {"MM_TEAM_ID": "<pending-team-id>", "TASK_CHANNEL_ID": "<pending-channel-id>"}
    task = cfg.render_prompt(
        "task_brief", dict(ids, TASK="local-project", REPO="main", GOAL=project["goal"], UPSTREAM=base_sha)
    )
    kickoff = cfg.render_prompt("kickoff", {"TASK_BRIEF": task})
    Path("prompts/kickoff.txt").write_text(kickoff, encoding="utf-8")
    base_vars = dict(
        ids,
        GITEA_ORG="connive",
        TEAM_WORKERS=team["workers"],
        SKILL_BRIEFS=cfg.render_briefs(),
        TASK_CHANNEL_NAME=env["CHANNEL_NAME"],
        BENCHMARK_BRIEF=brief,
    )
    roster = team.get("agents") or []
    if roster:
        roles_dir = Path("shared/prompts/roles")
        roles_dir.mkdir(parents=True, exist_ok=True)
        for entry in roster:
            slot = entry["name"]
            slot_harness = entry["harness"]
            role_text = cfg.render_prompt(
                "agents",
                dict(base_vars, AGENT_NAME=f"connive-{slot}", **_prefix_for_harness(slot_harness)),
            )
            if entry.get("role") == "lead":
                role_text = (
                    "## Role: Swarm Lead\n\n"
                    "You are the lead coordinator for this swarm. Plan the work, break the goal into "
                    "clear Gitea issues, coordinate peers on Mattermost and the shared board, synthesize "
                    "progress for the human operator, and keep `main` green.\n\n"
                    + role_text
                )
            elif entry.get("role_prompt"):
                custom_path = Path(entry["role_prompt"])
                if custom_path.is_file():
                    role_text = custom_path.read_text(encoding="utf-8").strip() + "\n\n" + role_text
            Path(f"prompts/{slot}.md").write_text(role_text, encoding="utf-8")
            (roles_dir / f"{slot}.md").write_text(role_text, encoding="utf-8")
    else:
        variables = dict(base_vars, **_prefix_for_harness(team["harness"]))
        for number in range(1, team["workers"] + 1):
            role = cfg.render_prompt("agents", dict(variables, AGENT_NAME=f"connive-worker{number}"))
            Path(f"prompts/worker{number}.md").write_text(role, encoding="utf-8")


def export() -> dict:
    """Run only in new scratch space containing a frozen local main and checked prepare metadata."""
    os.environ["CONNIVE_DELIVERY"] = "off"
    cfg = load_config_file(
        PACK,
        params={"delivery_enabled": False, "sync_before_end": 0, "upstream": "", "network": "offline"},
    )
    (delivery,) = cfg.run_lifecycle(
        "export",
        {
            "task_out": str(Path.cwd()),
            "delivery_enabled": False,
            "gitea_url": Path("base.git").resolve().as_uri(),
            "upstream": "",
            "skip_pr": True,
        },
    )
    if delivery["mode"] != "local":
        raise ValueError("unexpected delivery mode")
    write_binary_patch(
        partial(subprocess.run, check=True),
        ["git", "-C", "_deliver"],
        delivery["base_sha"],
        delivery["head"],
        Path("result.patch"),
        dict(os.environ),
    )
    return {k: delivery[k] for k in ("mode", "base_sha", "team_head", "head", "run_id")}


class GateSnapshot:
    """Run the two merge hooks against one consistent set of Gitea responses.

    The controller obtains the responses and posts the decisions. This process
    has neither a service credential nor access to a Docker client session.
    """

    def __init__(self, cfg: SkillConfig, snapshot: dict):
        self.params = cfg.params
        self.now = snapshot["elapsed"]
        self.state: dict = {}
        self.responses = snapshot["responses"]
        self.result: dict = {"statuses": {}}

    def open_pulls(self) -> list:
        return [self.responses["pull"]]

    def gitea_list(self, path: str, **kwargs) -> list:
        return self.responses[path]

    def gitea(self, method: str, path: str) -> tuple[int, dict]:
        if method != "GET":
            raise ValueError("read-only snapshot")
        return 200, self.responses[path]

    def save_state(self) -> None:
        self.result["main_health"] = self.state["ci_gate"]

    def commit_statuses(self, context: str, wanted: dict) -> None:
        self.result["statuses"][context] = wanted[self.responses["pull"]["head"]["sha"]][0]


def gates(request: dict) -> dict:
    cfg = load_config_file(PACK, params=request["params"])
    snapshot = GateSnapshot(cfg, request)
    head = snapshot.responses["/branches/main"]["commit"]["id"]
    statuses = snapshot.responses[f"/commits/{head}/status"]["statuses"]
    if check_state(statuses, MAIN_CHECK) != "success":
        raise ValueError("Missing passing main suite")
    for hook in cfg.active_hooks():
        if hook.name in ("ci_gate", "peer_review"):
            hook.fn(snapshot)
    return snapshot.result


def evaluate(request: dict) -> dict:
    """Let the hook drive the checks while the controller owns the isolated Docker session."""
    cfg = load_config_file(
        PACK, params={"network": "offline", "model_route": False, "delivery_enabled": False}
    )

    def run_check(argv: list[str]) -> subprocess.CompletedProcess:
        # Never invoke the default bind-mounted Docker command. Only ask for
        # an approved script, then return its actual process status to the hook.
        if argv[3:5] != ["--network", "none"] or argv[-4] != "-lc" or argv[-5] != request["image"]:
            raise ValueError("unexpected evaluation policy")
        print(json.dumps({"check": argv[-1]}), flush=True)
        status = json.loads(sys.stdin.readline())["exit_code"]
        return subprocess.CompletedProcess(argv, status, "", "")

    (report,) = cfg.run_lifecycle(
        "evaluate",
        {
            "task_out": str(Path.cwd()),
            "commands": request["commands"],
            "image": request["image"],
            "acceptance_timeout": request["timeout"],
            "model_route": False,
            "private_dir": "",
            "docker": "docker",
            "runner": run_check,
        },
    )
    return report


if __name__ == "__main__":
    request = json.loads(sys.stdin.readline())
    if request == {"operation": "export"}:
        result = export()
    elif request.get("operation") == "gates":
        result = gates(request)
    elif request.get("operation") == "evaluate":
        result = evaluate(request)
    else:
        result = prepare(**request)
    print(json.dumps(result))
