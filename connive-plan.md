# Connive · The plot

*Great minds plot alike.*

**Give Connive a goal, a repository and a budget.** A maintainer should get a local patch they can apply, independent evidence of what changed and an account of what it cost. If the team misses the target, the report should explain why and preserve useful work.

Build a reliable way to run one job first. Then measure when collaboration pays off, give the operator more control and use the evidence to decide how to staff future jobs. The long-term goal is a research and engineering team that learns across sessions.

**Status — PRs 1–6 and a live two-worker path.** The [offline project CLI](docs/projects.md) implements `init`, `plan`, `prepare` and `export` on top of [the upstream baseline at b1b4a11](https://github.com/QuixiAI/connive/tree/b1b4a11e67d5dae759240b56c2babbbbf1344f73). The [two-worker runner](docs/simulated-team.md) adds `run --simulate`, with scripted decisions, a private Gitea review, isolated CI and local patch replay. The [independent evaluator](docs/evaluation.md) checks a completed export or measures the baseline before team startup with `--evaluate`. [Supervision](docs/supervision.md) adds shared reservations, simulated billing, pause, stop and recovery under the original deadline. [Reporting](docs/reporting.md) adds `status`, `debrief` and `reproduce` for local runs. The [live runner](docs/live.md) adds a Chat Completions implementer and reviewer, shared reservations, Mattermost and the board for a single selected file. Native project harness sessions and later milestones remain proposals. The [reproduction guide](REPRODUCE.md) covers the existing benchmark stacks.

## Release order

Preserve the upstream baseline alongside the first two pull requests. Document the fork, installation and provenance, validate the example pack and record a small unmodified benchmark run before comparing performance.

| Phase | First implementation | What a contributor can demonstrate |
|---|---|---|
| 1 · Run a repository | PRs 1–6 | Two workers produce a local patch. A maintainer reproduces the result and can account for failed or interrupted runs |
| 2 · Measure collaboration | PR 7 | Compare solo, independent and collaborating workers on the same tasks with recorded time, quality and cost |
| 3 · Direct a team | PR 8 | Steer a live run, inspect decisions and approve a specific revision. Compare an optional lead with peer coordination |
| 4 · Adapt the team | After fixed-team trials | Show on held-out tasks when changing team size improves results under the same limits |
| 5 · Learn across runs | After reliable verification | Reuse scoped findings across projects and independently test proposed improvements to Connive |

### First eight pull requests

| PR | Deliverable | Acceptance test |
|---|---|---|
| 1 | Configuration, fixture and preflight | Validate the pack and render a disposable project without inference. Assert the effective goal, checks, worker count, limits and local-only policy |
| 2 | Repository preparation and delivery | Replay a generated patch on the pinned base and match the delivered Git tree. Cover correct, incorrect and unchanged fixtures without workers |
| 3 | Project runner | Two workers open, review and merge an internal PR on the disposable repository. Record the integrated commit and stop the stack |
| 4 | Independent evaluator | Detect a regression despite a faster benchmark. Distinguish a missed target, missing evidence and an unchanged result |
| 5 | Budgets and supervision | Race concurrent requests against a cap, exhaust the budget and interrupt the runner. Recover without duplicate workers, lost spend or a reset deadline |
| 6 | CLI and debrief | A contributor can plan, run, inspect and reproduce a job from the command line using only the documented setup |
| 7 | Experiment harness | Repeat a one-, two- and four-worker pilot and reproduce the comparison from saved attempts, including failures |
| 8 | Operator controls | Change direction during a run, verify enforcement of the new policy and trace a delivery approval to one verified revision |

**Reproduce PRs 1 and 2.** After installing the CLI, run the validator and local fixture.

```bash
python3 -m skills check --skill-config tasks/software_project_example/skill_pack.py
bash examples/query-engine/demo.sh
python3 -m unittest discover -s tests -v
```

The offline tests use a local repository in place of Gitea. They cover a scripted optimization, a wrong change and an unchanged tree. The CLI compares delivered and replayed tree IDs. Separate fixture tests check correctness.

**Reproduce PRs 3–6.** With a local Docker engine, download the two pinned images once. The [runner walkthrough](docs/simulated-team.md) explains how to inspect the review, merge and assessment after shutdown. The supervised example pauses after the proposal and resumes the same job.

```bash
bash examples/query-engine/pull-images.sh
bash examples/query-engine/demo.sh --team
bash examples/query-engine/demo.sh --supervised
python3 -m unittest tests.docker_integration -v
python3 -m unittest tests.docker_evaluation -v
python3 -m unittest tests.docker_supervision -v
```

Each demo saves a report and reproduces the patch in a new checkout. Follow the [inspection walkthrough](docs/reporting.md) to inspect the private PR, original and replayed tree IDs, independent verdict and budget history.

**Repeat with two live workers.** Follow the [live setup](docs/live.md) to start a local Chat Completions server. The integration test starts its own deterministic HTTP fixture. The demo uses the model server for both decisions.

```bash
connive build
python3 -m unittest tests.docker_live -v
bash examples/query-engine/demo.sh --live
```

## Phase 1 · Run a repository

A maintainer wants a faster query engine. They can describe a workload and run the tests, but they don't know which optimization will work. They give Connive one repository, one goal and a budget.

```yaml
# Proposed connive.yaml for a sample repository
repository: ./query-engine
goal: Increase throughput by at least 30% without changing query results.
team:
  harness: codex
  workers: 2
  coordination: peer
limits:
  duration: 1h
  max_model_tokens: 1000000
  budget_usd: 15
verification:
  tests: pytest -q
  benchmark: python benchmarks/throughput.py
  metric: queries_per_second
  target_ratio: 1.30
network: offline
delivery: local
```

```bash
connive init
connive plan connive.yaml
connive prepare connive.yaml --run-dir /path/to/new-run
# Make and commit a local change in /path/to/new-run/_seed
connive export /path/to/new-run
connive evaluate /path/to/new-run --json
# Alternatively, run a scripted team in a fresh directory
connive run connive.yaml --simulate scenario.json --run-dir /path/to/team-run --evaluate
# While the simulation is active, request a pause from a second terminal
connive pause /path/to/team-run
# After the original process exits with code 8
connive resume /path/to/team-run
connive status /path/to/team-run
connive debrief /path/to/team-run --json
connive reproduce /path/to/team-run --checkout /path/to/new-checkout
```

`plan` resolves the input commit, shows the limits and permissions, and checks the environment without calling a model. Choose `--simulate` for scripted work or `--live` with an operator profile for a model-backed pair. The controller reads any hosted provider key from the environment. The run records the resolved model and settings, never the secret. Planning can show a requested limit before the runner supports it. Launch must refuse any limit it cannot enforce.

In a future live run, one worker profiles the hot path and tries a cheaper join order. The other explores caching and tests edge cases. The workers choose their own tasks, review each other's changes and post what they learn. If caching returns stale data, the team records the failing case so the next worker can avoid repeating the mistake.

A future live debrief might summarize a successful run like this. The current [scripted walkthrough](docs/reporting.md) reports actual model spend of USD 0 and labels simulated usage separately.

```text
Outcome          Verified success
Throughput       12,450 → 17,181 queries/sec (+38%, target +30%)
Correctness      184/184 checks passed
Team             2 workers, 42m 18s elapsed
Model cost       $8.42 estimated against a $15 cap
Patch            runs/001/result.patch
Report           runs/001/debrief.md
```

The report includes failed approaches and unresolved risks. A 22% improvement with passing tests is a **missed target**. A 40% improvement with a correctness regression **fails**. Missing checks or an invalid baseline leave the improvement **unverified**. Record an unchanged tree explicitly. No change leaves the machine through a push or pull request by default.

### What we inherit and what we own

Connive is an independent, MIT-licensed fork maintained by QuixiAI. Keep the original Git history, [license and copyright notice](LICENSE) and [attribution](README.md#license-and-attribution). We own the roadmap and release process. We can selectively adopt useful upstream changes and compare them against the pinned baseline.

| Area | Already in the fork | Connive's work |
|---|---|---|
| Team execution | [Docker workers, per-worker routers and identities](core/README.md), with Codex, Claude Code, Copilot and Pi adapters | Package a single-host installation, diagnose missing dependencies and manage complete runs |
| Collaboration | Gitea issues and pull requests, Mattermost channels and a [shared board](core/board-service/README.md) that survives worker turnover | Give the operator one place to direct work, then carry vetted findings between runs |
| Project workflow | [Example project pack](tasks/software_project_example/README.md) with repository import, CI, peer review, protected paths, owner digests and delivery hooks | Supply its missing runner, set explicit policies and verify before publishing |
| Budgets | [Proxy metering](core/proxy/README.md) and configurable token limits | Account for cached tokens, provider prices, tests and final evaluation. Stop or pause predictably |
| Team sizing | Configured worker counts, replacement on retirement and [optional duplicate-claim reduction](skills/library/adaptive_n_agent.py) | Measure the effect of changing team size, then add and drain workers when justified |
| Experiments | [ProgramBench and DeepSWE-Hard](REPRODUCE.md) runners and scoring | Support user-defined tasks, independent checkpoints and comparisons of quality, time and cost |

These capabilities live in different task configurations. For example, the software project pack registers peer review, but a maintainer must choose the paths that require it. The benchmark packs have different defaults. The effective configuration belongs in every run report.

### Architecture and authority

Start on a dedicated Linux host with Docker Compose, Git and local storage. Keep the inherited `core/`, `skills/` and `tasks/` usable. Put a small Python control layer under `connive/`. Keep configuration and preflight separate from the runner so contributors can test them without a model or a running team.

| Code under `connive/` | Responsibility |
|---|---|
| `cli.py`, `config.py`, `preflight.py` | Resolve one plan from the input and local profile, validate it and show effective permissions |
| `runner.py`, `orchestration/` | Drive project lifecycle hooks, services, worker scheduling and supervision |
| `runs.py`, `supervision.py`, `budget.py`, `meter.py` | Persist run state and decisions, supervise the team and reconcile reservations with usage |
| `delivery.py`, `evaluation/` | Produce the patch, replay it and measure correctness and performance |
| `reporting/` | Inspect a single job, explain the result and reproduce the patch |
| `experiments/` (planned) | Compare runs using the same records |

```mermaid
flowchart TD
    H["Operator"] --> P["Goal, checks and limits"]
    P --> R["Project runner"]
    R --> W["Agent team"]
    W <--> B["Issues, chat and shared board"]
    W --> G["Frozen team commit"]
    G --> A["Local patch replayed on pinned base"]
    A --> E["Independent evaluator"]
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

### The run record

Give every new job its own directory, including jobs that fail before a worker starts. Recovery continues in that directory. The CLI, experiments and eventual dashboard should read the same records. The [offline run layout](docs/projects.md#run-records) includes delivery evidence in `delivery.json`. Simulations add `scenario.json`, `usage.jsonl`, `simulation.compose.json` and `team.json` as the run proceeds. These preserve the scripted input, reservations, receipts, PR, review, checks and teardown result. Evaluated runs record `baseline.json` when measured, `evaluation.json` and individual assessments under `evaluations/`. The CLI builds the current debrief from these records even after early failure. Successful exports include a standalone `debrief.md`. The target layout below also includes future experiment checkpoints.

```text
runs/<run-id>/
├── manifest.json     # Resolved policy, base SHA, model settings, images and check versions
├── events.jsonl      # Ordered decisions, claims, reviews, commits and interventions
├── state.json        # Current stage, deadline, worker identities and recovery information
├── usage.jsonl       # Reservations, releases, measured usage and cost reconciliation
├── baseline.json     # Original checks and benchmark measurements
├── checkpoints/      # Planned revisions, time, usage and scores for experiments
├── delivery.json     # Base, integrated and delivered commits, patch digest and changed files
├── evaluation.json   # Team and delivery SHAs, tree ID, patch digest, checks and verdict
├── result.patch      # Portable change against the original base, when available
└── debrief.md        # Saved assessment, launch settings, costs and standalone replay steps
```

Keep the launch manifest immutable. Append policy changes and their authorizations to the event history. Write state atomically and reconcile it with the ledger and live services on restart. Keep secrets out of the records. Report which artifacts are missing and why if a run ends early.

### Project runner lifecycle

Start with [the project lifecycle functions](tasks/software_project_example/skill_pack.py). Adapt service startup, the clock, worker scheduling, archival and teardown from [`TeamAttempt`](tasks/deepswe/scripts/attempt.py#L160). The [DeepSWE subclass](tasks/deepswe/scripts/runner.py) shows where repository seeding and submission handling belong. Keep its benchmark-specific assumptions out of the new project interface.

1. **Preflight.** Resolve one configuration and derive lifecycle inputs, skill parameters and Compose variables from it. Check the base SHA, resources, model route, price table, CI isolation and required commands. At launch, run trusted baseline checks on the pinned source before waking workers.
2. **Prepare.** Stage a clean local repository whose selected branch points to the pinned SHA. Call [`prepare`](tasks/software_project_example/skill_pack.py#L468) and verify the imported SHA. Consume its `compose.env` and place its rendered prompts first. Render the [team stack](core/tools/README.md), check the effective settings against the plan and seed Gitea from `.seed_git` before workers wake.
3. **Run.** Set the runtime URLs and output directory. Disable scheduled upstream sync with `sync_before_end=0` for measured runs. Create issue #1 for the mission, start the clock and hooks, then wake workers. Record usage, active worker count, claims, reviews and changes to internal main.
4. **Supervise.** Honor owner stop requests, deadlines, token exhaustion and cancellation. Provide `pause`, `resume` and `stop`. Persist enough state to recover after a crash without duplicating workers, losing spend or restarting the clock.
5. **Freeze and export.** Stop workers and merges, pin the integrated head and call [`export`](tasks/software_project_example/skill_pack.py#L694) with `delivery_enabled=false`. Check that `team_head` equals the frozen commit. The hook removes team workflow files, so the delivered `head` can differ. Save both IDs. Local mode leaves a checkout in `_deliver`. Generate `result.patch` from the original base to the delivered head using [DeepSWE's binary diff approach](tasks/deepswe/scripts/runner.py#L40).
6. **Replay and verify.** Apply the patch in a fresh checkout of the base and compare its Git tree ID with the delivered tree. Block verification on any mismatch. The pack's [`evaluate`](tasks/software_project_example/skill_pack.py#L833) needs `_deliver`. Verify its contents against the replay before running held-out checks with a separate evaluation allowance. Record the patch digest, checks and measured outcome.
7. **Debrief and clean up.** Save the run record and redacted logs. Reconcile usage and tear down services even on failure. A later, explicit publish step can open a draft PR from the reviewed, verified revision.

**Phase 1 acceptance test.** A contributor can run two workers on a disposable repository, inspect an internal PR and apply the exported patch to the pinned base in a fresh checkout. Independent tests reproduce the reported outcome. The original checkout and remote stay untouched. Repeat with a failing check, exhausted budget and interrupted runner. Each case must leave an accurate report and no orphan workers.

### Rules of engagement

The inherited [example configuration](tasks/software_project_example/skill_pack.py) defaults to four workers, two hours, no token ceiling and upstream delivery enabled. Its automatic network choice can allow open access. Connive must set its own defaults explicitly.

| Risk | Proposed control |
|---|---|
| A worker can influence its own grade | Protect CI policy and benchmark definitions. Keep hidden fixtures out of worker mounts. Recheck the exported patch independently |
| A workflow can control the host | Give Actions a dedicated, isolated Docker daemon via `ACT_RUNNER_DOCKER_SOCKET`. Refuse the host socket. Use a disposable host for untrusted repositories |
| Sensitive data leaves the project | Default to restricted egress, scope credentials to each service and show the model destination before launch. A local runner can still send code to a hosted model |
| An agent impersonates a peer | The current board trusts a supplied member name inside the team network. Authenticate worker sessions before relying on board identities for attribution. Verify privileged decisions through a separate operator channel |
| Concurrent calls exceed the budget | Reserve worst-case request costs before dispatch, release unused reservations and reconcile actual bills. If prices or usage are unavailable, pause metered work under a dollar cap. Account for final evaluation separately within the overall limit |
| The team gets stuck doing paperwork | Track duplicate claims, repeated approvals, time waiting for reviews and time since the last verified improvement. Escalate persistent stalls with the evidence needed for a decision |

The [inherited proxy](core/proxy/model_proxy.py#L925) checks recorded token usage before dispatch. Concurrent requests can all pass that check before any of them finishes. Both CLI paths reserve worst-case allowances atomically and persist outstanding reservations through restarts. The live project controller calls the configured provider directly. Native benchmark proxy requests still need this admission step before they can use project spending limits. The dollar cap covers model calls, including any model-assisted checks. Report host and accelerator consumption separately. Show unknown costs explicitly. Never label an estimate as a settled bill.

## Phase 2 · Measure collaboration

The research question comes from [Anthropic's scaling report](https://www.anthropic.com/institute/scaling-agents). **How much sooner does a larger team reach the same verified result, and what does that time saving cost?** We can reproduce the method on public tasks. Anthropic's private workloads and internal performance figures remain outside the scope of this replication.

Use the same Connive execution path for one worker and many. Run the inherited smoke tests and retain an unmodified upstream result wherever the task supports it.

| Pilot workload | What it tests |
|---|---|
| Query-engine optimization | Can workers explore competing approaches and preserve correctness? |
| Bug fix with hidden tests | Can the team solve the underlying problem without seeing the judge? |
| Cross-module refactor | Do dependencies, merge conflicts and review delays erase the gains from parallel work? |

Compare a single worker, independent attempts and collaborating peers. In the independent condition, isolate workers from each other, select the best candidate using a predefined check and score that candidate on the same final holdout as the peer team. Charge all attempts and selection costs to the trial. This measures how much collaboration adds beyond trying more solutions. Add the lead-agent comparison in phase 3.

### Pilot and full comparison

Start with one, two and four workers. At one worker-hour per trial and three repetitions per size, the pilot uses up to nine worker-hours per task for one sweep. Check that the pilot can reproduce scores, account for all attempts and expose time spent on duplicate work or waiting for review. Expand to the full comparison below only after those checks pass and the operator approves the larger budget.

| Workers | Maximum elapsed time | Maximum worker-hours |
|---:|---:|---:|
| 1 | 8 hours | 8 |
| 2 | 4 hours | 8 |
| 4 | 2 hours | 8 |
| 8 | 1 hour | 8 |
| 16 | 30 minutes | 8 |

At eight worker-hours per trial, three repetitions across five sizes allow up to **120 worker-hours per task for one sweep**, before evaluation overhead. Additional coordination modes add trials. The proposed CLI previews each matrix and its planned cost without launching workers.

```bash
connive experiment connive.yaml --teams 1,2,4 --worker-hours 1 --repeats 3 --dry-run
connive experiment connive.yaml --teams 1,2,4,8,16 --worker-hours 8 --repeats 3 --dry-run
```

The experiment matrix overrides the example's worker count and duration. Per-run spending limits still apply. Require a separate ceiling for the entire study.

- **Fix the comparison.** Pin the source, container images, harness, model, reasoning settings, prompts, evaluator and hardware allocation. Start each trial from clean state, randomize run order and repeat each size at least three times. Record setup time, rate limits and actual worker-seconds, including additional agent roles.
- **Measure progress.** Define the target before launch. Snapshot the integrated commit at fixed intervals, record elapsed time and cumulative usage, and score snapshots with the same independent evaluator. Repeat timing-sensitive benchmarks under controlled load. Keep final holdout results separate from feedback workers can see.
- **Report misses.** Report the fraction that reached the target, time to first verified success, final quality, total spend, human interventions and failed runs. Show uncertainty. A timeout tells us the target was still unmet at the cutoff. Never count it as a success at the deadline.
- **Separate the questions.** Equal worker-hours do not guarantee equal cost. Run additional comparisons at fixed dollar budgets and fixed deadlines. Change one factor at a time. Report duplicate claims, review delays and integration failures alongside progress and cost curves.

For a fixed target and task, fit the following scaling relationship across team sizes.

$$
T(N) = W / N^{\lambda}
$$

Here, $T(N)$ is time to target with $N$ workers and $W$ is a fitted task constant. If four times the workers halve the time, $\lambda = 0.5$. Report a range and the raw observations. If too few teams reach the target, report completion rates and withhold the estimate. If setup dominates, also fit $T(N) = t_0 + W / N^{\lambda}$. Keep adaptive runs separate from fixed-size fits.

The [historical reference runs](README.md#license-and-attribution) provide a comparison for cost and performance. [Modal's public runs](https://huggingface.co/datasets/junlinw/autoresearch-solo-vs-forum) give us timestamped submissions for testing the analysis before paying for new trials.

## Phase 3 · Direct a team

An operator should be able to redirect an active run.

> Stop exploring caching. Focus on the query planner. Preserve backward compatibility. You have another $10.

Record the authenticated instruction, the old and new limits and when the change took effect. The runner enforces the revised cap, updates the mission and records worker acknowledgments. Mark interventions in experiment results. A separate publication approval names the verified revision and patch digest. A changed patch needs fresh verification and approval.

Keep peers as the baseline. Offer a lead that can plan before workers wake, divide work, route dependencies, summarize disagreements and ask for decisions. Compare lead and peer teams on the same tasks, counting the lead's time and model usage. Change the default only if the results justify it.

Start with the CLI. Once the records and controls are stable, a dashboard can show the goal, best verified result, remaining budget, active workers, blocked decisions and a timeline linking claims to commits, tests and costs. Provide pause, stop and review controls. Avoid inventing a percentage complete for open-ended work.

## Phase 4 · Adapt the team

Start with staffing recommendations in the debrief. Use past trials to estimate the value of another worker on similar tasks. During fixed-team runs, log what the controller would have recommended without changing the team. Then test those recommendations in bounded trials.

| Evidence | Candidate action |
|---|---|
| Independent hypotheses are ready and evaluation capacity is available | Add a worker within the approved limits |
| Workers duplicate investigations or costs rise without progress | Consolidate work and retire a worker after handoff |
| Reviews block integration | Reassign a worker to review |
| One approach consistently wins independent checks | Concentrate effort on that approach |
| Progress stalls despite a change in strategy | Ask the operator for a decision with supporting evidence |
| The target passes final verification | Stop spending and deliver the result |

Log each decision, prediction and observed outcome. Require a cooldown between staffing changes. Enable automatic changes only after they beat fixed teams on held-out tasks under the same limits. A single worker is a valid optimum. Compare model choices and mixed-provider roles separately.

## Phase 5 · Learn across runs

**Shared memory.** Store each finding with its hypothesis, repository revision, evidence, outcome, author and scope. Capture failed approaches, contradictory results, difficult modules, model performance and coordination costs. Keep proposals distinct from verified findings. Revalidate stale results after code or environment changes. Cross-project sharing requires an explicit policy.

**Research teams.** Once repository runs are reliable, generalize a task to an objective, permitted tools, a workspace, a scorer and an artifact. Start with a reproducible optimization experiment. Add project queues, shared compute reservations and multi-host execution when measurements show a single host has become the bottleneck.

**Improving Connive with Connive.** Let a team propose a better prompt, coordination rule, tool or scheduler. Compare the candidate against the current release on held-out workloads with matched budgets. Keep both successful and negative results. Require maintainer review before adoption. The proposing team cannot change the judge, permissions or budget.

The simplest test of Connive is whether a maintainer can take the patch away, reproduce the improvement and tell what it cost.
