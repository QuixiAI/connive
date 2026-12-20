"""Project the public fields of a run into a stable terminal and JSON report."""

import math
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from ..config import contains_credential
from ..errors import ConniveError
from ..evaluation.suite import script_path
from ..evaluation.verdict import EXIT_CODES
from ..meter import WORKER_NAMES, team_profile
from ..runs import location_digest, valid_hex
from .records import EVALUATING, EXPORTED, Records, snapshot

# Never forward service output, notes, command arguments from events or arbitrary diagnostics.
_CHECK_NAMES = """
baseline ci claim cleanup configuration deadline docker evidence export filesystem freeze gates git gitea
init interrupted isolation ledger merge operation pack policy prepare prompts pull recovery render replay
provider repository review run runner scenario service simulation suite supervision team worker tokens dollars
prices usage overrun pause stop
"""
CHECKS = frozenset(_CHECK_NAMES.split())
ACCOUNTS = {f"connive-{name}" for name in WORKER_NAMES}


def _time(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError
    return stamp.astimezone(UTC)


def _tag(value: object) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isidentifier()
        or len(value) > 48
        or contains_credential(value)
    ):
        raise ValueError
    return value


def _attempt(record: dict) -> int | None:
    number = record.get("attempt")
    if number is not None and (type(number) is not int or number < 0):
        raise ValueError
    return number


def _check(value: object) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) and value in CHECKS else "unknown"


def _review(records: Records) -> dict:
    """Reconstruct the last private review from controller events, including failed attempts."""
    checks: dict[str, dict] = {}
    pull: dict = {}
    issue = None
    for event in records.history:
        phase = event.get("phase")
        if phase == "services_starting":
            checks.clear()
        elif phase == "issue_claimed":
            if type(event["issue"]) is not int or event["account"] not in ACCOUNTS:
                raise ValueError
            issue = {"number": event["issue"], "assignee": event["account"]}
        elif phase == "checked" and event.get("suite") in ("baseline", "seed", "proposal", "integrated"):
            if not valid_hex(event["commit"], 40, 64) or type(event["passed"]) is not bool:
                raise ValueError
            item = {"commit": event["commit"], "passed": event["passed"]}
            for key in ("checks",) if item["passed"] else ("check", "exit_code"):
                if type(event.get(key)) is not int:
                    raise ValueError
                item[key] = event[key]
            if type(event.get("elapsed_seconds")) in (int, float):
                item["elapsed_seconds"] = event["elapsed_seconds"]
            checks[event["suite"]] = item
        elif phase in ("pull_opened", "pull_restored"):
            if (
                not valid_hex(event["head"], 40, 64)
                or type(event["number"]) is not int
                or event["author"] not in ACCOUNTS
            ):
                raise ValueError
            pull = {
                "number": event["number"],
                "head": event["head"],
                "author": event["author"],
                "merged": False,
            }
        elif phase == "reviewed" and pull and event.get("commit") == pull["head"]:
            if (
                event["state"] not in ("APPROVED", "REQUEST_CHANGES")
                or event["account"] not in ACCOUNTS
                or event["account"] == pull["author"]
            ):
                raise ValueError
            pull.update(review=event["state"], reviewer=event["account"], reviewed_head=event["commit"])
        elif phase == "merged" and pull and valid_hex(event.get("commit"), 40, 64):
            pull.update(merged=True, merge_commit=event["commit"])
    if records.team:
        saved = records.team["pull_request"]
        if (
            checks != records.team["checks"]
            or any(
                pull.get(key) != saved[key] for key in ("number", "author", "head", "merged", "merge_commit")
            )
            or pull.get("review") != saved["review"]["state"]
            or pull.get("reviewer") != saved["review"]["account"]
            or pull.get("reviewed_head") != saved["review"]["commit"]
        ):
            raise ConniveError("evidence", "Internal review history disagrees with team.json")
    return {"issue": issue, "checks": checks, "pull_request": pull or None}


