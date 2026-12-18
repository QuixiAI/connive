# Evaluate a local patch

`connive evaluate` checks a completed export. It independently replays the patch
and compares the result with the original Git commit using the same trusted
checks. It runs no workers and makes no model requests. The patch stays
available for inspection even if the change fails.

## Reproduce the query-engine example

Start at the Connive Git root. Use Python 3.11.4 or newer, Git 2.31 or newer,
a local Linux Docker engine with at least two CPUs and 2 GiB of memory and
Docker Compose with `up --wait`. Docker Desktop in Linux container mode works.
The explicit image download needs network access. The evaluator uses only the
pinned Python image and never pulls during a run.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
bash examples/query-engine/pull-images.sh

run="$(mktemp -d)/run"
connive prepare examples/query-engine/connive.yaml --run-dir "$run"
python3 -I examples/query-engine/optimize.py "$run/_seed"
git -C "$run/_seed" -c user.name=Fixture -c user.email=fixture@example.org \
  commit -qm "Index totals by key" -- examples/query-engine/engine.py
connive export "$run"
connive evaluate "$run" --json
connive debrief "$run"
```

For an existing export, the last two commands are enough. The evaluator reads
the saved plan and local Git objects. Later edits to the original checkout,
configuration and team workspace do not select the checks.

### Include the team

`bash examples/query-engine/demo.sh --team` exercises the same evaluator with
a small disposable repository and a [scripted two-worker team](simulated-team.md).
To use the full Connive checkout instead, run the following from a full clone.

```bash
run="$(mktemp -d)/run"
connive run examples/query-engine/connive.yaml \
  --simulate examples/query-engine/simulation.json \
  --run-dir "$run" --evaluate --json
```

With `--evaluate`, a missing or invalid trusted baseline stops the run before
Gitea or the workers start. The team's visible CI and review still govern the
merge. After teardown and export, the evaluator grades the replay. The JSON
response includes the report under `evaluation`. Omitting `--evaluate` leaves
the export available for later assessment.

## Read the verdict

| Verdict | Exit | Meaning |
| --- | ---: | --- |
| `verified` | 0 | All trusted checks passed. If a benchmark was requested, the median met or exceeded the target |
| `missed_target` | 3 | Correctness passed and the measured ratio fell short |
| `failed` | 4 | A trusted correctness check failed on the replay. Even a faster result fails |
| `unverified` | 5 | The baseline was invalid, evidence was incomplete, isolation failed, or the replay could not be confirmed |
| `no_changes` | 6 | A fresh replay confirmed the original Git tree. No speedup is claimed |

Exit 1 indicates a run or filesystem error, 2 invalid arguments and 130
interruption. Delivery status and evaluation verdict are separate. For example,
a delivered patch that passes tests with a 1.22× improvement against a 1.30×
target keeps `status: delivered` and records `verdict: missed_target`.

## Select trusted checks

By default, each configured `python3 relative/path.py` or `python relative/path.py`
command selects a single regular Python file from the **pinned base commit**.
Worker changes to these files cannot replace the scripts. These checks are public
to the team. For private cases or other CI command formats, supply an independent
suite explicitly. The evaluator will not infer a trusted entry point from a shell
pipeline, package manager or test discovery command.

Use `--suite DIR` with `evaluate` or `run --evaluate`. Keep the directory
outside the source and run directories. It supplies `check.py` and, for a
performance goal, `benchmark.py`. These files replace the public scripts for
independent assessment. The metric and target stay pinned to the plan.
The team's CI commands remain unchanged. A fresh run can demonstrate this
interface with operator-owned copies of the example checks.

```bash
suite="$(mktemp -d)"
cp examples/query-engine/check.py examples/query-engine/benchmark.py "$suite/"
run="$(mktemp -d)/run"
connive run examples/query-engine/connive.yaml \
  --simulate examples/query-engine/simulation.json \
  --run-dir "$run" --evaluate --suite "$suite"
```

Each check is a standalone script of up to 256 KiB. It runs as isolated
Python from standard input with the Git tree as the working directory and
`sys.argv[1]`. Use the standard library. Neither the rest of the suite directory
nor `.git` is present. A correctness check exits zero only after all assertions
pass. Keep the reference answers and timing logic outside the candidate process,
as in the [checker](../examples/query-engine/check.py) and
[benchmark](../examples/query-engine/benchmark.py).

The benchmark must exit zero and print a single UTF-8 JSON object up to 64 KiB.
The named metric must be a finite number from 0 through 2^53 − 1. The baseline
must be positive. Higher is better. The evaluator discards other fields and
raw output. For example, a benchmark can print the following object.

```json
{"queries_per_second": 24561.25}
```

The evaluator uses the median of three fresh invocations per tree. Every
invocation must produce a valid measurement. The query-engine benchmark itself
uses seven timed batches of a fixed workload. Its parent process checks each
response and measures the round trip, excluding interpreter startup. Times
depend on host load. The ratio uses the two medians before display rounding.
A correctness-only configuration produces no performance claim.

## Verify and inspect the evidence

The evaluator checks the manifest, delivery metadata, team evidence when
present, patch SHA-256, and both retained checkouts. It applies the patch again
in private storage, compares the Git tree ID with the delivered tree and gives
the software project pack's `evaluate` hook a fresh `_deliver` checkout. The
hook drives the checks through an offline runner. Each invocation gets a new
non-root container with a read-only root filesystem, temporary storage, no
external network, no host mounts and no Docker socket. The service verifies
Git blob IDs and executable modes before starting the script.

| Record | Contents |
| --- | --- |
| `baseline.json` | Original commit, script hashes, timeout, container identity, check results and samples |
| `evaluation.json` | Latest assessment, commit and tree IDs, patch digest, evidence, ratio and verdict |
| `evaluations/<assessment-id>.json` | Individual assessment retained across repeat invocations |
| `events.jsonl` and `state.json` | Progress, delivery status and evidence digests |
| `debrief.md` | Saved assessment summary, launch settings and standalone replay instructions |

Use [`connive debrief "$run"`](reporting.md) for the current outcome, including
an unfinished assessment. `connive reproduce "$run"` checks only patch replay.
It creates no assessment and never runs the candidate.

Re-evaluating a run checks the delivery again, reuses its pinned baseline
and measures the candidate again. Supply the same suite and timeout. Changing
the check hashes or runtime invalidates the comparison. Start a fresh run to
change the baseline. Hashes check consistency within an operator-owned run
directory. Keep that directory private and trusted.

`--evaluation-timeout SECONDS` sets a separate allowance for each measurement
phase, including container startup. It defaults to 300 and accepts 1 through
3600. It is independent of the team's clock. Cleanup runs on failure, timeout
and handled interruption. After an interrupted assessment, retry `evaluate`
on the completed export with the original settings. For a supervised team,
the evaluator checks the engine and resource ownership before removing any
abandoned evaluation container. During a pre-team baseline, follow the
[team recovery procedure](supervision.md) and use `resume` instead.

Use `network: offline`. The Git tree must fit within 128 MiB and be reproducible
by `git archive`. Submodules and network-dependent setup are unsupported.
Trusted scripts determine what a passing check proves. Use a disposable host
for untrusted repositories. Never put secrets in checks, workload files or
configuration.

Run `python -m unittest tests.docker_evaluation -v` for the real evaluation
tests and `python -m unittest tests.docker_integration -v` for team integration.
