"""Bundled container code for the private simulated model and two independent Gitea clients."""

import base64
import hashlib
import http.client
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import BinaryIO
from urllib.parse import quote

REPO = "/api/v1/repos/connive/main"
MODEL = "connive-scripted"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def approves(case: dict, original: str, proposed: str, files: list[str]) -> bool:
    """The same decision rule applies to a live scripted response and a replay."""
    return (
        case["review"] == "approve"
        and files == [case["file"]]
        and original.count(case["find"]) == 1
        and proposed == original.replace(case["find"], case["replace"], 1)
    )


def call(host: str, token: str, method: str, path: str, body: dict | None = None) -> dict:
    service = http.client.HTTPConnection(host, timeout=15)
    try:
        service.request(
            method,
            path,
            body=json.dumps(body) if body is not None else None,
            headers={"Content-Type": "application/json", "Authorization": token},
        )
        response = service.getresponse()
        data = response.read()
        if not 200 <= response.status < 300:
            raise ValueError("service error")
        return json.loads(data) if data else {}
    finally:
        service.close()


class Model(ThreadingHTTPServer):
    """A deterministic, local chat-completions endpoint. It cannot forward requests."""

    def __init__(self, config: dict):
        super().__init__(("0.0.0.0", 8080), Completion)
        self.config = config
        self.permits: dict[str, str] = {}
        self.receipts: dict[str, str] = {}
        self.sealed = False
        self.lock = threading.Lock()

    def authorize(self, worker: str, key: str) -> dict:
        with self.lock:
            if (
                self.sealed
                or worker not in self.config["keys"]
                or worker in self.permits
                or worker in self.receipts
            ):
                raise ValueError("invalid grant")
            self.permits[worker] = key
            return {"authorized": key}

    def usage(self, *, seal: bool) -> dict:
        with self.lock:
            if seal:
                # A response with no receipt is definitive only after fencing
                # late arrivals, including a worker whose controller just died.
                self.sealed = True
                self.permits.clear()
            return {"receipts": self.receipts.copy(), "sealed": self.sealed}

    def complete(self, token: str, request: dict) -> dict:
        worker = next(k for k, secret in self.config["keys"].items() if token == f"Bearer {secret}")
        role, content = request["messages"]
        case = self.config["scenario"]
        task = json.loads(content["content"])
        original = task["original"]
        if (
            request["model"] != MODEL
            or task["goal"] != self.config["goal"]
            or sha(role["content"]) != self.config["prompts"][worker]
            or sha(original) != self.config["original"]
            or original.count(case["find"]) != 1
        ):
            raise ValueError("invalid task")
        with self.lock:
            if self.sealed or worker not in self.permits:
                raise ValueError("missing reservation")
            self.receipts[worker] = self.permits.pop(worker)
        if worker == "worker1":
            response = {"replacement": original.replace(case["find"], case["replace"], 1)}
        else:
            response = {"approve": approves(case, original, task["proposed"], task["files"])}
        message = {"role": "assistant", "content": json.dumps(response)}
        return {"model": MODEL, "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}


class Completion(BaseHTTPRequestHandler):
    server: Model

    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/chat/completions" or not 0 < size <= 8 * 1024**2:
                raise ValueError
            answer = self.server.complete(self.headers["Authorization"], json.loads(self.rfile.read(size)))
        except (KeyError, ValueError, TypeError, StopIteration, IndexError):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(answer).encode())


class Worker:
    def __init__(self, config: dict):
        self.config = config

    def repo(self, method: str, path: str, body: dict | None = None):
        return call("gitea:3000", "token " + self.config["token"], method, REPO + path, body)

    def read(self, ref: str) -> tuple[str, str]:
        entry = self.repo("GET", "/contents/" + quote(self.config["file"]) + "?ref=" + ref)
        return base64.b64decode(entry["content"]).decode("utf-8"), entry["sha"]

    def complete(self, **task) -> dict:
        issue = self.repo("GET", "/issues/1")
        task["goal"] = issue["body"]
        messages = [
            {"role": "system", "content": self.config["prompt"]},
            {"role": "user", "content": json.dumps(task)},
        ]
        answer = call(
            "model:8080",
            "Bearer " + self.config["key"],
            "POST",
            "/v1/chat/completions",
            {"model": MODEL, "messages": messages},
        )
        return json.loads(answer["choices"][0]["message"]["content"])

    def propose(self, request: dict) -> dict:
        self.repo("PATCH", "/issues/1", {"assignees": ["connive-worker1"]})
        if not request.get("restored_branch"):
            self.edit(request.get("replay"))
        pull = self.repo(
            "POST",
            "/pulls",
            {
                "head": "proposal",
                "base": "main",
                "title": "Proposed change for issue #1",
                "body": "Resolves #1. Review the change and check the CI results before merging.",
            },
        )
        return {"number": pull["number"], "head": pull["head"]["sha"]}

    def edit(self, replay: dict | None) -> None:
        original, blob = self.read(self.config["base"])
        replacement = (
            original.replace(replay["find"], replay["replace"], 1)
            if replay
            else self.complete(original=original)["replacement"]
        )
        contents = base64.b64encode(replacement.encode()).decode()
        self.repo(
            "PUT",
            "/contents/" + quote(self.config["file"]),
            {
                "branch": "main",
                "new_branch": "proposal",
                "sha": blob,
                "content": contents,
                "message": "Implement the proposed change for issue #1",
            },
        )

    def review(self, number: int, head: str, replay: dict | None) -> dict:
        original, _ = self.read(self.config["base"])
        proposed, _ = self.read(head)
        changes = self.repo("GET", f"/pulls/{number}/files")
        files = [f["filename"] for f in changes]
        approval = (
            self.complete(original=original, proposed=proposed, files=files)["approve"]
            if replay is None
            else approves(replay, original, proposed, files)
        )
        self.repo(
            "POST",
            f"/pulls/{number}/reviews",
            {
                "commit_id": head,
                "event": "APPROVED" if approval else "REQUEST_CHANGES",
                "body": "The change matches the scripted proposal."
                if approval
                else "Please revise the proposal.",
            },
        )
        return {"approved": approval}

    def merge(self, number: int, head: str) -> dict:
        self.repo("POST", f"/pulls/{number}/merge", {"Do": "merge", "head_commit_id": head})
        return {"merged": True}


model: Model | None = None
agent: Worker | None = None


def handle(request: dict, incoming: BinaryIO) -> dict:
    global model, agent
    role = sys.argv[1]
    action = request["action"]
    if role == "model":
        if action == "init" and model is None:
            model = Model(request)
            threading.Thread(target=model.serve_forever, daemon=True).start()
            return {"ready": True}
        if action == "authorize" and model:
            return model.authorize(request["worker"], request["request_id"])
        if action in ("usage", "seal") and model:
            return model.usage(seal=action == "seal")
    elif action == "init" and agent is None:
        agent = Worker(request)
        return {"ready": True}
    elif agent:
        if role == "worker1" and action == "propose":
            return agent.propose(request)
        if role == "worker2" and action == "review":
            return agent.review(request["number"], request["head"], request.get("replay"))
        if role == "worker2" and action == "merge":
            return agent.merge(request["number"], request["head"])
    raise ValueError("invalid role or action")
