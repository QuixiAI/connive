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
from .evaluation.report import describe
from .evaluation.service import evaluate_run
from .evaluation.suite import DEFAULT_TIMEOUT, Options
from .evaluation.verdict import EXIT_CODES
from .preflight import Plan, plan_project
from .runner import simulate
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
    run = sub.add_parser(
        "run", help="Exercise two local workers, real Gitea and offline CI with a scripted model"
    )
    run.add_argument(
        "--simulate",
        type=Path,
        required=True,
        metavar="SCENARIO.json",
        help="Replace the planned model and harness with a local scripted edit and review",
    )
    for command in (plan, prep, run):
        command.add_argument("config", nargs="?", type=Path, default=Path("connive.yaml"))
    for command in (prep, run):
        command.add_argument("--run-dir", type=Path, required=True, help="New directory outside the source")
    export = sub.add_parser("export", help="Freeze committed main, export a local patch and verify replay")
    export.add_argument("run_dir", type=Path)
    evaluate = sub.add_parser("evaluate", help="Check an exported patch against a trusted baseline offline")
    evaluate.add_argument("run_dir", type=Path)
    run.add_argument(
        "--evaluate", action="store_true", help="Measure a baseline and independently score the replay"
    )
    for command in (run, evaluate):
        command.add_argument(
            "--suite",
            type=Path,
            help="External directory containing trusted check.py and optional benchmark.py",
        )
        command.add_argument(
            "--evaluation-timeout",
            type=int,
            metavar="SECONDS",
            help=f"Separate allowance for each measurement phase (default {DEFAULT_TIMEOUT})",
        )
    for command in (plan, prep, run, export, evaluate):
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


def show_progress(phase: str) -> None:
    message = {
        "evaluating": "Checking the export and replaying the patch independently",
        "baseline": "Measuring the pinned baseline in isolated containers",
        "candidate": "Checking and measuring the replay with the original trusted scripts",
        "services_starting": "Starting a private Gitea repository",
        "seeded": "Checking the pinned base and prepared repository",
        "clock_started": "Starting the scripted team",
        "pull_opened": "Worker 1 opened the proposal. Waiting for peer review",
        "merged": "Worker 2 merged the approved proposal. Checking the integrated commit",
        "main_frozen": "Recorded the integration. Removing the temporary services",
    }.get(phase)
    if message:
        print(message, file=sys.stderr, flush=True)


def show_result(result: dict) -> None:
    if "team" in result:
        pr = result["team"]["pull_request"]
        print(f"Scripted team · {result['run_dir']}")
        print(
            f"Internal PR #{pr['number']} opened by {pr['author']}, reviewed and merged by {pr['merged_by']}"
        )
        print("Team CI passed. Services removed. No inference.")
    if result["status"] == "prepared":
        print(f"Prepared {result['run_dir']}\nBase commit  {result['base_sha']}")
        print(f"Team checkout  {result['team_dir']}\nCommit changes on its main branch before export.")
        return
    print("No changes" if result["status"] == "no_changes" else "Local patch delivered")
    print(f"Team commit  {result['team_head']}\nDelivered    {result['delivered_head']}")
    print(f"Replay tree  {result['replay_tree']} (verified)")
    print(f"result.patch  {result['patch_bytes']} bytes\nFiles changed {len(result['changed_files'])}")
    print(f"SHA-256      {result['patch_sha256']}\nSee debrief.md for reproduction commands.")


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def evaluation_options(args: argparse.Namespace) -> Options:
    seconds = args.evaluation_timeout
    if seconds is not None and not 1 <= seconds <= 3600:
        raise ConniveError("configuration", "Use an evaluation timeout from 1 to 3600 seconds")
    return Options(args.suite, DEFAULT_TIMEOUT if seconds is None else seconds)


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
            progress = None if args.json else show_progress
            if args.command == "prepare":
                result = prepare(load_project(args.config), args.run_dir)
            elif args.command == "evaluate":
                result = evaluate_run(args.run_dir, evaluation_options(args), progress)
            elif args.command == "run":
                if not args.evaluate and (args.suite or args.evaluation_timeout is not None):
                    raise ConniveError("configuration", "Use --evaluate with --suite or --evaluation-timeout")
                result = simulate(
                    load_project(args.config),
                    args.simulate,
                    args.run_dir,
                    progress=progress,
                    evaluation=evaluation_options(args) if args.evaluate else None,
                )
            else:
                result = export_run(args.run_dir)
            assessment = result if args.command == "evaluate" else result.get("evaluation")
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                if args.command != "evaluate" and result["status"] != "failed":
                    show_result(result)
                if assessment:
                    print(describe(assessment))
                    print(f"Evidence     {args.run_dir / 'evaluation.json'}")
            if assessment:
                return EXIT_CODES[assessment["verdict"]]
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
