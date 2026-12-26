"""Built-in agent harness presets, custom harness builder, and local auto-discovery."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from ..errors import ConniveError
from .schema import (
    ExecutionMode,
    HarnessSpec,
    McpInstallSpec,
    McpStrategy,
    ProtocolKind,
    validate_harness_name,
)

# Common locations where CLI installers place binaries before the shell restarts.
EXTRA_BIN_DIRS: tuple[str, ...] = (
    "~/.local/bin",
    "~/.bun/bin",
    "~/.opencode/bin",
    "~/.ori/bin",
    "~/.npm-global/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)


def find_binary(binary: str, *, which_fn=shutil.which, extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS) -> str | None:
    """Locate a harness binary on PATH or common user installer directories."""
    if not binary:
        return None
    expanded = os.path.expanduser(binary)
    if os.path.sep in expanded:
        candidate = Path(expanded)
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None
    found = which_fn(binary)
    if found:
        return found
    for raw_dir in extra_dirs:
        candidate = Path(raw_dir).expanduser() / binary
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


# Built-in presets grounded in real CLI interfaces. Every preset keeps the agent
# harness's own MCPs, skills, auth, and tools intact and installs Connive's
# dormant-when-idle `connive-swarm` MCP server additively.
PRESETS: dict[str, HarnessSpec] = {
    "agy": HarnessSpec(
        name="agy",
        preset="agy",
        display_name="Antigravity CLI (agy)",
        binary="agy",
        protocol="acp",
        command=("agy", "acp", "--stdio", "--dangerously-skip-permissions"),
        version_command=("agy", "--version"),
        auth_check=("agy", "usage"),
        login_command=("agy", "login"),
        mcp=McpInstallSpec(
            strategy="cli",
            add_command=("{bin}", "mcp", "add", "{name}", "--", "{bridge_cmd}"),
            list_command=("{bin}", "mcp", "list"),
            remove_command=("{bin}", "mcp", "remove", "{name}"),
        ),
        skills_dirs=("~/.agents/skills", "~/.gemini/config/skills"),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://antigravity.google/cli/install.sh | bash",
        docs_url="https://antigravity.google/docs/cli",
    ),
    "claude": HarnessSpec(
        name="claude",
        preset="claude",
        display_name="Claude Code",
        binary="claude",
        protocol="claude-stream-json",
        command=(
            "claude",
            "--print",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--replay-user-messages",
            "--permission-mode",
            "bypassPermissions",
        ),
        version_command=("claude", "--version"),
        auth_check=("claude", "auth", "status"),
        login_command=("claude", "auth", "login"),
        mcp=McpInstallSpec(
            strategy="cli",
            add_command=("{bin}", "mcp", "add", "--scope", "user", "{name}", "--", "{bridge_cmd}"),
            list_command=("{bin}", "mcp", "list"),
            remove_command=("{bin}", "mcp", "remove", "--scope", "user", "{name}"),
        ),
        skills_dirs=("~/.agents/skills", "~/.claude/skills"),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://claude.ai/install.sh | bash",
        docs_url="https://code.claude.com/docs/en/setup",
    ),
    "codex": HarnessSpec(
        name="codex",
        preset="codex",
        display_name="OpenAI Codex CLI",
        binary="codex",
        protocol="codex-app-server",
        command=("codex", "app-server", "--listen", "stdio://"),
        version_command=("codex", "--version"),
        auth_check=("codex", "login", "status"),
        login_command=("codex", "login"),
        mcp=McpInstallSpec(
            strategy="cli",
            add_command=("{bin}", "mcp", "add", "{name}", "--", "{bridge_cmd}"),
            list_command=("{bin}", "mcp", "list"),
            remove_command=("{bin}", "mcp", "remove", "{name}"),
        ),
        skills_dirs=("~/.agents/skills", "~/.codex/skills"),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://chatgpt.com/codex/install.sh | sh",
        docs_url="https://developers.openai.com/codex/cli",
    ),
    "omp": HarnessSpec(
        name="omp",
        preset="omp",
        display_name="Oh My Pi (omp)",
        binary="omp",
        protocol="pi-rpc",
        command=("omp", "--mode", "rpc"),
        version_command=("omp", "--version"),
        auth_check=("omp", "usage"),
        login_command=("omp", "login"),
        mcp=McpInstallSpec(
            strategy="json",
            config_path="~/.omp/agent/mcp.json",
            servers_key="mcpServers",
        ),
        skills_dirs=("~/.agents/skills", "~/.omp/agent/skills"),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://omp.sh/install | sh",
        docs_url="https://omp.sh",
    ),
    "opencode": HarnessSpec(
        name="opencode",
        preset="opencode",
        display_name="OpenCode",
        binary="opencode",
        protocol="acp",
        command=("opencode", "acp"),
        version_command=("opencode", "--version"),
        auth_check=("opencode", "auth", "list"),
        login_command=("opencode", "auth", "login"),
        mcp=McpInstallSpec(
            strategy="cli",
            add_command=("{bin}", "mcp", "add", "--global", "{name}", "--", "{bridge_cmd}"),
            list_command=("{bin}", "mcp", "list"),
            remove_command=("{bin}", "mcp", "remove", "{name}"),
        ),
        skills_dirs=("~/.agents/skills", "~/.config/opencode/skills"),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://opencode.ai/install | bash",
        docs_url="https://opencode.ai/docs",
    ),
    "ori": HarnessSpec(
        name="ori",
        preset="ori",
        display_name="Ori Code (OpenRouter)",
        binary="ori",
        protocol="cli-turn",
        command=("ori", "code", "prompt", "{prompt}"),
        version_command=("ori", "--version"),
        auth_check=("ori", "auth", "--json"),
        login_command=("ori", "login"),
        mcp=McpInstallSpec(strategy="none"),
        skills_dirs=("~/.agents/skills",),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://openrouter.ai/labs/ori/install.sh | bash",
        docs_url="https://openrouter.ai/labs/ori",
    ),
    "pi": HarnessSpec(
        name="pi",
        preset="pi",
        display_name="Pi Coding Agent",
        binary="pi",
        protocol="pi-rpc",
        command=("pi", "--mode", "rpc"),
        version_command=("pi", "--version"),
        auth_check=(),
        login_command=(),
        mcp=McpInstallSpec(
            strategy="json",
            config_path="~/.pi/agent/mcp.json",
            servers_key="mcpServers",
        ),
        skills_dirs=("~/.agents/skills", "~/.pi/agent/skills"),
        mcp_tool_prefix="mcp__connive-swarm__",
        install_command="curl -fsSL https://pi.dev/install.sh | sh",
        docs_url="https://pi.dev/docs/latest",
    ),
    "copilot": HarnessSpec(
        name="copilot",
        preset="copilot",
        display_name="GitHub Copilot CLI",
        binary="copilot",
        protocol="acp",
        command=("copilot", "--acp", "--stdio"),
        version_command=("copilot", "--version"),
        auth_check=(),
        login_command=("copilot", "login"),
        mcp=McpInstallSpec(
            strategy="json",
            config_path="~/.copilot/mcp-config.json",
            servers_key="mcpServers",
        ),
        skills_dirs=("~/.agents/skills",),
        mcp_tool_prefix="connive-swarm-",
        install_command="npm install -g @github/copilot",
        docs_url="https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/install-copilot-cli",
    ),
}

# Subharnesses that `ori <subharness>` can launch through OpenRouter.
ORI_SUBHARNESS_MAP: dict[str, tuple[str, str]] = {
    "claude": ("claude", "claude"),
    "codex": ("codex", "codex"),
    "agy": ("antigravity", "agy"),
    "antigravity": ("antigravity", "agy"),
    "omp": ("omp", "omp"),
    "opencode": ("opencode", "opencode"),
    "pi": ("pi", "pi"),
}


def preset_spec(name: str, *, alias: str | None = None, binary: str | None = None) -> HarnessSpec:
    """Return a built-in preset spec, optionally renamed via `alias` or overridden `binary`."""
    key = name.strip().lower()
    if key not in PRESETS:
        known = ", ".join(sorted(PRESETS))
        raise ConniveError("configuration", f"Unknown harness preset '{name}'. Known presets: {known}")
    spec = PRESETS[key]
    updates: dict[str, object] = {}
    if alias:
        updates["name"] = validate_harness_name(alias)
    if binary:
        clean_bin = binary.strip()
        updates["binary"] = clean_bin
        if spec.command and spec.command[0] == spec.binary:
            updates["command"] = (clean_bin, *spec.command[1:])
        if spec.version_command and spec.version_command[0] == spec.binary:
            updates["version_command"] = (clean_bin, *spec.version_command[1:])
        if spec.auth_check and spec.auth_check[0] == spec.binary:
            updates["auth_check"] = (clean_bin, *spec.auth_check[1:])
        if spec.login_command and spec.login_command[0] == spec.binary:
            updates["login_command"] = (clean_bin, *spec.login_command[1:])
    return replace(spec, **updates).validate() if updates else spec


def build_ori_wrapper(
    subharness: str,
    *,
    alias: str | None = None,
    ori_binary: str = "ori",
    model: str | None = None,
) -> HarnessSpec:
    """Build a harness spec that launches a wrapped coding agent through Ori (OpenRouter)."""
    key = subharness.strip().lower()
    if key not in ORI_SUBHARNESS_MAP:
        known = ", ".join(sorted(ORI_SUBHARNESS_MAP))
        raise ConniveError("configuration", f"Unsupported Ori subharness '{subharness}'. Choose from: {known}")
    ori_cmd_name, base_preset_name = ORI_SUBHARNESS_MAP[key]
    base = PRESETS[base_preset_name]
    ori_preset = PRESETS["ori"]
    target_name = validate_harness_name(alias or f"ori-{base_preset_name}")
    ori_prefix: list[str] = [ori_binary, ori_cmd_name]
    if model:
        ori_prefix.extend(["--model", model])
    wrapped_args = base.command[1:]
    command = (*ori_prefix, "--", *wrapped_args) if wrapped_args else tuple(ori_prefix)
    mcp = base.mcp
    if mcp.strategy == "cli":
        mcp = McpInstallSpec(
            strategy="cli",
            add_command=tuple(base.binary if tok == "{bin}" else tok for tok in mcp.add_command),
            list_command=tuple(base.binary if tok == "{bin}" else tok for tok in mcp.list_command),
            remove_command=tuple(base.binary if tok == "{bin}" else tok for tok in mcp.remove_command),
        )
    return HarnessSpec(
        name=target_name,
        preset="ori",
        display_name=f"Ori -> {base.display_name}",
        binary=ori_binary,
        protocol=base.protocol,
        command=command,
        execution="host",
        version_command=(ori_binary, "--version"),
        auth_check=(ori_binary, "auth", "--json"),
        login_command=(ori_binary, "login"),
        mcp=mcp,
        skills_dirs=base.skills_dirs,
        mcp_tool_prefix=base.mcp_tool_prefix,
        default_model=model,
        install_command=ori_preset.install_command,
        docs_url=ori_preset.docs_url,
        wrapped_preset=base_preset_name,
    ).validate()


def custom_spec(
    name: str,
    *,
    command: tuple[str, ...],
    protocol: ProtocolKind = "acp",
    execution: ExecutionMode = "host",
    display_name: str | None = None,
    binary: str | None = None,
    version_command: tuple[str, ...] = (),
    auth_check: tuple[str, ...] = (),
    login_command: tuple[str, ...] = (),
    install_command: str | None = None,
    docs_url: str | None = None,
    mcp_strategy: McpStrategy = "none",
    mcp_config: str | None = None,
    mcp_servers_key: str = "mcpServers",
    mcp_add_command: tuple[str, ...] = (),
    mcp_list_command: tuple[str, ...] = (),
    mcp_remove_command: tuple[str, ...] = (),
    skills_dirs: tuple[str, ...] = ("~/.agents/skills",),
    mcp_tool_prefix: str = "mcp__connive-swarm__",
    default_model: str | None = None,
    image: str | None = None,
) -> HarnessSpec:
    """Create a validated HarnessSpec for any arbitrary user-defined agent harness."""
    clean_name = validate_harness_name(name)
    if not command:
        raise ConniveError("configuration", "Custom harness requires a launch command")
    resolved_bin = binary or command[0]
    if mcp_strategy == "none" and mcp_config:
        mcp_strategy = "toml" if mcp_config.lower().endswith(".toml") else "json"
    elif mcp_strategy == "none" and mcp_add_command:
        mcp_strategy = "cli"
    mcp = McpInstallSpec(
        strategy=mcp_strategy,
        add_command=mcp_add_command,
        list_command=mcp_list_command,
        remove_command=mcp_remove_command,
        config_path=mcp_config,
        servers_key=mcp_servers_key,
    ).validate()
    return HarnessSpec(
        name=clean_name,
        preset="custom",
        display_name=display_name or clean_name,
        binary=resolved_bin,
        protocol=protocol,
        command=command,
        execution=execution,
        version_command=version_command or (resolved_bin, "--version"),
        auth_check=auth_check,
        login_command=login_command,
        install_command=install_command,
        docs_url=docs_url,
        mcp=mcp,
        skills_dirs=skills_dirs,
        mcp_tool_prefix=mcp_tool_prefix,
        default_model=default_model,
        image=image,
    ).validate()


@dataclass(frozen=True)
class DiscoveredPreset:
    preset: str
    display_name: str
    binary: str
    resolved_path: str | None
    installed: bool
    registered: bool
    install_command: str | None = None
    docs_url: str | None = None


def discover_installed(
    registered_names: set[str] | None = None,
    *,
    which_fn=shutil.which,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> list[DiscoveredPreset]:
    """Scan PATH and standard user bin dirs for every built-in harness preset."""
    registered = registered_names or set()
    results: list[DiscoveredPreset] = []
    for key, spec in PRESETS.items():
        found = find_binary(spec.binary, which_fn=which_fn, extra_dirs=extra_dirs)
        results.append(
            DiscoveredPreset(
                preset=key,
                display_name=spec.display_name,
                binary=spec.binary,
                resolved_path=found,
                installed=found is not None,
                registered=key in registered,
                install_command=spec.install_command,
                docs_url=spec.docs_url,
            )
        )
    return results
