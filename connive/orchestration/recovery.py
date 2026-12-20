"""Recover the local job under the same run lock used for launch, export and assessment."""

import hashlib
import json
import os
from dataclasses import asdict

from ..errors import ConniveError
from ..meter import team_profile
from ..repository import changed_files, commit, git, tree_id
from ..runs import Run, read_record, valid_hex, write_record
from ..supervision import TeamClock
from .dispatch import Dispatch
from .live_stack import LiveStack
from .provider import Live
from .scenario import Scenario
from .stack import GITEA, PYTHON, WORKERS, Stack


def scenario_digest(case: Scenario) -> str:
    return hashlib.sha256(json.dumps(asdict(case), sort_keys=True).encode()).hexdigest()


def saved_scenario(run: Run, profile: dict) -> Scenario:
    try:
        raw = read_record(run.path / "scenario.json")
        case = Scenario(**raw)
        if scenario_digest(case) != profile["scenario_sha256"] or profile["images"] != {
            "gitea": GITEA,
            "python": PYTHON,
        }:
            raise ValueError
        return case
    except (TypeError, KeyError, ValueError):
        raise ConniveError("recovery", "The scripted scenario or pinned images changed") from None


def reclaim(run: Run, manifest: dict, state: dict) -> None:
    """No replacement service starts until the previous project is verifiably gone."""
    engine = run.supervision.get("engine_sha256")
    stack = LiveStack(run, manifest) if "live" in manifest else Stack(run.run_id, run.path)
    if engine:
        if team_profile(manifest).get("evaluation"):
            ci = Stack(run.run_id + "-evaluation", run.path, ci_only=True)
            ci.reclaim(engine)
            ci.cleanup()
        stack.reclaim(engine)
    had_resources = stack.started
    try:
        dispatch = Dispatch(run, manifest)
        dispatch.recover(stack)
        usage = dispatch.report()
    finally:
        stack.cleanup()
    cleanup = "verified" if engine else "not_started"
    run.supervision.update(active_workers=0, cleanup=cleanup)
    path = run.path / "team.json"
    if os.path.lexists(path):
        report = read_record(path)
        if report.get("run_id") != run.run_id:
            raise ConniveError("recovery", "Unexpected team record")
        report.update(usage=usage, cleanup=cleanup, active_workers=0)
        write_record(path, report)
    run.record(
        state["status"],
        phase="reconciled",
        removed_resources=had_resources,
        **{k: state[k] for k in ("stage", "check") if k in state},
    )


def frozen(run: Run, manifest: dict, scenario: Scenario | Live) -> dict | None:
    """An interruption between the validated fast-forward and export needs no new workers."""
    seed = manifest["seed_sha"]
    checkout = run.path / "_seed"
    head = run.supervision.get("integration_head")
    if not head and not run.team_head:
        return None
    current = commit(checkout, "HEAD")
    if not run.team_head and current == seed:
        return None
    team = read_record(run.path / "team.json")
    proposal = run.supervision.get("proposal_head")
    pull = team.get("pull_request", {})
    checks = team.get("checks", {})
    usage = Dispatch(run, manifest).report()
    if (
        not valid_hex(head, 40)
        or current != head
        or run.team_head not in (None, head)
        or not valid_hex(proposal, 40)
        or pull.get("head") != proposal
        or pull.get("merge_commit") != head
        or pull.get("review", {}).get("state") != "APPROVED"
        or pull.get("review", {}).get("commit") != proposal
        or team.get("cleanup") != "verified"
        or team.get("active_workers") != 0
        or not checks.get("integrated", {}).get("passed")
        or checks["integrated"]["commit"] != head
        or git(checkout, "rev-list", "--parents", "-1", head).decode().split() != [head, seed, proposal]
        or tree_id(checkout, head) != tree_id(checkout, proposal)
        or changed_files(checkout, seed, head) != [scenario.file]
        or usage["provider_requests" if "live" in manifest else "scripted_requests"]
        != {name: 1 for name in WORKERS}
        or usage["accounting"]["open_reservations"]
    ):
        raise ConniveError("recovery", "The checked merge no longer matches the frozen team")
    if not run.team_head:
        TeamClock(run, manifest["limits"]["duration_seconds"]).remaining()
        run.team_head = head
    team.update(status="integrated", team_head=head, usage=usage)
    team.pop("failure", None)
    write_record(run.path / "team.json", team)
    run.record("running", phase="frozen_recovered")
    return team
