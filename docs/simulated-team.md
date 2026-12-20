# Run a two-worker simulation

This exercises a real private Gitea issue, pull request, review, protected merge,
CI checks and Git patch replay. Two separate worker containers use different
Gitea accounts. The **model is scripted**. You supply the proposed text
replacement and review decision. The workers speak to a local HTTP service
that verifies the mission and prompt digests and returns those instructions.
There is no inference, provider account or model charge.

## Try the fixture

Start at the Connive Git root. Use Python 3.11.4 or later, Git 2.31 or later,
Docker Compose with `up --wait` support and a local Linux Docker engine with at least
two CPUs and 2 GiB of RAM. Docker Desktop in Linux container mode works.
Select a local Unix socket and disable automatic container proxy settings
in your Docker client. The runner rejects remote Docker endpoints and
containers with proxy variables that could include credentials.
Install the wheel and explicitly download the two pinned images once.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
bash examples/query-engine/pull-images.sh
bash examples/query-engine/demo.sh --team
```

The demo creates a small, disposable Git repository and uses `--evaluate`
to measure the baseline and replay using the same original 54 cases and fixed
benchmark. The script prints the run directory and leaves the evidence there.
Keep the directory private. It includes Git history and project instructions.

Run the underlying CLI against this checkout with the following commands.
This imports its committed history, so use a full clone. Pick a fresh run
directory outside the checkout. The command runs the configured tests and
benchmark in Docker. Use a trusted repository, configuration and scenario.

```bash
run="$(mktemp -d)/run"
connive run examples/query-engine/connive.yaml \
  --simulate examples/query-engine/simulation.json \
  --run-dir "$run" --evaluate --json
connive status "$run"
connive debrief "$run"
connive reproduce "$run"
```

## What happens

1. The runner validates the plan and scenario. With `--evaluate` it checks
   the original base and records its measurements in `baseline.json`.
   It imports the pack's prepared
   `_seed` from a local Git bundle into a new private Gitea repository. It
   verifies the seed SHA and protects `main` against direct pushes.
2. A fresh CI service verifies the Git blob IDs and runs the full commands on
   the original base and again on the prepared seed. A baseline failure stops
   the run before workers wake. The runner creates mission issue #1 from the goal.
3. The runner starts the monotonic team clock. It uses the pack's wake schedule,
   rendered roles and kickoff. Worker 1 claims the issue, gets a scripted edit
   and opens PR #2 from `proposal`. The pack's `ci_gate` and `peer_review`
   hooks run against snapshots of actual Gitea responses. The review status
   must initially be pending.
4. Worker 2 reads the proposed file and changed paths and submits a review on
   the precise head commit. Its approval is scripted. CI independently runs
   `verification.tests` on that head. The runner requires all three Gitea
   statuses for the PR suite, main health and peer review. Worker 2 requests
   a merge only when the reviewed commit passes and the base is unchanged.
5. The runner stops both workers, checks the integrated commit and verifies
   its parents and tree before importing it into `_seed`. It removes the
   services and checks for remaining resources. Only then does the existing
   [local delivery lifecycle](projects.md#run-records) strip the workflow
   and replay the resulting patch.
6. With `--evaluate`, the [independent evaluator](evaluation.md) checks the
   patch again in a fresh checkout and compares it with the pinned baseline.
   Without the flag, use `connive evaluate "$run"` after export.

## Inspect the PR after shutdown

`team.json` records the issue, accounts, PR number, proposed commit, review
ID and decision, required statuses, merge commit, CI outcomes and cleanup.
`events.jsonl` records the ordered transitions and worker counts.
`delivery.json` records SHA-256 digests of the team report, usage journal and patch.
The [debrief](reporting.md) shows the author, reviewer, reviewed commit and
CI results. The merged Git history remains in `_seed`, so a live server is unnecessary.

```bash
git -C "$run/_seed" log --oneline --graph -4
git -C "$run/_seed" diff --no-ext-diff --no-textconv HEAD^1 HEAD
git -C "$run/replay" write-tree
```

The last command should print the `delivered_tree` in `delivery.json`.
`debrief.md` also contains standalone instructions to reproduce that tree.

## Supply another scripted change

Use [the scenario](../examples/query-engine/simulation.json) as a template.
The JSON object has exactly four string fields.

| Field | Input |
| --- | --- |
| `file` | One tracked, regular UTF-8 file relative to the Git root |
| `find` | Nonempty text that occurs exactly once in that file |
| `replace` | Replacement for that occurrence |
| `review` | `approve` or `request_changes` |

The scenario and original file are each limited to 256 KiB. The profile
supports complete SHA-1 Git history, two peer workers, `network: offline` and
`delivery: local`. It does not initialize submodules. The compressed Git
bundle must fit within 96 MiB. The CI tree is limited to 128 MiB and
must be reproducible by `git archive`. Commands run under
Bash in a Python slim image with the standard library, the archived files and
no `.git` directory. Preinstall requirements elsewhere or use a self-contained
fixture. A command requiring unavailable dependencies will fail.

## Isolation, limits and failure handling

- Select `--simulate` for this profile or [`--live`](live.md) to use a real model.
  Simulation replaces the planned provider and harness
  with the scripted endpoint and purpose-built worker processes. The planned
  full stack in `compose.yaml` stays offline. `simulation.compose.json` is the
  profile actually used. It omits native agent CLIs, Mattermost and the board.
- The runner uses the local Docker Unix socket from the controller. No service
  gets that socket or a host directory. Gitea, the workers and the simulated
  endpoint share an internal network without published ports. Gitea Actions
  is disabled. Each suite gets its own non-root CI daemon with networking
  disabled, a read-only root filesystem and temporary storage. Only trusted
  controller input reaches the service control sockets.
- The configured duration covers worker wake-up through integration, including
  pauses, downtime and recovery after the clock starts. Initial team setup
  has its own three-minute timeout. Model consumption and cost are zero.
  Add `--simulate-usage examples/query-engine/usage.json` to exercise the
  token and spending limits with known prices and receipts.
- Ctrl-C and termination signals trigger cleanup. A failed check, a rejected
  review, a missed deadline or incomplete teardown blocks delivery. Inspect
  `state.json`, `events.jsonl` and `team.json`. An interrupted export can retry the frozen commit using
  `connive export "$run"` after a verified integration.
- Use `connive pause "$run"` and then `connive resume "$run"` to continue
  a team. After a crash, use `resume` to recover or `connive stop "$run"`
  to end the run. Keep the original Docker engine and run directory. The
  controller needs surviving endpoint receipts to reconcile uncertain
  requests before removing services. See [budgets and recovery](supervision.md).

Use a disposable host for untrusted code. Review and team CI govern the
internal merge. The independent verdict grades the exported patch and
leaves it available on a failed check or missed target.

## Run the tests

```bash
python -m unittest discover -s tests -v
python -m unittest tests.docker_integration -v
python -m unittest tests.docker_supervision -v
```

The last two commands need Docker and the pinned images. They check successful
replay, a failing baseline, an incomplete Git archive, an incorrect change,
a rejected review, spending limits, deadline expiry, shutdown and recovery.
