"""Exercise the installed CLI against real disposable runs without a Docker daemon."""

import json
import os
import shutil

import yaml

from connive.runs import Run, digest, locked, write_record
from tests.support import EvaluationProject


class ReportingTests(EvaluationProject):
    def command(self, command, *options, status=0, reference=None, **env):
        result = self.cli(
            command,
            reference or self.run_dir,
            *options,
            "--json",
            status=status,
            DOCKER_HOST="tcp://example.invalid:2375",
            OPENAI_API_KEY="private-canary",
            **env,
        )
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-canary", result.stdout)
        return json.loads(result.stdout)

    def contents(self):
        return {
            p.relative_to(self.run_dir): p.read_bytes()
            for p in self.run_dir.rglob("*")
            if p.is_file() and not p.is_symlink()
        }

    def test_usage_errors_are_one_safe_json_document(self):
        for args in (
            ("status",),
            ("debrief", ".", "--markdown"),
            ("reproduce", ".", "--checkout"),
            ("status", ".", "--api-key", "private-canary"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args, "--json", status=2)
                self.assertEqual(result.stderr, "")
                self.assertNotIn("private-canary", result.stdout)
                error = json.loads(result.stdout)
                self.assertEqual(error["checks"][0]["name"], "configuration")
                self.assertIn("--help", error["checks"][0]["detail"])

    def test_standalone_guide_and_markdown_quote_public_inputs(self):
        data = yaml.safe_load(self.config.read_bytes())
        data["goal"] = "Handle `keys` with a literal ```bash example and <em>markup</em>"
        self.config.write_text(yaml.safe_dump(data))
        self.optimized()
        notes = (self.run_dir / "debrief.md").read_text()
        report = self.cli("debrief", self.run_dir, "--markdown").stdout
        self.assertLess(notes.index("```bash\n"), notes.index("## Export record"))
        for text in (notes, report):
            self.assertIn("```` " + data["goal"] + " ````", text)
            self.assertIn("## Launch policy", text)
            self.assertIn(self.base, text)
            self.assertIn("1,000,000 tokens", text)
            self.assertIn("offline network", text)
            self.assertIn("examples/query-engine/engine.py", text)

    def test_invalid_event_and_state_values_are_never_echoed(self):
        self.prepare()
        original = self.record("state")
        state = self.run_dir / "state.json"
        for extra in ('"attempt":NaN', '"attempt":1e500', '"run_id":"private-canary"'):
            state.write_text("{" + extra + "," + json.dumps(original)[1:])
            self.command("status", status=1)
        # Both files agree. The value is still unsafe to present.
        unsafe = original | {"phase": "ghp_private-canary"}
        write_record(state, unsafe)
        with (self.run_dir / "events.jsonl").open("a") as stream:
            stream.write(json.dumps(unsafe) + "\n")
        self.command("status", status=1)
        self.command("debrief", status=1)

    def test_unavailable_engine_keeps_the_export_and_reports_an_unverified_assessment(self):
        self.optimized()
        result = self.command("evaluate", status=5)
        self.assertEqual(result["verdict"], "unverified")
        report = self.command("debrief")
        self.assertEqual(report["status"], "delivered")
        self.assertEqual(report["verdict"], "unverified")
        self.assertEqual(report["check"], result["error"])
        self.assertIsNone(report["evaluation"]["candidate"])
        self.assertEqual(self.command("reproduce")["replay_tree"], report["delivery"]["delivered_tree"])

    def test_report_requires_a_suite_for_shell_commands(self):
        data = yaml.safe_load(self.config.read_bytes())
        data["verification"] = {"tests": "pytest -q"}
        self.config.write_text(yaml.safe_dump(data))
        self.optimized()
        self.assertIn("--suite", self.command("status")["next_step"])
        detail = self.command("debrief")
        self.assertIn("--suite /path/to/trusted-suite", detail["reproduction"]["evaluate"])
        self.assertEqual(detail["configuration"]["verification"]["tests"], ["pytest -q"])

    def test_allowlist_plan_can_replay_without_advertising_an_unsupported_evaluation(self):
        data = yaml.safe_load(self.config.read_bytes())
        data["network"] = "allowlist"
        self.config.write_text(yaml.safe_dump(data))
        self.optimized()
        detail = self.command("debrief")
        self.assertEqual(detail["outcome"], "unverified")
        self.assertIn("offline", detail["next_step"])
        self.assertIsNone(detail["reproduction"]["evaluate"])
        self.assertEqual(self.command("reproduce")["replay_tree"], detail["delivery"]["delivered_tree"])

    def test_read_only_status_and_report_work_after_source_moves(self):
        self.dirty_source()
        source = self.snapshot()
        self.optimized()
        old = self.root / "moved"
        self.source.rename(old)
        notes = self.run_dir / "debrief.md"
        notes.write_text("Operator notes. Do not load into reports. private-canary")
        before = self.contents()
        status = self.command("status")
        report = self.command("debrief")
        self.assertEqual(status["status"], "delivered")
        self.assertEqual(status["outcome"], "unverified")
        self.assertIsNone(status["verdict"])
        self.assertEqual(report["goal"], self.record("manifest")["goal"])
        self.assertEqual(report["configuration"]["limits"], status["limits"])
        self.assertIsNone(report["team"])
        self.assertIsNone(report["usage"])
        self.assertIsNone(report["evaluation"])
        self.assertIn("local edits", " ".join(report["risks"]))
        self.assertEqual(report["delivery"]["base_sha"], self.base)
        self.assertEqual(report["delivery"]["patch_sha256"], digest(self.run_dir / "result.patch"))
        self.assertEqual(report["reproduction"]["replay"], "connive reproduce .")
        self.assertEqual(report["reproduction"]["directory"], str(self.run_dir))
        self.assertEqual(self.command("reproduce")["base_sha"], self.base)
        for option in ([], ["--markdown"]):
            text = self.cli("debrief", self.run_dir, *option).stdout
            self.assertNotIn("private-canary", text)
            self.assertIn("Unverified", text)
            self.assertIn("connive reproduce .", text)
            self.assertIn("examples/query-engine/engine.py", text)
            if option:
                self.assertIn("## Reproduction", text)
        self.assertEqual(before, self.contents())
        self.assertFalse(self.source.exists())
        old.rename(self.source)
        self.assertEqual(source, self.snapshot())

    def test_exact_run_id_lookup_never_follows_links_or_guesses(self):
        self.prepare()
        identifier = self.record("state")["run_id"]
        self.assertEqual(
            self.command("status", "--runs-dir", self.root, reference=identifier)["status"], "prepared"
        )
        self.command("status", "--runs-dir", self.root, reference=identifier[:8], status=2)
        self.command("status", "--runs-dir", self.root, reference="f" * 32, status=1)
        parent = self.root / "runs"
        parent.mkdir()
        (parent / "link").symlink_to(self.run_dir)
        self.command("status", reference=identifier, status=1)
        self.command("status", reference=parent / "link", status=1)
        moved = parent / "one"
        self.run_dir.rename(moved)
        result = self.command("debrief", reference=identifier)
        self.assertEqual(result["run_dir"], str(moved))
        self.assertIn("connive export", result["next_step"])
        self.assertIsNone(result["delivery"])
        shutil.copytree(moved, parent / "two")
        self.assertIn(
            "Multiple", self.command("status", reference=identifier, status=1)["checks"][0]["detail"]
        )

    def test_reproduction_preserves_base_and_isolated_checkout_with_binary_and_deletion(self):
        self.dirty_source()
        source = self.snapshot()
        self.prepare()
        payload = bytes(range(256)) * 16
        (self.team / "opaque.bin").write_bytes(payload)
        self.engine.unlink()
        self.export()
        original = self.contents()
        dest = self.root / "retained clone"
        info = self.command("reproduce", "--checkout", dest, GIT_DIR=str(self.source / ".git"))
        delivery = self.record("delivery")
        self.assertEqual(info["status"], "reproduced")
        self.assertFalse(info["verification_executed"])
        self.assertEqual(info["checkout"], str(dest))
        self.assertEqual(dest.stat().st_mode & 0o077, 0)
        self.assertEqual(info["replay_tree"], delivery["delivered_tree"])
        self.assertEqual(info["patch_sha256"], delivery["patch_sha256"])
        self.assertEqual((dest / "opaque.bin").read_bytes(), payload)
        self.assertFalse((dest / "examples/query-engine/engine.py").exists())
        self.assertFalse((dest / ".gitea/workflows/connive.yml").exists())
        self.assertEqual(self.git(dest, "rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git(dest, "write-tree"), delivery["delivered_tree"])
        self.assertEqual(self.git(dest, "remote"), "")
        self.assertEqual(self.git(dest, "branch", "--show-current"), "")
        self.assertEqual(original, self.contents())
        self.assertEqual(source, self.snapshot())

    def test_temporary_replay_and_empty_result(self):
        self.prepare()
        self.cli("export", self.run_dir)
        self.assertEqual(self.command("debrief")["outcome"], "no_changes")
        self.assertIsNone(self.command("status")["verdict"])
        self.command("evaluate", status=6)
        report = self.command("debrief")
        self.assertEqual(report["verdict"], "no_changes")
        self.assertEqual(report["delivery"]["patch_bytes"], 0)
        self.assertIsNone(report["reproduction"]["evaluate"])
        before = self.contents()
        with locked(self.run_dir):
            self.assertTrue(self.command("status")["busy"])
            self.assertTrue(self.command("debrief")["busy"])
            self.command("reproduce", status=1)
        temp_alias = self.root / "temp-alias"
        temp_alias.symlink_to(self.root, target_is_directory=True)
        replay = self.command("reproduce", TMPDIR=str(temp_alias))
        self.assertIsNone(replay["checkout"])
        self.assertEqual(replay["delivery_status"], "no_changes")
        self.assertEqual(replay["replay_tree"], self.record("manifest")["base_tree"])
        self.assertFalse(list(self.root.glob(".connive-replay-*")))
        self.assertEqual(before, self.contents())

    def test_reproduction_refuses_existing_paths_symlinks_and_repository_destinations(self):
        self.optimized()
        existing = self.root / "existing"
        existing.mkdir()
        link = self.root / "link"
        link.symlink_to(self.root / "missing")
        before = self.contents()
        source = self.snapshot()
        for target in (
            existing,
            link,
            self.run_dir / "clone",
            self.source / "copy",
            self.source / ".git/private",
            self.root / "nonexistent" / "child",
            self.root / "token=private-canary",
        ):
            self.command("reproduce", "--checkout", target, status=1)
        self.assertTrue(link.is_symlink())
        self.assertFalse((self.root / "missing").exists())
        self.assertEqual(list(existing.iterdir()), [])
        self.assertEqual(before, self.contents())
        self.assertEqual(source, self.snapshot())

    def test_failed_preparation_is_inspectable_without_inventing_a_plan(self):
        data = yaml.safe_load(self.config.read_bytes())
        data["revision"] = "missing-private-canary"
        self.config.write_text(yaml.safe_dump(data))
        self.cli("prepare", self.config, "--run-dir", self.run_dir, status=1)
        before = self.contents()
        for command in ("status", "debrief"):
            result = self.command(command)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["stage"], "preparing")
            self.assertEqual(result["outcome"], "failed")
            self.assertIsNone(result["base_sha"])
            self.assertIsNone(result["goal"])
            self.assertIn("new run directory", result["next_step"])
        self.command("reproduce", status=1)
        self.assertEqual(before, self.contents())

    def test_damaged_or_missing_artifacts_cannot_claim_success_or_publish_a_checkout(self):
        self.optimized()
        dest = self.root / "blocked"
        for name in ("result.patch", "manifest.json", "delivery.json", "prepare.json"):
            with self.subTest(name=name):
                path = self.run_dir / name
                original = path.read_bytes()
                path.write_bytes(b"private-canary")
                for action in ("status", "debrief"):
                    report = self.command(action, status=1)
                    self.assertEqual(report["outcome"], "unverified")
                    self.assertTrue(report["evidence_errors"])
                    self.assertIsNone(report["verdict"])
                self.command("reproduce", "--checkout", dest, status=1)
                self.assertFalse(dest.exists())
                path.write_bytes(original)
        (self.run_dir / "replay/examples/query-engine/engine.py").write_text("private-canary")
        self.assertTrue(self.command("debrief", status=1)["evidence_errors"])
        self.command("reproduce", "--checkout", dest, status=1)
        self.assertFalse(dest.exists())

    def test_interrupted_evaluation_preserves_previous_verdict_separately(self):
        self.prepare()
        self.cli("export", self.run_dir)
        self.command("evaluate", status=6)
        state = self.record("state")
        run = Run.from_state(self.run_dir, state)
        run.record(
            "no_changes",
            phase="evaluation_interrupted",
            **{key: state[key] for key in ("delivered_head", "delivery_sha256", "evaluation_sha256")},
        )
        report = self.command("debrief")
        self.assertEqual(report["outcome"], "interrupted")
        self.assertIsNone(report["verdict"])
        self.assertEqual(report["evaluation"]["previous_verdict"], "no_changes")
        self.assertEqual([e["event"] for e in report["history"]], ["no_changes", "evaluation_interrupted"])
        self.assertIn("evaluate", report["next_step"])

    def test_no_stale_assessment_when_evidence_changes(self):
        self.prepare()
        self.cli("export", self.run_dir)
        assessment = self.command("evaluate", status=6)
        for path in (
            self.run_dir / "evaluation.json",
            self.run_dir / "evaluations" / (assessment["assessment_id"] + ".json"),
        ):
            raw = path.read_bytes()
            path.write_bytes(b"private-canary")
            report = self.command("debrief", status=1)
            self.assertEqual(report["outcome"], "unverified")
            self.assertIsNone(report["verdict"])
            self.assertIsNone(report["reproduction"])
            path.write_bytes(raw)

    def test_rejects_unsafe_or_divergent_history_without_repair(self):
        self.prepare()
        events = self.run_dir / "events.jsonl"
        original = events.read_bytes()
        events.write_bytes(original.split(b"\n", 1)[1])
        self.command("status", status=1)
        events.write_bytes(original + b"private-canary")
        self.command("status", status=1)
        self.assertEqual(events.read_bytes(), original + b"private-canary")
        events.unlink()
        os.mkfifo(events)
        self.command("debrief", status=1)
        events.unlink()
        events.write_bytes(original)
        state = self.record("state")
        write_record(self.run_dir / "state.json", state | {"status": "delivered"})
        self.command("status", status=1)
        self.assertEqual(self.record("state")["status"], "delivered")

    def test_replay_requires_a_committed_history_and_never_repairs_it(self):
        self.optimized()
        state = self.record("state")
        events = self.run_dir / "events.jsonl"
        with events.open("a") as stream:
            stream.write(json.dumps(state | {"phase": "evaluating"}) + "\n")
        before = self.contents()
        dest = self.root / "new"
        self.command("reproduce", "--checkout", dest, status=1)
        self.assertFalse(dest.exists())
        detail = self.command("debrief", status=1)
        self.assertIsNone(detail["reproduction"])
        self.assertEqual(before, self.contents())
