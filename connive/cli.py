"""Connive project CLI. Model calls require an explicit live launch."""

import argparse
import json
import shlex
import signal
import sys
from pathlib import Path
from typing import Never

from . import __version__
from .adapters import run_registered_adapter
from .config import DEFAULT_CONFIG, contains_credential, load_project
from .delivery import export_run
from .errors import ConniveError
from .evaluation.report import describe
from .evaluation.service import evaluate_run
from .evaluation.suite import DEFAULT_TIMEOUT, Options
from .evaluation.verdict import EXIT_CODES
from .harnesses import (
    EXECUTION_MODES,
    PRESETS,
    PROTOCOL_KINDS,
    build_ori_wrapper,
    check_registered,
    custom_spec,
    discover_installed,
    format_agents_table,
    format_link_report,
    link_harness,
    list_harnesses,
    preset_spec,
    registry_path,
    run_wizard,
    unlink_harness,
)
from .harnesses.wizard import _prompt_custom_harness, is_interactive_tty, make_confirm
from .mcp_bridge import serve_stdio
from .orchestration.images import build
from .orchestration.provider import Live
from .orchestration.swarm import SwarmOptions
from .preflight import Plan, plan_project
from .reporting.paths import locate
from .reporting.presentation import render, replay_result
from .reporting.reproduce import reproduce
from .reporting.summary import inspect_run
from .runner import control, extend, live, rescue, resume_team, set_policy, simulate, steer, swarm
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
    mcp_bridge = sub.add_parser("mcp-bridge", help=argparse.SUPPRESS)
    mcp_bridge.add_argument("--session-file", type=Path)
    acp_adapter = sub.add_parser("acp-adapter", help=argparse.SUPPRESS)
    acp_adapter.add_argument("harness_name")
    acp_adapter.add_argument("--cwd", type=Path, default=Path("."))
    acp_adapter.add_argument("--registry", type=Path)
    acp_adapter.add_argument("--session-file", type=Path)
    acp_adapter.add_argument("--model")
    acp_adapter.add_argument("--reasoning-effort")
    acp_adapter.add_argument("--system-prompt-file", type=Path)
    acp_adapter.add_argument("--session-dir", type=Path)
    agents = sub.add_parser(
        "agents",
        help="Register, verify and manage agent harnesses (interactive wizard by default)",
    )
    agents.add_argument("--registry", type=Path, help="Override agent harness registry path")
    agents.add_argument("--json", action="store_true", help="Write one JSON document, including on failure")
    agents_sub = agents.add_subparsers(dest="agents_command")
    agents_wizard = agents_sub.add_parser("wizard", help="Launch the interactive agent harness setup wizard")
    agents_wizard.add_argument("--install", action="store_true", help="Install missing harness binaries automatically")
    agents_wizard.add_argument("--skip-probe", action="store_true", help="Skip live protocol handshake probes")
    agents_add = agents_sub.add_parser("add", help="Register a preset or custom agent harness")
    agents_add.add_argument("name", nargs="?", help="Preset name (agy, claude, codex, omp, ori, opencode, ...) or custom name")
    agents_add.add_argument("--as", dest="alias", help="Register under a custom alias name")
    agents_add.add_argument("--binary", help="Override executable name or path")
    agents_add.add_argument("--subharness", help="For ori: wrap a coding agent through OpenRouter (e.g. claude, codex, agy)")
    agents_add.add_argument("--model", help="Optional default model identifier for this harness")
    agents_add.add_argument("--protocol", choices=PROTOCOL_KINDS, default="acp", help="Protocol adapter for custom harnesses")
    agents_add.add_argument("--execution", choices=EXECUTION_MODES, default="host", help="Execution mode (host or container)")
    agents_add.add_argument(
        "--command",
        dest="launch_command",
        help="Launch command for a custom agent harness",
    )
    agents_add.add_argument("--install-cmd", help="Shell command to install the harness if missing")
    agents_add.add_argument("--auth-check", help="Command to check authentication status")
    agents_add.add_argument("--login-cmd", help="Interactive login command")
    agents_add.add_argument("--mcp-config", help="JSON or TOML MCP config path for additive MCP install")
    agents_add.add_argument("--skills-dir", action="append", help="Skill installation directory (repeatable)")
    agents_add.add_argument("--image", help="Container image for execution=container")
    agents_add.add_argument("--install", action="store_true", help="Automatically install the harness if missing")
    agents_add.add_argument("--non-interactive", action="store_true", help="Never prompt for installs or login")
    agents_add.add_argument("--skip-probe", action="store_true", help="Skip live protocol handshake probe")
    agents_add.add_argument("--skip-mcp", action="store_true", help="Skip automatic connive-swarm MCP installation")
    agents_add.add_argument("--skip-skill", action="store_true", help="Skip automatic connive-swarm skill installation")
    agents_list = agents_sub.add_parser("list", help="List registered agent harnesses and local discovery")
    agents_check = agents_sub.add_parser("check", help="Check (or repair with --fix) registered agent harnesses")
    agents_check.add_argument("name", nargs="?", help="Check only this registered harness")
    agents_check.add_argument("--fix", action="store_true", help="Auto-install missing MCP/skill or prompt login")
    agents_check.add_argument("--install", action="store_true", help="With --fix, also install missing harness binaries")
    agents_check.add_argument("--skip-probe", action="store_true", help="Skip live protocol handshake probes")
    agents_check.add_argument("--non-interactive", action="store_true", help="Never prompt interactively")
    agents_remove = agents_sub.add_parser("remove", help="Remove a registered agent harness")
    agents_remove.add_argument("name", help="Registered harness name to remove")
    agents_remove.add_argument("--uninstall-mcp", action="store_true", help="Also remove connive-swarm MCP from the harness")
    agents_remove.add_argument("--uninstall-skill", action="store_true", help="Also remove connive-swarm skill files")
    for subcmd in (agents_wizard, agents_add, agents_list, agents_check, agents_remove):
        subcmd.add_argument("--registry", type=Path, help="Override agent harness registry path")
        subcmd.add_argument("--json", action="store_true", help="Write one JSON document, including on failure")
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
    launch.add_argument(
        "--swarm",
        action="store_true",
        help="Launch a heterogeneous multi-agent swarm using registered host/container harnesses",
    )
    run.add_argument(
        "--local-bus",
        action="store_true",
        help="With --swarm, run the loopback Board/Gitea/Chat bus in-process (no Docker required for host agents)",
    )
    run.add_argument(
        "--registry",
        type=Path,
        help="With --swarm, override the registered agent harnesses file",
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
    steer_cmd = sub.add_parser("steer", help="Send a live operator directive to an active swarm or worker")
    steer_cmd.add_argument("run_dir", type=Path)
    steer_cmd.add_argument("message", help="Directive text to deliver to targeted agents")
    steer_cmd.add_argument("--to", default="all", help="Target recipient: all, lead, or a specific slot name")
    steer_cmd.add_argument("--sender", default="human", help="Operator handle shown to the agents")
    extend_cmd = sub.add_parser("extend", help="Extend an active run's deadline, token cap, or USD budget")
    extend_cmd.add_argument("run_dir", type=Path)
    extend_cmd.add_argument("--duration", help="Add duration (+2h, +30m, 600s) or switch to 'unbounded'")
    extend_cmd.add_argument("--tokens", help="Add (+500000) or set (2000000) max_model_tokens")
    extend_cmd.add_argument("--budget-usd", dest="budget_usd", help="Add (+10) or set (50) USD budget cap")
    extend_cmd.add_argument("--proxy-url", dest="proxy_url", help="Optional model proxy URL to update limits live")
    policy_cmd = sub.add_parser("policy", help="Toggle auto-replace or retirement policy on an active run")
    policy_cmd.add_argument("run_dir", type=Path)
    policy_cmd.add_argument("--auto-replace", choices=("on", "off"), help="Toggle auto-replacement of retired workers")
    policy_cmd.add_argument("--allow-retire", choices=("on", "off"), help="Toggle whether workers may self-retire")
    rescue_cmd = sub.add_parser("rescue", help="Rewind and reload a stuck worker under the same agent ID")
    rescue_cmd.add_argument("run_dir", type=Path)
    rescue_cmd.add_argument("slot", help="Worker slot name to rescue")
    rescue_cmd.add_argument("--reason", default="operator rescue", help="Reason recorded in trajectory snapshot")
    rescue_cmd.add_argument("--instruction", help="Optional recovery instruction sent after reload")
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
    for target in (
        plan, prep, run, export, evaluate, pause, stop, resume,
        steer_cmd, extend_cmd, policy_cmd, rescue_cmd,
        status, replay, output,
    ):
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
    if is_interactive_tty() and not list_harnesses():
        confirm = make_confirm()
        if confirm("No agent harnesses are registered yet. Launch the `connive agents` setup wizard now?", True):
            run_wizard()


def _parse_argv_flag(raw: str | None, label: str) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        parts = tuple(shlex.split(raw))
    except ValueError as exc:
        raise ConniveError("configuration", f"Invalid {label} command: {exc}") from None
    if not parts:
        raise ConniveError("configuration", f"{label} must not be empty")
    return parts


def _run_agents_command(args: argparse.Namespace) -> int:
    reg = getattr(args, "registry", None)
    as_json = bool(getattr(args, "json", False))
    action = getattr(args, "agents_command", None)
    tty = is_interactive_tty()

    if action is None:
        if tty and not as_json:
            reports = run_wizard(reg_path=reg)
            return 0 if all(r.ok for r in reports) else 1
        action = "list"

    if action == "wizard":
        if not tty:
            raise ConniveError("configuration", "Interactive wizard requires a terminal (use `connive agents add` in scripts)")
        reports = run_wizard(reg_path=reg, auto_install=args.install, run_probe=not args.skip_probe)
        if as_json:
            print(json.dumps({"status": "ok" if all(r.ok for r in reports) else "failed", "reports": [r.to_dict() for r in reports]}, indent=2))
        return 0 if all(r.ok for r in reports) else 1

    if action == "list":
        entries = list_harnesses(reg)
        discovered = discover_installed({spec.name for spec in entries})
        if as_json:
            print(
                json.dumps(
                    {
                        "registry": str(registry_path(reg)),
                        "agents": [spec.to_dict() for spec in entries],
                        "discovered": [
                            {
                                "preset": d.preset,
                                "display_name": d.display_name,
                                "binary": d.binary,
                                "installed": d.installed,
                                "registered": d.registered,
                                "path": d.resolved_path,
                                "install_command": d.install_command,
                            }
                            for d in discovered
                        ],
                    },
                    indent=2,
                )
            )
        else:
            print(format_agents_table(entries))
            unlinked = [d for d in discovered if d.installed and not d.registered]
            if unlinked:
                names = ", ".join(d.preset for d in unlinked)
                print(f"\nDetected on PATH but not yet registered: {names}")
                print("Run `connive agents` to launch the setup wizard and add them.")
        return 0

    if action == "add":
        interactive = tty and not args.non_interactive and not as_json
        if not args.name:
            if not interactive:
                raise ConniveError("configuration", "Specify a harness name or run `connive agents` interactively")
            reports = run_wizard(reg_path=reg, auto_install=args.install, run_probe=not args.skip_probe)
            return 0 if all(r.ok for r in reports) else 1

        if args.name.lower() == "ori" and args.subharness:
            spec = build_ori_wrapper(
                args.subharness,
                alias=args.alias,
                ori_binary=args.binary or "ori",
                model=args.model,
            )
        elif args.name.lower() in PRESETS and not args.launch_command:
            spec = preset_spec(args.name, alias=args.alias, binary=args.binary)
            if any((args.model, args.install_cmd, args.auth_check, args.login_cmd, args.mcp_config, args.skills_dir)):
                from dataclasses import replace

                updates: dict[str, object] = {}
                if args.model:
                    updates["default_model"] = args.model
                if args.install_cmd:
                    updates["install_command"] = args.install_cmd
                if args.auth_check:
                    updates["auth_check"] = _parse_argv_flag(args.auth_check, "--auth-check")
                if args.login_cmd:
                    updates["login_command"] = _parse_argv_flag(args.login_cmd, "--login-cmd")
                if args.skills_dir:
                    updates["skills_dirs"] = tuple(args.skills_dir)
                if args.mcp_config:
                    from .harnesses.schema import McpInstallSpec

                    strat = "toml" if args.mcp_config.lower().endswith(".toml") else "json"
                    updates["mcp"] = McpInstallSpec(strategy=strat, config_path=args.mcp_config)
                spec = replace(spec, **updates).validate()
        else:
            if args.launch_command:
                spec = custom_spec(
                    args.alias or args.name,
                    command=_parse_argv_flag(args.launch_command, "--command"),
                    protocol=args.protocol,
                    execution=args.execution,
                    binary=args.binary,
                    install_command=args.install_cmd,
                    auth_check=_parse_argv_flag(args.auth_check, "--auth-check"),
                    login_command=_parse_argv_flag(args.login_cmd, "--login-cmd"),
                    mcp_config=args.mcp_config,
                    skills_dirs=tuple(args.skills_dir) if args.skills_dir else ("~/.agents/skills",),
                    default_model=args.model,
                    image=args.image,
                )
            elif interactive:
                spec = _prompt_custom_harness(input, print, default_name=args.alias or args.name)
            else:
                raise ConniveError(
                    "configuration",
                    f"Unknown preset '{args.name}'. Supply --command to register a custom harness non-interactively",
                )

        report = link_harness(
            spec,
            interactive=interactive,
            auto_install=args.install,
            install_mcp=not args.skip_mcp,
            install_skill=not args.skip_skill,
            run_probe=not args.skip_probe,
            save=True,
            reg_path=reg,
            confirm_fn=make_confirm() if interactive else None,
        )
        if as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(format_link_report(report))
        return 0 if report.ok else 1

    if action == "check":
        interactive = tty and not args.non_interactive and not as_json
        reports = check_registered(
            args.name,
            fix=args.fix,
            interactive=interactive,
            auto_install=args.install,
            run_probe=not args.skip_probe,
            reg_path=reg,
            confirm_fn=make_confirm() if interactive else None,
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "status": "ok" if all(r.ok for r in reports) else "failed",
                        "reports": [r.to_dict() for r in reports],
                    },
                    indent=2,
                )
            )
        else:
            if not reports:
                print("No agent harnesses registered yet. Run `connive agents` to start the setup wizard.")
            else:
                print("\n\n".join(format_link_report(r) for r in reports))
        return 0 if all(r.ok for r in reports) else 1

    if action == "remove":
        result = unlink_harness(
            args.name,
            do_uninstall_mcp=args.uninstall_mcp,
            do_uninstall_skill=args.uninstall_skill,
            reg_path=reg,
        )
        if as_json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Removed agent harness '{args.name}' from registry.")
            for check in result["checks"]:
                print(f"  {check['status'].upper():7} {check['step']:15} {check['detail']}")
        return 0

    raise ConniveError("configuration", f"Unknown agents subcommand '{action}'")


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
    elif p.team.agents:
        roster_desc = ", ".join(f"{a.name}:{a.harness}({a.role})" for a in p.team.agents)
        print(f"Team         {p.team.workers} agents, {p.team.coordination}, {p.team.harness_mode} [{roster_desc}]")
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
    if result["status"] in {"steered", "extended", "policy_updated", "rescue_requested"}:
        print(f"Control · {result['status']} · {result['run_dir']}")
        if "directive" in result:
            d = result["directive"]
            print(f"Target       {d['target']}\nMessage      {d['message']}")
        if "slot" in result:
            print(f"Slot         {result['slot']}\nMarker       {result['marker']}")
        if "control" in result:
            c = result["control"]
            print(
                f"Revision     {c.get('revision')}\n"
                f"End          {'unbounded' if c.get('end_ms') is None else c.get('end_ms')}\n"
                f"Auto-replace {c.get('auto_replace')}\n"
                f"Allow-retire {c.get('allow_retire')}"
            )
            if c.get("max_model_tokens") is not None:
                print(f"Max tokens   {c['max_model_tokens']:,}")
        return
    if result["status"] in {"pause_requested", "stop_requested", "paused", "budget_exhausted", "stopped"}:
        print(f"Team · {result['status']} · {result['run_dir']}")
        if "detail" in result:
            print(result["detail"])
        if "usage" in result:
            show_usage(result["usage"])
        print("Use connive status with this run directory to inspect the latest state.")
        return
    if "team" in result:
        team = result["team"]
        if team.get("mode") == "swarm":
            workers = team.get("workers") or {}
            print(f"Swarm team · {result['run_dir']} ({len(workers)} agents)")
            for slot, info in workers.items():
                print(
                    f"  - {slot:14} harness={info.get('harness')} role={info.get('role')} "
                    f"turns={info.get('turns', 0)} stop={info.get('last_stop_reason') or 'n/a'}"
                )
        else:
            pr = team["pull_request"]
            print(f"{team['mode'].title()} team · {result['run_dir']}")
            print(
                f"Internal PR #{pr['number']} opened by {pr['author']}, reviewed and merged by {pr['merged_by']}"
            )
            print(
                "Team CI passed. Services removed."
                + (" No inference." if team["mode"] == "scripted" else "")
            )
            show_usage(team["usage"])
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
        if args.command == "mcp-bridge":
            return serve_stdio(session_file=args.session_file)
        if args.command == "acp-adapter":
            return run_registered_adapter(
                args.harness_name,
                cwd=args.cwd,
                reg_path=args.registry,
                session_file=args.session_file,
                model=args.model,
                reasoning_effort=args.reasoning_effort,
                system_prompt_file=args.system_prompt_file,
                session_dir=args.session_dir,
            )
        if args.command == "agents":
            return _run_agents_command(args)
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
            elif args.command == "steer":
                result = steer(args.run_dir, args.message, target=args.to, sender=args.sender)
            elif args.command == "extend":
                result = extend(
                    args.run_dir,
                    duration=args.duration,
                    tokens=args.tokens,
                    budget_usd=args.budget_usd,
                    proxy_url=args.proxy_url,
                )
            elif args.command == "policy":
                result = set_policy(
                    args.run_dir,
                    auto_replace=(None if args.auto_replace is None else args.auto_replace == "on"),
                    allow_retire=(None if args.allow_retire is None else args.allow_retire == "on"),
                )
            elif args.command == "rescue":
                result = rescue(
                    args.run_dir,
                    args.slot,
                    reason=args.reason,
                    instruction=args.instruction,
                )
            elif args.command == "resume":
                result = resume_team(
                    args.run_dir, suite=args.suite, progress=progress, allow_remote=args.allow_remote
                )
            elif args.command == "evaluate":
                result = evaluate_run(args.run_dir, evaluation_options(args), progress)
            elif args.command == "run" and args.swarm:
                if args.simulate_usage:
                    raise ConniveError("configuration", "--swarm cannot use --simulate-usage")
                opts = SwarmOptions(
                    registry_path=args.registry,
                    local_bus=bool(args.local_bus),
                )
                result = swarm(
                    load_project(args.config),
                    args.run_dir,
                    options=opts,
                    evaluation=evaluation_options(args) if args.evaluate else None,
                    progress=progress,
                )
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
