
from datetime import datetime, timezone

import pytest

from fastapi.testclient import TestClient
from sqlalchemy import select, func, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.database.base import Base
from app.database.connection import get_db
from app.database.models import (
    User,
    VirtualAccount,
    Destination,
    DestinationType,
    PayCycle,
    PayCycleStatus,
    Transaction,
    TransactionStatus,
    LedgerEntry,
    LedgerDirection,
)
from app.core.security import encrypt_account_number
from app.routers import monnify


# ---------------------------------------------------------
# FIXTURES
# ---------------------------------------------------------

@pytest.fixture
def test_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    TestingSessionLocal = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
    )

    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    with TestingSessionLocal() as db:
        user = User(
            email="webhook-test@example.com",
            full_name="Webhook Test User",
            hashed_password="test-password-hash",
            is_active=True,
            is_verified=True,
        )

        db.add(user)
        db.flush()

        account = VirtualAccount(
            user_id=user.id,
            account_reference="PAYSPLIT-TEST-ACCOUNT",
            reservation_reference="TEST-RESERVATION",
            account_number=encrypt_account_number("1234567890"),
            account_name="Webhook Test User",
            bank_name="Test Bank",
            bank_code="000",
            currency_code="NGN",
            status="active",
        )

        db.add(account)
        db.commit()

    yield TestClient(app)

    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


# ---------------------------------------------------------
# DATABASE TEST HELPERS
# ---------------------------------------------------------

def open_test_db():
    db_generator = app.dependency_overrides[get_db]()
    db = next(db_generator)

    return db, db_generator


def close_test_db(db, db_generator):
    db.close()

    try:
        next(db_generator)
    except StopIteration:
        pass


def create_pending_transfer():
    """
    Create a PaySplit user, verified bank destination,
    processing pay cycle, pending transaction and balanced
    original allocation ledger entries.

    Transfer amount: 100000 kobo = ₦1,000.00.
    """

    db, db_generator = open_test_db()

    try:
        user = db.scalar(
            select(User).where(
                User.email == "webhook-test@example.com"
            )
        )

        destination = Destination(
            user_id=user.id,
            name="Test Beneficiary",
            destination_type=DestinationType.BANK_TRANSFER,
            bank_name="Test Bank",
            bank_code="000",
            account_number=encrypt_account_number("1234567890"),
            verified_account_name="Test Beneficiary",
            account_verified=True,
        )

        db.add(destination)
        db.flush()

        cycle = PayCycle(
            user_id=user.id,
            gross_income_kobo=100000,
            idempotency_key="DISBURSEMENT-WEBHOOK-CYCLE",
            status=PayCycleStatus.PROCESSING,
        )

        db.add(cycle)
        db.flush()

        transaction = Transaction(
            pay_cycle_id=cycle.id,
            destination_id=destination.id,
            amount_kobo=100000,
            idempotency_key="DISBURSEMENT-WEBHOOK-TX",
            status=TransactionStatus.PENDING,
            provider_reference="PAYSPLIT-TX-TEST-001",
            provider_status="PENDING",
            initiated_at=datetime.now(timezone.utc),
        )

        db.add(transaction)
        db.flush()

        # Original allocation:
        # DEBIT user_available
        # CREDIT destination account

        db.add_all([
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=transaction.id,
                account_code="user_available",
                direction=LedgerDirection.DEBIT,
                amount_kobo=100000,
            ),
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=transaction.id,
                account_code=f"destination:{destination.id}",
                direction=LedgerDirection.CREDIT,
                amount_kobo=100000,
            ),
        ])

        db.commit()

        transaction_id = transaction.id

        return transaction_id

    finally:
        close_test_db(db, db_generator)


def get_transfer_records(transaction_id):
    db, db_generator = open_test_db()

    try:
        transaction = db.get(
            Transaction,
            transaction_id,
        )

        cycle = db.get(
            PayCycle,
            transaction.pay_cycle_id,
        )

        entries = db.scalars(
            select(LedgerEntry).where(
                LedgerEntry.transaction_id == transaction_id
            )
        ).all()

        return {
            "transaction_status": transaction.status,
            "provider_status": transaction.provider_status,
            "pay_cycle_status": cycle.status,
            "settled_at": transaction.settled_at,
            "failed_at": transaction.failed_at,
            "ledger_entries": len(entries),
            "debits": sum(
                entry.amount_kobo
                for entry in entries
                if entry.direction == LedgerDirection.DEBIT
            ),
            "credits": sum(
                entry.amount_kobo
                for entry in entries
                if entry.direction == LedgerDirection.CREDIT
            ),
        }

    finally:
        close_test_db(db, db_generator)


# ---------------------------------------------------------
# INCOMING PAYMENT WEBHOOK HELPERS
# ---------------------------------------------------------

