"""Tests for multi-provider UPSTREAM_ROUTES_JSON routing, endpoint globs, atomic concurrent
token reservations, and live /admin/limits updates in core/proxy."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core" / "proxy"))
from usage_meter import UsageLedger


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_mock_upstream(name: str, usage_payload: dict):
    captured: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            cl = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(cl) if cl > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {}
            captured.append(
                {
                    "upstream": name,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed,
                }
            )
            body = json.dumps({"id": f"{name}-1", "usage": usage_payload}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", captured


class AtomicReservationTests(unittest.TestCase):
    def test_concurrent_reservations_never_exceed_budget_limit(self) -> None:
        ledger = UsageLedger()
        limit = 1000
        admitted: list[str] = []
        rejected: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(10)

        def worker(idx: int) -> None:
            barrier.wait()
            rid = ledger.try_reserve(f"worker{idx}", 300, limit)
            with lock:
                if rid is not None:
                    admitted.append(rid)
                else:
                    rejected.append(idx)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # At most 3 * 300 = 900 <= 1000 can be admitted concurrently; 4th would be 1200 > 1000.
        self.assertEqual(len(admitted), 3)
        self.assertEqual(len(rejected), 7)
        self.assertEqual(ledger.reserved_tokens(), 900)

        # Settling one with actual 100 tokens frees 200 reserved headroom -> another 300 fits (100+600+300=1000).
        ledger.settle(admitted[0], "worker0", "/v1/responses", 200, "gpt-5", {"input_tokens": 60, "output_tokens": 40})
        self.assertEqual(ledger.budget_tokens(), 100)
        self.assertEqual(ledger.reserved_tokens(), 600)
        extra = ledger.try_reserve("worker9", 300, limit)
        self.assertIsNotNone(extra)
        self.assertIsNone(ledger.try_reserve("worker8", 1, limit))


class MultiProviderProxyTests(unittest.TestCase):
    def test_per_worker_routing_endpoint_globs_and_live_admin_limits(self) -> None:
        srv_a, url_a, cap_a = _start_mock_upstream(
            "anthropic", {"input_tokens": 40, "output_tokens": 20}
        )
        srv_b, url_b, cap_b = _start_mock_upstream(
            "openai", {"input_tokens": 30, "output_tokens": 10}
        )
        port = _free_port()
        routes = {
            "claude-arch": {
                "upstream": url_a,
                "auth_style": "x-api-key",
                "auth_token_env": "TEST_ANTHROPIC_KEY",
                "harness": "claude",
                "model": "claude-opus-4-6",
            },
            "codex-impl": {
                "upstream": url_b,
                "auth_style": "bearer",
                "auth_token_env": "TEST_OPENAI_KEY",
                "harness": "codex",
                "model": "gpt-5.3-codex",
                "allowed_endpoints": ["/v1/audio/*"],
            },
        }
        env = dict(os.environ)
        env.update(
            {
                "LISTEN_HOST": "127.0.0.1",
                "LISTEN_PORT": str(port),
                "UPSTREAM_ROUTES_JSON": json.dumps(routes),
                "TEST_ANTHROPIC_KEY": "sk-ant-secret",
                "TEST_OPENAI_KEY": "sk-oai-secret",
                "UPSTREAM_MAX_MODEL_TOKENS": "500",
                "PROXY_INTERNAL_AUTH": "admin-secret-token",
            }
        )
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "core" / "proxy" / "model_proxy.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        proxy_url = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(f"{proxy_url}/healthz", timeout=1) as resp:
                        if resp.status == 200:
                            break
                except OSError:
                    time.sleep(0.05)

            # 1. claude-arch routes to mock Anthropic with x-api-key and forced model.
            req_a = urllib.request.Request(
                f"{proxy_url}/v1/messages",
                data=json.dumps({"model": "placeholder", "max_tokens": 100, "messages": []}).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-api-key": "local-proxy-claude-arch"},
                method="POST",
            )
            with urllib.request.urlopen(req_a, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(len(cap_a), 1)
            self.assertEqual(cap_a[0]["headers"]["x-api-key"], "sk-ant-secret")
            self.assertEqual(cap_a[0]["body"]["model"], "claude-opus-4-6")

            # 2. codex-impl routes to mock OpenAI with Bearer and allowed_endpoints glob /v1/audio/*.
            req_b = urllib.request.Request(
                f"{proxy_url}/v1/audio/speech",
                data=json.dumps({"input": "hello", "max_tokens": 50}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer local-proxy-codex-impl"},
                method="POST",
            )
            with urllib.request.urlopen(req_b, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(len(cap_b), 1)
            self.assertEqual(cap_b[0]["headers"]["authorization"], "Bearer sk-oai-secret")

            # Disallowed endpoint still returns 404.
            req_bad = urllib.request.Request(
                f"{proxy_url}/v1/forbidden/path",
                data=b"{}",
                headers={"Content-Type": "application/json", "Authorization": "Bearer local-proxy-codex-impl"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_404:
                urllib.request.urlopen(req_bad, timeout=5)
            self.assertEqual(ctx_404.exception.code, 404)

            # 3. Request exceeding current 500-token cap is rejected with 429 before dispatch.
            req_over = urllib.request.Request(
                f"{proxy_url}/v1/responses",
                data=json.dumps({"model": "gpt-5.3-codex", "max_output_tokens": 480}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer local-proxy-codex-impl"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_429:
                urllib.request.urlopen(req_over, timeout=5)
            self.assertEqual(ctx_429.exception.code, 429)

            # 4. /admin/limits refuses bad auth (403) and raises limit live with valid X-Internal-Auth.
            bad_admin = urllib.request.Request(
                f"{proxy_url}/admin/limits",
                data=json.dumps({"add_tokens": 5000}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Internal-Auth": "wrong"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                urllib.request.urlopen(bad_admin, timeout=5)
            self.assertEqual(ctx_403.exception.code, 403)

            good_admin = urllib.request.Request(
                f"{proxy_url}/admin/limits",
                data=json.dumps({"add_tokens": 5000}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Internal-Auth": "admin-secret-token"},
                method="POST",
            )
            with urllib.request.urlopen(good_admin, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["max_model_tokens"], 5500)

            # Same previously rejected request now succeeds!
            with urllib.request.urlopen(req_over, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            self.assertEqual(len(cap_b), 2)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            srv_a.shutdown()
            srv_a.server_close()
            srv_b.shutdown()
            srv_b.server_close()


if __name__ == "__main__":
    unittest.main()
