"""Worker sessions and the context each worker may send to the model."""

import hashlib
import json
import secrets
from dataclasses import asdict
from pathlib import Path

from ..errors import ConniveError
from ..runs import valid_hex
from . import chat
from .provider import Live
from .scenario import Scenario
from .stack import WORKERS, Stack


class Team:
    def __init__(self, stack: Stack, manifest: dict, accounts: dict[str, str], scenario: Scenario | Live):
        self.stack = stack
        self.manifest = manifest
        self.accounts = accounts
        self.case = scenario
        self.keys = {name: secrets.token_hex(32) for name in WORKERS}
        self.prompts: dict[str, str] = {}
        self.active: list[str] = []

    def start_model(self, original: str) -> None:
        def read(name: str) -> str:
            path = self.stack.directory / name
            if not path.is_file() or path.is_symlink():
                raise ConniveError("prompts", "Missing generated instructions")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != self.manifest["rendered"]["sha256"][name]:
                raise ConniveError("prompts", "Generated instructions changed after preparation")
            return raw.decode("utf-8")

        kickoff = read("prompts/kickoff.txt")
        for worker in WORKERS:
            self.prompts[worker] = read(f"prompts/{worker}.md") + "\n" + kickoff
        hashes = {name: hashlib.sha256(prompt.encode()).hexdigest() for name, prompt in self.prompts.items()}
        self.stack.start("model")
        response = self.stack.request(
            "model",
            {
                "action": "init",
                "scenario": asdict(self.case),
                "goal": self.manifest["goal"],
                "original": original,
                "prompts": hashes,
                "keys": self.keys,
            },
        )
        if not response.get("ready"):
            raise ConniveError("simulation", "The scripted endpoint did not become ready")

    def wake(self, name: str) -> None:
        self.stack.start(name)
        reply = self.stack.request(
            name,
            {
                "action": "init",
                "file": self.case.file,
                "token": self.accounts[name],
                "base": self.manifest["seed_sha"],
                "key": self.keys[name],
                "prompt": self.prompts[name],
            },
        )
        if reply != {"ready": True}:
            raise ConniveError("worker", "Worker did not acknowledge the kickoff")
        self.active.append(name)

    def propose(self, *, replay: bool, restored_branch: bool) -> tuple[int, str]:
        request = {
            "action": "propose",
            "restored_branch": restored_branch,
            "replay": asdict(self.case) if replay and not restored_branch else None,
        }
        reply = self.stack.request("worker1", request)
        if reply.get("number") != 2 or not valid_hex(reply.get("head"), 40):
            raise ConniveError("pull", "Expected issue #1 followed by internal pull request #2")
        return reply["number"], reply["head"]

    def review(self, number: int, head: str, *, replay: bool) -> None:
        self.stack.request(
            "worker2",
            {
                "action": "review",
                "number": number,
                "head": head,
                "replay": asdict(self.case) if replay else None,
            },
        )

    def merge(self, number: int, head: str) -> None:
        self.stack.request("worker2", {"action": "merge", "number": number, "head": head})

    def stop(self) -> None:
        self.stack.stop(*WORKERS)
        self.active.clear()


class LiveTeam(Team):
    """Separate forge and chat sessions. Return source context to the trusted controller."""

    def start_model(self, original: str) -> None:
        self.original = original
        self.chat = json.loads(
            self.stack.execute("board-service", "python3", "-I", "-c", Path(chat.__file__).read_text())
        )
        self.handoff = {}
        self.decisions = {}

    def wake(self, name: str) -> None:
        self.stack.start(name)
        reply = self.stack.request(
            name,
            {
                "action": "init",
                "file": self.case.file,
                "token": self.accounts[name],
                "base": self.manifest["seed_sha"],
                "chat": self.chat[name],
            },
        )
        if reply != {"ready": True}:
            raise ConniveError("worker", "Live worker did not acknowledge the mission")
        self.active.append(name)

    def context(self, name: str, pull: dict | None) -> dict[str, str]:
        context = self.stack.request(
            name,
            {
                "action": "context",
                **(
                    {
                        "head": pull["head"],
                        "number": pull["number"],
                        "post_id": self.handoff["worker1"]["post_id"],
                    }
                    if pull
                    else {}
                ),
            },
        )
        expected = {"original": self.original}
        if pull:
            expected.update(
                proposed=self.decisions["worker1"]["replacement"],
                handoff=f"Review requested for PR #{pull['number']} at commit {pull['head']}",
            )
        if context != expected:
            raise ConniveError("provider", "Worker context differs from the pinned source or proposal")
        return expected

    def propose(self, *, replay: bool, restored_branch: bool) -> tuple[int, str]:
        reply = self.stack.request(
            "worker1",
            {"action": "propose", "restored_branch": restored_branch, "decision": self.decisions["worker1"]},
        )
        if reply.get("number") != 2 or not valid_hex(reply.get("head"), 40):
            raise ConniveError("pull", "Unexpected live proposal")
        self.handoff["worker1"] = {k: reply[k] for k in ("post_id", "board_label")}
        return reply["number"], reply["head"]

    def review(self, number: int, head: str, *, replay: bool) -> None:
        reply = self.stack.request(
            "worker2",
            {"action": "review", "number": number, "head": head, "decision": self.decisions["worker2"]},
        )
        self.handoff["worker2"] = {k: reply[k] for k in ("post_id", "board_label")}
