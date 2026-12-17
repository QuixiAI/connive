"""Operator requests and the original team deadline survive a change of controller."""

import fcntl
import json
import os
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .budget import BudgetHalt
from .errors import ConniveError
from .runs import Run, location_digest, read_record, valid_hex, write_record

RECOVERABLE = ("team_ready", "running", "paused", "interrupted")


class Intervention(Exception):
    def __init__(self, action: str):
        self.check = action
        self.status = "stopped" if action == "stop" else "paused"
        super().__init__(f"Operator requested {action}")


def recovery_state(root: Path) -> dict:
    """Run.record fsyncs an event before replacing state. Finish a torn pair under the run lock."""
    current = read_record(root / "state.json")
    path = root / "events.jsonl"
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32 * 1024**2:
            raise ValueError
        previous = last = start = None
        fixed: dict = {}
        with path.open("rb") as events:
            for line in events:
                previous, last = last, json.loads(line)
                if (
                    not line.endswith(b"\n")
                    or not isinstance(last, dict)
                    or last["run_id"] != current["run_id"]
                ):
                    raise ValueError
                if "manifest_sha256" in last and last["manifest_sha256"] != current["manifest_sha256"]:
                    raise ValueError
                for key in ("engine_sha256", "suite_sha256", "proposal_head", "team_head", "baseline_sha256"):
                    if key in fixed and fixed[key] != last.get(key):
                        raise ValueError
                    if key in last:
                        if not valid_hex(last[key], 40, 64):
                            raise ValueError
                        fixed[key] = last[key]
                if last.get("phase") == "clock_started":
                    if start is not None:
                        raise ValueError
                    start = (last["started_at"], last["deadline_at"])
                if start is not None and (last["started_at"], last["deadline_at"]) != start:
                    raise ValueError
        if not last or (current != last and current != previous):
            raise ValueError
        if ("started_at" in last or "deadline_at" in last) != (start is not None):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise ConniveError("recovery", "State and event history disagree. Recovery blocked") from None
    if last != current:
        supervised(root, last)
        write_record(root / "state.json", last)
    return last


def supervised(root: Path, state: dict) -> tuple[Run, dict]:
    run = Run.from_state(root, state)
    manifest = read_record(root / "manifest.json", run.manifest_sha256)
    profile = manifest.get("simulation", {})
    if (
        manifest.get("run_id") != run.run_id
        or not isinstance(profile, dict)
        or profile.get("supervision") != 1
        or profile.get("mode") != "scripted"
        or profile.get("inference") is not False
        or "meter" not in profile
        or not isinstance(state.get("status"), str)
        or not valid_hex(state.get("usage_sha256"), 64)
        or type(state.get("attempt")) is not int
        or state["attempt"] < 0
        or not isinstance(state.get("workers"), dict)
        or ("engine_sha256" in state and not valid_hex(state["engine_sha256"], 64))
        or (state.get("cleanup") in ("required", "failed") and not state.get("engine_sha256"))
    ):
        raise ConniveError("supervision", "Expected a supervised scripted team run")
    if profile.get("location_sha256") != location_digest(root):
        raise ConniveError("recovery", "Use the original run directory to control this team")
    return run, manifest


def resumable(state: dict) -> bool:
    return state.get("status") in RECOVERABLE and state.get("stage") in (None, "running")


def cleanup_required(state: dict) -> bool:
    return state.get("cleanup") in ("required", "failed") or state.get("check") == "cleanup"


class Controls:
    """A private one-slot mailbox. Stop always wins. Workers have no access to the directory."""

    def __init__(self, run: Run):
        self.run = run
        self.path = run.path / "control.json"

    @contextmanager
    def serialized(self) -> Iterator[None]:
        # The immutable manifest has a stable inode, separate from the runner's
        # directory lock. Serialize requests against the last pre-export check.
        try:
            fd = os.open(self.run.path / "manifest.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise ConniveError("supervision", "Cannot open the supervised run") from None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ConniveError("supervision", "Unsafe supervision lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def pending(self) -> str | None:
        if not os.path.lexists(self.path):
            return None
        data = read_record(self.path)
        try:
            requested = datetime.fromisoformat(data["requested_at"])
            if (
                set(data) != {"requested_at", "run_id", "action"}
                or requested.tzinfo != UTC
                or requested.isoformat() != data["requested_at"]
                or data["run_id"] != self.run.run_id
                or data["action"] not in ("stop", "pause")
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ConniveError("supervision", "Invalid operator request. Dispatch blocked") from None
        return data["action"]

    def request(self, action: str) -> str:
        with self.serialized():
            state = read_record(self.run.path / "state.json")
            retry_cleanup = (
                action == "stop"
                and state.get("stage") == "running"
                and state.get("status") == "failed"
                and cleanup_required(state)
            )
            if state.get("run_id") != self.run.run_id or not (resumable(state) or retry_cleanup):
                raise ConniveError("supervision", "Only an unfinished scripted team can be paused or stopped")
            if self.pending() == "stop":
                action = "stop"
            write_record(
                self.path,
                {"run_id": self.run.run_id, "action": action, "requested_at": datetime.now(UTC).isoformat()},
            )
            return action

    def check(self) -> None:
        if action := self.pending():
            raise Intervention(action)

    def finish(self, cause: Intervention | BudgetHalt) -> Intervention | BudgetHalt:
        """Serialize a policy halt with late commands, including stop during teardown."""
        with self.serialized():
            pending = self.pending()
            if pending == "stop":
                cause = Intervention("stop")
            if isinstance(cause, BudgetHalt):
                self.run.record(cause.status, stage="running", phase="budget_halt", check=cause.check)
            else:
                request = read_record(self.path)
                self.run.record(
                    cause.status,
                    stage="running",
                    phase="operator_" + cause.check,
                    requested_at=request.get("requested_at"),
                )
            if pending:
                self.path.unlink()
            return cause


class TeamClock:
    """One wall-clock deadline for recovery and a monotonic bound while the process runs."""

    def __init__(self, run: Run, seconds: int):
        self.run = run
        self.seconds = seconds
        self.start: float | None = None
        self.end: datetime | None = None
        if "started_at" in run.supervision:
            try:
                started = datetime.fromisoformat(run.supervision["started_at"])
                self.end = datetime.fromisoformat(run.supervision["deadline_at"])
                now = datetime.now(UTC)
                if self.end != started + timedelta(seconds=seconds) or started > now:
                    raise ValueError
                self.start = time.monotonic() - (now - started).total_seconds()
            except (ValueError, TypeError, KeyError, OverflowError):
                raise ConniveError("deadline", "Cannot confirm the original team deadline") from None

    def begin(self) -> None:
        if self.start is not None:
            return
        now = datetime.now(UTC)
        try:
            self.end = now + timedelta(seconds=self.seconds)
        except OverflowError:
            raise ConniveError(
                "configuration", "Choose a shorter limits.duration for the team deadline"
            ) from None
        self.start = time.monotonic()
        self.run.supervision.update(started_at=now.isoformat(), deadline_at=self.end.isoformat())

    def elapsed(self) -> float:
        if self.start is None or self.end is None:
            return 0.0
        return max(
            time.monotonic() - self.start, self.seconds - (self.end - datetime.now(UTC)).total_seconds()
        )

    def remaining(self) -> float:
        left = self.seconds - self.elapsed()
        if left <= 0:
            raise ConniveError("deadline", "The original team deadline expired")
        return left
