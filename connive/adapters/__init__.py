"""Universal composable ACP adapters for heterogeneous Connive swarms."""

from .acp_passthrough import AcpPassthroughAdapter
from .base import AcpAdapter, AdapterConfig, prompt_blocks_to_text
from .claude_acp import ClaudeAcpAdapter
from .cli_turn_acp import CliTurnAcpAdapter
from .codex_acp import CodexAcpAdapter
from .pi_rpc_acp import PiRpcAcpAdapter
from .runner import adapter_config_from_harness, create_adapter, run_registered_adapter

__all__ = [
    "AcpAdapter",
    "AcpPassthroughAdapter",
    "AdapterConfig",
    "ClaudeAcpAdapter",
    "CliTurnAcpAdapter",
    "CodexAcpAdapter",
    "PiRpcAcpAdapter",
    "adapter_config_from_harness",
    "create_adapter",
    "prompt_blocks_to_text",
    "run_registered_adapter",
]
