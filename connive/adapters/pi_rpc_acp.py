"""Composable Pi / Oh My Pi (`omp --mode rpc`) -> ACP adapter."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, BinaryIO

from .base import AcpAdapter, AdapterConfig, close_process, merged_env, prompt_blocks_to_text


class PiRpcProcess:
    def __init__(self, config: AdapterConfig, cwd: Path, session_file: Path | None, on_event, on_exit):
        cmd = list(config.command)
        if config.model and "--model" not in cmd:
            cmd.extend(["--model", config.model])
        if config.reasoning_effort and "--thinking" not in cmd:
            effort = "off" if config.reasoning_effort == "none" else config.reasoning_effort
            cmd.extend(["--thinking", effort])
        if config.system_prompt and "--append-system-prompt" not in cmd:
            cmd.extend(["--append-system-prompt", config.system_prompt])
        if config.session_dir is not None and "--session-dir" not in cmd:
            config.session_dir.mkdir(parents=True, exist_ok=True)
            cmd.extend(["--session-dir", str(config.session_dir)])
        if session_file is not None:
            cmd.extend(["--session", str(session_file)])
        self.process = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=merged_env(config.env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
        )
        self.condition = threading.Condition()
        self.writer = threading.Lock()
        self.pending: dict[str, dict[str, Any]] = {}
        self.sequence = 0
        self.exited = False
        self.on_event = on_event
        self.on_exit = on_exit
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                record = json.loads(text)
                if not isinstance(record, dict):
                    continue
                if record.get("type") == "response":
                    with self.condition:
                        future = self.pending.pop(str(record.get("id")), None)
                        if future is not None:
                            future["record"] = record
                            self.condition.notify_all()
                else:
                    self.on_event(record)
        except (OSError, ValueError):
            pass
        finally:
            with self.condition:
                self.exited = True
                self.condition.notify_all()
            self.on_exit()

    def request(self, kind: str, timeout: float = 60.0, **parameters: Any) -> dict[str, Any]:
        with self.condition:
            if self.exited:
                raise RuntimeError("Pi/OMP RPC process closed stdout")
            self.sequence += 1
            identifier = str(self.sequence)
            future: dict[str, Any] = {}
            self.pending[identifier] = future
        try:
            with self.writer:
                assert self.process.stdin is not None
                self.process.stdin.write(
                    (json.dumps({"id": identifier, "type": kind, **parameters}) + "\n").encode("utf-8")
                )
                self.process.stdin.flush()
            with self.condition:
                ready = self.condition.wait_for(lambda: "record" in future or self.exited, timeout=timeout)
                if not ready:
                    raise TimeoutError(f"Pi/OMP RPC timed out: {kind}")
                if "record" not in future:
                    raise RuntimeError(f"Pi/OMP closed stdout during {kind}")
            response = future["record"]
            if not response.get("success"):
                raise RuntimeError(response.get("error") or f"Pi/OMP RPC failed: {kind}")
            return response.get("data") or {}
        finally:
            with self.condition:
                self.pending.pop(identifier, None)

    def close(self) -> None:
        close_process(self.process, self.reader)


class PiRpcAcpAdapter(AcpAdapter):
    """Composable adapter for `omp --mode rpc` and `pi --mode rpc` preserving user extensions/MCPs."""

    def __init__(
        self,
        config: AdapterConfig,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
    ):
        super().__init__(config, stdin=stdin, stdout=stdout)
        self.rpc: PiRpcProcess | None = None

    def _on_exit(self) -> None:
        if self.prompt_active:
            self.last_error = f"{self.config.name} exited before the prompt settled"
            self.finished.set()

    def _on_event(self, event: dict[str, Any]) -> None:
        if not self.prompt_active:
            return
        kind = event.get("type")
        update: dict[str, Any] = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": ""}}
        if kind == "message_update":
            delta = event.get("assistantMessageEvent") or {}
            if delta.get("type") in ("text_delta", "thinking_delta"):
                update["sessionUpdate"] = (
                    "agent_thought_chunk" if delta["type"] == "thinking_delta" else "agent_message_chunk"
                )
                update["content"]["text"] = delta.get("delta", "")
        elif kind == "message_end" and (event.get("message") or {}).get("role") == "assistant":
            message = event["message"]
            self.last_error = (
                message.get("errorMessage", f"{self.config.name} model request failed")
                if message.get("stopReason") == "error"
                else None
            )
        elif kind == "tool_execution_start":
            update = {
                "sessionUpdate": "tool_call",
                "toolCallId": event.get("toolCallId", ""),
                "title": event.get("toolName", ""),
                "kind": "other",
                "status": "in_progress",
                "rawInput": event.get("args"),
            }
        elif kind in ("tool_execution_update", "tool_execution_end"):
            update = {
                "sessionUpdate": "tool_call_update",
                "toolCallId": event.get("toolCallId", ""),
                "status": ("failed" if event.get("isError") else "completed")
                if kind == "tool_execution_end"
                else "in_progress",
                "rawOutput": event.get("result", event.get("partialResult")),
            }
        self.update(update)
        # Pi emits `agent_settled`; OMP emits `agent_end` (or `agent_settled`).
        if kind in ("agent_settled", "agent_end"):
            if event.get("aborted"):
                self.cancelled.set()
            self.finished.set()

    def _find_session_file(self, session_id: str, cwd: Path) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", session_id):
            raise ValueError(f"Invalid session ID: {session_id}")
        search_dirs: list[Path] = []
        if self.config.session_dir is not None:
            search_dirs.append(self.config.session_dir)
        search_dirs.extend([Path.home() / ".omp" / "agent" / "sessions", Path.home() / ".pi" / "agent" / "sessions"])
        for root in search_dirs:
            if not root.is_dir():
                continue
            for candidate in root.glob(f"*_{session_id}.jsonl"):
                try:
                    header = json.loads(candidate.open(encoding="utf-8").readline())
                except (OSError, ValueError):
                    continue
                if header.get("id") == session_id and Path(header.get("cwd", "")).resolve() == cwd:
                    return candidate
        return None

    def open_session(self, parameters: dict[str, Any], *, load: bool = False) -> dict[str, Any]:
        cwd = Path(parameters.get("cwd") or self.config.cwd).resolve()
        session_file = self._find_session_file(parameters["sessionId"], cwd) if load else None
        if load and session_file is None:
            raise ValueError(f"Session not found for {self.config.name}: {parameters['sessionId']}")
        if self.rpc is not None:
            self.rpc.close()
        self.rpc = PiRpcProcess(self.config, cwd, session_file, self._on_event, self._on_exit)
        state = self.rpc.request("get_state")
        session_id = str(state.get("sessionId") or parameters.get("sessionId") or "default")
        if load and session_id != parameters["sessionId"]:
            raise RuntimeError(f"{self.config.name} did not restore requested session")
        self.session_id = session_id
        return {} if load else {"sessionId": session_id}

    def prompt(self, identifier: Any, parameters: dict[str, Any]) -> None:
        failure: str | None = None
        stop_reason = "end_turn"
        try:
            if self.rpc is None or parameters.get("sessionId") != self.session_id:
                raise ValueError(f"Unknown {self.config.name} session")
            text = prompt_blocks_to_text(list(parameters.get("prompt") or []))
            with self.submission:
                response = (
                    {"disposition": "handled"}
                    if self.cancelled.is_set()
                    else self.rpc.request("prompt", message=text)
                )
            if response.get("disposition") != "handled":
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
        if self.rpc is not None and self.prompt_active and parameters.get("sessionId") == self.session_id:
            self.cancelled.set()
            try:
                with self.submission:
                    if self.prompt_active:
                        self.rpc.request("abort", timeout=8.0)
            except (OSError, RuntimeError, TimeoutError):
                pass

    def close(self) -> None:
        if self.rpc is not None:
            self.rpc.close()
            self.rpc = None
