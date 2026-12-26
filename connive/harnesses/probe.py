"""Live version detection, protocol handshake probing, and MCP bridge self-test."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import __version__
from .provision import resolve_bridge_command
from .schema import CheckOutcome, HarnessSpec

SubprocessRunner = Callable[..., subprocess.CompletedProcess]
_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:-[A-Za-z0-9.+-]+)?)\b")


def _default_run(
    argv: list[str],
    *,
    capture_output: bool = True,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        text=True,
        capture_output=capture_output,
        timeout=timeout,
        check=False,
    )


def detect_version(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    runner: SubprocessRunner = _default_run,
) -> str | None:
    """Best-effort version detection via the harness's `--version` command."""
    if not spec.version_command:
        return None
    first = resolved_bin if (resolved_bin and spec.version_command[0] == spec.binary) else spec.version_command[0]
    argv = [first, *spec.version_command[1:]]
    try:
        result = runner(argv, capture_output=True, timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return None
    combined = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
    if not combined:
        return None
    match = _VERSION_RE.search(combined)
    if match:
        return match.group(1)
    first_line = combined.splitlines()[0].strip()
    return first_line[:80] if first_line else None


def _read_json_line(proc: subprocess.Popen[bytes], *, timeout: float) -> dict[str, Any] | None:
    """Read lines from stdout until a JSON object arrives or timeout expires."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout
    buf = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], min(0.25, remaining))
        if not ready:
            if proc.poll() is not None:
                return None
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            return None
        buf += chunk
        while b"\n" in buf:
            raw_line, buf = buf.split(b"\n", 1)
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed


def _close_proc(proc: subprocess.Popen[bytes]) -> None:
    try:
        if proc.stdin:
            proc.stdin.close()
    except OSError:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream:
                stream.close()
        except OSError:
            pass


def _probe_jsonrpc_stdio(
    argv: list[str],
    request: dict[str, Any],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: float,
    expect_key: str = "result",
) -> tuple[bool, str]:
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return False, f"Failed to spawn `{argv[0]}`: {exc}"
    try:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        proc.stdin.flush()
        reply = _read_json_line(proc, timeout=timeout)
        if reply is None:
            stderr = ""
            if proc.poll() is not None and proc.stderr is not None:
                stderr = proc.stderr.read().decode("utf-8", errors="replace").strip()
            detail = stderr.splitlines()[0][:140] if stderr else f"no JSON-RPC response within {timeout:.0f}s"
            return False, detail
        if reply.get("error"):
            err = reply["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            return False, f"Protocol error: {msg}"
        if expect_key in reply or reply.get("success") is True:
            return True, "Handshake succeeded"
        return True, f"Responded with keys {', '.join(sorted(reply))}"
    finally:
        _close_proc(proc)


def probe_mcp_bridge(*, bridge_cmd: tuple[str, ...] | None = None, timeout: float = 10.0) -> CheckOutcome:
    """Verify `connive mcp-bridge` answers MCP initialize + tools/list in probe mode."""
    cmd = list(bridge_cmd or resolve_bridge_command())
    with tempfile.TemporaryDirectory(prefix="connive-mcp-probe-") as tmp:
        session_path = Path(tmp) / "session.json"
        session_path.write_text(
            json.dumps({"mode": "probe", "agent": "probe", "run_id": "probe"}),
            encoding="utf-8",
        )
        env = dict(os.environ, CONNIVE_SESSION_FILE=str(session_path))
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=tmp,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return CheckOutcome("bridge", "failed", f"Cannot start connive mcp-bridge: {exc}")
        try:
            assert proc.stdin is not None
            proc.stdin.write(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "connive"}},
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            proc.stdin.flush()
            init_reply = _read_json_line(proc, timeout=timeout)
            if not init_reply or "result" not in init_reply:
                return CheckOutcome("bridge", "failed", "connive mcp-bridge did not complete MCP initialize")
            proc.stdin.write(
                (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n").encode(
                    "utf-8"
                )
            )
            proc.stdin.flush()
            tools_reply = _read_json_line(proc, timeout=timeout)
            tools = ((tools_reply or {}).get("result") or {}).get("tools") or []
            if not any(isinstance(t, dict) and t.get("name") == "connive_swarm_ping" for t in tools):
                return CheckOutcome("bridge", "failed", "connive mcp-bridge did not advertise probe tool")
            return CheckOutcome("bridge", "passed", "connive mcp-bridge responded to MCP initialize & tools/list")
        finally:
            _close_proc(proc)


def probe_connection(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    timeout: float = 15.0,
    runner: SubprocessRunner = _default_run,
) -> CheckOutcome:
    """Run a live non-destructive connection/protocol handshake check against the harness."""
    first = resolved_bin if (resolved_bin and spec.command[0] == spec.binary) else spec.command[0]
    argv = [first, *spec.command[1:]]

    with tempfile.TemporaryDirectory(prefix="connive-probe-") as tmp:
        work = Path(tmp)
        session_path = work / "session.json"
        session_path.write_text(
            json.dumps({"mode": "probe", "agent": spec.name, "run_id": "probe"}),
            encoding="utf-8",
        )
        env = dict(os.environ, CONNIVE_SESSION_FILE=str(session_path))

        if spec.protocol == "acp":
            ok, detail = _probe_jsonrpc_stdio(
                argv,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "connive", "version": __version__},
                    },
                },
                env=env,
                cwd=work,
                timeout=timeout,
            )
            return CheckOutcome("probe", "passed" if ok else "failed", f"ACP probe: {detail}")

        if spec.protocol == "codex-app-server":
            ok, detail = _probe_jsonrpc_stdio(
                argv,
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "connive", "title": "Connive", "version": __version__}},
                },
                env=env,
                cwd=work,
                timeout=timeout,
            )
            return CheckOutcome("probe", "passed" if ok else "failed", f"Codex app-server probe: {detail}")

        if spec.protocol == "pi-rpc":
            ok, detail = _probe_jsonrpc_stdio(
                argv,
                {"id": "1", "type": "get_state"},
                env=env,
                cwd=work,
                timeout=timeout,
                expect_key="data",
            )
            return CheckOutcome("probe", "passed" if ok else "failed", f"Pi/OMP RPC probe: {detail}")

        if spec.protocol == "claude-stream-json":
            # Avoid triggering a billable turn during probe; verify stream-json CLI surface.
            try:
                res = runner([first, "--help"], capture_output=True, timeout=timeout)
            except (OSError, subprocess.SubprocessError) as exc:
                return CheckOutcome("probe", "failed", f"Claude CLI probe failed: {exc}")
            text = f"{res.stdout or ''}\n{res.stderr or ''}"
            if res.returncode == 0 and "stream-json" in text:
                return CheckOutcome("probe", "passed", "Claude stream-json interface verified")
            return CheckOutcome("probe", "failed", "Claude CLI did not advertise stream-json support")

        # protocol == "cli-turn"
        try:
            res = runner([first, "--help"], capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return CheckOutcome("probe", "failed", f"CLI probe failed: {exc}")
        if res.returncode == 0:
            return CheckOutcome("probe", "passed", f"CLI executable '{first}' responded cleanly")
        return CheckOutcome("probe", "failed", f"CLI probe exited with status {res.returncode}")
