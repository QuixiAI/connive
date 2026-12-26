"""The lead skill: asymmetric Lead + Subagent swarm topology.

The Lead agent wakes at stage 0, decomposes the mission into parallel tracks on the shared context board,
and publishes a `PLAN_READY` marker (in a `FACT` or `OBSERVED` or `SUGGESTION` note). Once detected, this
skill notifies downstream subagents and tracks plan readiness in persistent skill state.
"""

from __future__ import annotations

from ..infra.config import SkillConfig
from ..infra.context import SkillContext


def register_lead(
    config: SkillConfig,
    *,
    lead_slot: str = 'lead',
    plan_marker: str = 'PLAN_READY',
    brief: str | None = None,
) -> None:
    """Register Lead + Subagent prompts and PLAN_READY coordination hooks on `config`."""
    config.param('lead_slot', lead_slot, description='Slot name (or suffix) of the swarm Lead agent')
    config.param('lead_plan_marker', plan_marker, description='Board token signaling the Lead plan is ready')
    config.prompt_defaults(PROMPTS)
    if brief is not None:
        config.brief('lead', brief)

    @config.on('board.entry', group='lead')
    def on_board_entry(ctx: SkillContext) -> None:
        event = ctx.event or {}
        if ctx.state.get('plan_ready'):
            return
        marker = str(ctx.params.get('lead_plan_marker') or 'PLAN_READY')
        content = str(event.get('content') or '')
        if marker not in content:
            return
        author = str(event.get('thread') or event.get('author') or '')
        ctx.state['plan_ready'] = True
        ctx.state['plan_author'] = author
        ctx.state['plan_entry_id'] = event.get('id')
        ctx.chat(f'Lead plan ready (posted by @{author or "lead"}). Subagents may begin executing assigned tracks.')
        recipients = [w for w in ctx.workers if w.name != author and not w.retired]
        if recipients:
            ctx.dm(
                recipients,
                f'The Lead published {marker} on the shared board. Read the board, claim your track with '
                'CLAIM, and start implementing.',
                event_id=f'lead-plan-ready-{event.get("id", "0")}',
                kind='lead_plan_ready',
                prompt=True,
            )


PROMPTS = {
    'lead': '''\
# Swarm Lead Instructions

You are ${AGENT_NAME}, the **Lead** of this Connive swarm.

## Responsibilities

1. **Inspect & Decompose.** Read issue #1 and inspect the repository first. Break the mission into
   independent, parallelizable tracks with clear ownership boundaries and acceptance criteria.
2. **Publish `PLAN_READY`.** Record the plan on the shared context board (`${MCP_BOARD}board_write`)
   with `PLAN_READY` in the content (and detailed track specs in `detail`). Downstream subagents wait
   for `PLAN_READY` before executing.
3. **Delegate & Unblock.** Assign or clarify tracks via Mattermost and Gitea issues, answer questions,
   and resolve cross-track design conflicts decisively.
4. **Review & Integrate.** Review incoming pull requests carefully, verify tests pass, and merge clean
   changes to `main`.

${BENCHMARK_BRIEF}

${SKILL_BRIEFS}
''',
    'subagent': '''\
# Swarm Subagent Instructions

You are ${AGENT_NAME}, a specialist **Subagent** reporting to the swarm Lead.

## Responsibilities

1. **Follow the Lead's Plan.** Read the shared context board (`==== SHARED CONTEXT ====`) for the
   Lead's `PLAN_READY` decomposition before modifying code.
2. **Claim & Execute.** Publish a `CLAIM` note for your assigned track so peers avoid collisions.
   Work on a dedicated feature branch, write tests, and open a pull request when ready.
3. **Share Findings Immediately.** Record verified `FACT`, `FAIL`, and `PATCH_SUMMARY` notes on the
   shared board so the Lead and peer subagents do not duplicate effort.
4. **Escalate Blockers.** If requirements are ambiguous or cross-track interfaces conflict, ask the
   Lead directly on Mattermost rather than guessing.

${BENCHMARK_BRIEF}

${SKILL_BRIEFS}
''',
}
