"""Shared registration pipeline and interactive `connive agents` setup wizard."""

from __future__ import annotations

import shlex
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from ..errors import ConniveError
from .auth import check_auth, ensure_auth, ensure_binary_installed, ensure_wrapped_binary_installed
from .presets import (
    EXTRA_BIN_DIRS,
    ORI_SUBHARNESS_MAP,
    PRESETS,
    build_ori_wrapper,
    custom_spec,
    discover_installed,
    find_binary,
    preset_spec,
)
from .probe import detect_version, probe_connection
from .provision import (
    check_mcp_installed,
    check_skill_installed,
    ensure_mcp_installed,
    ensure_skill_installed,
    uninstall_mcp,
    uninstall_skill,
)
from .registry import get_harness, list_harnesses, load_registry, remove_harness, upsert_harness
from .schema import (
    PROTOCOL_KINDS,
    SKILL_VERSION,
    CheckOutcome,
    HarnessSpec,
    LinkReport,
    ProtocolKind,
)

InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]


def _default_input(prompt: str) -> str:
    return input(prompt)


def _default_output(text: str) -> None:
    print(text, flush=True)


def make_confirm(input_fn: InputFn = _default_input) -> Callable[[str, bool], bool]:
    def _confirm(prompt: str, default: bool = True) -> bool:
        hint = "[Y/n]" if default else "[y/N]"
        while True:
            try:
                raw = input_fn(f"{prompt} {hint} ").strip().lower()
            except EOFError:
                return default
            if not raw:
                return default
            if raw in ("y", "yes"):
                return True
            if raw in ("n", "no"):
                return False

    return _confirm


