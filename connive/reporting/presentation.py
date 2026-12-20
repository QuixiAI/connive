"""Terminal and Markdown views of the same public run summary."""

import json
import re
from dataclasses import asdict
from pathlib import Path

from ..config import recorded_project
from ..evaluation.report import comparison_text


def _plain(value: object) -> str:
    text = str(value)
    # Paths can contain control bytes or undecodable Git filenames.
    return text if text.isprintable() else json.dumps(text, ensure_ascii=True)


def _literal(value: object) -> str:
    text = _plain(value)
    fence = "`" * (1 + max((len(m) for m in re.findall(r"`+", text)), default=0))
    return f"{fence} {text} {fence}"


class View:
    def __init__(self, markdown: bool):
        self.markdown = markdown
        self.lines: list[str] = []

    def heading(self, title: str) -> None:
        self.lines.append("")
        self.lines.append(f"## {title}\n" if self.markdown else title)

    def row(self, label: str, value: object) -> None:
        if value is not None:
            self.lines.append(
                f"- **{label}**  {_literal(value)}" if self.markdown else f"{label:<16} {_plain(value)}"
            )

    def team(self, team: dict, *, detailed: bool) -> None:
        names = ", ".join(team["workers"]) or "none awake yet"
        if team["attempt"] is not None:
            names += f" · attempt {team['attempt']}"
        self.row("Live team" if team.get("model") else "Scripted team", names)
        if team.get("model"):
            self.row("Live provider", f"{team['model']} · {team['endpoint']}")
            if detailed:
                for name, receipt in team["collaboration"].items():
                    self.row(name, f"Mattermost post {receipt['post_id']} · board {receipt['board_label']}")
        if (active := team["active_workers"]) is not None:
            noun = "worker" if active == 1 else "workers"
            self.row("Last count", f"{active} active {noun} · cleanup {team['cleanup'] or 'unknown'}")
        if team["elapsed_seconds"] is not None:
            clock = f"{team['elapsed_seconds']:,.1f} s elapsed"
            if team["remaining_seconds"] is not None:
                clock += f" · {team['remaining_seconds']:,} s remaining"
            self.row("Team time", clock)
            if detailed:
                self.row("Deadline", team["deadline_at"])
        if detailed and (issue := team["issue"]):
            self.row("Issue", f"#{issue['number']} claimed by {issue['assignee']}")
        if pr := team["pull_request"]:
            review = pr.get("review", "awaiting review")
            self.row(
                "Internal PR",
                f"#{pr['number']} · {review} · " + ("merged" if pr["merged"] else "open at last check"),
            )
            if detailed:
                self.row("Proposed by", f"{pr['author']} · {pr['head']}")
                if "reviewer" in pr:
                    self.row("Reviewed by", f"{pr['reviewer']} · {pr['reviewed_head']}")
        if detailed:
            for stage, check in team["checks"].items():
                result = (
                    f"{check['checks']} passed"
                    if check["passed"]
                    else (f"check {check['check']} failed with exit {check['exit_code']}")
                )
                self.row(f"CI {stage}", f"{result} · {check['commit'][:12]}")

    def cost(self, mode: str | None, usage: dict | None, *, detailed: bool) -> None:
        if usage and (account := usage["accounting"])["mode"] == "simulated":
            self.row(
                "Simulated use",
                f"{account['used_tokens']:,} tokens used, {account['reserved_tokens']:,} held, {account['token_limit']:,} cap",
            )
            self.row(
                "Simulated cost",
                f"USD {account['accounted_usd']} accounted, {account['reserved_usd']} held, {account['budget_usd']} cap",
            )
            if detailed:
                billed = account["billed_usd"]
                self.row("Simulated bills", f"USD {billed}" if billed is not None else "None received")
                self.row("Estimates", f"USD {account['estimated_usd']} still estimated")
                self.row("Final checks", f"{account['final-evaluation']['requests']} model requests")
            if account["open_reservations"]:
                self.row("Open holds", account["open_reservations"])
        if usage and usage["accounting"]["mode"] == "live":
            self.row(
                "Model usage",
                f"{account['used_tokens']:,} tokens, {account['reserved_tokens']:,} held, {account['token_limit']:,} cap",
            )
            self.row(
                "Model cost",
                f"USD {account['estimated_usd']} estimated, {account['reserved_usd']} held, {account['budget_usd']} cap",
            )
        elif mode and mode != "live":
            self.row("Model usage", "0 tokens · USD 0 actual model cost")
        if detailed and mode in ("scripted", "live"):
            self.row("Infrastructure", "Host and accelerator costs unknown")

    def assessment(self, evaluation: dict | None) -> None:
        if evaluation is None:
            return
        self.heading("Independent checks")
        self.row("Previous result", evaluation["previous_verdict"])
        self.row("Source", evaluation["source"])
        for key in ("baseline", "candidate"):
            if result := evaluation[key]:
                label = f"{result['passed']}/{result['total']} correctness checks passed"
                if result["benchmark"]:
                    samples = result["benchmark"]["samples"]
                    label += f" · {sum(s is not None for s in samples)}/{len(samples)} benchmark samples"
                self.row(key.title(), f"{label} · {result['elapsed_seconds']:.2f} s")
                for failure in result["failed"]:
                    self.row("Failure", f"{key} check {failure['check']} exited {failure['exit_code']}")
        if comparison := evaluation["comparison"]:
            self.row("Benchmark", comparison_text(comparison))

    def policy(self, project: dict, *, live: bool = False) -> None:
        self.heading("Launch policy")
        self.row("Repository", project["repository"])
        self.row("Revision", project["revision"])
        team = project["team"]
        harness = "Chat Completions" if live else f"{team['harness']} {team['harness_version']}"
        model = team["model"] if live else f"{team['model']} ({team['reasoning_effort']})"
        self.row("Planned team", f"{team['workers']} workers · {team['coordination']} · {harness} · {model}")
        limits = project["limits"]
        self.row(
            "Limits",
            f"{limits['duration']} · {limits['max_model_tokens']:,} tokens · USD {limits['budget_usd']}",
        )
        network = "worker network" if live else "network"
        self.row("Policy", f"{project['network']} {network} · {project['delivery']} delivery")
        verification = project["verification"]
        for command in verification["tests"]:
            self.row("Test", command)
        if verification["benchmark"]:
            self.row("Benchmark", verification["benchmark"])
            self.row("Target", f"{verification['metric']} ≥ {verification['target_ratio']}× baseline")

    def details(self, data: dict) -> None:
        self.assessment(data["evaluation"])
        if data["risks"]:
            self.heading("Risks and limitations")
            for risk in data["risks"]:
                self.lines.append(("- " if self.markdown else "  • ") + risk)
        if data["mode"]:
            self.heading("Execution and cost")
            if team := data["team"]:
                self.team(team, detailed=True)
            else:
                self.row("Execution", "Manual local checkout · no team or inference")
            self.cost(data["mode"], data["usage"], detailed=True)
        if data["history"]:
            self.heading("Interventions and results")
            for event in data["history"]:
                label = event["event"].replace("_", " ").capitalize()
                detail = event["at"]
                if event["attempt"]:
                    detail += f" · attempt {event['attempt']}"
                self.row(label, detail + (f" · {event['check']}" if event["check"] else ""))
        if project := data["configuration"]:
            self.policy(project, live=data["mode"] == "live")
            self.row("Base commit", data["base_sha"])
        if delivery := data["delivery"]:
            self.heading("Local delivery")
            self.row("Team commit", delivery["team_head"])
            self.row("Delivered", delivery["delivered_head"])
            self.row("Replay tree", delivery["replay_tree"])
            self.row("SHA-256", delivery["patch_sha256"])
            for name in delivery["changed_files"]:
                self.row("Changed", name)
        if info := data["reproduction"]:
            self.heading("Reproduction")
            self.row("Run from", info["directory"])
            self.row("Verify tree", info["replay"])
            self.row("Rerun checks", info["evaluate"])


