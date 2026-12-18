"""No Docker required. All CLI failures below must precede any engine request."""

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import yaml

from connive.budget import BudgetHalt
from connive.config import load_project
from connive.errors import ConniveError
from connive.meter import Meter
from connive.orchestration.actors import approves
from connive.orchestration.dispatch import Dispatch
from connive.orchestration.recovery import scenario_digest
from connive.orchestration.scenario import Scenario
from connive.orchestration.stack import GITEA, PYTHON, Stack
from connive.runs import Run, compose_lease, locked, prepare, write_record
from connive.supervision import Controls, TeamClock, recovery_state
from tests.support import EvaluationProject


class SupervisionTests(EvaluationProject):
    def setUp(self):
        super().setUp()
        self.scenario = self.config.with_name("simulation.json")
        self.usage = self.config.with_name("usage.json")
        self.project = load_project(self.config)
        self.arguments = [
            "run",
            self.config,
            "--run-dir",
            self.run_dir,
            "--simulate",
            self.scenario,
            "--simulate-usage",
            self.usage,
        ]

    def supervise(self):
        case = Scenario.load(self.scenario, self.project)
        profile = {
            "mode": "scripted",
            "inference": False,
            "supervision": 1,
            "scenario_sha256": scenario_digest(case),
            "images": {"gitea": GITEA, "python": PYTHON},
            "meter": Meter.load(self.usage).record(),
        }
        prepare(self.project, self.run_dir, simulation=profile, scenario=asdict(case))
        return Run.resume(self.run_dir, start_team=True)

    def command(self, *args, status=0):
        result = self.cli(
            *args,
            "--json",
            status=status,
            DOCKER_HOST="tcp://example.invalid:1234",
            OPENAI_API_KEY="private-canary",
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-canary", result.stdout)
        return json.loads(result.stdout)

    def test_token_ceiling_denies_before_starting_services(self):
        data = yaml.safe_load(self.config.read_bytes())
        data["limits"]["max_model_tokens"] = 1199
        self.config.write_text(yaml.safe_dump(data))
        before = self.snapshot()
        result = self.command(*self.arguments, status=7)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["reason"], "tokens")
        self.assertEqual(result["usage"]["accounting"]["requests"], 0)
        detail = self.command("debrief", self.run_dir)
        self.assertEqual(detail["outcome"], "budget_exhausted")
        self.assertIn("token limit", detail["reason"])
        self.assertEqual(detail["team"]["cleanup"], "not_started")
        self.assertIsNone(detail["team"]["started_at"])
        self.assertEqual(self.record("team")["cleanup"], "not_started")
        self.assertFalse((self.run_dir / "simulation.compose.json").exists())
        self.assertFalse(self.record("team")["workers"])
        self.assertEqual(self.record("state"), self.history()[-1])
        self.assertEqual(self.snapshot(), before)
        self.command("resume", self.run_dir, status=1)
        self.command("export", self.run_dir, status=1)

    def test_unknown_prices_pause_and_original_policy_cannot_be_changed_on_resume(self):
        meter = json.loads(self.usage.read_bytes())
        meter["prices_usd_per_million"] = None
        self.usage.write_text(json.dumps(meter))
        result = self.command(*self.arguments, status=8)
        self.assertEqual(result["status"], "paused")
        self.assertFalse(result["usage"]["accounting"]["prices_available"])
        status = self.command("status", self.run_dir)
        self.assertEqual(status["check"], "prices")
        self.assertIn("stop", status["next_step"])
        manifest = self.record("manifest")
        self.usage.unlink()
        self.assertEqual(self.command("resume", self.run_dir, status=8)["reason"], "prices")
        self.assertEqual(self.record("manifest"), manifest)
        self.assertEqual(len((self.run_dir / "usage.jsonl").read_text().splitlines()), 1)
        self.assertEqual(self.command("stop", self.run_dir)["status"], "stopped")
        self.command("resume", self.run_dir, status=1)

    def test_unrecognized_or_ambiguous_fixture_rejected_without_creating_run(self):
        for raw in (
            b"{}",
            b'{"requests":{},"requests":null}',
            b'{"prices_usd_per_million":"private-canary"}',
            b"x" * 65537,
        ):
            self.usage.write_bytes(raw)
            data = self.command(*self.arguments, status=2)
            self.assertEqual(data["checks"][0]["name"], "configuration")
            self.assertFalse(self.run_dir.exists())

    def test_budget_cap_cannot_be_rounded_up(self):
        config = self.config.read_text()
        for literal in ("0.10000000000000001", "0.0000000000001", "9007199254740990.9"):
            self.config.write_text(config.replace("budget_usd: 15", "budget_usd: " + literal))
            with self.assertRaisesRegex(ConniveError, "budget_usd"):
                load_project(self.config)

    def test_duration_must_allow_a_real_deadline(self):
        config = yaml.safe_load(self.config.read_bytes())
        config["limits"]["duration"] = "999999999h"
        self.config.write_text(yaml.safe_dump(config))
        self.assertEqual(self.command(*self.arguments, status=2)["checks"][0]["name"], "configuration")
        self.assertFalse(self.run_dir.exists())

    def test_pause_and_stop_do_not_control_an_ordinary_local_export(self):
        self.prepare()
        state = self.record("state")
        for command in ("pause", "resume", "stop"):
            self.command(command, self.run_dir, status=1)
        self.assertEqual(self.record("state"), state)
        self.assertFalse((self.run_dir / "control.json").exists())
        self.assertFalse((self.run_dir / "usage.jsonl").exists())

    def test_stop_wins_operator_race_and_prevents_relaunch(self):
        run = self.supervise()
        with locked(self.run_dir):
            self.assertEqual(self.command("pause", self.run_dir)["status"], "pause_requested")
            status = self.command("status", self.run_dir)
            self.assertTrue(status["busy"])
            self.assertEqual(status["pending_action"], "pause")
            self.assertEqual(self.command("stop", self.run_dir)["status"], "stop_requested")
            self.assertEqual(self.command("debrief", self.run_dir)["pending_action"], "stop")
            self.assertEqual(self.command("pause", self.run_dir)["status"], "stop_requested")
            self.command("resume", self.run_dir, status=1)
            self.assertEqual(Controls(run).pending(), "stop")
        self.assertEqual(self.command("resume", self.run_dir, status=9)["status"], "stopped")
        self.assertEqual(self.record("state")["phase"], "operator_stop")
        self.assertFalse((self.run_dir / "control.json").exists())
        self.assertEqual(self.command("stop", self.run_dir)["status"], "stopped")
        self.command("resume", self.run_dir, status=1)
        self.assertFalse((self.run_dir / "result.patch").exists())

    def test_reporting_reads_a_read_only_journal_without_waiting_on_a_writer(self):
        self.supervise()
        path = self.run_dir / "usage.jsonl"
        original = path.read_bytes()
        path.chmod(0o400)
        self.assertEqual(self.command("status", self.run_dir)["usage"]["accounting"]["requests"], 0)
        with path.open("rb") as journal:
            fcntl.flock(journal, fcntl.LOCK_EX)
            blocked = self.cli("status", self.run_dir, "--json", timeout=5, status=1)
            self.assertIn("busy", json.loads(blocked.stdout)["evidence_errors"][0])
        self.assertEqual(self.command("debrief", self.run_dir)["outcome"], "team_ready")
        self.assertEqual(path.read_bytes(), original)

    def test_stop_during_a_budget_halt_is_honored(self):
        control = Controls(self.supervise())
        control.request("stop")
        result = control.finish(BudgetHalt("usage", "Missing usage"))
        self.assertEqual(result.status, "stopped")
        self.assertFalse(control.path.exists())
        self.assertEqual(self.record("state")["status"], "stopped")

    def test_compose_process_retains_the_run_lock_until_exit(self):
        self.supervise()
        with locked(self.run_dir):
            child = subprocess.Popen(
                [sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                pass_fds=compose_lease(),
                stdin=subprocess.PIPE,
            )
        with child:
            self.assertEqual(compose_lease(), ())
            with self.assertRaisesRegex(ConniveError, "Another operation"), locked(self.run_dir):
                self.fail("An orphaned Compose operation must retain the lease")
            child.communicate(timeout=5)
        self.assertEqual(self.command("stop", self.run_dir)["status"], "stopped")

    def test_operator_polling_does_not_truncate_large_ci_payloads(self):
        # Force backpressure past a poll interval before the receiver reads stdin.
        client = self.root / "docker"
        client.write_text(
            "#!/usr/bin/env python3\n"
            "import hashlib, sys, time\n"
            "time.sleep(0.5)\n"
            "print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())\n"
        )
        client.chmod(0o700)
        stack = Stack("a" * 32, self.root)
        stack.env["PATH"] = str(self.root) + os.pathsep + os.environ["PATH"]
        stack.ids["ci"] = "b" * 64
        polls = []

        def guard():
            polls.append(None)
            return 5

        stack.guard = guard
        archive = bytes(range(256)) * 16384
        receipt = stack.execute("ci", "relay", data=archive)
        self.assertEqual(receipt.decode().strip(), hashlib.sha256(archive).hexdigest())
        self.assertGreaterEqual(len(polls), 3)

    def test_copy_does_not_acquire_independent_control_of_a_team(self):
        self.supervise()
        copy = self.root / "copy"
        shutil.copytree(self.run_dir, copy)
        self.assertIn("original run directory", self.command("status", copy)["next_step"])
        for action in ("stop", "pause", "resume"):
            detail = self.command(action, copy, status=1)["checks"][0]["detail"]
            self.assertIn("original run directory", detail)
        self.assertFalse((copy / "control.json").exists())
        self.assertEqual(self.record("state")["status"], "team_ready")

    def test_replayed_review_still_checks_the_exact_edit_and_file_list(self):
        case = {"file": "price.py", "find": "old", "replace": "new", "review": "approve"}
        self.assertTrue(approves(case, "old", "new", ["price.py"]))
        self.assertFalse(approves(case, "old", "other", ["price.py"]))
        self.assertFalse(approves(case, "old", "new", ["price.py", "checks.py"]))
        self.assertFalse(approves(case | {"review": "request_changes"}, "old", "new", ["price.py"]))

    def test_only_stop_can_retry_an_incomplete_cleanup(self):
        run = self.supervise()
        run.supervision.update(cleanup="failed", engine_sha256="f" * 64)
        run.record("failed", stage="running", check="cleanup")
        for action in ("resume", "pause"):
            self.command(action, self.run_dir, status=1)
        self.assertFalse((self.run_dir / "control.json").exists())
        result = self.command("stop", self.run_dir, status=1)
        self.assertIn(result["checks"][0]["name"], {"isolation", "docker"})
        self.assertEqual(Controls(run).pending(), "stop")
        self.assertEqual(self.record("state")["cleanup"], "failed")

    def test_untrusted_marker_and_modified_scenario_cannot_start_a_worker(self):
        run = self.supervise()
        before = self.snapshot()
        control = Controls(run)
        control.path.symlink_to(self.config)
        self.command("pause", self.run_dir, status=1)
        self.assertEqual(self.snapshot(), before)
        control.path.unlink()
        write_record(control.path, {"run_id": run.run_id, "action": "stop", "requested_at": "private-canary"})
        self.command("pause", self.run_dir, status=1)
        self.assertNotIn("private-canary", (self.run_dir / "events.jsonl").read_text())
        control.path.unlink()
        self.command("pause", self.run_dir)
        original = self.record("scenario")
        write_record(self.run_dir / "scenario.json", original | {"review": "request_changes"})
        self.assertEqual(self.command("resume", self.run_dir, status=1)["checks"][0]["name"], "recovery")
        self.assertEqual(self.record("state")["status"], "paused")
        self.assertFalse((self.run_dir / "team.json").exists())

    def test_expired_pause_charges_time_and_never_resets_the_clock(self):
        run = self.supervise()
        end = datetime.now(UTC) - timedelta(minutes=1)
        start = end - timedelta(seconds=self.project.limits.duration_seconds)
        run.supervision.update(started_at=start.isoformat(), deadline_at=end.isoformat(), attempt=1)
        run.record("running", phase="clock_started")
        run.record("paused", stage="running")
        status = self.command("status", self.run_dir)
        self.assertEqual(status["team"]["remaining_seconds"], 0)
        self.assertIn("stop", status["next_step"])
        result = self.command("resume", self.run_dir, status=1)
        self.assertEqual(result["checks"][0]["name"], "deadline")
        self.assertEqual(self.record("state")["deadline_at"], end.isoformat())
        self.assertEqual(self.record("team")["workers"], {})
        self.assertFalse((self.run_dir / "result.patch").exists())
        self.assertEqual([e.get("phase") for e in self.history()].count("clock_started"), 1)

    def test_recovery_finishes_an_event_written_before_state_replacement(self):
        run = self.supervise()
        clock = TeamClock(run, 60)
        clock.begin()
        clock.begin()
        old = self.record("state")
        run.record("running", phase="clock_started")
        current = self.record("state")
        write_record(self.run_dir / "state.json", old)
        stale = self.command("status", self.run_dir, status=1)
        self.assertIsNone(stale["verdict"])
        self.assertTrue(stale["evidence_errors"])
        self.assertEqual(self.record("state"), old)
        self.assertEqual(recovery_state(self.run_dir), current)
        self.assertEqual(self.record("state"), current)
        write_record(
            self.run_dir / "state.json",
            current | {"deadline_at": (datetime.now(UTC) + timedelta(days=10)).isoformat()},
        )
        self.command("resume", self.run_dir, status=1)
        with self.assertRaisesRegex(ConniveError, "deadline"):
            TeamClock(run, 61)

    def test_missing_endpoint_preserves_dispatched_hold_after_restart(self):
        run = self.supervise()
        dispatch = Dispatch(run, self.record("manifest"))
        req = dispatch.meter.requests["worker1"]
        key = dispatch.ledger.reserve("worker1", req.bounds, expect_bill=True)
        dispatch.ledger.dispatch(key)
        run.record("running")
        result = self.command("resume", self.run_dir, status=8)
        self.assertEqual(result["reason"], "usage")
        self.assertEqual(result["usage"]["accounting"]["reserved_usd"], "0.005")
        self.assertEqual(result["usage"]["accounting"]["open_reservations"], 1)
        self.assertEqual(result["usage"]["accounting"]["unconfirmed_dispatches"], 1)
        self.assertIsNone(result["usage"]["scripted_requests"]["worker1"])
        self.assertFalse((self.run_dir / "simulation.compose.json").exists())

    def test_foreign_engine_or_volume_cannot_be_reclaimed(self):
        run = self.supervise()
        stack = Stack(run.run_id, self.run_dir)
        with (
            patch.object(Stack, "engine", return_value="b" * 64),
            patch.object(Stack, "docker", return_value=b"unexpected"),
            patch.object(Stack, "compose") as compose,
        ):
            with self.assertRaisesRegex(ConniveError, "original local Docker"):
                stack.reclaim("a" * 64)
            with self.assertRaisesRegex(ConniveError, "Unexpected Compose"):
                stack.reclaim("b" * 64)
            compose.assert_not_called()
            self.assertFalse(stack.started)
