"""Connive project CLI. Model calls require an explicit live launch."""

import argparse
import json
import signal
import sys
from pathlib import Path
from typing import Never

from . import __version__
from .config import DEFAULT_CONFIG, contains_credential, load_project
from .delivery import export_run
from .errors import ConniveError
from .evaluation.report import describe
from .evaluation.service import evaluate_run
from .evaluation.suite import DEFAULT_TIMEOUT, Options
from .evaluation.verdict import EXIT_CODES
from .orchestration.images import build
from .orchestration.provider import Live
from .preflight import Plan, plan_project
from .reporting.paths import locate
from .reporting.presentation import render, replay_result
from .reporting.reproduce import reproduce
from .reporting.summary import inspect_run
from .runner import control, live, resume_team, simulate
from .runs import prepare


def _json_error(error: ConniveError, *, interrupted: bool = False) -> None:
    print(
        json.dumps(
            {
                "status": "interrupted" if interrupted else "failed",
                "checks": [{"name": error.check, "status": "failed", "detail": str(error)}],
            }
        )
    )


def parser(*, json_errors: bool = False) -> argparse.ArgumentParser:
    class CommandParser(argparse.ArgumentParser):
        def error(self, message: str) -> Never:
            # argparse diagnostics may echo arbitrary input, including pasted keys.
            hint = f"Invalid arguments. See {self.prog} --help"
            if json_errors:
                _json_error(ConniveError("configuration", hint))
                self.exit(2)
            super().error(hint if contains_credential(message) else message)

    root = CommandParser(
        prog="connive",
        description="Plan, run, inspect and reproduce an isolated engineering job.",
    )
    root.add_argument("--version", action="version", version=f"connive {__version__}")
    sub = root.add_subparsers(dest="command", required=True)
    sub.add_parser("build", help="Fetch and build live project images without starting a team")
    init = sub.add_parser("init", help="Create a starter connive.yaml in this directory")
    init.add_argument("path", nargs="?", type=Path, default=Path("connive.yaml"))
    plan = sub.add_parser("plan", help="Validate and render a project without launching workers")
    plan.add_argument(
        "--live",
        type=Path,
        metavar="PROFILE.json",
        help="Validate provider settings without contacting the endpoint",
    )
    prep = sub.add_parser("prepare", help="Create an isolated local team checkout and run records")
    run = sub.add_parser(
        "run", help="Exercise two local workers, real Gitea and offline CI with a live or scripted model"
    )
    launch = run.add_mutually_exclusive_group(required=True)
    launch.add_argument(
        "--live",
        type=Path,
        metavar="PROFILE.json",
        help="Use two model-backed workers and independent evaluation",
    )
    launch.add_argument(
        "--simulate",
        type=Path,
        metavar="SCENARIO.json",
        help="Replace the planned model and harness with a local scripted edit and review",
    )
    run.add_argument(
        "--simulate-usage",
        type=Path,
        metavar="USAGE.json",
        help="Test the shared limits using explicit simulated prices, bounds and usage",
    )
    pause = sub.add_parser("pause", help="Request a recoverable pause. The original deadline stays in force")
    stop = sub.add_parser("stop", help="Stop an unfinished team permanently and remove its services")
    resume = sub.add_parser("resume", help="Recover a paused, interrupted or abandoned team")
    for command in (pause, stop, resume):
        command.add_argument("run_dir", type=Path)
    for command in (run, resume):
        command.add_argument(
            "--allow-remote",
            action="store_true",
            help="Permit sending the selected source and mission to the configured HTTPS provider",
        )
    resume.add_argument("--suite", type=Path, help="The original external evaluation suite, if used")
    for command in (plan, prep, run):
        command.add_argument("config", nargs="?", type=Path, default=Path("connive.yaml"))
    for command in (prep, run):
        command.add_argument("--run-dir", type=Path, required=True, help="New directory outside the source")
    export = sub.add_parser("export", help="Freeze committed main, export a local patch and verify replay")
    export.add_argument("run_dir", type=Path)
    evaluate = sub.add_parser("evaluate", help="Check an exported patch against a trusted baseline offline")
    evaluate.add_argument("run_dir", type=Path)
    status = sub.add_parser("status", help="Inspect a running or finished job without changing it")
    debrief = sub.add_parser("debrief", help="Explain the outcome, evidence, costs and reproduction steps")
    replay = sub.add_parser(
        "reproduce", help="Apply a local patch to a fresh pinned base and compare Git trees"
    )
    for command in (status, debrief, replay):
        command.add_argument("reference", metavar="RUN", help="Run directory or full 32-character run ID")
        command.add_argument(
            "--runs-dir", type=Path, help="Parent of run directories for ID lookup (default ./runs)"
        )
    replay.add_argument("--checkout", type=Path, help="Keep the verified replay in this new directory")
    output = debrief.add_mutually_exclusive_group()
    output.add_argument("--markdown", action="store_true", help="Print a Markdown report to standard output")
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
    for target in (plan, prep, run, export, evaluate, pause, stop, resume, status, replay, output):
        target.add_argument(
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


def show_plan(plan: Plan, provider: Live | None = None) -> None:
    p = plan.project
    print("Connive · Offline plan")
    print(f"Repository   {p.repository}\nBase commit  {plan.source.base_sha}\nGoal         {p.goal}")
    if provider:
        print(f"Team         2 workers, peer, Chat Completions, {provider.model}")
        print(f"Controller   {provider.endpoint}")
        print(f"Source file  {provider.file}")
        print(
            f"Per request  {provider.bounds.tokens:,} tokens, USD {provider.plan()['usd_per_reservation']} reserved"
        )
    else:
        print(
            f"Team         {p.team.workers} workers, {p.team.coordination}, {p.team.harness} "
            f"{p.team.harness_version}, {p.team.model} ({p.team.reasoning_effort})"
        )
    print(
        f"Limits       {p.limits.duration}, {p.limits.max_model_tokens:,} model tokens, "
        f"USD {p.limits.budget_usd} requested"
    )
    network = f"{p.network} workers" if provider else p.network
    print(f"Network      {network}\nDelivery     {p.delivery} only")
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
        "baseline_reused": "Checking the saved baseline against the original evaluation policy",
        "candidate": "Checking and measuring the replay with the original trusted scripts",
        "services_starting": "Starting a private Gitea repository",
        "seeded": "Checking the pinned base and prepared repository",
        "clock_started": "Starting the team",
        "collaboration_starting": "Starting private MySQL, Mattermost and board services",
        "collaboration_ready": "Worker chat and shared board are ready",
        "pull_opened": "Worker 1 opened the proposal. Waiting for peer review",
        "pull_restored": "Restored the original proposal. Checking peer review again",
        "merged": "Worker 2 merged the approved proposal. Checking the integrated commit",
        "main_frozen": "Recorded the integration. Removing the temporary services",
        "clock_resumed": "Continuing under the original deadline",
        "decision_replayed": "Reusing a recorded decision without a new request",
    }.get(phase)
    if message:
        print(message, file=sys.stderr, flush=True)


