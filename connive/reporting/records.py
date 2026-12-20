"""Take a read-only snapshot. A report never repairs, replays or resumes the job."""

import fcntl
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

from ..config import Project, recorded_project
from ..errors import ConniveError
from ..evaluation.evidence import check_delivery, delivery_record, manifest_for
from ..evaluation.report import IDENTITY
from ..evaluation.suite import REPETITIONS
from ..evaluation.verdict import EXIT_CODES, decide
from ..meter import team_profile
from ..orchestration.ci import valid_metric
from ..orchestration.dispatch import Dispatch
from ..runs import Run, read_events, read_record, valid_hex
from ..supervision import Controls, validate_history

EXPORTED = {"delivered", "no_changes"}
EVALUATING = {"evaluating", "baseline", "baseline_confirmed", "candidate"}
STATUSES = EXPORTED | {
    "preparing",
    "prepared",
    "team_ready",
    "running",
    "integrated",
    "exporting",
    "frozen",
    "paused",
    "stopped",
    "budget_exhausted",
    "failed",
    "interrupted",
}


def _busy(root: Path) -> bool:
    """Probe for an exclusive controller lease. Do not hold it while reading or checking Git."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def _check_measurement(data: dict, project: Project) -> None:
    """Bind a score to the expected scripts, exit codes and complete sample set."""
    policy, checks = data["policy"], project.verification
    tests, benchmark = data["tests"], data["benchmark"]
    if (
        policy["source"] not in ("pinned_base", "external")
        or policy["network"] != "none"
        or project.network != "offline"
        or type(policy["timeout_seconds"]) is not int
        or not 1 <= policy["timeout_seconds"] <= 3600
        or policy["metric"] != checks.metric
        or policy["target_ratio"] != checks.target_ratio
        or len(tests) != (1 if policy["source"] == "external" else len(checks.tests))
        or not valid_metric(data["elapsed_seconds"])
        or (benchmark is None) != (checks.benchmark is None)
    ):
        raise ValueError
    for row, checksum in zip(tests, policy["tests_sha256"], strict=True):
        if (
            not valid_hex(checksum, 64)
            or row["script_sha256"] != checksum
            or type(row["exit_code"]) is not int
            or row["passed"] is not (row["exit_code"] == 0)
        ):
            raise ValueError
    if benchmark is None:
        return
    samples = benchmark["samples"]
    if len(samples) != REPETITIONS or policy["repetitions"] != REPETITIONS:
        raise ValueError
    for sample in samples:
        value = sample["value"]
        if (
            not valid_hex(sample["script_sha256"], 64)
            or sample["script_sha256"] != policy["benchmark_sha256"]
            or type(sample["exit_code"]) is not int
            or (value is not None and not valid_metric(value))
            or sample["passed"] is not (sample["exit_code"] == 0 and value is not None)
        ):
            raise ValueError
    values = [s["value"] for s in samples if s["passed"]]
    if benchmark["value"] != (median(values) if len(values) == len(samples) else None):
        raise ValueError


@dataclass
class Records:
    root: Path
    state: dict
    history: list[dict]
    busy: bool
    pending: str | None = None
    project: Project | None = None
    manifest: dict | None = None
    usage: dict | None = None
    team: dict | None = None
    delivery: dict | None = None
    baseline: dict | None = None
    evaluation: dict | None = None
    decision_reason: str | None = None
    issues: list[str] = field(default_factory=list)

    def _assessment(self, run: Run) -> dict:
        state = self.state
        checksum = state["evaluation_sha256"]
        if not valid_hex(checksum, 64):
            raise ValueError
        result = read_record(self.root / "evaluation.json", checksum)
        assessment = result["assessment_id"]
        folder = self.root / "evaluations"
        if not valid_hex(assessment, 32) or folder.is_symlink():
            raise ValueError
        read_record(folder / f"{assessment}.json", checksum)
        marker = next((e for e in reversed(self.history) if e.get("phase") == "evaluated"), None)
        if (
            result.get("schema_version") != 1
            or result["run_id"] != run.run_id
            or result["manifest_sha256"] != run.manifest_sha256
            or result["delivery_sha256"] != state.get("delivery_sha256")
            or result["verdict"] not in EXIT_CODES
            or type(result["replay_verified"]) is not bool
            or not marker
            or marker["evaluation_sha256"] != checksum
            or marker["assessment_id"] != assessment
            or marker["verdict"] != result["verdict"]
            or (state.get("phase") == "evaluated" and marker != state)
        ):
            raise ValueError
        if result["baseline"] is not None and (
            result["baseline"] != self.baseline or result["baseline_sha256"] != run.baseline_sha256
        ):
            raise ValueError
        if result["replay_verified"] and (
            not self.delivery or any(result[k] != self.delivery[k] for k in IDENTITY)
        ):
            raise ValueError
        # Never promote an assessment using the label alone. Reuse the scorer
        # so a faster candidate with a failing check remains a failure.
        if result["candidate"] is not None:
            candidate = result["candidate"]
            if (
                not result["replay_verified"]
                or not self.delivery
                or not self.project
                or candidate["commit"] != self.delivery["delivered_head"]
                or candidate["tree"] != self.delivery["delivered_tree"]
                or candidate.get("cleanup") != "verified"
            ):
                raise ValueError
            _check_measurement(candidate, self.project)
            if "error" not in result:
                decision = decide(result["baseline"], candidate)
                if decision.verdict != result["verdict"] or decision.comparison != result["comparison"]:
                    raise ValueError
                self.decision_reason = decision.reason
        elif result["verdict"] == "no_changes":
            if state["status"] != "no_changes" or not result["replay_verified"]:
                raise ValueError
        elif result["verdict"] != "unverified":
            raise ValueError
        if "error" in result and result["verdict"] != "unverified":
            raise ValueError
        if not self.decision_reason and result["comparison"] is not None:
            raise ValueError
        return result

    def collect(self, *, detailed: bool) -> None:
        """Only read artifacts referenced by a completed transition."""
        state = self.state
        if "manifest_sha256" not in state:
            if state["status"] != "preparing" and state.get("stage") != "preparing":
                raise ConniveError("evidence", "Missing manifest identity")
            return
        run = Run.from_state(self.root, state)
        manifest = read_record(self.root / "manifest.json", run.manifest_sha256)
        if (
            manifest.get("run_id") != run.run_id
            or manifest.get("schema_version") != 1
            or manifest.get("delivery") != "local"
            or not valid_hex(manifest.get("base_sha"), 40, 64)
            or not valid_hex(manifest.get("base_tree"), 40, 64)
        ):
            raise ConniveError("evidence", "Invalid manifest.json")
        try:
            project = recorded_project(manifest)
        except ConniveError:
            raise ConniveError("evidence", "Invalid project settings in manifest.json") from None
        simulation = team_profile(manifest)
        if ("live" in manifest or "simulation" in manifest) and (
            not isinstance(simulation, dict)
            or simulation.get("mode") != ("live" if "live" in manifest else "scripted")
            or simulation.get("inference") is not ("live" in manifest)
            or simulation.get("supervision", 1) != 1
            or project.team.workers != 2
            or project.network != "offline"
        ):
            raise ConniveError("evidence", "Unsupported team settings in manifest.json")
        self.project, self.manifest = project, manifest
        if state.get("stage") == "preparing":
            return  # The journal may never have been created.
        if simulation and simulation.get("supervision") == 1:
            validate_history(self.history)
            self.pending = Controls(run).pending()
            if not valid_hex(state.get("usage_sha256"), 64):
                raise ConniveError("ledger", "Missing usage journal identity")
            usage = Dispatch(run, manifest).report(wait=False)
            if usage["usage_sha256"] != state["usage_sha256"] and (
                run.team_sha256 or state["status"] in ("paused", "stopped", "budget_exhausted")
            ):
                raise ConniveError("ledger", "The committed usage journal changed")
            self.usage = usage
        if run.team_sha256:
            team = read_record(self.root / "team.json", run.team_sha256)
            if (
                team.get("run_id") != run.run_id
                or team.get("team_head") != run.team_head
                or team.get("cleanup") != "verified"
                or team.get("status") != "integrated"
                or (self.usage is not None and team.get("usage") != self.usage)
            ):
                raise ConniveError("evidence", "The team evidence disagrees with the integration")
            self.team = team
        if state["status"] in EXPORTED:
            if not valid_hex(state.get("delivery_sha256"), 64):
                raise ConniveError("evidence", "Missing delivery identity")
            if detailed:
                manifest_for(run)
                self.delivery = check_delivery(run, state)
            else:
                self.delivery = delivery_record(run, state)
        if run.baseline_sha256:
            baseline = read_record(self.root / "baseline.json", run.baseline_sha256)
            if (
                baseline["run_id"] != run.run_id
                or baseline["manifest_sha256"] != run.manifest_sha256
                or baseline["commit"] != manifest["base_sha"]
                or baseline["tree"] != manifest["base_tree"]
                or baseline["cleanup"] != "verified"
            ):
                raise ConniveError("evidence", "Baseline and launch manifest disagree")
            _check_measurement(baseline, self.project)
            self.baseline = baseline
        if "evaluation_sha256" in state or any(e.get("phase") == "evaluated" for e in self.history):
            try:
                self.evaluation = self._assessment(run)
            except (ConniveError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
                raise ConniveError(
                    "evidence", "Missing or inconsistent evaluation.json or assessment history"
                ) from None


def snapshot(root: Path, *, detailed: bool) -> Records:
    # The runner owns the directory throughout the job. An optimistic read
    # keeps inspection available during long checks and avoids blocking it.
    for attempt in range(4):
        if attempt:
            time.sleep(0.01 * attempt)
        try:
            state = read_record(root / "state.json")
            if not valid_hex(state.get("run_id"), 32) or state.get("status") not in STATUSES:
                raise ConniveError("run", "Invalid run identity or status in state.json")
            history = read_events(root, state)
            records = Records(root, state, history, _busy(root))
            if history[-1] != state:
                records.history = history[:-1]
                records.issues.append("The last event has not been committed to state.json")
            try:
                records.collect(detailed=detailed)
            except ConniveError as error:
                records.issues.append(str(error))
            retry = records.busy and records.issues and attempt < 3
            if not retry and read_record(root / "state.json") == state:
                return records
            problem = ConniveError("run", "Run records changed during inspection. Retry the command")
        except ConniveError as error:
            problem = error
    raise problem
