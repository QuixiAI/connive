"""Local run ownership, durable phase transitions and repository preparation."""

import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeGuard
from uuid import uuid4

from .budget import Ledger
from .config import Project, contains_credential
from .errors import ConniveError
from .preflight import build_plan
from .repository import commit, git, tree_id

SUPERVISION = (
    "attempt",
    "engine_sha256",
    "suite_sha256",
    "started_at",
    "deadline_at",
    "usage_sha256",
    "workers",
    "active_workers",
    "proposal_head",
    "cleanup",
    "integration_head",
)
_lease: ContextVar[int | None] = ContextVar("run_lease", default=None)


def compose_lease() -> tuple[int, ...]:
    """Keep the run locked if a mutating Compose client outlives its controller."""
    fd = _lease.get()
    return () if fd is None else (fd,)


def location_digest(root: Path) -> str:
    return hashlib.sha256(os.fsencode(root.resolve())).hexdigest()


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def valid_hex(value: object, *lengths: int) -> TypeGuard[str]:
    return isinstance(value, str) and len(value) in lengths and re.fullmatch("[0-9a-f]+", value) is not None


def write_record(path: Path, data: dict) -> None:
    write_text(path, json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n")


def write_text(path: Path, text: str) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def _read_regular(path: Path, limit: int) -> bytes:
    # Inspect the opened inode. A replaced snapshot, link, or FIFO must
    # neither redirect an inspection nor leave it waiting for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError
        raw = stream.read(info.st_size)
        if len(raw) != info.st_size:
            raise ValueError
        return raw


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _decode(raw: bytes) -> dict:
    data = json.loads(
        raw.decode(), object_pairs_hook=unique_fields, parse_float=_finite, parse_constant=_finite
    )
    if not isinstance(data, dict):
        raise TypeError
    return data


def read_record(path: Path, expected: str | None = None) -> dict:
    try:
        raw = _read_regular(path, 8 * 1024**2)
        if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError
        return _decode(raw)
    except (OSError, ValueError, TypeError, RecursionError):
        raise ConniveError("run", f"Missing, invalid or changed {path.name}. Use an intact run") from None


def read_events(root: Path, current: dict) -> list[dict]:
    """Read a bounded history without repairing a snapshot or consuming a command."""
    try:
        raw = _read_regular(root / "events.jsonl", 32 * 1024**2)
        if not raw.endswith(b"\n"):
            raise ValueError
        events = []
        for line in raw.splitlines():
            event = _decode(line)
            if event["run_id"] != current["run_id"]:
                raise ValueError
            if "manifest_sha256" in event and event["manifest_sha256"] != current["manifest_sha256"]:
                raise ValueError
            events.append(event)
        # A writer fsyncs the next event immediately before atomic state replacement.
        if current not in events[-2:] or events[0].get("status") != "preparing":
            raise ValueError
        return events
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise ConniveError(
            "recovery", "State and event history disagree. Check state.json and events.jsonl"
        ) from None


@contextmanager
def locked(directory: Path, *, busy_ok: bool = False) -> Iterator[bool]:
    """One writer per run. An exit or signal automatically releases this lock."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ConniveError("run", "Expected a local run directory created by connive prepare") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if busy_ok:
                yield False
                return
            raise ConniveError("run", "Another operation is using this run") from None
        token = _lease.set(fd)
        try:
            yield True
        finally:
            _lease.reset(token)
    finally:
        os.close(fd)


@dataclass
class Run:
    path: Path
    run_id: str
    manifest_sha256: str | None = None
    team_head: str | None = None
    team_sha256: str | None = None
    baseline_sha256: str | None = None
    supervision: dict = field(default_factory=dict)

    @classmethod
    def resume(cls, path: Path, *, start_team: bool = False) -> "Run":
        state = read_record(path / "state.json")
        if state.get("status") in ("delivered", "no_changes"):
            raise ConniveError("run", "This run is already exported. Choose a new run for new changes")
        allowed = (
            ("team_ready",)
            if start_team
            else (
                "prepared",
                "integrated",
                "exporting",
                "frozen",
                "interrupted",
                "failed",
            )
        )
        if state.get("stage") in ("preparing", "running") or state.get("status") not in allowed:
            raise ConniveError("run", "The run has no completed preparation or successful team integration")
        return cls.from_state(path, state)

    @classmethod
    def from_state(cls, path: Path, state: dict) -> "Run":
        run_id, checksum = state.get("run_id"), state.get("manifest_sha256")
        if not valid_hex(run_id, 32) or not valid_hex(checksum, 64):
            raise ConniveError("run", "Missing completed preparation. Prepare a new run")
        team_head = state.get("team_head")
        if team_head is not None and not valid_hex(team_head, 40, 64):
            raise ConniveError("run", "Invalid frozen commit in state.json")
        team_digest = state.get("team_sha256")
        if team_digest is not None and not valid_hex(team_digest, 64):
            raise ConniveError("run", "Invalid team record digest in state.json")
        baseline_digest = state.get("baseline_sha256")
        if baseline_digest is not None and not valid_hex(baseline_digest, 64):
            raise ConniveError("run", "Invalid baseline record digest in state.json")
        persisted = {key: state[key] for key in SUPERVISION if key in state}
        return cls(path, run_id, checksum, team_head, team_digest, baseline_digest, persisted)

    def record(self, status: str, **details: object) -> None:
        event = {
            "run_id": self.run_id,
            "updated_at": datetime.now(UTC).isoformat(),
            "status": status,
            **self.supervision,
            **details,
        }
        if self.manifest_sha256:
            event["manifest_sha256"] = self.manifest_sha256
        if self.team_head:
            event["team_head"] = self.team_head
        if self.team_sha256:
            event["team_sha256"] = self.team_sha256
        if self.baseline_sha256:
            event["baseline_sha256"] = self.baseline_sha256
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.path / "events.jsonl", flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as history:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ConniveError("run", "Unsafe event history file")
            history.write(json.dumps(event, sort_keys=True) + "\n")
            history.flush()
            os.fsync(fd)
        write_record(self.path / "state.json", event)

    @contextmanager
    def operation(self, stage: str) -> Iterator[None]:
        self.record(stage)
        try:
            yield
        except KeyboardInterrupt:
            self.record("interrupted", stage=stage)
            raise
        except Exception as error:
            # Never store raw exception text from Git, the pack or the filesystem.
            check = error.check if isinstance(error, ConniveError) else "operation"
            self.record("failed", stage=stage, check=check)
            raise


def create_run_directory(project: Project, requested: Path) -> Path:
    source = Path(project.repository)
    root = requested.resolve()
    if requested.is_symlink() or not str(root).isprintable() or contains_credential(str(root)):
        raise ConniveError("run", "Choose a plain local directory name without credentials or symlinks")
    forbidden = [source]
    # A linked worktree can store its metadata outside the checkout.
    if (source / ".git").exists():
        for option in ("--git-dir", "--git-common-dir"):
            path = os.fsdecode(git(source, "rev-parse", option).rstrip(b"\n"))
            forbidden.append((source / path).resolve())
    if any(root.is_relative_to(path) for path in forbidden):
        raise ConniveError("run", "Choose a run directory outside the source repository")
    try:
        root.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise ConniveError("run", "Run directory already exists. Choose a new path") from None
    return root


def prepare(
    project: Project,
    requested: Path,
    *,
    simulation: dict | None = None,
    scenario: dict | None = None,
    live: dict | None = None,
) -> dict:
    root = create_run_directory(project, requested)
    profile = live if live is not None else simulation
    run = Run(root, uuid4().hex)
    with locked(root), run.operation("preparing"):
        plan = build_plan(project, root, run.run_id, simulation=profile is not None)
        seed = root / "_seed"
        git(seed, "remote", "remove", "origin")
        seed_sha = commit(seed, "HEAD")
        base = plan.source.base_sha
        if git(seed, "remote"):
            raise ConniveError("prepare", "Expected an isolated team checkout with no remotes")
        manifest = {
            **plan.record(),
            "run_id": run.run_id,
            "seed_sha": seed_sha,
            "seed_tree": tree_id(seed, seed_sha),
            "prepare_sha256": digest(root / "prepare.json"),
        }
        if profile is not None:
            key = "live" if live else "simulation"
            manifest[key] = dict(profile)
            if scenario is not None or live:
                manifest[key]["location_sha256"] = location_digest(root)
        write_record(root / "manifest.json", manifest)
        run.manifest_sha256 = digest(root / "manifest.json")
        if scenario is not None:
            write_record(root / "scenario.json", scenario)
        if scenario is not None or live:
            ledger = Ledger.for_run(root, manifest, run.manifest_sha256)
            run.supervision.update(attempt=0, usage_sha256=ledger.create(), workers={}, active_workers=0)
        run.record("team_ready" if profile is not None else "prepared", base_sha=base, seed_sha=seed_sha)
    return {
        "status": "prepared",
        "run_id": run.run_id,
        "run_dir": str(root),
        "team_dir": str(seed),
        "base_sha": base,
        "seed_sha": seed_sha,
    }
