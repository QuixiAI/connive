"""Parse the offline project contract. No environment overrides or secret fields."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from .errors import ConniveError
from .meter import units

MAX_CONFIG_BYTES = 128 * 1024
DEFAULT_CONFIG = """\
repository: .
goal: Improve the project while preserving its existing behavior.
team:
  harness: codex
  workers: 2
  coordination: peer
limits:
  duration: 1h
  max_model_tokens: 1000000
  budget_usd: 15
verification:
  tests: python3 -m unittest discover
network: offline
delivery: local
"""


@dataclass(frozen=True)
class Team:
    harness: str
    workers: int
    coordination: str
    model: str | None
    harness_version: str | None
    reasoning_effort: str


@dataclass(frozen=True)
class Limits:
    duration: str
    duration_seconds: int
    max_model_tokens: int
    budget_usd: int | float


@dataclass(frozen=True)
class Verification:
    tests: tuple[str, ...]
    benchmark: str | None
    metric: str | None
    target_ratio: int | float | None

    @property
    def main_commands(self) -> tuple[str, ...]:
        return self.tests + ((self.benchmark,) if self.benchmark else ())


@dataclass(frozen=True)
class Project:
    repository: str
    revision: str
    goal: str
    team: Team
    limits: Limits
    verification: Verification
    network: str
    delivery: str


class _Loader(yaml.SafeLoader):
    """An unambiguous YAML subset for policy and spending limits."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ConniveError("configuration", "YAML aliases are not supported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if key.tag != "tag:yaml.org,2002:str":
                raise ConniveError("configuration", "Use plain string keys in connive.yaml")
            if key.value in seen:
                raise ConniveError("configuration", f"Duplicate field on line {key.start_mark.line + 1}")
            seen.add(key.value)
        result = super().construct_mapping(node, deep)
        for key, raw in node.value:
            if key.value == "budget_usd" and raw.tag == "tag:yaml.org,2002:float":
                # Never authorize a rounded-up amount after the YAML float conversion.
                try:
                    if Decimal(raw.value) != Decimal(str(result[key.value])):
                        raise ValueError
                except (InvalidOperation, ValueError):
                    raise ConniveError(
                        "configuration", "Use an exact decimal amount for limits.budget_usd"
                    ) from None
        return result


def _mapping(value: Any, fields: str, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConniveError("configuration", f"{name} must be a mapping")
    for key in value:
        if key not in fields.split():
            # Don't echo arbitrary YAML (it might contain a misplaced secret).
            label = key if re.fullmatch(r"[a-z_]{1,40}", key) else "key"
            raise ConniveError(
                "configuration", f"Unknown {name} field '{label}'. Allowed fields are {fields}"
            )
    return value


# Only public configuration is rendered. Reject common copy/paste mistakes before
# a value can reach a prompt, terminal, generated workflow or manifest.
_SECRET_VALUE = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.-]{0,31}://[^\s/]*@|-----BEGIN [\w ]*PRIVATE KEY"
    r"|\b(?:bearer|authorization\s*:\s*basic)\s+[A-Za-z0-9+/_.=-]{8,}"
    r"|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{8,})"
)
_CREDENTIAL_OPTION = re.compile(
    r"(?i)(?:password|passwd|api[_-]?key|token|secret|authorization)\s*[:=]"
    r"|--[\w-]{0,64}(?:token|password|passwd|key|secret|auth)\s+"
)
_SECRET_ASSIGNMENT = re.compile(
    r"""(?i)^\s*(?:export\s+)?["']?(?:[\w.-]+[_-])?(?:password|passwd|api[_-]?key|token|secret|authorization)"""
    r"""["']?\s*[:=]\s*["']?[a-z0-9_./+=-]{8,}(?:["',\s]|$)"""
)


def contains_credential(text: str) -> bool:
    return bool(_SECRET_VALUE.search(text) or _CREDENTIAL_OPTION.search(text))


def contains_secret_literal(line: str) -> bool:
    """Look for likely values in a diff, allowing references to credential options in code."""
    return bool(_SECRET_VALUE.search(line) or _SECRET_ASSIGNMENT.match(line))


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ConniveError("configuration", f"{field} must be a nonempty single line of text")
    if contains_credential(value):
        raise ConniveError("configuration", f"Remove credentials from {field}. Use public settings only")
    return value.strip()


def _choice(value: Any, name: str, options: tuple[str, ...]) -> str:
    if value not in options:
        raise ConniveError("configuration", f"{name} must be one of {', '.join(options)}")
    return value


def _positive(value: Any, name: str, *, integer: bool = False) -> int | float:
    if type(value) not in ((int,) if integer else (int, float)) or not 0 < value <= 2**53 - 1:
        kind = "integer" if integer else "finite number"
        raise ConniveError("configuration", f"{name} must be a positive {kind} up to 2^53 - 1")
    return value


