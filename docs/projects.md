# Offline projects

The CLI uses the bundled software project pack on a local Git commit. It can
validate the plan, prepare a disposable seed and render the worker instructions,
CI workflow and Compose template. It never launches Docker, calls a model,
runs repository commands or publishes a branch.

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
| `limits.max_model_tokens`, `limits.budget_usd` | Positive integer token count and positive dollar amount. Defaults to 1,000,000 and USD 15 |
| `verification.tests` | Required command or nonempty list of commands, relative to the Git root |
| `verification.benchmark`, `verification.metric`, `verification.target_ratio` | Supply all three or omit them. Command, metric name and positive multiplier relative to baseline. Higher is better |
| `network` | `offline` by default. `allowlist` renders the inherited restricted proxy with no extra domains. Open egress is rejected |
| `delivery` | `local` only, also the default |

The example's test command checks 54 cases against a reference implementation.
The benchmark reports the median of seven timed samples of a fixed, seeded
workload. Wall-clock results depend on the host. The target is an input to
the plan. No score is assigned.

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

The requested time, token and dollar limits are **unenforced**. Credentials and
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
