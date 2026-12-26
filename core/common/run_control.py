"""A run's live control record (control/run.json): the runner writes it; the identity service,
skills runtime, ACP bridge, and operator CLI (`steer`/`extend`/`policy`/`rescue`) read and update it."""
from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Any


# Worker sessions are not refreshed in the last 15 minutes of a bounded run.
REFRESH_CUTOFF_SECONDS = 900


def _control_path(path=None) -> Path:
    return Path(path or os.environ.get('CONNIVE_RUN_CONTROL_FILE', '/run/connive/control/run.json'))


def read_control(path=None) -> dict[str, Any]:
    target = _control_path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    with temporary.open('w', encoding='utf-8') as output:
        json.dump(payload, output, indent=2)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def refresh_allowed(path=None, now_ms=None) -> bool:
    target = _control_path(path)
    if not target.exists():
        return True  # No task has been started yet.
    control = read_control(target)
    if control.get('stopped'):
        return False
    if control.get('auto_replace') is False:
        return False
    cutoff = control.get('refresh_until_ms')
    if cutoff is None:
        return True  # Unbounded run.
    return (time.time() * 1000 if now_ms is None else now_ms) < cutoff


def retire_allowed(path=None) -> bool:
    control = read_control(path)
    return bool(control.get('allow_retire', True))


def admitted(identity, path=None) -> bool:
    """Whether a worker session may start for this account: before the cutoff, and after it for a
    replacement the identity service admitted before it. A worker that retires after the cutoff is not
    replaced, so no account is admitted after it."""
    return refresh_allowed(path, identity.get('admitted_at_ms'))


def write_control(
    path,
    start_ms,
    seconds,
    mattermost=None,
    *,
    auto_replace: bool = True,
    allow_retire: bool = True,
    max_model_tokens: int | None = None,
    budget_usd: float | None = None,
    human: str | None = None,
) -> dict[str, Any]:
    """Record a run's clock, policy flags, and the team/channel IDs the bridge gives each worker.

    Without new IDs, the ones already recorded are kept."""
    target = Path(path)
    existing = read_control(target) if target.is_file() else {}
    if seconds is None:
        end_ms = None
        refresh_until_ms = None
    else:
        end_ms = start_ms + int(seconds) * 1000
        refresh_until_ms = start_ms + max(0, int(seconds) - REFRESH_CUTOFF_SECONDS) * 1000
    control: dict[str, Any] = {
        'revision': int(existing.get('revision', 0)) + 1,
        'start_ms': start_ms,
        'end_ms': end_ms,
        'refresh_until_ms': refresh_until_ms,
        'paused': bool(existing.get('paused', False)),
        'stopped': bool(existing.get('stopped', False)),
        'auto_replace': bool(auto_replace),
        'allow_retire': bool(allow_retire),
        'directives': list(existing.get('directives') or []),
    }
    if max_model_tokens is not None:
        control['max_model_tokens'] = int(max_model_tokens)
    elif 'max_model_tokens' in existing:
        control['max_model_tokens'] = existing['max_model_tokens']
    if budget_usd is not None:
        control['budget_usd'] = float(budget_usd)
    elif 'budget_usd' in existing:
        control['budget_usd'] = existing['budget_usd']
    if human is not None:
        control['human'] = human
    elif 'human' in existing:
        control['human'] = existing['human']
    if mattermost:
        control['mattermost'] = mattermost
    elif existing.get('mattermost'):
        control['mattermost'] = existing['mattermost']
    _atomic_write_json(target, control)
    return control


def update_control(
    path,
    *,
    extend_seconds: int | None = None,
    unbounded: bool = False,
    extend_tokens: int | None = None,
    max_model_tokens: int | None = None,
    extend_budget_usd: float | None = None,
    budget_usd: float | None = None,
    paused: bool | None = None,
    stopped: bool | None = None,
    auto_replace: bool | None = None,
    allow_retire: bool | None = None,
) -> dict[str, Any]:
    """Atomically mutate an active run's control record and bump its revision."""
    target = _control_path(path)
    control = read_control(target)
    if not control:
        now_ms = int(time.time() * 1000)
        control = {
            'revision': 0,
            'start_ms': now_ms,
            'end_ms': None,
            'refresh_until_ms': None,
            'paused': False,
            'stopped': False,
            'auto_replace': True,
            'allow_retire': True,
            'directives': [],
        }
    now_ms = int(time.time() * 1000)
    if unbounded:
        control['end_ms'] = None
        control['refresh_until_ms'] = None
    elif extend_seconds is not None:
        base_end = control.get('end_ms')
        if base_end is None:
            base_end = now_ms
        new_end = max(int(base_end), now_ms) + int(extend_seconds) * 1000
        control['end_ms'] = new_end
        control['refresh_until_ms'] = max(int(control.get('start_ms', now_ms)), new_end - REFRESH_CUTOFF_SECONDS * 1000)
    if max_model_tokens is not None:
        control['max_model_tokens'] = int(max_model_tokens)
    elif extend_tokens is not None:
        control['max_model_tokens'] = int(control.get('max_model_tokens') or 0) + int(extend_tokens)
    if budget_usd is not None:
        control['budget_usd'] = float(budget_usd)
    elif extend_budget_usd is not None:
        control['budget_usd'] = round(float(control.get('budget_usd') or 0.0) + float(extend_budget_usd), 4)
    if paused is not None:
        control['paused'] = bool(paused)
    if stopped is not None:
        control['stopped'] = bool(stopped)
    if auto_replace is not None:
        control['auto_replace'] = bool(auto_replace)
    if allow_retire is not None:
        control['allow_retire'] = bool(allow_retire)
    control['revision'] = int(control.get('revision', 0)) + 1
    control['updated_at_ms'] = now_ms
    _atomic_write_json(target, control)
    return control


def append_directive(
    path,
    message: str,
    *,
    target: str = 'all',
    sender: str = 'human',
) -> dict[str, Any]:
    """Queue a live human steering directive into control/run.json."""
    control_path = _control_path(path)
    control = read_control(control_path)
    if not control:
        now_ms = int(time.time() * 1000)
        control = {
            'revision': 0,
            'start_ms': now_ms,
            'end_ms': None,
            'refresh_until_ms': None,
            'paused': False,
            'stopped': False,
            'auto_replace': True,
            'allow_retire': True,
            'directives': [],
        }
    directive = {
        'id': secrets.token_hex(8),
        'target': target,
        'sender': sender,
        'message': message,
        'created_at_ms': int(time.time() * 1000),
    }
    directives = list(control.get('directives') or [])
    directives.append(directive)
    control['directives'] = directives
    control['revision'] = int(control.get('revision', 0)) + 1
    control['updated_at_ms'] = directive['created_at_ms']
    _atomic_write_json(control_path, control)
    return directive


def write_rescue_marker(
    directory,
    slot: str,
    *,
    reason: str = 'operator rescue',
    instruction: str | None = None,
) -> Path:
    """Write a one-shot rescue marker for a stuck worker slot (same agent ID, rewind & reload)."""
    marker = Path(directory) / f'rescue.{slot}.json'
    payload = {
        'id': secrets.token_hex(8),
        'slot': slot,
        'reason': reason,
        'instruction': instruction or '',
        'requested_at_ms': int(time.time() * 1000),
    }
    _atomic_write_json(marker, payload)
    return marker
