"""Persistent Agent Harness Registry (~/.config/connive/agents.json + project overlay)."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from ..errors import ConniveError
from .schema import HarnessSpec, validate_harness_name

DEFAULT_REGISTRY_FILENAME = "agents.json"
REGISTRY_SCHEMA_VERSION = 1


def registry_path(explicit: Path | None = None) -> Path:
    """Resolve the user's Agent Harness Registry file path without following a final symlink."""
    if explicit is not None:
        raw = explicit.expanduser()
    else:
        env_file = os.environ.get("CONNIVE_AGENTS_FILE", "").strip()
        if env_file:
            raw = Path(env_file).expanduser()
        else:
            config_dir = os.environ.get("CONNIVE_CONFIG_DIR", "").strip()
            if config_dir:
                raw = Path(config_dir).expanduser() / DEFAULT_REGISTRY_FILENAME
            else:
                xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
                base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
                raw = base / "connive" / DEFAULT_REGISTRY_FILENAME
    if raw.is_symlink():
        return raw.absolute()
    return raw.parent.resolve() / raw.name


def _read_file(path: Path) -> dict[str, HarnessSpec]:
    if path.is_symlink():
        raise ConniveError("configuration", f"Refusing to read agent registry through symlink: {path}")
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConniveError("configuration", f"Cannot parse agent registry {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ConniveError("configuration", f"Invalid agent registry format in {path}")
    agents = raw.get("agents", {})
    if not isinstance(agents, dict):
        raise ConniveError("configuration", f"Invalid 'agents' mapping in {path}")
    out: dict[str, HarnessSpec] = {}
    for key, entry in agents.items():
        if isinstance(entry, dict) and "name" not in entry:
            entry = {**entry, "name": key}
        spec = HarnessSpec.from_dict(entry)
        if spec.name != key:
            raise ConniveError("configuration", f"Mismatched harness key '{key}' vs name '{spec.name}'")
        out[spec.name] = spec
    return out


def load_registry(
    path: Path | None = None,
    *,
    project_root: Path | None = None,
) -> dict[str, HarnessSpec]:
    """Load registered agent harnesses from the user registry plus optional project overlay."""
    entries = _read_file(registry_path(path))
    if project_root is not None:
        overlay = project_root / ".connive" / DEFAULT_REGISTRY_FILENAME
        if overlay.is_file() and not overlay.is_symlink():
            entries.update(_read_file(overlay))
    return entries


def save_registry(entries: dict[str, HarnessSpec], path: Path | None = None) -> Path:
    """Atomically save the Agent Harness Registry with mode 0600."""
    target = registry_path(path)
    if target.is_symlink():
        raise ConniveError("configuration", f"Refusing to write agent registry through symlink: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "agents": {name: entries[name].to_dict() for name in sorted(entries)},
    }
    serialized = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".agents.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def list_harnesses(
    path: Path | None = None,
    *,
    project_root: Path | None = None,
) -> list[HarnessSpec]:
    entries = load_registry(path, project_root=project_root)
    return [entries[name] for name in sorted(entries)]


def get_harness(
    name: str,
    path: Path | None = None,
    *,
    project_root: Path | None = None,
) -> HarnessSpec | None:
    clean = validate_harness_name(name)
    return load_registry(path, project_root=project_root).get(clean)


def upsert_harness(spec: HarnessSpec, path: Path | None = None) -> Path:
    spec.validate()
    entries = load_registry(path)
    entries[spec.name] = spec
    return save_registry(entries, path)


def remove_harness(name: str, path: Path | None = None) -> HarnessSpec | None:
    clean = validate_harness_name(name)
    entries = load_registry(path)
    removed = entries.pop(clean, None)
    if removed is not None:
        save_registry(entries, path)
    return removed