def show_usage(usage: dict) -> None:
    data = usage["accounting"]
    if data["mode"] == "live":
        print(
            f"Model usage   {data['used_tokens']:,} tokens, USD {data['estimated_usd']} estimated, USD {data['reserved_usd']} held"
        )
        return
    if data["mode"] == "simulated":
        print(
            f"Simulated    {data['used_tokens']:,}/{data['token_limit']:,} tokens, "
            f"USD {data['accounted_usd']} accounted, {data['reserved_usd']} held, "
            f"{data['budget_usd']} cap"
        )
    print("Actual model usage   0 tokens, USD 0")


def show_result(result: dict) -> None:
    if "run_id" in result:
        print(f"Run ID       {result['run_id']}")
    if result["status"] in {"pause_requested", "stop_requested", "paused", "budget_exhausted", "stopped"}:
        print(f"Team · {result['status']} · {result['run_dir']}")
        if "detail" in result:
            print(result["detail"])
        if "usage" in result:
            show_usage(result["usage"])
        print("Use connive status with this run directory to inspect the latest state.")
        return
    if "team" in result:
        pr = result["team"]["pull_request"]
        print(f"{result['team']['mode'].title()} team · {result['run_dir']}")
        print(
            f"Internal PR #{pr['number']} opened by {pr['author']}, reviewed and merged by {pr['merged_by']}"
        )
        print(
            "Team CI passed. Services removed."
            + (" No inference." if result["team"]["mode"] == "scripted" else "")
        )
        show_usage(result["team"]["usage"])
    if result["status"] == "prepared":
        print(f"Prepared {result['run_dir']}\nBase commit  {result['base_sha']}")
        print(f"Team checkout  {result['team_dir']}\nCommit changes on its main branch before export.")
        return
    print("No changes" if result["status"] == "no_changes" else "Local patch delivered")
    print(f"Team commit  {result['team_head']}\nDelivered    {result['delivered_head']}")
    print(f"Replay tree  {result['replay_tree']} (verified)")
    print(f"result.patch  {result['patch_bytes']} bytes\nFiles changed {len(result['changed_files'])}")
    print(f"SHA-256      {result['patch_sha256']}\nRun connive debrief . from the run directory for details.")


