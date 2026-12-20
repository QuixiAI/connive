"""Persist assessments independently of delivery and preserve earlier verdicts."""

import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from ..errors import ConniveError
from ..runs import Run, digest, read_events, read_record, valid_hex, write_record, write_text
from .verdict import Decision

IDENTITY = (
    "base_sha",
    "base_tree",
    "team_head",
    "team_tree",
    "delivered_head",
    "delivered_tree",
    "replay_tree",
    "patch_sha256",
    "changed_files",
)


def comparison_text(comparison: dict) -> str:
    target = comparison["target_ratio"]
    ratio = f"{comparison['ratio']:.6g}"
    # Preserve the exact decision when display rounding crosses the threshold.
    if (float(ratio) >= target) != comparison["target_met"]:
        ratio = f"≥{target}" if comparison["target_met"] else f"<{target}"
    return (
        f"{comparison['metric']}  {comparison['baseline']} → {comparison['candidate']} "
        f"({ratio}× baseline, target {target}×)"
    )


def describe(result: dict) -> str:
    lines = [f"Independent evaluation · {result['verdict']}", result["reason"]]
    for key in ("baseline", "candidate"):
        if data := result.get(key):
            checks = data["tests"]
            passed = sum(check["passed"] for check in checks)
            detail = f"{key.title()}  {passed}/{len(checks)} correctness checks passed"
            for index, check in enumerate(checks, 1):
                if not check["passed"]:
                    detail += f" · check {index} exited {check['exit_code']}"
            if data["benchmark"]:
                samples = data["benchmark"]["samples"]
                count = sum(sample["passed"] for sample in samples)
                detail += f" · {count}/{len(samples)} benchmark samples"
            lines.append(detail)
    if result.get("comparison"):
        lines.append(comparison_text(result["comparison"]))
    return "\n".join(lines)


def _debrief_body(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeError:
        return None


def _summary(result: dict) -> str:
    text = describe(result).replace("\n", "\n\n")
    evidence = "See `evaluation.json` for the assessment and `events.jsonl` for the timeline."
    if result["baseline"]:
        evidence += " The original measurements are in `baseline.json`."
    if not result["replay_verified"]:
        evidence += " The earlier export has not passed the current replay checks."
    return f"# {text}\n\n{evidence}\n\n"


def recover_publication(root: Path) -> None:
    """Under the run lock, finish a committed event or roll back only our staged publication."""
    pending = root / ".evaluation.pending.json"
    if not os.path.lexists(pending):
        return
    receipt = read_record(pending)
    state = read_record(root / "state.json")
    last = read_events(root, state)[-1]
    new, old = receipt.get("new"), receipt.get("old")
    if (
        not valid_hex(new, 64)
        or (old is not None and not valid_hex(old, 64))
        or receipt.get("run_id") != state.get("run_id")
        or state.get("evaluation_sha256") not in (old, new)
        or last.get("evaluation_sha256") not in (old, new)
    ):
        raise ConniveError("recovery", "Unrecognized evaluation publication")
    latest = root / "evaluation.json"
    if last.get("evaluation_sha256") == new:
        read_record(latest, new)
        if last != state:
            write_record(root / "state.json", last)
    elif os.path.lexists(latest):
        current = read_record(latest)
        if digest(latest) == new:
            notes = root / "debrief.md"
            body = _debrief_body(notes)
            previous = receipt.get("previous")
            if old:
                if not valid_hex(previous, 32) or (root / "evaluations").is_symlink():
                    raise ConniveError("recovery", "Missing previous assessment")
                prior = read_record(root / "evaluations" / f"{previous}.json", old)
            if body is not None and body.startswith(_summary(current)):
                write_text(notes, (_summary(prior) if old else "") + body.removeprefix(_summary(current)))
            if old:
                write_record(latest, prior)
            else:
                latest.unlink()
        elif not old or digest(latest) != old:
            raise ConniveError("recovery", "Changed evaluation.json during publication")
    pending.unlink()


def check_destination(root: Path, state: dict) -> dict | None:
    path = root / "evaluation.json"
    previous = None
    if os.path.lexists(path):
        checksum = state.get("evaluation_sha256")
        if not checksum:
            raise ConniveError("run", "Refusing to overwrite an unrecognized evaluation.json")
        previous = read_record(path, checksum)
    folder = root / "evaluations"
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise ConniveError("run", "Unsafe evaluation history directory")
    return previous


def publish(
    run: Run,
    state: dict,
    decision: Decision,
    *,
    delivery: dict | None = None,
    baseline: dict | None = None,
    candidate: dict | None = None,
    replayed: bool = False,
    error: str | None = None,
) -> dict:
    """Keep a complete result per invocation and point the run state at the latest one."""
    root = run.path
    previous = check_destination(root, state)
    identifier = uuid4().hex
    report = {
        "schema_version": 1,
        "run_id": run.run_id,
        "assessment_id": identifier,
        "recorded_at": datetime.now(UTC).isoformat(),
        "manifest_sha256": run.manifest_sha256,
        "delivery_sha256": state.get("delivery_sha256"),
        "baseline_sha256": run.baseline_sha256,
        "replay_verified": replayed,
        "baseline": baseline,
        "candidate": candidate,
        **({key: delivery[key] for key in IDENTITY} if delivery else {}),
        **({"error": error} if error else {}),
        **decision.record(),
    }
    history = root / "evaluations"
    history.mkdir(mode=0o700, exist_ok=True)
    if history.is_symlink():
        raise ConniveError("run", "Unsafe evaluation history directory")
    path = history / f"{identifier}.json"
    write_record(path, report)
    checksum = digest(path)
    latest = root / "evaluation.json"
    notes = root / "debrief.md"
    old_notes = _debrief_body(notes)
    pending = root / ".evaluation.pending.json"
    write_record(
        pending,
        {
            "run_id": run.run_id,
            "new": checksum,
            "old": state.get("evaluation_sha256"),
            "previous": previous["assessment_id"] if previous else None,
        },
    )
    try:
        write_record(latest, report)
        if old_notes is not None:
            # Replace only our own exact prefix. Preserve operator notes.
            body = old_notes.removeprefix(_summary(previous)) if previous else old_notes
            write_text(notes, _summary(report) + body)
        run.record(
            state["status"],
            **{key: state[key] for key in ("delivery_sha256", "delivered_head", "stage") if key in state},
            phase="evaluated",
            assessment_id=identifier,
            evaluation_sha256=checksum,
            verdict=decision.verdict,
            **({"check": error} if error else {}),
        )
    except (Exception, KeyboardInterrupt):
        # A signal between atomic file writes must not leave a stale verdict
        # or block another evaluation. The individual assessment remains archived.
        if read_events(root, read_record(root / "state.json"))[-1].get("evaluation_sha256") != checksum:
            if previous is None:
                latest.unlink(missing_ok=True)
            else:
                write_record(latest, previous)
            if old_notes is not None:
                write_text(notes, old_notes)
            pending.unlink(missing_ok=True)
        raise
    pending.unlink(missing_ok=True)
    return report
