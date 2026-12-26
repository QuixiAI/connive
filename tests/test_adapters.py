"""Tests for Connive's universal composable ACP adapters and container HARNESS_MODE=composable."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any

from connive.adapters import AdapterConfig, create_adapter
from connive.harnesses import custom_spec, upsert_harness

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_adapter_messages(config: AdapterConfig, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    stdin = io.BytesIO(("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8"))
    stdout = io.BytesIO()
    adapter = create_adapter(config, stdin=stdin, stdout=stdout)
    adapter.run()
    return [json.loads(line) for line in stdout.getvalue().decode("utf-8").splitlines() if line.strip()]


class UniversalAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-adapters-test-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_acp_passthrough_proxies_and_injects_system_prompt_once(self) -> None:
        script = _write_script(
            self.root / "fake-agy",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'protocolVersion': 1}}), flush=True)\n"
            "    elif m == 'session/new':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'sessionId': 's-1'}}), flush=True)\n"
            "    elif m == 'session/prompt':\n"
            "        texts = [b.get('text', '') for b in msg['params']['prompt']]\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'sessionId': 's-1', 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '|'.join(texts)}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'stopReason': 'end_turn'}}), flush=True)\n",
        )
        cfg = AdapterConfig(
            name="agy",
            protocol="acp",
            command=(str(script),),
            cwd=self.root,
            system_prompt="ROLE: lead",
        )
        out = _run_adapter_messages(
            cfg,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(self.root)}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": "s-1", "prompt": [{"type": "text", "text": "hello"}]},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/prompt",
                    "params": {"sessionId": "s-1", "prompt": [{"type": "text", "text": "second"}]},
                },
            ],
        )
        updates = [m["params"]["update"]["content"]["text"] for m in out if m.get("method") == "session/update"]
        self.assertEqual(updates, ["ROLE: lead|hello", "second"])

    def test_codex_app_server_adapter_roundtrip_and_auto_approval(self) -> None:
        script = _write_script(
            self.root / "fake-codex",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'id': msg['id'], 'result': {'ok': True}}), flush=True)\n"
            "    elif m == 'thread/start':\n"
            "        print(json.dumps({'id': msg['id'], 'result': {'thread': {'id': 'thr-1'}}}), flush=True)\n"
            "    elif m == 'turn/start':\n"
            "        print(json.dumps({'id': msg['id'], 'result': {'turn': {'id': 'turn-1'}}}), flush=True)\n"
            "        print(json.dumps({'id': 99, 'method': 'item/commandExecution/requestApproval', 'params': {}}), flush=True)\n"
            "        approval = json.loads(sys.stdin.readline())\n"
            "        assert approval['result']['decision'] == 'accept'\n"
            "        print(json.dumps({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thr-1', 'delta': 'done!'}}), flush=True)\n"
            "        print(json.dumps({'method': 'turn/completed', 'params': {'threadId': 'thr-1', 'turn': {'id': 'turn-1', 'status': 'completed'}}}), flush=True)\n",
        )
        cfg = AdapterConfig(
            name="codex",
            protocol="codex-app-server",
            command=(str(script),),
            cwd=self.root,
            model="gpt-5.4",
            reasoning_effort="high",
        )
        out = _run_adapter_messages(
            cfg,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(self.root)}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": "thr-1", "prompt": [{"type": "text", "text": "optimize"}]},
                },
            ],
        )
        by_id = {m["id"]: m for m in out if "id" in m}
        self.assertEqual(by_id[2]["result"]["sessionId"], "thr-1")
        self.assertEqual(by_id[3]["result"]["stopReason"], "end_turn")
        chunks = [
            m["params"]["update"]["content"]["text"]
            for m in out
            if m.get("method") == "session/update"
            and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        self.assertIn("done!", chunks)

    def test_claude_stream_json_adapter_handles_replay_tools_and_completion(self) -> None:
        script = _write_script(
            self.root / "fake-claude",
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "assert '--strict-mcp-config' not in sys.argv\n"
            "assert '--tools' not in sys.argv\n"
            "assert '--append-system-prompt' in sys.argv\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    if msg.get('type') == 'user':\n"
            "        print(json.dumps({'type': 'user', 'isReplay': True, 'uuid': msg['uuid']}), flush=True)\n"
            "        print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'hi from claude'}]}}), flush=True)\n"
            "        print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False}), flush=True)\n",
        )
        cfg = AdapterConfig(
            name="claude",
            protocol="claude-stream-json",
            command=(str(script),),
            cwd=self.root,
            system_prompt="ROLE: reviewer",
        )
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        adapter = create_adapter(cfg, stdin=stdin, stdout=stdout)
        # Step manually so we can read the dynamically generated sessionId.
        adapter.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        adapter.dispatch({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(self.root)}})
        initial = [json.loads(l) for l in stdout.getvalue().decode("utf-8").splitlines()]
        sid = initial[1]["result"]["sessionId"]
        adapter.dispatch(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "review PR"}]},
            }
        )
        assert adapter.prompt_thread is not None
        adapter.prompt_thread.join(timeout=5)
        adapter.close()
        all_msgs = [json.loads(l) for l in stdout.getvalue().decode("utf-8").splitlines()]
        by_id = {m["id"]: m for m in all_msgs if "id" in m}
        self.assertEqual(by_id[3]["result"]["stopReason"], "end_turn")
        texts = [
            m["params"]["update"]["content"]["text"]
            for m in all_msgs
            if m.get("method") == "session/update"
            and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
        ]
        self.assertIn("hi from claude", texts)

    def test_pi_rpc_adapter_supports_omp_agent_end_and_pi_agent_settled(self) -> None:
        for end_event in ("agent_end", "agent_settled"):
            with self.subTest(end_event=end_event):
                script = _write_script(
                    self.root / f"fake-{end_event}",
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    "assert '--no-extensions' not in sys.argv\n"
                    "for line in sys.stdin:\n"
                    "    req = json.loads(line)\n"
                    "    if req['type'] == 'get_state':\n"
                    "        print(json.dumps({'id': req['id'], 'type': 'response', 'success': True, 'data': {'sessionId': 'omp-1'}}), flush=True)\n"
                    "    elif req['type'] == 'prompt':\n"
                    "        print(json.dumps({'id': req['id'], 'type': 'response', 'success': True, 'data': {}}), flush=True)\n"
                    "        print(json.dumps({'type': 'message_update', 'assistantMessageEvent': {'type': 'text_delta', 'delta': 'omp ok'}}), flush=True)\n"
                    f"        print(json.dumps({{'type': '{end_event}'}}), flush=True)\n",
                )
                cfg = AdapterConfig(
                    name="omp",
                    protocol="pi-rpc",
                    command=(str(script), "--mode", "rpc"),
                    cwd=self.root,
                )
                out = _run_adapter_messages(
                    cfg,
                    [
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(self.root)}},
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "session/prompt",
                            "params": {"sessionId": "omp-1", "prompt": [{"type": "text", "text": "go"}]},
                        },
                    ],
                )
                by_id = {m["id"]: m for m in out if "id" in m}
                self.assertEqual(by_id[2]["result"]["sessionId"], "omp-1")
                self.assertEqual(by_id[3]["result"]["stopReason"], "end_turn")

    def test_cli_turn_adapter_placeholder_and_stdin_fallback_and_cli_entrypoint(self) -> None:
        script = _write_script(
            self.root / "fake-ori",
            f"#!{sys.executable}\n"
            "import sys\n"
            "text = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read().strip()\n"
            "print('REPLY:' + text)\n",
        )
        reg = self.root / "agents.json"
        spec = custom_spec("ori-test", command=(str(script), "{prompt}"), protocol="cli-turn")
        upsert_harness(spec, reg)

        # Invoke via `connive acp-adapter ori-test` subprocess!
        proc = subprocess.Popen(
            [sys.executable, "-m", "connive", "acp-adapter", "ori-test", "--cwd", str(self.root), "--registry", str(reg)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(self.root)}}) + "\n"
        )
        proc.stdin.flush()
        r1 = json.loads(proc.stdout.readline())
        r2 = json.loads(proc.stdout.readline())
        self.assertIn("agentInfo", r1["result"])
        sid = r2["result"]["sessionId"]
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "ping"}]},
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        proc.stdin.close()
        remaining = [json.loads(line) for line in proc.stdout.read().splitlines() if line.strip()]
        proc.wait(timeout=5)
        proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(any("REPLY:ping" in json.dumps(m) for m in remaining))
        self.assertTrue(any(m.get("id") == 3 and m["result"]["stopReason"] == "end_turn" for m in remaining))


class ContainerComposableModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="connive-container-comp-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load_module(self, rel_path: str, name: str):
        path = REPO_ROOT / rel_path
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_codex_claude_pi_composable_mode_preserves_existing_user_mcps(self) -> None:
        swarm_mcp = self.root / "swarm-mcp.json"
        swarm_mcp.write_text(
            json.dumps({"mcpServers": {"board": {"type": "stdio", "command": "node", "args": ["board.cjs"]}}}),
            encoding="utf-8",
        )
        saved_env = dict(os.environ)
        try:
            os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:4180"
            os.environ["ANTHROPIC_API_KEY"] = "test-placeholder"
            os.environ["HARNESS_MODE"] = "composable"

            # Codex additive TOML merge + omits multi_agent=False
            codex_home = self.root / "codex_home"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text(
                '[mcp_servers.blender]\ncommand = "uvx"\nargs = ["blender-mcp"]\n',
                encoding="utf-8",
            )
            os.environ["CODEX_HOME"] = str(codex_home)
            os.environ["AGENT_HARNESS"] = "codex"
            codex_mod = self._load_module("core/agent/codex/config.py", "test_codex_cfg")
            codex_mod.configure(mcp_config=swarm_mcp)
            parsed = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
            self.assertIn("blender", parsed["mcp_servers"])
            self.assertIn("board", parsed["mcp_servers"])
            self.assertNotIn("agents", parsed)

            # Claude additive JSON merge + omits skill_guard & builtin agent disable
            claude_home = self.root / "claude_home"
            claude_home.mkdir()
            (claude_home / "mcp.json").write_text(
                json.dumps({"mcpServers": {"browser": {"command": "browser-mcp"}}}),
                encoding="utf-8",
            )
            os.environ["CLAUDE_CONFIG_DIR"] = str(claude_home)
            os.environ["AGENT_HARNESS"] = "claude"
            claude_mod = self._load_module("core/agent/claude/config.py", "test_claude_cfg")
            claude_mod.configure(mcp_config=swarm_mcp)
            c_mcp = json.loads((claude_home / "mcp.json").read_text(encoding="utf-8"))
            c_set = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("browser", c_mcp["mcpServers"])
            self.assertIn("board", c_mcp["mcpServers"])
            self.assertNotIn("hooks", c_set)
            self.assertNotIn("CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS", c_set["env"])

            # Pi additive JSON merge + multimodal input
            pi_home = self.root / "pi_home"
            pi_home.mkdir()
            (pi_home / "mcp.json").write_text(
                json.dumps({"mcpServers": {"custom": {"command": "custom-mcp"}}}),
                encoding="utf-8",
            )
            os.environ["PI_CODING_AGENT_DIR"] = str(pi_home)
            os.environ["AGENT_HARNESS"] = "pi"
            pi_mod = self._load_module("core/agent/pi/config.py", "test_pi_cfg")
            pi_mod.configure(mcp_config=swarm_mcp)
            p_mcp = json.loads((pi_home / "mcp.json").read_text(encoding="utf-8"))
            p_models = json.loads((pi_home / "models.json").read_text(encoding="utf-8"))
            self.assertIn("custom", p_mcp["mcpServers"])
            self.assertIn("board", p_mcp["mcpServers"])
            self.assertIn("image", p_models["providers"]["connive"]["models"][0]["input"])
        finally:
            os.environ.clear()
            os.environ.update(saved_env)


if __name__ == "__main__":
    unittest.main()
