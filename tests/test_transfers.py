
from datetime import datetime, timezone

import pytest

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.database.base import Base
from app.database.connection import get_db
from app.database.models import (
    User,
    Destination,
    DestinationType,
    PayCycle,
    PayCycleStatus,
    Transaction,
    TransactionStatus,
    LedgerEntry,
    LedgerDirection,
)
from app.core.dependencies import get_current_user
from app.core.security import encrypt_account_number
from app.routers import transfers


# ---------------------------------------------------------
# FIXTURES
# ---------------------------------------------------------

@pytest.fixture
def transfer_environment():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    TestingSessionLocal = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )

    Base.metadata.create_all(bind=engine)

    with TestingSessionLocal() as db:
        user = User(
            email="transfer-test@example.com",
            full_name="Transfer Test User",
            hashed_password="test-password-hash",
            is_active=True,
            is_verified=True,
        )

        db.add(user)
        db.flush()

        destination = Destination(
            user_id=user.id,
            name="Verified Test Beneficiary",
            destination_type=DestinationType.BANK_TRANSFER,
            bank_name="Test Bank",
            bank_code="001",
            account_number=encrypt_account_number("1234567890"),
            verified_account_name="Test Account Holder",
            account_verified=True,
            is_active=True,
        )

        db.add(destination)
        db.flush()

        cycle = PayCycle(
            user_id=user.id,
            gross_income_kobo=10000000,
            idempotency_key="transfer-cycle-001",
            status=PayCycleStatus.PROCESSING,
        )

        db.add(cycle)
        db.flush()

        transaction = Transaction(
            pay_cycle_id=cycle.id,
            destination_id=destination.id,
            amount_kobo=3000000,
            status=TransactionStatus.PENDING,
            idempotency_key="transfer-transaction-001",
        )

        db.add(transaction)
        db.flush()

        db.add_all([
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=transaction.id,
                account_code="user_available",
                direction=LedgerDirection.DEBIT,
                amount_kobo=3000000,
            ),
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=transaction.id,
                account_code=f"destination:{destination.id}",
                direction=LedgerDirection.CREDIT,
                amount_kobo=3000000,
            ),
        ])

        db.commit()

        user_id = user.id
        transaction_id = transaction.id
        destination_id = destination.id

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    def override_get_current_user():
        with TestingSessionLocal() as db:
            return db.get(User, user_id)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user

    client = TestClient(app)

    yield (
        client,
        TestingSessionLocal,
        user_id,
        transaction_id,
        destination_id,
    )

    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def configured_funding_account(monkeypatch):
    monkeypatch.setattr(
        transfers.settings,
        "monnify_source_account_number",
        "1234567890",
    )


# ---------------------------------------------------------
# TRANSFER INITIATION
# ---------------------------------------------------------

def test_transfer_initiation_submits_to_monnify(
    transfer_environment,
    configured_funding_account,
    monkeypatch,
):
    (
        client,
        TestingSessionLocal,
        _,
        transaction_id,
        _,
    ) = transfer_environment

    async def fake_initiate_bank_transfer(**kwargs):
        assert kwargs["amount_kobo"] == 3000000
        assert kwargs["reference"] == f"PAYSPLIT-TX-{transaction_id}"
        assert kwargs["destination_bank_code"] == "001"
        assert kwargs["destination_account_number"] == "1234567890"
        assert kwargs["destination_account_name"] == "Test Account Holder"

        return {
            "status": "PENDING_AUTHORIZATION",
            "message": "OTP required",
        }

    monkeypatch.setattr(
        transfers,
        "initiate_bank_transfer",
        fake_initiate_bank_transfer,
    )

    response = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    assert response.status_code == 200

    data = response.json()

    assert data["status"] == "pending"
    assert data["provider_status"] == "PENDING_AUTHORIZATION"
    assert data["provider_reference"] == f"PAYSPLIT-TX-{transaction_id}"
    assert data["initiated_at"] is not None

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.status == TransactionStatus.PENDING
        assert transaction.provider_reference == f"PAYSPLIT-TX-{transaction_id}"
        assert transaction.initiated_at is not None


def test_transfer_cannot_be_initiated_twice(
    transfer_environment,
    configured_funding_account,
    monkeypatch,
):
    client, _, _, transaction_id, _ = transfer_environment

    async def fake_initiate_bank_transfer(**kwargs):
        return {
            "status": "PENDING_AUTHORIZATION",
        }

    monkeypatch.setattr(
        transfers,
        "initiate_bank_transfer",
        fake_initiate_bank_transfer,
    )

    first = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    second = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    assert first.status_code == 200
    assert second.status_code == 409