def make_webhook(amount):
    return {
        "eventType": "SUCCESSFUL_TRANSACTION",
        "eventData": {
            "paymentStatus": "PAID",
            "currencyCode": "NGN",
            "transactionReference": "TEST-TRANSACTION-001",
            "paymentReference": "TEST-PAYMENT-001",
            "amountPaid": str(amount),
            "product": {
                "reference": "PAYSPLIT-TEST-ACCOUNT",
                "type": "RESERVED_ACCOUNT",
            },
        },
    }


def mock_verified_transaction(amount):
    return {
        "paymentStatus": "PAID",
        "currencyCode": "NGN",
        "transactionReference": "TEST-TRANSACTION-001",
        "paymentReference": "TEST-PAYMENT-001",
        "amountPaid": str(amount),
    }


async def verify_1000(payment_reference):
    return mock_verified_transaction("1000.00")


async def verify_2000(payment_reference):
    return mock_verified_transaction("2000.00")


# ---------------------------------------------------------
# OUTGOING DISBURSEMENT WEBHOOK HELPERS
# ---------------------------------------------------------

def make_disbursement_webhook(
    event_type="SUCCESSFUL_DISBURSEMENT",
    amount="1000.00",
):
    return {
        "eventType": event_type,
        "eventData": {
            "reference": "PAYSPLIT-TX-TEST-001",
            "transactionReference": "MONNIFY-TX-TEST-001",
            "amount": str(amount),
            "currency": "NGN",
            "transactionDescription": "PaySplit test transfer",
        },
    }


def mock_successful_disbursement(reference):
    return {
        "status": "SUCCESS",
        "reference": reference,
        "transactionReference": "MONNIFY-TX-TEST-001",
        "amount": "1000.00",
    }


def mock_failed_disbursement(reference):
    return {
        "status": "FAILED",
        "reference": reference,
        "transactionReference": "MONNIFY-TX-TEST-001",
        "amount": "1000.00",
    }


async def verify_successful_disbursement(reference):
    return mock_successful_disbursement(reference)


async def verify_failed_disbursement(reference):
    return mock_failed_disbursement(reference)


async def verify_wrong_provider_status(reference):
    return mock_failed_disbursement(reference)


# ---------------------------------------------------------
# INCOMING PAYMENT TESTS
# ---------------------------------------------------------

def test_successful_payment_webhook(
    test_client,
    monkeypatch,
):
    monkeypatch.setattr(
        monnify,
        "verify_monnify_transaction",
        verify_1000,
    )

    response = test_client.post(
        "/monnify/webhook",
        json=make_webhook("1000.00"),
    )

    assert response.status_code == 200

    data = response.json()

    assert data["processed"] is True
    assert data["duplicate"] is False
    assert data["gross_income_kobo"] == 100000


def test_duplicate_payment_webhook(
    test_client,
    monkeypatch,
):
    monkeypatch.setattr(
        monnify,
        "verify_monnify_transaction",
        verify_1000,
    )

    first_response = test_client.post(
        "/monnify/webhook",
        json=make_webhook("1000.00"),
    )

    second_response = test_client.post(
        "/monnify/webhook",
        json=make_webhook("1000.00"),
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200

    assert first_response.json()["duplicate"] is False
    assert second_response.json()["duplicate"] is True

    db, db_generator = open_test_db()

    try:
        cycle_count = db.scalar(
            select(func.count()).select_from(PayCycle)
        )

        assert cycle_count == 1

    finally:
        close_test_db(db, db_generator)


def test_duplicate_reference_with_different_amount(
    test_client,
    monkeypatch,
):
    monkeypatch.setattr(
        monnify,
        "verify_monnify_transaction",
        verify_1000,
    )

    first_response = test_client.post(
        "/monnify/webhook",
        json=make_webhook("1000.00"),
    )

    assert first_response.status_code == 200

    monkeypatch.setattr(
        monnify,
        "verify_monnify_transaction",
        verify_2000,
    )

    second_response = test_client.post(
        "/monnify/webhook",
        json=make_webhook("2000.00"),
    )

    assert second_response.status_code == 409

    assert (
        second_response.json()["detail"]
        == "This payment reference already exists "
        "with a different verified amount."
    )


# ---------------------------------------------------------
# OUTGOING DISBURSEMENT TESTS
# ---------------------------------------------------------

def test_successful_disbursement_webhook(
    test_client,
    monkeypatch,
):
    transaction_id = create_pending_transfer()

    monkeypatch.setattr(
        monnify,
        "get_bank_transfer_status",
        verify_successful_disbursement,
    )

    response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(),
    )

    assert response.status_code == 200

    data = response.json()

    assert data["processed"] is True
    assert data["duplicate"] is False
    assert data["status"] == "successful"

    records = get_transfer_records(transaction_id)

    assert records["transaction_status"] == TransactionStatus.SUCCESSFUL
    assert records["provider_status"] == "SUCCESS"
    assert records["pay_cycle_status"] == PayCycleStatus.COMPLETED
    assert records["settled_at"] is not None
    assert records["failed_at"] is None

    # Successful transfer does not reverse the allocation.
    assert records["ledger_entries"] == 2
    assert records["debits"] == 100000
    assert records["credits"] == 100000


