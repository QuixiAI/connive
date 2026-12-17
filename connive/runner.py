"""Drive a two-worker simulation through real Gitea, the pack gates and local export."""

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NotRequired, TypedDict

from .config import Project
from .delivery import export_run
from .errors import ConniveError
from .evaluation.service import before_team, evaluate_run
from .evaluation.suite import Options
from .orchestration.checks import gates, suite
from .orchestration.gitea import Forge, seed_bundle
from .orchestration.scenario import Scenario
from .orchestration.stack import GITEA, PYTHON, WORKERS, Stack
from .orchestration.team import Team
from .repository import changed_files
from .runs import Run, digest, locked, prepare, read_record, valid_hex, write_record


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


class Attempt:
    """Use the prepare/start/wake/freeze/finally-cleanup order from DeepSWE TeamAttempt."""

    def __init__(self, run: Run, scenario: Scenario, progress: Callable[[str], None] | None = None):
        self.run = run
        self.scenario = scenario
        self.progress = progress
        self.manifest = read_record(run.path / "manifest.json", run.manifest_sha256)
        self.stack = Stack(run.run_id, run.path)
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
            "mode": "scripted",
            "checks": {},
            "workers": {},
            "active_workers": 0,
            "usage": {"scripted_requests": None, "model_tokens": 0, "model_cost_usd": 0},
            "cleanup": "not_started",
        }
        self.team: Team
        self.forge: Forge
        self.clock: float

    def record(self, phase: str, **values: object) -> None:
        write_record(self.run.path / "team.json", dict(self.report))
        self.run.record("running", phase=phase, active_workers=self.report["active_workers"], **values)
        if self.progress:
            self.progress(phase)

    def check(self, stage: str, head: str, context: str | None) -> None:
        commands = self.params["acceptance_pr" if stage == "proposal" else "acceptance_main"]
        self.record("checking", suite=stage, commit=head)
        if context:
            self.forge.status(head, context, "pending")
        result = suite(self.forge, head, commands)
        self.report["checks"][stage] = {"commit": head, **result}
        if context:
            self.forge.status(head, context, "success" if result["passed"] else "failure")
        self.record("checked", suite=stage, commit=head, **result)
        if not result["passed"]:
            raise ConniveError("ci", f"{stage} command {result['check']} failed (exit {result['exit_code']})")

    def launch(self) -> None:
        self.record("preflight")
        if self.manifest["shallow_source"] or not valid_hex(self.seed, 40):
            raise ConniveError("repository", "Simulation needs a complete SHA-1 repository for Gitea")
        if (
            self.params["review_paths"] != ["**"]
            or self.params["sync_before_end"] != 0
            or self.params["delivery_enabled"]
            or self.params["network"] != "offline"
            or set(self.required) != {self.contexts[k] for k in ("pr", "health", "review")}
        ):
            raise ConniveError("policy", "The prepared policy does not match the simulation gates")
        original = self.scenario.original(self.checkout, self.seed)
        bundle = seed_bundle(self.checkout)
        self.stack.preflight()
        self.report["cleanup"] = "required"
        self.record("services_starting", project=self.stack.name)
        self.stack.start("gitea")
        self.forge = Forge(self.stack)
        accounts = self.forge.seed(bundle, self.seed, self.required)
        del bundle
        self.report["main"] = [self.seed]
        self.record("seeded", commit=self.seed)
        self.check("baseline", self.manifest["base_sha"], None)
        self.check("seed", self.seed, self.contexts["main"])
        self.forge.mission(self.manifest["goal"])
        self.report["issue"] = {"number": 1, "goal": self.manifest["goal"]}
        self.record("mission_created", issue=1)
        self.team = Team(self.stack, self.manifest, accounts, self.scenario)
        self.team.start_model(original)
        seconds = self.manifest["limits"]["duration_seconds"]
        started = datetime.now(UTC)
        self.clock = time.monotonic()
        self.stack.deadline = self.clock + seconds
        self.report["started_at"] = started.isoformat()
        self.report["deadline_at"] = (started + timedelta(seconds=seconds)).isoformat()
        self.record("clock_started", deadline_at=self.report["deadline_at"], hooks=["ci_gate", "peer_review"])

    def wake(self, name: str) -> None:
        self.team.wake(name)
        self.report["active_workers"] = len(self.team.active)
        self.report["workers"][name] = {
            "account": f"connive-{name}",
            "awake_at": datetime.now(UTC).isoformat(),
        }
        self.record("worker_awake", worker=name)

    def evaluate_gates(self, pull: dict) -> dict:
        decision = gates(self.forge, self.params, pull, time.monotonic() - self.clock)
        statuses = decision["statuses"]
        if set(statuses) != {self.contexts["review"], self.contexts["health"]}:
            raise ConniveError("gates", "Missing required project hook result")
        self.record("merge_gates", head=pull["head"]["sha"], statuses=statuses)
        return statuses

    def propose(self) -> tuple[int, str]:
        self.wake(WORKERS[0])
        number, head = self.team.propose()
        self.report["usage"]["scripted_requests"] = self.team.calls()
        pull = self.forge.pull(number, head)
        assignees = [a["login"] for a in self.forge.get("/issues/1")["assignees"]]
        if assignees != ["connive-worker1"] or pull["base"]["sha"] != self.seed:
            raise ConniveError("claim", "The mission claim or proposal base could not be confirmed")
        self.report["issue"]["assignee"] = assignees[0]
        self.record("issue_claimed", issue=1, account=assignees[0])
        self.report["pull_request"] = {
            "number": number,
            "author": assignees[0],
            "base": self.seed,
            "head": head,
            "merged": False,
        }
        self.record("pull_opened", **self.report["pull_request"])
        statuses = self.evaluate_gates(pull)
        if statuses[self.contexts["review"]] != "pending":
            raise ConniveError("review", "The proposal must require an independent approval")
        return number, head

    def review(self, number: int, head: str) -> None:
        (stagger,) = self.rendered["wake_staggers_seconds"]
        delay = stagger - (time.monotonic() - self.clock)
        if delay > 0:
            time.sleep(min(delay, self.stack.remaining()))
        self.wake(WORKERS[1])
        self.team.review(number, head)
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
        self.report["usage"]["scripted_requests"] = self.team.calls()
        self.record("reviewed", **decision)
        statuses = self.evaluate_gates(self.forge.pull(number, head))
        if review["state"] != "APPROVED" or statuses[self.contexts["review"]] != "success":
            raise ConniveError("review", "The peer did not approve this change. Nothing merged")
        if self.report["usage"]["scripted_requests"] != {"worker1": 1, "worker2": 1}:
            raise ConniveError("simulation", "Both workers must use the scripted endpoint once")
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
        self.forge.integrate(self.checkout, self.seed, head, merged)
        if changed_files(self.checkout, self.seed, merged) != [self.scenario.file]:
            raise ConniveError("freeze", "The integrated change differs from the scripted file selection")
        self.stack.remaining()
        self.run.team_head = merged
        self.report["team_head"] = merged
        self.record("main_frozen", commit=merged)

    def teardown(self) -> None:
        try:
            if self.stack.started:
                try:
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