def _team(records: Records, now: datetime) -> dict | None:
    state = records.state
    if not records.manifest or not team_profile(records.manifest):
        return None
    saved = records.team or {}
    members = state.get("workers", saved.get("workers", {}))
    if not isinstance(members, dict) or not members.keys() <= set(WORKER_NAMES):
        raise ValueError
    workers = [name for name in WORKER_NAMES if name in members]
    active = state.get("active_workers", saved.get("active_workers"))
    if active is not None and (type(active) is not int or not 0 <= active <= len(WORKER_NAMES)):
        raise ValueError
    cleanup = state.get("cleanup", saved.get("cleanup"))
    frozen = None
    for event in records.history:
        if event.get("phase") == "main_frozen":
            frozen = _time(event["updated_at"])
        elif event.get("phase") == "cleanup" and "cleanup" not in state:
            cleanup = event.get("result")
    start = state.get("started_at", saved.get("started_at"))
    end = state.get("deadline_at", saved.get("deadline_at"))
    elapsed = remaining = None
    if start and end:
        began, deadline = _time(start), _time(end)
        start, end = began.isoformat(), deadline.isoformat()
        if (
            not records.project
            or (deadline - began).total_seconds() != records.project.limits.duration_seconds
        ):
            raise ValueError
        if (
            not frozen
            and state["status"] in ("running", "paused", "interrupted")
            and state.get("stage") != "exporting"
        ):
            until = now
            remaining = max(0, math.ceil((deadline - now).total_seconds()))
        else:
            until = frozen or _time(saved.get("finished_at", state["updated_at"]))
        elapsed = round(max(0, (until - began).total_seconds()), 3)
    return {
        "workers": workers,
        **(
            {
                "model": records.manifest["live"]["model"],
                "endpoint": records.manifest["live"]["provider"]["endpoint"],
                "collaboration": saved.get("collaboration", {}),
            }
            if "live" in records.manifest
            else {}
        ),
        "active_workers": active,
        "attempt": _attempt(state),
        "started_at": start,
        "deadline_at": end,
        "elapsed_seconds": elapsed,
        "remaining_seconds": remaining,
        "cleanup": _tag(cleanup),
        **_review(records),
    }


def _measurement(data: dict | None) -> dict | None:
    if data is None:
        return None
    tests, benchmark = data["tests"], data.get("benchmark")
    return {
        "passed": sum(row["passed"] is True for row in tests),
        "total": len(tests),
        "failed": [
            {"check": n, "exit_code": int(row["exit_code"])}
            for n, row in enumerate(tests, 1)
            if row["passed"] is False
        ],
        "benchmark": {
            "value": benchmark["value"],
            "samples": [row["value"] if row["passed"] else None for row in benchmark["samples"]],
        }
        if benchmark
        else None,
        "elapsed_seconds": float(data["elapsed_seconds"]),
    }


def _assessment(records: Records) -> dict | None:
    data = records.evaluation
    if not data and not records.baseline:
        return None
    policy = (records.baseline or {}).get("policy", {})
    current = bool(data and records.state.get("phase") == "evaluated" and not records.issues)
    return {
        "verdict": data["verdict"] if current and data else None,
        "previous_verdict": data["verdict"] if data and not current else None,
        "assessment_id": data["assessment_id"] if data else None,
        "source": _tag(policy.get("source")),
        "timeout_seconds": policy.get("timeout_seconds"),
        "baseline": _measurement(records.baseline),
        "candidate": _measurement(data["candidate"]) if current and data else None,
        "comparison": data.get("comparison") if current and data else None,
        "replay_verified": data["replay_verified"] if current and data else None,
    }


def _history(events: list[dict]) -> list[dict]:
    """Keep the setbacks and interventions even when a later attempt succeeds."""
    rows = []
    for event in events:
        status, phase = event["status"], event.get("phase")
        if phase == "reconciled":
            if not event.get("removed_resources"):
                continue
            label = "resources_reclaimed"
        elif phase == "frozen_recovered":
            label = phase
        elif phase == "evaluated" and event.get("verdict") in EXIT_CODES:
            label = event["verdict"]
        elif phase == "evaluation_interrupted":
            label = phase
        elif phase == "checked" and event.get("passed") is False:
            label = "check_failed"
        elif status in ("failed", "interrupted", "stopped", "paused", "budget_exhausted"):
            label = status
        else:
            continue
        rows.append(
            {
                "at": _time(event["updated_at"]).isoformat(),
                "event": label,
                "attempt": _attempt(event),
                "check": _tag(event.get("suite")) if phase == "checked" else _check(event.get("check")),
            }
        )
    return rows


