"""Launch and recover the supervised, offline two-worker project lifecycle."""

import importlib.util
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from .budget import BudgetHalt
from .config import Project
from .delivery import export_run
from .errors import ConniveError
from .evaluation.evidence import manifest_for
from .evaluation.report import recover_publication
from .evaluation.service import before_team, evaluate_run
from .evaluation.suite import Options, Suite
from .meter import Meter, team_profile
from .orchestration.attempt import Attempt
from .orchestration.dispatch import Dispatch
from .orchestration.images import installed
from .orchestration.provider import Live
from .orchestration.recovery import frozen, reclaim, saved_scenario, scenario_digest
from .orchestration.scenario import Scenario
from .orchestration.stack import GITEA, PYTHON
from .orchestration.swarm import SwarmOptions, SwarmOrchestrator
from .runs import Run, digest, locked, prepare, read_record, write_record
from .supervision import Controls, Intervention, cleanup_required, recovery_state, resumable, supervised

Progress = Callable[[str], None]


def _halt(run: Run, manifest: dict, cause: Intervention | BudgetHalt) -> dict:
    usage = Dispatch(run, manifest).report()
    cause = Controls(run).finish(cause)
    path = run.path / "team.json"
    if os.path.lexists(path):
        team = read_record(path)
        team.update(status=cause.status, usage=usage, failure=cause.check)
        write_record(path, team)
    return {
        "run_id": run.run_id,
        "run_dir": str(run.path),
        "status": cause.status,
        "reason": cause.check,
        "detail": str(cause),
        "usage": usage,
    }


