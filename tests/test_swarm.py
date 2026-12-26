"""Tests for heterogeneous roster planning, Compose generation, host+container swarm orchestration,
staged wake, dynamic spawning, loopback preview ingress, and board Bearer token auth."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from connive.config import AgentSpec, load_project
from connive.errors import ConniveError
from connive.harnesses import preset_spec, save_registry
from connive.orchestration.swarm import LocalSwarmBus, SwarmOptions, SwarmOrchestrator
from connive.preflight import plan_project
from connive.repository import commit, git
from connive.runs import Run, prepare

MOCK_ACP_AGENT = textwrap.dedent(
    """\
    import json, os, sys, urllib.request

    slot = os.environ.get("AGENT_NAME", "agent")
    session_file = os.environ.get("CONNIVE_SESSION_FILE", "")
    session = json.loads(open(session_file, encoding="utf-8").read()) if session_file and os.path.exists(session_file) else {}
    turn = 0

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    def post_board(note_type, content):
        url = session.get("board_url", "").rstrip("/") + f"/board/{session.get('board_id', 'main')}/note"
        req = urllib.request.Request(
            url,
            data=json.dumps({"thread_id": slot, "type": note_type, "content": content}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {session.get('board_token', '')}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": f"sess-{slot}-{turn}"}})
        elif method == "session/prompt":
            turn += 1
            prompt_text = ""
            for block in (msg.get("params") or {}).get("prompt") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    prompt_text += str(block.get("text") or "")
            if slot == "lead" and turn == 1 and session.get("board_url"):
                post_board("FACT", "PLAN_READY: stage 1 agents may start")
            reply = f"[{slot} turn {turn}] saw: {prompt_text[:600]}"
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": (msg.get("params") or {}).get("sessionId"),
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}},
                },
            })
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
        elif method == "session/cancel":
            pass
    """
)


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "test_app.py").write_text(
        "import unittest, app\nclass T(unittest.TestCase):\n    def test_v(self): self.assertEqual(app.VALUE, 1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)


class HeterogeneousPlanningAndComposeTests(unittest.TestCase):
    def test_heterogeneous_roster_gpu_native_provider_ingress_and_mixed_host_container(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo)
            cfg_path = root / "connive.yaml"
            cfg_path.write_text(
                textwrap.dedent(
                    f"""\
                    repository: {repo}
                    goal: Build a heterogeneous multi-agent swarm feature.
                    team:
                      coordination: lead
                      harness_mode: composable
                      max_workers: 6
                      agents:
                        - name: lead
                          harness: claude
                          role: lead
                          model: claude-opus-4-6
                          execution: container
                          wake_stage: 0
                          provider: native
                          resources:
                            cpus: 2
                            memory: 8g
                            gpus: "1"
                          expose_port: 8080
                        - name: impl
                          harness: codex
                          role: engineer
                          model: gpt-5.3-codex
                          execution: container
                          wake_stage: 1
                        - name: local-agy
                          harness: agy
                          role: reviewer
                          execution: host
                          wake_stage: 1
                    limits:
                      duration: unbounded
                      max_model_tokens: 2000000
                      budget_usd: 25
                    verification:
                      tests: python3 -m unittest discover
                    network: allowlist
                    delivery: local
                    swarm:
                      human: eric
                      chat:
                        allow_channels: true
                        allow_files: true
                      retirement:
                        allow_retire: false
                        auto_replace: false
                      ingress:
                        enabled: true
                    """
                ),
                encoding="utf-8",
            )
            project = load_project(cfg_path)
            self.assertEqual(project.team.coordination, "lead")
            self.assertTrue(project.limits.unbounded)
            self.assertTrue(project.swarm.ingress_enabled)
            self.assertEqual(len(project.team.roster), 3)

            plan = plan_project(project)
            self.assertEqual(plan.checks[0].status, "passed")

            run_dir = root / "run1"
            prepared = prepare(project, run_dir)
            self.assertEqual(prepared["status"], "prepared")
            compose_doc = yaml.safe_load((run_dir / "compose.yaml").read_text(encoding="utf-8"))
            services = compose_doc["services"]
            # Container slots exist; host slot does NOT spawn a container.
            self.assertIn("agent-lead", services)
            self.assertIn("agent-impl", services)
            self.assertNotIn("agent-local-agy", services)
            # Loopback-only preview ingress on agent-lead.
            self.assertEqual(services["agent-lead"]["ports"], ["127.0.0.1:8080:8080"])
            # NVIDIA GPU reservation emitted on agent-lead.
            devices = services["agent-lead"]["deploy"]["resources"]["reservations"]["devices"]
            self.assertEqual(devices[0]["driver"], "nvidia")
            self.assertEqual(devices[0]["capabilities"], ["gpu"])
            # Native provider domain added to egress-filter allowlist.
            self.assertIn("api.anthropic.com", services["egress-filter"]["environment"]["ALLOW_DOMAINS"])
            # Multi-provider route JSON emitted for non-native container slot.
            routes = json.loads(services["egress-proxy"]["environment"]["UPSTREAM_ROUTES_JSON"])
            self.assertIn("connive-impl", routes)
            self.assertEqual(routes["connive-impl"]["model"], "gpt-5.3-codex")
            # Mixed swarm board uses harness-neutral placeholder.
            self.assertIn("MCP_BOARD", services["board-service"]["environment"]["MCP_BOARD"])
            # Per-slot role prompts generated.
            self.assertTrue((run_dir / "prompts" / "lead.md").is_file())
            self.assertTrue((run_dir / "prompts" / "local-agy.md").is_file())


class HostSwarmOrchestrationTests(unittest.TestCase):
    def test_staged_wake_steer_rescue_dynamic_spawn_and_board_bearer_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_repo(repo)
            mock_script = root / "mock_acp.py"
            mock_script.write_text(MOCK_ACP_AGENT, encoding="utf-8")

            reg_path = root / "agents.json"
            save_registry(
                {
                    "agy": preset_spec("agy"),
                    "claude": preset_spec("claude"),
                    "codex": preset_spec("codex"),
                },
                reg_path,
            )
            cfg_path = root / "connive.yaml"
            cfg_path.write_text(
                textwrap.dedent(
                    f"""\
                    repository: {repo}
                    goal: Coordinate a 2-stage host swarm.
                    team:
                      coordination: lead
                      max_workers: 3
                      agents:
                        - name: lead
                          harness: claude
                          role: lead
                          execution: host
                          wake_stage: 0
                        - name: impl
                          harness: agy
                          role: engineer
                          execution: host
                          wake_stage: 1
                    limits:
                      duration: 10m
                      max_model_tokens: 100000
                      budget_usd: 5
                    verification:
                      tests: python3 -m unittest discover
                    network: offline
                    delivery: local
                    swarm:
                      human: eric
                    """
                ),
                encoding="utf-8",
            )
            project = load_project(cfg_path)
            run_dir = root / "run-swarm"
            prepare(project, run_dir)
            run = Run.resume(run_dir)

            bus = LocalSwarmBus(run_dir, run_dir / "_seed", goal=project.goal)
            bus.start()
            opts = SwarmOptions(
                registry_path=reg_path,
                local_bus=True,
                stage_wait_seconds=5.0,
                poll_interval_seconds=0.05,
                auto_stop_on_idle=False,
                adapter_commands={
                    "lead": (sys.executable, str(mock_script)),
                    "impl": (sys.executable, str(mock_script)),
                    "extra": (sys.executable, str(mock_script)),
                },
            )
            orch = SwarmOrchestrator(run, project, options=opts, bus=bus)

            # Run orchestrator in background thread and exercise live control plane + dynamic spawn.
            result_box: dict = {}

            def _run_swarm():
                result_box["report"] = orch.execute()

            worker_thread = threading.Thread(target=_run_swarm, daemon=True)
            worker_thread.start()

            try:
                # Wait for stage 0 (lead) to publish PLAN_READY and stage 1 (impl) to wake & finish turn 1.
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if (
                        bus.has_plan_ready()
                        and "impl" in orch._workers
                        and orch._workers["impl"].turns >= 1
                    ):
                        break
                    time.sleep(0.05)

                self.assertTrue(bus.has_plan_ready(), "Stage 0 lead should publish PLAN_READY on board")
                self.assertIn("lead", orch._workers)
                self.assertIn("impl", orch._workers)
                self.assertGreaterEqual(orch._workers["impl"].turns, 1)

                # Verify 0600 permissions on per-worker session file.
                sess_mode = stat.S_IMODE(os.stat(orch._workers["lead"].session_file).st_mode)
                self.assertEqual(sess_mode, 0o600)

                # Verify board Bearer token auth rejects spoofed/unauthenticated requests with 403.
                bad_req = urllib.request.Request(
                    f"{bus.base_url}/board/main/read?viewer=lead",
                    headers={"Authorization": "Bearer wrong-token"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)

                # Exercise live `steer` via control/run.json -> delivered to lead.
                prev_lead_turns = orch._workers["lead"].turns
                orch._run_control.append_directive(
                    orch.control_file, "Focus on test coverage", target="lead", sender="eric"
                )
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and orch._workers["lead"].turns <= prev_lead_turns:
                    time.sleep(0.05)
                self.assertGreater(orch._workers["lead"].turns, prev_lead_turns)
                self.assertIn("Focus on test coverage", orch._workers["lead"].last_output)

                # Exercise live `rescue` via control/rescue.impl.json -> same slot ID, rescue snapshot created.
                orch._run_control.write_rescue_marker(
                    orch.control_dir, "impl", reason="loop detected", instruction="Re-read issue #1"
                )
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and orch._workers["impl"].rescues < 1:
                    time.sleep(0.05)
                self.assertEqual(orch._workers["impl"].rescues, 1)
                self.assertTrue(list(orch._workers["impl"].trajectories_dir.glob("rescue-*.jsonl")))

                # Exercise dynamic worker spawn up to max_workers=3, and verify 4th fails cap check.
                extra_worker = orch.spawn_worker(
                    AgentSpec(name="extra", harness="codex", role="tester", execution="host"),
                    prompt="Verify edge cases",
                )
                self.assertTrue(extra_worker.wait_idle(timeout=10.0))
                self.assertGreaterEqual(extra_worker.turns, 1)
                with self.assertRaises(ConniveError):
                    orch.spawn_worker(AgentSpec(name="overflow", harness="codex", execution="host"))

                # Push a real commit from extra worker to the loopback bare repo to test main sync.
                (extra_worker.workspace_dir / "swarm_added.txt").write_text("hello swarm\n", encoding="utf-8")
                git(extra_worker.workspace_dir, "add", "swarm_added.txt")
                git(extra_worker.workspace_dir, "commit", "-q", "-m", "swarm change")
                git(extra_worker.workspace_dir, "push", "-q", "origin", "main")
                pushed_sha = commit(extra_worker.workspace_dir, "HEAD")

                # Stop cleanly via control/run.json.
                orch._run_control.update_control(orch.control_file, stopped=True)
                worker_thread.join(timeout=10.0)
                self.assertFalse(worker_thread.is_alive())

                report = result_box["report"]
                self.assertEqual(report["mode"], "swarm")
                self.assertEqual(report["team_head"], pushed_sha)
                self.assertEqual(commit(run_dir / "_seed", "HEAD"), pushed_sha)
                self.assertEqual(set(report["workers"].keys()), {"lead", "impl", "extra"})
                self.assertTrue((run_dir / "swarm-transcript.jsonl").is_file())
            finally:
                if worker_thread.is_alive():
                    orch._run_control.update_control(orch.control_file, stopped=True)
                    worker_thread.join(timeout=5.0)
                bus.close()


if __name__ == "__main__":
    unittest.main()
