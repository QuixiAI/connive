"""Direct stdio ACP passthrough adapter (agy, opencode, copilot, custom ACP harnesses)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import BinaryIO

from .base import AdapterConfig, close_process, merged_env


class AcpPassthroughAdapter:
    """Proxy standard JSON-RPC ACP transparently to a native ACP-speaking agent harness.

    Preserves all native MCPs, skills, tools, and auth of the underlying harness while
    optionally prepending the swarm role prompt on the first prompt of a new session.
    """

    def __init__(
        self,
        config: AdapterConfig,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ):
        self.config = config
        self._stdin = stdin if stdin is not None else sys.stdin.buffer
        self._stdout = stdout if stdout is not None else sys.stdout.buffer
        self.process: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._injected_system_prompt = False

    def _maybe_inject_system_prompt(self, raw_line: bytes) -> bytes:
        if self._injected_system_prompt or not self.config.system_prompt:
            return raw_line
        try:
            msg = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return raw_line
        if not isinstance(msg, dict) or msg.get("method") != "session/prompt":
            return raw_line
        params = msg.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("prompt"), list):
            return raw_line
        self._injected_system_prompt = True
        updated = {
            **msg,
            "params": {
                **params,
                "prompt": [{"type": "text", "text": self.config.system_prompt}, *params["prompt"]],
            },
        }
        return (json.dumps(updated, separators=(",", ":")) + "\n").encode("utf-8")

    def _pump_stdout(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            for line in self.process.stdout:
                self._stdout.write(line)
                self._stdout.flush()
        except OSError:
            pass

    def run(self) -> int:
        self.process = subprocess.Popen(
            list(self.config.command),
            cwd=str(self.config.cwd),
            env=merged_env(self.config.env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
        )
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._reader.start()
        try:
            assert self.process.stdin is not None
            for raw_line in self._stdin:
                if not raw_line.strip():
                    continue
                payload = self._maybe_inject_system_prompt(raw_line)
                if not payload.endswith(b"\n"):
                    payload += b"\n"
                self.process.stdin.write(payload)
                self.process.stdin.flush()
        except OSError:
            pass
        finally:
            close_process(self.process, self._reader)
        return self.process.returncode or 0
