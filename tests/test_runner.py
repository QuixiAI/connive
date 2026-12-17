"""Fast tests for the simulation contract. No daemon, images or worker processes."""

import json
import os
from dataclasses import replace
from unittest.mock import patch

from connive.config import load_project
from connive.errors import ConniveError
from connive.orchestration.gitea import seed_bundle
from connive.orchestration.scenario import Scenario
from connive.orchestration.stack import Stack, profile
from connive.runner import Attempt
from connive.runs import Run, digest, prepare, write_record
from tests.support import LocalProject


class RunnerTests(LocalProject):
    def setUp(self):
        super().setUp()
        self.scenario = self.config.with_name("simulation.json")
        self.project = load_project(self.config)
        self.output = self.root / "run"

    def test_simulation_is_explicit_and_only_supports_an_offline_pair(self):
        result = self.cli("run", self.config, "--run-dir", self.output, status=2)
        self.assertIn("--simulate", result.stderr)
        self.assertFalse(self.output.exists())
        for project in (
            replace(self.project, network="allowlist"),
            replace(self.project, team=replace(self.project.team, workers=3)),
        ):
            with self.assertRaises(ConniveError):
                Scenario.load(self.scenario, project)

    def test_unsafe_or_ambiguous_edits_fail_before_services_start(self):
        base = json.loads(self.scenario.read_text())
        for change in (
            {"file": "/etc/config"},
            {"file": "../outside"},
            {"file": ".git/config"},
            {"file": ".gitea/workflows/connive.yml"},
            {"file": "settings/.env"},
            {"review": "force"},
            {"replace": None},
            {"find": ""},
            {"replace": base["find"]},
            {"replace": "\ud800"},
            {"replace": "SERVICE_API_KEY=private-canary"},
            {"replace": "connect(user, password='private-canary')"},
            {"extra": "field"},
        ):
            with self.subTest(change=change):
                self.scenario.write_text(json.dumps(base | change))
                with self.assertRaises(ConniveError):
                    Scenario.load(self.scenario, self.project)
        self.scenario.write_text('{"find":"a","find":"b"}')
        with self.assertRaises(ConniveError):
            Scenario.load(self.scenario, self.project)

    def test_invalid_edit_is_not_a_manually_exportable_run(self):
        case = json.loads(self.scenario.read_text())
        case["find"] = "not in fixture"
        self.scenario.write_text(json.dumps(case))
        result = self.cli(
            "run", self.config, "--simulate", self.scenario, "--run-dir", self.output, "--json", status=1
        )
        self.assertEqual(json.loads(result.stdout)["checks"][0]["name"], "scenario")
        self.assertEqual(json.loads((self.output / "team.json").read_bytes())["cleanup"], "not_started")
        self.cli("export", self.output, status=1)
        self.assertFalse((self.output / "result.patch").exists())

    def test_export_requires_intact_team_evidence_and_verified_teardown(self):
        prepared = prepare(self.project, self.output, simulation={"mode": "scripted"})
        run = Run.resume(self.output, start_team=True)
        run.team_head = prepared["seed_sha"]
        path = self.output / "team.json"
        report = {
            "status": "integrated",
            "team_head": run.team_head,
            "run_id": run.run_id,
            "cleanup": "verified",
        }
        write_record(path, report)
        run.team_sha256 = digest(path)
        run.record("integrated")
        write_record(path, report | {"cleanup": "failed"})
        self.assertIn("changed team.json", self.cli("export", self.output, status=1).stderr)
        # The report must also describe a clean shutdown, even when the checksum matches.
        run.team_sha256 = digest(path)
        run.record("integrated")
        self.assertIn("Team evidence", self.cli("export", self.output, status=1).stderr)
        self.assertFalse((self.output / "result.patch").exists())

    def test_profile_is_internal_and_ci_has_no_socket_or_network(self):
        spec = profile()
        self.assertTrue(spec["networks"]["default"]["internal"])
        services = spec["services"]
        self.assertEqual(set(services), {"model", "worker1", "worker2", "ci", "gitea"})
        self.assertEqual(services["ci"]["network_mode"], "none")
        self.assertEqual(services["gitea"]["environment"]["GITEA__actions__ENABLED"], "false")
        for value in services.values():
            self.assertNotIn("volumes", value)
            self.assertNotIn("ports", value)
            self.assertTrue(value["read_only"])
            self.assertEqual(value["cap_drop"], ["ALL"])
            self.assertEqual(value["pull_policy"], "never")
            self.assertIn("@sha256:", value["image"])
        self.assertNotIn("docker.sock", json.dumps(spec))

    def test_oversize_bundle_rejected_before_startup(self):
        prepared = prepare(self.project, self.output, simulation={"mode": "scripted"})
        with (
            patch("connive.orchestration.gitea.MAX_BUNDLE", 1),
            self.assertRaisesRegex(ConniveError, "96 MiB"),
        ):
            seed_bundle(self.output / "_seed")
        self.assertEqual(self.git(prepared["team_dir"], "rev-parse", "HEAD"), prepared["seed_sha"])
        self.assertFalse(list(self.output.rglob("*.bundle")))

    def test_signal_during_cleanup_retries_before_propagating(self):
        prepare(self.project, self.output, simulation={"mode": "scripted"})
        run = Run.resume(self.output, start_team=True)
        attempt = Attempt(run, Scenario.load(self.scenario, self.project))
        attempt.stack.started = True
        attempt.report["cleanup"] = "required"
        with (
            patch.object(Stack, "compose", side_effect=[KeyboardInterrupt, b""]) as down,
            patch.object(Stack, "resources", return_value=False),
            self.assertRaises(KeyboardInterrupt),
        ):
            attempt.teardown()
        self.assertEqual(down.call_count, 2)
        self.assertEqual(attempt.report["cleanup"], "verified")
        self.assertEqual(attempt.report["status"], "interrupted")

    def test_remote_docker_rejected_before_contact(self):
        with (
            patch.dict(os.environ, DOCKER_HOST="tcp://example.invalid:2375", DOCKER_CONTEXT=""),
            patch("shutil.which", return_value="docker"),
            patch.object(Stack, "docker") as invoke,
            self.assertRaisesRegex(ConniveError, "local Docker"),
        ):
            Stack("a" * 32, self.root).preflight()
        invoke.assert_not_called()
