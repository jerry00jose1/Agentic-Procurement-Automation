"""Turn a Slack button into a vault call. The button value is reread from Postgres."""

from __future__ import annotations

from procurement_agent.approvals.errors import ApprovalError
from procurement_agent.approvals.service import ApprovalVault, DraftPurchaseOrderWriter


def apply_decision(
    vault: ApprovalVault,
    writer: DraftPurchaseOrderWriter,
    *,
    action: str,
    proposal_id: str,
    user_id: str,
    submit_limit: float = 5000,
) -> str:
    if action == "reject_proposal":
        return _reject(vault, proposal_id, user_id)
    if action in {"approve_proposal", "submit_proposal"}:
        return _approve(vault, writer, proposal_id, user_id, submit_limit)
    return "Unknown action."


def _reject(vault: ApprovalVault, proposal_id: str, user_id: str) -> str:
    try:
        vault.reject(proposal_id, user_id)
    except ApprovalError as exc:
        return str(exc)
    return "No order created."


def _approve(
    vault: ApprovalVault,
    writer: DraftPurchaseOrderWriter,
    proposal_id: str,
    user_id: str,
    submit_limit: float,
) -> str:
    try:
        outcome = vault.approve_and_execute(
            proposal_id,
            user_id,
            writer,
            submit_limit=submit_limit,
        )
    except ApprovalError as exc:
        return str(exc)
    stored = outcome.proposal
    if outcome.already_executed:
        return f"Already created {stored.erp_document_name}. No second purchase order."
    if stored.status == "drafted":
        return (
            f"Created draft purchase order {stored.erp_document_name}. "
            f"The total is over {submit_limit:,.0f} {stored.payload.currency}, "
            "so a second approver must submit it."
        )
    return f"Submitted purchase order {stored.erp_document_name}."
