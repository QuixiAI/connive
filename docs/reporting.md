# Inspect a run and reproduce its patch

Use `connive status` to see progress and `connive debrief` to decide what to do
with a result. Both commands read local records, including for a failed,
interrupted or paused job. They need no Docker engine, original source
checkout, provider account or running worker. Keep the run directory private.
It includes Git history, local paths and the public goals and commands you supplied.
For [live runs](live.md) it also includes model decisions. The report shows
the model, controller endpoint, collaboration receipts, measured tokens and
estimated cost. The estimate excludes host costs and provider-specific fees.

## Try it without Docker

Start at the Connive Git root on Linux or macOS with Python 3.11.4+ and Git
2.31+. Run these commands in Bash. The demo makes a disposable repository,
plans the job, commits a known optimization, exports it and tests a fresh
checkout with the original query-engine fixture.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
work="$(mktemp -d)"
bash examples/query-engine/demo.sh | tee "$work/demo.log"
run="$(sed -n 's/^Run directory: //p' "$work/demo.log")"
connive status "$run"
connive debrief "$run"
connive debrief "$run" --json > "$work/report.json"
connive debrief "$run" --markdown > "$work/report.md"
```

Expect a single change to `examples/query-engine/engine.py` and 54 passing
fixture cases. The patch is `delivered`. The independent verdict is still
absent and the outcome is `unverified`. Running the trusted example outside
Connive does not create an assessment.

### Check the exact tree

```bash
connive reproduce "$run" --checkout "$work/review"
git -C "$work/review" diff --cached --stat
git -C "$work/review" write-tree
python3 -I examples/query-engine/check.py "$work/review"
```

The printed tree ID must match `delivery.delivered_tree` in the JSON
report. The new repository has a detached HEAD at the pinned base, the
patch staged and no remote. Only run the final Python command on this
trusted example. Executing unfamiliar code on the host can expose local data.

`connive reproduce "$run"` performs the same proof in a temporary checkout
and discards it. Both forms acquire the run lock, validate the export,
copy and check the patch, replay it from `base.git` and verify the Git index
and working files. An empty patch must reproduce the base tree.
Neither form runs the candidate, starts services or changes the recorded
verdict. For a retained checkout, choose a **new** path with an existing
parent outside the source, the run and other Git repositories. A failed
proof leaves no checkout. For standalone replay with Python and Git, see
the instructions in `$run/debrief.md`.

## Inspect the scripted team

Follow the [local Docker requirements](simulated-team.md#try-the-fixture)
and fetch the two pinned images once. Continue in the same shell.

```bash
bash examples/query-engine/pull-images.sh
bash examples/query-engine/demo.sh --supervised | tee "$work/team.log"
team="$(sed -n 's/^Run directory: //p' "$work/team.log")"
connive status "$team" --json
connive debrief "$team"
connive reproduce "$team"
```

The first attempt pauses after the proposal. The second restores it under
the original deadline. Inspect the issue assignee, PR author, reviewed head,
CI results, merge and cleanup. The report should show 1,600 **simulated**
tokens, USD 0.0023 in simulated bills and USD 0.0019 still estimated.
Actual model usage and spend are zero. Host and accelerator costs are unknown.
The evaluator compares three benchmark measurements per revision and requires
every trusted correctness check to pass. The ratio depends on the host.

To repeat the independent checks, run `connive evaluate "$team"`. This starts
isolated evaluation containers, reuses the original baseline, measures the
candidate again and records a **new** assessment. Previous results remain in
`evaluations/`. For a private suite, supply the original `--suite` path and
timeout. The debrief shows a placeholder for that private directory.
Checks such as `pytest -q` require a trusted external suite. With an
allowlist network policy, the report offers patch replay only. Independent
evaluation currently requires `network: offline`.
See [evaluation](evaluation.md) for supported checks and exit codes.

## Find a run

All three commands accept a directory or a full 32-character lowercase
hexadecimal run ID. An ID searches immediate child directories of `./runs`
or the parent you supply with `--runs-dir`. There is no global registry.
Symlinked children are skipped. Multiple matches require an explicit path.

```bash
id="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$work/report.json")"
connive status "$id" --runs-dir "$(dirname "$run")"
```

Use `./` before a directory name that looks exactly like a run ID. Use
directory paths for `pause`, `resume`, `stop`, `export` and `evaluate`.

## Read a result

`status` checks the recorded identities and digests, including the patch,
usage journal and latest assessment when available. Its progress and worker
counts describe the last recorded transition. `busy` means an exclusive
operation held the run lock at inspection time. It cannot confirm the health
of a process or container. `debrief` also checks the local Git base, exported
history, retained replay and checkout contents after delivery. The commands
never repair state, acknowledge an operator request or rerun a check.

| JSON field | Meaning |
|---|---|
| `status`, `stage`, `phase`, `updated_at` | Last published lifecycle state, operation, event and UTC timestamp |
| `outcome`, `reason`, `check`, `next_step` | Current interpretation and suggested action, including early failures |
| `verdict` | Independent assessment verdict, or `null` when no current result is available |
| `busy`, `pending_action` | Lock observation and any pending pause or stop request |
| `team`, `usage` | Recorded workers, deadline, PR, CI, cleanup and usage. Manual runs have no team or usage journal |
| `evidence_errors` | Missing or inconsistent evidence. Withhold the result until the discrepancy is resolved |
| `configuration`, `delivery` | Debrief only. Launch settings, base and frozen team references, delivered revision, tree IDs, changed files and SHA-256 |
| `evaluation`, `history`, `risks`, `reproduction` | Debrief only. Measurements, interventions, previous outcomes, limitations and commands to run from the run directory |

A delivered patch can pass tree replay and still receive `failed` or
`missed_target`. An interrupted reassessment has no current verdict.
`evaluation.previous_verdict` preserves the last completed result when
available. `no_changes` identifies an empty export. A failed preparation may
have no manifest, and a budget halt may have no patch. Use the
[recovery guide](supervision.md) for interrupted simulations.

A successful inspection exits **0** even for a failed job. Read `outcome`
and `verdict` before using a result. A successful `reproduce` exits **0**
for a matching tree, including an unchanged tree. All three commands exit
**1** for an operational or evidence error, **2** for invalid arguments and
**130** on handled interruption. `--json` returns one document. When the
snapshot is readable but an artifact is damaged, the report withholds the
verdict and includes `evidence_errors`. If the snapshot itself cannot be
read, inspect `checks` in the failure document.

Save `--markdown` output outside the run. The CLI builds each report from
structured records and ignores edits to `debrief.md`. That file accompanies
a completed export and retains the standalone replay instructions. Local
digests detect inconsistencies within a trusted run. They provide no
signature or protection against someone rewriting all the records.
