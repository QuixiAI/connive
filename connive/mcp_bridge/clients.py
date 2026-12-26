"""Zero-dependency HTTP clients for Board, Gitea, and Mattermost used by `connive mcp-bridge`."""

from __future__ import annotations

import json
import mimetypes
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT = 20.0
MERGE_RETRY_DELAYS = (2.0, 4.0, 8.0)


@dataclass(frozen=True)
class HttpResult:
    status: int
    text: str
    data: Any


def _http_json(
    method: str,
    url: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> HttpResult:
    req_headers = {"Accept": "application/json", **(headers or {})}
    payload: bytes | None = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=payload, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return HttpResult(response.status, raw, _try_json(raw))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace") if err.fp else str(err)
        return HttpResult(err.code, raw, _try_json(raw))


def _try_json(text: str) -> Any:
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


class BoardClient:
    """Client for Connive's shared context board HTTP service."""

    def __init__(
        self,
        base_url: str,
        board_id: str,
        agent: str,
        *,
        token: str | None = None,
        turn_id: str | None = None,
        worker_account: str | None = None,
        mcp_prefix: str = "",
    ):
        self.base_url = base_url.rstrip("/")
        self.board_id = board_id
        self.agent = agent
        self.token = token
        self.turn_id = turn_id
        self.worker_account = worker_account or agent
        self.mcp_prefix = mcp_prefix

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _rewrite_prefix(self, text: str) -> str:
        if "${MCP_BOARD}" in text:
            return text.replace("${MCP_BOARD}", self.mcp_prefix)
        return text

    def read(self) -> str:
        qs = urllib.parse.urlencode({"viewer": self.agent, "prefix": self.mcp_prefix})
        res = _http_json(
            "GET",
            f"{self.base_url}/board/{urllib.parse.quote(self.board_id, safe='')}/read?{qs}",
            headers=self._headers(),
        )
        if res.status >= 400:
            raise RuntimeError(f"board_read HTTP {res.status}: {res.text[:240]}")
        rendered = (res.data or {}).get("rendered") if isinstance(res.data, dict) else res.text
        return self._rewrite_prefix(str(rendered or "(no notes)"))

    def write(
        self,
        *,
        note_type: str,
        content: str,
        detail: str | None = None,
        delegation_id: str | None = None,
    ) -> dict[str, Any]:
        payload = {
            "thread_id": self.agent,
            "turn_id": self.turn_id,
            "type": note_type,
            "content": content,
            "detail": detail,
            "delegation_id": delegation_id,
        }
        res = _http_json(
            "POST",
            f"{self.base_url}/board/{urllib.parse.quote(self.board_id, safe='')}/note",
            body=payload,
            headers=self._headers(),
        )
        if res.status >= 500:
            raise RuntimeError(f"board_write HTTP {res.status}: {res.text[:240]}")
        if isinstance(res.data, dict):
            return res.data
        return {"status": "error", "http_status": res.status, "detail": res.text[:240]}

    def grep(
        self,
        *,
        words: str = "",
        types: str = "",
        limit: int | None = None,
    ) -> str:
        if not words.strip() and not types.strip():
            raise ValueError("board_grep requires words and/or types")
        params: dict[str, Any] = {"viewer": self.agent, "prefix": self.mcp_prefix}
        if words.strip():
            params["words"] = words
        if types.strip():
            params["types"] = types
        if limit is not None:
            params["limit"] = int(limit)
        qs = urllib.parse.urlencode(params)
        res = _http_json(
            "GET",
            f"{self.base_url}/board/{urllib.parse.quote(self.board_id, safe='')}/grep?{qs}",
            headers=self._headers(),
        )
        if res.status >= 400:
            raise RuntimeError(f"board_grep HTTP {res.status}: {res.text[:240]}")
        data = res.data if isinstance(res.data, dict) else {}
        entries = data.get("entries") or []
        if not entries:
            return f"no match for [{data.get('words', words)}] in the full board history (0 of 0)."
        out = data.get("rendered") or "\n".join(
            f"[{e.get('label')} {e.get('thread_id')}/{e.get('type')}] {e.get('content')}" for e in entries
        )
        total = data.get("total", len(entries))
        returned = data.get("returned", len(entries))
        if data.get("truncated"):
            out += f"\n\nshowing {returned} of {total} matches — narrow the terms or raise limit."
        else:
            out += f"\n\n{total} match{'' if total == 1 else 'es'} (complete)."
        return self._rewrite_prefix(str(out))

    def unfold(self, labels: list[str]) -> str:
        clean = [str(label).strip() for label in labels if str(label).strip()]
        if not clean:
            raise ValueError("board_unfold requires at least one label")
        qs = urllib.parse.urlencode({"viewer": self.agent, "labels": ",".join(clean)})
        res = _http_json(
            "GET",
            f"{self.base_url}/board/{urllib.parse.quote(self.board_id, safe='')}/unfold?{qs}",
            headers=self._headers(),
        )
        if res.status >= 400:
            raise RuntimeError(f"board_unfold HTTP {res.status}: {res.text[:240]}")
        data = res.data if isinstance(res.data, dict) else {}
        out = str(data.get("rendered") or "(nothing unfolded)")
        unknown = data.get("unknown") or []
        dropped = data.get("dropped_over_cap") or []
        if unknown:
            out += f"\n\n[unknown labels ignored: {', '.join(unknown)}]"
        if dropped:
            out += f"\n[dropped, over the label cap: {', '.join(dropped)}]"
        return self._rewrite_prefix(out)

    def retire(self, reason: str | None = None) -> dict[str, Any]:
        res = self.write(
            note_type="RETIRE",
            content=f"Account @{self.worker_account} is retiring.",
            detail=reason or "All my work is complete.",
        )
        if res.get("status") != "admitted":
            raise RuntimeError(f"retire rejected: {json.dumps(res)}")
        return res


class GiteaClient:
    """Client for Connive's private Gitea instance (/api/v1)."""

    def __init__(self, base_url: str, token: str, *, owner: str = "", repo: str = "main"):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.owner = owner
        self.repo = repo

    def _request(self, method: str, path: str, body: Any = None) -> HttpResult:
        clean = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}/api/v1{clean}"
        return _http_json(
            method,
            url,
            body=body,
            headers={"Authorization": f"token {self.token}"},
        )

    def _repo_path(self, owner: str | None, repo: str | None, suffix: str) -> str:
        o = owner or self.owner
        r = repo or self.repo
        if not o or not r:
            raise ValueError("Gitea owner and repo are required")
        return f"/repos/{urllib.parse.quote(o, safe='')}/{urllib.parse.quote(r, safe='')}{suffix}"

    def get_me(self) -> Any:
        res = self._request("GET", "/user")
        if res.status >= 400:
            raise RuntimeError(f"gitea_get_me HTTP {res.status}: {res.text[:240]}")
        return res.data

    def list_issues(
        self,
        *,
        owner: str | None = None,
        repo: str | None = None,
        state: str = "open",
        limit: int = 50,
    ) -> Any:
        qs = urllib.parse.urlencode({"state": state, "type": "issues", "limit": limit})
        res = self._request("GET", self._repo_path(owner, repo, f"/issues?{qs}"))
        if res.status >= 400:
            raise RuntimeError(f"gitea_list_issues HTTP {res.status}: {res.text[:240]}")
        return res.data

    def issue_read(
        self,
        index: int,
        *,
        owner: str | None = None,
        repo: str | None = None,
        include_comments: bool = True,
    ) -> dict[str, Any]:
        issue_res = self._request("GET", self._repo_path(owner, repo, f"/issues/{int(index)}"))
        if issue_res.status >= 400:
            raise RuntimeError(f"gitea_issue_read HTTP {issue_res.status}: {issue_res.text[:240]}")
        out: dict[str, Any] = {"issue": issue_res.data}
        if include_comments:
            comments_res = self._request("GET", self._repo_path(owner, repo, f"/issues/{int(index)}/comments"))
            if comments_res.status < 400:
                out["comments"] = comments_res.data
        return out

    def issue_write(
        self,
        *,
        method: str,
        owner: str | None = None,
        repo: str | None = None,
        index: int | None = None,
        title: str | None = None,
        body: str | None = None,
        state: str | None = None,
        assignees: list[str] | None = None,
    ) -> Any:
        action = method.strip().lower()
        if action == "create":
            if not title:
                raise ValueError("issue_write create requires title")
            payload: dict[str, Any] = {"title": title, "body": body or ""}
            if assignees:
                payload["assignees"] = assignees
            res = self._request("POST", self._repo_path(owner, repo, "/issues"), body=payload)
        elif action == "comment":
            if index is None or body is None:
                raise ValueError("issue_write comment requires index and body")
            res = self._request(
                "POST",
                self._repo_path(owner, repo, f"/issues/{int(index)}/comments"),
                body={"body": body},
            )
        elif action == "update":
            if index is None:
                raise ValueError("issue_write update requires index")
            payload = {}
            if title is not None:
                payload["title"] = title
            if body is not None:
                payload["body"] = body
            if state is not None:
                payload["state"] = state
            if assignees is not None:
                payload["assignees"] = assignees
            res = self._request("PATCH", self._repo_path(owner, repo, f"/issues/{int(index)}"), body=payload)
        else:
            raise ValueError("issue_write method must be create, comment, or update")
        if res.status >= 400:
            raise RuntimeError(f"gitea_issue_write HTTP {res.status}: {res.text[:240]}")
        return res.data

    def list_pull_requests(
        self,
        *,
        owner: str | None = None,
        repo: str | None = None,
        state: str = "open",
        limit: int = 50,
    ) -> Any:
        qs = urllib.parse.urlencode({"state": state, "limit": limit})
        res = self._request("GET", self._repo_path(owner, repo, f"/pulls?{qs}"))
        if res.status >= 400:
            raise RuntimeError(f"gitea_list_pull_requests HTTP {res.status}: {res.text[:240]}")
        return res.data

    def pull_request_read(
        self,
        index: int,
        *,
        owner: str | None = None,
        repo: str | None = None,
    ) -> dict[str, Any]:
        pr_res = self._request("GET", self._repo_path(owner, repo, f"/pulls/{int(index)}"))
        if pr_res.status >= 400:
            raise RuntimeError(f"gitea_pull_request_read HTTP {pr_res.status}: {pr_res.text[:240]}")
        reviews_res = self._request("GET", self._repo_path(owner, repo, f"/pulls/{int(index)}/reviews"))
        files_res = self._request("GET", self._repo_path(owner, repo, f"/pulls/{int(index)}/files"))
        return {
            "pull_request": pr_res.data,
            "reviews": reviews_res.data if reviews_res.status < 400 else [],
            "files": files_res.data if files_res.status < 400 else [],
        }

    def pull_request_write(
        self,
        *,
        method: str,
        owner: str | None = None,
        repo: str | None = None,
        index: int | None = None,
        title: str | None = None,
        body: str | None = None,
        head: str | None = None,
        base: str = "main",
        merge_style: str = "merge",
        head_commit_id: str | None = None,
        retry_delays: tuple[float, ...] = MERGE_RETRY_DELAYS,
    ) -> Any:
        action = method.strip().lower()
        if action == "create":
            if not title or not head:
                raise ValueError("pull_request_write create requires title and head")
            res = self._request(
                "POST",
                self._repo_path(owner, repo, "/pulls"),
                body={"title": title, "body": body or "", "head": head, "base": base},
            )
            if res.status >= 400:
                hint = ""
                if "target couldn't be found" in res.text.lower():
                    hint = f" Push the branch first (`git push origin {head}`), then retry."
                raise RuntimeError(f"gitea_pull_request_write create HTTP {res.status}: {res.text[:200]}{hint}")
            return res.data

        if action == "merge":
            if index is None:
                raise ValueError("pull_request_write merge requires index")
            payload: dict[str, Any] = {"Do": merge_style}
            if head_commit_id:
                payload["head_commit_id"] = head_commit_id
            path = self._repo_path(owner, repo, f"/pulls/{int(index)}/merge")
            res = self._request("POST", path, body=payload)
            # Retry transient HTTP 405 while Gitea recalculates mergeability after main moves.
            for delay in retry_delays:
                if res.status != 405:
                    break
                time.sleep(delay)
                res = self._request("POST", path, body=payload)
            if res.status >= 400:
                hint = ""
                if res.status == 409:
                    hint = (
                        " PR head does not match head_commit_id or conflicts with main; "
                        "fetch/merge main into the branch and push before retrying."
                    )
                raise RuntimeError(f"gitea_pull_request_write merge HTTP {res.status}: {res.text[:200]}{hint}")
            return res.data or {"merged": True, "index": int(index)}

        if action == "update":
            if index is None:
                raise ValueError("pull_request_write update requires index")
            payload = {}
            if title is not None:
                payload["title"] = title
            if body is not None:
                payload["body"] = body
            res = self._request("PATCH", self._repo_path(owner, repo, f"/pulls/{int(index)}"), body=payload)
            if res.status >= 400:
                raise RuntimeError(f"gitea_pull_request_write update HTTP {res.status}: {res.text[:200]}")
            return res.data

        raise ValueError("pull_request_write method must be create, merge, or update")

    def pull_request_review_write(
        self,
        index: int,
        *,
        event: str,
        body: str = "",
        commit_id: str | None = None,
        owner: str | None = None,
        repo: str | None = None,
    ) -> Any:
        payload: dict[str, Any] = {"event": event, "body": body}
        if commit_id:
            payload["commit_id"] = commit_id
        res = self._request("POST", self._repo_path(owner, repo, f"/pulls/{int(index)}/reviews"), body=payload)
        if res.status >= 400:
            raise RuntimeError(f"gitea_pull_request_review_write HTTP {res.status}: {res.text[:240]}")
        return res.data


