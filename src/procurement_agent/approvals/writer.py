"""Create a draft purchase order in ERPNext. Only the approval vault may call this."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import httpx

from procurement_agent.approvals.errors import ErpRejectedError
from procurement_agent.approvals.orders import DraftPurchaseOrder
from procurement_agent.erp.http import ErpNextHttpBase, erp_error


class ErpNextDraftWriter(ErpNextHttpBase):
    def __enter__(self) -> ErpNextDraftWriter:
        return self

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
            message = erp_error(response)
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
            raise RuntimeError(erp_error(current))
        document = current.json().get("data")
        if not isinstance(document, dict):
            raise RuntimeError("ERPNext did not return the purchase order.")
        response = self._request(
            "POST",
            "/api/method/frappe.client.submit",
            data={"doc": json.dumps(document, default=str)},
        )
        if response.is_error:
            raise RuntimeError(erp_error(response))

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        self._authenticate()
        response = self._client.request(method, url, headers=self._headers(), **kwargs)
        if (
            response.status_code in {401, 403}
            and self._sid is not None
            and not self._has_api_token()
        ):
            self._authenticate(force=True)
            response = self._client.request(method, url, headers=self._headers(), **kwargs)
        return response
