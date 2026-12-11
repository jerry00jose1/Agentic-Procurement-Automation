"""Persistent conversation state store, separate from ApprovalVault."""

from __future__ import annotations

from sqlalchemy.orm import Session, sessionmaker

from procurement_agent.approvals.models import ConversationRow


class ConversationStore:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def get(self, conversation_id: str) -> str | None:
        with self._sessions() as session:
            row = session.get(ConversationRow, conversation_id)
            return None if row is None else row.state_json

    def save(
        self,
        conversation_id: str,
        state_json: str,
        *,
        active_proposal_id: str | None = None,
    ) -> None:
        with self._sessions() as session:
            session.merge(
                ConversationRow(
                    id=conversation_id,
                    state_json=state_json,
                    active_proposal_id=active_proposal_id,
                )
            )
            session.commit()
