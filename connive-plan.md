# Connive · The plot

*Great minds plot alike.*

**QuixiAI/connive** gives one person a way to direct a team of coding agents, set limits on what they can do and spend, and inspect the evidence behind the result. Our first deliverable is a local patch that a maintainer can review. Our longer-term goal is a research and engineering team that can keep working across sessions and learn when extra hands are worth paying for.

**Status — proposed roadmap.** The starting point is [Agensh 1.5 at b1b4a11](https://github.com/QuixiAI/connive/tree/b1b4a11e67d5dae759240b56c2babbbbf1344f73). The Connive commands, defaults and milestones below describe work to build. The inherited [reproduction guide](REPRODUCE.md) covers what runs today.

## The first job

A maintainer wants a faster query engine. They can describe a workload and run the tests, but they don't know which optimization will work. They give Connive one repository, one goal and a budget.

```yaml
# Proposed connive.yaml for a sample repository
repository: ./query-engine
goal: Increase throughput by at least 30% without changing query results.
team:
  harness: codex
  workers: 4
  coordination: peer
limits:
  duration: 2h
  max_model_tokens: 1000000
  budget_usd: 30
verification:
  tests: pytest -q
  benchmark: python benchmarks/throughput.py
  metric: queries_per_second
  target_ratio: 1.30
delivery: local
```

```bash
connive init
connive plan connive.yaml
connive run connive.yaml
connive status <run-id>
connive debrief <run-id>
```

`plan` resolves the input commit, shows the limits and permissions, and checks the environment without calling a model. The operator selects a model and credentials through a local profile. The run records the resolved model and settings, never the secret.

One worker profiles the hot path. Another explores caching. A third finds a cheaper join order. A fourth tests edge cases. The workers choose their own tasks and post what they learn. If caching returns stale data, the team records the failing case so the next worker can avoid repeating the mistake.

The maintainer gets a patch, a comparison against the original commit, test results, spend, failed approaches and unresolved risks. A 22% improvement with passing tests is useful evidence and a **missed target**. A 40% improvement with a correctness regression fails. No change leaves the machine through a push or pull request by default.

## What we inherit and what we own

Connive is an independent, MIT-licensed fork. Keep the original Git history, [license and copyright notice](LICENSE), acknowledge Agensh in the README and use QuixiAI branding. We own the roadmap and release process. We can selectively adopt useful upstream changes without depending on upstream acceptance. Preserve a reproducible Agensh baseline so we can tell whether our changes help.

| Area | Already in the fork | Connive's work |
|---|---|---|
| Team execution | [Docker workers, per-worker routers and identities](core/README.md), with Codex, Claude Code, Copilot and Pi adapters | Package a single-host installation, diagnose missing dependencies and manage complete runs |
| Collaboration | Gitea issues and pull requests, Mattermost channels and a [shared board](core/board-service/README.md) that survives worker turnover | Give the operator one place to direct work, then carry vetted findings between runs |
| Project workflow | [Example project pack](tasks/software_project_example/README.md) with repository import, CI, peer review, protected paths, owner digests and delivery hooks | Supply its missing runner, set explicit policies and verify before publishing |
| Budgets | [Proxy metering](core/proxy/README.md) and configurable token limits | Account for cached tokens, provider prices, tests and final evaluation. Stop or pause predictably |
| Team sizing | Configured worker counts, replacement on retirement and [optional duplicate-claim reduction](skills/library/adaptive_n_agent.py) | Measure the effect of changing team size, then add and drain workers when justified |
| Experiments | [ProgramBench and DeepSWE-Hard](REPRODUCE.md) runners and scoring | Support user-defined tasks, independent checkpoints and comparisons of quality, time and cost |

These capabilities live in different task configurations. For example, the software project pack registers peer review, but a maintainer must choose the paths that require it. The benchmark packs have different defaults. The effective configuration belongs in every run report.

## Architecture and authority

Start on a dedicated Linux host with Docker Compose. Keep the inherited `core/`, `skills/` and `tasks/` usable. Put the new Python CLI, project runner, evaluators and experiment code under `connive/`. The dashboard can consume the same run records once the command-line workflow is stable.

```mermaid
flowchart TD
    H["Operator"] --> P["Goal, checks and limits"]
    P --> R["Project runner"]
    R --> W["Agent team"]
    W <--> B["Issues, chat and shared board"]
    W --> G["Integrated Git commit"]
    G --> E["Independent evaluator"]
    E --> L["Run history and costs"]
    R --> L
    L --> D["Debrief and local patch"]
    D --> H
    L --> S["Optional scaling policy"]
    S --> R
```

- **The operator** sets the objective, permissions, acceptance checks, time and spending limits. Only the operator can expand those limits or authorize publication.
- **The runner** controls credentials, worker count, resource reservations, stop conditions and cleanup. Agents can propose a change to policy. The runner enforces the policy the operator approved.
- **Workers** find work, claim issues, test changes on branches and integrate through the internal review process. They can hand off unfinished work or retire after publishing evidence.
- **The evaluator** measures a pinned commit in a clean environment. It gets its checks from a trusted source outside the team's writable checkout. Agent-written tests are valuable additional evidence.

Keep peer coordination as the baseline. Later, offer a lead agent as the human's point of contact. It can plan before other workers wake, route dependencies, summarize disagreements and ask for decisions. Compare this with peer teams on the same tasks before making it the default.

## The first engineering milestone

**Build the missing project runner.** Start with [the lifecycle functions](tasks/software_project_example/skill_pack.py). Adapt the service startup, clock, worker scheduling, archival and teardown from [`TeamAttempt`](tasks/deepswe/scripts/attempt.py). The [DeepSWE subclass](tasks/deepswe/scripts/runner.py) shows where repository seeding and submission handling belong. Keep its benchmark-specific assumptions out of the new project interface.

1. **Preflight.** Validate the configuration, resolve the base SHA, check available resources, model route, price table, CI isolation and required commands. Run the baseline checks. Refuse to claim a speedup if the baseline is invalid.
2. **Prepare.** Import a clean copy of the selected commit. Call `prepare`, consume its `compose.env` and place its rendered prompts first. Render the [team stack](core/tools/README.md). Start the internal services and seed Gitea from `.seed_git` before workers wake.
3. **Run.** Create issue #1 for the mission, start the clock and hooks, then wake the workers. Set the runtime URLs and output directory. Record the active worker count, usage, claims, reviews and changes to the internal main branch. Keep the upstream revision fixed during measured runs.
4. **Supervise.** Honor owner stop requests, deadlines, token exhaustion and cancellation. Provide `pause`, `resume` and `stop`. Persist enough state to recover after a crash without duplicating workers, losing spend or restarting the clock.
5. **Freeze and verify.** Stop workers, pin the integrated head and call `export` with `delivery_enabled=false`. The example's `evaluate` needs the exported checkout. Run it against that exact revision with held-out checks and a separate evaluation allowance. Missing checks yield an unverified result.
6. **Debrief and clean up.** Save a local patch or bundle, the run manifest, event history, evaluation output and redacted logs. Reconcile usage and tear down services even on failure. A later, explicit publish step can open a draft PR from the reviewed, verified revision.

**First acceptance test.** A contributor can run two workers on a disposable repository, inspect an internal PR and apply the exported patch to the pinned base in a fresh checkout. Independent tests reproduce the reported outcome. The original checkout and remote stay untouched. Repeat with a failing check, exhausted budget and interrupted runner. Each case must leave an accurate report and no orphan workers.

## Rules of engagement

The inherited [example configuration](tasks/software_project_example/skill_pack.py) defaults to four workers, two hours, no token ceiling and upstream delivery enabled. Its automatic network choice can allow open access. Connive must set its own defaults explicitly.

| Risk | Proposed control |
|---|---|
| A worker can influence its own grade | Protect CI policy and benchmark definitions. Keep hidden fixtures out of worker mounts. Recheck the exported patch independently |
| A workflow can control the host | Give Actions a dedicated, isolated Docker daemon via `ACT_RUNNER_DOCKER_SOCKET`. Refuse the host socket. Use a disposable host for untrusted repositories |
| Sensitive data leaves the project | Default to restricted egress, scope credentials to each service and show the model destination before launch. A local runner can still send code to a hosted model |
| An agent impersonates a peer | The current board trusts a supplied member name inside the team network. Authenticate worker sessions before relying on board identities for attribution. Verify privileged decisions through a separate operator channel |
| Concurrent calls exceed the budget | Reserve worst-case request costs before dispatch, release unused reservations and reconcile actual bills. If prices or usage are unavailable, pause metered work under a dollar cap. Account for final evaluation separately within the overall limit |
| The team gets stuck doing paperwork | Track duplicate claims, repeated approvals, time waiting for reviews and time since the last verified improvement. Escalate persistent stalls with the evidence needed for a decision |

The initial dollar cap covers model calls, including any model-assisted checks. Report host and accelerator consumption separately. Show unknown costs explicitly. Never label an estimate as a settled bill.

## The experiment that earns the next worker

The research question comes from [Anthropic's scaling report](https://www.anthropic.com/institute/scaling-agents). **How much sooner does a larger team reach the same verified result, and what does that time saving cost?** We can reproduce the method on public tasks. Anthropic's private workloads and internal performance figures remain outside the scope of this replication.

Start with the query-engine example, an independently scored coding task and a task with tightly coupled changes. Include work where we expect parallelism to fail. First run the inherited smoke tests and record an unmodified Agensh result where the task supports it. Use the same Connive execution path for one worker and many.

### Proposed first comparison

| Workers | Maximum elapsed time | Maximum worker-hours |
|---:|---:|---:|
| 1 | 8 hours | 8 |
| 2 | 4 hours | 8 |
| 4 | 2 hours | 8 |
| 8 | 1 hour | 8 |
| 16 | 30 minutes | 8 |

A full study with three repetitions across the five sizes allows up to **120 worker-hours per task**, before separate evaluation overhead. Show the planned cost and require an explicit experiment budget. Start with a short pilot using one, two and four workers. The proposed CLI would let the operator preview the full matrix before launching it.

```bash
connive experiment connive.yaml --teams 1,2,4,8,16 --worker-hours 8 --repeats 3 --dry-run
```

The experiment matrix overrides the example's worker count and duration. Per-run spending limits still apply. Require a separate ceiling for the entire study.

- **Fix the comparison.** Pin the source, container images, harness, model, reasoning settings, prompts, evaluator and hardware allocation. Start each trial from clean state, randomize run order and repeat each size at least three times. Record setup time, rate limits and actual worker-seconds, including additional agent roles.
- **Measure progress.** Define the target before launch. Snapshot the integrated commit at fixed intervals, record elapsed time and cumulative usage, and score snapshots with the same independent evaluator. Repeat timing-sensitive benchmarks under controlled load. Keep final holdout results separate from feedback workers can see.
- **Report misses.** Report the fraction that reached the target, time to first verified success, final quality, total spend, human interventions and failed runs. Show uncertainty. A timeout tells us the target was still unmet at the cutoff. Never count it as a success at the deadline.
- **Separate the questions.** Equal worker-hours do not guarantee equal cost. Run additional comparisons at fixed dollar budgets and fixed deadlines. Compare one agent, independent attempts with the best verified result selected, collaborating peers and a lead with workers. Change one factor at a time.

For a fixed target and task, fit the following scaling relationship across team sizes.

$$
T(N) = W / N^{\lambda}
$$

Here, $T(N)$ is time to target with $N$ workers and $W$ is a fitted task constant. If four times the workers halve the time, $\lambda = 0.5$. Report a range and the raw observations. If too few teams reach the target, report completion rates and withhold the estimate. If setup dominates, also fit $T(N) = t_0 + W / N^{\lambda}$. Keep adaptive runs separate from fixed-size fits.

[Microsoft's Agensh 1.5 experiments](https://agens-harness.github.io/project/v1-5/) provide a comparison for cost and performance. [Modal's public runs](https://huggingface.co/datasets/junlinw/autoresearch-solo-vs-forum) give us timestamped submissions for testing the analysis before paying for new trials.

## From a run to a standing team

**Adaptive staffing.** Start with recommendations in the debrief. Use past trials to estimate the benefit of adding workers for similar tasks. Later, let the runner try small, bounded increases when independent work is ready and the evaluator can keep up. Drain workers after handoff when duplicate effort, review queues or cost rise without progress. Require a cooldown between changes. Log the reason, prediction and outcome of every decision. A single worker is a valid optimum. Enable automatic changes only after they beat fixed teams on held-out tasks under the same limits.

**Shared memory.** Store a finding with its hypothesis, repository revision, evidence, outcome, author and scope. Include failed attempts and contradictory results. Keep proposals distinct from verified findings. Revalidate stale results after code or environment changes. Cross-project sharing requires an explicit policy.

**Operator dashboard.** Show the goal, best verified result, remaining budget, active workers, blocked decisions and a timeline linking claims to commits, tests and costs. Provide pause, stop and review controls. Avoid inventing a percentage complete for open-ended work.

**Research teams.** Once repository runs are reliable, generalize a task to an objective, permitted tools, a workspace, a scorer and an artifact. Start with a reproducible optimization experiment. Add project queues, shared compute reservations and multi-host execution when measurements show a single host has become the bottleneck.

**Improving Connive with Connive.** Let a team propose a better prompt, coordination rule, tool or scheduler. Compare the candidate against the current release on held-out workloads with matched budgets. Keep both successful and negative results. Require maintainer review before adoption. The proposing team cannot change the judge, permissions or budget.

## Release order

| Milestone | What a contributor can demonstrate |
|---|---|
| 0 · Preserve the baseline | Document the fork, installation and provenance. Validate the example pack and record a small unmodified benchmark run |
| 1 · Run a repository | A one-host CLI completes the two-worker acceptance test, including failure and recovery paths, with local-only delivery |
| 2 · Measure scaling | A repeatable experiment produces score curves, time-to-target estimates, costs and a downloadable record of every attempt |
| 3 · Direct a team | An operator can steer a running project, compare lead and peer modes, inspect evidence and approve a specific revision for delivery |
| 4 · Adapt the team | A bounded controller earns its place against fixed teams. Compare model choices and mixed-provider roles separately |
| 5 · Keep learning | Multiple projects reuse scoped findings, schedule recurring investigations and propose verified improvements to Connive itself |

**The first implementation pull request** should add a tiny deterministic fixture, a sample configuration and a no-inference preflight test. Exercise the existing pack validator with the command below, render an isolated project, and prove that the selected goal, checks, limits and local-only delivery settings reach the runner. Then wire up two real workers.

```bash
python3 -m skills check --skill-config tasks/software_project_example/skill_pack.py
```

The simplest test of Connive is whether a maintainer can take the patch away, reproduce the improvement and tell what it cost.
