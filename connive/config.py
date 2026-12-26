"""Parse the offline project contract. No environment overrides or secret fields."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from .errors import ConniveError
from .meter import units

EXECUTION_MODES = ("host", "container")

MAX_CONFIG_BYTES = 128 * 1024
LEGACY_HARNESSES = ("codex", "claude", "copilot", "pi")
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

_SLOT_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,16}$")


@dataclass(frozen=True)
class AgentResources:
    cpus: float | None = None
    memory: str | None = None
    gpus: str | None = None


@dataclass(frozen=True)
class AgentSpec:
    name: str
    harness: str
    role: str = "peer"
    model: str | None = None
    reasoning_effort: str = "high"
    provider: str | None = None
    execution: str | None = None
    image: str | None = None
    wake_stage: int = 0
    resources: AgentResources = field(default_factory=AgentResources)
    expose_port: int | None = None
    role_prompt: str | None = None


@dataclass(frozen=True)
class Team:
    harness: str
    workers: int
    coordination: str
    model: str | None
    harness_version: str | None
    reasoning_effort: str
    agents: tuple[AgentSpec, ...] = ()
    harness_mode: str = "benchmark"
    max_workers: int | None = None

    @property
    def roster(self) -> tuple[AgentSpec, ...]:
        if self.agents:
            return self.agents
        return tuple(
            AgentSpec(
                name=f"worker{idx}",
                harness=self.harness,
                role="peer",
                model=self.model,
                reasoning_effort=self.reasoning_effort,
            )
            for idx in range(1, self.workers + 1)
        )

    @property
    def is_heterogeneous(self) -> bool:
        return bool(self.agents) and (
            len({a.harness for a in self.agents}) > 1
            or any(a.name != f"worker{i}" for i, a in enumerate(self.agents, start=1))
            or any(a.role != "peer" for a in self.agents)
            or any(a.harness not in LEGACY_HARNESSES for a in self.agents)
        )


@dataclass(frozen=True)
class SwarmChatPolicy:
    allow_channels: bool = False
    allow_files: bool = False


@dataclass(frozen=True)
class SwarmRetirementPolicy:
    allow_retire: bool = True
    auto_replace: bool = True


@dataclass(frozen=True)
class SwarmPolicy:
    human: str | None = None
    chat: SwarmChatPolicy = field(default_factory=SwarmChatPolicy)
    retirement: SwarmRetirementPolicy = field(default_factory=SwarmRetirementPolicy)
    ingress_enabled: bool = False
    shared_volumes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Limits:
    duration: str
    duration_seconds: int
    max_model_tokens: int
    budget_usd: int | float

    @property
    def unbounded(self) -> bool:
        return self.duration == "unbounded"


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
    swarm: SwarmPolicy = field(default_factory=SwarmPolicy)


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
            label = key if re.fullmatch(r"[a-z_]{1,40}", key) else "key"
            raise ConniveError(
                "configuration", f"Unknown {name} field '{label}'. Allowed fields are {fields}"
            )
    return value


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


def _text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ConniveError("configuration", f"{field_name} must be a nonempty single line of text")
    if contains_credential(value):
        raise ConniveError("configuration", f"Remove credentials from {field_name}. Use public settings only")
    return value.strip()


def _choice(value: Any, name: str, options: tuple[str, ...]) -> str:
    if value not in options:
        raise ConniveError("configuration", f"{name} must be one of {', '.join(options)}")
    return value


def _bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ConniveError("configuration", f"{name} must be true or false")
    return value


def _positive(value: Any, name: str, *, integer: bool = False) -> int | float:
    if type(value) not in ((int,) if integer else (int, float)) or not 0 < value <= 2**53 - 1:
        kind = "integer" if integer else "finite number"
        raise ConniveError("configuration", f"{name} must be a positive {kind} up to 2^53 - 1")
    return value


def _nonnegative_int(value: Any, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        raise ConniveError("configuration", f"{name} must be a non-negative integer")
    return value


def _known_harnesses(project_root: Path | None = None) -> set[str]:
    from .harnesses.presets import PRESETS
    from .harnesses.registry import load_registry

    names = set(LEGACY_HARNESSES) | set(PRESETS)
    try:
        names |= set(load_registry(project_root=project_root))
    except ConniveError:
        pass
    return names


def _resources(value: Any) -> AgentResources:
    if value is None:
        return AgentResources()
    r = _mapping(value, "cpus memory gpus", "agent.resources")
    cpus = float(_positive(r["cpus"], "agent.resources.cpus")) if r.get("cpus") is not None else None
    memory = _text(r["memory"], "agent.resources.memory") if r.get("memory") is not None else None
    gpus = _text(str(r["gpus"]), "agent.resources.gpus") if r.get("gpus") is not None else None
    return AgentResources(cpus=cpus, memory=memory, gpus=gpus)


def _agent_spec(
    raw: Any,
    index: int,
    *,
    default_effort: str,
    known_harnesses: set[str],
    allow_unregistered: bool = False,
) -> AgentSpec:
    item = _mapping(
        raw,
        "name harness role model reasoning_effort provider execution image wake_stage resources expose_port role_prompt",
        f"team.agents[{index}]",
    )
    name = _text(item.get("name"), f"team.agents[{index}].name")
    if not _SLOT_NAME_RE.fullmatch(name):
        raise ConniveError(
            "configuration",
            f"team.agents[{index}].name must start with a lowercase letter and be at most 17 chars of a-z, 0-9, '-' or '_'",
        )
    from .harnesses.schema import validate_harness_name

    harness = validate_harness_name(_text(item.get("harness"), f"team.agents[{index}].harness"))
    if not allow_unregistered and harness not in known_harnesses:
        raise ConniveError(
            "configuration",
            f"Unknown harness '{harness}' in team.agents[{index}]. Run `connive agents` to register it",
        )
    role = _text(item.get("role", "peer"), f"team.agents[{index}].role")
    model = _text(item["model"], f"team.agents[{index}].model") if item.get("model") is not None else None
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}", model):
        raise ConniveError("configuration", f"team.agents[{index}].model must be a model identifier")
    effort = _choice(
        item.get("reasoning_effort", default_effort),
        f"team.agents[{index}].reasoning_effort",
        ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
    )
    if harness == "claude" and effort in ("none", "minimal"):
        raise ConniveError("configuration", "Claude needs reasoning_effort of low or higher")
    provider = _text(item["provider"], f"team.agents[{index}].provider") if item.get("provider") is not None else None
    execution = (
        _choice(item["execution"], f"team.agents[{index}].execution", EXECUTION_MODES)
        if item.get("execution") is not None
        else None
    )
    image = _text(item["image"], f"team.agents[{index}].image") if item.get("image") is not None else None
    wake_stage = _nonnegative_int(item.get("wake_stage", 0), f"team.agents[{index}].wake_stage")
    expose_port = (
        int(_positive(item["expose_port"], f"team.agents[{index}].expose_port", integer=True))
        if item.get("expose_port") is not None
        else None
    )
    if expose_port is not None and not 1 <= expose_port <= 65535:
        raise ConniveError("configuration", f"team.agents[{index}].expose_port must be in 1..65535")
    role_prompt = (
        _text(item["role_prompt"], f"team.agents[{index}].role_prompt")
        if item.get("role_prompt") is not None
        else None
    )
    return AgentSpec(
        name=name,
        harness=harness,
        role=role,
        model=model,
        reasoning_effort=effort,
        provider=provider,
        execution=execution,
        image=image,
        wake_stage=wake_stage,
        resources=_resources(item.get("resources")),
        expose_port=expose_port,
        role_prompt=role_prompt,
    )


def _team(value: Any, *, project_root: Path | None = None, allow_unregistered: bool = False) -> Team:
    t = _mapping(
        value,
        "harness workers coordination model harness_version reasoning_effort agents harness_mode max_workers",
        "team",
    )
    coordination = _choice(t.get("coordination", "peer"), "team.coordination", ("peer", "lead"))
    effort = _choice(
        t.get("reasoning_effort", "high"),
        "team.reasoning_effort",
        ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
    )
    max_workers = (
        int(_positive(t["max_workers"], "team.max_workers", integer=True))
        if t.get("max_workers") is not None
        else None
    )
    if max_workers is not None and max_workers > 512:
        raise ConniveError("configuration", "team.max_workers must be at most 512")

    raw_agents = t.get("agents")
    if raw_agents is not None:
        if not isinstance(raw_agents, list) or not raw_agents:
            raise ConniveError("configuration", "team.agents must be a nonempty list of agent entries")
        if len(raw_agents) > 512:
            raise ConniveError("configuration", "The offline planner supports up to 512 team.agents")
        known = _known_harnesses(project_root)
        specs = tuple(
            _agent_spec(
                entry,
                idx,
                default_effort=effort,
                known_harnesses=known,
                allow_unregistered=allow_unregistered,
            )
            for idx, entry in enumerate(raw_agents)
        )
        names = [a.name for a in specs]
        if len(set(names)) != len(names):
            raise ConniveError("configuration", "team.agents names must be unique")
        workers = len(specs)
        if max_workers is not None and max_workers < workers:
            raise ConniveError("configuration", "team.max_workers cannot be smaller than len(team.agents)")
        harness = specs[0].harness
        harness_mode = _choice(t.get("harness_mode", "composable"), "team.harness_mode", ("composable", "benchmark"))
        model = _text(t["model"], "team.model") if t.get("model") is not None else specs[0].model
        version = (
            _text(t["harness_version"], "team.harness_version") if t.get("harness_version") is not None else None
        )
        if version and not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise ConniveError("configuration", "Pin team.harness_version to an exact release such as 1.2.3")
        return Team(
            harness=harness,
            workers=workers,
            coordination=coordination,
            model=model,
            harness_version=version,
            reasoning_effort=effort,
            agents=specs,
            harness_mode=harness_mode,
            max_workers=max_workers,
        )

    harness = _choice(t.get("harness", "codex"), "team.harness", LEGACY_HARNESSES)
    workers = int(_positive(t.get("workers", 2), "team.workers", integer=True))
    if workers > 512:
        raise ConniveError("configuration", "The offline planner supports up to 512 team.workers")
    model = _text(t["model"], "team.model") if t.get("model") is not None else None
    if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,199}", model):
        raise ConniveError("configuration", "team.model must be a model identifier")
    version = _text(t["harness_version"], "team.harness_version") if t.get("harness_version") is not None else None
    if version and not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ConniveError("configuration", "Pin team.harness_version to an exact release such as 1.2.3")
    if harness == "claude" and effort in ("none", "minimal"):
        raise ConniveError("configuration", "Claude needs team.reasoning_effort of low or higher")
    harness_mode = _choice(t.get("harness_mode", "benchmark"), "team.harness_mode", ("composable", "benchmark"))
    return Team(
        harness=harness,
        workers=workers,
        coordination=coordination,
        model=model,
        harness_version=version,
        reasoning_effort=effort,
        agents=(),
        harness_mode=harness_mode,
        max_workers=max_workers,
    )


def _swarm(value: Any) -> SwarmPolicy:
    if value is None:
        return SwarmPolicy()
    s = _mapping(value, "human chat retirement ingress shared_volumes", "swarm")
    human = _text(s["human"], "swarm.human") if s.get("human") is not None else None
    if human and not re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,31}", human):
        raise ConniveError("configuration", "swarm.human must be a valid username")
    chat_raw = _mapping(s["chat"], "allow_channels allow_files", "swarm.chat") if s.get("chat") is not None else {}
    chat = SwarmChatPolicy(
        allow_channels=_bool(chat_raw.get("allow_channels", False), "swarm.chat.allow_channels"),
        allow_files=_bool(chat_raw.get("allow_files", False), "swarm.chat.allow_files"),
    )
    ret_raw = (
        _mapping(s["retirement"], "allow_retire auto_replace", "swarm.retirement")
        if s.get("retirement") is not None
        else {}
    )
    retirement = SwarmRetirementPolicy(
        allow_retire=_bool(ret_raw.get("allow_retire", True), "swarm.retirement.allow_retire"),
        auto_replace=_bool(ret_raw.get("auto_replace", True), "swarm.retirement.auto_replace"),
    )
    ing_raw = _mapping(s["ingress"], "enabled", "swarm.ingress") if s.get("ingress") is not None else {}
    ingress_enabled = _bool(ing_raw.get("enabled", False), "swarm.ingress.enabled")
    vols_raw = s.get("shared_volumes")
    if vols_raw is None:
        vols: tuple[str, ...] = ()
    elif isinstance(vols_raw, list):
        vols = tuple(_text(v, "swarm.shared_volumes") for v in vols_raw)
    else:
        raise ConniveError("configuration", "swarm.shared_volumes must be a list of volume mounts")
    return SwarmPolicy(
        human=human,
        chat=chat,
        retirement=retirement,
        ingress_enabled=ingress_enabled,
        shared_volumes=vols,
    )


def _limits(value: Any, *, allow_unbounded: bool = False) -> Limits:
    data = _mapping(value, "duration max_model_tokens budget_usd", "limits")
    duration = _text(data.get("duration", "1h"), "limits.duration")
    if duration == "unbounded":
        if not allow_unbounded:
            raise ConniveError(
                "configuration",
                "limits.duration='unbounded' requires swarm.human to be configured",
            )
        seconds_int = 0
    else:
        match = re.fullmatch(r"(\d{1,9}(?:\.\d{1,6})?)([smh])", duration)
        if not match:
            raise ConniveError("configuration", "Use a duration such as 30s, 45m or 1h for limits.duration")
        seconds = Decimal(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
        if not seconds or int(seconds) != seconds:
            raise ConniveError("configuration", "limits.duration must resolve to positive whole seconds")
        seconds_int = int(seconds)
        try:
            datetime.now(UTC) + timedelta(seconds=seconds_int)
        except OverflowError:
            raise ConniveError("configuration", "limits.duration exceeds the supported calendar range") from None
    tokens = int(_positive(data.get("max_model_tokens", 1_000_000), "limits.max_model_tokens", integer=True))
    budget = _positive(data.get("budget_usd", 15), "limits.budget_usd")
    try:
        units(budget)
    except ValueError:
        raise ConniveError("configuration", "Use at most 12 decimal places for limits.budget_usd") from None
    return Limits(duration, seconds_int, tokens, budget)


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
    data = _mapping(data, "repository revision goal team limits verification network delivery swarm", "project")
    repo = _text(data.get("repository"), "repository")
    if "://" in repo or re.match(r"^[^/]+:", repo):
        raise ConniveError("repository", "repository must be a local Git working tree")
    location = _text(str((path.absolute().parent / repo).resolve()), "repository")
    return _project(location, data, project_root=Path(location))


def recorded_project(manifest: dict) -> Project:
    """Read only the public project fields without resolving the original checkout."""
    repository = _text(manifest["repository"], "repository")
    if not Path(repository).is_absolute():
        raise ConniveError("evidence", "Expected an absolute local repository path in the manifest")
    limits = dict(manifest["limits"])
    duration = limits.pop("duration_seconds")
    verification = {k: v for k, v in manifest["verification"].items() if v is not None}
    team = dict(manifest["team"])
    if not team.get("agents"):
        team.pop("agents", None)
    else:
        cleaned_agents = []
        for entry in team["agents"]:
            item = {k: v for k, v in entry.items() if v is not None}
            if "resources" in item and isinstance(item["resources"], dict):
                item["resources"] = {rk: rv for rk, rv in item["resources"].items() if rv is not None}
                if not item["resources"]:
                    item.pop("resources")
            cleaned_agents.append(item)
        team["agents"] = cleaned_agents
    for opt in ("model", "harness_version", "max_workers"):
        if team.get(opt) is None:
            team.pop(opt, None)
    raw_swarm = manifest.get("swarm")
    swarm_data = None
    if isinstance(raw_swarm, dict):
        swarm_data = {
            k: v
            for k, v in {
                "human": raw_swarm.get("human"),
                "chat": raw_swarm.get("chat"),
                "retirement": raw_swarm.get("retirement"),
                "ingress": {"enabled": bool(raw_swarm.get("ingress_enabled", False))}
                if "ingress_enabled" in raw_swarm
                else raw_swarm.get("ingress"),
                "shared_volumes": list(raw_swarm.get("shared_volumes") or []),
            }.items()
            if v is not None
        }
    merged = {**manifest, "team": team, "limits": limits, "verification": verification}
    if swarm_data is not None:
        merged["swarm"] = swarm_data
    project = _project(repository, merged, allow_unregistered=True)
    if project.limits.duration_seconds != duration:
        raise ConniveError("evidence", "Inconsistent duration in the manifest")
    return project


def _project(
    location: str,
    data: dict,
    *,
    project_root: Path | None = None,
    allow_unregistered: bool = False,
) -> Project:
    revision = _text(data.get("revision", "HEAD"), "revision")
    swarm = _swarm(data.get("swarm"))
    return Project(
        location,
        revision,
        _text(data.get("goal"), "goal"),
        _team(data.get("team", {}), project_root=project_root, allow_unregistered=allow_unregistered),
        _limits(data.get("limits", {}), allow_unbounded=bool(swarm.human)),
        _verification(data.get("verification")),
        _choice(data.get("network", "offline"), "network", ("offline", "allowlist")),
        _choice(data.get("delivery", "local"), "delivery", ("local",)),
        swarm,
    )
