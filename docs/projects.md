# Offline projects

The CLI uses the bundled software project pack on a local Git commit. It can
validate the plan, render the worker instructions, CI workflow and Compose
template, prepare a private checkout and export a replayed patch. The commands
in this guide never launch Docker, call a model, execute the project's
verification commands or publish a branch. To run checks and a real internal
PR with two scripted workers, see [simulated teams](simulated-team.md).
For a model-backed proposal and review, see [live teams](live.md).
For progress, costs and a separate replay, see [inspect a run](reporting.md).
To grade a completed export separately in Docker, follow the
[independent evaluation guide](evaluation.md).

## Install and plan

Use Linux or macOS, Python 3.11.4 or later and Git 2.31 or later. Start in the
Connive checkout. The wheel includes the pack, skills, harness settings and
template generator. PyYAML is the only additional Python runtime dependency.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
connive --help
connive --version
connive plan examples/query-engine/connive.yaml
connive plan examples/query-engine/connive.yaml --json
```

In another local repository with at least one commit, run `connive init`,
review the generated `connive.yaml` and run `connive plan connive.yaml`.
`init` uses exclusive creation and leaves an existing file or symlink alone.
An optional argument names the file to create.

## Reproduce an optimization without workers

Run `bash examples/query-engine/demo.sh` at the Connive root. The script creates a
small repository in a new temporary directory and leaves it there for inspection.
It replaces repeated scans with one pass that adds the values for each key.
The script explicitly runs the original correctness checks and benchmark against
the replayed implementation. Both use the trusted fixture outside the team checkout.
Only run those Python commands on code you trust.

To perform the same steps manually using this Connive checkout as the source,
run the following from its root. Keep the installed environment active.

```bash
config=examples/query-engine/connive.yaml
run="$(mktemp -d)/run"
connive plan "$config"
connive prepare "$config" --run-dir "$run"
python3 -I examples/query-engine/optimize.py "$run/_seed"
git -C "$run/_seed" -c user.name=Fixture -c user.email=fixture@example.org \
  -c commit.gpgSign=false -c core.hooksPath=/dev/null \
  commit -qm "Index totals by key" -- examples/query-engine/engine.py
