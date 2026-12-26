"""Data model and validation for registered agent harnesses."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from ..config import contains_credential
from ..errors import ConniveError

MCP_SERVER_NAME = "connive-swarm"
SKILL_NAME = "connive-swarm"
SKILL_VERSION = "1"

ProtocolKind = Literal["acp", "codex-app-server", "claude-stream-json", "pi-rpc", "cli-turn"]
ExecutionMode = Literal["host", "container"]
McpStrategy = Literal["cli", "json", "toml", "none"]

PROTOCOL_KINDS: tuple[ProtocolKind, ...] = (
    "acp",
    "codex-app-server",
    "claude-stream-json",
    "pi-rpc",
    "cli-turn",
)
EXECUTION_MODES: tuple[ExecutionMode, ...] = ("host", "container")
MCP_STRATEGIES: tuple[McpStrategy, ...] = ("cli", "json", "toml", "none")

HARNESS_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def validate_harness_name(name: str) -> str:
    if not isinstance(name, str) or not HARNESS_NAME_RE.fullmatch(name.strip()):
        raise ConniveError(
            "configuration",
            "Harness name must start with a lowercase letter and use up to 32 of a-z, 0-9, '-' or '_'",
        )
    return name.strip()


def _clean_text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ConniveError("configuration", f"{label} must be a string")
    text = value.strip()
    if not allow_empty and not text:
        raise ConniveError("configuration", f"{label} must be nonempty")
    if any(ch in text for ch in ("\r", "\n", "\0")):
        raise ConniveError("configuration", f"{label} must be a single line")
    if text and contains_credential(text):
        raise ConniveError(
            "configuration",
            f"Remove credentials from {label}. Authenticate inside the agent harness instead",
        )
    return text


def _clean_command(value: Any, label: str, *, required: bool = True) -> tuple[str, ...]:
    if value is None:
        if required:
            raise ConniveError("configuration", f"{label} must be a nonempty command list")
        return ()
    if not isinstance(value, (list, tuple)):
        raise ConniveError("configuration", f"{label} must be a list of command arguments")
    parts = tuple(_clean_text(item, label) for item in value)
    if required and not parts:
        raise ConniveError("configuration", f"{label} must not be empty")
    return parts


def _clean_paths(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ConniveError("configuration", f"{label} must be a list of paths")
    return tuple(_clean_text(item, label) for item in value)


@dataclass(frozen=True)
class McpInstallSpec:
    """How Connive additively checks, installs, and removes its dormant swarm MCP server."""

    strategy: McpStrategy = "none"
    # For strategy="cli": argv templates using {bin}, {name}, {bridge_cmd} (expanded to argv tokens).
    add_command: tuple[str, ...] = ()
    list_command: tuple[str, ...] = ()
    remove_command: tuple[str, ...] = ()
    # For strategy="json" or "toml": path to the agent harness's MCP config file and top-level key.
    config_path: str | None = None
    servers_key: str = "mcpServers"

    def validate(self) -> McpInstallSpec:
        if self.strategy not in MCP_STRATEGIES:
            raise ConniveError(
                "configuration",
                f"mcp.strategy must be one of {', '.join(MCP_STRATEGIES)}",
            )
        if self.strategy == "cli":
            if not self.add_command:
                raise ConniveError("configuration", "mcp.add_command is required when strategy is 'cli'")
        elif self.strategy in ("json", "toml"):
            if not self.config_path:
                raise ConniveError(
                    "configuration",
                    f"mcp.config_path is required when strategy is '{self.strategy}'",
                )
            _clean_text(self.config_path, "mcp.config_path")
            _clean_text(self.servers_key, "mcp.servers_key")
        for label, cmd in (
            ("mcp.add_command", self.add_command),
            ("mcp.list_command", self.list_command),
            ("mcp.remove_command", self.remove_command),
        ):
            _clean_command(cmd, label, required=False)
        return self

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"strategy": self.strategy}
        if self.add_command:
            data["add_command"] = list(self.add_command)
        if self.list_command:
            data["list_command"] = list(self.list_command)
        if self.remove_command:
            data["remove_command"] = list(self.remove_command)
        if self.config_path is not None:
            data["config_path"] = self.config_path
            data["servers_key"] = self.servers_key
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> McpInstallSpec:
        if raw is None:
            return cls()
        if not isinstance(raw, dict):
            raise ConniveError("configuration", "mcp must be a mapping")
        strategy = raw.get("strategy", "none")
        if strategy not in MCP_STRATEGIES:
            raise ConniveError(
                "configuration",
                f"mcp.strategy must be one of {', '.join(MCP_STRATEGIES)}",
            )
        config_path = raw.get("config_path")
        if config_path is not None:
            config_path = _clean_text(config_path, "mcp.config_path")
        return cls(
            strategy=strategy,
            add_command=_clean_command(raw.get("add_command"), "mcp.add_command", required=False),
            list_command=_clean_command(raw.get("list_command"), "mcp.list_command", required=False),
            remove_command=_clean_command(raw.get("remove_command"), "mcp.remove_command", required=False),
            config_path=config_path,
            servers_key=_clean_text(raw.get("servers_key", "mcpServers"), "mcp.servers_key"),
        ).validate()


@dataclass(frozen=True)
class HarnessSpec:
    """Registered agent harness entry in Connive's Agent Harness Registry."""

    name: str
    preset: str
    display_name: str
    binary: str
    protocol: ProtocolKind
    command: tuple[str, ...]
    execution: ExecutionMode = "host"
    version_command: tuple[str, ...] = ()
    auth_check: tuple[str, ...] = ()
    login_command: tuple[str, ...] = ()
    mcp: McpInstallSpec = field(default_factory=McpInstallSpec)
    skills_dirs: tuple[str, ...] = ("~/.agents/skills",)
    mcp_tool_prefix: str = f"mcp__{MCP_SERVER_NAME}__"
    default_model: str | None = None
    image: str | None = None
    install_command: str | None = None
    docs_url: str | None = None
    # For wrapper presets like ori-<subharness>: records which subharness is wrapped.
    wrapped_preset: str | None = None
    # Non-secret status metadata refreshed by `connive agents add` / `connive agents check`.
    version: str | None = None
    auth_ok: bool | None = None
    mcp_installed: bool | None = None
    skill_version: str | None = None
    probe_ok: bool | None = None
    last_verified_at: str | None = None

    def validate(self) -> HarnessSpec:
        validate_harness_name(self.name)
        _clean_text(self.preset, "preset")
        _clean_text(self.display_name, "display_name")
        _clean_text(self.binary, "binary")
        if self.protocol not in PROTOCOL_KINDS:
            raise ConniveError(
                "configuration",
                f"protocol must be one of {', '.join(PROTOCOL_KINDS)}",
            )
        if self.execution not in EXECUTION_MODES:
            raise ConniveError(
                "configuration",
                f"execution must be one of {', '.join(EXECUTION_MODES)}",
            )
        _clean_command(self.command, "command", required=True)
        _clean_command(self.version_command, "version_command", required=False)
        _clean_command(self.auth_check, "auth_check", required=False)
        _clean_command(self.login_command, "login_command", required=False)
        self.mcp.validate()
        _clean_paths(self.skills_dirs, "skills_dirs")
        _clean_text(self.mcp_tool_prefix, "mcp_tool_prefix", allow_empty=True)
        if self.default_model is not None:
            _clean_text(self.default_model, "default_model")
        if self.image is not None:
            _clean_text(self.image, "image")
        if self.install_command is not None:
            _clean_text(self.install_command, "install_command")
        if self.docs_url is not None:
            _clean_text(self.docs_url, "docs_url")
        if self.wrapped_preset is not None:
            _clean_text(self.wrapped_preset, "wrapped_preset")
        return self

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "preset": self.preset,
            "display_name": self.display_name,
            "binary": self.binary,
            "protocol": self.protocol,
            "command": list(self.command),
            "execution": self.execution,
            "version_command": list(self.version_command),
            "auth_check": list(self.auth_check),
            "login_command": list(self.login_command),
            "mcp": self.mcp.to_dict(),
            "skills_dirs": list(self.skills_dirs),
            "mcp_tool_prefix": self.mcp_tool_prefix,
        }
        for optional in (
            "default_model",
            "image",
            "install_command",
            "docs_url",
            "wrapped_preset",
            "version",
            "auth_ok",
            "mcp_installed",
            "skill_version",
            "probe_ok",
            "last_verified_at",
        ):
            value = getattr(self, optional)
            if value is not None:
                data[optional] = value
        return data

    @classmethod
    def from_dict(cls, raw: Any) -> HarnessSpec:
        if not isinstance(raw, dict):
            raise ConniveError("configuration", "Registered harness entry must be a JSON object")
        name = validate_harness_name(raw.get("name", ""))
        protocol = raw.get("protocol")
        if protocol not in PROTOCOL_KINDS:
            raise ConniveError(
                "configuration",
                f"Harness '{name}' has unsupported protocol; expected one of {', '.join(PROTOCOL_KINDS)}",
            )
        execution = raw.get("execution", "host")
        if execution not in EXECUTION_MODES:
            raise ConniveError(
                "configuration",
                f"Harness '{name}' has unsupported execution mode; expected one of {', '.join(EXECUTION_MODES)}",
            )
        return cls(
            name=name,
            preset=_clean_text(raw.get("preset", "custom"), "preset"),
            display_name=_clean_text(raw.get("display_name", name), "display_name"),
            binary=_clean_text(raw.get("binary", ""), "binary"),
            protocol=protocol,
            command=_clean_command(raw.get("command"), "command", required=True),
            execution=execution,
            version_command=_clean_command(raw.get("version_command"), "version_command", required=False),
            auth_check=_clean_command(raw.get("auth_check"), "auth_check", required=False),
            login_command=_clean_command(raw.get("login_command"), "login_command", required=False),
            mcp=McpInstallSpec.from_dict(raw.get("mcp")),
            skills_dirs=_clean_paths(raw.get("skills_dirs", ("~/.agents/skills",)), "skills_dirs"),
            mcp_tool_prefix=_clean_text(
                raw.get("mcp_tool_prefix", f"mcp__{MCP_SERVER_NAME}__"),
                "mcp_tool_prefix",
                allow_empty=True,
            ),
            default_model=_clean_text(raw["default_model"], "default_model")
            if raw.get("default_model") is not None
            else None,
            image=_clean_text(raw["image"], "image") if raw.get("image") is not None else None,
            install_command=_clean_text(raw["install_command"], "install_command")
            if raw.get("install_command") is not None
            else None,
            docs_url=_clean_text(raw["docs_url"], "docs_url") if raw.get("docs_url") is not None else None,
            wrapped_preset=_clean_text(raw["wrapped_preset"], "wrapped_preset")
            if raw.get("wrapped_preset") is not None
            else None,
            version=str(raw["version"]) if raw.get("version") is not None else None,
            auth_ok=bool(raw["auth_ok"]) if isinstance(raw.get("auth_ok"), bool) else None,
            mcp_installed=bool(raw["mcp_installed"]) if isinstance(raw.get("mcp_installed"), bool) else None,
            skill_version=str(raw["skill_version"]) if raw.get("skill_version") is not None else None,
            probe_ok=bool(raw["probe_ok"]) if isinstance(raw.get("probe_ok"), bool) else None,
            last_verified_at=str(raw["last_verified_at"])
            if raw.get("last_verified_at") is not None
            else None,
        ).validate()


@dataclass(frozen=True)
class CheckOutcome:
    step: str
    status: Literal["passed", "warning", "skipped", "failed"]
    detail: str
    action_taken: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LinkReport:
    spec: HarnessSpec
    checks: tuple[CheckOutcome, ...]
    saved: bool

    @property
    def ok(self) -> bool:
        return all(c.status != "failed" for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "ok": self.ok,
            "saved": self.saved,
            "harness": self.spec.to_dict(),
            "checks": [c.to_dict() for c in self.checks],
        }
