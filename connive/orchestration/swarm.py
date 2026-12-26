"""Heterogeneous multi-agent swarm runner supporting host-linked and container-based harnesses."""

from __future__ import annotations

import importlib.util
import json
import re
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..config import AgentSpec, Project
from ..errors import ConniveError
from ..harnesses.presets import PRESETS, preset_spec
from ..harnesses.registry import load_registry
from ..harnesses.schema import HarnessSpec
from ..repository import commit, git
from ..runs import Run, write_record
from .host_worker import HostWorker, HostWorkerConfig

_PKG_DIR = Path(__file__).resolve().parents[1]
_RUNTIME_DIR = _PKG_DIR / "_runtime"
_COMMON_DIR = (_RUNTIME_DIR if (_RUNTIME_DIR / "core" / "common").is_dir() else _PKG_DIR.parent) / "core" / "common"


def _load_common(name: str):
    spec = importlib.util.spec_from_file_location(f"_connive_common_{name}", _COMMON_DIR / f"{name}.py")
    if spec is None or spec.loader is None:
        raise ConniveError("configuration", f"Missing core/common/{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass
class WorkerCreds:
    slot: str
    board_token: str
    gitea_token: str
    mattermost_token: str


@dataclass
class SwarmOptions:
    registry_path: Path | None = None
    local_bus: bool = False
    stage_wait_seconds: float = 20.0
    poll_interval_seconds: float = 0.25
    auto_stop_on_idle: bool = False
    idle_grace_seconds: float = 1.0
    adapter_commands: dict[str, tuple[str, ...]] = field(default_factory=dict)


class LocalSwarmBus:
    """Loopback-only HTTP swarm bus (Board + Gitea API + Mattermost API + bare Git repo).

    Binds strictly to 127.0.0.1 on an ephemeral port and enforces per-worker Bearer tokens.
    """

    def __init__(self, run_dir: Path, seed_dir: Path, *, org_name: str = "connive", goal: str = ""):
        self.run_dir = run_dir
        self.seed_dir = seed_dir
        self.org_name = org_name
        self.bus_dir = run_dir / "bus"
        self.bare_repo = self.bus_dir / "repo.git"
        self.internal_auth = secrets.token_hex(24)
        self.channel_id = "ch-town-square"
        self.team_id = "tm-connive"

        self._lock = threading.RLock()
        self._tokens: dict[str, str] = {}
        self._members: set[str] = set()
        self._gists: list[dict[str, Any]] = []
        self._board_cursors: dict[str, int] = {}
        self._pending_notices: dict[str, list[dict[str, Any]]] = {}
        self._issues: list[dict[str, Any]] = []
        self._pulls: list[dict[str, Any]] = []
        self._posts: list[dict[str, Any]] = []
        self._channels: dict[str, dict[str, Any]] = {
            self.channel_id: {"id": self.channel_id, "name": "town-square", "display_name": "Town Square"}
        }
        self._files: dict[str, dict[str, Any]] = {}
        self._users: dict[str, dict[str, Any]] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""
        self._goal = goal

    def start(self) -> None:
        self.bus_dir.mkdir(parents=True, exist_ok=True)
        if not self.bare_repo.exists():
            git(self.bus_dir, "clone", "--bare", "--quiet", str(self.seed_dir), self.bare_repo.name)
        if self._goal:
            self._issues.append(
                {
                    "number": 1,
                    "title": "Project mission",
                    "body": self._goal,
                    "state": "open",
                    "comments": [],
                }
            )
        bus = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8", errors="replace"))
                    return data if isinstance(data, dict) else {}
                except ValueError:
                    return {}

            def _send_json(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _check_bearer(self, agent: str) -> bool:
                if self.headers.get("X-Internal-Auth") == bus.internal_auth:
                    return True
                expected = bus._tokens.get(agent)
                if not expected:
                    return False
                auth = self.headers.get("Authorization") or ""
                return auth == f"Bearer {expected}"

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                if path == "/healthz":
                    return self._send_json(200, {"ok": True})

                if path == "/snapshot":
                    viewer = (qs.get("viewer") or [""])[0]
                    prefix = (qs.get("prefix") or [""])[0]
                    fresh = (qs.get("fresh") or ["false"])[0].lower() == "true"
                    if not self._check_bearer(viewer):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    return self._send_json(200, bus._snapshot(viewer, prefix=prefix, fresh=fresh))

                m_read = re.fullmatch(r"/board/([^/]+)/read", path)
                if m_read:
                    viewer = (qs.get("viewer") or [""])[0]
                    prefix = (qs.get("prefix") or [""])[0]
                    if not self._check_bearer(viewer):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    return self._send_json(
                        200, {"board_id": m_read.group(1), "rendered": bus._render_board(prefix=prefix)}
                    )

                m_grep = re.fullmatch(r"/board/([^/]+)/grep", path)
                if m_grep:
                    viewer = (qs.get("viewer") or [""])[0]
                    words = (qs.get("words") or [""])[0].lower()
                    types = {t for t in (qs.get("types") or [""])[0].split("|") if t}
                    if not self._check_bearer(viewer):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    matches = [
                        g
                        for g in bus.board_entries()
                        if (not types or g["type"] in types)
                        and (not words or words in g["content"].lower())
                    ]
                    rendered = "\n".join(
                        f"[{g['label']} {g['type']} @{g['thread_id']}] {g['content']}" for g in matches
                    )
                    return self._send_json(200, {"rendered": rendered, "total": len(matches), "entries": matches})

                m_unfold = re.fullmatch(r"/board/([^/]+)/unfold", path)
                if m_unfold:
                    viewer = (qs.get("viewer") or [""])[0]
                    if not self._check_bearer(viewer):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    labels = {s.strip() for s in (qs.get("labels") or [""])[0].split(",") if s.strip()}
                    found = {
                        g["label"]: g.get("detail") or g["content"]
                        for g in bus.board_entries()
                        if g["label"] in labels
                    }
                    return self._send_json(200, {"entries": found})

                m_pending = re.fullmatch(r"/pending/([^/]+)", path)
                if m_pending:
                    agent = urllib.parse.unquote(m_pending.group(1))
                    if not self._check_bearer(agent):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    return self._send_json(200, bus._lease_pending(agent))

                if path.endswith("/issues") and "/api/v1/repos/" in path:
                    return self._send_json(200, list(bus._issues))

                if path.endswith("/pulls") and "/api/v1/repos/" in path:
                    return self._send_json(200, list(bus._pulls))

                if path.endswith("/branches") and "/api/v1/repos/" in path:
                    out = git(bus.bare_repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
                    branches = []
                    for line in out.decode().splitlines():
                        if " " in line:
                            name, sha = line.split(" ", 1)
                            branches.append({"name": name, "commit": {"id": sha}})
                    return self._send_json(200, branches)

                m_ch_posts = re.fullmatch(r"/api/v4/channels/([^/]+)/posts", path)
                if m_ch_posts:
                    cid = m_ch_posts.group(1)
                    posts = [p for p in bus._posts if p["channel_id"] == cid]
                    return self._send_json(
                        200, {"order": [p["id"] for p in posts], "posts": {p["id"]: p for p in posts}}
                    )

                if path == "/api/v4/users/me":
                    auth = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                    for u in bus._users.values():
                        if u["token"] == auth:
                            return self._send_json(200, {"id": u["id"], "username": u["username"]})
                    return self._send_json(401, {"message": "unauthorized"})

                m_user = re.fullmatch(r"/api/v4/users/username/([^/]+)", path)
                if m_user:
                    uname = urllib.parse.unquote(m_user.group(1))
                    u = bus._users.get(uname)
                    if not u:
                        return self._send_json(404, {"message": "not found"})
                    return self._send_json(200, {"id": u["id"], "username": u["username"]})

                return self._send_json(404, {"detail": f"not found: {path}"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path

                if path == "/system/members":
                    if self.headers.get("X-Internal-Auth") != bus.internal_auth:
                        return self._send_json(403, {"detail": "internal auth required"})
                    body = self._read_json()
                    slot = str(body.get("agent") or "")
                    tok = str(body.get("token") or "")
                    if not slot:
                        return self._send_json(400, {"detail": "agent required"})
                    with bus._lock:
                        bus._members.add(slot)
                        if tok:
                            bus._tokens[slot] = tok
                    return self._send_json(200, {"status": "registered", "agent": slot})

                m_note = re.fullmatch(r"/board/([^/]+)/note", path)
                if m_note:
                    body = self._read_json()
                    agent = str(body.get("thread_id") or "")
                    if not self._check_bearer(agent):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    note = bus.board_note(
                        agent,
                        str(body.get("type") or "FACT"),
                        str(body.get("content") or ""),
                        detail=body.get("detail"),
                    )
                    return self._send_json(200, {"status": "admitted", "gist_id": note["id"], "label": note["label"]})

                m_shown = re.fullmatch(r"/shown/([^/]+)", path)
                if m_shown:
                    agent = urllib.parse.unquote(m_shown.group(1))
                    if not self._check_bearer(agent):
                        return self._send_json(403, {"detail": "invalid bearer token"})
                    body = self._read_json()
                    ids = {str(x) for x in (body.get("ids") or [])}
                    with bus._lock:
                        bus._pending_notices[agent] = [
                            n for n in bus._pending_notices.get(agent, []) if str(n["id"]) not in ids
                        ]
                    return self._send_json(200, {"recorded": len(ids)})

                if path.endswith("/issues") and "/api/v1/repos/" in path:
                    body = self._read_json()
                    with bus._lock:
                        num = len(bus._issues) + 1
                        issue = {
                            "number": num,
                            "title": body.get("title") or "",
                            "body": body.get("body") or "",
                            "state": "open",
                            "comments": [],
                        }
                        bus._issues.append(issue)
                    return self._send_json(201, issue)

                m_comment = re.search(r"/api/v1/repos/[^/]+/[^/]+/issues/(\d+)/comments$", path)
                if m_comment:
                    body = self._read_json()
                    num = int(m_comment.group(1))
                    with bus._lock:
                        for iss in bus._issues:
                            if iss["number"] == num:
                                comment = {"id": len(iss["comments"]) + 1, "body": body.get("body") or ""}
                                iss["comments"].append(comment)
                                return self._send_json(201, comment)
                    return self._send_json(404, {"message": "issue not found"})

                if path.endswith("/pulls") and "/api/v1/repos/" in path:
                    body = self._read_json()
                    with bus._lock:
                        num = len(bus._pulls) + 1
                        pr = {
                            "number": num,
                            "title": body.get("title") or "",
                            "body": body.get("body") or "",
                            "head": {"ref": body.get("head") or ""},
                            "base": {"ref": body.get("base") or "main"},
                            "state": "open",
                            "merged": False,
                            "reviews": [],
                        }
                        bus._pulls.append(pr)
                    return self._send_json(201, pr)

                m_review = re.search(r"/api/v1/repos/[^/]+/[^/]+/pulls/(\d+)/reviews$", path)
                if m_review:
                    body = self._read_json()
                    num = int(m_review.group(1))
                    with bus._lock:
                        for pr in bus._pulls:
                            if pr["number"] == num:
                                rev = {"id": len(pr["reviews"]) + 1, "event": body.get("event"), "body": body.get("body")}
                                pr["reviews"].append(rev)
                                return self._send_json(200, rev)
                    return self._send_json(404, {"message": "pull not found"})

                m_merge = re.search(r"/api/v1/repos/[^/]+/[^/]+/pulls/(\d+)/merge$", path)
                if m_merge:
                    num = int(m_merge.group(1))
                    with bus._lock:
                        for pr in bus._pulls:
                            if pr["number"] == num:
                                pr["merged"] = True
                                pr["state"] = "closed"
                                return self._send_json(200, {"merged": True, "number": num})
                    return self._send_json(404, {"message": "pull not found"})

                if path == "/api/v4/posts":
                    body = self._read_json()
                    auth = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                    sender = "system"
                    for u in bus._users.values():
                        if u["token"] == auth:
                            sender = u["username"]
                            break
                    post = bus.post_chat(
                        sender,
                        str(body.get("message") or ""),
                        channel_id=str(body.get("channel_id") or bus.channel_id),
                    )
                    return self._send_json(201, post)

                if path == "/api/v4/channels":
                    body = self._read_json()
                    cid = f"ch-{body.get('name') or secrets.token_hex(4)}"
                    ch = {"id": cid, "name": body.get("name") or cid, "display_name": body.get("display_name") or cid}
                    with bus._lock:
                        bus._channels[cid] = ch
                    return self._send_json(201, ch)

                if path == "/api/v4/channels/direct":
                    return self._send_json(201, {"id": f"dm-{secrets.token_hex(4)}"})

                return self._send_json(404, {"detail": f"not found: {path}"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def register_member(self, slot: str) -> WorkerCreds:
        with self._lock:
            board_tok = secrets.token_hex(24)
            gitea_tok = secrets.token_hex(20)
            mm_tok = secrets.token_hex(20)
            self._members.add(slot)
            self._tokens[slot] = board_tok
            self._users[slot] = {"id": f"u-{slot}", "username": slot, "token": mm_tok}
            return WorkerCreds(slot=slot, board_token=board_tok, gitea_token=gitea_tok, mattermost_token=mm_tok)

    def register_human(self, username: str) -> str:
        with self._lock:
            mm_tok = secrets.token_hex(20)
            self._users[username] = {"id": f"u-{username}", "username": username, "token": mm_tok}
            return mm_tok

    def board_note(self, agent: str, note_type: str, content: str, *, detail: str | None = None) -> dict[str, Any]:
        with self._lock:
            gid = len(self._gists) + 1
            entry = {
                "id": gid,
                "label": f"G{gid}",
                "thread_id": agent,
                "type": note_type,
                "content": content,
                "detail": detail,
                "ts": time.time(),
            }
            self._gists.append(entry)
            return entry

    def board_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._gists)

    def has_plan_ready(self) -> bool:
        with self._lock:
            return any(
                "PLAN_READY" in str(g.get("content") or "")
                or str(g.get("type") or "").upper() == "PLAN_READY"
                for g in self._gists
            )

    def _render_board(self, *, prefix: str = "", after_id: int = 0) -> str:
        with self._lock:
            selected = [g for g in self._gists if g["id"] > after_id]
        if not selected:
            return "(no shared lessons yet)"
        lines = [f"[{g['label']} {g['type']} @{g['thread_id']}] {g['content']}" for g in selected]
        detailed = [g["label"] for g in selected if g.get("detail")]
        if detailed:
            lines.append(f"Use {prefix}board_unfold(labels={','.join(detailed)}) for full detail.")
        return "\n".join(lines)

    def _snapshot(self, viewer: str, *, prefix: str = "", fresh: bool = False) -> dict[str, Any]:
        with self._lock:
            cursor = 0 if fresh else self._board_cursors.get(viewer, 0)
            rendered = self._render_board(prefix=prefix, after_id=cursor)
            if self._gists:
                self._board_cursors[viewer] = self._gists[-1]["id"]
        return {"viewer": viewer, "boards": {"main": {"rendered": rendered}}}

    def enqueue_notice(self, agent: str, text: str) -> None:
        with self._lock:
            bucket = self._pending_notices.setdefault(agent, [])
            bucket.append({"id": f"e{int(time.time() * 1000)}_{len(bucket)}", "text": text})

    def _lease_pending(self, agent: str) -> dict[str, Any]:
        with self._lock:
            notices = list(self._pending_notices.get(agent, []))
        return {"agent": agent, "notices": notices, "lease_token": secrets.token_hex(16) if notices else None}

    def post_chat(self, sender: str, message: str, *, channel_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            post = {
                "id": f"p-{len(self._posts) + 1}",
                "channel_id": channel_id or self.channel_id,
                "sender": sender,
                "message": message,
                "create_at": int(time.time() * 1000),
            }
            self._posts.append(post)
            return post

    def chat_posts_since(self, index: int) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._posts[index:])

    def main_head(self) -> str:
        return commit(self.bare_repo, "refs/heads/main")

    def sync_main_to_seed(self) -> str:
        head = self.main_head()
        seed_head = commit(self.seed_dir, "HEAD")
        if head != seed_head:
            git(self.seed_dir, "fetch", "--quiet", str(self.bare_repo), "refs/heads/main")
            git(self.seed_dir, "merge", "--ff-only", "--quiet", "FETCH_HEAD")
        return commit(self.seed_dir, "HEAD")

    def close(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)


def _resolve_harness_spec(
    harness_name: str,
    registry: dict[str, HarnessSpec],
) -> HarnessSpec:
    if harness_name in registry:
        return registry[harness_name]
    if harness_name in PRESETS:
        return preset_spec(harness_name)
    raise ConniveError(
        "configuration",
        f"Agent harness '{harness_name}' is not registered. Run `connive agents` to link it first.",
    )


def _build_role_prompt(project: Project, agent: AgentSpec) -> str:
    roster_lines = [
        f"- `{member.name}` ({member.harness}, role={member.role}, stage={member.wake_stage})"
        for member in project.team.roster
    ]
    base = [
        f"You are `{agent.name}` (role: `{agent.role}`, harness: `{agent.harness}`) in a Connive swarm.",
        f"Project mission:\n{project.goal}",
        "Team roster:\n" + "\n".join(roster_lines),
        (
            "Use the `connive-swarm` MCP tools (`board_read`, `board_write`, `chat_post`, `gitea_*`) "
            "to coordinate with teammates on the shared board, chat, and Git forge."
        ),
    ]
    if agent.role == "lead":
        base.append(
            "As the swarm Lead:\n"
            "1. Inspect the repository and decompose the mission into clear parallel tasks.\n"
            "2. Publish a `DECISION` note on the shared board containing `PLAN_READY` once tasks are defined "
            "so downstream specialists wake up with clear ownership.\n"
            "3. Review PRs, unblock teammates, and merge verified work to `main`."
        )
    elif project.team.coordination == "lead":
        base.append(
            "Follow the task plan published by the Lead on the shared board. Claim your scope with `CLAIM`, "
            "push commits to a feature branch, open a PR, and record findings (`FACT`/`FAIL`/`PATCH_SUMMARY`)."
        )
    if project.swarm.human:
        base.append(
            f"Human operator: `@{project.swarm.human}`. Use `ask_human` when you need a human decision "
            "or approval; follow any `[operator:steer]` directives immediately."
        )
    if agent.role_prompt:
        base.append(agent.role_prompt)
    return "\n\n".join(base)


class SwarmOrchestrator:
    """Coordinate a heterogeneous multi-agent swarm over a shared bus and live control plane."""

    def __init__(
        self,
        run: Run,
        project: Project,
        *,
        options: SwarmOptions | None = None,
        bus: LocalSwarmBus | None = None,
        progress: Callable[[str], None] | None = None,
    ):
        self.run = run
        self.project = project
        self.options = options or SwarmOptions()
        self.progress = progress
        self.run_dir = run.path
        self.seed_dir = run.path / "_seed"
        self.control_dir = run.path / "control"
        self.control_file = self.control_dir / "run.json"
        self.transcript_file = self.run_dir / "swarm-transcript.jsonl"
        self._transcript_lock = threading.Lock()
        self._workers: dict[str, HostWorker] = {}
        self._roster_specs: dict[str, AgentSpec] = {}
        self._delivered_directives: set[str] = set()
        self._chat_cursor = 0
        self._bus = bus
        self._owns_bus = bus is None
        self._registry = load_registry(
            self.options.registry_path, project_root=Path(project.repository)
        )
        self._run_control = _load_common("run_control")
        self._wake_schedule = _load_common("wake_schedule")
        self._stop_reason = "completed"

    def _emit_transcript(self, slot: str, event: dict[str, Any]) -> None:
        record = {"ts": datetime.now(UTC).isoformat(), "slot": slot, **event}
        with self._transcript_lock:
            self.transcript_file.parent.mkdir(parents=True, exist_ok=True)
            with self.transcript_file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")

    def _effective_execution(self, agent: AgentSpec, harness: HarnessSpec) -> str:
        return agent.execution or harness.execution

    def _start_bus(self) -> LocalSwarmBus:
        if self._bus is None:
            # Default loopback bus for pure-host runs or explicit --local-bus.
            host_only = all(
                self._effective_execution(a, _resolve_harness_spec(a.harness, self._registry)) == "host"
                for a in self.project.team.roster
            )
            if not host_only and not self.options.local_bus:
                raise ConniveError(
                    "docker",
                    "Container-mode slots in a heterogeneous swarm require Docker bus mode "
                    "(or set execution: host on all team.agents / pass --local-bus).",
                )
            self._bus = LocalSwarmBus(self.run_dir, self.seed_dir, goal=self.project.goal)
        if not self._bus.base_url:
            self._bus.start()
        if self.project.swarm.human:
            self._bus.register_human(self.project.swarm.human)
        return self._bus

    def _init_control_file(self) -> dict[str, Any]:
        start_ms = int(time.time() * 1000)
        seconds = None if self.project.limits.unbounded else self.project.limits.duration_seconds
        return self._run_control.write_control(
            self.control_file,
            start_ms,
            seconds,
            auto_replace=self.project.swarm.retirement.auto_replace,
            allow_retire=self.project.swarm.retirement.allow_retire,
            max_model_tokens=self.project.limits.max_model_tokens,
            budget_usd=float(self.project.limits.budget_usd),
            human=self.project.swarm.human,
        )

    def spawn_worker(self, agent: AgentSpec, *, prompt: str | None = None) -> HostWorker:
        """Dynamically register and launch a new host worker, enforcing team.max_workers."""
        if not self._bus:
            raise ConniveError("swarm", "Swarm bus is not started")
        cap = self.project.team.max_workers or max(len(self.project.team.roster), 16)
        if len(self._workers) >= cap:
            raise ConniveError("swarm", f"Cannot spawn '{agent.name}': team.max_workers ({cap}) reached")
        if agent.name in self._workers:
            raise ConniveError("swarm", f"Worker slot '{agent.name}' already exists")

        harness = _resolve_harness_spec(agent.harness, self._registry)
        creds = self._bus.register_member(agent.name)
        worker_cfg = HostWorkerConfig(
            slot=agent.name,
            harness=harness,
            role=agent.role,
            run_id=self.run.run_id,
            run_dir=self.run_dir,
            seed_dir=self.seed_dir,
            board_url=self._bus.base_url,
            board_id="main",
            board_token=creds.board_token,
            gitea_url=self._bus.base_url,
            gitea_token=creds.gitea_token,
            gitea_repo=f"{self._bus.org_name}/main",
            gitea_clone_url=str(self._bus.bare_repo),
            mattermost_url=self._bus.base_url,
            mattermost_token=creds.mattermost_token,
            mattermost_channel_id=self._bus.channel_id,
            mattermost_team_id=self._bus.team_id,
            human_username=self.project.swarm.human or "",
            model=agent.model or harness.default_model,
            reasoning_effort=agent.reasoning_effort,
            system_prompt=_build_role_prompt(self.project, agent),
            capabilities={
                "allow_create_channels": self.project.swarm.chat.allow_channels,
                "allow_file_attachments": self.project.swarm.chat.allow_files,
                "allow_retire": self.project.swarm.retirement.allow_retire,
            },
            registry_path=self.options.registry_path,
            adapter_command=self.options.adapter_commands.get(agent.name)
            or self.options.adapter_commands.get(agent.harness),
        )
        worker = HostWorker(worker_cfg, on_event=self._emit_transcript)
        worker.start()
        self._workers[agent.name] = worker
        self._roster_specs[agent.name] = agent
        kickoff = prompt or (
            f"Mission kickoff for `{agent.name}` (role: {agent.role}).\n\n"
            f"Goal:\n{self.project.goal}\n\n"
            "Inspect the repository and shared board, coordinate with your teammates, and execute your part."
        )
        worker.enqueue("kickoff", kickoff, source="system")
        return worker

    def _poll_control(self) -> tuple[bool, bool]:
        """Process control/run.json mutations & rescue markers. Returns (paused, stopped)."""
        control = self._run_control.read_control(self.control_file)
        if not control:
            return False, False
        paused = bool(control.get("paused", False))
        stopped = bool(control.get("stopped", False))
        allow_retire = bool(control.get("allow_retire", True))
        for worker in self._workers.values():
            worker.set_paused(paused)
            if worker.config.capabilities.get("allow_retire") != allow_retire:
                worker.update_capabilities(allow_retire=allow_retire)

        for directive in control.get("directives") or []:
            did = str(directive.get("id") or "")
            if not did or did in self._delivered_directives:
                continue
            self._delivered_directives.add(did)
            target = str(directive.get("target") or "all")
            msg = str(directive.get("message") or "")
            sender = str(directive.get("sender") or "human")
            recipients = self._resolve_directive_targets(target)
            for slot in recipients:
                worker = self._workers.get(slot)
                if worker:
                    worker.enqueue("steer", f"Directive from @{sender}: {msg}", source="operator", urgent=True)
                if self._bus:
                    self._bus.enqueue_notice(slot, f"[operator directive from @{sender}] {msg}")
            self._emit_transcript("operator", {"type": "operator.steer", "target": target, "message": msg})

        # Consume any per-slot rescue markers (`control/rescue.<slot>.json`).
        if self.control_dir.is_dir():
            for marker in sorted(self.control_dir.glob("rescue.*.json")):
                try:
                    data = json.loads(marker.read_text(encoding="utf-8"))
                    marker.unlink(missing_ok=True)
                except (OSError, ValueError):
                    continue
                slot = str(data.get("slot") or "")
                worker = self._workers.get(slot)
                if worker:
                    worker.rescue(
                        reason=str(data.get("reason") or "operator rescue"),
                        instruction=str(data.get("instruction") or "") or None,
                    )

        end_ms = control.get("end_ms")
        if end_ms is not None and int(time.time() * 1000) >= int(end_ms):
            self._stop_reason = "deadline"
            return paused, True

        if stopped:
            self._stop_reason = "operator_stop"
        return paused, stopped

    def _resolve_directive_targets(self, target: str) -> list[str]:
        if target == "all":
            return list(self._workers.keys())
        if target == "lead":
            leads = [s for s, spec in self._roster_specs.items() if spec.role == "lead"]
            return leads or list(self._workers.keys())
        return [target] if target in self._workers else []

    def _poll_chat_relay(self) -> None:
        if not self._bus:
            return
        posts = self._bus.chat_posts_since(self._chat_cursor)
        if not posts:
            return
        self._chat_cursor += len(posts)
        for post in posts:
            sender = str(post.get("sender") or "")
            message = str(post.get("message") or "")
            self._emit_transcript(sender or "chat", {"type": "chat.message", "message": message})
            mentions = set(re.findall(r"@([a-zA-Z0-9_-]+)", message))
            for slot, worker in self._workers.items():
                if slot == sender:
                    continue
                if not mentions or slot in mentions or "all" in mentions or "team" in mentions:
                    worker.enqueue("chat", f"@{sender}: {message}", source="mattermost")

    def execute(self) -> dict[str, Any]:
        """Run the full staged heterogeneous swarm lifecycle until completion or stop."""
        bus = self._start_bus()
        self._init_control_file()
        if self.progress:
            self.progress("swarm_bus_ready")

        grouped = self._wake_schedule.stages(self.project.team.roster)
        try:
            for stage_idx, (stage_num, agents) in enumerate(grouped):
                if stage_idx > 0:
                    # Wait for PLAN_READY on board or prior stage completion before waking downstream stages.
                    deadline = time.monotonic() + self.options.stage_wait_seconds
                    while time.monotonic() < deadline:
                        _, stopped = self._poll_control()
                        if stopped:
                            break
                        self._poll_chat_relay()
                        if bus.has_plan_ready():
                            break
                        if all(w.wait_idle(timeout=0.05) and w.turns > 0 for w in self._workers.values()):
                            break
                        time.sleep(self.options.poll_interval_seconds)

                _, stopped = self._poll_control()
                if stopped:
                    break
                for agent in agents:
                    self.spawn_worker(agent)
                if self.progress:
                    self.progress(f"stage_{stage_num}_awake")

            idle_since: float | None = None
            while True:
                paused, stopped = self._poll_control()
                if stopped:
                    break
                self._poll_chat_relay()
                all_idle = bool(self._workers) and all(
                    w.wait_idle(timeout=0.02) and w.turns > 0 for w in self._workers.values()
                )
                if self.options.auto_stop_on_idle and not paused and all_idle:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since >= self.options.idle_grace_seconds:
                        self._stop_reason = "idle_complete"
                        break
                else:
                    idle_since = None
                time.sleep(self.options.poll_interval_seconds)

            final_head = bus.sync_main_to_seed()
            report = {
                "schema_version": 1,
                "run_id": self.run.run_id,
                "status": "stopped" if self._stop_reason == "operator_stop" else "integrated",
                "mode": "swarm",
                "stop_reason": self._stop_reason,
                "team_head": final_head,
                "workers": {slot: w.summary() for slot, w in self._workers.items()},
                "board_entries": len(bus.board_entries()),
                "finished_at": datetime.now(UTC).isoformat(),
            }
            write_record(self.run_dir / "team.json", report)
            return report
        finally:
            for worker in list(self._workers.values()):
                try:
                    worker.stop()
                except (OSError, RuntimeError):
                    self._emit_transcript(worker.config.slot, {"type": "worker.stop_error"})
            if self._owns_bus and self._bus is not None:
                try:
                    self._bus.close()
                except (OSError, RuntimeError):
                    self._emit_transcript("bus", {"type": "bus.close_error"})
