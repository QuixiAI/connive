import json
import shutil

import yaml

from connive.config import load_project
from connive.errors import ConniveError
from connive.preflight import build_plan
from tests.support import LocalProject


class PlanningTests(LocalProject):
    def test_installed_entrypoint_and_safe_init(self):
        self.assertIn("plan", self.cli("--help").stdout)
        self.assertRegex(self.cli("--version").stdout, r"connive \d+\.\d+\.\d+")
        self.cli("init", cwd=self.source)
        config = self.source / "connive.yaml"
        plan = self.cli("plan", "connive.yaml", cwd=self.source)
        self.assertIn(self.base, plan.stdout)
        self.assertIn("SKIPPED", plan.stdout)
        self.assertIn("No inference", plan.stdout)
        config.write_text("custom content\n")
        self.cli("init", cwd=self.source, status=2)
        self.assertEqual(config.read_text(), "custom content\n")
        (self.root / "connive.yaml").symlink_to(self.root / "missing")
        self.cli("init", status=2)
        self.assertFalse((self.root / "missing").exists())

    def test_plan_is_repeatable_read_only_and_ignores_ambient_settings(self):
        self.dirty_source()
        before = self.snapshot()
        overrides = {
            "LLM_MODEL": "private-canary",
            "UPSTREAM_AUTH_TOKEN": "private-canary",
            "CONNIVE_DELIVERY": "on",
            "GIT_DIR": "/invalid",
            "CONNIVE_RUN_NETWORK": "open",
            "SKILL_PARAMS": "delivery_enabled=true",
            "HARNESS_REGISTRY": "https://private-canary.invalid",
            "GIT_TRACE": "1",
        }
        first = self.cli("plan", self.config, "--json", **overrides)
        self.assertNotIn("private-canary", first.stdout + first.stderr)
        self.assertEqual(first.stderr, "")
        data = json.loads(first.stdout)
        self.assertEqual(data, json.loads(self.cli("plan", self.config, "--json").stdout))
        self.assertTrue(data["working_tree_dirty"])
        self.assertEqual(data["base_sha"], self.base)
        self.assertEqual(data["network"], "offline")
        self.assertEqual(data["delivery"], "local")
        self.assertEqual(data["status"], "planned")
        self.assertFalse(any(data["runtime"].values()))
        self.assertEqual({c["status"] for c in data["checks"]}, {"passed", "skipped"})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_planning_in_a_shallow_ci_checkout_uses_only_available_history(self):
        (self.source / "new").write_text("tip\n")
        head = self.save(self.source)
        clone = self.root / "shallow"
        self.git(self.root, "clone", "-q", "--depth=1", self.source.as_uri(), str(clone))
        config = clone / "examples/query-engine/connive.yaml"
        data = json.loads(self.cli("plan", config, "--json").stdout)
        self.assertEqual(data["base_sha"], head)
        self.assertTrue(data["shallow_source"])
        self.assertEqual(self.git(clone, "rev-list", "--count", "HEAD"), "1")

    def test_generated_workflow_can_be_staged_in_a_clone_ignoring_yaml(self):
        (self.source / ".gitignore").write_text("*.yml\n")
        self.save(self.source)
        before = self.snapshot()
        self.cli("plan", self.config)
        self.assertEqual(before, self.snapshot())

    def test_effective_controls_roles_and_ci_come_from_one_plan(self):
        data = yaml.safe_load(self.config.read_text())
        data["team"].update(workers=3, harness="claude", model="custom-model", harness_version="2.1.341")
        data["network"] = "allowlist"
        data["limits"] = {"duration": "90m", "max_model_tokens": 4521, "budget_usd": 5.25}
        marker = self.root / "unexpected"
        data["verification"]["tests"] = ["python3 -m unittest", f"touch {marker}"]
        data["goal"] = "Track π in the query engine."
        self.config.write_text(yaml.safe_dump(data))
        work = self.root / "rendered"
        work.mkdir()
        plan = build_plan(load_project(self.config), work, "test")
        env = plan.rendered["environment"]
        self.assertEqual(env["CONNIVE_MAX_MODEL_TOKENS"], "4521")
        self.assertEqual(env["CONNIVE_RUN_NETWORK"], "allowlist")
        self.assertEqual(env["LLM_MODEL"], "custom-model")
        self.assertEqual(env["AGENT_HARNESS"], "claude")
        self.assertEqual(env["CONNIVE_WORKERS"], "3")
        self.assertEqual(env["HOURS"], "1.5")
        self.assertEqual(env["CONNIVE_DELIVERY"], "off")
        self.assertNotIn("scheduled_sync", plan.rendered["hooks"])
        params = plan.rendered["skill_params"]
        self.assertIs(params["delivery_enabled"], False)
        self.assertEqual(params["acceptance_pr"], data["verification"]["tests"])
        self.assertEqual(params["acceptance_main"][-1], data["verification"]["benchmark"])
        self.assertEqual(params["max_model_tokens"], 4521)
        role = (work / "prompts/worker3.md").read_text()
        for required in [
            data["goal"],
            "queries_per_second",
            "1.3",
            "USD 5.25",
            "Local delivery only",
            "4521 model tokens",
            "5400 seconds",
            "python3 -m unittest",
        ]:
            self.assertIn(required, role)
        self.assertNotIn("delivered upstream", role)
        self.assertNotIn("${", role)
        stack = yaml.safe_load((work / "compose.yaml").read_text())
        self.assertIn("egress-filter", stack["services"])
        self.assertIn("agent-worker3", stack["services"])
        proxy = stack["services"]["egress-proxy"]["environment"]
        self.assertEqual(proxy["UPSTREAM_AGENT_HARNESS"], "${AGENT_HARNESS:-claude}")
        self.assertEqual(proxy["UPSTREAM_MAX_MODEL_TOKENS"], "4521")
        self.assertTrue(stack["networks"]["ci"]["internal"])
        self.assertNotIn(":-/var/run/docker.sock", (work / "compose.yaml").read_text())
        self.assertFalse(marker.exists())

    def test_default_model_settings_are_resolved_offline_for_each_harness(self):
        for harness in ("codex", "claude", "copilot", "pi"):
            with self.subTest(harness=harness):
                self.config.write_text(
                    f"repository: ../..\ngoal: Verify defaults\nteam: {{harness: {harness}}}\n"
                    "verification: {tests: check}\n"
                )
                plan = json.loads(self.cli("plan", self.config, "--json").stdout)
                team = plan["team"]
                self.assertEqual(team["harness"], harness)
                self.assertRegex(team["harness_version"], r"^\d+\.\d+\.\d+$")
                self.assertEqual(team["model"], plan["rendered"]["model_settings"]["model"])
                self.assertEqual((plan["network"], plan["delivery"]), ("offline", "local"))

    def test_invalid_yaml_and_unsupported_settings_are_errors(self):
        valid = yaml.safe_load(self.config.read_text())
        for field, value in [
            ("team.workers", True),
            ("team.workers", 0),
            ("team.workers", 9999),
            ("team.harness", "other"),
            ("team.harness_version", "latest"),
            ("team.coordination", "invalid"),
            ("team.model", "invalid model"),
            ("team.reasoning_effort", "surprise"),
            ("team.typo", 7),
            ("network", "open"),
            ("network", "auto"),
            ("delivery", "push"),
            ("verification.tests", []),
            ("verification.target_ratio", float("nan")),
            ("limits.duration", "0h"),
            ("limits.duration", ".1s"),
            ("limits.budget_usd", float("inf")),
            ("limits.max_model_tokens", 0),
            ("limits.budget_usd", False),
            ("goal", " "),
        ]:
            with self.subTest(field=field, value=value):
                original = json.loads(json.dumps(valid))
                section, dot, key = field.partition(".")
                (original[section] if dot else original)[key if dot else section] = value
                self.config.write_text(yaml.safe_dump(original))
                with self.assertRaises(ConniveError):
                    load_project(self.config)
        for document in (
            "goal: one\ngoal: two",
            "x: &x 2\ny: *x",
            "goal: [bad",
            "!!python/object:dict {}",
            "repository: .\ngoal: job\nverification: {tests: check, metric: qps}",
        ):
            self.config.write_text(document)
            with self.assertRaises(ConniveError):
                load_project(self.config)

    def test_sensitive_input_and_error_text_do_not_leak(self):
        for config in (
            "token: private-canary",
            "goal: [private-canary",
            "repository: https://user:private-canary@host/repo",
            "repository: .\ngoal: secret=private-canary",
            "repository: .\ngoal: test\nverification: {tests: check --token private-canary}",
        ):
            self.config.write_text(config)
            result = self.cli("plan", self.config, "--json", status=2)
            self.assertNotIn("private-canary", result.stderr + result.stdout)
            self.assertEqual(json.loads(result.stdout)["checks"][0]["status"], "failed")

    def test_missing_repository_commit_and_git(self):
        self.config.write_text(self.config.read_text().replace("../..", "./missing"))
        self.assertIn("working tree", self.cli("plan", self.config, status=1).stderr)
        self.config.write_text(self.config.read_text().replace("./missing", "../..") + "revision: missing\n")
        self.assertIn("revision", self.cli("plan", self.config, status=1).stderr)
        self.assertIn(
            "Install Git", self.cli("plan", self.config, status=1, PATH=str(self.empty_path())).stderr
        )

    def empty_path(self):
        (self.root / "connive").symlink_to(shutil.which("connive"))
        return self.root

    def test_rejects_host_socket_and_redirected_workflow(self):
        for socket in ["/var/run/docker.sock", "unix:///run/docker.sock"]:
            result = self.cli("plan", self.config, ACT_RUNNER_DOCKER_SOCKET=socket, status=1)
            self.assertIn("host Docker socket", result.stderr)
        (self.source / ".gitea").symlink_to(self.root)
        self.save(self.source)
        result = self.cli("plan", self.config, status=1)
        self.assertIn("workflow", result.stderr)
        self.assertFalse((self.root / "workflows").exists())

    def test_example_correctness_and_workload(self):
        self.assertIn("passed", self.fixture("check.py", self.source))
        self.fixture("optimize.py", self.source)
        self.assertIn("passed", self.fixture("check.py", self.source))
        self.assertGreater(json.loads(self.fixture("benchmark.py"))["queries_per_second"], 0)