connive export "$run" --json
connive status "$run"
connive debrief "$run"
review="$(mktemp -d)/candidate"
connive reproduce "$run" --checkout "$review"
python3 -I examples/query-engine/check.py "$review"
python3 -I examples/query-engine/benchmark.py
python3 -I examples/query-engine/benchmark.py "$review"
```

For another repository, change `config` and replace the fixture steps with
your own edits and commits on `_seed/main` (the `main` branch of `_seed`).
`prepare` rebuilds the plan and pins the chosen revision. Use a new directory
outside the source. It must have space for the base history, team checkout,
temporary export, delivered checkout and replay. Source branches, remotes,
index and uncommitted edits stay where they are. The source can go offline
after preparation. Shallow clones keep only the locally available history.

`export` requires clean, committed team work descended from the seed. It
freezes the team commit in a separate Git repository, invokes the pack's
export hook with `delivery_enabled=false` and verifies the only removal is the
generated workflow. The shared DeepSWE diff writer generates a binary-safe patch
against the original base. Connive applies it to a fresh detached checkout,
stages the result and compares the resulting Git tree ID to the delivered tree.
An empty change produces `no_changes` and a zero-byte patch. A nonempty
`delivered` result confirms exact replay. Correctness still needs separate tests.

## Run records

Both `prepare` and `export` support `--json`. The run directory is private to
the operator. Keep it in place while the run is active. Only change files in
`_seed` and avoid concurrent edits during export.

| Path | Contents |
| --- | --- |
| `manifest.json` | Resolved plan, run ID, base and seed commits and trees, rendered checksums and preparation digest |
| `state.json`, `events.jsonl` | Current status and append-only transition history, including the frozen commit and failures |
| `base.git`, `_seed/` | Private base and writable team repository, with no remote to the source |
| `prepare.json`, `.seed_git`, `brief_vars.json` | Project pack metadata, local seed location and task variables |
| `compose.env`, `compose.yaml`, `prompts/`, `shared/` | Generated environment fragment, template and worker instructions for inspection |
| `_deliver/`, `replay/` | Workflow-free delivery and fresh checkout with the verified patch staged |
| `delivery.json`, `result.patch`, `debrief.md` | Base, integrated and delivered commits and trees, replay tree, changed paths, SHA-256, patch bytes, launch policy and standalone reproduction instructions |

Only [scripted team runs](supervision.md) add `scenario.json` and a
`usage.jsonl` journal. They also record the team and actual Compose profile
as those stages begin. Leave the entire team run, including `_seed`, under
controller ownership. The manual preparation and export workflow has no
worker requests or model charges to record.

For a portable handoff, take `result.patch` and the recorded `base_sha` to
another clean checkout of that commit. Verify the digest, use
`git apply --index --binary --whitespace=nowarn /path/to/result.patch` for a
nonempty patch and compare `git write-tree` with `delivered_tree`. Review the
contents before sharing anything. The run itself contains private Git history.

### Recovery and boundaries

Failures and handled interruptions are recorded when the run directory is
writable. After a failed preparation use a new directory. For a failed export,
fix the reported issue and retry `connive export "$run"`. Once the head is
frozen, retries require that same commit. Connive refuses to replace existing
delivery files. After a hard kill, check `state.json` and `events.jsonl` and
keep any partial files for inspection. Start a new run if the old one has
partial output. Only `delivered` or `no_changes` marks a completed export.

The CLI blocks edits to internal CI paths, `.gitea/CODEOWNERS`, `.connive/`,
`.env`, `.env.*`, `*.key` and `*.pem`. It also withholds patches containing
common token and credential patterns, including deleted lines and context.
These checks cannot identify arbitrary secrets in text, binary data or history.
Keep private material out of commits. The local
checkout is for trusted scripted edits. Running untrusted code will require
the live runner's isolation and a separate evaluator.

## Project configuration

Use the [query engine configuration](../examples/query-engine/connive.yaml) as
a starting point. Use only public, single-line values. Unknown options, duplicate
keys, YAML aliases and invalid types fail validation.

| Field | Accepted value |
| --- | --- |
| `repository` | Required local Git working tree root, relative to the configuration file or absolute |
| `revision` | Local commit, branch or tag. Defaults to `HEAD`. Quote numeric revisions |
| `goal` | Required instructions for the team |
| `team.harness`, `team.workers`, `team.coordination` | `codex` (default), `claude`, `copilot` or `pi`. From 1 to 512 workers, default 2. Only `peer` coordination |
| `team.harness_version`, `team.model`, `team.reasoning_effort` | Optional exact release, model identifier and effort. Defaults use bundled settings and `high` effort. The JSON plan records the resolved values |
| `limits.duration` | Positive duration with `s`, `m` or `h` units resolving to whole seconds. Defaults to `1h` |
| `limits.max_model_tokens`, `limits.budget_usd` | Positive integer token count and positive dollar amount. Use a decimal that survives YAML conversion exactly, with up to 12 fractional places. Defaults to 1,000,000 and USD 15 |
| `verification.tests` | Required command or nonempty list of commands, relative to the Git root |
| `verification.benchmark`, `verification.metric`, `verification.target_ratio` | Supply all three or omit them. Command, metric name and positive multiplier relative to baseline. Higher is better |
| `network` | `offline` by default. `allowlist` renders the inherited restricted proxy with no extra domains. Open egress is rejected |
| `delivery` | `local` only, also the default |

The example's test command checks 54 cases against a reference implementation.
The benchmark reports the median of seven timed samples of a fixed, seeded
workload. The timer includes the request and response between processes.
Wall-clock results depend on the host. Planning and export leave scoring
to the independent evaluator.

```bash
python3 examples/query-engine/check.py
python3 examples/query-engine/benchmark.py
```

## Reading a plan

A successful plan pins the source commit and tree, excludes local edits, imports
history into a private temporary repository and invokes the pack's `prepare`
hook. It checks the rendered settings against the requested policy, including
worker and router counts, prompts, required checks, proxy settings and internal
networks. The temporary directory is discarded. `--json` emits one document
with the resolved settings, checks and SHA-256 digests of the rendered files.
To pin another invocation to the same commit, put `base_sha` in `revision`.

- `passed` describes an offline check that ran successfully.
- `skipped` identifies unavailable evidence. Runtime checks include image and
  provider availability, pricing, resource capacity and a dedicated CI daemon.
  Custom Git filters also disable the informational dirty-tree check.
- `failed` reports the first blocking problem. Fix it and plan again.

Exit status is 0 on success, 2 for input or initialization errors, 1 for
preflight or filesystem failures and 130 on interruption.

During planning the requested time, token and dollar limits are **unenforced**. Credentials and
provider routes are unnecessary. Worker prompts contain placeholders for live
service IDs. Compose is a template that requires a dedicated CI daemon and
other runtime settings. The CLI rejects known host socket paths. A live runner
will need to verify effective isolation before launch.

Keep secrets out of project files, goals and command text. The CLI ignores
ambient credentials, skips provider lookups and rejects common credential
formats. Public inputs are copied into generated material. Treat the source
and its full Git history as private data.

## Development checks

Run these from the Connive root after installation. Reinstall after changes
to exercise the current wheel.

```bash
python3 -m skills check --skill-config tasks/software_project_example/skill_pack.py
python3 -m skills describe --skill-config tasks/software_project_example/skill_pack.py
python -m unittest discover -s tests -v
```
