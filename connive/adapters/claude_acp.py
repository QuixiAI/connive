"""Composable Claude Code stream-json -> ACP adapter (preserves user MCPs, skills & tools)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, BinaryIO

from .base import AcpAdapter, AdapterConfig, close_process, merged_env


class ClaudeAcpAdapter(AcpAdapter):
    """Composable Claude Code adapter that avoids `--strict-mcp-config` and hardcoded `--tools`."""

    def __init__(
        self,
        config: AdapterConfig,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ):
        super().__init__(config, stdin=stdin, stdout=stdout)
        self.process: subprocess.Popen[bytes] | None = None
        self.reader: threading.Thread | None = None
        self.native_writer = threading.Lock()
        self.awaited: str | None = None
        self.turn_started = False
        self.replaying: bool | None = None
        self.closing = False

    def _write_native(self, value: dict[str, Any]) -> None:
        with self.native_writer:
            if self.process is None or self.process.poll() is not None or self.process.stdin is None:
                raise RuntimeError("Claude Code has exited")
            self.process.stdin.write((json.dumps(value) + "\n").encode("utf-8"))
            self.process.stdin.flush()

    def _build_command(self, *, resume: bool) -> list[str]:
        cmd = list(self.config.command)
        if self.config.model and "--model" not in cmd:
            cmd.extend(["--model", self.config.model])
        if self.config.reasoning_effort and "--effort" not in cmd:
            cmd.extend(["--effort", self.config.reasoning_effort])
        if self.config.system_prompt and "--append-system-prompt" not in cmd:
            cmd.extend(["--append-system-prompt", self.config.system_prompt])
        assert self.session_id is not None
        cmd.extend(["--resume" if resume else "--session-id", self.session_id])
        return cmd

    def _start_native(self, cwd: Path, *, resume: bool) -> None:
        self.closing = False
        self.process = subprocess.Popen(
            self._build_command(resume=resume),
            cwd=str(cwd),
            env=merged_env(self.config.env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
        )
        self.reader = threading.Thread(target=self._read_native, daemon=True)
        self.reader.start()

    def _read_native(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            for raw_line in self.process.stdout:
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    event = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "user" and event.get("isReplay"):
                    self.replaying = True
                    if self.prompt_active and event.get("uuid") == self.awaited:
                        self.turn_started = True
                        if self.cancelled.is_set():
                            self._interrupt()
                    continue
                if not self.prompt_active or (self.replaying and not self.turn_started):
                    continue
                if kind == "assistant":
                    for block in (event.get("message") or {}).get("content") or []:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "text":
                            self.update(
                                {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": block.get("text", "")},
                                }
                            )
                        elif block.get("type") == "tool_use":
                            self.update(
                                {
                                    "sessionUpdate": "tool_call",
                                    "toolCallId": block.get("id", ""),
                                    "title": block.get("name", ""),
                                    "kind": "other",
                                    "status": "in_progress",
                                    "rawInput": block.get("input", {}),
                                }
                            )
                elif kind == "user":
                    blocks = (event.get("message") or {}).get("content")
                    if isinstance(blocks, list):
                        for block in blocks:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                self.update(
                                    {
                                        "sessionUpdate": "tool_call_update",
                                        "toolCallId": block.get("tool_use_id", ""),
                                        "status": "failed" if block.get("is_error") else "completed",
                                        "rawOutput": block.get("content"),
                                    }
                                )
                else:
                    self.update({"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": ""}})
                if kind == "result":
                    if event.get("is_error") or event.get("subtype") != "success":
                        errors = event.get("errors") or []
                        self.last_error = "; ".join(str(e) for e in errors) or event.get("result") or "Claude turn failed"
                    self.finished.set()
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            self.last_error = str(exc)
            self.finished.set()
        finally:
            if self.prompt_active and not self.finished.is_set():
                self.last_error = self.last_error or "Claude Code exited before the prompt completed"
                self.finished.set()

    def _interrupt(self) -> None:
        try:
            with self.submission:
                self._write_native(
                    {
                        "type": "control_request",
                        "request_id": str(uuid.uuid4()),
                        "request": {"subtype": "interrupt"},
                    }
                )
        except (OSError, RuntimeError):
            self.finished.set()

    def open_session(self, parameters: dict[str, Any], *, load: bool = False) -> dict[str, Any]:
        cwd = Path(parameters.get("cwd") or self.config.cwd).resolve()
        identifier = str(uuid.UUID(parameters["sessionId"])) if load else str(uuid.uuid4())
        self.close()
        self.session_id = identifier
        self.replaying = None
        self._start_native(cwd, resume=load)
        return {} if load else {"sessionId": identifier}

    def prompt(self, identifier: Any, parameters: dict[str, Any]) -> None:
        failure: str | None = None
        stop_reason = "end_turn"
        try:
            if parameters.get("sessionId") != self.session_id or self.process is None:
                raise ValueError("Unknown Claude Code session")
            blocks = list(parameters.get("prompt") or [])
            self.awaited = str(uuid.uuid4())
            self.turn_started = False
            with self.submission:
                if self.cancelled.is_set():
                    self.finished.set()
                else:
                    self._write_native(
                        {
                            "type": "user",
                            "uuid": self.awaited,
                            "session_id": self.session_id,
                            "parent_tool_use_id": None,
                            "message": {"role": "user", "content": blocks},
                        }
                    )
            while not self.finished.wait(timeout=5.0):
                if self.reader is None or not self.reader.is_alive():
                    self.last_error = self.last_error or "Claude Code output stream ended"
                    break
            if self.last_error and not self.cancelled.is_set():
                raise RuntimeError(self.last_error)
            stop_reason = "cancelled" if self.cancelled.is_set() else "end_turn"
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            failure = str(exc)
        finally:
            self.prompt_active = False
            self.operation.release()
        if failure is not None:
            self.error(identifier, failure)
        else:
            self.result(identifier, {"stopReason": stop_reason})

    def cancel(self, parameters: dict[str, Any]) -> None:
        if self.prompt_active and parameters.get("sessionId") == self.session_id:
            self.cancelled.set()
            if self.turn_started or not self.replaying:
                self._interrupt()

    def close(self) -> None:
        self.closing = True
        close_process(self.process, self.reader)
        self.process = None
        self.reader = None
