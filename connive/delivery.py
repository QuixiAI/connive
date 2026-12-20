"""Freeze committed team work, export locally and prove the patch by replay."""

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .config import contains_credential, contains_secret_literal
from .errors import ConniveError
from .meter import team_profile
from .orchestration.dispatch import Dispatch
from .preflight import WORKFLOW, invoke_pack
from .reporting.presentation import export_summary
from .repository import changed_files, commit, git, inspect_source, stage_commit, tree_id
from .runs import Run, digest, locked, read_record, valid_hex, write_record

ARTIFACTS = ("_deliver", "replay", "delivery.json", "debrief.md", "result.patch")


@dataclass(frozen=True)
class Preparation:
    base_sha: str
    base_tree: str
    seed_sha: str
    seed_tree: str
    metadata: dict
    manifest: dict
    team: dict | None

    @classmethod
    def read(cls, run: Run) -> "Preparation":
        manifest = read_record(run.path / "manifest.json", run.manifest_sha256)
        keys = ("base_sha", "base_tree", "seed_sha", "seed_tree")
        if (
            manifest.get("run_id") != run.run_id
            or manifest.get("schema_version") != 1
            or manifest.get("delivery") != "local"
            or not all(valid_hex(manifest.get(k), 40, 64) for k in keys)
            or not valid_hex(manifest.get("prepare_sha256"), 64)
        ):
            raise ConniveError("run", "Invalid or unsupported project manifest")
        team = None
        if "live" in manifest or "simulation" in manifest:
            if not run.team_sha256 or not run.team_head:
                raise ConniveError("run", "Missing verified team integration")
            team = read_record(run.path / "team.json", run.team_sha256)
            if (
                team.get("run_id") != run.run_id
                or team.get("team_head") != run.team_head
                or team.get("status") != "integrated"
                or team.get("cleanup") != "verified"
            ):
                raise ConniveError("run", "Team evidence does not match the frozen integration")
            if team_profile(manifest).get("supervision") == 1:
                Dispatch(run, manifest).verify_complete(team.get("usage", {}))
        meta = read_record(run.path / "prepare.json", manifest["prepare_sha256"])
        if (
            meta.get("run_id") != run.run_id
            or meta.get("base_sha") != manifest["base_sha"]
            or meta.get("team_base") != manifest["base_sha"]
            or meta.get("connive_files") != [WORKFLOW]
            or meta.get("upstream") != "base.git"
            or meta.get("history") != "full"
        ):
            raise ConniveError("run", "Prepare metadata disagrees with the pinned project")
        return cls(
            base_sha=manifest["base_sha"],
            base_tree=manifest["base_tree"],
            seed_sha=manifest["seed_sha"],
            seed_tree=manifest["seed_tree"],
            metadata=meta,
            manifest=manifest,
            team=team,
        )


def check_paths(changes: list[str]) -> None:
    for path in changes:
        lower = path.lower()
        if lower.startswith((".gitea/workflows/", ".connive/")) or lower in {
            ".gitea",
            ".gitea/workflows",
            ".gitea/codeowners",
            ".connive",
        }:
            raise ConniveError("policy", "Restore protected project and internal CI files before export")
        name = Path(lower).name
        if (
            contains_credential(path)
            or name == ".env"
            or name.startswith(".env.")
            or name.endswith((".pem", ".key"))
        ):
            raise ConniveError("policy", "Remove changes to potential credential files before export")


def check_patch(path: Path) -> None:
    # Context and deleted lines travel with the patch too. Never echo a match.
    with path.open("rb") as stream:
        for line in stream:
            if line.startswith((b"+", b"-", b" ")) and contains_secret_literal(
                line[1:].decode("utf-8", "replace")
            ):
                raise ConniveError(
                    "policy",
                    "Patch may contain credentials. Withheld delivery. Review the changes in a new run",
                )


