"""Simulate process loss at durable file boundaries, outside Python exception cleanup."""

from pathlib import Path
from unittest.mock import patch

from connive.errors import ConniveError
from connive.evaluation.report import recover_publication
from connive.evaluation.service import _baseline, evaluate_run
from connive.evaluation.suite import Options, Suite
from connive.runs import Run, locked, write_record
from tests.support import EvaluationProject


class PublicationTests(EvaluationProject):
    def test_orphan_baseline_requires_matching_intent_and_original_policy(self):
        self.optimized()
        manifest = self.record("manifest")
        run = Run.from_state(self.run_dir, self.record("state"))
        suite = Suite.resolve(self.run_dir, manifest, Options())
        result = {
            "commit": manifest["base_sha"],
            "tree": manifest["base_tree"],
            "policy": suite.policy(),
            "cleanup": "verified",
            "environment": {"profile_sha256": "a" * 64, "image_id": "test"},
            "tests": [{"passed": True}],
            "benchmark": {"value": 1},
        }
        rename = Path.replace

        def lose_controller(path, destination):
            rename(path, destination)
            if destination.name == "baseline.json":
                raise SystemExit

        with (
            patch("connive.evaluation.service.measure", return_value=result),
            patch.object(Path, "replace", lose_controller),
            self.assertRaises(SystemExit),
        ):
            _baseline(run, manifest, suite, before_team=True)
        self.assertIsNone(run.baseline_sha256)
        with self.assertRaises(ConniveError):
            _baseline(
                run,
                manifest,
                Suite.resolve(self.run_dir, manifest, Options(timeout_seconds=30)),
                before_team=True,
            )
        saved = self.record("baseline")
        write_record(self.run_dir / "baseline.json", saved | {"tests": []})
        with self.assertRaises(ConniveError):
            _baseline(run, manifest, suite, before_team=True)
        write_record(self.run_dir / "baseline.json", saved)
        self.assertEqual(_baseline(run, manifest, suite, before_team=True), saved)
        self.assertIsNotNone(run.baseline_sha256)

    def test_retry_after_kill_between_latest_result_and_event(self):
        self.prepare()
        self.cli("export", self.run_dir)

        def lose_controller(path, result):
            write_record(path, result)
            if path.name == "evaluation.json":
                raise SystemExit

        for attempt in range(2):
            with (
                patch("connive.evaluation.report.write_record", side_effect=lose_controller),
                self.assertRaises(SystemExit),
            ):
                evaluate_run(self.run_dir, Options())
            self.assertTrue((self.run_dir / ".evaluation.pending.json").is_file())
            self.assertEqual(evaluate_run(self.run_dir, Options())["verdict"], "no_changes")
            self.assertFalse((self.run_dir / ".evaluation.pending.json").exists())
            self.assertEqual((self.run_dir / "debrief.md").read_text().count("# Independent evaluation"), 1)
            self.assertEqual(len(list((self.run_dir / "evaluations").glob("*.json"))), 2 * (attempt + 1))

    def test_never_replace_unowned_output_or_tampered_intent(self):
        self.prepare()
        self.cli("export", self.run_dir)
        path = self.run_dir / "evaluation.json"
        write_record(path, {"unrelated": True})
        with self.assertRaises(ConniveError):
            evaluate_run(self.run_dir, Options())
        write_record(
            self.run_dir / ".evaluation.pending.json",
            {"new": "a" * 64, "run_id": self.record("state")["run_id"]},
        )
        with locked(self.run_dir), self.assertRaises(ConniveError):
            recover_publication(self.run_dir)
        self.assertEqual(self.record("evaluation"), {"unrelated": True})
