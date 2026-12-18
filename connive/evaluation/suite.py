"""Resolve trusted, single-file Python checks without importing any project code."""

import hashlib
import json
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..errors import ConniveError
from ..orchestration.stack import PYTHON
from ..repository import git

MAX_SCRIPT_BYTES = 256 * 1024
REPETITIONS = 3
DEFAULT_TIMEOUT = 300


@dataclass(frozen=True)
class Options:
    suite: Path | None = None
    timeout_seconds: int = DEFAULT_TIMEOUT


def script_path(command: str) -> str | None:
    """Only script entry points have an unambiguous trusted source on the pinned base."""
    try:
        parts = shlex.split(command)
    except ValueError:
        parts = []
    if (
        len(parts) != 2
        or parts[0] not in {"python", "python3"}
        or parts[1].startswith("-")
        or not parts[1].endswith(".py")
        or PurePosixPath(parts[1]).is_absolute()
        or ".." in PurePosixPath(parts[1]).parts
    ):
        return None
    return str(PurePosixPath(parts[1]))


def _pinned_script(repository: Path, base: str, command: str) -> bytes:
    path = script_path(command)
    if path is None:
        raise ConniveError("suite", "Use python3 path/to/script.py checks or supply an external --suite")
    entry = git(repository, "ls-tree", "-lz", base, "--", ":(literal)" + path)
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ConniveError("suite", "A check is missing or not a regular file at the pinned base")
    if int(entry.split(b"\t", 1)[0].split()[-1]) > MAX_SCRIPT_BYTES:
        raise ConniveError("suite", "Each trusted script must fit within 256 KiB")
    return git(repository, "cat-file", "blob", f"{base}:{path}")


def _external_script(path: Path) -> bytes:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        with path.open("rb") as script:
            return script.read(MAX_SCRIPT_BYTES + 1)
    except (OSError, ValueError):
        raise ConniveError("suite", f"Supply a regular, unlinked {path.name} in --suite") from None


@dataclass(frozen=True)
class Suite:
    tests: tuple[bytes, ...]
    benchmark: bytes | None
    metric: str | None
    target: int | float | None
    options: Options

    @classmethod
    def resolve(cls, root: Path, manifest: dict, options: Options) -> "Suite":
        if manifest["network"] != "offline":
            raise ConniveError("policy", "Independent checks currently require network: offline")
        if not 1 <= options.timeout_seconds <= 3600:
            raise ConniveError("configuration", "Use an evaluation timeout from 1 to 3600 seconds")
        checks = manifest["verification"]
        tests: tuple[bytes, ...]
        if options.suite is not None:
            folder = options.suite.resolve()
            if folder.is_relative_to(root) or folder.is_relative_to(Path(manifest["repository"]).resolve()):
                raise ConniveError("suite", "Place the trusted suite outside the source and run directories")
            tests = (_external_script(folder / "check.py"),)
            benchmark = _external_script(folder / "benchmark.py") if checks["benchmark"] else None
        else:
            repo = root / "base.git"
            base = manifest["base_sha"]
            tests = tuple(_pinned_script(repo, base, command) for command in checks["tests"])
            benchmark = _pinned_script(repo, base, checks["benchmark"]) if checks["benchmark"] else None
        scripts = (*tests, benchmark) if benchmark is not None else tests
        if not tests or any(not script.strip() or len(script) > MAX_SCRIPT_BYTES for script in scripts):
            raise ConniveError("suite", "Supply nonempty trusted scripts up to 256 KiB each")
        return cls(tests, benchmark, checks["metric"], checks["target_ratio"], options)

    def policy(self) -> dict:
        return {
            "source": "external" if self.options.suite is not None else "pinned_base",
            "image": PYTHON,
            "network": "none",
            "timeout_seconds": self.options.timeout_seconds,
            "tests_sha256": [hashlib.sha256(script).hexdigest() for script in self.tests],
            "benchmark_sha256": hashlib.sha256(self.benchmark).hexdigest() if self.benchmark else None,
            "metric": self.metric,
            "target_ratio": self.target,
            "repetitions": REPETITIONS if self.benchmark else 0,
        }

    def policy_sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.policy(), sort_keys=True).encode()).hexdigest()
