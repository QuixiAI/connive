"""Launch and recover the supervised, offline two-worker project lifecycle."""

import os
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


def _launch(
    prepared: dict, scenario: Scenario | Live, evaluation: Options | None, progress: Progress | None
) -> dict:
    root = Path(prepared["run_dir"])
    with locked(root):
        run = Run.resume(root, start_team=True)
        manifest = manifest_for(run)
        result = _execute(run, manifest, scenario, evaluation, progress)
    return _finish(root, result, evaluation, progress)
