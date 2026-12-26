"""Universal one-shot CLI-turn -> ACP fallback adapter (ori code prompt, custom CLIs)."""

from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, BinaryIO

from .base import AcpAdapter, AdapterConfig, close_process, merged_env, prompt_blocks_to_text


class CliTurnAcpAdapter(AcpAdapter):
    """Run any non-ACP/non-RPC CLI harness one turn per `session/prompt`."""

    def __init__(
        self,
        config: AdapterConfig,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ):
        super().__init__(config, stdin=stdin, stdout=stdout)
        self.cwd: Path = config.cwd
        self.active_process: subprocess.Popen[bytes] | None = None
        self._sent_system_prompt = False

    def open_session(self, parameters: dict[str, Any], *, load: bool = False) -> dict[str, Any]:
        self.cwd = Path(parameters.get("cwd") or self.config.cwd).resolve()
        self.session_id = str(parameters["sessionId"]) if load else str(uuid.uuid4())
        self._sent_system_prompt = load
        return {} if load else {"sessionId": self.session_id}

    def _render_command(self, text: str) -> tuple[list[str], bool]:
        """Substitute `{prompt}`, `{session_id}`, `{cwd}`; returns (argv, send_on_stdin)."""
        uses_placeholder = any("{prompt}" in tok for tok in self.config.command)
        argv: list[str] = []
        for token in self.config.command:
            rendered = (
                token.replace("{prompt}", text)
                .replace("{session_id}", self.session_id or "")
                .replace("{cwd}", str(self.cwd))
            )
            argv.append(rendered)
        return argv, not uses_placeholder

    def prompt(self, identifier: Any, parameters: dict[str, Any]) -> None:
        failure: str | None = None
        stop_reason = "end_turn"
        try:
            if parameters.get("sessionId") != self.session_id:
                raise ValueError(f"Unknown {self.config.name} session")
            text = prompt_blocks_to_text(list(parameters.get("prompt") or []))
            if self.config.system_prompt and not self._sent_system_prompt:
                text = f"{self.config.system_prompt}\n\n{text}" if text else self.config.system_prompt
                self._sent_system_prompt = True
            argv, pipe_prompt = self._render_command(text)
            with self.submission:
                if self.cancelled.is_set():
                    self.finished.set()
                else:
                    self.active_process = subprocess.Popen(
                        argv,
                        cwd=str(self.cwd),
                        env=merged_env(self.config.env),
                        stdin=subprocess.PIPE if pipe_prompt else subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=sys.stderr,
                    )
            proc = self.active_process
            if proc is not None:
                if pipe_prompt and proc.stdin is not None:
                    proc.stdin.write((text + "\n").encode("utf-8"))
                    proc.stdin.close()
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    chunk = raw_line.decode("utf-8", errors="replace")
                    self.update(
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": chunk},
                        }
                    )
                code = proc.wait()
                if code != 0 and not self.cancelled.is_set():
                    raise RuntimeError(f"{self.config.name} exited with status {code}")
            stop_reason = "cancelled" if self.cancelled.is_set() else "end_turn"
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            failure = str(exc)
        finally:
            close_process(self.active_process)
            self.active_process = None
            self.prompt_active = False
            self.operation.release()
        if failure is not None:
            self.error(identifier, failure)
        else:
            self.result(identifier, {"stopReason": stop_reason})

    def cancel(self, parameters: dict[str, Any]) -> None:
        if self.prompt_active and parameters.get("sessionId") == self.session_id:
            self.cancelled.set()
            with self.submission:
                if self.active_process is not None:
                    try:
                        self.active_process.terminate()
                    except OSError:
                        pass

    def close(self) -> None:
        close_process(self.active_process)
        self.active_process = None
