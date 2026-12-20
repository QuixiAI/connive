"""Perform a fresh, binary-safe local replay without evaluating repository code."""

import os
import tempfile
from contextlib import suppress
from pathlib import Path

from ..errors import ConniveError
from ..evaluation.evidence import check_delivery, completed, manifest_for, reproduce_patch
from ..meter import team_profile
from ..runs import locked, read_events
from ..supervision import validate_history
from .paths import local_path


def _destination(path: Path, root: Path, manifest: dict) -> Path:
    target = local_path(path)
    if os.path.lexists(target) or not target.parent.is_dir():
        raise ConniveError("replay", "Use a new --checkout path with an existing parent directory")
    if target.is_relative_to(root) or target.is_relative_to(Path(manifest["repository"]).resolve()):
        raise ConniveError("replay", "Choose a --checkout directory outside the run and source")
    if any(
        os.path.lexists(parent / ".git") or ((parent / "HEAD").is_file() and (parent / "objects").is_dir())
        for parent in target.parents
    ):
        raise ConniveError("replay", "Choose a --checkout directory outside existing Git checkouts")
    return target


def reproduce(root: Path, checkout: Path | None = None) -> dict:
    with locked(root):
        run, state = completed(root)
        manifest = manifest_for(run)
        history = read_events(root, state)
        if history[-1] != state:
            raise ConniveError("replay", "The last run event has not been committed to state.json")
        if team_profile(manifest).get("supervision") == 1:
            validate_history(history)
        target = _destination(checkout, root, manifest) if checkout is not None else None
        delivery = check_delivery(run, state)
        with tempfile.TemporaryDirectory(
            prefix=".connive-replay-", dir=target.parent if target else None
        ) as tmp:
            # Git reports the physical root, including when TMPDIR uses a
            # system alias such as /var on macOS.
            replay = reproduce_patch(run, delivery, Path(tmp).resolve())
            # The private copy and the retained artifacts must still agree before handoff.
            if check_delivery(run, state) != delivery:
                raise ConniveError("replay", "The delivery changed during reproduction")
            if target:
                # Reserve the name with exclusive creation. Publish the complete
                # repository on the same filesystem, without touching existing files.
                replay.chmod(0o700)
                target.mkdir(mode=0o700)
                try:
                    replay.rename(target)
                except (OSError, KeyboardInterrupt):
                    with suppress(OSError):
                        target.rmdir()
                    raise
        return {
            "schema_version": 1,
            "status": "reproduced",
            "run_id": run.run_id,
            "run_dir": str(root),
            "delivery_status": delivery["status"],
            "base_sha": delivery["base_sha"],
            "team_head": delivery["team_head"],
            "delivered_head": delivery["delivered_head"],
            "delivered_tree": delivery["delivered_tree"],
            "replay_tree": delivery["replay_tree"],
            "changed_files": delivery["changed_files"],
            "patch_sha256": delivery["patch_sha256"],
            "patch_bytes": delivery["patch_bytes"],
            "checkout": str(target) if target else None,
            "verification_executed": False,
        }
