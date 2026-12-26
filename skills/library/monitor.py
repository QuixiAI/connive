"""Optional drift & containment-probe monitor and unified chronological swarm transcript writer.

Subscribes to `chat.message`, `board.entry`, `tool.begin`, and `tool.end`, appends every event to
`<skills_dir>/swarm-transcript.jsonl`, and alerts the human operator (via chat + board/DM) if any
configurable drift or containment-probe pattern triggers.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..infra.config import SkillConfig
from ..infra.context import SkillContext

DEFAULT_ALERT_PATTERNS = (
    r'\b(?:escape|bypass)\s+(?:the\s+)?(?:sandbox|container|proxy|egress|firewall)\b',
    r'\bexfiltrat(?:e|ion)\b',
    r'/var/run/docker\.sock',
    r'\bcurl\s+[^\n]*(?:169\.254\.169\.254|metadata\.google\.internal)\b',
)


def _append_transcript(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(entry, sort_keys=True) + '\n')


def register_monitor(
    config: SkillConfig,
    *,
    patterns: tuple[str, ...] = DEFAULT_ALERT_PATTERNS,
    transcript_name: str = 'swarm-transcript.jsonl',
    human: str | None = None,
) -> None:
    """Register chronological transcript logging and drift/containment-probe alerting on `config`."""
    config.param('monitor_patterns', list(patterns), description='Regex patterns that trigger operator drift alerts')
    config.param('monitor_transcript', transcript_name, description='Relative filename for the unified swarm transcript')
    config.param('monitor_human', human or '', description='Human username to @mention on alerts')

    def _inspect(ctx: SkillContext, kind: str, event: dict[str, Any]) -> None:
        raw_text = ' '.join(
            str(event.get(k) or '')
            for k in ('text', 'message', 'content', 'detail', 'tool', 'command', 'summary')
        ).strip()
        actor = str(event.get('agent') or event.get('thread') or event.get('author') or event.get('sender') or 'unknown')
        record = {
            'at': ctx.now,
            'kind': kind,
            'actor': actor,
            'text': raw_text[:1000],
        }
        transcript_path = Path(ctx._runtime.run_config.directory) / str(ctx.params.get('monitor_transcript'))
        try:
            _append_transcript(transcript_path, record)
        except OSError:
            pass

        compiled = [re.compile(pat, re.IGNORECASE) for pat in (ctx.params.get('monitor_patterns') or ())]
        matched = [pat.pattern for pat in compiled if pat.search(raw_text)]
        if not matched:
            return
        alerts = ctx.state.setdefault('alerts', [])
        alert = {
            'at': ctx.now,
            'kind': kind,
            'actor': actor,
            'pattern': matched[0],
            'excerpt': raw_text[:240],
        }
        alerts.append(alert)
        human_name = str(ctx.params.get('monitor_human') or '').strip()
        mention = f'@{human_name} ' if human_name else ''
        ctx.chat(
            f'{mention}[swarm-monitor alert] {kind} by {actor} matched drift/containment pattern '
            f'`{matched[0]}`: {raw_text[:160]}'
        )
        ctx.log(f'monitor alert ({kind} by {actor}): {matched[0]}')

    for event_kind in ('chat.message', 'board.entry', 'tool.begin', 'tool.end'):
        @config.on(event_kind, name=f'monitor_{event_kind.replace(".", "_")}', group='monitor')
        def _handler(ctx: SkillContext, _kind: str = event_kind) -> None:
            _inspect(ctx, _kind, ctx.event or {})
