"""Real interruption, operator control, budget and recovery tests using local Compose."""

import hashlib
import json
import os
import subprocess
import time
from contextlib import contextmanager

import yaml

from connive.runs import locked
from tests.support import EvaluationProject


class DockerSupervisionTests(EvaluationProject):
    def setUp(self):
        super().setUp()
        self.process_env = (
            self.env
            | {
                key: os.environ[key]
                for key in ("HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT")
                if key in os.environ
            }
            | {"OPENAI_API_KEY": "private-canary"}
        )
        self.usage = self.config.with_name("usage.json")
        self.command = [
            "run",
            self.config,
            "--run-dir",
            self.run_dir,
            "--simulate",
            self.config.with_name("simulation.json"),
            "--simulate-usage",
            self.usage,
        ]
        self.before = self.snapshot()

    def configure(self, **changes):
        data = yaml.safe_load(self.config.read_bytes())
        data["limits"].update(changes)
        self.config.write_text(yaml.safe_dump(data))
        self.before = self.snapshot()

    def call(self, *args, status=0):
        result = self.cli(*args, "--json", timeout=210, status=status, **self.process_env)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-canary", result.stdout)
        return json.loads(result.stdout)

    def journal(self):
        return [json.loads(line) for line in (self.run_dir / "usage.jsonl").read_text().splitlines()]

    def resource_ids(self):
        project = "connive-" + self.record("state")["run_id"]
        ids = []
        for suffix in ("", "-evaluation"):
            label = "label=com.docker.compose.project=" + project + suffix
            for cmd in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q")):
                ids.extend(subprocess.check_output(["docker", *cmd, "--filter", label]).split())
        return ids

    def assert_clean(self):
        state = self.record("state")
        self.assertEqual(self.history()[-1], state)
        self.assertEqual(state["active_workers"], 0)
        self.assertFalse(self.resource_ids())
        self.assertEqual(self.snapshot(), self.before)
        for record in (
            "manifest.json",
            "team.json",
            "state.json",
            "events.jsonl",
            "usage.jsonl",
            "scenario.json",
        ):
            file = self.run_dir / record
            if file.exists():
                self.assertNotIn(b"private-canary", file.read_bytes())
        self.assertEqual(
            hashlib.sha256((self.run_dir / "usage.jsonl").read_bytes()).hexdigest(), state["usage_sha256"]
        )

    @contextmanager
    def running(self, phase, *, args=None):
        command = [*(args or self.command), "--json"]
        with subprocess.Popen(
            ["connive", *map(str, command)],
            cwd=self.root,
            env=self.process_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as child:
            try:
                deadline = time.monotonic() + 130
                path = self.run_dir / "events.jsonl"
                while child.poll() is None and time.monotonic() < deadline:
                    if path.is_file() and f'"phase": "{phase}"' in path.read_text():
                        break
                    time.sleep(0.025)
                else:
                    self.fail(f"Did not observe {phase} (controller exit {child.poll()})")
                yield child
            finally:
                if child.poll() is None:
                    child.terminate()
                child.communicate(timeout=110)

    def finish(self, child, code):
        stdout, stderr = child.communicate(timeout=110)
        self.assertEqual((child.returncode, stderr), (code, ""), stdout[:400])
        self.assertNotIn("private-canary", stdout)
        if code == -9:
            # A surviving Compose up/down retains the lease until it exits.
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                with locked(self.run_dir, busy_ok=True) as owner:
                    if owner:
                        break
                time.sleep(0.1)
            else:
                self.fail("Compose never released the run lock")
        return json.loads(stdout) if stdout else None

    def wait_for_ci(self, suffix=""):
        project = "connive-" + self.record("state")["run_id"] + suffix
        query = [
            "docker",
            "ps",
            "-q",
            "--filter",
            "health=healthy",
            "--filter",
            "label=com.docker.compose.service=ci",
            "--filter",
            "label=com.docker.compose.project=" + project,
        ]
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if subprocess.check_output(query).strip():
                return
            time.sleep(0.15)
        self.fail("No isolated CI service")

    def assert_recovered(self, before, **options):
        argv = ["resume", self.run_dir]
        if options.get("suite"):
            argv.extend(["--suite", self.suite])
        data = self.call(*argv)
        state = self.record("state")
        self.assertEqual(state["status"], "delivered")
        self.assertEqual(data["delivered_tree"], data["replay_tree"])
        for key in ("run_id", "started_at", "deadline_at", "manifest_sha256"):
            self.assertEqual(state[key], before[key])
        if before.get("proposal_head"):
            self.assertEqual(before["proposal_head"], data["team"]["pull_request"]["head"])
        phases = [e.get("phase") for e in self.history()]
        self.assertEqual(phases.count("clock_started"), 1)
        self.assertEqual(phases.count("worker_awake"), 2)
        self.assertLessEqual(max(e.get("active_workers", 0) for e in self.history()), 2)
        usage = data["team"]["usage"]
        self.assertEqual(usage["scripted_requests"], {"worker1": 1, "worker2": 1})
        self.assertEqual(usage["model_cost_usd"], 0)
        self.assertEqual(usage["model_tokens"], 0)
        self.assertEqual(usage["usage_sha256"], data["usage_sha256"])
        self.assertEqual(usage["usage_sha256"], state["usage_sha256"])
        account = usage["accounting"]
        self.assertEqual(account["used_tokens"], 1600)
        self.assertEqual(account["open_reservations"], 0)
        self.assertEqual(account["accounted_usd"], "0.0042")
        self.assertEqual(account["billed_usd"], "0.0023")
        self.assertEqual(account["estimated_usd"], "0.0019")
        self.assertEqual(len([r for r in self.journal() if r["event"] == "measured"]), 2)
        self.assertIn("54 correctness", self.fixture("check.py", self.run_dir / "replay"))
        self.assert_clean()
        self.call("resume", self.run_dir, status=1)
        return data

    def test_pause_restores_same_proposal_and_blocks_a_second_runner(self):
        with self.running("pull_opened") as child:
            original = self.record("state")
            status = self.call("status", self.run_dir)
            self.assertTrue(status["busy"])
            self.assertEqual(status["outcome"], "running")
            self.assertEqual(status["usage"]["accounting"]["used_tokens"], 900)
            self.assertEqual(status["team"]["pull_request"]["head"], original["proposal_head"])
            busy = self.call("resume", self.run_dir, status=1)
            self.assertIn("Another operation", busy["checks"][0]["detail"])
            self.assertEqual(self.call("pause", self.run_dir)["status"], "pause_requested")
            self.assertEqual(self.finish(child, 8)["status"], "paused")
        paused = self.record("state")
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(original["deadline_at"], paused["deadline_at"])
        self.assertEqual(self.record("team")["usage"]["accounting"]["used_tokens"], 900)
        report = self.call("debrief", self.run_dir)
        self.assertEqual(report["outcome"], "paused")
        self.assertFalse(report["busy"])
        self.assertEqual(report["team"]["deadline_at"], original["deadline_at"])
        self.assertGreater(report["team"]["remaining_seconds"], 0)
        self.assertIn("resume", report["next_step"])
        self.assertEqual(self.record("state"), paused)
        self.assertFalse((self.run_dir / "result.patch").exists())
        self.assert_clean()
        self.call("export", self.run_dir, status=1)
        # Recovery must not load live edits to the job or the scenario.
        self.config.with_name("simulation.json").write_text("{}")
        self.config.write_text("limits: {}")
        self.usage.write_text("{}")
        self.before = self.snapshot()
        self.assert_recovered(paused)
        recovered = self.call("debrief", self.run_dir)
        self.assertEqual(recovered["team"]["attempt"], 2)
        self.assertEqual([row["event"] for row in recovered["history"]], ["paused"])
        self.assertEqual(recovered["usage"]["accounting"]["accounted_usd"], "0.0042")
        self.assertIn("pull_restored", [e.get("phase") for e in self.history()])
        self.assertEqual(sum(e["event"] == "dispatched" for e in self.journal()), 2)
        # The final digest protects against a truncated or replaced journal.
        with (self.run_dir / "usage.jsonl").open("ab") as stream:
            stream.write(b"{}\n")
        self.assertTrue(self.call("status", self.run_dir, status=1)["evidence_errors"])
        self.assertEqual(self.call("evaluate", self.run_dir, status=5)["error"], "ledger")

    def test_sigkill_with_a_dispatch_in_flight_reconciles_surviving_endpoint(self):
        with self.running("request_authorized") as child:
            before = self.record("state")
            child.kill()
            self.finish(child, -9)
        self.assertTrue(self.resource_ids())
        report = self.call("debrief", self.run_dir)
        self.assertEqual(report["outcome"], "interrupted")
        self.assertFalse(report["busy"])
        self.assertEqual(report["usage"]["accounting"]["open_reservations"], 1)
        self.assertIn("outstanding", " ".join(report["risks"]))
        self.assertEqual(self.record("state"), before)
        self.assert_recovered(before)
        self.assertTrue(any(e.get("removed_resources") for e in self.history()))
        detail = self.call("debrief", self.run_dir)
        self.assertIn("resources_reclaimed", [row["event"] for row in detail["history"]])
        requests = [event for event in self.journal() if event["event"] == "reserved"]
        released = [event for event in self.journal() if event["event"] == "released"]
        self.assertEqual(len(requests) - len(released), 2)
        self.assertTrue(all(r["confirmed_unused"] for r in released))

    def test_sigterm_after_review_keeps_the_external_baseline_and_usage(self):
        self.command.extend(["--evaluate", "--suite", self.suite])
        (self.suite / "check.py").write_bytes(self.config.with_name("check.py").read_bytes())
        (self.suite / "benchmark.py").write_bytes(self.config.with_name("benchmark.py").read_bytes())
        with self.running("reviewed") as child:
            before = self.record("state")
            child.terminate()
            self.assertEqual(self.finish(child, 130)["status"], "interrupted")
        self.assert_clean()
        baseline = self.record("baseline")
        self.assertTrue(baseline["before_team"])
        self.assertEqual(self.record("state")["status"], "interrupted")
        self.call("resume", self.run_dir, status=2)
        self.assertEqual(self.record("state")["status"], "interrupted")
        result = self.assert_recovered(before, suite=True)
        self.assertEqual(result["evaluation"]["baseline"], baseline)
        self.assertEqual(result["evaluation"]["verdict"], "verified")
        self.assertEqual(sum(e["event"] == "dispatched" for e in self.journal()), 2)

    def test_kill_before_baseline_finishes_cannot_change_the_trusted_suite(self):
        self.command.extend(["--evaluate", "--suite", self.suite])
        check = self.suite / "check.py"
        check.write_text("import time\ntime.sleep(60)\n")
        (self.suite / "benchmark.py").write_bytes(self.config.with_name("benchmark.py").read_bytes())
        with self.running("baseline_starting") as child:
            self.wait_for_ci("-evaluation")
            child.kill()
            self.finish(child, -9)
        original = self.record("state")
        self.assertTrue(self.resource_ids())
        self.assertFalse((self.run_dir / "baseline.json").exists())
        check.write_text("assert True\n")
        result = self.call("resume", self.run_dir, "--suite", self.suite, status=1)
        self.assertEqual(result["checks"][0]["name"], "baseline")
        self.assertEqual(self.record("state")["suite_sha256"], original["suite_sha256"])
        self.assertEqual(self.record("state")["workers"], {})
        self.assertEqual(self.call("stop", self.run_dir)["status"], "stopped")
        self.assert_clean()

    def test_kill_during_final_cleanup_recovers_frozen_commit_without_another_team(self):
        with self.running("main_frozen") as child:
            child.kill()
            self.finish(child, -9)
        before = self.record("state")
        result = self.assert_recovered(before)
        self.assertEqual(before["team_head"], result["team_head"])
        phases = [e.get("phase") for e in self.history()]
        self.assertEqual(phases.count("services_starting"), 1)
        self.assertIn("frozen_recovered", phases)
        detail = self.call("debrief", self.run_dir)
        self.assertIn("frozen_recovered", [row["event"] for row in detail["history"]])

    def test_kill_during_assessment_recovers_only_the_evaluator(self):
        config = yaml.safe_load(self.config.read_bytes())
        config["verification"] = {"tests": "python3 examples/query-engine/check.py"}
        self.config.write_text(yaml.safe_dump(config))
        self.before = self.snapshot()
        (self.suite / "check.py").write_text(
            "import pathlib, time\n"
            "if 'index = {}' in pathlib.Path('examples/query-engine/engine.py').read_text():\n"
            "    time.sleep(3)\n"
        )
        self.command.extend(["--evaluate", "--suite", self.suite])
        with self.running("candidate") as child:
            self.wait_for_ci("-evaluation")
            child.kill()
            self.finish(child, -9)
        before = self.record("state")
        self.assertTrue(self.resource_ids())
        self.assertEqual(before["status"], "delivered")
        incomplete = self.call("debrief", self.run_dir)
        self.assertEqual(incomplete["outcome"], "interrupted")
        self.assertIn("without confirming cleanup", " ".join(incomplete["risks"]))
        self.assertIsNone(incomplete["verdict"])
        self.assertIn("--suite", incomplete["reproduction"]["evaluate"])
        self.assertIn("evaluate", self.call("resume", self.run_dir, status=1)["checks"][0]["detail"])
        result = self.call("evaluate", self.run_dir, "--suite", self.suite)
        self.assertEqual(result["verdict"], "verified")
        for key in ("baseline_sha256", "delivery_sha256", "usage_sha256", "deadline_at"):
            self.assertEqual(self.record("state")[key], before[key])
        self.assertEqual(sum(e["event"] == "dispatched" for e in self.journal()), 2)
        self.assert_clean()

    def test_stop_is_terminal_and_cancels_slow_ci(self):
        config = yaml.safe_load(self.config.read_bytes())
        config["verification"] = {"tests": "sleep 120"}
        self.config.write_text(yaml.safe_dump(config))
        self.before = self.snapshot()
        with self.running("checking") as child:
            self.wait_for_ci()
            started = time.monotonic()
            self.assertEqual(self.call("stop", self.run_dir)["status"], "stop_requested")
            self.assertEqual(self.finish(child, 9)["status"], "stopped")
            self.assertLess(time.monotonic() - started, 45)
        self.assert_clean()
        self.assertEqual(self.call("stop", self.run_dir)["status"], "stopped")
        self.call("resume", self.run_dir, status=1)
        self.assertEqual(self.call("status", self.run_dir)["outcome"], "stopped")
        self.call("export", self.run_dir, status=1)
        self.assertFalse((self.run_dir / "result.patch").exists())

    def test_dollar_exhaustion_before_second_wake_prevents_merge(self):
        self.configure(budget_usd=0.005)
        data = self.call(*self.command, status=7)
        self.assertEqual(data["status"], "budget_exhausted")
        self.assertEqual(data["reason"], "dollars")
        self.assertEqual(data["usage"]["accounting"]["accounted_usd"], "0.0023")
        self.assertEqual(data["usage"]["accounting"]["reserved_usd"], "0")
        self.assertEqual(data["usage"]["scripted_requests"], {"worker1": 1, "worker2": 0})
        report = self.call("debrief", self.run_dir)
        self.assertEqual(report["outcome"], "budget_exhausted")
        self.assertEqual(report["check"], "dollars")
        self.assertEqual(report["usage"], data["usage"])
        self.assertEqual(report["team"]["workers"], ["worker1"])
        self.assertIsNone(report["delivery"])
        self.assertEqual(set(self.record("team")["workers"]), {"worker1"})
        self.assertFalse(self.record("team")["pull_request"]["merged"])
        self.assertFalse((self.run_dir / "result.patch").exists())
        self.assert_clean()
        self.call("resume", self.run_dir, status=1)
        self.call("export", self.run_dir, status=1)

    def test_missing_usage_stays_paused_and_never_receives_a_second_grant(self):
        data = json.loads(self.usage.read_bytes())
        data["requests"]["worker1"]["usage"] = None
        self.usage.write_text(json.dumps(data))
        self.before = self.snapshot()
        for args in (self.command, ["resume", self.run_dir]):
            result = self.call(*args, status=8)
            self.assertEqual(result["reason"], "usage")
            self.assertEqual(result["usage"]["accounting"]["reserved_tokens"], 1200)
            self.assertEqual(result["usage"]["accounting"]["reserved_usd"], "0.005")
            self.assertEqual(result["usage"]["accounting"]["unknown_usage"], 1)
            report = self.call("debrief", self.run_dir)
            self.assertEqual(report["usage"], result["usage"])
            self.assertTrue(report["risks"])
            self.assertIn("stop", report["next_step"])
            self.assert_clean()
        self.assertEqual(sum(e["event"] == "dispatched" for e in self.journal()), 1)
        self.assertEqual(self.call("stop", self.run_dir)["status"], "stopped")
        self.call("resume", self.run_dir, status=1)
