from datetime import date
from pathlib import Path
from typing import Any

import pytest
from slack_sdk.errors import SlackApiError

from procurement_agent.agent.store import ConversationStore
from procurement_agent.approvals.orders import DraftPurchaseOrder, PurchaseOrderLine
from procurement_agent.approvals.service import ApprovalVault, init_database
from procurement_agent.config import Settings
from procurement_agent.slack.item_reply import ItemReply
from procurement_agent.slack.listener import (
    conversation_key,
    deliver_reply,
    handle_action,
    slack_tokens,
)


def _order(qty: float = 1, rate: float = 100.0) -> DraftPurchaseOrder:
    return DraftPurchaseOrder(
        supplier="Supplier X",
        company="Northwind Components",
        warehouse="Stores - NC",
        transaction_date=date(2026, 11, 14),
        schedule_date=date(2026, 11, 20),
        items=[PurchaseOrderLine(item_code="ITEM-A", qty=qty, rate=rate)],
    )


class _StubWriter:
    def __init__(self) -> None:
        self.drafts = 0
        self.submits = 0

    def create_draft(self, order: DraftPurchaseOrder) -> str:
        self.drafts += 1
        return "PUR-ORD-2026-00042"

    def submit(self, name: str) -> None:
        self.submits += 1


def test_deliver_reply_falls_back_to_new_message_when_update_fails(tmp_path: Path) -> None:
    sessions = init_database(f"sqlite:///{tmp_path}/slack.sqlite")
    vault = ApprovalVault(sessions, {"U1"})
    conversations = ConversationStore(sessions)
    stored = vault.stage("k1", _order())
    conversations.save("cmd-conv", '{"item":"ITEM-A"}', active_proposal_id=stored.id)

    class _Client:
        def __init__(self) -> None:
            self.posted: list[dict[str, Any]] = []

        def chat_update(self, **kwargs: Any) -> None:
            raise SlackApiError("message_not_found", response={"ok": False})

        def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
            self.posted.append(kwargs)
            return {"ts": "999.111"}

    client = _Client()
    reply = ItemReply("Updated card", [{"type": "section"}], stored.id, "C1", "old.ts")
    deliver_reply(client, vault, conversations, "C1", reply, conversation_id="cmd-conv")

    assert len(client.posted) == 1
    refreshed = vault.get(stored.id)
    assert refreshed is not None and refreshed.slack_ts == "999.111"
    # /propose reply aliases its context under the posted message timestamp for thread follow-ups.
    assert conversations.get(conversation_key("C1", "", "999.111")) == '{"item":"ITEM-A"}'


def test_handle_action_updates_card_with_erp_link_and_handles_over_limit_draft(
    tmp_path: Path,
) -> None:
    sessions = init_database(f"sqlite:///{tmp_path}/actions.sqlite")
    vault = ApprovalVault(sessions, {"U1", "U2"})
    writer = _StubWriter()

    class _Client:
        def __init__(self) -> None:
            self.updated: list[dict[str, Any]] = []
            self.ephemeral: list[dict[str, Any]] = []

        def chat_update(self, **kwargs: Any) -> None:
            self.updated.append(kwargs)

        def chat_postEphemeral(self, **kwargs: Any) -> None:
            self.ephemeral.append(kwargs)

    client = _Client()
    large = vault.stage("over-limit", _order(qty=60, rate=100.0))
    body = {
        "actions": [{"value": large.id}],
        "user": {"id": "U1"},
        "channel": {"id": "C1"},
        "message": {"ts": "123.456"},
    }
    handle_action(
        vault,
        writer,
        body,
        client,
        "approve_proposal",
        erp_base_url="http://erpnext.test",
        submit_limit=5000,
    )
    # Over-limit draft updates the card with a Submit button for a second approver.
    assert len(client.updated) == 1
    assert client.updated[0]["blocks"]

    # Second approver submits -> card is updated with ERPNext link and buttons removed.
    body["user"] = {"id": "U2"}
    handle_action(
        vault,
        writer,
        body,
        client,
        "submit_proposal",
        erp_base_url="http://erpnext.test",
        submit_limit=5000,
    )
    assert len(client.updated) == 2
    assert client.updated[1]["blocks"] == []
    assert "<http://erpnext.test/app/purchase-order/PUR-ORD-2026-00042|Open in ERPNext>" in (
        client.updated[1]["text"]
    )

    # Missing proposal id sends an ephemeral error without mutating the card.
    handle_action(
        vault,
        writer,
        {"actions": [], "user": {"id": "U1"}, "channel": {"id": "C1"}, "message": {"ts": "1"}},
        client,
        "approve_proposal",
    )
    assert len(client.ephemeral) == 1
    assert "proposal id" in client.ephemeral[0]["text"]


def test_slack_tokens_requires_all_three_secrets() -> None:
    with pytest.raises(SystemExit, match="SLACK_BOT_TOKEN"):
        slack_tokens(Settings(_env_file=None))
