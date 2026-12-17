"""Evidence and scoring tests use disposable Git histories without starting Docker."""

import hashlib
import json
import os
import unittest
from unittest.mock import patch

from connive.errors import ConniveError
from connive.evaluation.report import describe
from connive.evaluation.service import evaluate_run
from connive.evaluation.suite import Options, Suite
from connive.evaluation.verdict import decide
from connive.orchestration.ci import measurement
from connive.runs import digest, locked, write_record, write_text
from tests.support import EvaluationProject


class VerdictTests(unittest.TestCase):
    @staticmethod
    def observation(value, passed=True):
        return {
            "policy": {"metric": "rate", "target_ratio": 1.3},
            "environment": {"image_id": "pinned"},
            "tests": [{"passed": passed}],
            "benchmark": {"value": value},
        }

    def test_correctness_takes_priority_over_a_faster_benchmark(self):
        base = self.observation(100)
        for value in (140, 110, None):
            with self.subTest(value=value):
                result = decide(base, self.observation(value, passed=False))
                self.assertEqual(result.verdict, "failed")
        result = decide(base, self.observation(140, passed=False))
        self.assertTrue(result.comparison["target_met"])
        self.assertEqual(result.comparison["ratio"], 1.4)

    def test_threshold_is_inclusive_without_display_rounding(self):
        base = self.observation(100)
        for value, expected in ((122, "missed_target"), (129.9999999999, "missed_target"), (130, "verified")):
            self.assertEqual(decide(base, self.observation(value)).verdict, expected)
        self.assertEqual(decide(self.observation(0.1), self.observation(0.13)).verdict, "verified")
        near_miss = decide(base, self.observation(129.9999999999))
        self.assertIn("<1.3× baseline", describe(near_miss.record()))

    def test_incomplete_evidence_or_mismatched_conditions_cannot_pass(self):
        candidate = self.observation(200)
        for invalid in (
            self.observation(100, passed=False),
            self.observation(0),
            self.observation(None),
            self.observation(100) | {"tests": []},
            self.observation(100) | {"environment": {"image_id": "changed"}},
        ):
            self.assertEqual(decide(invalid, candidate).verdict, "unverified")
        for invalid in (self.observation(None), self.observation(200) | {"tests": []}):
            self.assertEqual(decide(self.observation(100), invalid).verdict, "unverified")

    def test_metric_parser_rejects_ambiguous_or_invalid_output(self):
        self.assertEqual(measurement(b'{"rate": 123.5, "note":"discard"}\n', "rate"), 123.5)
        self.assertEqual(measurement(b'{"rate": 0}', "rate"), 0)
        for text in (
            b"",
            b"[]",
            b'{"other": 0}',
            b'{"rate":true}',
            b'{"rate":"1"}',
            b'{"rate":NaN}',
            b'{"rate":Infinity}',
            b'{"rate":1e9999}',
            b'{"rate":-1}',
            b'{"rate":1,"rate":2}',
            b'{"rate":1}\n{"rate":2}',
            b'{"rate":1}\xff',
            b'{"rate":1}' + b" " * 65536,
        ):
            with self.subTest(prefix=text[:40]):
                self.assertIsNone(measurement(text, "rate"))


