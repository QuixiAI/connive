"""Connive's no-inference command line."""

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import DEFAULT_CONFIG, load_project
from .errors import ConniveError
from .preflight import Plan, plan_project


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="connive", description="Plan a coding team offline.")
    root.add_argument("--version", action="version", version=f"connive {__version__}")
    sub = root.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Create a starter connive.yaml in this directory")
    init.add_argument("path", nargs="?", type=Path, default=Path("connive.yaml"))
    plan = sub.add_parser("plan", help="Validate and render a project without launching workers")
    plan.add_argument("config", nargs="?", type=Path, default=Path("connive.yaml"))
    plan.add_argument("--json", action="store_true", help="Write one JSON document, including on failure")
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


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            initialize(args.path)
        elif args.command == "plan":
            plan = plan_project(load_project(args.config))
            if args.json:
                print(json.dumps({"status": "planned", **plan.record()}, indent=2))
            else:
                show_plan(plan)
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
    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "status": "failed",
                    "checks": [{"name": error.check, "status": "failed", "detail": str(error)}],
                }
            )
        )
    else:
        print(f"connive [{error.check}] {error}", file=sys.stderr)
    return code