def freeze(run: Run, prepared: Preparation, scratch: Path) -> str:
    seed = run.path / "_seed"
    if seed.is_symlink() or (seed / ".git").is_symlink() or not (seed / ".git").is_dir():
        raise ConniveError("run", "Missing or unsafe team repository")
    branch = git(seed, "symbolic-ref", "--quiet", "HEAD", message="Check out the team main branch")
    if branch.strip() != b"refs/heads/main" or git(seed, "remote"):
        raise ConniveError("team", "Export requires the local team main branch with no remotes")
    current = inspect_source(seed, "HEAD")
    if current.dirty is not False:
        raise ConniveError("team", "Commit or remove pending team changes and disable custom Git filters")
    head = current.base_sha
    if run.team_head and run.team_head != head:
        raise ConniveError(
            "team", "Team main moved after freeze. Restore the recorded commit before retrying"
        )

    # Fetch the hash, never a moving branch. The hook sees only this scratch repository.
    frozen = stage_commit(seed, head, scratch)
    git(
        frozen,
        "merge-base",
        "--is-ancestor",
        prepared.seed_sha,
        head,
        message="Team main must descend from the prepared seed",
    )
    if (
        commit(frozen, prepared.seed_sha + "^") != prepared.base_sha
        or tree_id(frozen, prepared.seed_sha) != prepared.seed_tree
        or changed_files(frozen, prepared.base_sha, prepared.seed_sha) != [WORKFLOW]
    ):
        raise ConniveError("team", "Prepared seed differs from the recorded base and workflow")
    check_paths(changed_files(frozen, prepared.seed_sha, head))
    run.team_head = head
    run.record("frozen", team_tree=current.tree_id)
    return current.tree_id


def replay_patch(base: Path, prepared: Preparation, scratch: Path) -> str:
    if base.is_symlink() or commit(base, "refs/heads/main") != prepared.base_sha:
        raise ConniveError("replay", "The local base repository no longer points to the pinned commit")
    replay = scratch / "replay"
    git(
        scratch,
        "clone",
        "-q",
        "--no-local",
        "--no-checkout",
        "--single-branch",
        "--no-tags",
        base.as_uri(),
        "replay",
        message="Cannot clone the pinned base for replay",
    )
    git(replay, "remote", "remove", "origin")
    git(replay, "checkout", "-q", "--detach", prepared.base_sha)
    if tree_id(replay, "HEAD") != prepared.base_tree:
        raise ConniveError("replay", "Fresh checkout differs from the recorded base tree")
    patch = scratch / "result.patch"
    if patch.stat().st_size:
        git(
            replay,
            "apply",
            "--index",
            "--binary",
            "--whitespace=nowarn",
            str(patch),
            message="Patch could not be applied to the pinned base",
        )
    return git(replay, "write-tree").decode("ascii").strip()


def verify_delivery(run: Run, prepared: Preparation, team_tree: str, scratch: Path) -> dict:
    write_record(scratch / "prepare.json", prepared.metadata)
    result = invoke_pack(scratch, {"operation": "export"})
    checkout = scratch / "_deliver"
    head = commit(checkout, "HEAD")
    if (
        result.get("mode") != "local"
        or result.get("base_sha") != prepared.base_sha
        or result.get("run_id") != run.run_id
        or result.get("team_head") != run.team_head
        or result.get("head") != head
        or commit(checkout, "HEAD^") != run.team_head
        or changed_files(checkout, "HEAD^", head) != [WORKFLOW]
        or git(checkout, "ls-tree", head, "--", WORKFLOW)
    ):
        raise ConniveError("export", "Export did not remove only the workflow from the frozen team commit")
    git(checkout, "remote", "remove", "origin")
    delivered_tree = tree_id(checkout, head)
    patch = scratch / "result.patch"
    check_patch(patch)
    replay_tree = replay_patch(run.path / "base.git", prepared, scratch)
    if replay_tree != delivered_tree:
        raise ConniveError("replay", "Replayed tree differs from the delivered tree. Patch withheld")
    paths = changed_files(checkout, prepared.base_sha, head)
    if bool(paths) != bool(patch.stat().st_size) or bool(paths) != (delivered_tree != prepared.base_tree):
        raise ConniveError("replay", "Patch size, changed files and delivered tree disagree")
    return {
        "schema_version": 1,
        "run_id": run.run_id,
        "status": "delivered" if paths else "no_changes",
        "mode": "local",
        "base_sha": prepared.base_sha,
        "base_tree": prepared.base_tree,
        "team_head": run.team_head,
        "team_tree": team_tree,
        "delivered_head": head,
        "delivered_tree": delivered_tree,
        "replay_tree": replay_tree,
        "changed_files": paths,
        "patch": "result.patch",
        "patch_sha256": digest(patch),
        "patch_bytes": patch.stat().st_size,
        "reproduction": "debrief.md",
        **({"team_sha256": run.team_sha256} if run.team_sha256 else {}),
        **({"usage_sha256": run.supervision["usage_sha256"]} if "usage_sha256" in run.supervision else {}),
    }


