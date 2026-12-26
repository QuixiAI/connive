"""Additive MCP server and skill provisioning for registered agent harnesses."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .presets import find_binary
from .schema import MCP_SERVER_NAME, SKILL_NAME, SKILL_VERSION, CheckOutcome, HarnessSpec

SubprocessRunner = Callable[..., subprocess.CompletedProcess]

SKILL_ASSET_PATH = Path(__file__).resolve().parent / "assets" / SKILL_NAME / "SKILL.md"
_TOML_BLOCK_START = f"# >>> connive:{MCP_SERVER_NAME} >>>"
_TOML_BLOCK_END = f"# <<< connive:{MCP_SERVER_NAME} <<<"


def _default_run(
    argv: list[str],
    *,
    capture_output: bool = True,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        text=True,
        capture_output=capture_output,
        timeout=timeout,
        check=False,
    )


def resolve_bridge_command(*, which_fn=shutil.which) -> tuple[str, ...]:
    """Resolve the executable command that starts `connive mcp-bridge`."""
    override = os.environ.get("CONNIVE_BIN", "").strip()
    if override:
        return (override, "mcp-bridge")
    found = which_fn("connive")
    if found:
        return (found, "mcp-bridge")
    # Works reliably even from an unactivated venv or source checkout.
    venv_connive = Path(sys.executable).resolve().parent / "connive"
    if venv_connive.is_file() and os.access(venv_connive, os.X_OK):
        return (str(venv_connive), "mcp-bridge")
    return (sys.executable, "-m", "connive", "mcp-bridge")


def _expand_cli_template(
    template: tuple[str, ...],
    *,
    binary: str,
    bridge_cmd: tuple[str, ...],
) -> list[str]:
    expanded: list[str] = []
    for token in template:
        if token == "{bin}":
            expanded.append(binary)
        elif token == "{name}":
            expanded.append(MCP_SERVER_NAME)
        elif token == "{bridge_cmd}":
            expanded.extend(bridge_cmd)
        else:
            expanded.append(token)
    return expanded


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _mcp_server_entry(bridge_cmd: tuple[str, ...]) -> dict[str, Any]:
    return {
        "type": "stdio",
        "command": bridge_cmd[0],
        "args": list(bridge_cmd[1:]),
    }


def _mcp_cli_binary(spec: HarnessSpec, resolved_bin: str | None) -> str:
    # For wrapper specs (like ori-claude), `spec.mcp.add_command[0]` already names the
    # underlying binary (`claude`), while non-wrapper specs use `{bin}`.
    first = spec.mcp.add_command[0] if spec.mcp.add_command else spec.binary
    if first == "{bin}":
        return resolved_bin or spec.binary
    return find_binary(first) or first


def check_mcp_installed(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    runner: SubprocessRunner = _default_run,
) -> CheckOutcome:
    """Check whether `connive-swarm` MCP is registered in the agent harness."""
    mcp = spec.mcp
    if mcp.strategy == "none":
        return CheckOutcome("mcp", "skipped", "Harness does not require global MCP registration")

    if mcp.strategy == "json":
        assert mcp.config_path is not None
        path = Path(mcp.config_path).expanduser()
        if not path.is_file():
            return CheckOutcome("mcp", "failed", f"Missing MCP config file {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return CheckOutcome("mcp", "failed", f"Cannot parse MCP config {path}: {exc}")
        servers = data.get(mcp.servers_key) if isinstance(data, dict) else None
        if isinstance(servers, dict) and MCP_SERVER_NAME in servers:
            return CheckOutcome("mcp", "passed", f"{MCP_SERVER_NAME} configured in {path}")
        return CheckOutcome("mcp", "failed", f"{MCP_SERVER_NAME} is not registered in {path}")

    if mcp.strategy == "toml":
        assert mcp.config_path is not None
        path = Path(mcp.config_path).expanduser()
        if not path.is_file():
            return CheckOutcome("mcp", "failed", f"Missing TOML config file {path}")
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return CheckOutcome("mcp", "failed", f"Cannot parse TOML config {path}: {exc}")
        servers = data.get(mcp.servers_key) if isinstance(data, dict) else None
        if isinstance(servers, dict) and MCP_SERVER_NAME in servers:
            return CheckOutcome("mcp", "passed", f"{MCP_SERVER_NAME} configured in {path}")
        return CheckOutcome("mcp", "failed", f"{MCP_SERVER_NAME} is not registered in {path}")

    # strategy == "cli"
    if not mcp.list_command:
        return CheckOutcome("mcp", "skipped", "No MCP list command configured to verify registration")
    cli_bin = _mcp_cli_binary(spec, resolved_bin)
    argv = _expand_cli_template(mcp.list_command, binary=cli_bin, bridge_cmd=())
    try:
        result = runner(argv, capture_output=True, timeout=20.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckOutcome("mcp", "failed", f"Cannot inspect MCP servers via `{argv[0]}`: {exc}")
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    if result.returncode == 0 and re.search(rf"(?<![\w-]){re.escape(MCP_SERVER_NAME)}(?![\w-])", output):
        return CheckOutcome("mcp", "passed", f"{MCP_SERVER_NAME} registered via `{cli_bin} mcp`")
    if result.returncode != 0:
        snippet = (result.stderr or result.stdout or f"exit {result.returncode}").strip().splitlines()[0]
        return CheckOutcome("mcp", "failed", f"MCP list failed ({snippet[:120]})")
    return CheckOutcome("mcp", "failed", f"{MCP_SERVER_NAME} is not registered in {spec.display_name}")


def _upsert_json_mcp(path: Path, servers_key: str, bridge_cmd: tuple[str, ...]) -> None:
    if path.is_file():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict):
            raise ValueError(f"Expected JSON object in {path}")
    else:
        existing = {}
    servers = existing.get(servers_key)
    if servers is None:
        servers = {}
        existing[servers_key] = servers
    if not isinstance(servers, dict):
        raise TypeError(f"Expected '{servers_key}' to be an object in {path}")
    servers[MCP_SERVER_NAME] = _mcp_server_entry(bridge_cmd)
    _atomic_write_text(path, json.dumps(existing, indent=2) + "\n", mode=0o600)


def _remove_json_mcp(path: Path, servers_key: str) -> bool:
    if not path.is_file():
        return False
    existing = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(existing, dict):
        return False
    servers = existing.get(servers_key)
    if not isinstance(servers, dict) or MCP_SERVER_NAME not in servers:
        return False
    del servers[MCP_SERVER_NAME]
    _atomic_write_text(path, json.dumps(existing, indent=2) + "\n", mode=0o600)
    return True


def _render_toml_block(servers_key: str, bridge_cmd: tuple[str, ...]) -> str:
    cmd = json.dumps(bridge_cmd[0])
    args = ", ".join(json.dumps(part) for part in bridge_cmd[1:])
    return (
        f"{_TOML_BLOCK_START}\n"
        f"[{servers_key}.{json.dumps(MCP_SERVER_NAME)}]\n"
        f"command = {cmd}\n"
        f"args = [{args}]\n"
        f"{_TOML_BLOCK_END}\n"
    )


def _upsert_toml_mcp(path: Path, servers_key: str, bridge_cmd: tuple[str, ...]) -> None:
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    block = _render_toml_block(servers_key, bridge_cmd)
    pattern = re.compile(
        rf"{re.escape(_TOML_BLOCK_START)}.*?{re.escape(_TOML_BLOCK_END)}\n?",
        flags=re.DOTALL,
    )
    if pattern.search(existing):
        updated = pattern.sub(block, existing, count=1)
    else:
        sep = "\n" if existing and not existing.endswith("\n") else ""
        blank = "\n" if existing.strip() else ""
        updated = f"{existing}{sep}{blank}{block}"
    # Validate result parses as valid TOML before touching disk.
    tomllib.loads(updated)
    _atomic_write_text(path, updated, mode=0o600)


def _remove_toml_mcp(path: Path) -> bool:
    if not path.is_file():
        return False
    existing = path.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"\n?{re.escape(_TOML_BLOCK_START)}.*?{re.escape(_TOML_BLOCK_END)}\n?",
        flags=re.DOTALL,
    )
    updated, count = pattern.subn("\n", existing)
    if count == 0:
        return False
    _atomic_write_text(path, updated.lstrip("\n"), mode=0o600)
    return True


def ensure_mcp_installed(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    bridge_cmd: tuple[str, ...] | None = None,
    runner: SubprocessRunner = _default_run,
) -> CheckOutcome:
    """Idempotently install Connive's dormant swarm MCP server additively into the harness."""
    mcp = spec.mcp
    if mcp.strategy == "none":
        return CheckOutcome("mcp", "skipped", "Harness does not require global MCP registration")

    current = check_mcp_installed(spec, resolved_bin=resolved_bin, runner=runner)
    if current.status == "passed":
        return current

    resolved_bridge = bridge_cmd or resolve_bridge_command()
    if mcp.strategy == "json":
        assert mcp.config_path is not None
        path = Path(mcp.config_path).expanduser()
        try:
            _upsert_json_mcp(path, mcp.servers_key, resolved_bridge)
        except (OSError, ValueError) as exc:
            return CheckOutcome("mcp", "failed", f"Failed to update {path}: {exc}")
        return CheckOutcome(
            "mcp",
            "passed",
            f"Installed {MCP_SERVER_NAME} MCP into {path}",
            action_taken=f"installed_mcp:{path}",
        )

    if mcp.strategy == "toml":
        assert mcp.config_path is not None
        path = Path(mcp.config_path).expanduser()
        try:
            _upsert_toml_mcp(path, mcp.servers_key, resolved_bridge)
        except (OSError, ValueError) as exc:
            return CheckOutcome("mcp", "failed", f"Failed to update {path}: {exc}")
        return CheckOutcome(
            "mcp",
            "passed",
            f"Installed {MCP_SERVER_NAME} MCP into {path}",
            action_taken=f"installed_mcp:{path}",
        )

    # strategy == "cli"
    cli_bin = _mcp_cli_binary(spec, resolved_bin)
    argv = _expand_cli_template(mcp.add_command, binary=cli_bin, bridge_cmd=resolved_bridge)
    try:
        result = runner(argv, capture_output=True, timeout=30.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckOutcome("mcp", "failed", f"Failed to run MCP installer `{argv[0]}`: {exc}")
    if result.returncode != 0:
        snippet = (result.stderr or result.stdout or f"exit {result.returncode}").strip().splitlines()[0]
        return CheckOutcome("mcp", "failed", f"MCP install command failed: {snippet[:160]}")
    return CheckOutcome(
        "mcp",
        "passed",
        f"Installed {MCP_SERVER_NAME} MCP via `{cli_bin} mcp add`",
        action_taken=f"installed_mcp:{cli_bin}",
    )


def uninstall_mcp(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    runner: SubprocessRunner = _default_run,
) -> CheckOutcome:
    """Remove Connive's swarm MCP entry without disturbing any user-configured MCPs."""
    mcp = spec.mcp
    if mcp.strategy == "none":
        return CheckOutcome("mcp", "skipped", "No global MCP entry to remove")
    if mcp.strategy == "json":
        assert mcp.config_path is not None
        path = Path(mcp.config_path).expanduser()
        try:
            removed = _remove_json_mcp(path, mcp.servers_key)
        except (OSError, ValueError) as exc:
            return CheckOutcome("mcp", "failed", f"Failed to remove MCP from {path}: {exc}")
        return CheckOutcome(
            "mcp",
            "passed",
            f"Removed {MCP_SERVER_NAME} from {path}" if removed else f"{MCP_SERVER_NAME} was not present in {path}",
            action_taken="removed_mcp" if removed else None,
        )
    if mcp.strategy == "toml":
        assert mcp.config_path is not None
        path = Path(mcp.config_path).expanduser()
        try:
            removed = _remove_toml_mcp(path)
        except OSError as exc:
            return CheckOutcome("mcp", "failed", f"Failed to remove MCP from {path}: {exc}")
        return CheckOutcome(
            "mcp",
            "passed",
            f"Removed {MCP_SERVER_NAME} from {path}" if removed else f"{MCP_SERVER_NAME} was not present in {path}",
            action_taken="removed_mcp" if removed else None,
        )
    if not mcp.remove_command:
        return CheckOutcome("mcp", "skipped", "No MCP remove command configured")
    cli_bin = _mcp_cli_binary(spec, resolved_bin)
    argv = _expand_cli_template(mcp.remove_command, binary=cli_bin, bridge_cmd=())
    try:
        result = runner(argv, capture_output=True, timeout=20.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckOutcome("mcp", "failed", f"MCP remove command failed: {exc}")
    if result.returncode != 0:
        return CheckOutcome("mcp", "warning", f"MCP remove exited {result.returncode} (may already be absent)")
    return CheckOutcome(
        "mcp",
        "passed",
        f"Removed {MCP_SERVER_NAME} via `{cli_bin} mcp remove`",
        action_taken="removed_mcp",
    )


def _installed_skill_version(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"^connive-skill-version:\s*([A-Za-z0-9._-]+)\s*$", text, flags=re.MULTILINE)
    return match.group(1) if match else "unknown"


def _skill_targets(spec: HarnessSpec) -> list[Path]:
    seen: set[Path] = set()
    targets: list[Path] = []
    for raw_dir in spec.skills_dirs:
        resolved = Path(raw_dir).expanduser().resolve() / SKILL_NAME / "SKILL.md"
        if resolved not in seen:
            seen.add(resolved)
            targets.append(resolved)
    return targets


def check_skill_installed(spec: HarnessSpec) -> CheckOutcome:
    """Check whether the current version of `connive-swarm/SKILL.md` is installed."""
    targets = _skill_targets(spec)
    if not targets:
        return CheckOutcome("skill", "skipped", "No skill directories configured")
    missing = [str(p) for p in targets if _installed_skill_version(p) != SKILL_VERSION]
    if not missing:
        return CheckOutcome("skill", "passed", f"{SKILL_NAME} skill v{SKILL_VERSION} installed")
    return CheckOutcome("skill", "failed", f"{SKILL_NAME} skill missing or outdated in {', '.join(missing)}")


def ensure_skill_installed(spec: HarnessSpec) -> CheckOutcome:
    """Install or update `connive-swarm/SKILL.md` additively across the harness's skill dirs."""
    targets = _skill_targets(spec)
    if not targets:
        return CheckOutcome("skill", "skipped", "No skill directories configured")
    content = SKILL_ASSET_PATH.read_text(encoding="utf-8")
    updated: list[str] = []
    for target in targets:
        if _installed_skill_version(target) == SKILL_VERSION:
            continue
        try:
            _atomic_write_text(target, content, mode=0o644)
        except OSError as exc:
            return CheckOutcome("skill", "failed", f"Failed to install skill at {target}: {exc}")
        updated.append(str(target))
    if updated:
        return CheckOutcome(
            "skill",
            "passed",
            f"Installed {SKILL_NAME} skill v{SKILL_VERSION} ({len(updated)} location(s))",
            action_taken=f"installed_skill:{','.join(updated)}",
        )
    return CheckOutcome("skill", "passed", f"{SKILL_NAME} skill v{SKILL_VERSION} already up to date")


def uninstall_skill(spec: HarnessSpec) -> CheckOutcome:
    """Remove Connive's skill file without touching any user skills."""
    removed = 0
    for target in _skill_targets(spec):
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)
            try:
                target.parent.rmdir()
            except OSError:
                pass
            removed += 1
    return CheckOutcome(
        "skill",
        "passed",
        f"Removed {SKILL_NAME} skill from {removed} location(s)" if removed else f"{SKILL_NAME} skill was not installed",
        action_taken="removed_skill" if removed else None,
    )