def _load_run_control():
    pkg_dir = Path(__file__).resolve().parent
    runtime_dir = pkg_dir / "_runtime"
    root = runtime_dir if (runtime_dir / "core" / "common" / "run_control.py").is_file() else pkg_dir.parent
    path = root / "core" / "common" / "run_control.py"
    spec = importlib.util.spec_from_file_location("_connive_run_control", path)
    if spec is None or spec.loader is None:
        raise ConniveError("configuration", "Missing core/common/run_control.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_duration_change(raw: str) -> tuple[int | None, bool]:
    text = raw.strip().lower()
    if text == "unbounded":
        return None, True
    text = text.lstrip("+")
    match = re.fullmatch(r"(\d+)\s*([smhd])?", text)
    if not match:
        raise ConniveError("configuration", f"Invalid duration {raw!r}; use e.g. +2h, +30m, 600s, or unbounded")
    amount = int(match.group(1))
    unit = match.group(2) or "s"
    if amount <= 0:
        raise ConniveError("configuration", "Duration extension must be positive")
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return amount * mult, False


def _parse_numeric_change(raw: str, *, integer: bool, label: str) -> tuple[int | float, bool]:
    text = raw.strip()
    additive = text.startswith("+")
    num_text = text[1:] if additive else text
    try:
        value = int(num_text) if integer else float(num_text)
    except ValueError:
        raise ConniveError("configuration", f"Invalid {label}: {raw!r}") from None
    if value <= 0:
        raise ConniveError("configuration", f"{label} must be positive")
    return value, additive


def _control_file_for(directory: Path) -> Path:
    root = directory.resolve()
    if not root.is_dir():
        raise ConniveError("run", f"Run directory does not exist: {root}")
    return root / "control" / "run.json"


def steer(directory: Path, message: str, *, target: str = "all", sender: str = "human") -> dict:
    """Send a live steering directive to an active swarm or team run."""
    text = message.strip()
    if not text:
        raise ConniveError("configuration", "Steering message must not be empty")
    rc = _load_run_control()
    control_path = _control_file_for(directory)
    directive = rc.append_directive(control_path, text, target=target.strip() or "all", sender=sender.strip() or "human")
    return {
        "status": "steered",
        "run_dir": str(directory.resolve()),
        "directive": directive,
    }


def extend(
    directory: Path,
    *,
    duration: str | None = None,
    tokens: str | None = None,
    budget_usd: str | None = None,
    proxy_url: str | None = None,
    internal_auth: str | None = None,
) -> dict:
    """Extend a run's deadline, token ceiling, or USD budget live via control/run.json."""
    if duration is None and tokens is None and budget_usd is None:
        raise ConniveError("configuration", "Specify at least one of --duration, --tokens, or --budget-usd")
    rc = _load_run_control()
    control_path = _control_file_for(directory)
    kwargs: dict = {}
    if duration is not None:
        seconds, unbounded = _parse_duration_change(duration)
        if unbounded:
            kwargs["unbounded"] = True
        else:
            kwargs["extend_seconds"] = seconds
    if tokens is not None:
        val, additive = _parse_numeric_change(tokens, integer=True, label="--tokens")
        kwargs["extend_tokens" if additive else "max_model_tokens"] = int(val)
    if budget_usd is not None:
        val, additive = _parse_numeric_change(budget_usd, integer=False, label="--budget-usd")
        kwargs["extend_budget_usd" if additive else "budget_usd"] = float(val)
    updated = rc.update_control(control_path, **kwargs)

    proxy_notified = False
    if proxy_url and tokens is not None and updated.get("max_model_tokens") is not None:
        req = urllib.request.Request(
            proxy_url.rstrip("/") + "/admin/limits",
            data=json.dumps({"max_model_tokens": int(updated["max_model_tokens"])}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Internal-Auth": internal_auth or "",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                proxy_notified = resp.status == 200
        except (OSError, urllib.error.URLError):
            proxy_notified = False

    return {
        "status": "extended",
        "run_dir": str(directory.resolve()),
        "control": updated,
        "proxy_notified": proxy_notified,
    }


def set_policy(
    directory: Path,
    *,
    auto_replace: bool | None = None,
    allow_retire: bool | None = None,
) -> dict:
    """Toggle auto-replace or allow-retire live on an active run."""
    if auto_replace is None and allow_retire is None:
        raise ConniveError("configuration", "Specify --auto-replace and/or --allow-retire")
    rc = _load_run_control()
    control_path = _control_file_for(directory)
    updated = rc.update_control(
        control_path,
        auto_replace=auto_replace,
        allow_retire=allow_retire,
    )
    return {
        "status": "policy_updated",
        "run_dir": str(directory.resolve()),
        "control": updated,
    }


def rescue(
    directory: Path,
    slot: str,
    *,
    reason: str = "operator rescue",
    instruction: str | None = None,
) -> dict:
    """Interrupt, snapshot, rewind and reload a stuck worker slot under the same agent ID."""
    clean_slot = slot.strip()
    if not clean_slot or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", clean_slot):
        raise ConniveError("configuration", f"Invalid worker slot name: {slot!r}")
    root = directory.resolve()
    if not root.is_dir():
        raise ConniveError("run", f"Run directory does not exist: {root}")
    rc = _load_run_control()
    marker = rc.write_rescue_marker(root / "control", clean_slot, reason=reason, instruction=instruction)
    # Also notify a container acp-bridge socket directory if present.
    acp_dir = root / "acp" / clean_slot
    if acp_dir.is_dir():
        rc._atomic_write_json(
            acp_dir / "rescue.json",
            {
                "slot": clean_slot,
                "reason": reason,
                "instruction": instruction or "",
            },
        )
    return {
        "status": "rescue_requested",
        "run_dir": str(root),
        "slot": clean_slot,
        "marker": str(marker),
    }


def control(directory: Path, action: str) -> dict:
    """Queue an owner command or complete it directly when there is no active runner."""
    root = directory.resolve()
    with locked(directory, busy_ok=True) as owner:
        state = recovery_state(root) if owner else read_record(root / "state.json")
        run, manifest = supervised(root, state)
        if state["status"] == ("paused" if action == "pause" else "stopped"):
            return {"status": state["status"], "run_id": run.run_id, "run_dir": str(root)}
        requested = Controls(run).request(action)
        if not owner:
            return {"status": requested + "_requested", "run_id": run.run_id, "run_dir": str(root)}
        if state["status"] == "running" or cleanup_required(state):
            reclaim(run, manifest, state)
        return _halt(run, manifest, Intervention(requested))


def _evaluation(root: Path, manifest: dict, suite: Path | None, run: Run) -> Options | None:
    policy = team_profile(manifest).get("evaluation")
    if not policy:
        if suite is not None:
            raise ConniveError("configuration", "This run was launched without evaluation")
        return None
    if (policy["source"] == "external") != (suite is not None):
        raise ConniveError("configuration", "Resume with the same --suite selection used at launch")
    options = Options(suite, policy["timeout_seconds"])
    selected = Suite.resolve(root, manifest, options)
    if "suite_sha256" in run.supervision and selected.policy_sha256() != run.supervision["suite_sha256"]:
        raise ConniveError("baseline", "Resume with the original trusted checks")
    if run.baseline_sha256:
        baseline = read_record(root / "baseline.json", run.baseline_sha256)
        if baseline.get("policy") != selected.policy():
            raise ConniveError("baseline", "Resume with the original trusted checks")
    return options


def _execute(
    run: Run, manifest: dict, case: Scenario | Live, evaluation: Options | None, progress: Progress | None
) -> dict:
    root = run.path
    controls = Controls(run)
    run.supervision["attempt"] += 1
    with run.operation("running"):
        try:
            controls.check()
            team = frozen(run, manifest, case)
            if team is None:
                if evaluation:
                    failure = before_team(run, evaluation, progress)
                    if failure:
                        return {"status": "failed", "run_dir": str(root), "evaluation": failure}
                attempt = Attempt(run, case, progress)
                attempt.execute()
                team = dict(attempt.report)
            with controls.serialized():
                controls.check()
                run.team_sha256 = digest(root / "team.json")
                run.record("integrated")
            return {"status": "integrated", "team": team}
        except (Intervention, BudgetHalt) as cause:
            return _halt(run, manifest, cause)


def _finish(root: Path, result: dict, evaluation: Options | None, progress: Progress | None) -> dict:
    if result["status"] != "integrated":
        return result
    delivery = export_run(root)
    if evaluation:
        delivery["evaluation"] = evaluate_run(root, evaluation, progress)
    return {**delivery, "run_dir": str(root), "team": result["team"]}


def resume_team(
    directory: Path,
    *,
    allow_remote: bool = False,
    suite: Path | None = None,
    progress: Progress | None = None,
) -> dict:
    root = directory.resolve()
    with locked(directory):
        recover_publication(root)
        state = recovery_state(root)
        run, manifest = supervised(root, state)
        if not resumable(state):
            if (
                state.get("status") in ("integrated", "frozen", "exporting")
                or state.get("stage") == "exporting"
            ):
                raise ConniveError("recovery", "The team has finished. Use connive export on this run")
            if state.get("status") in ("delivered", "no_changes"):
                raise ConniveError("recovery", "Already exported. Use connive evaluate on this run")
            if cleanup_required(state):
                raise ConniveError("recovery", "Cleanup is incomplete. Use connive stop on this run")
            raise ConniveError("recovery", "This team cannot be resumed. Start a new run")
        reclaim(run, manifest, state)
        if action := Controls(run).pending():
            return _halt(run, manifest, Intervention(action))
        if "live" in manifest:
            case = Live.parse(manifest["live"]["provider"])
            case.authorize(allow_remote)
        else:
            case = saved_scenario(run, manifest["simulation"])
        manifest_for(run)
        evaluation = _evaluation(root, manifest, suite, run)
        result = _execute(run, manifest, case, evaluation, progress)
    return _finish(root, result, evaluation, progress)


def simulate(
    project: Project,
    scenario_path: Path,
    requested: Path,
    *,
    progress: Progress | None = None,
    evaluation: Options | None = None,
    usage: Path | None = None,
) -> dict:
    scenario = Scenario.load(scenario_path, project)
    meter = Meter.load(usage)
    profile = {
        "mode": "scripted",
        "model": "connive-scripted",
        "inference": False,
        "images": {"gitea": GITEA, "python": PYTHON},
        "ci": "offline",
        "actions": False,
        "scenario_sha256": scenario_digest(scenario),
        "supervision": 1,
        "meter": meter.record(),
    }
    if evaluation:
        profile["evaluation"] = {
            "source": "external" if evaluation.suite else "pinned_base",
            "timeout_seconds": evaluation.timeout_seconds,
        }
    prepared = prepare(project, requested, simulation=profile, scenario=asdict(scenario))
    return _launch(prepared, scenario, evaluation, progress)


def live(
    project: Project,
    profile_path: Path,
    requested: Path,
    *,
    evaluation: Options,
    allow_remote: bool = False,
    progress: Progress | None = None,
) -> dict:
    provider = Live.load(profile_path, project)
    provider.authorize(allow_remote)
    project = provider.resolve(project)
    profile = {
        "mode": "live",
        "model": provider.model,
        **provider.plan(),
        "inference": True,
        "meter": provider.meter(),
        "images": installed(),
        "ci": "offline",
        "actions": False,
        "supervision": 1,
        "evaluation": {
            "source": "external" if evaluation.suite else "pinned_base",
            "timeout_seconds": evaluation.timeout_seconds,
        },
    }
    prepared = prepare(project, requested, live=profile)
    return _launch(prepared, provider, evaluation, progress)


def swarm(
    project: Project,
    requested: Path,
    *,
    options: SwarmOptions | None = None,
    evaluation: Options | None = None,
    progress: Progress | None = None,
) -> dict:
    """Prepare and launch a heterogeneous multi-agent swarm (host and/or container harnesses)."""
    prepared = prepare(project, requested)
    root = Path(prepared["run_dir"])
    with locked(root):
        run = Run.resume(root)
        with run.operation("running"):
            orch = SwarmOrchestrator(run, project, options=options, progress=progress)
            team = orch.execute()
            run.team_sha256 = digest(root / "team.json")
            if team.get("status") == "stopped":
                run.record("stopped", phase="operator_stop")
                return {
                    "run_id": run.run_id,
                    "run_dir": str(root),
                    "status": "stopped",
                    "reason": team.get("stop_reason", "operator_stop"),
                    "team": team,
                }
            run.record("integrated")
    return _finish(root, {"status": "integrated", "team": team}, evaluation, progress)


def _launch(
    prepared: dict, scenario: Scenario | Live, evaluation: Options | None, progress: Progress | None
) -> dict:
    root = Path(prepared["run_dir"])
    with locked(root):
        run = Run.resume(root, start_team=True)
        manifest = manifest_for(run)
        result = _execute(run, manifest, scenario, evaluation, progress)
    return _finish(root, result, evaluation, progress)
