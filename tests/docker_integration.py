"""Explicit Docker integration suite. Requires the two pinned images on a local engine."""

import hashlib
import json
import os
import subprocess
import time

import yaml

from tests.support import LocalProject


class DockerTeamTests(LocalProject):
    def setUp(self):
        super().setUp()
        self.root_run = self.root / "disposable job"
        self.case = self.config.with_name("simulation.json")
        self.command = [
            "connive",
            "run",
            str(self.config),
            "--simulate",
            str(self.case),
            "--run-dir",
            str(self.root_run),
            "--json",
        ]
        # Docker Desktop discovers the Compose plugin and Unix socket via HOME.
        self.process_env = (
            self.env
            | {
                key: os.environ[key]
                for key in ("HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT")
                if key in os.environ
            }
            | {
                "OPENAI_API_KEY": "private-canary",
                "CONNIVE_DELIVERY": "on",
                "GITHUB_TOKEN": "private-canary",
                "COMPOSE_PROJECT_NAME": "unrelated",
            }
        )

    def update_case(self, **edits):
        self.case.write_text(json.dumps(json.loads(self.case.read_text()) | edits))

    def record(self, name):
        return json.loads((self.root_run / f"{name}.json").read_text())

    def history(self):
        return [json.loads(line) for line in (self.root_run / "events.jsonl").read_text().splitlines()]

    def assert_cleaned(self):
        team = self.record("team")
        self.assertEqual(team["cleanup"], "verified")
        self.assertEqual(team["active_workers"], 0)
        self.assertEqual(team["project"], "connive-" + team["run_id"])
        label = "label=com.docker.compose.project=" + team["project"]
        for args in (("ps", "-aq"), ("volume", "ls", "-q"), ("network", "ls", "-q")):
            self.assertEqual(subprocess.check_output(["docker", *args, "--filter", label]).strip(), b"")

    def execute(self, failure=None):
        before = self.snapshot()
        result = subprocess.run(
            self.command,
            env=self.process_env,
            cwd=self.root,
            check=False,
            capture_output=True,
            timeout=240,
            text=True,
        )
        self.assertEqual(result.returncode, 1 if failure else 0, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-canary", result.stdout)
        self.assertEqual(before, self.snapshot())
        self.assert_cleaned()
        data = json.loads(result.stdout)
        if failure:
            self.assertEqual(data["checks"][0]["name"], failure, data)
            self.assertEqual(self.record("state")["status"], "failed")
            self.assertFalse((self.root_run / "result.patch").exists())
            self.cli("export", self.root_run, status=1)
        return data

    def test_real_merge_and_exact_replay(self):
        self.dirty_source()
        self.command.append("--evaluate")
        data = self.execute()
        team = data["team"]
        self.assertEqual(team, self.record("team"))
        checksum = hashlib.sha256((self.root_run / "team.json").read_bytes()).hexdigest()
        for record in (data, self.record("state"), self.record("delivery")):
            self.assertEqual(checksum, record["team_sha256"])
        self.assertEqual(self.record("manifest")["simulation"]["inference"], False)
        self.assertEqual(team["issue"]["number"], 1)
        self.assertEqual(team["issue"]["assignee"], "connive-worker1")
        self.assertEqual(set(team["workers"]), {"worker1", "worker2"})
        self.assertEqual(team["usage"]["scripted_requests"], {"worker1": 1, "worker2": 1})
        self.assertEqual(team["usage"]["model_cost_usd"], 0)
        self.assertEqual(team["usage"]["model_tokens"], 0)
        pr = team["pull_request"]
        self.assertEqual(pr["number"], 2)
        self.assertTrue(pr["merged"])
        self.assertEqual(pr["review"]["state"], "APPROVED")
        self.assertEqual(pr["review"]["commit"], pr["head"])
        self.assertNotEqual(pr["author"], pr["review"]["account"])
        self.assertEqual(pr["merged_by"], pr["review"]["account"])
        self.assertEqual(set(pr["checks"].values()), {"success"})
        self.assertEqual(team["main"], [pr["base"], pr["merge_commit"]])
        self.assertEqual(pr["merge_commit"], data["team_head"])
        self.assertEqual(data["team_head"], team["team_head"])
        self.assertNotEqual(data["team_head"], data["delivered_head"])
        self.assertEqual(data["delivered_tree"], data["replay_tree"])
        self.assertEqual(self.git(self.root_run / "_seed", "rev-parse", "HEAD^2"), pr["head"])
        self.assertEqual(data["changed_files"], ["examples/query-engine/engine.py"])
        self.assertIn("54 correctness cases passed", self.fixture("check.py", self.root_run / "replay"))
        self.assertEqual(set(team["checks"]), {"baseline", "seed", "proposal", "integrated"})
        self.assertEqual(team["checks"]["baseline"]["commit"], self.base)
        history = self.history()
        phases = [e.get("phase") for e in history]
        assessment = data["evaluation"]
        self.assertEqual(assessment, self.record("evaluation"))
        self.assertEqual(assessment["verdict"], "verified")
        self.assertEqual(assessment["team_head"], pr["merge_commit"])
        self.assertEqual(assessment["delivered_head"], data["delivered_head"])
        self.assertEqual(assessment["patch_sha256"], data["patch_sha256"])
        self.assertEqual(assessment["baseline"], self.record("baseline"))
        self.assertTrue(assessment["baseline"]["before_team"])
        self.assertEqual(assessment["baseline"]["commit"], self.base)
        self.assertEqual(assessment["candidate"]["tree"], data["replay_tree"])
        self.assertEqual(assessment["candidate"]["policy"], assessment["baseline"]["policy"])
        self.assertTrue(assessment["comparison"]["target_met"])
        status = json.loads(self.cli("status", self.root_run, "--json").stdout)
        self.assertEqual(status["outcome"], "verified")
        self.assertEqual(status["team"]["active_workers"], 0)
        self.assertEqual(status["team"]["workers"], ["worker1", "worker2"])
        self.assertEqual(status["usage"], team["usage"])
        detail = json.loads(self.cli("debrief", self.root_run, "--json").stdout)
        self.assertEqual(detail["evaluation"]["comparison"], assessment["comparison"])
        self.assertEqual(detail["team"]["pull_request"]["review"], "APPROVED")
        self.assertEqual(detail["team"]["pull_request"]["head"], pr["head"])
        self.assertEqual(detail["team"]["pull_request"]["reviewed_head"], pr["review"]["commit"])
        self.assertEqual(detail["team"]["pull_request"]["reviewer"], pr["review"]["account"])
        self.assertEqual(detail["team"]["issue"]["assignee"], team["issue"]["assignee"])
        self.assertIn("## Launch policy", (self.root_run / "debrief.md").read_text())
        self.assertEqual(detail["team"]["pull_request"]["merge_commit"], data["team_head"])
        self.assertEqual(set(detail["team"]["checks"]), set(team["checks"]))
        self.assertEqual(detail["delivery"]["delivered_tree"], data["replay_tree"])
        retained = self.root / "verified"
        self.cli("reproduce", self.root_run, "--checkout", retained)
        self.assertEqual(self.git(retained, "write-tree"), data["replay_tree"])
        self.assertIn("54 correctness cases passed", self.fixture("check.py", retained))
        self.assertLess(phases.index("baseline_measured"), phases.index("services_starting"))
        self.assertLess(phases.index("cleanup"), phases.index("candidate"))
        self.assertLess(phases.index("mission_created"), phases.index("worker_awake"))
        self.assertLess(phases.index("reviewed"), phases.index("merged"))
        self.assertLess(phases.index("workers_stopped"), phases.index("main_frozen"))
        self.assertEqual(
            [e["statuses"]["connive/review"] for e in history if e.get("phase") == "merge_gates"],
            ["pending", "success"],
        )
        for path in self.root_run.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(b"private-canary", path.read_bytes(), path)

    def test_regression_cannot_merge_even_after_scripted_approval(self):
        self.update_case(replace="    return [0] * len(keys)\n")
        self.execute("ci")
        evidence = self.record("team")
        self.assertTrue(evidence["checks"]["baseline"]["passed"])
        self.assertFalse(evidence["checks"]["proposal"]["passed"])
        self.assertEqual(evidence["pull_request"]["review"]["state"], "APPROVED")
        self.assertFalse(evidence["pull_request"]["merged"])
        self.assertEqual(len(evidence["main"]), 1)
        detail = json.loads(self.cli("debrief", self.root_run, "--json").stdout)
        self.assertEqual(detail["outcome"], "failed")
        self.assertEqual(detail["check"], "ci")
        self.assertIsNone(detail["delivery"])
        self.assertFalse(detail["team"]["checks"]["proposal"]["passed"])
        self.assertIn("check_failed", [e["event"] for e in detail["history"]])
        self.assertIn("check 1 failed", self.cli("debrief", self.root_run).stdout)

    def test_reviewer_can_block_a_correct_change(self):
        self.update_case(review="request_changes")
        self.execute("review")
        pull = self.record("team")["pull_request"]
        self.assertEqual(pull["review"]["state"], "REQUEST_CHANGES")
        self.assertFalse(pull["merged"])
        status = json.loads(self.cli("status", self.root_run, "--json").stdout)
        self.assertEqual(status["team"]["pull_request"]["review"], "REQUEST_CHANGES")
        self.assertFalse(status["team"]["pull_request"]["merged"])

    def test_baseline_failure_before_waking_workers(self):
        config = yaml.safe_load(self.config.read_text())
        config["verification"]["tests"] = "echo private-canary >&2 && exit 19"
        self.config.write_text(yaml.safe_dump(config))
        self.execute("ci")
        evidence = self.record("team")
        self.assertEqual(evidence["checks"]["baseline"]["exit_code"], 19)
        self.assertFalse(evidence["workers"])
        self.assertNotIn("issue", evidence)

    def test_incomplete_archive_stops_before_running_checks(self):
        (self.source / ".gitattributes").write_text("examples/query-engine/benchmark.py export-ignore\n")
        self.save(self.source)
        failure = self.execute("ci")
        self.assertIn("archived Git tree", failure["checks"][0]["detail"])
        self.assertFalse(self.record("team")["checks"])
        self.assertFalse(self.record("team")["workers"])

    def test_deadline_applies_during_wake_ramp(self):
        config = yaml.safe_load(self.config.read_text())
        config["limits"]["duration"] = "1s"
        self.config.write_text(yaml.safe_dump(config))
        self.execute("deadline")
        self.assertNotIn("team_head", self.record("team"))

    def test_termination_stops_an_active_team(self):
        before = self.snapshot()
        with subprocess.Popen(
            self.command,
            env=self.process_env,
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as child:
            try:
                deadline = time.monotonic() + 150
                history = self.root_run / "events.jsonl"
                while time.monotonic() < deadline and child.poll() is None:
                    if history.is_file() and '"worker_awake"' in history.read_text():
                        break
                    time.sleep(0.05)
                else:
                    self.fail("No active worker observed")
            finally:
                if child.poll() is None:
                    child.terminate()
                stdout, stderr = child.communicate(timeout=100)
        self.assertEqual((child.returncode, stderr), (130, ""))
        self.assertEqual(json.loads(stdout)["status"], "interrupted")
        self.assertEqual(self.record("state")["status"], "interrupted")
        self.assertFalse((self.root_run / "result.patch").exists())
        self.assertEqual(before, self.snapshot())
        self.assert_cleaned()