def _outcome(records: Records, assessment: dict | None) -> tuple[str, str]:
    state = records.state
    status, phase = state["status"], state.get("phase")
    if records.issues:
        return "unverified", "Run evidence is incomplete or inconsistent"
    if status in EXPORTED:
        if phase in EVALUATING or phase == "evaluation_interrupted":
            if phase in EVALUATING and records.busy:
                return "evaluating", "Independent evaluation is in progress"
            return "interrupted", "The latest assessment did not finish"
        if status == "no_changes" and not (assessment and assessment["verdict"] == "unverified"):
            return "no_changes", "The delivered tree is identical to the pinned base"
        if assessment and assessment["verdict"]:
            reason = records.decision_reason or "Independent checks could not establish the result"
            return assessment["verdict"], reason
        return "unverified", "Patch replay passed. Independent evaluation has not run"
    if status in ("running", "preparing", "exporting", "frozen") and not records.busy:
        return "interrupted", "The last operation did not finish. No controller holds the run lock"
    if detail := {
        "dollars": "The next reservation would exceed the shared dollar budget",
        "tokens": "The next reservation would exceed the shared token limit",
        "prices": "Missing prices blocked further dispatch",
        "usage": "An unconfirmed request still holds its reservation",
        "overrun": "Recorded usage exceeded its reservation",
        "deadline": "The operation reached its deadline",
        "baseline": "The trusted baseline could not establish a valid starting point",
        "ci": "An internal CI check failed or could not finish",
        "review": "The review blocked integration",
        "cleanup": "The controller could not confirm service cleanup",
    }.get(state.get("check", "")):
        return status, detail
    reason = {
        "prepared": "The private checkout is ready for local commits",
        "integrated": "The team commit is ready for export",
        "budget_exhausted": "The next request would exceed the shared limit",
        "failed": "The run failed before a completed delivery",
        "stopped": "The operator stopped this team permanently",
        "paused": "The operator paused this team",
        "interrupted": "The operation was interrupted",
        "running": "The team job is in progress",
        "team_ready": "The team is prepared",
        "preparing": "Preparing the private repository",
        "exporting": "Exporting and checking the patch",
        "frozen": "The integration commit is frozen",
    }[status]
    return status, reason


def _next(records: Records, outcome: str, team: dict | None) -> str:
    state = records.state
    if records.issues:
        return "Check the original run files before relying on this result"
    simulation = team_profile(records.manifest or {})
    if (
        team
        and not records.delivery
        and simulation.get("location_sha256")
        and simulation["location_sha256"] != location_digest(records.root)
    ):
        return "Use the original run directory and Docker engine for team controls"
    if records.pending:
        if records.busy:
            return "Wait for the controller to finish the operator request"
        return f"Run connive {records.pending} to complete the pending request"
    if records.busy:
        return "Inspect again after the current operation finishes"
    if records.delivery:
        if outcome in ("unverified", "interrupted"):
            if records.project and records.project.network != "offline":
                return "Independent checks require network offline. Start a new offline run to evaluate"
            if _external_checks(records):
                return "Run connive evaluate with --suite pointing to the trusted scripts"
            return "Run connive evaluate with the original trusted checks"
        if outcome == "no_changes":
            return "No patch to apply. Use a new run to try a change"
        if outcome in ("failed", "missed_target"):
            return "Review the independent checks and try a new run before adopting the patch"
        return "Review the changed files and reproduce the patch in a fresh checkout"
    if state.get("check") == "cleanup" or (team and team["cleanup"] == "failed"):
        return "Check the original Docker engine and retry connive stop"
    if state.get("stage") == "preparing" or state["status"] == "preparing":
        return "Start again with a new run directory"
    if outcome == "budget_exhausted":
        return "Review the recorded charges and limits before starting a new run"
    if outcome == "stopped":
        return "Start a new run to try again. Stopped teams cannot resume"
    if (
        state["status"] in ("prepared", "integrated", "frozen", "exporting")
        or state.get("stage") == "exporting"
    ):
        if state["status"] == "prepared":
            return "Commit the change on main in _seed and run connive export"
        return "Inspect any partial output before retrying connive export on the same commit"
    if outcome in ("paused", "interrupted", "team_ready") and team:
        if team["remaining_seconds"] == 0:
            return "The team deadline expired. Use connive stop for cleanup and start a new run"
        if state.get("check") in ("usage", "prices", "overrun"):
            return "Use connive stop to clean up. Start a new run with valid limits and evidence"
        if not simulation.get("supervision"):
            return "Start a new run. This older team has no recovery controls"
        if simulation.get("evaluation", {}).get("source") == "external":
            return "Use connive resume with the original --suite or connive stop to abandon this run"
        return "Use connive resume to continue or connive stop to abandon this run"
    return "Inspect the recorded failure or stop reason before starting a new run"


