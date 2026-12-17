# Connive

*Great minds plot alike.*

Connive is QuixiAI's open-source harness for teams of coding agents. Workers take
on tasks, share findings and review changes in a private development environment.
You can run one worker or a team using Codex, Claude Code, Copilot or Pi.

**Available today** — run [ProgramBench](tasks/programbench/README.md) or
[DeepSWE-Hard](tasks/deepswe/README.md), or explore the
[example project pack](tasks/software_project_example/README.md).

**In development** — give Connive a repository, a goal and a budget, then get a
local patch with independent checks and a cost report. The
[roadmap](connive-plan.md) describes the proposed CLI and project runner.

## Try it locally

From the repository root, use Python 3.11.4 or later to validate the example
and inspect the skills it enables. These commands need no model credentials
or running containers.

```bash
python3 -m skills check --skill-config tasks/software_project_example/skill_pack.py
python3 -m skills describe --skill-config tasks/software_project_example/skill_pack.py
```

For a live run, follow the [reproduction guide](REPRODUCE.md). It covers the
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