def render(report: dict, *, markdown: bool = False) -> str:
    view = View(markdown)
    detailed = "configuration" in report
    title = "Connive debrief" if detailed else "Connive status"
    view.lines.append(
        ("# " if markdown else "") + title + " · " + report["run_id"] + ("\n" if markdown else "")
    )
    view.row("Outcome", report["outcome"].replace("_", " ").capitalize())
    view.row("Reason", report["reason"])
    phase = report["phase"] or report["stage"]
    view.row("Run state", report["status"] + (f" · {phase}" if phase else ""))
    view.row("Updated", report["updated_at"])
    view.row("Check", report["check"])
    view.row("Pending", report["pending_action"])
    for error in report["evidence_errors"]:
        view.row("Evidence error", error)
    if detailed:
        view.row("Goal", report["goal"])
        if delivery := report["delivery"]:
            view.row(
                "Patch", f"{Path(report['run_dir']) / delivery['patch']} · {delivery['patch_bytes']:,} bytes"
            )
    elif team := report["team"]:
        view.team(team, detailed=False)
        view.cost(report["mode"], report["usage"], detailed=False)
    view.row("Next step", report["next_step"])
    if detailed:
        view.details(report)
    return "\n".join(view.lines)


def export_summary(manifest: dict, team: dict | None, delivery: dict) -> str:
    """Immutable launch details for the standalone replay guide, before any assessment."""
    view = View(True)
    project = asdict(recorded_project(manifest))
    view.heading("Export record")
    view.row("Goal", project["goal"])
    view.row("Base commit", delivery["base_sha"])
    if "live" in manifest:
        view.row("Execution", "Two live workers · " + manifest["live"]["model"])
        view.row("Provider", manifest["live"]["provider"]["endpoint"])
    else:
        view.row("Execution", "Two scripted workers" if team else "Manual local checkout")
    if team:
        view.row("Attempts", team.get("attempt"))
        pull = team["pull_request"]
        view.row("Internal PR", f"#{pull['number']} · {pull['review']['state']} · merged")
    usage = team["usage"] if team and "usage_sha256" in delivery else None
    view.cost(team["mode"] if team else "local", usage, detailed=True)
    for name in delivery["changed_files"]:
        view.row("Changed", name)
    view.policy(project, live="live" in manifest)
    view.lines += [
        "",
        "Tree equality alone cannot establish correctness or performance. Run `connive debrief .`",
        "from this directory to inspect current assessments, earlier attempts and unresolved risks.",
    ]
    return "\n".join(view.lines) + "\n"


def replay_result(result: dict) -> str:
    view = View(False)
    view.lines.append("Verified patch replay" if result["changed_files"] else "Verified unchanged tree")
    view.row("Base commit", result["base_sha"])
    view.row("Delivered", result["delivered_head"])
    view.row("Replay tree", result["replay_tree"])
    view.row("SHA-256", result["patch_sha256"])
    view.row("Files changed", len(result["changed_files"]))
    view.row("Checkout", result["checkout"] or "Temporary checkout removed")
    view.lines.append("Tree verified. No tests, benchmarks or model calls ran during reproduction.")
    return "\n".join(view.lines)
