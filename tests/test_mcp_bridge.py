"""Tests for the unified `connive mcp-bridge` server (Board, Gitea, Mattermost, ask_human, notices)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from connive.mcp_bridge import SwarmBridgeServer


class _MockSwarmServer:
    """In-process loopback HTTP server simulating Board, Gitea, and Mattermost."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.pending_notices: list[dict[str, Any]] = []
        self.shown_acks: list[dict[str, Any]] = []
        self.merge_attempts = 0
        self.uploaded_bodies: list[bytes] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _send(self, code: int, payload: Any) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or "0")
                return self.rfile.read(length) if length > 0 else b""

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                parent.requests.append(
                    {
                        "method": "GET",
                        "path": parsed.path,
                        "query": qs,
                        "auth": self.headers.get("Authorization"),
                    }
                )
                if parsed.path == "/board/team/read":
                    self._send(200, {"rendered": "==== BOARD ====\nCall ${MCP_BOARD}board_unfold for G1."})
                    return
                if parsed.path == "/board/team/grep":
                    self._send(
                        200,
                        {
                            "words": qs.get("words", [""])[0],
                            "entries": [{"label": "G1", "thread_id": "lead", "type": "FACT", "content": "ok"}],
                            "total": 1,
                            "returned": 1,
                            "truncated": False,
                        },
                    )
                    return
                if parsed.path == "/board/team/unfold":
                    self._send(200, {"rendered": "[G1] full detail: expanded", "unknown": [], "dropped_over_cap": []})
                    return
                if parsed.path.startswith("/pending/"):
                    notices = list(parent.pending_notices)
                    parent.pending_notices.clear()
                    self._send(200, {"notices": notices, "lease_token": "lease-1" if notices else None})
                    return
                if parsed.path == "/api/v1/user":
                    self._send(200, {"login": "connive-lead"})
                    return
                if parsed.path == "/api/v1/repos/connive/main/issues":
                    self._send(200, [{"number": 1, "title": "Goal"}])
                    return
                if parsed.path == "/api/v1/repos/connive/main/issues/1":
                    self._send(200, {"number": 1, "title": "Goal", "body": "Optimize"})
                    return
                if parsed.path == "/api/v1/repos/connive/main/issues/1/comments":
                    self._send(200, [{"id": 10, "body": "Starting"}])
                    return
                if parsed.path == "/api/v1/repos/connive/main/pulls":
                    self._send(200, [{"number": 2, "title": "Fix"}])
                    return
                if parsed.path == "/api/v1/repos/connive/main/pulls/2":
                    self._send(200, {"number": 2, "title": "Fix", "head": {"sha": "abc123"}})
                    return
                if parsed.path in (
                    "/api/v1/repos/connive/main/pulls/2/reviews",
                    "/api/v1/repos/connive/main/pulls/2/files",
                ):
                    self._send(200, [])
                    return
                if parsed.path == "/api/v4/users/me":
                    self._send(200, {"id": "u-lead", "username": "connive-lead"})
                    return
                if parsed.path == "/api/v4/users/username/eric":
                    self._send(200, {"id": "u-eric", "username": "eric"})
                    return
                if parsed.path == "/api/v4/users/me/teams/team-1/channels":
                    self._send(200, [{"id": "chan-1", "name": "team-task"}])
                    return
                if parsed.path == "/api/v4/channels/chan-1/posts":
                    self._send(200, {"order": ["p1"], "posts": {"p1": {"id": "p1", "message": "hello"}}})
                    return
                if parsed.path == "/api/v4/posts/p1/thread":
                    self._send(200, {"order": ["p1"], "posts": {"p1": {"id": "p1", "message": "hello"}}})
                    return
                if parsed.path == "/api/v4/teams/team-1/channels":
                    self._send(200, [{"id": "chan-1", "name": "team-task"}])
                    return
                if parsed.path == "/api/v4/files/f-1/info":
                    self._send(200, {"id": "f-1", "name": "chart.png"})
                    return
                if parsed.path == "/api/v4/files/f-1/link":
                    self._send(200, {"link": "http://127.0.0.1/files/f-1"})
                    return
                self._send(404, {"error": f"not found: {parsed.path}"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                raw = self._read_body()
                if parsed.path == "/api/v4/files":
                    parent.uploaded_bodies.append(raw)
                    self._send(201, {"file_infos": [{"id": "f-1", "name": "note.txt"}]})
                    return
                body = json.loads(raw.decode("utf-8")) if raw else {}
                parent.requests.append(
                    {
                        "method": "POST",
                        "path": parsed.path,
                        "body": body,
                        "auth": self.headers.get("Authorization"),
                    }
                )
                if parsed.path == "/board/team/note":
                    self._send(200, {"status": "admitted", "label": "G2", "type": body.get("type")})
                    return
                if parsed.path.startswith("/shown/"):
                    parent.shown_acks.append(body)
                    self._send(200, {"ok": True})
                    return
                if parsed.path == "/api/v1/repos/connive/main/issues":
                    self._send(201, {"number": 3, "title": body.get("title")})
                    return
                if parsed.path == "/api/v1/repos/connive/main/pulls":
                    if body.get("head") == "missing-branch":
                        self._send(404, {"message": "target couldn't be found"})
                        return
                    self._send(201, {"number": 4, "title": body.get("title")})
                    return
                if parsed.path == "/api/v1/repos/connive/main/pulls/4/merge":
                    parent.merge_attempts += 1
                    if parent.merge_attempts == 1:
                        self._send(405, {"message": "mergeability check in progress"})
                        return
                    self._send(200, {"merged": True})
                    return
                if parsed.path == "/api/v1/repos/connive/main/pulls/4/reviews":
                    self._send(200, {"id": 9, "state": body.get("event")})
                    return
                if parsed.path == "/api/v4/posts":
                    self._send(201, {"id": "p-new", **body})
                    return
                if parsed.path == "/api/v4/channels/direct":
                    self._send(201, {"id": "dm-1", "type": "D"})
                    return
                if parsed.path == "/api/v4/channels":
                    self._send(201, {"id": "chan-2", "name": body.get("name")})
                    return
                if parsed.path == "/api/v4/channels/chan-2/members":
                    self._send(201, {"channel_id": "chan-2", "user_id": body.get("user_id")})
                    return
                if parsed.path == "/api/v4/teams/team-1/posts/search":
                    self._send(200, {"order": [], "posts": {}})
                    return
                self._send(404, {"error": f"not found: {parsed.path}"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class McpBridgeFullTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-mcp-bridge-test-")
        self.root = Path(self._tmp.name)
        self.mock = _MockSwarmServer()

    def tearDown(self) -> None:
        self.mock.close()
        self._tmp.cleanup()

    def _write_session(self, **overrides: Any) -> Path:
        base: dict[str, Any] = {
            "mode": "active",
            "run_id": "run-123",
            "agent": "connive-lead",
            "worker_account": "connive-lead",
            "role": "lead",
            "turn_id": "turn-1",
            "mcp_tool_prefix": "mcp__connive-swarm__",
            "board": {"url": self.mock.url, "board_id": "team", "token": "board-tok-1"},
            "gitea": {"url": self.mock.url, "token": "gt-tok-1", "org": "connive", "repo": "main"},
            "mattermost": {
                "url": self.mock.url,
                "token": "mm-tok-1",
                "team_id": "team-1",
                "channel_id": "chan-1",
            },
            "capabilities": {"allow_retire": True, "allow_channels": False, "allow_files": False},
        }
        base.update(overrides)
        path = self.root / "session.json"
        path.write_text(json.dumps(base), encoding="utf-8")
        return path

    def test_board_gitea_mattermost_tools_and_midturn_notice_injection(self) -> None:
        session_file = self._write_session()
        server = SwarmBridgeServer(session_file=session_file)
        tool_names = {t["name"] for t in server.tools()}
        self.assertIn("board_read", tool_names)
        self.assertIn("board_write", tool_names)
        self.assertIn("retire", tool_names)
        self.assertIn("gitea_pull_request_write", tool_names)
        self.assertIn("mattermost_post_message", tool_names)
        # Opt-in capabilities stay hidden when disabled.
        self.assertNotIn("mattermost_create_channel", tool_names)
        self.assertNotIn("mattermost_upload_file", tool_names)
        self.assertNotIn("ask_human", tool_names)

        # Queue a mid-turn notice containing ${MCP_BOARD} and verify injection + ack.
        self.mock.pending_notices.append({"id": 42, "text": "DM from peer: use ${MCP_BOARD}board_unfold"})
        res = server.call_tool("board_read", {})
        self.assertFalse(res.get("isError", False))
        self.assertEqual(len(res["content"]), 2)
        self.assertIn("mcp__connive-swarm__board_unfold", res["content"][0]["text"])
        self.assertIn("DM from peer: use mcp__connive-swarm__board_unfold", res["content"][1]["text"])
        self.assertEqual(self.mock.shown_acks, [{"ids": [42], "lease_token": "lease-1"}])

        # Verify bearer auth header was sent on board requests.
        board_reqs = [r for r in self.mock.requests if r["path"].startswith("/board/")]
        self.assertEqual(board_reqs[0]["auth"], "Bearer board-tok-1")

        # Exercise board write/grep/unfold/retire.
        self.assertIn("admitted", server.call_tool("board_write", {"type": "FACT", "content": "fast"})["content"][0]["text"])
        self.assertIn("1 match", server.call_tool("board_grep", {"words": "fast"})["content"][0]["text"])
        self.assertIn("expanded", server.call_tool("board_unfold", {"labels": ["G1"]})["content"][0]["text"])
        self.assertIn("admitted", server.call_tool("retire", {"reason": "done"})["content"][0]["text"])

        # Exercise Gitea PR create error hint + merge 405 retry!
        missing_branch = server.call_tool(
            "gitea_pull_request_write",
            {"method": "create", "title": "Bad", "head": "missing-branch"},
        )
        self.assertTrue(missing_branch.get("isError"))
        self.assertIn("git push origin missing-branch", missing_branch["content"][0]["text"])

        created = server.call_tool("gitea_pull_request_write", {"method": "create", "title": "Good", "head": "feat"})
        self.assertFalse(created.get("isError", False))
        # Monkey-patch zero sleep delays on GiteaClient merge retry via direct client check too.
        from connive.mcp_bridge.clients import GiteaClient

        gc = GiteaClient(self.mock.url, "gt-tok-1", owner="connive", repo="main")
        merged = gc.pull_request_write(method="merge", index=4, retry_delays=(0.01, 0.01))
        self.assertTrue(merged["merged"])
        self.assertEqual(self.mock.merge_attempts, 2)

        reviewed = server.call_tool("gitea_pull_request_review_write", {"index": 4, "event": "APPROVED"})
        self.assertIn("APPROVED", reviewed["content"][0]["text"])

    def test_opt_in_channels_files_ask_human_and_disabled_retire(self) -> None:
        session_file = self._write_session(
            human_username="eric",
            capabilities={"allow_retire": False, "allow_channels": True, "allow_files": True},
        )
        server = SwarmBridgeServer(session_file=session_file)
        tool_names = {t["name"] for t in server.tools()}
        self.assertNotIn("retire", tool_names)
        self.assertIn("mattermost_create_channel", tool_names)
        self.assertIn("mattermost_upload_file", tool_names)
        self.assertIn("ask_human", tool_names)

        # Create channel + join + upload file + ask_human.
        ch = server.call_tool("mattermost_create_channel", {"name": "festival", "display_name": "Festival"})
        self.assertIn("chan-2", ch["content"][0]["text"])
        joined = server.call_tool("mattermost_join_channel", {"channel_id": "chan-2"})
        self.assertIn("u-lead", joined["content"][0]["text"])

        sample = self.root / "note.txt"
        sample.write_text("hello audio/image artifact\n", encoding="utf-8")
        uploaded = server.call_tool("mattermost_upload_file", {"file_path": str(sample)})
        self.assertIn("f-1", uploaded["content"][0]["text"])
        self.assertTrue(any(b"hello audio/image artifact" in raw for raw in self.mock.uploaded_bodies))

        asked = server.call_tool(
            "ask_human",
            {"question": "Can we have more time?", "choices": ["Yes, +2h", "Stop at deadline"]},
        )
        self.assertIn("@eric", asked["content"][0]["text"])
        self.assertIn("Yes, +2h", asked["content"][0]["text"])

    def test_stdio_subprocess_roundtrip_with_active_session(self) -> None:
        session_file = self._write_session(human_username="eric")
        reqs = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            + "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "gitea_get_me", "arguments": {}},
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 4, "method": "shutdown"})
            + "\n"
        )
        proc = subprocess.run(
            [sys.executable, "-m", "connive", "mcp-bridge", "--session-file", str(session_file)],
            input=reqs,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4])
        self.assertIn("connive-lead", replies[2]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
