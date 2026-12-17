"""Failures must not publish partial results or write back into the source."""

import json
import os
import shlex
import shutil
from pathlib import Path
from unittest.mock import patch

from connive.delivery import ARTIFACTS, export_run
from connive.errors import ConniveError
from connive.preflight import WORKFLOW, invoke_pack
from connive.runs import locked
from tests.support import LocalProject


class RecoveryTests(LocalProject):
    def setUp(self):
        super().setUp()
        self.run_dir = self.root / "run"
        self.team = self.run_dir / "_seed"

    def state(self):
        return json.loads((self.run_dir / "state.json").read_text())

    def prepare(self):
        self.cli("prepare", self.config, "--run-dir", self.run_dir)
        self.assertEqual(self.state()["status"], "prepared")

    def withheld(self, status="failed"):
        self.assertEqual(self.state()["status"], status)
        for name in ARTIFACTS:
            self.assertFalse(os.path.lexists(self.run_dir / name))
        self.assertEqual(list(self.run_dir.glob(".export-*")), [])

    def test_invalid_revision_records_failure_without_touching_source(self):
        self.config.write_text(self.config.read_text() + "revision: missing\n")
        before = self.snapshot()
        result = self.cli("prepare", self.config, "--run-dir", self.run_dir, "--json", status=1)
        self.assertIn("revision", result.stdout)
        self.withheld()
        self.assertFalse((self.run_dir / "manifest.json").exists())
        self.cli("export", self.run_dir, status=1)
        self.assertEqual(before, self.snapshot())

    def test_existing_or_in_source_directories_are_never_used(self):
        before = self.snapshot()
        alias = self.root / "alias"
        alias.symlink_to(self.source)
        self.run_dir.mkdir()
        for path in (self.source / "new", self.source / ".git/new", alias / "sub/run", self.run_dir):
            self.cli("prepare", self.config, "--run-dir", path, status=1)
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.source / "sub").exists())
        self.assertEqual(list(self.run_dir.iterdir()), [])

    def test_requires_clean_main_descended_from_seed(self):
        self.prepare()
        seed_sha = self.state()["seed_sha"]
        (self.team / "untracked").write_text("pending\n")
        self.assertIn("pending", self.cli("export", self.run_dir, status=1).stderr)
        self.withheld()
        (self.team / "untracked").unlink()
        self.git(self.team, "switch", "-qc", "feature")
        self.assertIn("main", self.cli("export", self.run_dir, status=1).stderr)
        self.git(self.team, "switch", "-q", "main")
        self.git(self.team, "reset", "-q", "--hard", self.base)
        self.assertIn("descend", self.cli("export", self.run_dir, status=1).stderr)
        self.withheld()
        self.git(self.team, "reset", "-q", "--hard", seed_sha)
        self.assertIn("No changes", self.cli("export", self.run_dir).stdout)

    def test_workflow_changes_and_potential_credentials_are_withheld(self):
        self.prepare()
        seed_sha = self.state()["seed_sha"]
        for name in (WORKFLOW, ".gitea/workflows/other.yml", ".env", "private.pem"):
            with self.subTest(path=name):
                (self.team / name).write_text("private-canary\n")
                self.save(self.team)
                result = self.cli("export", self.run_dir, "--json", status=1)
                self.assertEqual(json.loads(result.stdout)["checks"][0]["name"], "policy")
                self.assertNotIn("private-canary", result.stdout + result.stderr)
                self.withheld()
                self.git(self.team, "reset", "-q", "--hard", seed_sha)

    def test_changed_metadata_and_symlinked_files_fail_closed(self):
        self.prepare()
        before = self.snapshot()
        for name in ("prepare.json", "manifest.json"):
            path = self.run_dir / name
            original = path.read_bytes()
            path.write_text('{"connive_files": ["../../outside"]}')
            self.assertIn(name, self.cli("export", self.run_dir, status=1).stderr)
            self.withheld()
            path.write_bytes(original)
        history = self.run_dir / "events.jsonl"
        history.unlink()
        history.symlink_to(self.config)
        self.cli("export", self.run_dir, status=1)
        self.assertEqual(self.snapshot(), before)

    def test_plaintext_secret_in_patch_is_withheld_without_echoing_it(self):
        self.prepare()
        (self.team / "settings.ini").write_text("SERVICE_API_KEY=private-canary\n")
        self.save(self.team)
        result = self.cli("export", self.run_dir, "--json", status=1)
        self.assertIn("credentials", result.stdout)
        self.assertNotIn("private-canary", result.stdout + result.stderr)
        for name in ("manifest.json", "events.jsonl", "state.json"):
            self.assertNotIn("private-canary", (self.run_dir / name).read_text())
        self.withheld()

    def test_directory_lock_and_preexisting_artifacts_prevent_output_replacement(self):
        self.prepare()
        with locked(self.run_dir):
            self.assertIn("Another operation", self.cli("export", self.run_dir, status=1).stderr)
        self.assertEqual(self.state()["status"], "prepared")
        target = self.run_dir / "result.patch"
        target.symlink_to(self.config)
        before = self.snapshot()
        self.assertIn("overwrite", self.cli("export", self.run_dir, status=1).stderr)
        self.assertTrue(target.is_symlink())
        self.assertEqual(self.snapshot(), before)

    def test_failed_pack_keeps_the_frozen_commit_and_can_retry(self):
        self.prepare()
        self.fixture("optimize.py", self.team)
        frozen = self.save(self.team)
        # Fail only the binary diff. The real hook and its checkout still run.
        shim = self.root / "git"
        shim.write_text(
            '#!/bin/sh\nfor arg; do\n  if [ "$arg" = "--binary" ]; then\n'
            "    echo private-canary >&2\n    exit 1\n  fi\ndone\n"
            f'exec {shlex.quote(shutil.which("git"))} "$@"\n'
        )
        shim.chmod(0o755)
        result = self.cli(
            "export", self.run_dir, "--json", status=1, PATH=str(self.root) + os.pathsep + self.env["PATH"]
        )
        self.assertEqual(json.loads(result.stdout)["checks"][0]["name"], "pack")
        self.assertNotIn("private-canary", result.stdout + result.stderr)
        self.withheld()
        self.assertEqual(self.state()["team_head"], frozen)
        (self.team / "later").write_text("new commit\n")
        self.save(self.team)
        self.assertIn("moved", self.cli("export", self.run_dir, status=1).stderr)
        self.withheld()
        self.git(self.team, "reset", "-q", "--hard", frozen)
        self.assertIn("verified", self.cli("export", self.run_dir).stdout)
        self.assertEqual(self.state()["team_head"], frozen)

    def test_interruption_during_export_is_recoverable(self):
        self.prepare()
        before = self.snapshot()
        with (
            patch("connive.delivery.replay_patch", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            export_run(self.run_dir)
        self.withheld("interrupted")
        frozen = self.state()["team_head"]
        self.cli("export", self.run_dir)
        self.assertEqual(self.state()["team_head"], frozen)
        self.assertEqual(self.snapshot(), before)

    def test_interruption_publishing_the_patch_rolls_back_earlier_files(self):
        self.prepare()
        rename = Path.rename

        def interrupt(source, target):
            if target == self.run_dir / "result.patch":
                raise KeyboardInterrupt
            return rename(source, target)

        with patch.object(Path, "rename", interrupt), self.assertRaises(KeyboardInterrupt):
            export_run(self.run_dir)
        self.withheld("interrupted")
        self.cli("export", self.run_dir)
        self.assertEqual(self.state()["status"], "no_changes")

    def test_a_patch_that_does_not_reconstruct_the_tree_is_never_published(self):
        self.prepare()
        self.fixture("optimize.py", self.team)
        self.save(self.team)

        def corrupt(scratch, request):
            result = invoke_pack(scratch, request)
            (scratch / "result.patch").write_bytes(b"")
            return result

        with (
            patch("connive.delivery.invoke_pack", side_effect=corrupt),
            self.assertRaisesRegex(ConniveError, "Replayed tree"),
        ):
            export_run(self.run_dir)
        self.withheld()

    def test_source_filters_are_never_executed(self):
        trap = self.root / "filter-ran"
        (self.source / ".gitattributes").write_text("*.py filter=trap\n")
        self.git(self.source, "config", "filter.trap.clean", "touch " + shlex.quote(str(trap)))
        before = self.snapshot()
        self.prepare()
        manifest = json.loads((self.run_dir / "manifest.json").read_text())
        self.assertIsNone(manifest["working_tree_dirty"])
        self.assertFalse(trap.exists())
        self.assertEqual(before, self.snapshot())