def _interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def evaluation_options(args: argparse.Namespace) -> Options:
    seconds = args.evaluation_timeout
    if seconds is not None and not 1 <= seconds <= 3600:
        raise ConniveError("configuration", "Use an evaluation timeout from 1 to 3600 seconds")
    return Options(args.suite, DEFAULT_TIMEOUT if seconds is None else seconds)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = parser(json_errors="--json" in argv).parse_args(argv)
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        if args.command == "build":
            for name, image in build().items():
                print(name, image["id"])
        elif args.command == "init":
            initialize(args.path)
        elif args.command in ("status", "debrief", "reproduce"):
            root = locate(args.reference, args.runs_dir)
            if args.command == "reproduce":
                result = reproduce(root, args.checkout)
                print(json.dumps(result, indent=2) if args.json else replay_result(result))
            else:
                report = inspect_run(root, detailed=args.command == "debrief")
                print(
                    json.dumps(report, indent=2)
                    if args.json
                    else render(report, markdown=getattr(args, "markdown", False))
                )
                return 1 if report["evidence_errors"] else 0
        elif args.command == "plan":
            project = load_project(args.config)
            provider = Live.load(args.live, project) if args.live else None
            plan = plan_project(provider.resolve(project) if provider else project, provider=provider)
            if args.json:
                data = {"status": "planned", **plan.record()}
                if provider:
                    data["live"] = provider.plan()
                print(json.dumps(data, indent=2))
            else:
                show_plan(plan, provider)
        else:
            progress = None if args.json else show_progress
            if args.command == "prepare":
                result = prepare(load_project(args.config), args.run_dir)
            elif args.command in ("pause", "stop"):
                result = control(args.run_dir, args.command)
            elif args.command == "resume":
                result = resume_team(
                    args.run_dir, suite=args.suite, progress=progress, allow_remote=args.allow_remote
                )
            elif args.command == "evaluate":
                result = evaluate_run(args.run_dir, evaluation_options(args), progress)
            elif args.command == "run" and args.live:
                if args.simulate_usage:
                    raise ConniveError("configuration", "Live inference cannot use simulated usage")
                result = live(
                    load_project(args.config),
                    args.live,
                    args.run_dir,
                    progress=progress,
                    evaluation=evaluation_options(args),
                    allow_remote=args.allow_remote,
                )
            elif args.command == "run":
                if args.allow_remote:
                    raise ConniveError("configuration", "--allow-remote requires a live provider")
                if not args.evaluate and (args.suite or args.evaluation_timeout is not None):
                    raise ConniveError("configuration", "Use --evaluate with --suite or --evaluation-timeout")
                result = simulate(
                    load_project(args.config),
                    args.simulate,
                    args.run_dir,
                    progress=progress,
                    evaluation=evaluation_options(args) if args.evaluate else None,
                    usage=args.simulate_usage,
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
            if args.command in ("run", "resume"):
                return {"budget_exhausted": 7, "paused": 8, "stopped": 9}.get(result["status"], 0)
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
        _json_error(error, interrupted=code == 130)
    else:
        print(f"connive [{error.check}] {error}", file=sys.stderr)
    return code
