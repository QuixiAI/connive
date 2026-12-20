# Connive

*Great minds plot alike.*

Connive is QuixiAI's open-source harness for teams of coding agents. Workers take
on tasks, share findings and review changes in a private development environment.

**Local projects** — The [project CLI](docs/projects.md) can run a
[live pair](#run-a-live-pair) on one selected file. One worker proposes a
change and the other reviews it. They use the same Chat Completions model
with separate prompts and a [shared budget](docs/supervision.md).
Connive [checks the patch independently](docs/evaluation.md) and keeps it local
for [inspection and replay](docs/reporting.md).

**Benchmarks** — The [benchmark runners](REPRODUCE.md) support Codex, Claude
Code, Copilot and Pi. See [ProgramBench](tasks/programbench/README.md),
[DeepSWE-Hard](tasks/deepswe/README.md) or the
[example project pack](tasks/software_project_example/README.md).

**In development** — native harness sessions for general repository tasks and
repeatable team-size experiments. The [roadmap](connive-plan.md) describes the milestones.

## Try it locally

From the Git checkout, use Python 3.11.4 or later and Git 2.31 or later on
Linux or macOS. Planning needs no model credentials, Docker or running services.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
connive --version
connive plan examples/query-engine/connive.yaml
connive plan examples/query-engine/connive.yaml --json
```

Choose a query-engine demo. Each uses a disposable repository.

| Demo | What it exercises | Requirements after installation |
| --- | --- | --- |
| [Offline](#offline-demo) | Export and replay a known optimization | Python and Git |
| [Scripted team](#exercise-the-team-workflow) | Protected Gitea review and isolated CI | Docker Compose |
| [Supervised team](#pause-and-resume-a-team) | Pause, resume and simulated spending | Docker Compose |
| [Live pair](#run-a-live-pair) | Model-generated edit, peer review and independent evaluation | Docker Compose and a model server |

### Offline demo

```bash
bash examples/query-engine/demo.sh
```

The demo creates a disposable query engine, runs `connive prepare`, commits a
known optimization and runs `connive export`. It then inspects the run, saves
a Markdown report and reproduces the patch in another checkout. The fixture
runs 54 correctness cases and prints throughput for both versions. The CLI
records this manual export as `delivered` with outcome `unverified` until
the independent evaluator runs.

For your own project, run `connive init` at its Git root, edit `connive.yaml`
and run `connive plan connive.yaml`. The [offline project guide](docs/projects.md)
covers preparation, export, policy checks and recovery.

### Inspect and reproduce a run

Use the run directory printed by any demo. These commands need no running services.

```bash
run=/path/to/connive-query.XXXXXXXX/run
connive status "$run"
connive debrief "$run"
connive debrief "$run" --json
connive reproduce "$run" --checkout "$(mktemp -d)/review"
```

`status` shows the last recorded progress. `debrief` explains the outcome,
review, costs, risks and next step, including for interrupted or failed jobs.
`reproduce` applies the patch to the pinned base and compares Git trees.
Omit `--checkout` for a disposable replay. The [inspection guide](docs/reporting.md)
covers run IDs, Markdown, JSON fields and rechecking correctness.

### Run a live pair

Start a local Linux Docker engine with Compose. On ARM, enable amd64
container support for Mattermost. From the installed checkout, validate
the [example profile](examples/query-engine/live.json) and build the images.
Neither step calls the model.

```bash
connive plan examples/query-engine/connive.yaml --live examples/query-engine/live.json
connive build
```

`connive build` downloads pinned images and builds the
[worker and database](connive/orchestration/images/Dockerfile) and
[shared board](core/board-service/Dockerfile) images. Repeat it when the
image sources change.

Start a [local Chat Completions server](docs/live.md#local-quick-start)
on the host at `127.0.0.1:18763` with the model name `connive-local`.
Leave it running in a separate terminal, then run the demo.

```bash
bash examples/query-engine/demo.sh --live
```

Connive generates `live/docker-compose.yml` inside the run directory and
manages Gitea, Mattermost, MySQL, the shared board, two workers and isolated
CI. Only the controller calls the model, once for the edit and once for
review. A rejected review or failed CI blocks the merge.

After a successful merge, Connive removes the team services and tests the
replayed patch against the original 54 cases and 1.30× throughput target.
Inspect `result.patch` and `evaluation.json` in the printed run directory.
The [live guide](docs/live.md) covers other repositories, hosted providers
and recovery after an interruption.

### Exercise the team workflow

With a local Linux Docker engine and Compose, fetch two pinned images once and
run the same example through a private Gitea pull request.

```bash
bash examples/query-engine/pull-images.sh
bash examples/query-engine/demo.sh --team
```

The demo measures a baseline before either worker starts. One worker claims
the mission and submits a change. The other reviews it and merges after CI
passes. After teardown, the evaluator checks the replay against the original
tests and compares throughput with the 1.30× target. See the
[simulation guide](docs/simulated-team.md) for the `connive run --evaluate`
workflow. No provider key is needed.

### Pause and resume a team

With the same images installed, try a run that pauses after the first proposal
and resumes under the original deadline.

```bash
bash examples/query-engine/demo.sh --supervised
```

The example accounts for 1,600 simulated tokens and USD 0.0042 across both
attempts. Actual model spend is zero. The [supervision guide](docs/supervision.md)
shows how to set a lower cap, use `pause`, `resume` and `stop`, and inspect
outstanding reservations after an interruption.

### Evaluate an existing export

Use the run directory printed by the offline demo. The evaluator requires
the Docker setup above and works without starting a team.

```bash
connive evaluate /path/to/run --json
```

The [evaluation guide](docs/evaluation.md) covers trusted scripts, private
checks and exit codes. A faster patch that fails correctness receives
`failed`. A correct patch below the target receives `missed_target`.

For a model-backed benchmark, follow the [reproduction guide](REPRODUCE.md). It covers the
Linux host, Docker Compose, model configuration, benchmarks and scoring.
Live runs can incur model charges. If you're upgrading an existing deployment,
read [Moving to Connive](REPRODUCE.md#moving-to-connive) before launching.

## How workers collaborate

In a live project run, the first worker claims an issue in Gitea, opens a
pull request and posts the commit ID in Mattermost and on the shared board.
The reviewer checks both messages against the proposed commit before reviewing
the change. Each worker uses its own account.

In benchmark teams, each worker also has a workspace and event queue. A worker
can retire while the rest of the team continues with its shared history.

![Workers gather context, claim work, act, verify and merge through shared services](demo/loop.png)

| Start here | What you'll find |
|---|---|
| [Core](core/README.md) | Worker runtimes, routers, identity, board, model proxy and stack generation |
| [Skills](skills/README.md) | Instructions and event handlers for coordination, review and evaluation |
| [Tasks](tasks/README.md) | Benchmark runners, task definitions and the example project workflow |
| [Roadmap](connive-plan.md) | Implementation order, acceptance tests and scaling experiments |

## Contributing

Read the [contribution guide](REPRODUCE.md#contributing) for local checks.
Use [QuixiAI/connive issues](https://github.com/QuixiAI/connive/issues) for
bugs and feature requests. Report vulnerabilities [privately](SECURITY.md).

## License and attribution

Connive is an independent fork of **Agensh** by Microsoft Corporation.
The [MIT license](LICENSE) preserves the original copyright and permission notice.
The shared board builds on [DeLM](https://github.com/yuzhenmao/DeLM).

The [original paper](https://arxiv.org/abs/2609.26781) and
[pinned source revision](https://github.com/QuixiAI/connive/tree/b1b4a11e67d5dae759240b56c2babbbbf1344f73)
document the upstream research. The [1,024-worker replay](demo/team-replay-1024.gif),
[Pandoc results](demo/pandoc_results.png) and comparisons by
[token budget](demo/pareto-mean.svg) and [elapsed time](demo/pareto-time.svg)
show those historical experiments.