def debrief(result: dict, *, live: bool = False) -> str:
    count = len(result["changed_files"])
    team = ""
    if live:
        team = (
            "Two live workers used a private Gitea repository, Mattermost and the board. "
            "See `team.json` for the review and `usage.jsonl` for provider receipts.\n\n"
        )
    elif "team_sha256" in result:
        team = (
            "Two scripted workers used a private Gitea repository. See `team.json` for "
            "the proposal, review and CI results and `events.jsonl` for the timeline. "
            "The stack was removed before export.\n\n"
        )
    if "usage_sha256" in result and not live:
        team += (
            "The scripted team made no inference calls and spent USD 0 on models. "
            "See `team.json` for simulated charges and `usage.jsonl` for the reservations and receipts.\n\n"
        )
    return f"""# Local patch replay

{team}The team commit is `{result["team_head"]}`. Removing the internal CI workflow
produced `{result["delivered_head"]}`. Replaying {result["patch_bytes"]} bytes
changed {count} {"path" if count == 1 else "paths"} and reproduced the delivered tree.
See `delivery.json` for the file list and object IDs. No correctness tests,
benchmarks or model calls ran during export.

Run the following in the run directory with Python 3.11+ and Git. The empty
patch case checks the original tree directly.

```bash
set -eu
python3 -I -c 'import hashlib, sys; sys.exit(hashlib.file_digest(open("result.patch", "rb"), "sha256").hexdigest() != "{result["patch_sha256"]}")'
replay_git() {{
    env -i PATH="$PATH" HOME=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \\
        GIT_ALLOW_PROTOCOL=file GIT_TEMPLATE_DIR= git -c core.hooksPath=/dev/null "$@"
}}
dest="$(mktemp -d)"
replay_git clone -q --no-local --no-checkout base.git "$dest"
replay_git -C "$dest" remote remove origin
replay_git -C "$dest" checkout -q --detach {result["base_sha"]}
if [ -s result.patch ]; then
    replay_git -C "$dest" apply --index --binary --whitespace=nowarn "$PWD/result.patch"
fi
test "$(replay_git -C "$dest" write-tree)" = "{result["delivered_tree"]}"
echo "Verified replay in $dest"
```
"""


def export_run(directory: Path) -> dict:
    with locked(directory):
        root = directory.resolve()
        run = Run.resume(root)
        with run.operation("exporting"), tempfile.TemporaryDirectory(prefix=".export-", dir=root) as tmp:
            if any(os.path.lexists(root / name) for name in ARTIFACTS):
                raise ConniveError("run", "Existing delivery artifacts found. Refusing to overwrite files")
            prepared = Preparation.read(run)
            scratch = Path(tmp)
            team_tree = freeze(run, prepared, scratch)
            result = verify_delivery(run, prepared, team_tree, scratch)
            write_record(scratch / "delivery.json", result)
            notes = debrief(result, live="live" in prepared.manifest) + export_summary(
                prepared.manifest, prepared.team, result
            )
            (scratch / "debrief.md").write_text(notes, encoding="utf-8")
            # Publish the verified patch last. A handled interruption rolls back
            # only the artifacts this operation moved out of its private workspace.
            moved = []
            try:
                for name in ARTIFACTS:
                    (scratch / name).rename(root / name)
                    moved.append(name)
                run.record(
                    result["status"],
                    delivered_head=result["delivered_head"],
                    delivery_sha256=digest(root / "delivery.json"),
                )
            except (Exception, KeyboardInterrupt):
                for name in reversed(moved):
                    (root / name).rename(scratch / name)
                raise
            return result
