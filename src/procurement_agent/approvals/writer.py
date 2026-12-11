"""Create a draft purchase order in ERPNext. Only the approval vault may call this."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from procurement_agent.approvals.errors import ErpRejectedError
from procurement_agent.approvals.orders import DraftPurchaseOrder
from procurement_agent.config import Settings

_HTML_TAGS = re.compile(r"<[^>]+>")


class ErpNextDraftWriter:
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

    def __enter__(self) -> ErpNextDraftWriter:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def create_draft(self, order: DraftPurchaseOrder) -> str:
        response = self._request(
            "POST",
            "/api/resource/Purchase Order",
            json={
                "doctype": "Purchase Order",
                "supplier": order.supplier,
                "company": order.company,
                "transaction_date": order.transaction_date.isoformat(),
                "schedule_date": order.schedule_date.isoformat(),
                "currency": order.currency,
                "conversion_rate": 1,
                "items": [
                    {
                        "item_code": line.item_code,
                        "qty": line.qty,
                        "rate": line.rate,
                        "schedule_date": order.schedule_date.isoformat(),
                        "warehouse": order.warehouse,
                    }
                    for line in order.items
                ],
            },
        )
        if response.is_error:
            message = _erp_error(response)
            if response.status_code < 500:
                raise ErpRejectedError(message)
            raise RuntimeError(message)
        name = response.json().get("data", {}).get("name")
        if not isinstance(name, str) or not name:
            raise RuntimeError("ERPNext did not return a purchase order name.")
        return name

    def submit(self, name: str) -> None:
        """Submit the latest saved document. A name-only payload is rejected as stale."""
        current = self._request("GET", f"/api/resource/Purchase Order/{quote(name, safe='')}")
        if current.is_error:
            raise RuntimeError(_erp_error(current))
        document = current.json().get("data")
        if not isinstance(document, dict):
            raise RuntimeError("ERPNext did not return the purchase order.")
        response = self._request(
            "POST",
            "/api/method/frappe.client.submit",
            data={"doc": json.dumps(document, default=str)},
        )
        if response.is_error:
            raise RuntimeError(_erp_error(response))

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._login()
        response = self._client.request(method, url, headers=self._headers(), **kwargs)
        if (
            response.status_code in {401, 403}
            and self._sid is not None
            and not (self._settings.erpnext_api_key and self._settings.erpnext_api_secret)
        ):
            self._sid = None
            self._login()
            response = self._client.request(method, url, headers=self._headers(), **kwargs)
        return response

    def _login(self) -> None:
        if self._sid or (self._settings.erpnext_api_key and self._settings.erpnext_api_secret):
            return
        response = self._client.post(
            "/api/method/login",
            headers=self._headers(),
            data={
                "usr": self._settings.erpnext_admin_user,
                "pwd": self._settings.erpnext_admin_password.get_secret_value(),
            },
        )
        if response.is_error:
            raise ErpRejectedError(_erp_error(response))
        self._sid = response.cookies.get("sid")
        if not self._sid:
            raise RuntimeError("ERPNext login did not return a session.")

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


def _erp_error(response: httpx.Response) -> str:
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
