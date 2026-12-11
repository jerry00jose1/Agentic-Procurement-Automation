"""Formatting helpers for calculated invoice exception evidence."""

from __future__ import annotations

from procurement_agent.domain.exceptions import InvoiceMismatch


def invoice_row_payload(row: InvoiceMismatch) -> dict[str, object]:
    return {
        "invoice": row.invoice,
        "supplier": row.supplier,
        "item_code": row.item_code,
        "purchase_order": row.purchase_order,
        "invoice_qty": row.invoice_qty,
        "received_qty": row.received_qty,
        "invoice_rate": row.invoice_rate,
        "order_rate": row.order_rate,
        "reasons": list(row.reasons),
    }


def render_invoice_row(row: InvoiceMismatch) -> str:
    reasons = ", ".join(row.reasons)
    return (
        f"{row.invoice} from {row.supplier or 'unknown supplier'}, item {row.item_code}: "
        f"billed quantity {row.invoice_qty:g} against received {row.received_qty:g}; "
        f"billed price {row.invoice_rate:g} against order price {row.order_rate:g}. "
        f"Exception: {reasons}."
    )
