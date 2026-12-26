"""Harness installation, authentication probing, and interactive login helpers."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable

from .presets import EXTRA_BIN_DIRS, PRESETS, find_binary
from .schema import CheckOutcome, HarnessSpec

SubprocessRunner = Callable[..., subprocess.CompletedProcess]
ConfirmFn = Callable[[str, bool], bool]

# Words that strongly indicate an unauthenticated status even when a CLI exits 0.
_UNAUTH_HINTS = (
    "not logged in",
    "not authenticated",
    "no credentials",
    "no active",
    "unauthenticated",
    "login required",
    "logged out",
    "no accounts",
    "0 accounts",
)


def _default_run(
    argv: list[str] | str,
    *,
    shell: bool = False,
    capture_output: bool = True,
    timeout: float | None = 20.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        shell=shell,
        text=True,
        capture_output=capture_output,
        timeout=timeout,
        check=False,
    )


def _resolve_argv(argv: tuple[str, ...], spec: HarnessSpec, resolved_bin: str | None) -> list[str]:
    if not argv:
        return []
    first = resolved_bin if (resolved_bin and argv[0] == spec.binary) else argv[0]
    return [first, *argv[1:]]


def ensure_binary_installed(
    spec: HarnessSpec,
    *,
    interactive: bool = False,
    auto_install: bool = False,
    confirm_fn: ConfirmFn | None = None,
    runner: SubprocessRunner = _default_run,
    which_fn=None,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> tuple[CheckOutcome, str | None]:
    """Verify the harness executable exists, optionally installing it via its official installer."""
    lookup = (
        (lambda b: find_binary(b, which_fn=which_fn, extra_dirs=extra_dirs))
        if which_fn is not None
        else (lambda b: find_binary(b, extra_dirs=extra_dirs))
    )
    found = lookup(spec.binary)
    if found:
        return CheckOutcome("install", "passed", f"Found {spec.binary} at {found}"), found

    # Missing binary — check whether we have an installer command.
    if not spec.install_command:
        docs = f" See {spec.docs_url}" if spec.docs_url else ""
        return (
            CheckOutcome(
                "install",
                "failed",
                f"Executable '{spec.binary}' was not found on PATH and no install command is configured.{docs}",
            ),
            None,
        )

    should_install = auto_install
    if not should_install and interactive and confirm_fn is not None:
        prompt = f"'{spec.display_name}' ({spec.binary}) is not installed. Install it now via `{spec.install_command}`?"
        should_install = confirm_fn(prompt, True)

    if not should_install:
        return (
            CheckOutcome(
                "install",
                "failed",
                f"'{spec.binary}' is not installed. Run with --install or execute: {spec.install_command}",
            ),
            None,
        )

    try:
        # Installers run interactively attached to the terminal so prompts/progress stay visible.
        result = runner(
            spec.install_command,
            shell=True,
            capture_output=False,
            timeout=600.0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return (
            CheckOutcome("install", "failed", f"Installer failed to start for {spec.binary}: {exc}"),
            None,
        )
    if result.returncode != 0:
        return (
            CheckOutcome(
                "install",
                "failed",
                f"Installer exited with status {result.returncode} for {spec.binary}",
            ),
            None,
        )

    found = lookup(spec.binary)
    if not found:
        return (
            CheckOutcome(
                "install",
                "failed",
                f"Installer finished, but '{spec.binary}' is still not found on PATH or standard user bin directories",
            ),
            None,
        )
    return (
        CheckOutcome(
            "install",
            "passed",
            f"Installed {spec.binary} at {found}",
            action_taken=f"installed:{spec.binary}",
        ),
        found,
    )


def ensure_wrapped_binary_installed(
    spec: HarnessSpec,
    *,
    interactive: bool = False,
    auto_install: bool = False,
    confirm_fn: ConfirmFn | None = None,
    runner: SubprocessRunner = _default_run,
    which_fn=None,
    extra_dirs: tuple[str, ...] = EXTRA_BIN_DIRS,
) -> tuple[CheckOutcome | None, str | None]:
    """For wrapper presets like ori-claude, also verify/install the underlying subharness binary."""
    if not spec.wrapped_preset or spec.wrapped_preset not in PRESETS:
        return None, None
    wrapped = PRESETS[spec.wrapped_preset]
    outcome, path = ensure_binary_installed(
        wrapped,
        interactive=interactive,
        auto_install=auto_install,
        confirm_fn=confirm_fn,
        runner=runner,
        which_fn=which_fn,
        extra_dirs=extra_dirs,
    )
    return (
        CheckOutcome(
            "wrapped_install",
            outcome.status,
            outcome.detail,
            action_taken=outcome.action_taken,
        ),
        path,
    )


def _looks_authenticated(spec: HarnessSpec, result: subprocess.CompletedProcess) -> tuple[bool, str]:
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    combined = f"{stdout}\n{stderr}".strip()
    lower = combined.lower()

    if result.returncode != 0:
        hint = stderr.splitlines()[0] if stderr else (stdout.splitlines()[0] if stdout else f"exit {result.returncode}")
        return False, hint[:160]

    # Parse structured JSON output when returned (e.g., `ori auth --json` or `claude auth status`).
    if stdout.startswith("{"):
        try:
            parsed = json.loads(stdout)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get("ok") is False or parsed.get("authenticated") is False or parsed.get("loggedIn") is False:
                return False, "Harness reported unauthenticated status"
            if parsed.get("ok") is True or parsed.get("authenticated") is True or parsed.get("loggedIn") is True:
                return True, "Authenticated"

    if any(marker in lower for marker in _UNAUTH_HINTS):
        first = next((line.strip() for line in combined.splitlines() if line.strip()), "Not logged in")
        return False, first[:160]

    # `opencode auth list` prints nothing or only header when zero credentials are stored.
    if spec.preset == "opencode" and not stdout:
        return False, "No providers configured in opencode"

    return True, "Authenticated"


def check_auth(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    runner: SubprocessRunner = _default_run,
    timeout: float = 20.0,
) -> CheckOutcome:
    """Run the harness's non-destructive auth check without echoing secrets."""
    if not spec.auth_check:
        if spec.login_command:
            return CheckOutcome(
                "auth",
                "skipped",
                f"No automated auth check configured; run `{' '.join(spec.login_command)}` if login is needed",
            )
        return CheckOutcome("auth", "skipped", "No auth check configured for this harness")
    argv = _resolve_argv(spec.auth_check, spec, resolved_bin)
    try:
        result = runner(argv, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return CheckOutcome("auth", "failed", f"Cannot run auth check: '{argv[0]}' not found")
    except subprocess.TimeoutExpired:
        return CheckOutcome("auth", "warning", f"Auth check timed out after {int(timeout)}s")
    except OSError as exc:
        return CheckOutcome("auth", "failed", f"Auth check failed: {exc}")
    authed, detail = _looks_authenticated(spec, result)
    if authed:
        return CheckOutcome("auth", "passed", detail)
    login_hint = f" (run `{' '.join(spec.login_command)}`)" if spec.login_command else ""
    return CheckOutcome("auth", "failed", f"Not authenticated: {detail}{login_hint}")


def ensure_auth(
    spec: HarnessSpec,
    *,
    resolved_bin: str | None = None,
    interactive: bool = False,
    confirm_fn: ConfirmFn | None = None,
    runner: SubprocessRunner = _default_run,
    timeout: float = 20.0,
) -> CheckOutcome:
    """Check auth; if unauthenticated on an interactive terminal, prompt and run native login."""
    initial = check_auth(spec, resolved_bin=resolved_bin, runner=runner, timeout=timeout)
    if initial.status in ("passed", "skipped") or not spec.login_command:
        return initial
    if not interactive or confirm_fn is None:
        return initial

    login_argv = _resolve_argv(spec.login_command, spec, resolved_bin)
    prompt = f"{spec.display_name} is not logged in. Run `{' '.join(spec.login_command)}` now?"
    if not confirm_fn(prompt, True):
        return initial

    try:
        login_res = runner(login_argv, capture_output=False, timeout=600.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckOutcome("auth", "failed", f"Login command failed to start: {exc}")
    if login_res.returncode != 0:
        return CheckOutcome(
            "auth",
            "failed",
            f"Login command exited with status {login_res.returncode}",
        )

    recheck = check_auth(spec, resolved_bin=resolved_bin, runner=runner, timeout=timeout)
    if recheck.status == "passed":
        return CheckOutcome(
            "auth",
            "passed",
            "Authenticated after interactive login",
            action_taken="logged_in",
        )
    return recheck


def detect_env_hint(spec: HarnessSpec) -> str | None:
    """Return a non-secret note when standard API-key env vars are already set."""
    candidates = {
        "claude": ("ANTHROPIC_API_KEY",),
        "codex": ("OPENAI_API_KEY",),
        "ori": ("OPENROUTER_API_KEY",),
        "agy": ("GEMINI_API_KEY",),
    }.get(spec.preset, ())
    present = [name for name in candidates if os.environ.get(name)]
    return f"env:{','.join(present)}" if present else None
