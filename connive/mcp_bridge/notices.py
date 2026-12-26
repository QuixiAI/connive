"""Mid-turn notice leasing and acknowledgement for `connive mcp-bridge`."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class NoticeInjector:
    """Lease pending mid-turn notices from board-service and mark them shown after emission."""

    def __init__(
        self,
        board_url: str,
        agent: str,
        *,
        token: str | None = None,
        mcp_prefix: str = "",
        timeout: float = 1.5,
    ):
        self.board_url = board_url.rstrip("/")
        self.agent = agent
        self.token = token
        self.mcp_prefix = mcp_prefix
        self.timeout = timeout

    def _headers(self, *, content_type: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def fetch_pending(self) -> tuple[list[dict[str, Any]], str | None]:
        if not self.board_url or not self.agent:
            return [], None
        qs = f"?{urllib.parse.urlencode({'prefix': self.mcp_prefix})}" if self.mcp_prefix else ""
        url = f"{self.board_url}/pending/{urllib.parse.quote(self.agent, safe='')}{qs}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status >= 400:
                    return [], None
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except (OSError, ValueError, urllib.error.URLError):
            return [], None
        if not isinstance(data, dict):
            return [], None
        raw = data.get("notices") or []
        notices = [item for item in raw if isinstance(item, dict) and item.get("text")]
        lease = data.get("lease_token") if isinstance(data.get("lease_token"), str) else None
        return notices, lease

    def report_shown(self, notices: list[dict[str, Any]], lease_token: str | None) -> None:
        if not self.board_url or not self.agent or not notices:
            return
        ids = [item["id"] for item in notices if item.get("id") is not None]
        if not ids:
            return
        url = f"{self.board_url}/shown/{urllib.parse.quote(self.agent, safe='')}"
        payload = json.dumps({"ids": ids, "lease_token": lease_token}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers=self._headers(content_type="application/json"),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout):
                pass
        except (OSError, urllib.error.URLError):
            return

    def render_notice_block(self, notices: list[dict[str, Any]]) -> str | None:
        if not notices:
            return None
        lines = [str(item["text"]).replace("${MCP_BOARD}", self.mcp_prefix) for item in notices]
        return "\n".join(lines)

    def inject_into_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """Append leased mid-turn notices as a separate text block and report them shown."""
        notices, lease = self.fetch_pending()
        rendered = self.render_notice_block(notices)
        if not rendered:
            return result
        content = result.get("content")
        if not isinstance(content, list):
            return result
        updated = {**result, "content": [*content, {"type": "text", "text": rendered}]}
        self.report_shown(notices, lease)
        return updated
