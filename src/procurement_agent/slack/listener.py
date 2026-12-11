"""Slack Socket Mode listener, message delivery, and approval action handlers."""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from langchain_core.language_models.chat_models import BaseChatModel
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

from procurement_agent.agent.model import openai_chat_model
from procurement_agent.agent.store import ConversationStore
from procurement_agent.approvals.service import (
    ApprovalVault,
    DraftPurchaseOrderWriter,
    init_database,
)
from procurement_agent.approvals.writer import ErpNextDraftWriter
from procurement_agent.config import Settings, get_settings
from procurement_agent.erp.records import LazyErpRecords
from procurement_agent.policy.retrieve import shared_embedder
from procurement_agent.slack.decisions import apply_decision
from procurement_agent.slack.item_reply import ItemReply, reply_to_text
from procurement_agent.slack.messages import order_card


def conversation_key(channel: str, user: str, thread_ts: str = "commands") -> str:
    return "slack:" + hashlib.sha256(f"{channel}:{user}:{thread_ts}".encode()).hexdigest()


def answer_message(
    settings: Settings,
    vault: ApprovalVault,
    model: BaseChatModel,
    text: str,
    *,
    conversation_id: str = "default",
) -> ItemReply:
    if not text.strip():
        return ItemReply("Name an item, for example: I need S-66100", None, None, None, None)
    with LazyErpRecords(settings) as records:
        return reply_to_text(
            vault,
            text,
            model=model,
            today=datetime.now(ZoneInfo(settings.app_timezone)).date(),
            conversation_id=conversation_id,
            embedder=shared_embedder(),
            submit_limit=settings.order_submit_limit,
            records=records,
        )


def deliver_reply(
    client: Any,
    vault: ApprovalVault,
    conversations: ConversationStore,
    channel: str,
    reply: ItemReply,
    *,
    thread_ts: str | None = None,
    conversation_id: str | None = None,
) -> None:
    if reply.slack_channel and reply.slack_ts:
        try:
            client.chat_update(
                channel=reply.slack_channel,
                ts=reply.slack_ts,
                text=reply.text,
                blocks=reply.blocks or [],
            )
            return
        except SlackApiError:
            logging.getLogger(__name__).exception("Card update failed; posting a new card")
    payload: dict[str, Any] = {"channel": channel, "text": reply.text}
    if thread_ts:
        payload["thread_ts"] = thread_ts
    if reply.blocks:
        payload["blocks"] = reply.blocks
    response = client.chat_postMessage(**payload)
    data = response if isinstance(response, dict) else getattr(response, "data", {})
    ts = data.get("ts") if isinstance(data, dict) else None
    if reply.proposal_id and isinstance(ts, str):
        vault.remember_slack(reply.proposal_id, channel, ts)
    # A /propose reply can become a normal Slack thread. Copy its durable context.
    if conversation_id and not thread_ts and isinstance(ts, str):
        saved = conversations.get(conversation_id)
        if saved:
            conversations.save(conversation_key(channel, "", ts), saved)


def handle_action(
    vault: ApprovalVault,
    writer: DraftPurchaseOrderWriter,
    body: dict[str, Any],
    client: Any,
    action: str,
    erp_base_url: str | None = None,
    submit_limit: float = 5000,
) -> None:
    actions = body.get("actions") or []
    proposal_id = actions[0].get("value") if actions else ""
    user_id = str((body.get("user") or {}).get("id") or "")
    if not isinstance(proposal_id, str) or not proposal_id:
        text = "The button did not carry a proposal id."
    else:
        text = apply_decision(
            vault,
            writer,
            action=action,
            proposal_id=proposal_id,
            user_id=user_id,
            submit_limit=submit_limit,
        )
    channel = (body.get("channel") or {}).get("id")
    message_ts = (body.get("message") or {}).get("ts")
    stored = vault.get(proposal_id) if isinstance(proposal_id, str) and proposal_id else None
    if stored and stored.status == "executed" and stored.erp_document_name and erp_base_url:
        url = (
            erp_base_url.rstrip("/")
            + "/app/purchase-order/"
            + quote(stored.erp_document_name, safe="")
        )
        text += f" <{url}|Open in ERPNext>"
    if channel and message_ts:
        if stored and stored.status == "drafted":
            card, blocks = order_card(text, stored, submit_limit=submit_limit)
            client.chat_update(channel=channel, ts=message_ts, text=card, blocks=blocks)
        elif (stored and stored.status == "executed") or text == "No order created.":
            client.chat_update(channel=channel, ts=message_ts, text=text, blocks=[])
        else:
            client.chat_postEphemeral(channel=channel, user=user_id, text=text)
    else:
        print(text)