def test_failed_disbursement_webhook_reverses_ledger(
    test_client,
    monkeypatch,
):
    transaction_id = create_pending_transfer()

    monkeypatch.setattr(
        monnify,
        "get_bank_transfer_status",
        verify_failed_disbursement,
    )

    response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(
            event_type="FAILED_DISBURSEMENT",
        ),
    )

    assert response.status_code == 200

    data = response.json()

    assert data["processed"] is True
    assert data["duplicate"] is False
    assert data["status"] == "failed"

    records = get_transfer_records(transaction_id)

    assert records["transaction_status"] == TransactionStatus.FAILED
    assert records["provider_status"] == "FAILED"
    assert records["pay_cycle_status"] == PayCycleStatus.FAILED
    assert records["failed_at"] is not None
    assert records["settled_at"] is None

    # Two original entries plus two reversal entries.
    assert records["ledger_entries"] == 4

    # Debits and credits remain balanced.
    assert records["debits"] == 200000
    assert records["credits"] == 200000


def test_duplicate_successful_disbursement_does_not_reconcile_twice(
    test_client,
    monkeypatch,
):
    transaction_id = create_pending_transfer()

    monkeypatch.setattr(
        monnify,
        "get_bank_transfer_status",
        verify_successful_disbursement,
    )

    first_response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(),
    )

    second_response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(),
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200

    assert first_response.json()["duplicate"] is False
    assert second_response.json()["duplicate"] is True

    records = get_transfer_records(transaction_id)

    assert records["transaction_status"] == TransactionStatus.SUCCESSFUL
    assert records["pay_cycle_status"] == PayCycleStatus.COMPLETED
    assert records["ledger_entries"] == 2


def test_duplicate_failed_disbursement_does_not_reverse_twice(
    test_client,
    monkeypatch,
):
    transaction_id = create_pending_transfer()

    monkeypatch.setattr(
        monnify,
        "get_bank_transfer_status",
        verify_failed_disbursement,
    )

    first_response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(
            event_type="FAILED_DISBURSEMENT",
        ),
    )

    second_response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(
            event_type="FAILED_DISBURSEMENT",
        ),
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200

    assert first_response.json()["duplicate"] is False
    assert second_response.json()["duplicate"] is True

    records = get_transfer_records(transaction_id)

    assert records["transaction_status"] == TransactionStatus.FAILED
    assert records["pay_cycle_status"] == PayCycleStatus.FAILED

    # Reversal must happen exactly once.
    assert records["ledger_entries"] == 4
    assert records["debits"] == 200000
    assert records["credits"] == 200000


def test_invalid_disbursement_webhook_signature(
    test_client,
):
    create_pending_transfer()

    response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(),
        headers={
            "monnify-signature": "invalid-signature",
        },
    )

    assert response.status_code == 401

    assert (
        response.json()["detail"]
        == "Invalid Monnify webhook signature."
    )


def test_disbursement_webhook_rejects_wrong_amount(
    test_client,
    monkeypatch,
):
    transaction_id = create_pending_transfer()

    monkeypatch.setattr(
        monnify,
        "get_bank_transfer_status",
        verify_successful_disbursement,
    )

    response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(
            amount="2000.00",
        ),
    )

    assert response.status_code == 400

    assert (
        response.json()["detail"]
        == "Disbursement amount does not match the PaySplit transaction."
    )

    records = get_transfer_records(transaction_id)

    assert records["transaction_status"] == TransactionStatus.PENDING
    assert records["pay_cycle_status"] == PayCycleStatus.PROCESSING
    assert records["ledger_entries"] == 2


def test_disbursement_webhook_rejects_provider_status_mismatch(
    test_client,
    monkeypatch,
):
    transaction_id = create_pending_transfer()

    monkeypatch.setattr(
        monnify,
        "get_bank_transfer_status",
        verify_wrong_provider_status,
    )

    # Webhook claims success, but Monnify reports failure.
    response = test_client.post(
        "/monnify/disbursement-webhook",
        json=make_disbursement_webhook(
            event_type="SUCCESSFUL_DISBURSEMENT",
        ),
    )

    assert response.status_code == 409

    assert (
        response.json()["detail"]
        == "The webhook status does not match "
        "Monnify's verified transfer status."
    )

    records = get_transfer_records(transaction_id)

    assert records["transaction_status"] == TransactionStatus.PENDING
    assert records["pay_cycle_status"] == PayCycleStatus.PROCESSING
    assert records["ledger_entries"] == 2
