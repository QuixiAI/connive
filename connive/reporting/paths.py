"""Locate private run records by directory or by exact ID within one local collection."""

import os
from pathlib import Path

from ..config import contains_credential
from ..errors import ConniveError
from ..runs import read_record, valid_hex


def local_path(path: Path) -> Path:
    resolved = path.resolve()
    if path.is_symlink() or not str(resolved).isprintable() or contains_credential(str(resolved)):
        raise ConniveError("run", "Use a plain local directory without credentials or symlinks")
    return resolved


def locate(reference: str, runs_dir: Path | None) -> Path:
    """Never search the home directory, follow child links or guess an ID prefix."""
    if runs_dir is None and not valid_hex(reference, 32):
        root = local_path(Path(reference))
        if not reference or not root.is_dir():
            raise ConniveError("run", "Supply a run directory or a full run ID and --runs-dir")
        return root
    if not valid_hex(reference, 32):
        raise ConniveError("configuration", "Use a full 32-character run ID with --runs-dir")
    parent = local_path(runs_dir or Path("runs"))
    if not parent.is_dir():
        raise ConniveError("run", "Supply the parent directory of the runs with --runs-dir")
    match = None
    with os.scandir(parent) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                state = read_record(Path(entry.path) / "state.json")
            except ConniveError:
                continue
            if state.get("run_id") != reference:
                continue
            if match is not None:
                raise ConniveError("run", "Multiple directories have this run ID. Use an explicit path")
            match = local_path(Path(entry.path))
    if match is None:
        raise ConniveError("run", "No matching run ID. Check --runs-dir or use the run directory")
    return match
