"""Host-executed agent worker: isolated Git workspace, 0600 session file, ACP stdio client, and turn router."""

from __future__ import annotations

import json
import os
import queue
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..errors import ConniveError
from ..harnesses.schema import HarnessSpec
from ..repository import git


@dataclass
class HostWorkerConfig:
    slot: str
    harness: HarnessSpec
    role: str
    run_id: str
    run_dir: Path
    seed_dir: Path
    board_url: str
    board_id: str = "main"
    board_token: str | None = None
    gitea_url: str = ""
    gitea_token: str = ""
    gitea_repo: str = "connive/main"
    gitea_clone_url: str = ""
    mattermost_url: str = ""
    mattermost_token: str = ""
    mattermost_channel_id: str = ""
    mattermost_team_id: str = ""
    human_username: str = ""
    model: str | None = None
    reasoning_effort: str = "high"
    system_prompt: str = ""
    capabilities: dict[str, bool] = field(
        default_factory=lambda: {
            "allow_create_channels": False,
            "allow_file_attachments": False,
            "allow_retire": True,
        }
    )
    registry_path: Path | None = None
    adapter_command: tuple[str, ...] | None = None
    turn_timeout_seconds: float = 600.0


@dataclass
class InboundEvent:
    kind: str
    text: str
    source: str = "system"
    urgent: bool = False
    meta: dict[str, Any] = field(default_factory=dict)
    created_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))


