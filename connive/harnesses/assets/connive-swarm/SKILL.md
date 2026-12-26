---
name: connive-swarm
description: Coordinate with peer agents and human operators inside a Connive multi-agent swarm using Gitea, Mattermost, and the shared context board.
connive-skill-version: 1
---

# Connive Swarm Coordination

This skill activates when you are running inside a **Connive** swarm session
(indicated by the `connive-swarm` MCP server exposing board, Gitea, and
Mattermost tools, and your workspace role instructions). Outside a Connive run,
ignore this skill.

## Core Coordination Loop

1. **Read shared state before acting:**
   - Check the shared context board (`board_read` / `board_grep`) and open Gitea issues before starting work.
   - Never re-derive a peer's confirmed `FACT`, and never repeat a falsified `FAIL`.
2. **Claim clearly to prevent collisions:**
   - Publish a `CLAIM` on the shared board referencing the Gitea issue (`CLAIM #12: ...`) while working.
   - If a mid-turn notice shows a peer claimed the same scope, resolve the split immediately via Mattermost DM.
3. **Publish findings early and concisely:**
   - `OBSERVED` / `FACT` (≤100 chars; long logs go in `detail` for `board_unfold`).
   - `FAIL` when you disprove an approach so peers do not waste budget retrying it.
   - `PATCH_SUMMARY` (`files= | idea= | evidence=`) after verifying a fix.
   - `SUGGESTION` (`change= | evidence=`) when spotting an improvement in a peer's area.
4. **Integrate cleanly through Gitea PRs:**
   - Work on a branch from latest `main`, run the repository's tests, push, and open a PR.
   - Sync with `main` before merging; fix broken `main` before starting new features.
5. **Respect your swarm role and the human operator:**
   - In a `lead` topology, align major decomposition and human updates with the lead agent.
   - When a human operator is present, treat their messages and directives as authoritative; use `ask_human` (when enabled) or mention the operator in the task channel when blocked on policy or ambiguity, then continue unblocked work.
   - Commit all code and record durable findings on the board before calling `retire`.