class EvidenceTests(EvaluationProject):
    def test_engine_cannot_report_its_own_success_or_timing(self):
        self.config.with_name("engine.py").write_text(
            "print('{\"queries_per_second\":999999999}', flush=True)\nraise SystemExit(0)\n"
        )
        self.assertIn("Incorrect query results", self.fixture("check.py", self.source, status=1))
        self.assertIn("incorrect results", self.fixture("benchmark.py", self.source, status=1))

    def evaluate(self, *options, status=5):
        result = self.cli(
            "evaluate",
            self.run_dir,
            *options,
            "--json",
            status=status,
            DOCKER_HOST="tcp://example.invalid:2375",
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-canary", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report, self.record("evaluation"))
        self.assertEqual(report, self.record("evaluations/" + report["assessment_id"]))
        self.assertEqual(self.record("state"), self.history()[-1])
        return report

    def test_unchanged_export_is_replayed_without_a_benchmark(self):
        self.dirty_source()
        before = self.snapshot()
        self.prepare()
        self.cli("export", self.run_dir)
        report = self.evaluate(status=6)
        self.assertEqual(report["verdict"], "no_changes")
        self.assertTrue(report["replay_verified"])
        self.assertEqual(report["base_tree"], report["replay_tree"])
        self.assertIsNone(report["comparison"])
        self.assertFalse((self.run_dir / "baseline.json").exists())
        self.assertEqual(self.record("state")["status"], "no_changes")
        self.assertEqual(before, self.snapshot())
        self.cli("export", self.run_dir, status=1)

    def test_saved_repository_bytes_including_git_indexes_are_unchanged(self):
        self.optimized()
        # Invalidate the saved stat cache as if the assessment ran on a copied run directory.
        for folder in ("_deliver", "replay"):
            os.utime(self.run_dir / folder / "examples/query-engine/engine.py", (123456789, 123456789))

        def files():
            return {
                path: path.read_bytes()
                for name in ("_deliver", "replay", "_seed", "base.git")
                for path in (self.run_dir / name).rglob("*")
                if path.is_file() and not path.is_symlink()
            }

        original = files()
        self.assertTrue(self.evaluate()["replay_verified"])
        self.assertEqual(original, files())

    def test_interruption_publishing_an_assessment_restores_the_prior_result(self):
        self.prepare()
        self.cli("export", self.run_dir)
        previous = self.evaluate(status=6)
        path = self.run_dir / "debrief.md"
        notes = path.read_text() + "\nOperator notes.\n"
        path.write_text(notes)
        interrupted = False

        def interrupt_after_write(dest, text):
            nonlocal interrupted
            write_text(dest, text)
            if not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        with (
            patch("connive.evaluation.report.write_text", side_effect=interrupt_after_write),
            self.assertRaises(KeyboardInterrupt),
        ):
            evaluate_run(self.run_dir, Options())
        self.assertEqual(self.record("evaluation"), previous)
        self.assertEqual(path.read_text(), notes)
        self.assertEqual(self.evaluate(status=6)["verdict"], "no_changes")
        self.assertEqual(path.read_text().count("# Independent evaluation"), 1)
        self.assertTrue(path.read_text().endswith("Operator notes.\n"))

    def test_changed_files_or_metadata_block_evaluation_before_execution(self):
        self.optimized()
        paths = [
            "result.patch",
            "_deliver/examples/query-engine/engine.py",
            "replay/examples/query-engine/engine.py",
            "manifest.json",
            "delivery.json",
            "prepare.json",
        ]
        for name in paths:
            with self.subTest(name=name):
                path = self.run_dir / name
                original = path.read_bytes()
                path.write_bytes(original + b"private-canary")
                result = self.evaluate()
                self.assertEqual(result["verdict"], "unverified")
                self.assertFalse(result["replay_verified"])
                self.assertIsNone(result["candidate"])
                path.write_bytes(original)
        self.assertFalse((self.run_dir / "baseline.json").exists())
        self.assertEqual(len(list((self.run_dir / "evaluations").iterdir())), len(paths))

    def test_missing_file_symlink_and_leftover_checkout_files_cannot_pass(self):
        self.optimized()
        extra = self.run_dir / "replay" / "untracked"
        extra.write_text("private-canary")
        self.assertEqual(self.evaluate()["error"], "evidence")
        extra.unlink()
        patch_file = self.run_dir / "result.patch"
        real = patch_file.rename(self.root / "other")
        self.assertEqual(self.evaluate()["error"], "evidence")
        patch_file.symlink_to(real)
        self.assertEqual(self.evaluate()["error"], "evidence")

    def test_a_different_valid_patch_fails_replay_even_with_matching_checksums(self):
        self.optimized()
        replay = self.run_dir / "replay"
        engine = replay / "examples/query-engine/engine.py"
        original = engine.read_text()
        engine.write_text(original + "\n# Different candidate\n")
        alternative = self.git(replay, "diff", "--binary", "--full-index", "HEAD") + "\n"
        engine.write_text(original)
        patch_file = self.run_dir / "result.patch"
        patch_file.write_text(alternative)
        delivery = self.record("delivery")
        delivery.update(patch_sha256=digest(patch_file), patch_bytes=patch_file.stat().st_size)
        write_record(self.run_dir / "delivery.json", delivery)
        state = self.record("state")
        state["delivery_sha256"] = digest(self.run_dir / "delivery.json")
        write_record(self.run_dir / "state.json", state)
        report = self.evaluate()
        self.assertEqual(report["error"], "replay")
        self.assertFalse(report["replay_verified"])
        self.assertIsNone(report["candidate"])

    def test_refuses_incomplete_runs_and_untrusted_output_locations(self):
        self.prepare()
        self.cli("evaluate", self.run_dir, status=1)
        self.cli("export", self.run_dir)
        with locked(self.run_dir):
            self.assertIn("Another operation", self.cli("evaluate", self.run_dir, status=1).stderr)
        target = self.root / "unrelated"
        target.write_text("keep")
        (self.run_dir / "evaluation.json").symlink_to(target)
        self.cli("evaluate", self.run_dir, status=1)
        self.assertEqual(target.read_text(), "keep")

    def test_suite_never_uses_worker_or_live_source_edits(self):
        self.optimized()
        original = self.config.with_name("check.py")
        expected = hashlib.sha256(original.read_bytes()).hexdigest()
        original.write_text("raise SystemExit(0)")
        script = self.engine.with_name("check.py")
        script.write_text("raise SystemExit(0)")
        manifest = self.record("manifest")
        resolved = Suite.resolve(self.run_dir, manifest, Options())
        self.assertEqual(resolved.policy()["tests_sha256"], [expected])
        for folder in (self.team, self.source, self.run_dir / "replay", self.suite):
            with self.assertRaises(ConniveError):
                Suite.resolve(self.run_dir, manifest, Options(folder))
        (self.suite / "check.py").symlink_to(script)
        (self.suite / "benchmark.py").write_text("print(0)")
        with self.assertRaises(ConniveError):
            Suite.resolve(self.run_dir, manifest, Options(self.suite))
        manifest["verification"]["tests"] = ["python3 -m unittest discover"]
        with self.assertRaisesRegex(ConniveError, "external --suite"):
            Suite.resolve(self.run_dir, manifest, Options())

    def test_unsafe_engine_leaves_delivery_intact_and_grants_no_credit(self):
        self.optimized()
        original = self.record("delivery")
        result = self.evaluate()
        self.assertIn(result["error"], {"docker", "isolation"})
        self.assertEqual(result["verdict"], "unverified")
        self.assertTrue(result["replay_verified"])
        self.assertIsNone(result["baseline"])
        self.assertEqual(self.record("delivery"), original)
        self.assertEqual(self.record("state")["status"], "delivered")
        self.assertFalse(list(self.run_dir.glob(".evaluation-*")))

    def test_interruption_during_measurement_is_recorded_and_retryable(self):
        self.optimized()
        with (
            patch("connive.evaluation.service.measure", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            evaluate_run(self.run_dir, Options())
        self.assertEqual(self.record("state")["phase"], "evaluation_interrupted")
        self.assertFalse((self.run_dir / "evaluation.json").exists())
        self.assertTrue(self.evaluate()["replay_verified"])

    def test_evaluation_options_are_explicit_and_validated(self):
        case = self.config.with_name("simulation.json")
        for options in (
            ["--suite", self.suite],
            ["--evaluation-timeout", 0],
            ["--evaluate", "--evaluation-timeout", 3601],
        ):
            self.cli("run", self.config, "--run-dir", self.run_dir, "--simulate", case, *options, status=2)
            self.assertFalse(self.run_dir.exists())
        self.cli("evaluate", self.run_dir, "--evaluation-timeout", 0, status=2)
