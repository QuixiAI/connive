"""The simulated endpoint accepts one bounded, reviewable text edit."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..config import Project, contains_credential, contains_secret_literal
from ..delivery import check_paths
from ..errors import ConniveError
from ..repository import git

MAX_BYTES = 256 * 1024


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


@dataclass(frozen=True)
class Scenario:
    file: str
    find: str
    replace: str
    review: str

    @classmethod
    def load(cls, path: Path, project: Project) -> "Scenario":
        if project.network != "offline" or project.team.workers != 2 or project.delivery != "local":
            raise ConniveError("configuration", "Simulation requires two offline workers and local delivery")
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
            if not isinstance(data, dict) or not all(isinstance(s, str) for s in data.values()):
                raise ValueError
            # JSON escapes can introduce lone surrogates even in a UTF-8 file.
            for text in data.values():
                text.encode("utf-8")
            case = cls(**data)
        except (OSError, TypeError, ValueError, RecursionError):
            raise ConniveError(
                "configuration",
                "Supply a JSON simulation up to 256 KiB with file, find, replace and review strings",
            ) from None
        target = PurePosixPath(case.file)
        if (
            not target.parts
            or target.is_absolute()
            or target.as_posix() != case.file
            or not case.file.isprintable()
            or "\\" in case.file
            or any(part.lower() in ("..", ".git") for part in target.parts)
        ):
            raise ConniveError("configuration", "Choose a single relative Git file path for the simulation")
        check_paths([case.file])
        if case.review not in ("approve", "request_changes"):
            raise ConniveError("configuration", "Use approve or request_changes for the scripted review")
        if not case.find or case.find == case.replace or "\0" in case.find + case.replace:
            raise ConniveError(
                "configuration", "The simulation needs a nonempty find string and a distinct edit"
            )
        if any(
            contains_credential(line) or contains_secret_literal(line)
            for text in (case.find, case.replace)
            for line in text.splitlines()
        ):
            raise ConniveError("configuration", "Remove credential material from the simulation")
        return case

    def original(self, seed: Path, head: str) -> str:
        entry = git(seed, "ls-tree", "-lz", head, "--", ":(literal)" + self.file)
        if not entry.startswith((b"100644 blob ", b"100755 blob ")):
            raise ConniveError(
                "scenario", "The simulation file must be a tracked regular file on the pinned base"
            )
        if int(entry.split(b"\t", 1)[0].split()[-1]) > MAX_BYTES:
            raise ConniveError("scenario", "The simulation file exceeds 256 KiB")
        raw = git(seed, "cat-file", "blob", f"{head}:{self.file}")
        try:
            source = raw.decode("utf-8")
        except UnicodeError:
            raise ConniveError("scenario", "The simulation file must be UTF-8 text") from None
        if "\0" in source or source.count(self.find) != 1:
            raise ConniveError("scenario", "The simulation must match exactly once in the pinned text file")
        return hashlib.sha256(raw).hexdigest()
