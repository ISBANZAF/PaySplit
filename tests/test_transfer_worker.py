
import asyncio
from datetime import datetime, timezone

import pytest

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.database.models import (
    User,
    Destination,
    DestinationType,
    PayCycle,
    PayCycleStatus,
    Transaction,
    TransactionStatus,
)
from app.core.security import encrypt_account_number
from app.scheduler import jobs


@pytest.fixture
def worker_environment(monkeypatch):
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
            email="worker-test@example.com",
            full_name="Worker Test User",
            hashed_password="test-password-hash",
            is_active=True,
            is_verified=True,
        )

        db.add(user)
        db.flush()

        destination = Destination(
            user_id=user.id,
            name="Worker Test Beneficiary",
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
            idempotency_key="worker-cycle-001",
            status=PayCycleStatus.PROCESSING,
        )

        db.add(cycle)
        db.flush()

        transaction = Transaction(
            pay_cycle_id=cycle.id,
            destination_id=destination.id,
            amount_kobo=3000000,
            status=TransactionStatus.PENDING,
            idempotency_key="worker-transaction-001",
        )

        db.add(transaction)
        db.commit()

        user_id = user.id
        destination_id = destination.id
        transaction_id = transaction.id

    monkeypatch.setattr(jobs, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(
        jobs.settings,
        "monnify_source_account_number",
        "1234567890",
    )
    monkeypatch.setattr(
        jobs.settings,
        "transfer_worker_batch_size",
        25,
    )

    yield (
        TestingSessionLocal,
        user_id,
        destination_id,
        transaction_id,
    )

    Base.metadata.drop_all(bind=engine)
    engine.dispose()


# ---------------------------------------------------------
# AUTOMATIC TRANSFER SUBMISSION
# ---------------------------------------------------------

def test_worker_submits_eligible_pending_transfer(
    worker_environment,
    monkeypatch,
):
    TestingSessionLocal, _, _, transaction_id = worker_environment

    calls = []

    async def fake_initiate_transfer(
        transaction_id,
        db,
        current_user,
    ):
        calls.append(transaction_id)

        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = (
            f"PAYSPLIT-TX-{transaction.id}"
        )
        transaction.initiated_at = datetime.now(timezone.utc)
        transaction.provider_status = "PENDING_AUTHORIZATION"
        db.commit()

    async def fake_check_transfer_status(**kwargs):
        pytest.fail(
            "A newly submitted transfer should not be reconciled "
            "in the same worker cycle."
        )

    monkeypatch.setattr(
        jobs,
        "initiate_transfer",
        fake_initiate_transfer,
    )
    monkeypatch.setattr(
        jobs,
        "check_transfer_status",
        fake_check_transfer_status,
    )

    results = asyncio.run(jobs.run_transfer_worker_once())

    assert calls == [transaction_id]
    assert results["checked"] == 1
    assert results["submitted"] == 1
    assert results["reconciled"] == 0
    assert results["errors"] == 0

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.provider_reference == (
            f"PAYSPLIT-TX-{transaction_id}"
        )
        assert transaction.initiated_at is not None


# ---------------------------------------------------------
# EXISTING PROVIDER REFERENCES
# ---------------------------------------------------------

def test_worker_reconciles_existing_provider_reference(
    worker_environment,
    monkeypatch,
):
    TestingSessionLocal, _, _, transaction_id = worker_environment

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = (
            f"PAYSPLIT-TX-{transaction_id}"
        )
        transaction.initiated_at = datetime.now(timezone.utc)
        transaction.provider_status = "PENDING"
        db.commit()

    reconciled = []

    async def fake_initiate_transfer(**kwargs):
        pytest.fail(
            "The worker must not initiate a transaction "
            "that already has a provider reference."
        )

    async def fake_check_transfer_status(
        transaction_id,
        db,
        current_user,
    ):
        reconciled.append(transaction_id)

    monkeypatch.setattr(
        jobs,
        "initiate_transfer",
        fake_initiate_transfer,
    )
    monkeypatch.setattr(
        jobs,
        "check_transfer_status",
        fake_check_transfer_status,
    )

    results = asyncio.run(jobs.run_transfer_worker_once())

    assert reconciled == [transaction_id]
    assert results["checked"] == 1
    assert results["submitted"] == 0
    assert results["reconciled"] == 1
    assert results["errors"] == 0


# ---------------------------------------------------------
# KYC PROTECTION
# ---------------------------------------------------------

def test_worker_skips_user_without_kyc_verification(
    worker_environment,
    monkeypatch,
):
    TestingSessionLocal, user_id, _, _ = worker_environment

    with TestingSessionLocal() as db:
        user = db.get(User, user_id)
        user.is_verified = False
        db.commit()

    async def fake_initiate_transfer(**kwargs):
        pytest.fail(
            "The worker must not submit transfers for "
            "users who have not completed KYC."
        )

    monkeypatch.setattr(
        jobs,
        "initiate_transfer",
        fake_initiate_transfer,
    )

    results = asyncio.run(jobs.run_transfer_worker_once())

    assert results["skipped"] == 1
    assert results["submitted"] == 0
    assert results["errors"] == 0


# ---------------------------------------------------------
# BENEFICIARY VERIFICATION
# ---------------------------------------------------------

def test_worker_skips_unverified_beneficiary(
    worker_environment,
    monkeypatch,
):
    TestingSessionLocal, _, destination_id, _ = worker_environment

    with TestingSessionLocal() as db:
        destination = db.get(Destination, destination_id)
        destination.account_verified = False
        db.commit()

    async def fake_initiate_transfer(**kwargs):
        pytest.fail(
            "The worker must not submit transfers to "
            "unverified beneficiary accounts."
        )

    monkeypatch.setattr(
        jobs,
        "initiate_transfer",
        fake_initiate_transfer,
    )

    results = asyncio.run(jobs.run_transfer_worker_once())

    assert results["skipped"] == 1
    assert results["submitted"] == 0
    assert results["errors"] == 0


# ---------------------------------------------------------
# FUNDING ACCOUNT CONFIGURATION
# ---------------------------------------------------------

def test_worker_skips_when_funding_account_is_missing(
    worker_environment,
    monkeypatch,
):
    monkeypatch.setattr(
        jobs.settings,
        "monnify_source_account_number",
        None,
    )

    async def fake_initiate_transfer(**kwargs):
        pytest.fail(
            "The worker must not initiate transfers without "
            "a configured funding account."
        )

    monkeypatch.setattr(
        jobs,
        "initiate_transfer",
        fake_initiate_transfer,
    )

    results = asyncio.run(jobs.run_transfer_worker_once())

    assert results["skipped"] == 1
    assert results["submitted"] == 0
    assert results["errors"] == 0


# ---------------------------------------------------------
# TIMEOUT AND RECONCILIATION SAFETY
# ---------------------------------------------------------

def test_worker_does_not_resubmit_after_submission_timeout(
    worker_environment,
    monkeypatch,
):
    TestingSessionLocal, _, _, transaction_id = worker_environment

    submission_calls = []
    reconciliation_calls = []

    async def fake_initiate_transfer(
        transaction_id,
        db,
        current_user,
    ):
        submission_calls.append(transaction_id)

        # Simulate the real route claiming and saving the
        # provider reference before the network request.
        transaction = db.get(Transaction, transaction_id)
        transaction.provider_reference = (
            f"PAYSPLIT-TX-{transaction.id}"
        )
        transaction.initiated_at = datetime.now(timezone.utc)
        db.commit()

        raise HTTPException(
            status_code=502,
            detail="Could not connect to Monnify.",
        )

    async def fake_check_transfer_status(
        transaction_id,
        db,
        current_user,
    ):
        reconciliation_calls.append(transaction_id)

    monkeypatch.setattr(
        jobs,
        "initiate_transfer",
        fake_initiate_transfer,
    )
    monkeypatch.setattr(
        jobs,
        "check_transfer_status",
        fake_check_transfer_status,
    )

    first_run = asyncio.run(jobs.run_transfer_worker_once())

    assert first_run["errors"] == 1
    assert first_run["submitted"] == 0

    # The next run must reconcile the saved reference,
    # not submit another payment.
    second_run = asyncio.run(jobs.run_transfer_worker_once())

    assert submission_calls == [transaction_id]
    assert reconciliation_calls == [transaction_id]
    assert second_run["reconciled"] == 1
    assert second_run["submitted"] == 0

    with TestingSessionLocal() as db:
        transaction = db.get(Transaction, transaction_id)

        assert transaction.status == TransactionStatus.PENDING
        assert transaction.provider_reference == (
            f"PAYSPLIT-TX-{transaction_id}"
        )