def _write_secure_file(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _extract_update_text(update: dict[str, Any]) -> str:
    kind = str(update.get("sessionUpdate") or update.get("type") or "")
    if kind in ("agent_message_chunk", "message_chunk", "agent_message"):
        content = update.get("content")
        if isinstance(content, dict) and content.get("type") == "text":
            return str(content.get("text") or "")
        if isinstance(content, str):
            return content
        if isinstance(update.get("text"), str):
            return str(update["text"])
    return ""


class AcpStdioClient:
    """JSON-RPC 2.0 ACP client talking to a Connive ACP adapter subprocess over stdio."""

    def __init__(
        self,
        command: tuple[str, ...],
        *,
        cwd: Path,
        env: dict[str, str],
        events_path: Path,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.command = command
        self.cwd = cwd
        self.env = env
        self.events_path = events_path
        self.on_update = on_update
        self._proc: subprocess.Popen[str] | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._next_id = 1
        self._session_id: str | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._turn_chunks: list[str] = []
        self._turn_lock = threading.Lock()
        self._stderr_tail: list[str] = []
        self._closed = threading.Event()

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _log_event(self, record: dict[str, Any]) -> None:
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": datetime.now(UTC).isoformat(), **record}
        with self.events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def _spawn(self) -> None:
        self._closed.clear()
        self._proc = subprocess.Popen(
            list(self.command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.cwd),
            env=self.env,
            text=True,
            bufsize=1,
        )
        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def _read_stderr(self) -> None:
        proc = self._proc
        if not proc or not proc.stderr:
            return
        try:
            for line in proc.stderr:
                stripped = line.rstrip("\r\n")
                if stripped:
                    self._stderr_tail.append(stripped)
                    if len(self._stderr_tail) > 40:
                        self._stderr_tail.pop(0)
        except (OSError, ValueError):
            pass

    def _read_stdout(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and ("result" in msg or "error" in msg):
                    req_id = msg.get("id")
                    with self._pending_lock:
                        waiter = self._pending.pop(req_id, None) if isinstance(req_id, int) else None
                    if waiter is not None:
                        waiter.put(msg)
                elif msg.get("method") == "session/update":
                    params = msg.get("params") or {}
                    update = params.get("update") if isinstance(params, dict) else {}
                    if isinstance(update, dict):
                        chunk = _extract_update_text(update)
                        if chunk:
                            with self._turn_lock:
                                self._turn_chunks.append(chunk)
                        self._log_event({"kind": "acp_update", "update": update})
                        if self.on_update:
                            try:
                                self.on_update(update)
                            except (OSError, RuntimeError, ValueError, TypeError):
                                self._stderr_tail.append("on_update callback failed")
        except (OSError, ValueError):
            pass
        finally:
            self._closed.set()
            with self._pending_lock:
                for waiter in self._pending.values():
                    waiter.put({"error": {"code": -32000, "message": "adapter process exited"}})
                self._pending.clear()

    def _send(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if not proc or not proc.stdin or proc.poll() is not None:
            raise ConniveError("agent", "ACP adapter process is not running")
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            self._pending[req_id] = waiter
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        try:
            resp = waiter.get(timeout=timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise ConniveError("agent", f"ACP request '{method}' timed out after {timeout:.0f}s") from None
        if "error" in resp:
            err = resp["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            stderr_hint = f" (stderr: {' | '.join(self._stderr_tail[-3:])})" if self._stderr_tail else ""
            raise ConniveError("agent", f"ACP '{method}' failed: {detail}{stderr_hint}")
        result = resp.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict[str, Any]) -> None:
        try:
            self._send({"jsonrpc": "2.0", "method": method, "params": params})
        except (OSError, ConniveError):
            pass

    def start(self, *, timeout: float = 30.0) -> str:
        if not self.alive:
            self._spawn()
        self.request(
            "initialize",
            {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": "connive", "version": "1"}},
            timeout=timeout,
        )
        return self.new_session(timeout=timeout)

    def new_session(self, *, timeout: float = 30.0) -> str:
        if not self.alive:
            self._spawn()
            self.request(
                "initialize",
                {"protocolVersion": 1, "clientCapabilities": {}, "clientInfo": {"name": "connive", "version": "1"}},
                timeout=timeout,
            )
        res = self.request("session/new", {"cwd": str(self.cwd), "mcpServers": []}, timeout=timeout)
        sid = str(res.get("sessionId") or "")
        if not sid:
            raise ConniveError("agent", "ACP adapter did not return a sessionId")
        self._session_id = sid
        self._log_event({"kind": "session_new", "session_id": sid})
        return sid

    def prompt(self, text: str, *, timeout: float = 600.0) -> dict[str, Any]:
        if not self._session_id:
            self.start()
        with self._turn_lock:
            self._turn_chunks = []
        self._log_event({"kind": "turn_prompt", "session_id": self._session_id, "text": text[:2000]})
        res = self.request(
            "session/prompt",
            {
                "sessionId": self._session_id,
                "prompt": [{"type": "text", "text": text}],
            },
            timeout=timeout,
        )
        with self._turn_lock:
            output_text = "".join(self._turn_chunks)
        stop_reason = str(res.get("stopReason") or "end_turn")
        self._log_event(
            {
                "kind": "turn_end",
                "session_id": self._session_id,
                "stop_reason": stop_reason,
                "output_chars": len(output_text),
            }
        )
        return {"stopReason": stop_reason, "text": output_text, "raw": res}

    def cancel(self) -> None:
        if self._session_id and self.alive:
            self.notify("session/cancel", {"sessionId": self._session_id})

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if not proc:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream and not stream.closed:
                    stream.close()
            except OSError:
                pass
        for thread in (self._reader_thread, self._stderr_thread):
            if thread and thread.is_alive():
                thread.join(timeout=1.5)


class HostWorker:
    """Manage one host-linked agent slot: worktree, session file, ACP adapter, and turn router."""

    def __init__(
        self,
        config: HostWorkerConfig,
        *,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ):
        self.config = config
        self.on_event = on_event
        self.workspace_dir = config.run_dir / "workspaces" / config.slot
        self.sessions_dir = config.run_dir / "sessions"
        self.session_file = self.sessions_dir / f"{config.slot}.json"
        self.prompt_file = self.sessions_dir / f"{config.slot}.prompt.md"
        self.askpass_file = self.sessions_dir / f"{config.slot}.askpass"
        self.trajectories_dir = config.run_dir / "trajectories" / config.slot
        self.events_path = self.trajectories_dir / "events.jsonl"
        self.transcript_path = self.trajectories_dir / "transcript.md"

        self._queue: queue.Queue[InboundEvent | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._lock = threading.Lock()
        self._client: AcpStdioClient | None = None
        self._router_thread: threading.Thread | None = None

        self.turns = 0
        self.retired = False
        self.rescues = 0
        self.last_stop_reason: str | None = None
        self.last_output: str = ""
        self.last_error: str | None = None
        self.started_at: str | None = None

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.on_event:
            try:
                self.on_event(self.config.slot, {"type": event_type, "slot": self.config.slot, **payload})
            except (OSError, RuntimeError, ValueError, TypeError):
                self.last_error = f"event callback failed for {event_type}"

    def prepare_workspace(self) -> Path:
        self.workspace_dir.parent.mkdir(parents=True, exist_ok=True)
        if not self.workspace_dir.exists():
            source = self.config.gitea_clone_url or str(self.config.seed_dir)
            git(self.workspace_dir.parent, "clone", "--quiet", source, self.workspace_dir.name)
        git(self.workspace_dir, "config", "user.name", self.config.slot)
        git(self.workspace_dir, "config", "user.email", f"{self.config.slot}@connive.local")
        if self.config.gitea_clone_url:
            git(self.workspace_dir, "remote", "set-url", "origin", self.config.gitea_clone_url)
        if self.config.gitea_token:
            script = (
                "#!/bin/sh\n"
                'case "$1" in\n'
                f'  *Username*) printf "%s\\n" {shlex.quote("connive-" + self.config.slot)} ;;\n'
                f'  *) printf "%s\\n" {shlex.quote(self.config.gitea_token)} ;;\n'
                "esac\n"
            )
            _write_secure_file(self.askpass_file, script, mode=0o700)
        return self.workspace_dir

    def write_session_file(self) -> Path:
        payload = {
            "run_id": self.config.run_id,
            "agent": self.config.slot,
            "harness": self.config.harness.name,
            "role": self.config.role,
            "board_id": self.config.board_id,
            "board_url": self.config.board_url,
            "board_token": self.config.board_token or "",
            "gitea_url": self.config.gitea_url,
            "gitea_token": self.config.gitea_token,
            "gitea_repo": self.config.gitea_repo,
            "mattermost_url": self.config.mattermost_url,
            "mattermost_token": self.config.mattermost_token,
            "mattermost_channel_id": self.config.mattermost_channel_id,
            "mattermost_team_id": self.config.mattermost_team_id,
            "mcp_tool_prefix": self.config.harness.mcp_tool_prefix,
            "human_username": self.config.human_username,
            "capabilities": dict(self.config.capabilities),
        }
        _write_secure_file(self.session_file, json.dumps(payload, indent=2) + "\n", mode=0o600)
        if self.config.system_prompt:
            _write_secure_file(self.prompt_file, self.config.system_prompt, mode=0o600)
        return self.session_file

    def update_capabilities(self, **changes: bool) -> None:
        self.config.capabilities.update(changes)
        self.write_session_file()

    def _adapter_command(self) -> tuple[str, ...]:
        if self.config.adapter_command is not None:
            return self.config.adapter_command
        cmd: list[str] = [
            sys.executable,
            "-m",
            "connive",
            "acp-adapter",
            self.config.harness.name,
            "--cwd",
            str(self.workspace_dir),
            "--session-file",
            str(self.session_file),
            "--session-dir",
            str(self.trajectories_dir / "session"),
        ]
        if self.config.registry_path is not None:
            cmd.extend(["--registry", str(self.config.registry_path)])
        if self.config.model:
            cmd.extend(["--model", self.config.model])
        if self.config.reasoning_effort:
            cmd.extend(["--reasoning-effort", self.config.reasoning_effort])
        if self.config.system_prompt and self.prompt_file.exists():
            cmd.extend(["--system-prompt-file", str(self.prompt_file)])
        return tuple(cmd)

    def _worker_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "CONNIVE_SESSION_FILE": str(self.session_file),
                "CONNIVE_RUN_ID": self.config.run_id,
                "AGENT_NAME": self.config.slot,
                "MCP_BOARD": self.config.harness.mcp_tool_prefix,
                "BOARD_TOKEN": self.config.board_token or "",
                "GIT_TERMINAL_PROMPT": "0",
            }
        )
        if self.askpass_file.exists():
            env["GIT_ASKPASS"] = str(self.askpass_file)
        return env

    def _fetch_board_snapshot(self, *, fresh: bool = False) -> str:
        if not self.config.board_url:
            return ""
        qs = urllib.parse.urlencode(
            {
                "viewer": self.config.slot,
                "boards": self.config.board_id,
                "fresh": "true" if fresh else "false",
                "prefix": self.config.harness.mcp_tool_prefix,
            }
        )
        url = f"{self.config.board_url.rstrip('/')}/snapshot?{qs}"
        headers: dict[str, str] = {}
        if self.config.board_token:
            headers["Authorization"] = f"Bearer {self.config.board_token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                if resp.status >= 400:
                    return ""
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (OSError, ValueError, urllib.error.URLError):
            return ""
        boards = data.get("boards") if isinstance(data, dict) else None
        if not isinstance(boards, dict):
            return ""
        rendered = (boards.get(self.config.board_id) or {}).get("rendered") or ""
        return str(rendered).replace("${MCP_BOARD}", self.config.harness.mcp_tool_prefix).strip()

    def start(self) -> None:
        self.trajectories_dir.mkdir(parents=True, exist_ok=True)
        self.prepare_workspace()
        self.write_session_file()
        self._client = AcpStdioClient(
            self._adapter_command(),
            cwd=self.workspace_dir,
            env=self._worker_env(),
            events_path=self.events_path,
            on_update=lambda update: self._emit("acp.update", {"update": update}),
        )
        self._client.start()
        self.started_at = datetime.now(UTC).isoformat()
        self._stop_event.clear()
        self._router_thread = threading.Thread(
            target=self._router_loop, name=f"connive-worker-{self.config.slot}", daemon=True
        )
        self._router_thread.start()
        self._emit("worker.started", {"harness": self.config.harness.name, "role": self.config.role})

    def enqueue(
        self,
        kind: str,
        text: str,
        *,
        source: str = "system",
        urgent: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> None:
        if self._stop_event.is_set() or self.retired:
            return
        self._idle_event.clear()
        self._queue.put(InboundEvent(kind=kind, text=text, source=source, urgent=urgent, meta=meta or {}))

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause_event.set()
        else:
            self._pause_event.clear()

    def interrupt(self) -> None:
        if self._client:
            self._client.cancel()
            self._emit("worker.interrupted", {})

    def rescue(self, *, reason: str = "operator rescue", instruction: str | None = None) -> None:
        """Cancel active turn, archive trajectory snapshot, open a fresh session under the same slot ID."""
        if not self._client:
            return
        self.interrupt()
        if self.events_path.exists():
            stamp = int(time.time() * 1000)
            shutil.copy2(self.events_path, self.trajectories_dir / f"rescue-{stamp}.jsonl")
        with self._lock:
            self._client.new_session()
            self.rescues += 1
        self._emit("worker.rescued", {"reason": reason, "rescues": self.rescues})
        resume_text = (
            f"[operator rescue] Your session was rewound and reloaded under the same identity ({self.config.slot}). "
            f"Reason: {reason}."
        )
        if instruction:
            resume_text += f"\nOperator instruction: {instruction}"
        self.enqueue("rescue", resume_text, source="operator", urgent=True)

    def _append_transcript(self, turn_num: int, prompt_text: str, response_text: str, stop_reason: str) -> None:
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        with self.transcript_path.open("a", encoding="utf-8") as handle:
            handle.write(f"## Turn {turn_num} ({datetime.now(UTC).isoformat()}) [{stop_reason}]\n\n")
            handle.write("### Input\n\n" + prompt_text.strip() + "\n\n")
            handle.write("### Output\n\n" + (response_text.strip() or "(empty)") + "\n\n")

    def _router_loop(self) -> None:
        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                time.sleep(0.1)
                continue
            try:
                first = self._queue.get(timeout=0.15)
            except queue.Empty:
                self._idle_event.set()
                continue
            if first is None:
                self._idle_event.set()
                break
            batch = [first]
            while True:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    self._stop_event.set()
                    break
                batch.append(nxt)
            self._dispatch_batch(batch)
            if self._queue.empty():
                self._idle_event.set()

    def _dispatch_batch(self, batch: list[InboundEvent]) -> None:
        if not self._client or self._stop_event.is_set():
            return
        snapshot = self._fetch_board_snapshot(fresh=self.turns == 0)
        parts: list[str] = []
        if snapshot:
            parts.append(f"==== SHARED CONTEXT ====\n{snapshot}\n==== END SHARED CONTEXT ====")
        for ev in batch:
            prefix = f"[{ev.source}:{ev.kind}]"
            parts.append(f"{prefix}\n{ev.text}")
        prompt_text = "\n\n".join(parts)
        try:
            with self._lock:
                result = self._client.prompt(prompt_text, timeout=self.config.turn_timeout_seconds)
            self.turns += 1
            self.last_stop_reason = str(result.get("stopReason") or "end_turn")
            self.last_output = str(result.get("text") or "")
            self._append_transcript(self.turns, prompt_text, self.last_output, self.last_stop_reason)
            self._emit(
                "worker.turn_completed",
                {
                    "turn": self.turns,
                    "stop_reason": self.last_stop_reason,
                    "output_preview": self.last_output[:400],
                },
            )
        except (ConniveError, OSError, RuntimeError, ValueError) as exc:
            self.last_error = str(exc)
            self._emit("worker.error", {"error": self.last_error})

    def wait_idle(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._idle_event.is_set() and self._queue.empty():
                return True
            time.sleep(0.05)
        return self._idle_event.is_set() and self._queue.empty()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)
        if self._client:
            self._client.cancel()
            self._client.stop()
        if self._router_thread and self._router_thread.is_alive():
            self._router_thread.join(timeout=3.0)
        if self.askpass_file.exists():
            try:
                os.chmod(self.askpass_file, stat.S_IWUSR | stat.S_IRUSR)
                self.askpass_file.unlink()
            except OSError:
                pass
        self._emit("worker.stopped", {"turns": self.turns})

    def summary(self) -> dict[str, Any]:
        return {
            "slot": self.config.slot,
            "harness": self.config.harness.name,
            "role": self.config.role,
            "execution": "host",
            "model": self.config.model or self.config.harness.default_model,
            "turns": self.turns,
            "rescues": self.rescues,
            "retired": self.retired,
            "last_stop_reason": self.last_stop_reason,
            "last_error": self.last_error,
            "started_at": self.started_at,
            "workspace": str(self.workspace_dir),
            "trajectories": str(self.trajectories_dir),
        }