def _team(value: Any) -> Team:
    t = _mapping(value, "harness workers coordination model harness_version reasoning_effort", "team")
    harness = _choice(t.get("harness", "codex"), "team.harness", ("codex", "claude", "copilot", "pi"))
    workers = int(_positive(t.get("workers", 2), "team.workers", integer=True))
    # Each role and pair of Compose services is materialized during preflight.
    if workers > 512:
        raise ConniveError("configuration", "The offline planner supports up to 512 team.workers")
    coordination = _choice(t.get("coordination", "peer"), "team.coordination", ("peer",))
    model = _text(t["model"], "team.model") if "model" in t else None
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}", model):
        raise ConniveError("configuration", "team.model must be a model identifier")
    version = _text(t["harness_version"], "team.harness_version") if "harness_version" in t else None
    if version and not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ConniveError("configuration", "Pin team.harness_version to an exact release such as 1.2.3")
    effort = _choice(
        t.get("reasoning_effort", "high"),
        "team.reasoning_effort",
        ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
    )
    if harness == "claude" and effort in ("none", "minimal"):
        raise ConniveError("configuration", "Claude needs team.reasoning_effort of low or higher")
    return Team(harness, workers, coordination, model, version, effort)


def _limits(value: Any) -> Limits:
    data = _mapping(value, "duration max_model_tokens budget_usd", "limits")
    duration = _text(data.get("duration", "1h"), "limits.duration")
    match = re.fullmatch(r"(\d{1,9}(?:\.\d{1,6})?)([smh])", duration)
    if not match:
        raise ConniveError("configuration", "Use a duration such as 30s, 45m or 1h for limits.duration")
    seconds = Decimal(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if not seconds or int(seconds) != seconds:
        raise ConniveError("configuration", "limits.duration must resolve to positive whole seconds")
    try:
        datetime.now(UTC) + timedelta(seconds=int(seconds))
    except OverflowError:
        raise ConniveError("configuration", "limits.duration exceeds the supported calendar range") from None
    tokens = int(_positive(data.get("max_model_tokens", 1_000_000), "limits.max_model_tokens", integer=True))
    budget = _positive(data.get("budget_usd", 15), "limits.budget_usd")
    try:
        units(budget)
    except ValueError:
        raise ConniveError("configuration", "Use at most 12 decimal places for limits.budget_usd") from None
    return Limits(duration, int(seconds), tokens, budget)


def _verification(value: Any) -> Verification:
    data = _mapping(value, "tests benchmark metric target_ratio", "verification")
    tests = data.get("tests")
    if isinstance(tests, str):
        tests = [tests]
    if not isinstance(tests, list) or not tests:
        raise ConniveError("configuration", "verification.tests needs a command or list of commands")
    commands = tuple(_text(command, "verification.tests") for command in tests)
    if set(data) == {"tests"}:
        return Verification(commands, None, None, None)
    if not {"benchmark", "metric", "target_ratio"} <= data.keys():
        raise ConniveError(
            "configuration", "Specify verification.benchmark, metric and target_ratio together"
        )
    return Verification(
        commands,
        _text(data["benchmark"], "verification.benchmark"),
        _text(data["metric"], "verification.metric"),
        _positive(data["target_ratio"], "verification.target_ratio"),
    )


def load_project(path: Path) -> Project:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConniveError("configuration", "Configuration exceeds 128 KiB")
        data = yaml.load(raw.decode("utf-8"), Loader=_Loader)
    except OSError:
        raise ConniveError(
            "configuration", "Cannot read configuration. Check the path or run connive init"
        ) from None
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" on line {mark.line + 1}" if mark else ""
        raise ConniveError("configuration", f"Invalid YAML{where}") from None
    data = _mapping(data, "repository revision goal team limits verification network delivery", "project")
    repo = _text(data.get("repository"), "repository")
    if "://" in repo or re.match(r"^[^/]+:", repo):
        raise ConniveError("repository", "repository must be a local Git working tree")
    location = _text(str((path.absolute().parent / repo).resolve()), "repository")
    return _project(location, data)


def recorded_project(manifest: dict) -> Project:
    """Read only the public project fields without resolving the original checkout."""
    repository = _text(manifest["repository"], "repository")
    if not Path(repository).is_absolute():
        raise ConniveError("evidence", "Expected an absolute local repository path in the manifest")
    limits = dict(manifest["limits"])
    duration = limits.pop("duration_seconds")
    verification = {k: v for k, v in manifest["verification"].items() if v is not None}
    project = _project(repository, {**manifest, "limits": limits, "verification": verification})
    if project.limits.duration_seconds != duration:
        raise ConniveError("evidence", "Inconsistent duration in the manifest")
    return project


def _project(location: str, data: dict) -> Project:
    revision = _text(data.get("revision", "HEAD"), "revision")
    return Project(
        location,
        revision,
        _text(data.get("goal"), "goal"),
        _team(data.get("team", {})),
        _limits(data.get("limits", {})),
        _verification(data.get("verification")),
        _choice(data.get("network", "offline"), "network", ("offline", "allowlist")),
        _choice(data.get("delivery", "local"), "delivery", ("local",)),
    )