def test_unverified_beneficiary_cannot_receive_transfer(
    transfer_environment,
    configured_funding_account,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, destination_id = (
        transfer_environment
    )

    with TestingSessionLocal() as db:
        destination = db.get(Destination, destination_id)
        destination.account_verified = False
        db.commit()

    async def fake_initiate_bank_transfer(**kwargs):
        pytest.fail("Monnify must not be called for an unverified account.")

    monkeypatch.setattr(
        transfers,
        "initiate_bank_transfer",
        fake_initiate_bank_transfer,
    )

    response = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    assert response.status_code == 400
    assert "not been verified" in response.json()["detail"]


def test_transfer_cannot_use_another_users_destination(
    transfer_environment,
    configured_funding_account,
    monkeypatch,
):
    (
        client,
        TestingSessionLocal,
        _,
        transaction_id,
        destination_id,
    ) = transfer_environment

    with TestingSessionLocal() as db:
        another_user = User(
            email="another-user@example.com",
            full_name="Another User",
            hashed_password="test-password-hash",
            is_active=True,
            is_verified=True,
        )

        db.add(another_user)
        db.flush()

        destination = db.get(Destination, destination_id)
        destination.user_id = another_user.id

        db.commit()

    async def fake_initiate_bank_transfer(**kwargs):
        pytest.fail(
            "Monnify must not be called for another user's destination."
        )

    monkeypatch.setattr(
        transfers,
        "initiate_bank_transfer",
        fake_initiate_bank_transfer,
    )

    response = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    assert response.status_code == 403
    assert (
        response.json()["detail"]
        == "This destination does not belong to the transaction owner."
    )

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.provider_reference is None
        assert transaction.initiated_at is None
        assert transaction.status == TransactionStatus.PENDING


# ---------------------------------------------------------
# OTP AUTHORIZATION
# ---------------------------------------------------------

def test_transfer_otp_authorization(
    transfer_environment,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, _ = transfer_environment

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = f"PAYSPLIT-TX-{transaction_id}"
        transaction.provider_status = "PENDING_AUTHORIZATION"
        transaction.initiated_at = datetime.now(timezone.utc)
        db.commit()

    async def fake_authorize_bank_transfer(**kwargs):
        assert kwargs["reference"] == f"PAYSPLIT-TX-{transaction_id}"
        assert kwargs["authorization_code"] == "123456"

        return {
            "status": "PENDING",
            "message": "Authorization accepted",
        }

    monkeypatch.setattr(
        transfers,
        "authorize_bank_transfer",
        fake_authorize_bank_transfer,
    )

    response = client.post(
        f"/transfers/{transaction_id}/authorize",
        json={"authorization_code": "123456"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["status"] == "pending"
    assert data["provider_status"] == "PENDING"
    assert data["settled_at"] is None


def test_transfer_otp_resend(
    transfer_environment,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, _ = transfer_environment

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = f"PAYSPLIT-TX-{transaction_id}"
        transaction.provider_status = "PENDING_AUTHORIZATION"
        transaction.initiated_at = datetime.now(timezone.utc)
        db.commit()

    async def fake_resend_bank_transfer_otp(**kwargs):
        assert kwargs["reference"] == f"PAYSPLIT-TX-{transaction_id}"

        return {
            "status": "PENDING_AUTHORIZATION",
            "message": "OTP resent",
        }

    monkeypatch.setattr(
        transfers,
        "resend_bank_transfer_otp",
        fake_resend_bank_transfer_otp,
    )

    response = client.post(
        f"/transfers/{transaction_id}/resend-otp"
    )

    assert response.status_code == 200
    assert response.json()["status"] == "pending"


# ---------------------------------------------------------
# TRANSFER SETTLEMENT
# ---------------------------------------------------------

def test_confirmed_successful_transfer_updates_transaction(
    transfer_environment,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, _ = transfer_environment

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = f"PAYSPLIT-TX-{transaction_id}"
        transaction.provider_status = "PENDING"
        transaction.initiated_at = datetime.now(timezone.utc)
        db.commit()

    async def fake_get_bank_transfer_status(**kwargs):
        return {
            "status": "SUCCESS",
            "message": "Transfer completed",
        }

    monkeypatch.setattr(
        transfers,
        "get_bank_transfer_status",
        fake_get_bank_transfer_status,
    )

    response = client.get(
        f"/transfers/{transaction_id}/status"
    )

    assert response.status_code == 200

    data = response.json()

    assert data["status"] == "successful"
    assert data["provider_status"] == "SUCCESS"
    assert data["settled_at"] is not None

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.status == TransactionStatus.SUCCESSFUL
        assert transaction.settled_at is not None

        entry_count = db.scalar(
            select(func.count()).select_from(LedgerEntry).where(
                LedgerEntry.transaction_id == transaction_id
            )
        )

        assert entry_count == 2


def test_confirmed_failed_transfer_reverses_ledger(
    transfer_environment,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, destination_id = (
        transfer_environment
    )

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = f"PAYSPLIT-TX-{transaction_id}"
        transaction.provider_status = "PENDING"
        transaction.initiated_at = datetime.now(timezone.utc)
        db.commit()

    async def fake_get_bank_transfer_status(**kwargs):
        return {
            "status": "FAILED",
            "message": "Beneficiary bank rejected transfer",
        }

    monkeypatch.setattr(
        transfers,
        "get_bank_transfer_status",
        fake_get_bank_transfer_status,
    )

    response = client.get(
        f"/transfers/{transaction_id}/status"
    )

    assert response.status_code == 200

    data = response.json()

    assert data["status"] == "failed"
    assert data["failed_at"] is not None

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.status == TransactionStatus.FAILED

        entries = db.scalars(
            select(LedgerEntry).where(
                LedgerEntry.transaction_id == transaction_id
            )
        ).all()

        assert len(entries) == 4

        debit_total = sum(
            entry.amount_kobo
            for entry in entries
            if entry.direction == LedgerDirection.DEBIT
        )

        credit_total = sum(
            entry.amount_kobo
            for entry in entries
            if entry.direction == LedgerDirection.CREDIT
        )

        assert debit_total == 6000000
        assert credit_total == 6000000

        user_available_credits = sum(
            entry.amount_kobo
            for entry in entries
            if (
                entry.account_code == "user_available"
                and entry.direction == LedgerDirection.CREDIT
            )
        )

        destination_debits = sum(
            entry.amount_kobo
            for entry in entries
            if (
                entry.account_code == f"destination:{destination_id}"
                and entry.direction == LedgerDirection.DEBIT
            )
        )

        assert user_available_credits == 3000000
        assert destination_debits == 3000000


def test_repeated_failed_status_check_does_not_reverse_ledger_twice(
    transfer_environment,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, _ = (
        transfer_environment
    )

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = f"PAYSPLIT-TX-{transaction_id}"
        transaction.provider_status = "PENDING"
        transaction.initiated_at = datetime.now(timezone.utc)
        db.commit()

    async def fake_get_bank_transfer_status(**kwargs):
        return {
            "status": "FAILED",
            "message": "Transfer failed",
        }

    monkeypatch.setattr(
        transfers,
        "get_bank_transfer_status",
        fake_get_bank_transfer_status,
    )

    first_response = client.get(
        f"/transfers/{transaction_id}/status"
    )

    second_response = client.get(
        f"/transfers/{transaction_id}/status"
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200

    assert first_response.json()["status"] == "failed"
    assert second_response.json()["status"] == "failed"

    with TestingSessionLocal() as db:
        entry_count = db.scalar(
            select(func.count()).select_from(LedgerEntry).where(
                LedgerEntry.transaction_id == transaction_id
            )
        )

        assert entry_count == 4


# ---------------------------------------------------------
# TIMEOUT AND RECONCILIATION
# ---------------------------------------------------------

def test_transfer_timeout_keeps_reference_for_reconciliation(
    transfer_environment,
    configured_funding_account,
    monkeypatch,
):
    client, TestingSessionLocal, _, transaction_id, _ = transfer_environment

    async def fake_initiate_bank_transfer(**kwargs):
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify.",
        )

    monkeypatch.setattr(
        transfers,
        "initiate_bank_transfer",
        fake_initiate_bank_transfer,
    )

    response = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    assert response.status_code == 502

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.status == TransactionStatus.PENDING
        assert transaction.provider_reference == f"PAYSPLIT-TX-{transaction_id}"
        assert transaction.initiated_at is not None

    second_response = client.post(
        f"/transfers/{transaction_id}/initiate"
    )

    assert second_response.status_code == 409


# ---------------------------------------------------------
# PAY CYCLE LIFECYCLE
# ---------------------------------------------------------

def test_pending_transfer_keeps_pay_cycle_processing(
    transfer_environment,
):
    _, TestingSessionLocal, _, transaction_id, _ = transfer_environment

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        cycle_id = transaction.pay_cycle_id

        cycle = db.get(PayCycle, cycle_id)
        cycle.executed_at = None

        transfers.reconcile_pay_cycle_status(db, cycle_id)
        db.commit()

        db.refresh(cycle)

        assert cycle.status == PayCycleStatus.PROCESSING
        assert cycle.executed_at is None


def test_failed_and_pending_transfers_keep_pay_cycle_processing(
    transfer_environment,
):
    _, TestingSessionLocal, _, transaction_id, destination_id = (
        transfer_environment
    )

    with TestingSessionLocal() as db:
        pending_transaction = db.get(Transaction, transaction_id)
        cycle_id = pending_transaction.pay_cycle_id

        failed_transaction = Transaction(
            pay_cycle_id=cycle_id,
            destination_id=destination_id,
            amount_kobo=2000000,
            status=TransactionStatus.FAILED,
            idempotency_key="transfer-transaction-failed-002",
        )

        db.add(failed_transaction)
        db.flush()

        cycle = db.get(PayCycle, cycle_id)
        cycle.executed_at = None

        transfers.reconcile_pay_cycle_status(db, cycle_id)
        db.commit()

        db.refresh(cycle)

        assert pending_transaction.status == TransactionStatus.PENDING
        assert failed_transaction.status == TransactionStatus.FAILED
        assert cycle.status == PayCycleStatus.PROCESSING
        assert cycle.executed_at is None


def test_all_successful_transfers_complete_pay_cycle(
    transfer_environment,
):
    _, TestingSessionLocal, _, transaction_id, _ = transfer_environment

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.status = TransactionStatus.SUCCESSFUL

        cycle = db.get(PayCycle, transaction.pay_cycle_id)
        cycle.executed_at = None

        transfers.reconcile_pay_cycle_status(db, cycle.id)
        db.commit()

        db.refresh(cycle)

        assert cycle.status == PayCycleStatus.COMPLETED
        assert cycle.executed_at is not None


def test_all_terminal_transfers_with_failure_fail_pay_cycle(
    transfer_environment,
):
    _, TestingSessionLocal, _, transaction_id, destination_id = (
        transfer_environment
    )

    with TestingSessionLocal() as db:
        successful_transaction = db.get(Transaction, transaction_id)
        successful_transaction.status = TransactionStatus.SUCCESSFUL

        failed_transaction = Transaction(
            pay_cycle_id=successful_transaction.pay_cycle_id,
            destination_id=destination_id,
            amount_kobo=2000000,
            status=TransactionStatus.FAILED,
            idempotency_key="transfer-transaction-failed-003",
        )

        db.add(failed_transaction)
        db.flush()

        cycle = db.get(PayCycle, successful_transaction.pay_cycle_id)
        cycle.executed_at = None

        transfers.reconcile_pay_cycle_status(db, cycle.id)
        db.commit()

        db.refresh(cycle)

        assert cycle.status == PayCycleStatus.FAILED
        assert cycle.executed_at is not None


def test_pay_cycle_execution_time_waits_until_all_transfers_finish(
    transfer_environment,
):
    _, TestingSessionLocal, _, transaction_id, destination_id = (
        transfer_environment
    )

    with TestingSessionLocal() as db:
        first_transaction = db.get(Transaction, transaction_id)
        cycle_id = first_transaction.pay_cycle_id

        first_transaction.status = TransactionStatus.SUCCESSFUL

        second_transaction = Transaction(
            pay_cycle_id=cycle_id,
            destination_id=destination_id,
            amount_kobo=2000000,
            status=TransactionStatus.PENDING,
            idempotency_key="transfer-transaction-pending-004",
        )

        db.add(second_transaction)
        db.flush()

        cycle = db.get(PayCycle, cycle_id)

        transfers.reconcile_pay_cycle_status(db, cycle_id)
        db.commit()
        db.refresh(cycle)

        assert cycle.status == PayCycleStatus.PROCESSING
        assert cycle.executed_at is None

        second_transaction.status = TransactionStatus.SUCCESSFUL

        transfers.reconcile_pay_cycle_status(db, cycle_id)
        db.commit()
        db.refresh(cycle)

        assert cycle.status == PayCycleStatus.COMPLETED
        assert cycle.executed_at is not None
