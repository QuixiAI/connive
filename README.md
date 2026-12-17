# Connive

*Great minds plot alike.*

Connive is QuixiAI's open-source harness for teams of coding agents. Workers take
on tasks, share findings and review changes in a private development environment.
You can run one worker or a team using Codex, Claude Code, Copilot or Pi.

**Available today** — plan a local project, [run two scripted workers](docs/simulated-team.md),
[test a shared budget and recover interrupted runs](docs/supervision.md)
and [independently evaluate the patch](docs/evaluation.md) without inference. You can also run
[ProgramBench](tasks/programbench/README.md) or
[DeepSWE-Hard](tasks/deepswe/README.md), or explore the
[example project pack](tasks/software_project_example/README.md).

**In development** — give Connive a repository, a goal and a budget, then get a
team-produced patch with independent checks and a cost report. The
[roadmap](connive-plan.md) describes the project runner.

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
bash examples/query-engine/demo.sh
```

The demo creates a disposable query engine, runs `connive prepare`, commits a
known optimization and runs `connive export`. It verifies the replay against
54 correctness cases and prints throughput for the original and replayed code.
It leaves the patch and reproduction instructions in the printed run directory.

For your own project, run `connive init` at its Git root, edit `connive.yaml`
and run `connive plan connive.yaml`. The [offline project guide](docs/projects.md)
covers preparation, export, policy checks and recovery.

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

Workers claim tasks in Gitea, coordinate in Mattermost and record findings on
a shared board. Each worker has its own identity, workspace and event queue.
A worker can retire while the rest of the team continues with its shared history.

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
