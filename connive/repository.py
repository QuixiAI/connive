"""Read only a committed local revision. Never link objects back to the source."""

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import ConniveError


@dataclass(frozen=True)
class Source:
    base_sha: str
    tree_id: str
    dirty: bool | None
    shallow: bool


def git_environment() -> dict[str, str]:
    """Allow only local transport, without operator credentials, hooks or overrides."""
    binary = shutil.which("git")
    if not binary:
        raise ConniveError("git", "Install Git and make it available on PATH")
    env = {
        "PATH": os.path.dirname(os.path.abspath(binary)) + os.pathsep + os.defpath,
        "HOME": os.devnull,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    settings = {
        "credential.helper": "",
        "core.attributesFile": os.devnull,
        "core.hooksPath": os.devnull,
        "core.fsmonitor": "false",
        "core.autocrlf": "false",
        "commit.gpgSign": "false",
        "gc.auto": "0",
    }
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    for i, (key, value) in enumerate(settings.items()):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def git(repo: Path, *args: str, message: str = "Git operation failed", data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            env=git_environment(),
            capture_output=True,
            input=data,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ConniveError("git", "Cannot run Git. Check the installation and repository access") from None
    if result.returncode:
        # Git errors can contain remote URLs, configuration, paths or file contents.
        raise ConniveError("git", message)
    return result.stdout


def commit(repo: Path, revision: str) -> str:
    sha = git(
        repo,
        "rev-parse",
        "--verify",
        "--end-of-options",
        f"{revision}^{{commit}}",
        message="Cannot resolve revision to a local commit. Check revision and commit the initial tree",
    )
    return sha.decode("ascii").strip()


def tree_id(repo: Path, sha: str) -> str:
    return git(repo, "rev-parse", f"{sha}^{{tree}}").decode("ascii").strip()


def changed_files(repo: Path, before: str, after: str) -> list[str]:
    raw = git(
        repo,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        before,
        after,
        "--",
    )
    return [os.fsdecode(name) for name in raw.split(b"\0") if name]


def inspect_source(path: Path, revision: str) -> Source:
    if not path.is_dir() or not (path / ".git").exists():
        raise ConniveError("repository", "repository must point to the root of a local Git working tree")
    root = git(path, "rev-parse", "--show-toplevel", message="Cannot read repository working tree")
    if Path(os.fsdecode(root.rstrip(b"\n"))).resolve() != path:
        raise ConniveError("repository", "repository must be the Git working tree root")
    # Older Git versions can ignore GIT_CONFIG_COUNT. Fail before status,
    # checkout or commit if the isolation overrides did not take effect.
    config = git(path, "config", "--list", "-z").split(b"\0")
    if b"core.hookspath\n/dev/null" not in config or b"core.fsmonitor\nfalse" not in config:
        raise ConniveError("git", "Git isolation settings unavailable. Use Git 2.31 or later")
    sha = commit(path, revision)
    tree = tree_id(path, sha)
    # Status may execute a locally configured clean filter. In that case skip
    # this informational check. The seed never uses the index or working files.
    # The project pack installs empty filter.lfs commands to disable LFS.
    # Inspect names and values privately. Git config can contain credentials.
    active_filter = any(
        key.lower().startswith(b"filter.")
        and key.lower().endswith((b".process", b".clean", b".smudge"))
        and value
        for key, _, value in (item.partition(b"\n") for item in config)
    )
    dirty = (
        None
        if active_filter
        else bool(
            git(
                path,
                "status",
                "--porcelain",
                "-z",
                "--untracked-files=normal",
                "--ignore-submodules=all",
                "--no-renames",
                message="Cannot inspect the source working tree",
            )
        )
    )
    shallow = git(path, "rev-parse", "--is-shallow-repository").strip() == b"true"
    return Source(sha, tree, dirty, shallow)


def stage_commit(path: Path, sha: str, directory: Path) -> Path:
    """Give the branch-oriented project pack exactly the pinned commit on main."""
    bare = directory / "base.git"
    fmt = "sha256" if len(sha) == 64 else "sha1"
    git(
        directory,
        "init",
        "--quiet",
        "--bare",
        "--initial-branch=main",
        f"--object-format={fmt}",
        "base.git",
        message="Cannot create an isolated Git repository. Check Git support and available space",
    )
    git(
        bare,
        "fetch",
        "--quiet",
        "--no-tags",
        "--update-shallow",
        "--no-recurse-submodules",
        path.as_uri(),
        f"{sha}:refs/heads/main",
        message="Cannot import the pinned commit and its local history",
    )
    if commit(bare, "main") != sha:
        raise ConniveError("repository", "Imported revision differs from the pinned commit")
    return bare


def stage_base(path: Path, source: Source, directory: Path) -> None:
    bare = stage_commit(path, source.base_sha, directory)
    # The hook writes this file before committing it. Never let an ancestor
    # symlink redirect the write, including a dangling link at the file itself.
    workflow = b".gitea/workflows/connive.yml"
    for entry in git(bare, "ls-tree", "-rz", "main").split(b"\0"):
        if not entry:
            continue
        name = entry.split(b"\t", 1)[1].lower()
        if name == workflow or workflow.startswith(name + b"/"):
            raise ConniveError(
                "repository", "The source conflicts with the internal .gitea/workflows/connive.yml path"
            )