def simulate(
    project: Project,
    scenario_path: Path,
    requested: Path,
    *,
    progress: Callable[[str], None] | None = None,
    evaluation: Options | None = None,
) -> dict:
    scenario = Scenario.load(scenario_path, project)
    profile = {
        "mode": "scripted",
        "model": "connive-scripted",
        "inference": False,
        "images": {"gitea": GITEA, "python": PYTHON},
        "ci": "offline",
        "actions": False,
        "scenario_sha256": hashlib.sha256(json.dumps(asdict(scenario), sort_keys=True).encode()).hexdigest(),
    }
    if evaluation:
        profile["evaluation"] = {
            "source": "external" if evaluation.suite else "pinned_base",
            "timeout_seconds": evaluation.timeout_seconds,
        }
    prepared = prepare(project, requested, simulation=profile)
    root = Path(prepared["run_dir"])
    with locked(root):
        run = Run.resume(root, start_team=True)
        with run.operation("running"):
            if evaluation:
                failure = before_team(run, evaluation, progress)
                if failure:
                    return {"status": "failed", "run_dir": str(root), "evaluation": failure}
            attempt = Attempt(run, scenario, progress)
            attempt.execute()
            run.team_sha256 = digest(root / "team.json")
            run.record("integrated")
    delivery = export_run(root)
    if evaluation:
        delivery["evaluation"] = evaluate_run(root, evaluation, progress)
    return {**delivery, "run_dir": str(root), "team": attempt.report}
