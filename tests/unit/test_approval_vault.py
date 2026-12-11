from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from procurement_agent.agent.store import ConversationStore
from procurement_agent.approvals.errors import ApprovalError, ErpRejectedError
from procurement_agent.approvals.models import AuditEventRow, Base, ConversationRow, ProposalRow
from procurement_agent.approvals.orders import DraftPurchaseOrder, PurchaseOrderLine
from procurement_agent.approvals.service import ApprovalVault


def _order(supplier: str = "Delta Distribution LLC 068") -> DraftPurchaseOrder:
    return DraftPurchaseOrder(
        supplier=supplier,
        company="Northwind Components",
        warehouse="Stores - NC",
        transaction_date=date(2024, 6, 1),
        schedule_date=date(2024, 6, 15),
        items=[PurchaseOrderLine(item_code="M01-01", qty=10, rate=4.5)],
    )


class FakeWriter:
    def __init__(self) -> None:
        self.calls: list[DraftPurchaseOrder] = []

    def create_draft(self, order: DraftPurchaseOrder) -> str:
        self.calls.append(order)
        return f"PUR-ORD-TEST-{len(self.calls)}"


@pytest.fixture
def vault() -> tuple[ApprovalVault, sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _foreign_keys(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    return ApprovalVault(sessions, {"U-APPROVER"}), sessions


def test_stage_keeps_the_exact_order_and_replays_the_same_key(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, _sessions = vault
    first = store.stage("req-1", _order())
    second = store.stage("req-1", _order(supplier="Someone Else"))
    assert first.id == second.id
    assert second.payload.supplier == "Delta Distribution LLC 068"
    assert second.payload.items[0].qty == 10
    assert second.payload.items[0].rate == 4.5


def test_stranger_cannot_approve(vault: tuple[ApprovalVault, sessionmaker[Session]]) -> None:
    store, _sessions = vault
    proposal = store.stage("req-2", _order())
    with pytest.raises(ApprovalError) as caught:
        store.approve(proposal.id, "U-STRANGER")
    assert caught.value.code == "unauthorized"
    assert store.stage("req-2", _order()).status == "proposed"


def test_approved_parameters_cannot_be_changed(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, sessions = vault
    proposal = store.stage("req-3", _order())
    store.approve(proposal.id, "U-APPROVER")
    with pytest.raises(ApprovalError) as caught:
        store.replace(proposal.id, _order(supplier="Changed Supplier"), "U-APPROVER")
    assert caught.value.code == "immutable"

    with sessions() as session:
        row = session.get(ProposalRow, proposal.id)
        assert row is not None
        row.payload_json = row.payload_json.replace(
            "Delta Distribution LLC 068",
            "Tampered Supplier",
        )
        session.commit()
    writer = FakeWriter()
    with pytest.raises(ApprovalError) as caught:
        store.execute(proposal.id, "U-APPROVER", writer)
    assert caught.value.code == "tampered"
    assert writer.calls == []


def test_executing_twice_creates_one_erp_document(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, _sessions = vault
    writer = FakeWriter()
    proposal = store.stage("req-4", _order())
    store.approve(proposal.id, "U-APPROVER")
    with pytest.raises(ApprovalError) as caught:
        store.approve(proposal.id, "U-APPROVER")
    assert caught.value.code == "invalid_state"

    first = store.execute(proposal.id, "U-APPROVER", writer)
    second = store.execute(proposal.id, "U-APPROVER", writer)
    assert first.erp_document_name == "PUR-ORD-TEST-1"
    assert second.erp_document_name == "PUR-ORD-TEST-1"
    assert len(writer.calls) == 1


def test_a_failed_send_cannot_be_retried_into_a_second_order(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, _sessions = vault
    proposal = store.stage("req-5", _order())
    store.approve(proposal.id, "U-APPROVER")

    class FailingWriter:
        def create_draft(self, order: DraftPurchaseOrder) -> str:
            raise RuntimeError("ERPNext did not answer")

    with pytest.raises(ApprovalError) as caught:
        store.execute(proposal.id, "U-APPROVER", FailingWriter())
    assert caught.value.code == "erp"
    assert "ERPNext did not answer" in str(caught.value)
    assert store.stage("req-5", _order()).status == "executing"

    retry = FakeWriter()
    with pytest.raises(ApprovalError) as caught:
        store.execute(proposal.id, "U-APPROVER", retry)
    assert caught.value.code == "invalid_state"
    assert retry.calls == []


def test_definite_erp_rejection_rolls_back_status_and_surfaces_message(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, _sessions = vault
    proposal = store.stage("req-6", _order())

    class RejectingWriter:
        def create_draft(self, order: DraftPurchaseOrder) -> str:
            raise ErpRejectedError("Supplier Delta Distribution LLC 068 is disabled")

        def submit(self, name: str) -> None:
            raise AssertionError("submit must not be called")

    with pytest.raises(ApprovalError) as caught:
        store.approve_and_execute(proposal.id, "U-APPROVER", RejectingWriter())
    assert caught.value.code == "erp"
    assert "Supplier Delta Distribution LLC 068 is disabled" in str(caught.value)

    saved = store.get(proposal.id)
    assert saved is not None
    assert saved.status == "proposed"
    assert saved.approved_by is None

    class SucceedingWriter(FakeWriter):
        def __init__(self) -> None:
            super().__init__()
            self.submitted: list[str] = []

        def submit(self, name: str) -> None:
            self.submitted.append(name)

    writer = SucceedingWriter()
    outcome = store.approve_and_execute(proposal.id, "U-APPROVER", writer)
    assert outcome.proposal.status == "executed"
    assert len(writer.calls) == 1
    assert writer.submitted == ["PUR-ORD-TEST-1"]


def test_concurrent_approve_and_execute_creates_only_one_draft(tmp_path: Path) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path}/concurrent.sqlite",
        connect_args={"timeout": 5},
    )
    Base.metadata.create_all(engine)
    store = ApprovalVault(sessionmaker(bind=engine, expire_on_commit=False), {"U-APPROVER"})
    proposal = store.stage("req-7", _order())
    barrier = Barrier(2)

    class CountingWriter:
        def __init__(self) -> None:
            self.drafts = 0
            self.submits = 0

        def create_draft(self, order: DraftPurchaseOrder) -> str:
            self.drafts += 1
            return f"PUR-ORD-CONCURRENT-{self.drafts}"

        def submit(self, name: str) -> None:
            self.submits += 1

    writer = CountingWriter()

    def click() -> str:
        barrier.wait()
        try:
            outcome = store.approve_and_execute(proposal.id, "U-APPROVER", writer)
            return "replayed" if outcome.already_executed else outcome.proposal.status
        except ApprovalError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: click(), range(2)))

    assert writer.drafts == 1
    assert writer.submits == 1
    assert "executed" in results
    assert any(item in {"invalid_state", "replayed"} for item in results)


def test_line_total_sums_all_items() -> None:
    order = DraftPurchaseOrder(
        supplier="Delta Distribution LLC 068",
        company="Northwind Components",
        warehouse="Stores - NC",
        transaction_date=date(2024, 6, 1),
        schedule_date=date(2024, 6, 15),
        items=[
            PurchaseOrderLine(item_code="M01-01", qty=10, rate=4.5),
            PurchaseOrderLine(item_code="M01-02", qty=2, rate=15.0),
        ],
    )
    assert order.line_total() == 75.0


def test_db_status_constraint_and_foreign_key_cascades(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, sessions = vault
    proposal = store.stage("req-fk-1", _order())
    conversations = ConversationStore(sessions)
    conversations.save("conv-1", '{"item":"M01-01"}', active_proposal_id=proposal.id)

    # CheckConstraint rejects unknown statuses at the database level.
    with sessions() as session:
        row = session.get(ProposalRow, proposal.id)
        assert row is not None
        row.status = "bogus_status"
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

    # Deleting a proposal cascades to audit_events and sets buyer_conversations FK to NULL.
    with sessions() as session:
        row = session.get(ProposalRow, proposal.id)
        assert row is not None
        session.delete(row)
        session.commit()

    with sessions() as session:
        assert session.scalar(select(func.count()).select_from(AuditEventRow)) == 0
        conv = session.get(ConversationRow, "conv-1")
        assert conv is not None
        assert conv.active_proposal_id is None


def test_stage_revision_atomically_supersedes_and_stages(
    vault: tuple[ApprovalVault, sessionmaker[Session]],
) -> None:
    store, _sessions = vault
    first = store.stage("req-rev-1", _order())
    second = store.stage_revision(
        "req-rev-2",
        _order(supplier="Revised Supplier"),
        supersede_proposal_id=first.id,
        slack_channel="C1",
        slack_ts="100.200",
    )
    old = store.get(first.id)
    assert old is not None and old.status == "superseded"
    assert second.status == "proposed"
    assert second.slack_channel == "C1"
    assert second.slack_ts == "100.200"