def _risks(records: Records, outcome: str, team: dict | None) -> list[str]:
    risks = []
    if records.issues:
        risks.append("The saved claims cannot be confirmed. Withhold the patch until the evidence is intact.")
    if not records.delivery:
        risks.append("No completed local delivery is available.")
    elif outcome == "failed":
        risks.append("The candidate failed correctness. Do not adopt this patch.")
    elif outcome == "missed_target":
        risks.append("The candidate passed correctness but fell short of the performance target.")
    elif outcome == "verified":
        if records.project and records.project.verification.benchmark is None:
            risks.append("Only correctness was assessed. There is no measured performance claim.")
        else:
            risks.append("Performance is specific to this workload and host. Remeasure before relying on it.")
    elif outcome != "no_changes":
        risks.append("Tree equality alone cannot establish correctness or performance.")
    if team and team["cleanup"] in ("required", "failed"):
        risks.append("Service cleanup has not been confirmed on the original engine.")
    if outcome == "interrupted" and records.state.get("phase") in EVALUATING:
        risks.append("The evaluator stopped without confirming cleanup. Retry on the original Docker engine.")
    if records.usage and records.usage["accounting"]["open_reservations"]:
        risks.append("The account still has outstanding reservations. The recorded charges are incomplete.")
    if records.manifest and records.manifest.get("working_tree_dirty"):
        risks.append("The source had local edits. Only the pinned commit was imported.")
    return risks


def _policy(records: Records) -> dict:
    return (records.baseline or {}).get("policy") or (
        team_profile(records.manifest or {}).get("evaluation", {})
    )


def _external_checks(records: Records) -> bool:
    if source := _policy(records).get("source"):
        return source == "external"
    return records.state.get("check") == "suite" or bool(
        records.project and any(script_path(c) is None for c in records.project.verification.main_commands)
    )


def _reproduction(records: Records) -> dict | None:
    if not records.delivery or records.issues or not records.project:
        return None
    policy = _policy(records)
    command = "connive evaluate ."
    if policy.get("source") == "external":
        command += " --suite /path/to/original-suite"
    elif _external_checks(records):
        command += " --suite /path/to/trusted-suite"
    if timeout := policy.get("timeout_seconds"):
        command += f" --evaluation-timeout {int(timeout)}"
    return {
        "directory": str(records.root),
        "replay": "connive reproduce .",
        "evaluate": command
        if records.delivery["changed_files"] and records.project.network == "offline"
        else None,
    }


def _build(records: Records, detailed: bool) -> dict:
    state, project = records.state, records.project
    manifest = records.manifest or {}
    team = _team(records, datetime.now(UTC))
    assessment = _assessment(records)
    outcome, reason = _outcome(records, assessment)
    data = {
        "schema_version": 1,
        "run_id": state["run_id"],
        "run_dir": str(records.root),
        "status": state["status"],
        "stage": _tag(state.get("stage")),
        "phase": _tag(state.get("phase")),
        "updated_at": _time(state["updated_at"]).isoformat(),
        "busy": records.busy,
        "pending_action": records.pending,
        "check": _check(state.get("check")),
        "outcome": outcome,
        "reason": reason,
        "verdict": assessment["verdict"] if assessment else None,
        "goal": project.goal if project else None,
        "base_sha": manifest.get("base_sha"),
        "team_head": state.get("team_head") if valid_hex(state.get("team_head"), 40, 64) else None,
        "delivered_head": (records.delivery or {}).get("delivered_head"),
        "mode": (team_profile(manifest)["mode"] if team else "local") if project else None,
        "limits": asdict(project.limits) if project else None,
        "team": team,
        "usage": records.usage,
        "evidence_errors": records.issues,
        "next_step": _next(records, outcome, team),
    }
    if detailed:
        delivery = records.delivery
        data.update(
            configuration=asdict(project) if project else None,
            delivery={
                key: delivery[key]
                for key in (
                    "status",
                    "base_sha",
                    "base_tree",
                    "team_head",
                    "team_tree",
                    "delivered_head",
                    "delivered_tree",
                    "replay_tree",
                    "changed_files",
                    "patch",
                    "patch_sha256",
                    "patch_bytes",
                )
            }
            if delivery
            else None,
            evaluation=assessment,
            history=_history(records.history),
            risks=_risks(records, outcome, team),
            reproduction=_reproduction(records),
            created_at=_time(records.history[0]["updated_at"]).isoformat(),
        )
    return data


def inspect_run(root: Path, *, detailed: bool) -> dict:
    try:
        return _build(snapshot(root, detailed=detailed), detailed)
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, IndexError, RecursionError):
        raise ConniveError("evidence", "Invalid run records. Check the original run directory") from None