def slack_tokens(settings: Settings) -> tuple[str, str, str]:
    bot = settings.slack_bot_token
    app = settings.slack_app_token
    secret = settings.slack_signing_secret
    if bot is None or app is None or secret is None:
        raise SystemExit("Set SLACK_BOT_TOKEN, SLACK_APP_TOKEN, and SLACK_SIGNING_SECRET in .env.")
    return (
        bot.get_secret_value(),
        app.get_secret_value(),
        secret.get_secret_value(),
    )


def run_listener() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.app_log_level)
    bot_token, app_token, signing_secret = slack_tokens(settings)
    sessions = init_database(settings.database_url)
    vault = ApprovalVault(sessions, settings.approver_user_ids)
    conversations = ConversationStore(sessions)
    writer = ErpNextDraftWriter(settings)
    model = openai_chat_model(settings)
    app = App(token=bot_token, signing_secret=signing_secret)

    @app.command("/propose")
    def propose(ack: Any, command: dict[str, Any], client: Any) -> None:
        ack()
        text = str(command.get("text") or "")
        channel = str(command["channel_id"])
        conversation_id = conversation_key(channel, str(command["user_id"]))
        deliver_reply(
            client,
            vault,
            conversations,
            channel,
            answer_message(settings, vault, model, text, conversation_id=conversation_id),
            conversation_id=conversation_id,
        )

    @app.event("message")
    def on_message(event: dict[str, Any], client: Any) -> None:
        if event.get("channel") != settings.slack_channel_id:
            return
        if event.get("bot_id") or event.get("subtype"):
            return
        channel = settings.slack_channel_id
        root_ts = str(event.get("thread_ts") or event["ts"])
        conversation_id = conversation_key(channel, str(event.get("user") or ""), root_ts)
        if conversations.get(conversation_id) is None:
            command_context = conversations.get(conversation_key(channel, "", root_ts))
            if command_context:
                conversations.save(conversation_id, command_context)
        deliver_reply(
            client,
            vault,
            conversations,
            settings.slack_channel_id,
            answer_message(
                settings,
                vault,
                model,
                str(event.get("text") or ""),
                conversation_id=conversation_id,
            ),
            thread_ts=root_ts,
            conversation_id=conversation_id,
        )

    @app.action("approve_proposal")
    def approve(ack: Any, body: dict[str, Any], client: Any) -> None:
        ack()
        handle_action(
            vault,
            writer,
            body,
            client,
            "approve_proposal",
            settings.erpnext_base_url,
            settings.order_submit_limit,
        )

    @app.action("submit_proposal")
    def submit(ack: Any, body: dict[str, Any], client: Any) -> None:
        ack()
        handle_action(
            vault,
            writer,
            body,
            client,
            "submit_proposal",
            settings.erpnext_base_url,
            settings.order_submit_limit,
        )

    @app.action("reject_proposal")
    def reject(ack: Any, body: dict[str, Any], client: Any) -> None:
        ack()
        handle_action(
            vault,
            writer,
            body,
            client,
            "reject_proposal",
            None,
            settings.order_submit_limit,
        )

    print("Listening in Slack. Compare suppliers for an item, then continue in that thread.")
    SocketModeHandler(app, app_token).start()  # type: ignore[no-untyped-call]
