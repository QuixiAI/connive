"""Tests for the live human control plane (`steer`/`extend`/`policy`/`rescue`),
hot-reloaded deadline rescheduling, `lead` + `monitor` skills, `spawn_worker`, and per-agent MCP prefixes."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core" / "common"))
import run_control

from skills.infra.config import SkillConfig
from skills.infra.host import RunConfig, SkillError
from skills.infra.runtime import Runtime
from skills.infra.testing import FakeHost
from skills.library.deadline import register_deadline
from skills.library.lead import register_lead
from skills.library.monitor import register_monitor


class RunControlAndCliTests(unittest.TestCase):
    def test_cli_steer_extend_policy_and_rescue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-ctrl"
            run_dir.mkdir(parents=True)
            control_file = run_dir / "control" / "run.json"
            run_control.write_control(control_file, start_ms=1_000_000, seconds=3600, max_model_tokens=100_000)
            self.assertTrue(run_control.refresh_allowed(control_file, now_ms=1_000_000))

            def run_cli(*args: str) -> dict:
                proc = subprocess.run(
                    [sys.executable, "-m", "connive", *args, "--json"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                return json.loads(proc.stdout)

            steered = run_cli("steer", str(run_dir), "Pivot to caching", "--to", "lead")
            self.assertEqual(steered["status"], "steered")
            self.assertEqual(steered["directive"]["target"], "lead")
            self.assertEqual(steered["directive"]["message"], "Pivot to caching")

            extended = run_cli("extend", str(run_dir), "--duration", "+2h", "--tokens", "+500000", "--budget-usd", "+10")
            self.assertEqual(extended["status"], "extended")
            self.assertEqual(extended["control"]["max_model_tokens"], 600_000)
            self.assertEqual(extended["control"]["budget_usd"], 10.0)

            unbounded = run_cli("extend", str(run_dir), "--duration", "unbounded")
            self.assertIsNone(unbounded["control"]["end_ms"])
            self.assertTrue(run_control.refresh_allowed(control_file, now_ms=999_999_999_999))

            pol = run_cli("policy", str(run_dir), "--auto-replace", "off", "--allow-retire", "off")
            self.assertFalse(pol["control"]["auto_replace"])
            self.assertFalse(pol["control"]["allow_retire"])
            self.assertFalse(run_control.refresh_allowed(control_file, now_ms=1_000_000))
            self.assertFalse(run_control.retire_allowed(control_file))

            # Container acp dir also receives rescue.json when present.
            acp_slot = run_dir / "acp" / "worker1"
            acp_slot.mkdir(parents=True)
            rescued = run_cli("rescue", str(run_dir), "worker1", "--reason", "stuck loop", "--instruction", "try plan B")
            self.assertEqual(rescued["status"], "rescue_requested")
            self.assertTrue((run_dir / "control" / "rescue.worker1.json").is_file())
            self.assertTrue((acp_slot / "rescue.json").is_file())


class HotReloadDeadlineLeadMonitorAndSpawnTests(unittest.TestCase):
    def test_hot_reloaded_deadline_reschedules_and_unbounded_disables_reminders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            control_file = data_dir / "control" / "run.json"
            run_control.write_control(control_file, start_ms=0, seconds=3600)

            cfg = SkillConfig("deadline-hot-reload")
            register_deadline(cfg, landing_left=900, final_left=300)
            host = FakeHost(seconds=3600, root=data_dir)
            run_cfg = RunConfig(data=data_dir, directory=data_dir / "skills", seconds=3600, workers=host.slots())
            rt = Runtime(cfg, host, run_config=run_cfg)

            # Advance to t=2800s -> landing (2700s) fires once.
            host.clock = 2800.0
            rt.step(sync=True)
            self.assertEqual(len(host.board_posts), 1)
            self.assertEqual(host.board_posts[0]["title"], "landing")

            # Operator extends deadline by +1h (to 7200s -> new landing at 6300s).
            run_control.write_control(control_file, start_ms=0, seconds=7200)
            host.clock = 2900.0
            rt.step(sync=True)
            self.assertEqual(rt.end, 7200.0)
            # Still 1 post at t=2900s (not yet 6300s).
            self.assertEqual(len(host.board_posts), 1)

            # Advance to t=6400s -> landing fires AGAIN for the extended deadline!
            host.clock = 6400.0
            rt.step(sync=True)
            self.assertEqual(len(host.board_posts), 2)
            self.assertEqual(host.board_posts[1]["title"], "landing")

            # Operator switches to unbounded -> end becomes +inf, final does not fire.
            run_control.update_control(control_file, unbounded=True)
            host.clock = 7000.0
            rt.step(sync=True)
            self.assertTrue(math.isinf(rt.end))
            self.assertEqual(len(host.board_posts), 2)

    def test_lead_monitor_spawn_worker_and_per_agent_prompt_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            cfg = SkillConfig("swarm-skills")
            register_lead(cfg)
            register_monitor(cfg, human="eric")
            cfg.prompt("nudge", "Check ${MCP_BOARD}board_read now.")

            @cfg.on("chat.message", group="spawner")
            def on_chat(ctx):
                event = ctx.event or {}
                if "SPAWN_NOW" in str(event.get("text") or ""):
                    ctx.spawn_worker({"name": "team-specialist1", "harness": "codex"})
                    ctx.state["prompt_claude"] = ctx.prompt("nudge", agent="team-lead")
                    ctx.state["prompt_codex"] = ctx.prompt("nudge", agent="team-impl")

            host = FakeHost(workers=["team-lead", "team-impl"], root=data_dir)
            host.max_workers = 3
            run_cfg = RunConfig(
                data=data_dir,
                directory=data_dir / "skills",
                workers=host.slots(),
                agent={"harnesses": {"team-lead": "claude", "team-impl": "codex"}},
            )
            rt = Runtime(cfg, host, run_config=run_cfg)

            # 1. Lead posts PLAN_READY -> lead skill wakes team-impl via DM + chat announcement.
            host.push_event("board.entry", id=1, thread="team-lead", content="PLAN_READY: track A & B")
            rt.step(sync=True)
            self.assertTrue(rt.state["plan_ready"])
            self.assertEqual(len(host.dms), 1)
            self.assertEqual(host.dms[0]["agent"], "team-impl")

            # 2. Monitor detects containment-probe attempt and alerts @eric + writes swarm-transcript.jsonl.
            host.push_event("tool.begin", agent="team-impl", command="cat /var/run/docker.sock")
            rt.step(sync=True)
            self.assertTrue(any("@eric" in msg and "swarm-monitor alert" in msg for msg in host.chats))
            transcript = (data_dir / "skills" / "swarm-transcript.jsonl").read_text(encoding="utf-8")
            self.assertIn("docker.sock", transcript)

            # 3. Dynamic spawn_worker adds 3rd worker and per-agent MCP prefixes render distinctly!
            host.push_event("chat.message", sender="team-lead", text="SPAWN_NOW")
            rt.step(sync=True)
            self.assertIn("team-specialist1", host.slots())
            self.assertIn("mcp__board__board_read", rt.state["prompt_claude"])
            self.assertIn("mcp__board__board_read", rt.state["prompt_codex"])
            # Cap enforcement: spawning a 4th worker fails cleanly with SkillError.
            with self.assertRaises(SkillError):
                host.spawn_worker({"name": "team-overflow"})


if __name__ == "__main__":
    unittest.main()
