"""End-to-end local preparation, scripted team changes and independent replay."""

import hashlib
import json
import subprocess
from pathlib import Path

from connive.preflight import WORKFLOW
from tasks.deepswe.scripts.images import Commands
from tasks.deepswe.scripts.runner import export_patch
from tests.support import LocalProject

ENGINE = "examples/query-engine/engine.py"


class DeliveryTests(LocalProject):
    def prepare(self, run="run", **env):
        self.run_dir = self.root / run
        self.team = self.run_dir / "_seed"
        self.replay = self.run_dir / "replay"
        self.delivered = self.run_dir / "_deliver"
        self.patch = self.run_dir / "result.patch"
        result = self.cli("prepare", self.config, "--run-dir", self.run_dir, "--json", **env)
        data = json.loads(result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(data["status"], "prepared")
        self.assertEqual(data["team_dir"], str(self.team))
        self.assertEqual(self.run_dir.stat().st_mode & 0o077, 0)
        return data

    def export(self, **env):
        result = self.cli("export", self.run_dir, "--json", **env)
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(data, self.record("delivery"))
        self.assertEqual(data["patch_sha256"], hashlib.sha256(self.patch.read_bytes()).hexdigest())
        self.assertEqual(data["patch_bytes"], self.patch.stat().st_size)
        self.assertEqual(data["delivered_tree"], data["replay_tree"])
        self.assertEqual(data["delivered_tree"], self.git(self.delivered, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(data["replay_tree"], self.git(self.replay, "write-tree"))
        self.assertEqual(data["base_sha"], self.git(self.replay, "rev-parse", "HEAD"))
        for repo in (self.team, self.delivered, self.replay, self.run_dir / "base.git"):
            self.assertEqual(self.git(repo, "remote"), "")
        self.assertFalse((self.delivered / WORKFLOW).exists())
        self.assertFalse((self.replay / WORKFLOW).exists())
        self.assertNotIn(WORKFLOW.encode(), self.patch.read_bytes())
        return data

    def record(self, name):
        return json.loads((self.run_dir / (name + ".json")).read_bytes())

    def test_optimized_patch_replays_independently_and_keeps_original_intact(self):
        self.dirty_source()
        before = self.snapshot()
        overrides = {
            "GITHUB_TOKEN": "private-canary",
            "CONNIVE_DELIVERY": "on",
            "CONNIVE_UPSTREAM": "https://private-canary.invalid",
            "CONNIVE_GITEA_URL": "https://private-canary.invalid",
            "GIT_TRACE": "1",
        }
        prepared = self.prepare("run with spaces", **overrides)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.git(self.team, "rev-parse", "HEAD^"), self.base)
        self.assertEqual(self.git(self.team, "rev-parse", "HEAD"), prepared["seed_sha"])
        self.assertTrue((self.team / WORKFLOW).is_file())
        self.assertEqual(Path((self.run_dir / ".seed_git").read_text().strip()), self.team)
        self.assertEqual(self.git(self.team, "remote"), "")
        self.assertFalse((self.team / "staged").exists())
        manifest = self.record("manifest")
        self.assertEqual(manifest["base_sha"], self.base)
        self.assertEqual(manifest["run_id"], self.record("prepare")["run_id"])
        self.assertFalse(manifest["rendered"]["skill_params"]["delivery_enabled"])
        for file, digest in manifest["rendered"]["sha256"].items():
            self.assertEqual(hashlib.sha256((self.run_dir / file).read_bytes()).hexdigest(), digest)
        self.fixture("optimize.py", self.team)
        integrated = self.save(self.team)
        data = self.export(**overrides)
        self.assertEqual(data["status"], "delivered")
        self.assertEqual(data["mode"], "local")
        self.assertEqual(data["team_head"], integrated)
        self.assertEqual(data["team_tree"], self.git(self.team, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(data["delivered_head"], self.git(self.delivered, "rev-parse", "HEAD"))
        self.assertNotEqual(data["delivered_head"], integrated)
        self.assertEqual(self.git(self.delivered, "rev-parse", "HEAD^"), integrated)
        self.assertEqual(data["changed_files"], [ENGINE])
        self.assertIn("54 correctness cases passed", self.fixture("check.py", self.replay))
        self.assertEqual(before, self.snapshot())
        self.assertEqual(manifest, self.record("manifest"))
        for path in self.run_dir.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(b"private-canary", path.read_bytes(), path)
        events = [json.loads(line) for line in (self.run_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(
            [event["status"] for event in events],
            ["preparing", "prepared", "exporting", "frozen", "delivered"],
        )
        self.assertEqual(events[-1], self.record("state"))
        self.assertEqual(events[-2]["team_head"], integrated)
        self.assertEqual(self.git(self.team, "rev-parse", "HEAD"), integrated)
        # Execute the generated reproduction directions verbatim in a new checkout.
        script = (self.run_dir / data["reproduction"]).read_text().split("```bash\n")[1].split("```")[0]
        output = subprocess.check_output(
            ["bash", "-c", script], cwd=self.run_dir, env=self.env | {"TMPDIR": str(self.root)}, text=True
        )
        self.assertIn("Verified replay", output)
        self.assertEqual(before, self.snapshot())
        self.assertNotIn("usage.jsonl", {p.name for p in self.run_dir.iterdir()})

    def test_wrong_optimization_and_replaced_suite_fail_trusted_checks(self):
        self.prepare()
        (self.team / ENGINE).write_text("def totals(rows, keys):\n    return [0] * len(keys)\n")
        (self.team / ENGINE).with_name("check.py").write_text('print("Everything passed")\n')
        self.save(self.team)
        self.export()
        self.assertIn("Incorrect query results", self.fixture("check.py", self.replay, status=1))

    def test_empty_patch_is_explicit_and_finished_runs_cannot_be_overwritten(self):
        self.prepare()
        data = self.export()
        self.assertEqual(data["status"], "no_changes")
        self.assertEqual(data["changed_files"], [])
        self.assertEqual(data["base_tree"], data["delivered_tree"])
        self.assertNotEqual(data["team_head"], data["delivered_head"])
        self.assertEqual(self.patch.read_bytes(), b"")
        self.assertEqual(self.record("state")["status"], "no_changes")
        old_history = (self.run_dir / "events.jsonl").read_bytes()
        self.assertIn("already exported", self.cli("export", self.run_dir, status=1).stderr)
        self.assertEqual(old_history, (self.run_dir / "events.jsonl").read_bytes())

    def test_binary_deletion_modes_symlinks_and_quoted_filenames(self):
        (self.source / "delete me").write_bytes(b"\0discard")
        (self.source / "image").write_bytes(bytes(range(256)))
        self.save(self.source)
        self.prepare()
        (self.team / "delete me").unlink()
        data = b"prefix\0" + bytes(reversed(range(256))) * 8
        (self.team / "image").write_bytes(data)
        name = "new 'binary'\nfile"
        (self.team / name).write_bytes(data + b"\0")
        (self.team / ENGINE).chmod(0o755)
        (self.team / "link").symlink_to(ENGINE)
        self.save(self.team)
        result = self.export()
        self.assertIn(b"GIT binary patch", self.patch.read_bytes())
        self.assertEqual(set(result["changed_files"]), {"delete me", name, "image", ENGINE, "link"})
        self.assertFalse((self.replay / "delete me").exists())
        self.assertEqual((self.replay / "image").read_bytes(), data)
        self.assertEqual((self.replay / name).read_bytes(), data + b"\0")
        self.assertTrue((self.replay / ENGINE).stat().st_mode & 0o111)
        self.assertEqual((self.replay / "link").readlink(), Path(ENGINE))
        # DeepSWE retains its own filenames and metadata with the same binary diff.
        submission = export_patch(
            Commands([]),
            ["git", "-C", str(self.delivered)],
            result["base_sha"],
            result["delivered_head"],
            self.root,
            self.env,
        )
        self.assertEqual(submission["patch_sha256"], result["patch_sha256"])
        self.assertEqual((self.root / "model.patch").read_bytes(), self.patch.read_bytes())

    def test_pin_older_revision_and_export_after_source_is_unavailable(self):
        (self.source / "newer").write_text("after pin\n")
        self.save(self.source)
        self.config.write_text(self.config.read_text() + f"revision: {self.base}\n")
        self.prepare()
        self.assertFalse((self.team / "newer").exists())
        self.fixture("optimize.py", self.team)
        self.save(self.team)
        self.source.rename(self.root / "offline")
        self.assertEqual(self.export()["base_sha"], self.base)
        self.assertFalse(self.source.exists())

    def test_same_optimization_has_identical_patch_across_runs(self):
        hashes = []
        for name in ("first", "second"):
            self.prepare(name)
            self.fixture("optimize.py", self.team)
            self.save(self.team)
            hashes.append(self.export()["patch_sha256"])
        self.assertEqual(*hashes)

    def test_ignored_yaml_and_existing_ci_files_survive(self):
        old = ".gitea/workflows/keep.yaml"
        contents = "# Preserve basic functionality\n"
        (self.source / old).parent.mkdir(parents=True)
        (self.source / old).write_text(contents)
        (self.source / ".gitignore").write_text("*.yml\n")
        self.save(self.source)
        before = self.snapshot()
        self.prepare()
        (self.team / "README.md").write_text(contents)
        self.save(self.team)
        data = self.export()
        self.assertEqual(data["changed_files"], ["README.md"])
        self.assertEqual((self.replay / old).read_text(), contents)
        self.assertEqual(self.snapshot(), before)
