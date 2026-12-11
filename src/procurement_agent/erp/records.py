"""Lazy and in-memory access to ERPNext procurement records."""

from __future__ import annotations

from typing import Any, Protocol

from procurement_agent.config import Settings
from procurement_agent.erp.client import ErpNextReadClient


class ProcurementRecords(Protocol):
    def orders_and_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return submitted purchase orders and their line items."""

    def receipts_and_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return submitted purchase receipts and their line items."""

    def invoices_and_items(self) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
        """Return submitted purchase invoices and their line items, or (None, None) if unloaded."""


class StaticRecords:
    """In-memory snapshot used by tests and offline evaluations."""

    def __init__(
        self,
        orders: list[dict[str, Any]],
        order_items: list[dict[str, Any]],
        receipts: list[dict[str, Any]],
        receipt_items: list[dict[str, Any]],
        *,
        invoices: list[dict[str, Any]] | None = None,
        invoice_items: list[dict[str, Any]] | None = None,
    ) -> None:
        self._orders = orders
        self._order_items = order_items
        self._receipts = receipts
        self._receipt_items = receipt_items
        self._invoices = invoices
        self._invoice_items = invoice_items

    def orders_and_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return self._orders, self._order_items

    def receipts_and_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return self._receipts, self._receipt_items

    def invoices_and_items(self) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
        return self._invoices, self._invoice_items


class LazyErpRecords:
    """Fetch only the ERPNext tables actually needed by one request, cached per invocation."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: ErpNextReadClient | None = None
        self._orders: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None
        self._receipts: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None
        self._invoices: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> LazyErpRecords:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _erp(self) -> ErpNextReadClient:
        if self._client is None:
            client = ErpNextReadClient(self._settings)
            client.login()
            self._client = client
        return self._client

    def orders_and_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if self._orders is None:
            erp = self._erp()
            orders = erp.list_all(
                "Purchase Order",
                ["name", "supplier", "transaction_date", "company", "currency", "docstatus"],
                filters=[["docstatus", "=", 1]],
            )
            order_items = erp.list_all(
                "Purchase Order Item",
                [
                    "name",
                    "parent",
                    "item_code",
                    "qty",
                    "uom",
                    "rate",
                    "schedule_date",
                    "description",
                    "warehouse",
                    "received_qty",
                ],
                parent="Purchase Order",
            )
            self._orders = (orders, order_items)
        return self._orders

    def receipts_and_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if self._receipts is None:
            erp = self._erp()
            receipts = erp.list_all(
                "Purchase Receipt",
                ["name", "posting_date", "docstatus"],
                filters=[["docstatus", "=", 1]],
            )
            receipt_items = erp.list_all(
                "Purchase Receipt Item",
                ["name", "parent", "purchase_order_item"],
                parent="Purchase Receipt",
            )
            self._receipts = (receipts, receipt_items)
        return self._receipts

    def invoices_and_items(self) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
        if self._invoices is None:
            erp = self._erp()
            invoices = erp.list_all(
                "Purchase Invoice",
                ["name", "supplier", "bill_no", "posting_date", "docstatus"],
                filters=[["docstatus", "=", 1]],
            )
            invoice_items = erp.list_all(
                "Purchase Invoice Item",
                ["name", "parent", "item_code", "qty", "rate", "purchase_order", "po_detail"],
                parent="Purchase Invoice",
            )
            self._invoices = (invoices, invoice_items)
        return self._invoices
