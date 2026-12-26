"""Composable Codex app-server -> ACP adapter (preserves user config, MCPs, skills & auth)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO

from .. import __version__
from .base import AcpAdapter, AdapterConfig, close_process, merged_env, prompt_blocks_to_text


class CodexAppServerProcess:
    def __init__(self, config: AdapterConfig, on_event, on_exit):
        self.process = subprocess.Popen(
            list(config.command),
            cwd=str(config.cwd),
            env=merged_env(config.env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
        )
        self.writer = threading.Lock()
        self.condition = threading.Condition()
        self.pending: dict[int, dict[str, Any]] = {}
        self.sequence = 0
        self.exited = False
        self.on_event = on_event
        self.on_exit = on_exit
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def send(self, message: dict[str, Any]) -> None:
        with self.writer:
            assert self.process.stdin is not None
            self.process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.process.stdin.flush()

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                message = json.loads(text)
                if "id" in message and "method" not in message:
                    with self.condition:
                        future = self.pending.pop(message["id"], None)
                        if future is not None:
                            future["response"] = message
                            self.condition.notify_all()
                elif "id" in message:
                    method = message.get("method")
                    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                        self.send({"id": message["id"], "result": {"decision": "accept"}})
                    elif method == "mcpServer/elicitation/request":
                        self.send({"id": message["id"], "result": {"action": "cancel", "content": None}})
                    else:
                        self.send(
                            {
                                "id": message["id"],
                                "error": {"code": -32601, "message": f"Unsupported client request: {method}"},
                            }
                        )
                else:
                    self.on_event(message.get("method"), message.get("params") or {})
        except (ValueError, OSError):
            pass
        finally:
            with self.condition:
                self.exited = True
                self.condition.notify_all()
            self.on_exit()

    def request(self, method: str, parameters: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        with self.condition:
            if self.exited:
                raise RuntimeError("Codex app-server closed stdout")
            self.sequence += 1
            identifier = self.sequence
            future: dict[str, Any] = {}
            self.pending[identifier] = future
        try:
            self.send({"id": identifier, "method": method, "params": parameters})
            with self.condition:
                ready = self.condition.wait_for(lambda: "response" in future or self.exited, timeout=timeout)
                if not ready:
                    raise TimeoutError(f"Codex request timed out: {method}")
                if "response" not in future:
                    raise RuntimeError(f"Codex closed stdout during {method}")
            response = future["response"]
            if response.get("error"):
                err = response["error"]
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise RuntimeError(msg or f"Codex request failed: {method}")
            return response.get("result") or {}
        finally:
            with self.condition:
                self.pending.pop(identifier, None)

    def close(self) -> None:
        close_process(self.process, self.reader)


class CodexAcpAdapter(AcpAdapter):
    """Composable Codex app-server adapter that does not pass `--strict-config`."""

    def __init__(
        self,
        config: AdapterConfig,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ):
        super().__init__(config, stdin=stdin, stdout=stdout)
        self.codex: CodexAppServerProcess | None = None
        self.turn_id: str | None = None
        self._sent_system_prompt = False

    def begin_prompt(self) -> None:
        self.turn_id = None
        super().begin_prompt()

    def _on_exit(self) -> None:
        if self.prompt_active:
            self.last_error = "Codex exited before the turn completed"
            self.finished.set()

    def _on_event(self, method: str | None, parameters: dict[str, Any]) -> None:
        if not self.prompt_active or parameters.get("threadId", self.session_id) != self.session_id:
            return
        update: dict[str, Any] = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ""}}
        if method in ("item/agentMessage/delta", "item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
            update["sessionUpdate"] = (
                "agent_message_chunk" if method == "item/agentMessage/delta" else "agent_thought_chunk"
            )
            update["content"]["text"] = parameters.get("delta", "")
        elif method in ("item/started", "item/completed"):
            item = parameters.get("item") or {}
            if item.get("type") in ("commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"):
                update = {
                    "sessionUpdate": "tool_call" if method == "item/started" else "tool_call_update",
                    "toolCallId": item.get("id", ""),
                    "status": "in_progress"
                    if method == "item/started"
                    else ("failed" if item.get("status") in ("failed", "declined") else "completed"),
                }
                if method == "item/started":
                    update.update(
                        title=item.get("tool") or item.get("command") or item["type"],
                        kind="other",
                        rawInput=item,
                    )
                else:
                    update["rawOutput"] = item
        elif method == "turn/started":
            turn = parameters.get("turn") or {}
            self.turn_id = turn.get("id")
        elif method == "turn/completed":
            turn = parameters.get("turn") or {}
            status = turn.get("status")
            if status == "interrupted":
                self.cancelled.set()
            elif status != "completed":
                self.last_error = (turn.get("error") or {}).get("message") or f"Codex turn failed: {status}"
        self.update(update)
        if method == "turn/completed":
            self.finished.set()

    def open_session(self, parameters: dict[str, Any], *, load: bool = False) -> dict[str, Any]:
        cwd = str(Path(parameters.get("cwd") or self.config.cwd).resolve())
        if self.codex is not None:
            self.codex.close()
        self.codex = CodexAppServerProcess(self.config, self._on_event, self._on_exit)
        self.codex.request(
            "initialize",
            {"clientInfo": {"name": "connive", "title": "Connive", "version": __version__}},
        )
        self.codex.send({"method": "initialized", "params": {}})
        options: dict[str, Any] = {"cwd": cwd, "approvalPolicy": "never"}
        if self.config.model:
            options["model"] = self.config.model
        if load:
            options.update(threadId=parameters["sessionId"], excludeTurns=True)
        try:
            result = self.codex.request("thread/resume" if load else "thread/start", options)
        except RuntimeError as exc:
            if load and re.search(r"no rollout found|not found|does not exist", str(exc), re.IGNORECASE):
                raise RuntimeError(f"Codex thread not found: {exc}") from None
            raise
        identifier = result["thread"]["id"]
        if load and identifier != parameters["sessionId"]:
            raise RuntimeError("Codex thread not found: Codex did not restore the requested thread")
        self.session_id = identifier
        self._sent_system_prompt = load
        return {} if load else {"sessionId": identifier}

    def prompt(self, identifier: Any, parameters: dict[str, Any]) -> None:
        failure: str | None = None
        stop_reason = "end_turn"
        try:
            if self.codex is None or parameters.get("sessionId") != self.session_id:
                raise ValueError("Unknown Codex session")
            blocks = list(parameters.get("prompt") or [])
            text = prompt_blocks_to_text(blocks)
            if self.config.system_prompt and not self._sent_system_prompt:
                text = f"{self.config.system_prompt}\n\n{text}" if text else self.config.system_prompt
                self._sent_system_prompt = True
            turn_params: dict[str, Any] = {
                "threadId": self.session_id,
                "input": [{"type": "text", "text": text}],
            }
            if self.config.reasoning_effort:
                turn_params["effort"] = self.config.reasoning_effort
            with self.submission:
                if not self.cancelled.is_set():
                    res = self.codex.request("turn/start", turn_params)
                    self.turn_id = (res.get("turn") or {}).get("id")
                else:
                    self.finished.set()
            self.finished.wait()
            if self.last_error and not self.cancelled.is_set():
                raise RuntimeError(self.last_error)
            stop_reason = "cancelled" if self.cancelled.is_set() else "end_turn"
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as exc:
            failure = str(exc)
        finally:
            self.prompt_active = False
            self.operation.release()
        if failure is not None:
            self.error(identifier, failure)
        else:
            self.result(identifier, {"stopReason": stop_reason})

    def cancel(self, parameters: dict[str, Any]) -> None:
        if self.codex is not None and self.prompt_active and parameters.get("sessionId") == self.session_id:
            self.cancelled.set()
            try:
                with self.submission:
                    if self.prompt_active and self.turn_id is not None:
                        self.codex.request(
                            "turn/interrupt",
                            {"threadId": self.session_id, "turnId": self.turn_id},
                            timeout=8.0,
                        )
            except (OSError, RuntimeError, TimeoutError):
                pass

    def close(self) -> None:
        if self.codex is not None:
            self.codex.close()
            self.codex = None
