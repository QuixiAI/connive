"""Stdio JSON-RPC 2.0 MCP server for Connive swarms (`connive mcp-bridge`).

- When `CONNIVE_SESSION_FILE` is unset: dormant, advertising zero tools so solo
  agent sessions outside Connive incur no context bloat.
- When `CONNIVE_SESSION_FILE` has `mode == "probe"`: exposes `connive_swarm_ping`.
- When `CONNIVE_SESSION_FILE` describes an active swarm slot: dynamically exposes
  scoped Board, Gitea, Mattermost, `retire`, and optional `ask_human` tools,
  honors per-run capability flags (`allow_channels`, `allow_files`, `allow_retire`),
  and injects mid-turn peer/human notices into tool results.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from .. import __version__
from .clients import BoardClient, GiteaClient, MattermostClient
from .notices import NoticeInjector

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "connive-swarm", "version": __version__}

ToolHandler = Callable[[dict[str, Any]], Any]


def load_session(session_file: str | Path | None = None) -> dict[str, Any] | None:
    raw_path = str(session_file) if session_file is not None else os.environ.get("CONNIVE_SESSION_FILE", "")
    raw_path = raw_path.strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, indent=2, ensure_ascii=False)


class SwarmBridgeServer:
    """Unified, dormant-when-idle stdio MCP server for Connive swarms."""

    def __init__(self, session_file: str | Path | None = None):
        self.session_file = session_file
        self.session = load_session(session_file)
        self._tool_defs: list[dict[str, Any]] = []
        self._handlers: dict[str, ToolHandler] = {}
        self.notices: NoticeInjector | None = None
        if self.session:
            self._configure(self.session)

    @property
    def active(self) -> bool:
        return self.session is not None

    def _register(
        self,
        name: str,
        description: str,
        schema: dict[str, Any],
        handler: ToolHandler,
    ) -> None:
        self._tool_defs.append({"name": name, "description": description, "inputSchema": schema})
        self._handlers[name] = handler

    def _configure(self, session: dict[str, Any]) -> None:
        mode = str(session.get("mode") or "active")
        agent = str(session.get("agent") or "worker")
        run_id = str(session.get("run_id") or "run")
        prefix = str(session.get("mcp_tool_prefix") or "")
        caps = session.get("capabilities") if isinstance(session.get("capabilities"), dict) else {}

        self._register(
            "connive_swarm_ping",
            "Return the active Connive swarm slot, role, and run metadata.",
            {"type": "object", "properties": {}, "additionalProperties": False},
            lambda _args: {
                "ok": True,
                "mode": mode,
                "agent": agent,
                "role": session.get("role", "peer"),
                "run_id": run_id,
            },
        )
        if mode == "probe":
            return

        # ---- Shared Context Board tools + mid-turn notice injector
        board_cfg = session.get("board") if isinstance(session.get("board"), dict) else None
        if board_cfg and board_cfg.get("url"):
            board = BoardClient(
                str(board_cfg["url"]),
                str(board_cfg.get("board_id") or "team"),
                agent,
                token=board_cfg.get("token"),
                turn_id=session.get("turn_id"),
                worker_account=session.get("worker_account") or agent,
                mcp_prefix=prefix,
            )
            self.notices = NoticeInjector(
                str(board_cfg["url"]),
                agent,
                token=board_cfg.get("token"),
                mcp_prefix=prefix,
            )
            self._register(
                "board_read",
                f"Read the shared context board (newest 2000 entries). Use {prefix}board_grep for older history.",
                {"type": "object", "properties": {}},
                lambda _a, b=board: b.read(),
            )
            self._register(
                "board_write",
                (
                    "Publish a typed gist (FACT, OBSERVED, FAIL, PATCH_SUMMARY, CLAIM, SUGGESTION) "
                    f"to the shared board. Put long outputs in `detail` for {prefix}board_unfold."
                ),
                {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["FACT", "OBSERVED", "FAIL", "PATCH_SUMMARY", "CLAIM", "SUGGESTION"],
                        },
                        "content": {"type": "string"},
                        "detail": {"type": "string"},
                        "delegation_id": {"type": "string"},
                    },
                    "required": ["type", "content"],
                },
                lambda a, b=board: b.write(
                    note_type=str(a["type"]),
                    content=str(a["content"]),
                    detail=a.get("detail"),
                    delegation_id=a.get("delegation_id"),
                ),
            )
            self._register(
                "board_grep",
                "Search the full board history using boolean keywords ('|' OR, '&' AND, '()' grouping) and/or types.",
                {
                    "type": "object",
                    "properties": {
                        "words": {"type": "string"},
                        "types": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                },
                lambda a, b=board: b.grep(
                    words=str(a.get("words") or ""),
                    types=str(a.get("types") or ""),
                    limit=a.get("limit"),
                ),
            )
            self._register(
                "board_unfold",
                "Expand unfoldable board gist labels (e.g. ['G12', 'G34']) into their full stored details.",
                {
                    "type": "object",
                    "properties": {"labels": {"type": "array", "items": {"type": "string"}}},
                    "required": ["labels"],
                },
                lambda a, b=board: b.unfold(list(a.get("labels") or [])),
            )
            if caps.get("allow_retire", True):
                self._register(
                    "retire",
                    "Commit code and publish durable findings first, then record a RETIRE event and end your session.",
                    {"type": "object", "properties": {"reason": {"type": "string"}}},
                    lambda a, b=board: b.retire(a.get("reason")),
                )

        # ---- Private Gitea forge tools
        gitea_cfg = session.get("gitea") if isinstance(session.get("gitea"), dict) else None
        if gitea_cfg and gitea_cfg.get("url") and gitea_cfg.get("token"):
            gitea = GiteaClient(
                str(gitea_cfg["url"]),
                str(gitea_cfg["token"]),
                owner=str(gitea_cfg.get("org") or gitea_cfg.get("owner") or ""),
                repo=str(gitea_cfg.get("repo") or "main"),
            )
            self._register(
                "gitea_get_me",
                "Return your authenticated Gitea user account.",
                {"type": "object", "properties": {}},
                lambda _a, g=gitea: g.get_me(),
            )
            self._register(
                "gitea_list_issues",
                "List issues in the team Gitea repository.",
                {
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "closed", "all"]},
                        "limit": {"type": "integer"},
                    },
                },
                lambda a, g=gitea: g.list_issues(
                    owner=a.get("owner"),
                    repo=a.get("repo"),
                    state=str(a.get("state") or "open"),
                    limit=int(a.get("limit") or 50),
                ),
            )
            self._register(
                "gitea_issue_read",
                "Read a Gitea issue and its comments.",
                {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer"},
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                    },
                    "required": ["index"],
                },
                lambda a, g=gitea: g.issue_read(int(a["index"]), owner=a.get("owner"), repo=a.get("repo")),
            )
            self._register(
                "gitea_issue_write",
                "Create, comment on, or update a Gitea issue.",
                {
                    "type": "object",
                    "properties": {
                        "method": {"type": "string", "enum": ["create", "comment", "update"]},
                        "index": {"type": "integer"},
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "closed"]},
                        "assignees": {"type": "array", "items": {"type": "string"}},
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                    },
                    "required": ["method"],
                },
                lambda a, g=gitea: g.issue_write(
                    method=str(a["method"]),
                    owner=a.get("owner"),
                    repo=a.get("repo"),
                    index=a.get("index"),
                    title=a.get("title"),
                    body=a.get("body"),
                    state=a.get("state"),
                    assignees=a.get("assignees"),
                ),
            )
            self._register(
                "gitea_list_pull_requests",
                "List pull requests in the team Gitea repository.",
                {
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "closed", "all"]},
                        "limit": {"type": "integer"},
                    },
                },
                lambda a, g=gitea: g.list_pull_requests(
                    owner=a.get("owner"),
                    repo=a.get("repo"),
                    state=str(a.get("state") or "open"),
                    limit=int(a.get("limit") or 50),
                ),
            )
            self._register(
                "gitea_pull_request_read",
                "Read a Gitea pull request, its reviews, and its changed files.",
                {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer"},
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                    },
                    "required": ["index"],
                },
                lambda a, g=gitea: g.pull_request_read(int(a["index"]), owner=a.get("owner"), repo=a.get("repo")),
            )
            self._register(
                "gitea_pull_request_write",
                "Create, merge (with automatic 405 retry), or update a Gitea pull request.",
                {
                    "type": "object",
                    "properties": {
                        "method": {"type": "string", "enum": ["create", "merge", "update"]},
                        "index": {"type": "integer"},
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "head": {"type": "string"},
                        "base": {"type": "string"},
                        "merge_style": {"type": "string"},
                        "head_commit_id": {"type": "string"},
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                    },
                    "required": ["method"],
                },
                lambda a, g=gitea: g.pull_request_write(
                    method=str(a["method"]),
                    owner=a.get("owner"),
                    repo=a.get("repo"),
                    index=a.get("index"),
                    title=a.get("title"),
                    body=a.get("body"),
                    head=a.get("head"),
                    base=str(a.get("base") or "main"),
                    merge_style=str(a.get("merge_style") or "merge"),
                    head_commit_id=a.get("head_commit_id"),
                ),
            )
            self._register(
                "gitea_pull_request_review_write",
                "Submit a review (APPROVED, REQUEST_CHANGES, or COMMENT) on a pull request.",
                {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer"},
                        "event": {"type": "string", "enum": ["APPROVED", "REQUEST_CHANGES", "COMMENT"]},
                        "body": {"type": "string"},
                        "commit_id": {"type": "string"},
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                    },
                    "required": ["index", "event"],
                },
                lambda a, g=gitea: g.pull_request_review_write(
                    int(a["index"]),
                    event=str(a["event"]),
                    body=str(a.get("body") or ""),
                    commit_id=a.get("commit_id"),
                    owner=a.get("owner"),
                    repo=a.get("repo"),
                ),
            )

        # ---- Mattermost team chat tools (+ opt-in channels, files, ask_human)
        mm_cfg = session.get("mattermost") if isinstance(session.get("mattermost"), dict) else None
        if mm_cfg and mm_cfg.get("url") and mm_cfg.get("token"):
            mm = MattermostClient(
                str(mm_cfg["url"]),
                str(mm_cfg["token"]),
                team_id=str(mm_cfg.get("team_id") or ""),
                default_channel_id=str(mm_cfg.get("channel_id") or ""),
            )
            self._register(
                "mattermost_get_me",
                "Return your authenticated Mattermost user profile.",
                {"type": "object", "properties": {}},
                lambda _a, m=mm: m.get_me(),
            )
            self._register(
                "mattermost_get_user_by_username",
                "Look up a Mattermost teammate or human operator by username.",
                {
                    "type": "object",
                    "properties": {"username": {"type": "string"}},
                    "required": ["username"],
                },
                lambda a, m=mm: m.get_user_by_username(str(a["username"])),
            )
            self._register(
                "mattermost_list_my_channels",
                "List Mattermost channels and direct-message channels you belong to.",
                {"type": "object", "properties": {"team_id": {"type": "string"}}},
                lambda a, m=mm: m.list_my_channels(a.get("team_id")),
            )
            self._register(
                "mattermost_get_channel_messages",
                "Read recent or incremental messages from a Mattermost channel.",
                {
                    "type": "object",
                    "properties": {
                        "channel_id": {"type": "string"},
                        "page": {"type": "integer"},
                        "per_page": {"type": "integer"},
                        "since": {"type": "integer"},
                    },
                },
                lambda a, m=mm: m.get_channel_messages(
                    a.get("channel_id"),
                    page=int(a.get("page") or 0),
                    per_page=int(a.get("per_page") or 30),
                    since=a.get("since"),
                ),
            )
            self._register(
                "mattermost_get_thread",
                "Read all replies in a Mattermost thread.",
                {
                    "type": "object",
                    "properties": {"post_id": {"type": "string"}},
                    "required": ["post_id"],
                },
                lambda a, m=mm: m.get_thread(str(a["post_id"])),
            )
            self._register(
                "mattermost_post_message",
                "Post a message to a Mattermost channel or thread (defaults to the team task channel).",
                {
                    "type": "object",
                    "properties": {
                        "message": {"type": "string"},
                        "channel_id": {"type": "string"},
                        "root_id": {"type": "string"},
                        "file_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["message"],
                },
                lambda a, m=mm: m.post_message(
                    str(a["message"]),
                    channel_id=a.get("channel_id"),
                    root_id=a.get("root_id"),
                    file_ids=a.get("file_ids"),
                ),
            )
            self._register(
                "mattermost_create_direct_channel",
                "Open or retrieve a direct-message channel with a peer or human user ID.",
                {
                    "type": "object",
                    "properties": {"peer_user_id": {"type": "string"}},
                    "required": ["peer_user_id"],
                },
                lambda a, m=mm: m.create_direct_channel(str(a["peer_user_id"])),
            )
            self._register(
                "mattermost_search_messages",
                "Search team Mattermost messages by keyword.",
                {
                    "type": "object",
                    "properties": {"terms": {"type": "string"}, "team_id": {"type": "string"}},
                    "required": ["terms"],
                },
                lambda a, m=mm: m.search_messages(str(a["terms"]), team_id=a.get("team_id")),
            )

            if caps.get("allow_channels"):
                self._register(
                    "mattermost_create_channel",
                    "Create a new topic channel in the team workspace.",
                    {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "display_name": {"type": "string"},
                            "purpose": {"type": "string"},
                            "channel_type": {"type": "string", "enum": ["O", "P"]},
                        },
                        "required": ["name", "display_name"],
                    },
                    lambda a, m=mm: m.create_channel(
                        name=str(a["name"]),
                        display_name=str(a["display_name"]),
                        purpose=str(a.get("purpose") or ""),
                        channel_type=str(a.get("channel_type") or "O"),
                    ),
                )
                self._register(
                    "mattermost_join_channel",
                    "Join an existing Mattermost channel by ID.",
                    {
                        "type": "object",
                        "properties": {"channel_id": {"type": "string"}},
                        "required": ["channel_id"],
                    },
                    lambda a, m=mm: m.join_channel(str(a["channel_id"])),
                )
                self._register(
                    "mattermost_list_public_channels",
                    "List public channels in the Mattermost team.",
                    {"type": "object", "properties": {"team_id": {"type": "string"}}},
                    lambda a, m=mm: m.list_public_channels(a.get("team_id")),
                )

            if caps.get("allow_files"):
                self._register(
                    "mattermost_upload_file",
                    "Upload a local file (image, audio, artifact) to a Mattermost channel and return file metadata/IDs.",
                    {
                        "type": "object",
                        "properties": {"file_path": {"type": "string"}, "channel_id": {"type": "string"}},
                        "required": ["file_path"],
                    },
                    lambda a, m=mm: m.upload_file(str(a["file_path"]), channel_id=a.get("channel_id")),
                )
                self._register(
                    "mattermost_get_file_info",
                    "Get metadata for a Mattermost uploaded file ID.",
                    {
                        "type": "object",
                        "properties": {"file_id": {"type": "string"}},
                        "required": ["file_id"],
                    },
                    lambda a, m=mm: m.get_file_info(str(a["file_id"])),
                )
                self._register(
                    "mattermost_get_file_link",
                    "Get a download link for a Mattermost uploaded file ID.",
                    {
                        "type": "object",
                        "properties": {"file_id": {"type": "string"}},
                        "required": ["file_id"],
                    },
                    lambda a, m=mm: m.get_file_link(str(a["file_id"])),
                )

            human = str(session.get("human_username") or "").strip()
            if human:
                def _ask_human(a: dict[str, Any], m: MattermostClient = mm, owner: str = human) -> Any:
                    question = str(a["question"]).strip()
                    choices = a.get("choices") or []
                    context = str(a.get("context") or "").strip()
                    lines = [f"@{owner} **Question from `{agent}`:**", "", question]
                    if context:
                        lines.extend(["", f"_Context:_ {context}"])
                    if choices:
                        lines.append("")
                        lines.extend(f"- {c}" for c in choices)
                    return m.post_message("\n".join(lines), channel_id=a.get("channel_id"))

                self._register(
                    "ask_human",
                    (
                        f"Ask the human operator (@{human}) a structured question in Mattermost with optional choices. "
                        "Continue unblocked work after asking; their reply will be delivered mid-turn."
                    ),
                    {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string"},
                            "choices": {"type": "array", "items": {"type": "string"}},
                            "context": {"type": "string"},
                            "channel_id": {"type": "string"},
                        },
                        "required": ["question"],
                    },
                    _ask_human,
                )

    def tools(self) -> list[dict[str, Any]]:
        return list(self._tool_defs)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self.session:
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Connive swarm bridge is dormant (no active CONNIVE_SESSION_FILE).",
                    }
                ],
            }
        handler = self._handlers.get(name)
        if handler is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            }
        try:
            output = handler(arguments)
            result: dict[str, Any] = {"content": [{"type": "text", "text": _as_text(output)}]}
        except (RuntimeError, ValueError, TypeError, OSError, KeyError) as exc:
            result = {"isError": True, "content": [{"type": "text", "text": f"error: {exc}"}]}
        if self.notices is not None:
            result = self.notices.inject_into_result(result)
        return result

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}
        if req_id is None:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.tools()}}
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "tools/call requires a string 'name'"},
                }
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "tools/call 'arguments' must be an object"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": self.call_tool(params["name"], args),
            }
        if method == "shutdown":
            return {"jsonrpc": "2.0", "id": req_id, "result": None}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    *,
    session_file: str | Path | None = None,
) -> int:
    """Run newline-delimited JSON-RPC 2.0 MCP server on stdin/stdout."""
    inp = stdin if stdin is not None else sys.stdin.buffer
    out = stdout if stdout is not None else sys.stdout.buffer
    server = SwarmBridgeServer(session_file=session_file)
    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line.decode("utf-8"))
            if not isinstance(message, dict):
                raise TypeError("Expected JSON object")
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            reply: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
        else:
            reply = server.handle(message)
        if reply is not None:
            out.write((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))
            out.flush()
            if isinstance(message, dict) and message.get("method") == "shutdown":
                break
    return 0