def link_harness(
    spec: HarnessSpec,
    *,
    interactive: bool = False,
    auto_install: bool = False,
    install_mcp: bool = True,
    install_skill: bool = True,
    run_probe: bool = True,
    save: bool = True,
    reg_path: Path | None = None,
    bridge_cmd: tuple[str, ...] | None = None,
    confirm_fn: Callable[[str, bool], bool] | None = None,
    runner=None,
    which_fn=None,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> LinkReport:
    """Run the full 6-step verify/install/auth/MCP/skill/probe pipeline for one harness."""
    spec.validate()
    checks: list[CheckOutcome] = []
    run_kwargs = {"runner": runner} if runner is not None else {}

    # 1. Verify or install main binary.
    install_check, resolved_bin = ensure_binary_installed(
        spec,
        interactive=interactive,
        auto_install=auto_install,
        confirm_fn=confirm_fn,
        which_fn=which_fn,
        extra_dirs=extra_dirs,
        **run_kwargs,
    )
    checks.append(install_check)
    if resolved_bin is None:
        return LinkReport(spec=spec, checks=tuple(checks), saved=False)

    # 2. For wrapper harnesses (e.g., ori-claude), also verify or install the wrapped binary.
    wrapped_check, _ = ensure_wrapped_binary_installed(
        spec,
        interactive=interactive,
        auto_install=auto_install,
        confirm_fn=confirm_fn,
        which_fn=which_fn,
        extra_dirs=extra_dirs,
        **run_kwargs,
    )
    if wrapped_check is not None:
        checks.append(wrapped_check)
        if wrapped_check.status == "failed":
            return LinkReport(spec=spec, checks=tuple(checks), saved=False)

    # 3. Detect installed version.
    version = detect_version(spec, resolved_bin=resolved_bin, **run_kwargs)

    # 4. Check authentication and prompt interactive login if needed.
    if interactive:
        auth_check = ensure_auth(
            spec,
            resolved_bin=resolved_bin,
            interactive=True,
            confirm_fn=confirm_fn,
            **run_kwargs,
        )
    else:
        auth_check = check_auth(spec, resolved_bin=resolved_bin, **run_kwargs)
    checks.append(auth_check)

    # 5. Check or additively install Connive's dormant swarm MCP server.
    if install_mcp:
        mcp_check = ensure_mcp_installed(
            spec,
            resolved_bin=resolved_bin,
            bridge_cmd=bridge_cmd,
            **run_kwargs,
        )
    else:
        mcp_check = check_mcp_installed(spec, resolved_bin=resolved_bin, **run_kwargs)
    checks.append(mcp_check)

    # 6. Check or additively install Connive's swarm coordination skill.
    if install_skill:
        skill_check = ensure_skill_installed(spec)
    else:
        skill_check = check_skill_installed(spec)
    checks.append(skill_check)

    # 7. Live protocol / connection smoke test.
    if run_probe:
        probe_check = probe_connection(spec, resolved_bin=resolved_bin, **run_kwargs)
    else:
        probe_check = CheckOutcome("probe", "skipped", "Connection probe skipped")
    checks.append(probe_check)

    updated = replace(
        spec,
        version=version or spec.version,
        auth_ok=True if auth_check.status == "passed" else (False if auth_check.status == "failed" else None),
        mcp_installed=True
        if mcp_check.status == "passed"
        else (False if mcp_check.status == "failed" else None),
        skill_version=SKILL_VERSION if skill_check.status == "passed" else spec.skill_version,
        probe_ok=True if probe_check.status == "passed" else (False if probe_check.status == "failed" else None),
        last_verified_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    saved = False
    if save:
        upsert_harness(updated, reg_path)
        saved = True
    return LinkReport(spec=updated, checks=tuple(checks), saved=saved)


def check_registered(
    name: str | None = None,
    *,
    fix: bool = False,
    interactive: bool = False,
    auto_install: bool = False,
    run_probe: bool = True,
    reg_path: Path | None = None,
    bridge_cmd: tuple[str, ...] | None = None,
    confirm_fn: Callable[[str, bool], bool] | None = None,
    runner=None,
    which_fn=None,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> list[LinkReport]:
    """Run health checks (and optional auto-repairs with `--fix`) for registered harnesses."""
    if name is not None:
        spec = get_harness(name, reg_path)
        if spec is None:
            raise ConniveError("configuration", f"Harness '{name}' is not registered. Run `connive agents` first")
        targets = [spec]
    else:
        targets = list_harnesses(reg_path)
        if not targets:
            return []
    reports: list[LinkReport] = []
    for spec in targets:
        reports.append(
            link_harness(
                spec,
                interactive=interactive and fix,
                auto_install=auto_install and fix,
                install_mcp=fix,
                install_skill=fix,
                run_probe=run_probe,
                save=True,
                reg_path=reg_path,
                bridge_cmd=bridge_cmd,
                confirm_fn=confirm_fn,
                runner=runner,
                which_fn=which_fn,
                extra_dirs=extra_dirs,
            )
        )
    return reports


def unlink_harness(
    name: str,
    *,
    do_uninstall_mcp: bool = False,
    do_uninstall_skill: bool = False,
    reg_path: Path | None = None,
    runner=None,
    which_fn=None,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> dict[str, object]:
    """Remove a harness from the registry and optionally clean up Connive's MCP/skill entries."""
    removed = remove_harness(name, reg_path)
    if removed is None:
        raise ConniveError("configuration", f"Harness '{name}' is not registered")
    checks: list[CheckOutcome] = []
    lookup = (
        (lambda b: find_binary(b, which_fn=which_fn, extra_dirs=extra_dirs))
        if which_fn is not None
        else (lambda b: find_binary(b, extra_dirs=extra_dirs))
    )
    resolved_bin = lookup(removed.binary)
    run_kwargs = {"runner": runner} if runner is not None else {}
    if do_uninstall_mcp:
        checks.append(uninstall_mcp(removed, resolved_bin=resolved_bin, **run_kwargs))
    if do_uninstall_skill:
        checks.append(uninstall_skill(removed))
    return {
        "status": "removed",
        "name": removed.name,
        "checks": [c.to_dict() for c in checks],
    }


def _prompt_custom_harness(
    input_fn: InputFn,
    output_fn: OutputFn,
    *,
    default_name: str | None = None,
) -> HarnessSpec:
    output_fn("\nRegister a custom agent harness")
    output_fn("-------------------------------")
    while True:
        name_prompt = f"Harness name [{default_name}]: " if default_name else "Harness name (e.g. my-agent): "
        raw_name = input_fn(name_prompt).strip() or (default_name or "")
        if raw_name:
            break
    while True:
        raw_cmd = input_fn(f"Launch command [{raw_name} acp --stdio]: ").strip()
        cmd_text = raw_cmd or f"{raw_name} acp --stdio"
        try:
            command = tuple(shlex.split(cmd_text))
        except ValueError as exc:
            output_fn(f"Invalid command quoting: {exc}")
            continue
        if command:
            break

    proto_list = "/".join(PROTOCOL_KINDS)
    raw_proto = input_fn(f"Protocol ({proto_list}) [acp]: ").strip().lower() or "acp"
    if raw_proto not in PROTOCOL_KINDS:
        raise ConniveError("configuration", f"Unsupported protocol '{raw_proto}'. Choose one of: {proto_list}")
    protocol: ProtocolKind = raw_proto  # type: ignore[assignment]

    install_cmd = input_fn("Install command if not installed (optional, Enter to skip): ").strip() or None
    auth_raw = input_fn("Auth status command (optional, Enter to skip): ").strip()
    auth_check = tuple(shlex.split(auth_raw)) if auth_raw else ()
    login_raw = input_fn("Interactive login command (optional, Enter to skip): ").strip()
    login_cmd = tuple(shlex.split(login_raw)) if login_raw else ()
    mcp_cfg = input_fn("MCP JSON/TOML config path (optional, Enter to skip): ").strip() or None
    skills_raw = input_fn("Skills directory [~/.agents/skills]: ").strip() or "~/.agents/skills"
    skills_dirs = tuple(part.strip() for part in skills_raw.split(",") if part.strip()) or ("~/.agents/skills",)

    return custom_spec(
        raw_name,
        command=command,
        protocol=protocol,
        install_command=install_cmd,
        auth_check=auth_check,
        login_command=login_cmd,
        mcp_config=mcp_cfg,
        skills_dirs=skills_dirs,
    )


def _prompt_ori_wrapper(input_fn: InputFn, output_fn: OutputFn) -> HarnessSpec:
    options = ("claude", "codex", "agy", "omp", "opencode", "pi")
    output_fn("\nWrap an agent harness through Ori (OpenRouter)")
    for idx, key in enumerate(options, start=1):
        output_fn(f"  {idx}. ori-{key} ({PRESETS[key].display_name})")
    raw = input_fn("Choose subharness [1]: ").strip().lower() or "1"
    if raw.isdigit() and 1 <= int(raw) <= len(options):
        chosen = options[int(raw) - 1]
    elif raw in ORI_SUBHARNESS_MAP:
        chosen = raw
    else:
        raise ConniveError("configuration", f"Unknown Ori subharness selection '{raw}'")
    alias = input_fn(f"Alias name [ori-{chosen}]: ").strip() or f"ori-{chosen}"
    model = input_fn("Default OpenRouter model (optional, e.g. anthropic/claude-sonnet-4.6): ").strip() or None
    return build_ori_wrapper(chosen, alias=alias, model=model)


def format_link_report(report: LinkReport) -> str:
    ver = f" v{report.spec.version}" if report.spec.version else ""
    header = f"{report.spec.name} ({report.spec.display_name}{ver}) · {report.spec.protocol}/{report.spec.execution}"
    lines = [header]
    for check in report.checks:
        tag = check.status.upper()
        lines.append(f"  {tag:7} {check.step:15} {check.detail}")
    if report.saved:
        lines.append("  SAVED   registry        Registered in agent harness registry")
    return "\n".join(lines)


def format_agents_table(entries: list[HarnessSpec]) -> str:
    if not entries:
        return "No agent harnesses registered yet. Run `connive agents` to start the setup wizard."
    header = f"{'NAME':16} {'PROTOCOL':19} {'MODE':10} {'VERSION':14} {'AUTH':6} {'MCP':5} {'PROBE':6}"
    lines = [header, "-" * len(header)]
    for spec in entries:
        auth = "ok" if spec.auth_ok is True else ("no" if spec.auth_ok is False else "-")
        mcp = "ok" if spec.mcp_installed is True else ("no" if spec.mcp_installed is False else "-")
        probe = "ok" if spec.probe_ok is True else ("no" if spec.probe_ok is False else "-")
        version = (spec.version or "-")[:14]
        lines.append(
            f"{spec.name:16} {spec.protocol:19} {spec.execution:10} {version:14} {auth:6} {mcp:5} {probe:6}"
        )
    return "\n".join(lines)


def run_wizard(
    *,
    reg_path: Path | None = None,
    auto_install: bool = False,
    run_probe: bool = True,
    bridge_cmd: tuple[str, ...] | None = None,
    input_fn: InputFn = _default_input,
    output_fn: OutputFn = _default_output,
    runner=None,
    which_fn=None,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> list[LinkReport]:
    """Interactive setup wizard: discover installed harnesses, offer installs, auth, MCP/skill & probe."""
    existing = load_registry(reg_path)
    discovered = discover_installed(
        set(existing.keys()),
        **({"which_fn": which_fn} if which_fn is not None else {}),
        extra_dirs=extra_dirs,
    )
    installed = [item for item in discovered if item.installed]
    available = [item for item in discovered if not item.installed]
    ordered = [*installed, *available]

    output_fn("Connive · Agent Harness Setup Wizard")
    output_fn("Register agent harnesses so Connive can orchestrate mixed-harness swarms.\n")

    if installed:
        output_fn("Installed on this machine:")
        for idx, item in enumerate(installed, start=1):
            badge = "[linked]" if item.registered else "[new]   "
            output_fn(f"  {idx:2}. {badge} {item.preset:10} {item.display_name} ({item.resolved_path})")
    else:
        output_fn("Installed on this machine: (none detected on PATH)")

    if available:
        output_fn("\nAvailable to install & link automatically:")
        offset = len(installed)
        for idx, item in enumerate(available, start=offset + 1):
            badge = "[linked]" if item.registered else "[install]"
            output_fn(f"  {idx:2}. {badge} {item.preset:10} {item.display_name}")

    output_fn("\nOther options:")
    if installed:
        output_fn("   a. Add all installed harnesses above")
    output_fn("   o. Wrap an agent through Ori (OpenRouter, e.g. ori-claude, ori-codex)")
    output_fn("   c. Register a custom agent harness")
    output_fn("   q. Cancel\n")

    default_hint = "a" if any(not item.registered for item in installed) else "q"
    try:
        raw = input_fn(f"Select numbers (comma-separated), preset names, or a/o/c/q [{default_hint}]: ").strip()
    except EOFError:
        return []
    choice = raw or default_hint
    if choice.lower() in ("q", "quit", "exit"):
        return []

    selected: list[HarnessSpec] = []
    tokens = [tok.strip() for tok in choice.split(",") if tok.strip()]
    for token in tokens:
        low = token.lower()
        if low in ("a", "all"):
            for item in installed:
                selected.append(preset_spec(item.preset))
        elif low in ("o", "ori-wrap"):
            selected.append(_prompt_ori_wrapper(input_fn, output_fn))
        elif low in ("c", "custom"):
            selected.append(_prompt_custom_harness(input_fn, output_fn))
        elif low.isdigit():
            pos = int(low)
            if not 1 <= pos <= len(ordered):
                raise ConniveError("configuration", f"Selection '{token}' is out of range (1..{len(ordered)})")
            selected.append(preset_spec(ordered[pos - 1].preset))
        elif low in PRESETS:
            selected.append(preset_spec(low))
        else:
            raise ConniveError("configuration", f"Unknown selection '{token}'")

    # Deduplicate by target harness name while preserving order.
    deduped: list[HarnessSpec] = []
    seen: set[str] = set()
    for spec in selected:
        if spec.name not in seen:
            seen.add(spec.name)
            deduped.append(spec)

    confirm_fn = make_confirm(input_fn)
    reports: list[LinkReport] = []
    for spec in deduped:
        output_fn(f"\nLinking {spec.name} ({spec.display_name})...")
        report = link_harness(
            spec,
            interactive=True,
            auto_install=auto_install,
            install_mcp=True,
            install_skill=True,
            run_probe=run_probe,
            save=True,
            reg_path=reg_path,
            bridge_cmd=bridge_cmd,
            confirm_fn=confirm_fn,
            runner=runner,
            which_fn=which_fn,
            extra_dirs=extra_dirs,
        )
        output_fn(format_link_report(report))
        reports.append(report)

    passed = sum(1 for r in reports if r.ok)
    output_fn(f"\nDone: {passed}/{len(reports)} harness(es) verified and ready.")
    return reports


def is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())
