"""Connive's no-inference command line."""

import argparse
import json
import signal
import sys
from pathlib import Path

from . import __version__
from .config import DEFAULT_CONFIG, load_project
from .delivery import export_run
from .errors import ConniveError
from .preflight import Plan, plan_project
from .runs import prepare


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="connive", description="Plan a coding team and replay a local patch offline."
    )
    root.add_argument("--version", action="version", version=f"connive {__version__}")
    sub = root.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Create a starter connive.yaml in this directory")
    init.add_argument("path", nargs="?", type=Path, default=Path("connive.yaml"))
    plan = sub.add_parser("plan", help="Validate and render a project without launching workers")
    prep = sub.add_parser("prepare", help="Create an isolated local team checkout and run records")
    for command in (plan, prep):
        command.add_argument("config", nargs="?", type=Path, default=Path("connive.yaml"))
    prep.add_argument("--run-dir", type=Path, required=True, help="New directory outside the source")
    export = sub.add_parser("export", help="Freeze committed main, export a local patch and verify replay")
    export.add_argument("run_dir", type=Path)
    for command in (plan, prep, export):
        command.add_argument(
            "--json", action="store_true", help="Write one JSON document, including on failure"
        )
    return root


def initialize(path: Path) -> None:
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(DEFAULT_CONFIG)
    except FileExistsError:
        raise ConniveError("init", "Configuration already exists. No file was overwritten") from None
    print("Created project configuration. Review the goal and verification commands before planning.")


def show_plan(plan: Plan) -> None:
    p = plan.project
    print("Connive · Offline plan")
    print(f"Repository   {p.repository}\nBase commit  {plan.source.base_sha}\nGoal         {p.goal}")
    print(
        f"Team         {p.team.workers} workers, {p.team.coordination}, {p.team.harness} "
        f"{p.team.harness_version}, {p.team.model} ({p.team.reasoning_effort})"
    )
    print(
        f"Limits       {p.limits.duration}, {p.limits.max_model_tokens:,} model tokens, "
        f"USD {p.limits.budget_usd} requested"
    )
    print(f"Network      {p.network}\nDelivery     {p.delivery} only")
    for command in p.verification.tests:
        print(f"Test         {command}")
    if p.verification.benchmark:
        print(f"Benchmark    {p.verification.benchmark}")
        print(f"Target       {p.verification.metric} >= {p.verification.target_ratio}x baseline")
    print()
    for check in plan.checks:
        print(f"{check.status.upper():8} {check.detail}")
    print("\nPlanning only. No inference. Runtime limits are not enforced.")


def show_result(result: dict) -> None:
    if result["status"] == "prepared":
        print(f"Prepared {result['run_dir']}\nBase commit  {result['base_sha']}")
        print(f"Team checkout  {result['team_dir']}\nCommit changes on its main branch before export.")
        return
    print("No changes" if result["status"] == "no_changes" else "Local patch delivered")
    print(f"Team commit  {result['team_head']}\nDelivered    {result['delivered_head']}")
    print(f"Replay tree  {result['replay_tree']} (verified)")
    print(f"result.patch  {result['patch_bytes']} bytes, {len(result['changed_files'])} changed files")
    print(f"SHA-256      {result['patch_sha256']}\nSee debrief.md for reproduction commands.")


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        if args.command == "init":
            initialize(args.path)
        elif args.command == "plan":
            plan = plan_project(load_project(args.config))
            if args.json:
                print(json.dumps({"status": "planned", **plan.record()}, indent=2))
            else:
                show_plan(plan)
        else:
            result = (
                prepare(load_project(args.config), args.run_dir)
                if args.command == "prepare"
                else export_run(args.run_dir)
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                show_result(result)
        return 0
    except KeyboardInterrupt:
        error = ConniveError("interrupted", "Interrupted")
        code = 130
    except ConniveError as exc:
        error = exc
        code = 2 if exc.check in ("configuration", "init") else 1
    except (OSError, RuntimeError):
        error = ConniveError("filesystem", "Cannot access project files. Check paths, permissions and space")
        code = 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "status": "interrupted" if code == 130 else "failed",
                    "checks": [{"name": error.check, "status": "failed", "detail": str(error)}],
                }
            )
        )
    else:
        print(f"connive [{error.check}] {error}", file=sys.stderr)
    return code
