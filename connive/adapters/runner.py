"""Factory and runner for Connive's composable universal ACP adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO

from ..errors import ConniveError
from ..harnesses.presets import find_binary
from ..harnesses.registry import get_harness
from ..harnesses.schema import HarnessSpec
from .acp_passthrough import AcpPassthroughAdapter
from .base import AdapterConfig
from .claude_acp import ClaudeAcpAdapter
from .cli_turn_acp import CliTurnAcpAdapter
from .codex_acp import CodexAcpAdapter
from .pi_rpc_acp import PiRpcAcpAdapter


def adapter_config_from_harness(
    spec: HarnessSpec,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    system_prompt: str | None = None,
    session_dir: Path | None = None,
) -> AdapterConfig:
    resolved_bin = find_binary(spec.binary)
    command = spec.command
    if resolved_bin and command and command[0] == spec.binary:
        command = (resolved_bin, *command[1:])
    return AdapterConfig(
        name=spec.name,
        protocol=spec.protocol,
        command=command,
        cwd=cwd.resolve(),
        env=dict(env or {}),
        model=model or spec.default_model,
        reasoning_effort=reasoning_effort,
        system_prompt=system_prompt,
        session_dir=session_dir,
        version=spec.version or "0.0.0",
    )


def create_adapter(
    config: AdapterConfig,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> Any:
    if config.protocol == "acp":
        return AcpPassthroughAdapter(config, stdin=stdin, stdout=stdout)
    if config.protocol == "codex-app-server":
        return CodexAcpAdapter(config, stdin=stdin, stdout=stdout)
    if config.protocol == "claude-stream-json":
        return ClaudeAcpAdapter(config, stdin=stdin, stdout=stdout)
    if config.protocol == "pi-rpc":
        return PiRpcAcpAdapter(config, stdin=stdin, stdout=stdout)
    if config.protocol == "cli-turn":
        return CliTurnAcpAdapter(config, stdin=stdin, stdout=stdout)
    raise ConniveError("configuration", f"Unsupported adapter protocol: {config.protocol}")


def run_registered_adapter(
    harness_name: str,
    *,
    cwd: Path,
    reg_path: Path | None = None,
    session_file: Path | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    system_prompt_file: Path | None = None,
    session_dir: Path | None = None,
) -> int:
    spec = get_harness(harness_name, reg_path)
    if spec is None:
        raise ConniveError("configuration", f"Harness '{harness_name}' is not registered. Run `connive agents` first")
    env: dict[str, str] = {}
    if session_file is not None:
        env["CONNIVE_SESSION_FILE"] = str(session_file.resolve())
    system_prompt = system_prompt_file.read_text(encoding="utf-8") if system_prompt_file else None
    config = adapter_config_from_harness(
        spec,
        cwd=cwd,
        env=env,
        model=model,
        reasoning_effort=reasoning_effort,
        system_prompt=system_prompt,
        session_dir=session_dir,
    )
    return int(create_adapter(config).run())
