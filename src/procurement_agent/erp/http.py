"""Shared HTTP session, authentication, and Frappe error parsing for ERPNext clients."""

from __future__ import annotations

import json
import re

import httpx

from procurement_agent.approvals.errors import ErpRejectedError
from procurement_agent.config import Settings

_HTML_TAGS = re.compile(r"<[^>]+>")


class ErpNextHttpBase:
    """Common HTTP client and auth plumbing shared by read and write ERPNext clients."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.Client(
            base_url=settings.erpnext_base_url.rstrip("/"),
            timeout=settings.erpnext_timeout_seconds,
            follow_redirects=True,
        )
        self._sid: str | None = None

    def close(self) -> None:
        self._client.close()

    def __exit__(self, *args: object) -> None:
        self.close()

    def _has_api_token(self) -> bool:
        return bool(self._settings.erpnext_api_key and self._settings.erpnext_api_secret)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Host": self._settings.erpnext_site,
            "X-Frappe-Site-Name": self._settings.erpnext_site,
        }
        if self._settings.erpnext_api_key and self._settings.erpnext_api_secret:
            key = self._settings.erpnext_api_key.get_secret_value()
            secret = self._settings.erpnext_api_secret.get_secret_value()
            headers["Authorization"] = f"token {key}:{secret}"
        elif self._sid:
            headers["Cookie"] = f"sid={self._sid}"
        return headers

    def _authenticate(self, *, force: bool = False) -> None:
        if self._has_api_token():
            return
        if self._sid and not force:
            return
        self._sid = None
        response = self._client.post(
            "/api/method/login",
            headers=self._headers(),
            data={
                "usr": self._settings.erpnext_admin_user,
                "pwd": self._settings.erpnext_admin_password.get_secret_value(),
            },
        )
        if response.is_error:
            raise ErpRejectedError(erp_error(response))
        self._sid = response.cookies.get("sid")
        if not self._sid:
            raise RuntimeError("ERPNext login did not return a session.")


def erp_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()[:240]
        return text or f"ERPNext returned HTTP {response.status_code}."
    if isinstance(body, dict):
        server_message = _server_message(body.get("_server_messages"))
        if server_message:
            return server_message[:240]
        exception = str(body.get("exception") or "")
        detail = exception.split(":", 1)[-1].strip().split("\n", 1)[0]
        if detail:
            return detail[:240]
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()[:240]
    return f"ERPNext returned HTTP {response.status_code}."


def _server_message(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        entries = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(entries, list):
        return ""
    for entry in entries:
        text = ""
        if isinstance(entry, str):
            try:
                parsed = json.loads(entry)
                if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
                    text = parsed["message"]
                else:
                    text = entry
            except ValueError:
                text = entry
        elif isinstance(entry, dict) and isinstance(entry.get("message"), str):
            text = entry["message"]
        cleaned = _HTML_TAGS.sub("", text).strip()
        if cleaned:
            return cleaned
    return ""