class MattermostClient:
    """Client for Connive's Mattermost REST API (/api/v4)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        team_id: str = "",
        default_channel_id: str = "",
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.team_id = team_id
        self.default_channel_id = default_channel_id

    def _request(self, method: str, path: str, body: Any = None) -> HttpResult:
        clean = path if path.startswith("/") else f"/{path}"
        return _http_json(
            method,
            f"{self.base_url}/api/v4{clean}",
            body=body,
            headers={"Authorization": f"Bearer {self.token}"},
        )

    def get_me(self) -> Any:
        res = self._request("GET", "/users/me")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_get_me HTTP {res.status}: {res.text[:240]}")
        return res.data

    def get_user_by_username(self, username: str) -> Any:
        res = self._request("GET", f"/users/username/{urllib.parse.quote(username.lstrip('@'), safe='')}")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_get_user_by_username HTTP {res.status}: {res.text[:240]}")
        return res.data

    def list_my_channels(self, team_id: str | None = None) -> Any:
        tid = team_id or self.team_id
        path = f"/users/me/teams/{urllib.parse.quote(tid, safe='')}/channels" if tid else "/users/me/channels"
        res = self._request("GET", path)
        if res.status >= 400:
            raise RuntimeError(f"mattermost_list_my_channels HTTP {res.status}: {res.text[:240]}")
        return res.data

    def get_channel_messages(
        self,
        channel_id: str | None = None,
        *,
        page: int = 0,
        per_page: int = 30,
        since: int | None = None,
    ) -> Any:
        cid = channel_id or self.default_channel_id
        if not cid:
            raise ValueError("channel_id is required")
        params: dict[str, Any] = {"since": since} if since is not None else {"page": page, "per_page": per_page}
        qs = urllib.parse.urlencode(params)
        res = self._request("GET", f"/channels/{urllib.parse.quote(cid, safe='')}/posts?{qs}")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_get_channel_messages HTTP {res.status}: {res.text[:240]}")
        return res.data

    def get_thread(self, post_id: str) -> Any:
        res = self._request("GET", f"/posts/{urllib.parse.quote(post_id, safe='')}/thread")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_get_thread HTTP {res.status}: {res.text[:240]}")
        return res.data

    def post_message(
        self,
        message: str,
        *,
        channel_id: str | None = None,
        root_id: str | None = None,
        file_ids: list[str] | None = None,
    ) -> Any:
        cid = channel_id or self.default_channel_id
        if not cid:
            raise ValueError("channel_id is required")
        payload: dict[str, Any] = {"channel_id": cid, "message": message}
        if root_id:
            payload["root_id"] = root_id
        if file_ids:
            payload["file_ids"] = file_ids
        res = self._request("POST", "/posts", body=payload)
        if res.status >= 400:
            raise RuntimeError(f"mattermost_post_message HTTP {res.status}: {res.text[:240]}")
        return res.data

    def create_direct_channel(self, peer_user_id: str, *, my_user_id: str | None = None) -> Any:
        me = my_user_id or (self.get_me() or {}).get("id")
        if not me:
            raise RuntimeError("Could not resolve current Mattermost user id")
        res = self._request("POST", "/channels/direct", body=[me, peer_user_id])
        if res.status >= 400:
            raise RuntimeError(f"mattermost_create_direct_channel HTTP {res.status}: {res.text[:240]}")
        return res.data

    def search_messages(self, terms: str, *, team_id: str | None = None) -> Any:
        tid = team_id or self.team_id
        if not tid:
            raise ValueError("team_id is required for search_messages")
        res = self._request(
            "POST",
            f"/teams/{urllib.parse.quote(tid, safe='')}/posts/search",
            body={"terms": terms, "is_or_search": False},
        )
        if res.status >= 400:
            raise RuntimeError(f"mattermost_search_messages HTTP {res.status}: {res.text[:240]}")
        return res.data

    # ---- Opt-in channel capabilities (`capabilities.allow_channels = true`)
    def create_channel(
        self,
        *,
        name: str,
        display_name: str,
        purpose: str = "",
        channel_type: str = "O",
        team_id: str | None = None,
    ) -> Any:
        tid = team_id or self.team_id
        if not tid:
            raise ValueError("team_id is required for create_channel")
        res = self._request(
            "POST",
            "/channels",
            body={
                "team_id": tid,
                "name": name,
                "display_name": display_name,
                "purpose": purpose,
                "type": channel_type,
            },
        )
        if res.status >= 400:
            raise RuntimeError(f"mattermost_create_channel HTTP {res.status}: {res.text[:240]}")
        return res.data

    def join_channel(self, channel_id: str, *, user_id: str | None = None) -> Any:
        uid = user_id or (self.get_me() or {}).get("id")
        if not uid:
            raise RuntimeError("Could not resolve current Mattermost user id")
        res = self._request(
            "POST",
            f"/channels/{urllib.parse.quote(channel_id, safe='')}/members",
            body={"user_id": uid},
        )
        if res.status >= 400:
            raise RuntimeError(f"mattermost_join_channel HTTP {res.status}: {res.text[:240]}")
        return res.data

    def list_public_channels(self, team_id: str | None = None) -> Any:
        tid = team_id or self.team_id
        if not tid:
            raise ValueError("team_id is required for list_public_channels")
        res = self._request("GET", f"/teams/{urllib.parse.quote(tid, safe='')}/channels")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_list_public_channels HTTP {res.status}: {res.text[:240]}")
        return res.data

    # ---- Opt-in file capabilities (`capabilities.allow_files = true`)
    def upload_file(self, file_path: str, *, channel_id: str | None = None) -> Any:
        cid = channel_id or self.default_channel_id
        if not cid:
            raise ValueError("channel_id is required for upload_file")
        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"File not found: {path}")
        raw = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        boundary = f"----connive-{secrets.token_hex(12)}"
        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="channel_id"\r\n\r\n{cid}\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="files"; filename="{path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode() + raw + f"\r\n--{boundary}--\r\n".encode()
        request = urllib.request.Request(
            f"{self.base_url}/api/v4/files",
            data=body,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=DEFAULT_TIMEOUT) as response:
                text = response.read().decode("utf-8", errors="replace")
                return _try_json(text) or text
        except urllib.error.HTTPError as err:
            text = err.read().decode("utf-8", errors="replace") if err.fp else str(err)
            raise RuntimeError(f"mattermost_upload_file HTTP {err.code}: {text[:240]}") from None

    def get_file_info(self, file_id: str) -> Any:
        res = self._request("GET", f"/files/{urllib.parse.quote(file_id, safe='')}/info")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_get_file_info HTTP {res.status}: {res.text[:240]}")
        return res.data

    def get_file_link(self, file_id: str) -> Any:
        res = self._request("GET", f"/files/{urllib.parse.quote(file_id, safe='')}/link")
        if res.status >= 400:
            raise RuntimeError(f"mattermost_get_file_link HTTP {res.status}: {res.text[:240]}")
        return res.data
