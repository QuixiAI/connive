"""One supervised execution of the offline team and its private forge."""

import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import NotRequired, TypedDict

from ..budget import BudgetHalt
from ..errors import ConniveError
from ..repository import changed_files, git, inspect_source
from ..runs import Run, read_record, valid_hex, write_record
from ..supervision import Controls, Intervention, TeamClock
from .checks import gates, suite
from .dispatch import Dispatch
from .gitea import Forge, seed_bundle
from .live_stack import LiveStack
from .provider import Live
from .scenario import Scenario
from .stack import WORKERS, Stack
from .team import LiveTeam, Team


class TeamReport(TypedDict):
    schema_version: int
    run_id: str
    project: str
    status: str
    mode: str
    checks: dict[str, dict]
    workers: dict[str, dict]
    active_workers: int
    usage: dict
    cleanup: str
    main: NotRequired[list[str]]
    issue: NotRequired[dict]
    pull_request: NotRequired[dict]
    team_head: NotRequired[str]
    started_at: NotRequired[str]
    deadline_at: NotRequired[str]
    finished_at: NotRequired[str]
    failure: NotRequired[str]
    attempt: int
    collaboration: NotRequired[dict]
    model: NotRequired[str]


class Attempt:
    """Use the prepare/start/wake/freeze/finally-cleanup order from DeepSWE TeamAttempt."""

    def __init__(self, run: Run, scenario: Scenario | Live, progress: Callable[[str], None] | None = None):
        self.run = run
        self.scenario = scenario
        self.progress = progress
        self.manifest = read_record(run.path / "manifest.json", run.manifest_sha256)
        self.live = isinstance(scenario, Live)
        self.stack = LiveStack(run, self.manifest) if self.live else Stack(run.run_id, run.path)
        self.controls = Controls(run)
        self.clock = TeamClock(run, self.manifest["limits"]["duration_seconds"])
        self.dispatch = Dispatch(run, self.manifest) if "usage_sha256" in run.supervision else None
        self.seed = self.manifest["seed_sha"]
        self.checkout = run.path / "_seed"
        self.rendered = self.manifest["rendered"]
        self.params = self.rendered["skill_params"]
        self.contexts = self.rendered["check_contexts"]
        self.required = self.rendered["environment"]["CONNIVE_REQUIRED_CHECKS"].split(";")
        self.report: TeamReport = {
            "schema_version": 1,
            "run_id": run.run_id,
            "project": self.stack.name,
            "status": "running",
            "mode": "live" if self.live else "scripted",
            "checks": {},
            "workers": dict(run.supervision.get("workers", {})),
            "attempt": run.supervision.get("attempt", 1),
            "active_workers": 0,
            "usage": {"scripted_requests": None, "model_tokens": 0, "model_cost_usd": 0},
            "cleanup": "not_started",
        }
        self.team: Team
        self.forge: Forge

    def guard(self) -> float:
        self.controls.check()
        return self.clock.remaining() if self.clock.start is not None else 180

    def record(self, phase: str, **values: object) -> None:
        if self.dispatch:
            self.report["usage"] = self.dispatch.report()
            self.run.supervision.update(
                workers=self.report["workers"],
                active_workers=self.report["active_workers"],
                cleanup=self.report["cleanup"],
            )
        if self.clock.start is not None:
            self.report["started_at"] = self.run.supervision["started_at"]
            self.report["deadline_at"] = self.run.supervision["deadline_at"]
        write_record(self.run.path / "team.json", dict(self.report))
        self.run.record("running", phase=phase, **values)
        if self.progress:
            self.progress(phase)

    def check(self, stage: str, head: str, context: str | None) -> None:
        commands = self.params["acceptance_pr" if stage == "proposal" else "acceptance_main"]
        self.record("checking", suite=stage, commit=head)
        if context:
            self.forge.status(head, context, "pending")
        started = time.monotonic()
        result = suite(self.forge, head, commands)
        result["elapsed_seconds"] = round(time.monotonic() - started, 4)
        self.report["checks"][stage] = {"commit": head, **result}
        if context:
            self.forge.status(head, context, "success" if result["passed"] else "failure")
        self.record("checked", suite=stage, commit=head, **result)
        if not result["passed"]:
            raise ConniveError("ci", f"{stage} command {result['check']} failed (exit {result['exit_code']})")

    def launch(self) -> None:
        self.stack.guard = self.guard
        self.record("preflight")
        self.guard()
        if self.manifest["shallow_source"] or not valid_hex(self.seed, 40):
            raise ConniveError("repository", "Team execution needs a complete SHA-1 repository for Gitea")
        if (
            self.params["review_paths"] != ["**"]
            or self.params["sync_before_end"] != 0
            or self.params["delivery_enabled"]
            or self.params["network"] != "offline"
            or set(self.required) != {self.contexts[k] for k in ("pr", "health", "review")}
        ):
            raise ConniveError("policy", "The prepared policy does not match the team gates")
        if (
            self.checkout.is_symlink()
            or (self.checkout / ".git").is_symlink()
            or git(self.checkout, "remote")
            or git(self.checkout, "symbolic-ref", "HEAD").strip() != b"refs/heads/main"
        ):
            raise ConniveError("recovery", "The isolated team checkout must be on local main without remotes")
        source = inspect_source(self.checkout, "HEAD")
        if (
            source.dirty is not False
            or source.base_sha != self.seed
            or source.tree_id != self.manifest["seed_tree"]
        ):
            raise ConniveError("recovery", "The team checkout has changed since preparation")
        original = self.scenario.original(self.checkout, self.seed)
        proposal = self.run.supervision.get("proposal_head")
        if not self.dispatch:
            raise ConniveError("ledger", "Missing supervised launch policy")
        replay = self.dispatch.preview(WORKERS[0])
        if proposal and (not valid_hex(proposal, 40) or not replay):
            raise ConniveError("recovery", "Missing reservation evidence for the saved proposal")
        bundle = seed_bundle(self.checkout, proposal)
        engine = self.stack.engine()
        if self.run.supervision.setdefault("engine_sha256", engine) != engine:
            raise ConniveError("recovery", "Select the original local Docker engine")
        self.stack.preflight()
        self.report["cleanup"] = "required"
        self.record("services_starting", project=self.stack.name)
        if self.live:
            self.record("collaboration_starting")
            self.stack.collaboration()
        self.stack.start("gitea")
        self.forge = Forge(self.stack)
        accounts = self.forge.seed(bundle, self.seed, self.required, proposal)
        del bundle
        self.report["main"] = [self.seed]
        self.record("seeded", commit=self.seed)
        self.check("baseline", self.manifest["base_sha"], None)
        self.check("seed", self.seed, self.contexts["main"])
        self.forge.mission(self.manifest["goal"])
        self.report["issue"] = {"number": 1, "goal": self.manifest["goal"]}
        self.record("mission_created", issue=1)
        team_class = LiveTeam if self.live else Team
        self.team = team_class(self.stack, self.manifest, accounts, self.scenario)
        self.team.start_model(original)
        if self.live:
            self.report["collaboration"] = self.team.handoff
            self.report["model"] = self.scenario.model
            self.record("collaboration_ready")
        fresh = self.clock.start is None
        # Persist the clock before a handled signal can write an interruption
        # with a deadline but no corresponding start event.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            self.clock.begin()
            self.stack.deadline = time.monotonic() + self.clock.remaining()
            self.record("clock_started" if fresh else "clock_resumed", hooks=["ci_gate", "peer_review"])
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)

    def wake(self, name: str) -> None:
        if not self.dispatch:
            raise ConniveError("ledger", "Missing supervision")
        self.dispatch.preview(name)
        self.team.wake(name)
        self.report["active_workers"] = len(self.team.active)
        restored = name in self.report["workers"]
        self.report["workers"].setdefault(
            name,
            {
                "account": f"connive-{name}",
                "awake_at": datetime.now(UTC).isoformat(),
            },
        )
        self.record("worker_restored" if restored else "worker_awake", worker=name)

    @contextmanager
    def completion(self, name: str) -> Iterator[bool]:
        """Only fresh decisions get a grant. Replay reuses the pinned deterministic result."""
        if not self.dispatch:
            raise ConniveError("ledger", "Missing supervision")
        key = None
        if self.live:
            context = self.team.context(name, self.report.get("pull_request"))
            payload = self.scenario.payload(name, self.manifest["goal"], context)
        with self.controls.serialized():
            self.guard()
            replay = self.dispatch.preview(name)
            if not replay:
                key = self.dispatch.authorize(name, self.stack)
                self.record("request_authorized", worker=name, request_id=key)
        if self.live:
            self.team.decisions[name] = self.dispatch.live_decision(
                name, key, payload, self.scenario, min(300, self.stack.remaining())
            )
            self.record("decision_replayed" if replay else "usage_recorded", worker=name)
            self.guard()
        yield replay
        if self.live:
            self.record("handoff", worker=name, **self.team.handoff[name])
            return
        if replay:
            self.record("decision_replayed", worker=name)
        else:
            self.dispatch.confirm(name, key, self.stack)
            self.record("usage_recorded", worker=name, request_id=key)

    def evaluate_gates(self, pull: dict) -> dict:
        decision = gates(self.forge, self.params, pull, self.clock.elapsed())
        statuses = decision["statuses"]
        if set(statuses) != {self.contexts["review"], self.contexts["health"]}:
            raise ConniveError("gates", "Missing required project hook result")
        self.record("merge_gates", head=pull["head"]["sha"], statuses=statuses)
        return statuses

    def propose(self) -> tuple[int, str]:
        self.wake(WORKERS[0])
        saved = self.run.supervision.get("proposal_head")
        with self.completion(WORKERS[0]) as replay:
            number, head = self.team.propose(replay=replay, restored_branch=bool(saved))
        if saved and saved != head:
            raise ConniveError("pull", "The original proposal changed during recovery")
        pull = self.forge.pull(number, head)
        assignees = [a["login"] for a in self.forge.get("/issues/1")["assignees"]]
        if assignees != ["connive-worker1"] or pull["base"]["sha"] != self.seed:
            raise ConniveError("claim", "The mission claim or proposal base could not be confirmed")
        if not saved:
            self.forge.checkpoint(self.checkout, self.seed, head)
            self.run.supervision["proposal_head"] = head
        self.report["issue"]["assignee"] = assignees[0]
        self.record("issue_claimed", issue=1, account=assignees[0])
        self.report["pull_request"] = {
            "number": number,
            "author": assignees[0],
            "base": self.seed,
            "head": head,
            "merged": False,
        }
        self.record("pull_restored" if saved else "pull_opened", **self.report["pull_request"])
        statuses = self.evaluate_gates(pull)
        if statuses[self.contexts["review"]] != "pending":
            raise ConniveError("review", "The proposal must require an independent approval")
        return number, head

    def review(self, number: int, head: str) -> None:
        (stagger,) = self.rendered["wake_staggers_seconds"]
        while (delay := stagger - self.clock.elapsed()) > 0:
            time.sleep(min(0.2, delay, self.stack.remaining()))
        self.wake(WORKERS[1])
        with self.completion(WORKERS[1]) as replay:
            self.team.review(number, head, replay=replay)
        reviews = self.forge.get(f"/pulls/{number}/reviews")
        if len(reviews) != 1:
            raise ConniveError("review", "Expected one review from the second worker")
        review = reviews[0]
        if (
            review["user"]["login"] != "connive-worker2"
            or review["commit_id"] != head
            or review.get("stale")
            or review.get("dismissed")
        ):
            raise ConniveError("review", "No independent review of the current proposal head")
        decision = {
            "id": review["id"],
            "account": "connive-worker2",
            "commit": head,
            "state": review["state"],
        }
        self.report["pull_request"]["review"] = decision
        self.record("reviewed", **decision)
        statuses = self.evaluate_gates(self.forge.pull(number, head))
        if review["state"] != "APPROVED" or statuses[self.contexts["review"]] != "success":
            raise ConniveError("review", "The peer did not approve this change. Nothing merged")
        if self.report["usage"][self.dispatch.counts] != {"worker1": 1, "worker2": 1}:
            raise ConniveError("usage", "Each worker must have one confirmed decision")
        self.check("proposal", head, self.contexts["pr"])
        actual = self.forge.statuses(head)
        if any(actual.get(context) != "success" for context in self.required):
            raise ConniveError("gates", "Gitea has not confirmed all required checks on the reviewed commit")
        self.report["pull_request"]["checks"] = {context: actual[context] for context in self.required}
        self.record("merge_ready", head=head)

    def integrate(self, number: int, head: str) -> None:
        if self.forge.main() != self.seed:
            raise ConniveError("merge", "Internal main moved before merge")
        self.team.merge(number, head)
        pr = self.forge.pull(number, head, merged=True)
        merged = self.forge.main()
        if pr["merge_commit_sha"] != merged or pr["merged_by"]["login"] != "connive-worker2":
            raise ConniveError("merge", "Gitea did not confirm the expected merge")
        self.report["pull_request"].update(merged=True, merged_by="connive-worker2", merge_commit=merged)
        self.report["main"].append(merged)
        self.record("merged", number=number, commit=merged)
        self.team.stop()
        self.report["active_workers"] = 0
        self.record("workers_stopped")
        self.check("integrated", merged, self.contexts["main"])
        self.run.supervision["integration_head"] = merged
        self.record("freezing", commit=merged)
        self.forge.integrate(self.checkout, self.seed, head, merged)
        if changed_files(self.checkout, self.seed, merged) != [self.scenario.file]:
            raise ConniveError("freeze", "The integrated change differs from the approved file selection")
        self.clock.remaining()
        self.run.team_head = merged
        self.report["team_head"] = merged
        self.record("main_frozen", commit=merged)

    def teardown(self) -> None:
        self.stack.guard = None
        self.stack.deadline = time.monotonic() + 30
        try:
            if self.stack.started:
                try:
                    try:
                        if self.dispatch:
                            self.dispatch.recover(self.stack)
                    finally:
                        self.stack.cleanup()
                except KeyboardInterrupt:
                    # A signal can kill the Compose client while resources are
                    # still present. Finish the idempotent teardown before exiting.
                    self.report["status"] = "interrupted"
                    self.stack.cleanup()
                    raise
            else:
                self.report["cleanup"] = "not_started"
        finally:
            if self.stack.started:
                self.report["status"] = "failed"
                self.report["cleanup"] = "failed"
            elif self.report["cleanup"] == "required":
                self.report["cleanup"] = "verified"
                self.report["active_workers"] = 0
            self.report["finished_at"] = datetime.now(UTC).isoformat()
            self.record("cleanup", result=self.report["cleanup"])

    def execute(self) -> None:
        try:
            self.launch()
            number, head = self.propose()
            self.review(number, head)
            self.integrate(number, head)
            self.report["status"] = "integrated"
        except KeyboardInterrupt:
            self.report["status"] = "interrupted"
            raise
        except (Intervention, BudgetHalt) as exc:
            self.report["status"] = exc.status
            self.report["failure"] = exc.check
            raise
        except Exception as exc:
            self.report["status"] = "failed"
            if isinstance(exc, ConniveError):
                self.report["failure"] = exc.check
                raise
            # Never pass service responses or exception bodies through to the operator.
            raise ConniveError(
                "runner", "Unexpected team service response. See the last recorded phase"
            ) from None
        finally:
            self.teardown()
