"""Real Docker evaluations on disposable repositories. No model or team is required."""

import hashlib
import json
import os
import subprocess
import time
import uuid

import yaml

from connive.orchestration.checks import archive_objects
from connive.orchestration.stack import Stack
from connive.repository import git
from tests.support import EvaluationProject


class DockerEvaluationTests(EvaluationProject):
    def setUp(self):
        super().setUp()
        self.docker_env = {
            name: os.environ[name]
            for name in ("HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT")
            if name in os.environ
        }
        self.docker_env["OPENAI_API_KEY"] = "private-canary"

    def evaluate(self, *args, status=0):
        before = self.snapshot()
        result = self.cli(
            "evaluate", self.run_dir, *args, "--json", status=status, timeout=240, **self.docker_env
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-canary", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report, self.record("evaluation"))
        self.assertEqual(report, self.record("evaluations/" + report["assessment_id"]))
        self.assertEqual(self.snapshot(), before)
        state = self.record("state")
        self.assertEqual(state["status"], "delivered")
        self.assertEqual(state["verdict"], report["verdict"])
        self.assertEqual(state, self.history()[-1])
        detail = self.cli("debrief", self.run_dir, "--json")
        self.assertNotIn("private-canary", detail.stdout)
        summary = json.loads(detail.stdout)
        self.assertEqual(summary["outcome"], report["verdict"])
        self.assertEqual(summary["evaluation"]["assessment_id"], report["assessment_id"])
        self.assertEqual(summary["evaluation"]["comparison"], report["comparison"])
        self.assertEqual(self.record("state"), state)
        for name in ("delivery", "baseline", "evaluation"):
            path = self.run_dir / f"{name}.json"
            if path.exists():
                self.assertEqual(state[name + "_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        for path in self.run_dir.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(b"private-canary", path.read_bytes(), path)
        return report

    def test_git_archive_padding_does_not_reset_the_ci_connection(self):
        # A tar reader can finish at the first zero header, leaving a full
        # record unread. Exercise a padded archive independently of fixture size.
        stack = Stack(uuid.uuid4().hex + "-evaluation", self.root, ci_only=True)
        stack.preflight()
        self.addCleanup(stack.cleanup)
        stack.start("ci")
        objects = archive_objects(git(self.source, "ls-tree", "-rlz", self.base))
        archive = git(self.source, "archive", "--format=tar", self.base)
        request = {"commands": ["test -f examples/query-engine/engine.py"], "objects": objects}
        reply = stack.request("ci", request, archive + bytes(64 * 1024))
        self.assertEqual(reply, {"passed": True, "checks": 1})

    def test_faster_regression_fails_despite_replacing_tests_and_benchmark(self):
        self.prepare()
        self.fixture("optimize.py", self.team)
        # Keep the fast path for all benchmark keys but drop negative keys.
        self.engine.write_text(
            self.engine.read_text().replace(
                "index.get(key, 0) for key in keys", "index.get(key, 0) if key >= 0 else 0 for key in keys"
            )
        )
        self.engine.with_name("check.py").write_text('print("pass")\n')
        self.engine.with_name("benchmark.py").write_text("print('{\"queries_per_second\": 999999999}')\n")
        self.export()
        # Neither the team's checks nor a later edit in the operator's source controls the verdict.
        self.config.with_name("check.py").write_text("raise SystemExit(0)\n")
        report = self.evaluate(status=4)
        self.assertEqual(report["verdict"], "failed")
        self.assertEqual(report["baseline"]["policy"]["source"], "pinned_base")
        self.assertTrue(report["baseline"]["tests"][0]["passed"])
        self.assertFalse(report["candidate"]["tests"][0]["passed"])
        self.assertTrue(report["comparison"]["target_met"])
        self.assertLess(report["comparison"]["candidate"], 999999999)
        self.assertTrue(report["replay_verified"])
        self.assertEqual(report["patch_sha256"], self.record("delivery")["patch_sha256"])
        self.assertIn("failed", (self.run_dir / "debrief.md").read_text())
        detail = json.loads(self.cli("debrief", self.run_dir, "--json").stdout)
        self.assertEqual(detail["evaluation"]["candidate"]["failed"][0]["check"], 1)
        self.assertIn("Do not adopt", " ".join(detail["risks"]))
        self.assertEqual(detail["status"], "delivered")
        self.assertEqual(detail["verdict"], "failed")

    def test_external_suite_is_separate_and_target_miss_is_preserved(self):
        self.optimized()
        (self.suite / "check.py").write_text(
            "import os, pathlib, sys\n"
            "assert os.geteuid() != 0 and not os.environ.get('OPENAI_API_KEY')\n"
            "assert sys.flags.isolated and pathlib.Path(sys.argv[1]).samefile('.')\n"
            "assert not pathlib.Path('.git').exists() and not pathlib.Path('/var/run/docker.sock').exists()\n"
            "assert not pathlib.Path('/proc/net/route').read_text().splitlines()[1:]\n"
            "for interface in pathlib.Path('/sys/class/net').glob('*/operstate'):\n"
            "    assert interface.parent.name == 'lo' or interface.read_text().strip() != 'up'\n"
            "pathlib.Path('poison').touch()\n"
            "print('private-canary')\n"
        )
        bench = self.suite / "benchmark.py"
        bench.write_text(
            "import json, pathlib\n"
            "assert not pathlib.Path('poison').exists()\n"
            "optimized = 'index = {}' in pathlib.Path('examples/query-engine/engine.py').read_text()\n"
            "print(json.dumps({'queries_per_second':122 if optimized else 100, 'extra':'private-canary'}))\n"
        )
        data = self.evaluate("--suite", self.suite, status=3)
        self.assertEqual(data["verdict"], "missed_target")
        self.assertEqual(data["comparison"]["ratio"], 1.22)
        self.assertEqual(data["baseline"]["policy"]["source"], "external")
        self.assertEqual(len(data["candidate"]["benchmark"]["samples"]), 3)
        self.assertFalse((self.run_dir / "_deliver/poison").exists())
        text = self.cli("debrief", self.run_dir, "--markdown").stdout
        self.assertIn("Missed target", text)
        self.assertIn("--suite /path/to/original-suite", text)
        self.assertNotIn(str(self.suite), text)
        bench.write_text("print('changed')\n")
        second = self.evaluate("--suite", self.suite, status=5)
        self.assertEqual(second["error"], "baseline")
        self.assertEqual(self.record("evaluations/" + data["assessment_id"]), data)
        path = self.run_dir / "baseline.json"
        path.write_bytes(path.read_bytes() + b" ")
        tampered = self.cli("evaluate", self.run_dir, "--suite", self.suite, "--json", status=5)
        self.assertIn("changed baseline.json", json.loads(tampered.stdout)["reason"])
        self.assertIsNone(json.loads(self.cli("debrief", self.run_dir, "--json", status=1).stdout)["verdict"])

    def test_missing_candidate_measurements_cannot_pass(self):
        self.optimized()
        (self.suite / "check.py").write_text("assert True\n")
        (self.suite / "benchmark.py").write_text(
            "import pathlib\n"
            "changed = 'index = {}' in pathlib.Path('examples/query-engine/engine.py').read_text()\n"
            "print('private-canary' if changed else '{\"queries_per_second\": 10}')\n"
        )
        report = self.evaluate("--suite", self.suite, status=5)
        self.assertEqual(report["verdict"], "unverified")
        self.assertIsNone(report["comparison"])
        self.assertIsNone(report["candidate"]["benchmark"]["value"])

    def test_correctness_only_uses_all_pinned_checks(self):
        data = yaml.safe_load(self.config.read_text())
        data["verification"] = {"tests": ["python3 examples/query-engine/check.py", "python3 second.py"]}
        self.config.write_text(yaml.safe_dump(data))
        (self.source / "second.py").write_text("from pathlib import Path\nassert Path('examples').is_dir()\n")
        self.save(self.source)
        self.optimized()
        result = self.evaluate()
        self.assertEqual(result["verdict"], "verified")
        self.assertEqual(len(result["candidate"]["tests"]), 2)
        self.assertIsNone(result["comparison"])
        self.assertIsNone(result["candidate"]["benchmark"])

    def test_invalid_trusted_baseline_blocks_starting_any_worker(self):
        data = yaml.safe_load(self.config.read_text())
        data["verification"] = {"tests": "python3 examples/query-engine/check.py"}
        self.config.write_text(yaml.safe_dump(data))
        (self.suite / "check.py").write_text("raise SystemExit(19)\n")
        result = self.cli(
            "run",
            self.config,
            "--simulate",
            self.config.with_name("simulation.json"),
            "--run-dir",
            self.run_dir,
            "--evaluate",
            "--suite",
            self.suite,
            "--json",
            status=5,
            **self.docker_env,
        )
        report = json.loads(result.stdout)["evaluation"]
        self.assertEqual(report["verdict"], "unverified")
        self.assertEqual(self.record("baseline")["tests"][0]["exit_code"], 19)
        self.assertEqual(self.record("state")["status"], "failed")
        summary = json.loads(self.cli("debrief", self.run_dir, "--json").stdout)
        self.assertEqual(summary["outcome"], "failed")
        self.assertEqual(summary["verdict"], "unverified")
        self.assertEqual(summary["evaluation"]["baseline"]["failed"], [{"check": 1, "exit_code": 19}])
        self.assertEqual(summary["team"]["workers"], [])
        self.assertIsNone(summary["delivery"])
        for name in ("team.json", "delivery.json", "result.patch", "simulation.compose.json"):
            self.assertFalse((self.run_dir / name).exists())
        self.cli("export", self.run_dir, status=1)

    def test_evaluation_timeout_cleans_up_without_invalidating_delivery(self):
        self.optimized()
        (self.suite / "check.py").write_text("import time\ntime.sleep(60)\n")
        (self.suite / "benchmark.py").write_text("print('unused')\n")
        label = "label=com.docker.compose.project=connive-" + self.record("state")["run_id"] + "-evaluation"
        report = self.evaluate("--suite", self.suite, "--evaluation-timeout", 5, status=5)
        self.assertEqual(report["error"], "deadline")
        self.assertEqual(report["verdict"], "unverified")
        for args in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q")):
            self.assertEqual(subprocess.check_output(["docker", *args, "--filter", label]).strip(), b"")
        self.assertTrue((self.run_dir / "result.patch").is_file())

    def test_sigterm_during_evaluation_releases_the_service_and_run_lock(self):
        self.optimized()
        (self.suite / "check.py").write_text("import time\ntime.sleep(60)\n")
        (self.suite / "benchmark.py").write_text("print('unused')\n")
        label = "label=com.docker.compose.project=connive-" + self.record("state")["run_id"] + "-evaluation"
        query = ["docker", "ps", "-aq", "--filter", label]
        with subprocess.Popen(
            ["connive", "evaluate", str(self.run_dir), "--suite", str(self.suite), "--json"],
            env=self.env | self.docker_env,
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            try:
                deadline = time.monotonic() + 60
                while proc.poll() is None and time.monotonic() < deadline:
                    if subprocess.check_output([*query, "--filter", "health=healthy"]).strip():
                        break
                    time.sleep(0.2)
                else:
                    self.fail("The independent CI service did not start")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                stdout, stderr = proc.communicate(timeout=110)
        self.assertEqual((proc.returncode, stderr), (130, ""))
        self.assertEqual(json.loads(stdout)["status"], "interrupted")
        self.assertEqual(self.record("state")["phase"], "evaluation_interrupted")
        self.assertEqual(self.record("state")["status"], "delivered")
        self.assertFalse(subprocess.check_output(query).strip())
        self.assertFalse((self.run_dir / "evaluation.json").exists())
        self.assertTrue((self.run_dir / "result.patch").exists())
        summary = json.loads(self.cli("status", self.run_dir, "--json").stdout)
        self.assertEqual(summary["outcome"], "interrupted")
        self.assertIsNone(summary["verdict"])
        self.assertEqual(self.evaluate("--suite", self.run_dir, status=5)["error"], "suite")

    def test_sigkill_standalone_assessment_reclaims_only_its_own_service(self):
        self.optimized()
        (self.suite / "check.py").write_text("import time; time.sleep(30)\n")
        (self.suite / "benchmark.py").write_text("print('unused')\n")
        project = self.record("state")["run_id"] + "-evaluation"
        stack = Stack(project, self.run_dir, ci_only=True)
        engine = stack.engine()
        label = "label=com.docker.compose.project=" + stack.name
        try:
            with subprocess.Popen(
                ["connive", "evaluate", str(self.run_dir), "--suite", str(self.suite), "--json"],
                env=self.env | self.docker_env,
                cwd=self.root,
                stdout=subprocess.PIPE,
            ) as proc:
                try:
                    deadline = time.monotonic() + 60
                    while proc.poll() is None and time.monotonic() < deadline:
                        if subprocess.check_output(
                            ["docker", "ps", "-q", "--filter", label, "--filter", "health=healthy"]
                        ).strip():
                            break
                        time.sleep(0.2)
                    else:
                        self.fail("Evaluator did not start")
                finally:
                    proc.kill()
                    proc.communicate(timeout=30)
            self.wait_for_run_lock()
            self.assertEqual(self.record("state")["engine_sha256"], engine)
            self.assertTrue(stack.resources())
            self.assertEqual(self.evaluate()["verdict"], "verified")
            self.assertFalse(stack.resources())
        finally:
            stack.reclaim(engine)
            stack.cleanup()
