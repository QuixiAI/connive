"""Shared base classes and helpers for Connive's composable universal ACP adapters."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from .. import __version__
from ..harnesses.schema import ProtocolKind


@dataclass(frozen=True)
class AdapterConfig:
    """Runtime configuration for launching one agent harness behind Connive's ACP interface."""

    name: str
    protocol: ProtocolKind
    command: tuple[str, ...]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)
    model: str | None = None
    reasoning_effort: str | None = None
    system_prompt: str | None = None
    session_dir: Path | None = None
    version: str = __version__


def merged_env(extra: dict[str, str]) -> dict[str, str]:
    out = dict(os.environ)
    out.update(extra)
    return out


def close_process(process: subprocess.Popen[Any] | None, reader: threading.Thread | None = None) -> None:
    """Close stdin, terminate, then kill a child process cleanly without leaking pipes."""
    if process is None:
        return
    try:
        if process.stdin:
            process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
    if reader is not None and reader.is_alive():
        reader.join(timeout=2)
    for stream in (process.stdout, process.stderr):
        try:
            if stream:
                stream.close()
        except OSError:
            pass


def prompt_blocks_to_text(blocks: list[dict[str, Any]]) -> str:
    """Convert ACP prompt blocks to text without crashing on multimodal blocks."""
    parts: list[str] = []
    for block in blocks:
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text") or ""))
        elif kind == "resource" and isinstance(block.get("resource"), dict):
            res = block["resource"]
            uri = res.get("uri") or ""
            text = res.get("text") or ""
            parts.append(f"[resource {uri}]\n{text}".strip())
        elif kind in ("image", "audio"):
            mime = block.get("mimeType") or kind
            parts.append(f"[{kind} attachment ({mime})]")
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    return "\n\n".join(part for part in parts if part)


class AcpAdapter:
    """Base JSON-RPC 2.0 stdio ACP adapter with serialized single-operation turns."""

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
        self.session_id: str | None = None
        self.writer = threading.Lock()
        self.operation = threading.Lock()
        self.submission = threading.Lock()
        self.finished = threading.Event()
        self.cancelled = threading.Event()
        self.prompt_thread: threading.Thread | None = None
        self.prompt_active = False
        self.last_error: str | None = None

    def send(self, record: dict[str, Any]) -> None:
        with self.writer:
            self._stdout.write((json.dumps({"jsonrpc": "2.0", **record}, separators=(",", ":")) + "\n").encode("utf-8"))
            self._stdout.flush()

    def result(self, identifier: Any, data: dict[str, Any]) -> None:
        self.send({"id": identifier, "result": data})

    def error(self, identifier: Any, message: str, code: int = -32603) -> None:
        self.send({"id": identifier, "error": {"code": code, "message": message}})

    def update(self, payload: dict[str, Any]) -> None:
        self.send({"method": "session/update", "params": {"sessionId": self.session_id, "update": payload}})

    def begin_prompt(self) -> None:
        self.finished.clear()
        self.cancelled.clear()
        self.last_error = None
        self.prompt_active = True

    def open_session(self, parameters: dict[str, Any], *, load: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    def prompt(self, identifier: Any, parameters: dict[str, Any]) -> None:
        raise NotImplementedError

    def cancel(self, parameters: dict[str, Any]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        return

    def dispatch(self, message: dict[str, Any]) -> None:
        identifier = message.get("id")
        method = message.get("method")
        parameters = message.get("params") or {}
        if method == "session/cancel":
            self.cancel(parameters)
            return
        if "id" not in message:
            return
        if method == "initialize":
            self.result(
                identifier,
                {
                    "protocolVersion": 1,
                    "agentCapabilities": {"loadSession": True},
                    "agentInfo": {"name": self.config.name, "version": self.config.version},
                },
            )
            return
        if not self.operation.acquire(blocking=False):
            self.error(identifier, f"A {self.config.name} operation is already in progress", -32600)
            return
        if method == "session/prompt":
            self.begin_prompt()
            self.prompt_thread = threading.Thread(
                target=self.prompt,
                args=(identifier, parameters),
                daemon=True,
            )
            self.prompt_thread.start()
            return
        try:
            if method in ("session/new", "session/load"):
                self.result(identifier, self.open_session(parameters, load=method == "session/load"))
            else:
                self.error(identifier, f"Method not implemented: {method}", -32601)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError) as exc:
            self.error(identifier, str(exc))
        finally:
            self.operation.release()

    def run(self) -> int:
        interrupted = False
        try:
            for raw_line in self._stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line.decode("utf-8"))
                    if not isinstance(message, dict):
                        raise TypeError("Expected a JSON object")
                except (UnicodeDecodeError, ValueError, TypeError) as exc:
                    self.error(None, str(exc), -32700)
                    continue
                self.dispatch(message)
        except BaseException:
            interrupted = True
            raise
        finally:
            if interrupted and self.session_id is not None:
                self.cancel({"sessionId": self.session_id})
            if self.prompt_thread is not None and self.prompt_thread.is_alive():
                self.prompt_thread.join(timeout=8 if interrupted else None)
            self.close()
        return 0
