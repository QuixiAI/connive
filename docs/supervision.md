# Budgets and recovery

Both the [scripted runner](simulated-team.md) and [live runner](live.md)
support pause, resume and stop under a shared token and dollar allowance.
The examples below use scripted decisions with known receipts and zero
actual model use. Live jobs use provider token counts and the profile's
prices. See [live recovery](live.md#budget-and-recovery) for the rules
on interrupted requests and hosted credentials.

## Try a pause and recovery

From the Connive checkout, [install the CLI](projects.md#install-and-plan)
and start a local Linux Docker engine with Compose. Download the two pinned
images once. The demo itself runs offline.

```bash
bash examples/query-engine/pull-images.sh
bash examples/query-engine/demo.sh --supervised
```

The demo creates a disposable Git repository and prints its directory.
It measures the baseline, opens an internal PR and requests a pause. After
the team shuts down, it resumes from the saved proposal and completes review,
CI, local export and independent assessment. The first request accounts for
900 simulated tokens. The final total should be 1,600 with no open reservations.

Set `run` to the printed run directory. [Inspect the job](reporting.md) while
the controller is running or after cleanup. These checks use only local records.

```bash
run=/path/to/connive-query.XXXXXXXX/run
connive status "$run"
connive debrief "$run" --json
python3 -I - "$run" <<'PY'
import hashlib, json, sys
from pathlib import Path

root = Path(sys.argv[1])
team = json.loads((root / "team.json").read_bytes())
delivery = json.loads((root / "delivery.json").read_bytes())
events = [json.loads(line) for line in (root / "events.jsonl").read_bytes().splitlines()]
journal = (root / "usage.jsonl").read_bytes()
assert hashlib.sha256(journal).hexdigest() == delivery["usage_sha256"] == team["usage"]["usage_sha256"]
assert len({e["deadline_at"] for e in events if "deadline_at" in e}) == 1
assert len({e["proposal_head"] for e in events if "proposal_head" in e}) == 1
assert sum(json.loads(line)["event"] == "measured" for line in journal.splitlines()) == 2
assert team["cleanup"] == "verified" and team["active_workers"] == 0
assert delivery["replay_tree"] == delivery["delivered_tree"]
print(json.dumps(team["usage"], indent=2))
PY
```

## Exercise the limits

Use a full, trusted checkout for this example. It imports the pinned commit
and history into the private forge. The following creates a separate config
and leaves your project files untouched.

```bash
work="$(mktemp -d "${TMPDIR:-/tmp}/connive-cap.XXXXXXXX")"
python - "$work/capped.yaml" <<'PY'
import sys
from pathlib import Path
import yaml

project = yaml.safe_load(Path("examples/query-engine/connive.yaml").read_bytes())
project["repository"] = str(Path.cwd())
project["limits"]["budget_usd"] = 0.005
Path(sys.argv[1]).write_text(yaml.safe_dump(project))
PY

code=0
connive run "$work/capped.yaml" --run-dir "$work/capped" \
  --simulate examples/query-engine/simulation.json \
  --simulate-usage examples/query-engine/usage.json --json || code=$?
test "$code" -eq 7
cat "$work/capped/state.json"
```

The first decision fits. The second would require USD 0.0034 on top of
USD 0.0023 already charged to the simulated budget. Expect `budget_exhausted`
with reason `dollars`, one worker and no merge or patch. To test tokens, use
a fresh directory and set `max_model_tokens` to 1199. Worker 1 needs a
reservation for 1,200 tokens before it can proceed.

### Reading the receipts

[The usage fixture](../examples/query-engine/usage.json) supplies one bounded
request per worker and prices in USD per million tokens. Use nonnegative
integer token counts. Prices support six fractional digits and bills support
twelve. Both accept JSON numbers or fixed decimal strings. The controller pins
the normalized input in `manifest.json`. Omitting `--simulate-usage` runs the
ordinary zero-cost script with the same authorization and receipt checks.

| Decision | Worst-case reservation | Recorded usage | Amount counted |
| --- | --- | --- | --- |
| Worker 1 | 1,200 tokens, USD 0.005 | 800 input including 250 cache reads and 50 writes, 100 output | Simulated bill of USD 0.0023 replaces the USD 0.002275 estimate |
| Worker 2 | 900 tokens, USD 0.0034 | 600 input including 200 cache reads, 100 output | USD 0.0019 estimate |
| Total | The workers request capacity in sequence | 1,600 tokens | USD 0.0042 simulated |

The controller reserves the maximum input at the highest applicable input
rate, plus maximum output at the output rate. Cache reads and writes count
once within input. The ledger checks committed spend and all outstanding
holds under one file lock before appending a reservation. Each grant is
single-use. Measurement releases unused capacity. An expected bill keeps
the remaining dollar allowance reserved until reconciliation.

`team.json` separates real model use from `usage.accounting`. The `team`
and `final-evaluation` sections share the overall cap. The current evaluator
uses no model. CI and evaluation report elapsed time separately. Host and
accelerator usage and cost are unknown and appear as `null`.

A fixture with `prices_usd_per_million: null` pauses before dispatch.
A request with `usage: null` pauses with the full reservation held.
An unreachable endpoint after a crash can also leave an unconfirmed dispatch.
The controller retries no uncertain decision. The scripted inputs are fixed,
so if evidence remains unavailable, stop and use a corrected fixture in a new run.

## Control a team yourself

Start in one terminal and keep the printed path for the second terminal.

```bash
run="$(mktemp -d "${TMPDIR:-/tmp}/connive-team.XXXXXXXX")/run"
echo "$run"
connive run examples/query-engine/connive.yaml --run-dir "$run" \
  --simulate examples/query-engine/simulation.json \
  --simulate-usage examples/query-engine/usage.json --evaluate
```

In the second terminal use the same installation, run path and Docker engine.
Request a pause while the first command is still working. Wait for it to exit
with code 8 before resuming in the foreground.

```bash
run=/path/printed/above
connive pause "$run"
cat "$run/state.json"
connive resume "$run"
```

Use `connive stop "$run"` to end an unfinished team permanently. Stop takes
priority over pause. All commands accept `--json`. A controller checks the
private request file between operations and while waiting for long checks.
A successful request may initially return `pause_requested` or
`stop_requested`. Check the controller exit and `state.json` for completion.

| Controller exit | Meaning | Next action |
| --- | --- | --- |
| 0 | Delivered successfully | Inspect the patch and evidence |
| 1 or 2 | Operational or configuration failure | Inspect the reported check. A missed team deadline ends the job |
| 3–6 | Independent assessment outcome | See [evaluation exit codes](evaluation.md) |
| 7 | Shared token or dollar cap cannot admit the next request | Start a new job if you choose different limits |
| 8 | Operator pause or missing evidence | Resume when safe or stop |
| 9 | Operator stop | No further execution |
| 130 | Handled interruption | Inspect the current stage before retrying |

### Recover after a crash

Keep the operator-owned directory private, on a local filesystem with advisory
locking, at its original path. Use the same installed code and Docker engine.
Do not edit the run or remove containers before reconciliation. If a Compose
operation is still holding the lock, let it finish and retry.

- **During baseline setup or team work**, run `connive resume "$run"`.
  With an external suite supply the original `--suite` again. To abandon
  the job and clean up, use `connive stop "$run"`. Retry `stop` after fixing
  an incomplete team teardown.
- **After integration or during export**, use `connive export "$run"` to
  deliver the frozen commit. After delivery use `connive evaluate "$run"`
  with the original evaluation options to retry an interrupted assessment.
- **Before preparation completes**, use a new run directory.

After the team clock starts, pauses, downtime and restarted setup consume the
original duration. Recovery checks the recorded deadline, worker identities,
scenario, ledger history and Docker ownership. It seals any surviving endpoint
before releasing a provably unused grant. It removes the old stack before
opening replacement sessions, reuses confirmed scripted decisions and reruns
the review and CI gates. A verified frozen merge needs no replacement team.
The original proposal is held in `_seed` once recorded. Uncheckpointed
in-memory forge state can be lost on a hard kill.

`events.jsonl` traces attempts, decisions and cleanup. `usage.jsonl` is a
hash-linked journal. The final digest is checked again at export and evaluation.
These checks detect inconsistent files within a trusted run. Anyone with write
access to the whole run could replace the evidence. Keep credentials out of
scenarios, repository history, config and scripts.

Run `python -m unittest tests.test_budget tests.test_supervision -v` for local
ledger races and policy checks. With the pinned images installed, run
`python -m unittest tests.docker_supervision -v` for interruption, budget
exhaustion, operator commands, recovery and verified cleanup.
