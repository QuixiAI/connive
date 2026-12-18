"""Authenticate local delivery evidence and rebuild a private checkout from the patch."""

import shutil
import stat
from pathlib import Path

from ..delivery import Preparation, check_patch, check_paths, replay_patch
from ..errors import ConniveError
from ..preflight import WORKFLOW
from ..repository import changed_files, commit, git, inspect_source, tree_id
from ..runs import Run, digest, read_record, valid_hex


def completed(root: Path) -> tuple[Run, dict]:
    state = read_record(root / "state.json")
    if (
        state.get("status") not in ("delivered", "no_changes")
        or not valid_hex(state.get("delivery_sha256"), 64)
        or not valid_hex(state.get("delivered_head"), 40, 64)
        or not valid_hex(state.get("team_head"), 40, 64)
    ):
        raise ConniveError("run", "Use a completed local export with intact state.json")
    return Run.from_state(root, state), state


def manifest_for(run: Run) -> dict:
    manifest = read_record(run.path / "manifest.json", run.manifest_sha256)
    base = run.path / "base.git"
    if (
        manifest.get("run_id") != run.run_id
        or manifest.get("schema_version") != 1
        or manifest.get("delivery") != "local"
        or not valid_hex(manifest.get("base_sha"), 40, 64)
        or base.is_symlink()
        or commit(base, "refs/heads/main") != manifest["base_sha"]
        or tree_id(base, manifest["base_sha"]) != manifest.get("base_tree")
    ):
        raise ConniveError("evidence", "The original base no longer matches the pinned manifest")
    return manifest


def baseline_checkout(root: Path, manifest: dict, work: Path) -> None:
    git(
        work,
        "clone",
        "-q",
        "--no-local",
        "--no-checkout",
        "--single-branch",
        "--no-tags",
        (root / "base.git").as_uri(),
        "_deliver",
    )
    checkout = work / "_deliver"
    git(checkout, "remote", "remove", "origin")
    git(checkout, "checkout", "-q", "--detach", manifest["base_sha"])
    if tree_id(checkout, "HEAD") != manifest["base_tree"]:
        raise ConniveError("evidence", "The evaluation checkout differs from the pinned baseline")


def _check_checkout(repo: Path, head: str, tree: str) -> None:
    if repo.is_symlink() or (repo / ".git").is_symlink() or not (repo / ".git").is_dir():
        raise ConniveError("evidence", f"Missing or unsafe {repo.name} checkout")
    source = inspect_source(repo, "HEAD")
    # replay has intentional staged changes. Both checkouts must have exactly
    # the delivered index, no unstaged edits and no additional files.
    if (
        source.base_sha != head
        or source.dirty is None
        or git(repo, "diff-index", "--cached", "--name-only", "-z", tree, "--")
        or any(not row.startswith(b"H ") for row in git(repo, "ls-files", "-vz").split(b"\0") if row)
    ):
        raise ConniveError("evidence", f"The {repo.name} checkout no longer matches the recorded delivery")
    # With optional locks disabled, status rechecks the working files without
    # refreshing the saved index. The second porcelain column must be clean.
    rows = git(repo, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--ignored")
    if any(row[1:2] != b" " for row in rows.split(b"\0") if row):
        raise ConniveError("evidence", f"Unexpected working files or edits in {repo.name}")


def delivery_record(run: Run, state: dict) -> dict:
    """Bind the portable patch to its manifest and journal without invoking Git."""
    prepared = Preparation.read(run)
    delivery = read_record(run.path / "delivery.json", state["delivery_sha256"])
    patch = run.path / "result.patch"
    head = state["delivered_head"]
    tree = delivery.get("delivered_tree")
    if (
        delivery.get("schema_version") != 1
        or delivery.get("mode") != "local"
        or delivery.get("run_id") != run.run_id
        or delivery.get("status") != state["status"]
        or delivery.get("base_sha") != prepared.base_sha
        or delivery.get("base_tree") != prepared.base_tree
        or delivery.get("team_head") != run.team_head
        or delivery.get("team_sha256") != run.team_sha256
        or delivery.get("usage_sha256") != run.supervision.get("usage_sha256")
        or delivery.get("delivered_head") != head
        or not valid_hex(head, 40, 64)
        or not valid_hex(delivery.get("team_tree"), len(head))
        or not valid_hex(tree, len(head))
        or tree != delivery.get("replay_tree")
        or (tree == prepared.base_tree) != (state["status"] == "no_changes")
        or not isinstance(delivery.get("changed_files"), list)
        or not all(isinstance(name, str) for name in delivery["changed_files"])
        or bool(delivery["changed_files"]) != (tree != prepared.base_tree)
    ):
        raise ConniveError("evidence", "The delivery metadata disagrees with the frozen run")
    check_paths(delivery["changed_files"])
    if (
        delivery.get("patch") != "result.patch"
        or not patch.exists()
        or not stat.S_ISREG(patch.lstat().st_mode)
        or patch.stat().st_nlink != 1
        or patch.stat().st_size != delivery.get("patch_bytes")
        or bool(delivery["patch_bytes"]) != bool(delivery["changed_files"])
        or digest(patch) != delivery.get("patch_sha256")
    ):
        raise ConniveError("evidence", "Missing or changed result.patch")
    return delivery


def check_delivery(run: Run, state: dict) -> dict:
    delivery = delivery_record(run, state)
    checkout = run.path / "_deliver"
    head, tree = delivery["delivered_head"], delivery["delivered_tree"]
    _check_checkout(checkout, head, tree)
    _check_checkout(run.path / "replay", delivery["base_sha"], tree)
    if (
        tree_id(checkout, head) != tree
        or commit(checkout, head + "^") != run.team_head
        or tree_id(checkout, head + "^") != delivery.get("team_tree")
        or changed_files(checkout, head + "^", head) != [WORKFLOW]
        or changed_files(checkout, delivery["base_sha"], head) != delivery.get("changed_files")
    ):
        raise ConniveError("evidence", "The exported Git history differs from the recorded delivery")
    return delivery


def reproduce_patch(run: Run, delivery: dict, work: Path) -> Path:
    """Build a detached checkout of the pinned base with the exact delivered changes staged."""
    patch = work / "result.patch"
    shutil.copyfile(run.path / "result.patch", patch)
    if digest(patch) != delivery["patch_sha256"]:
        raise ConniveError("evidence", "The patch changed while it was being copied")
    check_patch(patch)
    tree = replay_patch(run.path / "base.git", Preparation.read(run), work)
    if tree != delivery["delivered_tree"]:
        raise ConniveError("replay", "An independent patch replay did not reproduce the delivered tree")
    replay = work / "replay"
    _check_checkout(replay, delivery["base_sha"], tree)
    return replay


def replay_checkout(run: Run, delivery: dict, work: Path) -> None:
    """Feed the hook a fresh _deliver with both the replay's bytes and the exact delivered HEAD."""
    repo = reproduce_patch(run, delivery, work)
    # Import only the verified commit and move detached HEAD without checking
    # out over the replay. The real export and retained replay stay untouched.
    head = delivery["delivered_head"]
    git(repo, "fetch", "-q", "--no-tags", "--no-recurse-submodules", (run.path / "_deliver").as_uri(), head)
    if tree_id(repo, head) != delivery["delivered_tree"]:
        raise ConniveError("replay", "The imported commit differs from the independent replay")
    git(repo, "update-ref", "--no-deref", "HEAD", head, delivery["base_sha"])
    _check_checkout(repo, head, delivery["delivered_tree"])
    repo.rename(work / "_deliver")
