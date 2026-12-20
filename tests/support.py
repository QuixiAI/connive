"""Run the real CLI outside the checkout with throwaway Git repositories."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from connive.runs import locked

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/query-engine"


class LocalProject(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source tree"
        self.source.mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.org",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.org",
            "GIT_ALLOW_PROTOCOL": "file",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.git(self.source, "init", "-q", "-b", "development")
        shutil.copytree(
            EXAMPLE, self.source / "examples/query-engine", ignore=shutil.ignore_patterns("__pycache__")
        )
        self.config = self.source / "examples/query-engine/connive.yaml"
        self.base = self.save(self.source)

    def git(self, repo, *args):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=self.env).decode().strip()

    def save(self, repo):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-qm", "Fixture change")
        return self.git(repo, "rev-parse", "HEAD")

    def cli(self, *args, cwd=None, status=0, timeout=60, **env):
        result = subprocess.run(
            ["connive", *map(str, args)],
            cwd=cwd or self.root,
            env=self.env | env,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        return result

    def fixture(self, name, *args, status=0):
        result = subprocess.run(
            [sys.executable, "-B", str(EXAMPLE / name), *map(str, args)],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        return result.stderr if status else result.stdout

    def dirty_source(self):
        self.git(self.source, "remote", "add", "origin", "https://name:private-canary@example.invalid/repo")
        (self.source / "staged").write_text("index\n")
        self.git(self.source, "add", "staged")
        (self.source / "staged").write_text("workspace\n")
        (self.source / "untracked").write_text("private-canary\n")

    def snapshot(self):
        return {
            path.relative_to(self.source): path.read_bytes()
            for path in self.source.rglob("*")
            if path.is_file() and not path.is_symlink()
        }


class EvaluationProject(LocalProject):
    """Create a real, replayed local delivery for a later evaluation."""

    def wait_for_run_lock(self):
        # A surviving Compose up/down retains the lease until it exits.
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            with locked(self.run_dir, busy_ok=True) as owner:
                if owner:
                    return
            time.sleep(0.1)
        self.fail("Compose never released the run lock")

    def setUp(self):
        super().setUp()
        self.run_dir = self.root / "evaluation run"
        self.team = self.run_dir / "_seed"
        self.engine = self.team / "examples/query-engine/engine.py"
        self.suite = self.root / "private suite"
        self.suite.mkdir()

    def prepare(self):
        self.cli("prepare", self.config, "--run-dir", self.run_dir)

    def export(self):
        self.save(self.team)
        self.cli("export", self.run_dir)

    def optimized(self):
        self.prepare()
        self.fixture("optimize.py", self.team)
        self.export()

    def record(self, name):
        return json.loads((self.run_dir / (name + ".json")).read_bytes())

    def history(self):
        return [json.loads(line) for line in (self.run_dir / "events.jsonl").read_text().splitlines()]
