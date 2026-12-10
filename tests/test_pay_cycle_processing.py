
from types import SimpleNamespace

import pytest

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
    LedgerEntry,
    LedgerDirection,
    TransactionStatus,
    RuleType,
)
from app.core.dependencies import get_current_user
from app.core.security import encrypt_account_number
from app.routers import pay_cycles


@pytest.fixture
def test_environment():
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
            email="processing-test@example.com",
            full_name="Processing Test User",
            hashed_password="test-password-hash",
            is_active=True,
            is_verified=True,
        )

        db.add(user)
        db.flush()

        destination = Destination(
            user_id=user.id,
            name="Test Savings",
            destination_type=next(iter(DestinationType)),
            bank_name="Test Bank",
            account_number=encrypt_account_number("1234567890"),
            is_active=True,
        )

        db.add(destination)
        db.commit()

        user_id = user.id
        destination_id = destination.id

        db.expunge(user)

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

    yield client, TestingSessionLocal, user_id, destination_id

    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


@pytest.fixture
def active_rules(test_environment, monkeypatch):
    _, _, _, destination_id = test_environment

    rule = SimpleNamespace(
        id=1,
        destination_id=destination_id,
        rule_type=RuleType.FIXED,
        fixed_amount_kobo=3000000,
        percentage_basis_points=None,
        priority=1,
        is_active=True,
    )

    monkeypatch.setattr(
        pay_cycles,
        "get_user_active_rules",
        lambda db, user_id: [rule],
    )


def test_salary_processing_creates_successful_allocation(
    test_environment,
    active_rules,
):
    client, TestingSessionLocal, _, destination_id = test_environment

    response = client.post(
        "/pay-cycles/process",
        json={
            "gross_income_kobo": 10000000,
            "idempotency_key": "processing-test-001",
        },
    )

    assert response.status_code == 201

    data = response.json()

    assert data["gross_income_kobo"] == 10000000
    assert data["total_allocated_kobo"] == 3000000
    assert data["remaining_kobo"] == 7000000
    assert data["status"] == "completed"
    assert data["rejection_reason"] is None

    assert len(data["transactions"]) == 1

    transaction_data = data["transactions"][0]

    assert transaction_data["destination_id"] == destination_id
    assert transaction_data["amount_kobo"] == 3000000
    assert transaction_data["status"] == "successful"
    assert transaction_data["provider_reference"].startswith("SIM-")

    with TestingSessionLocal() as db:
        transaction = db.scalar(
            select(Transaction).where(
                Transaction.pay_cycle_id == data["id"]
            )
        )

        entries = db.scalars(
            select(LedgerEntry).where(
                LedgerEntry.transaction_id == transaction.id
            )
        ).all()

        assert len(entries) == 2

        debit = next(
            entry for entry in entries
            if entry.direction == LedgerDirection.DEBIT
        )

        credit = next(
            entry for entry in entries
            if entry.direction == LedgerDirection.CREDIT
        )

        assert debit.account_code == "user_available"
        assert credit.account_code == f"destination:{destination_id}"

        assert debit.amount_kobo == transaction.amount_kobo
        assert credit.amount_kobo == transaction.amount_kobo


def test_repeated_salary_request_does_not_duplicate_records(
    test_environment,
    active_rules,
):
    client, TestingSessionLocal, _, _ = test_environment

    payload = {
        "gross_income_kobo": 10000000,
        "idempotency_key": "processing-test-002",
    }

    first = client.post("/pay-cycles/process", json=payload)
    second = client.post("/pay-cycles/process", json=payload)

    assert first.status_code == 201
    assert second.status_code == 201

    assert first.json()["id"] == second.json()["id"]

    with TestingSessionLocal() as db:
        cycle_count = db.scalar(
            select(func.count()).select_from(PayCycle)
        )

        transaction_count = db.scalar(
            select(func.count()).select_from(Transaction)
        )

        ledger_count = db.scalar(
            select(func.count()).select_from(LedgerEntry)
        )

        assert cycle_count == 1
        assert transaction_count == 1
        assert ledger_count == 4


def test_same_idempotency_key_with_different_salary_is_rejected(
    test_environment,
    active_rules,
):
    client, TestingSessionLocal, _, _ = test_environment

    first = client.post(
        "/pay-cycles/process",
        json={
            "gross_income_kobo": 10000000,
            "idempotency_key": "processing-test-003",
        },
    )

    second = client.post(
        "/pay-cycles/process",
        json={
            "gross_income_kobo": 12000000,
            "idempotency_key": "processing-test-003",
        },
    )

    assert first.status_code == 201
    assert second.status_code == 409

    with TestingSessionLocal() as db:
        cycle_count = db.scalar(
            select(func.count()).select_from(PayCycle)
        )

        assert cycle_count == 1


def test_salary_processing_rejects_allocations_above_income(
    test_environment,
    monkeypatch,
):
    client, _, _, destination_id = test_environment

    rule = SimpleNamespace(
        id=1,
        destination_id=destination_id,
        rule_type=RuleType.FIXED,
        fixed_amount_kobo=12000000,
        percentage_basis_points=None,
        priority=1,
        is_active=True,
    )

    monkeypatch.setattr(
        pay_cycles,
        "get_user_active_rules",
        lambda db, user_id: [rule],
    )

    response = client.post(
        "/pay-cycles/process",
        json={
            "gross_income_kobo": 10000000,
            "idempotency_key": "processing-test-004",
        },
    )

    assert response.status_code == 422


def test_confirmed_payment_rejects_entire_split_but_records_full_income(
    test_environment,
    monkeypatch,
):
    _, TestingSessionLocal, user_id, destination_id = test_environment

    rule = SimpleNamespace(
        id=1,
        destination_id=destination_id,
        rule_type=RuleType.FIXED,
        fixed_amount_kobo=12000000,
        percentage_basis_points=None,
        priority=1,
        is_active=True,
    )

    monkeypatch.setattr(
        pay_cycles,
        "get_user_active_rules",
        lambda db, current_user_id: [rule],
    )

    gross_income_kobo = 10000000
    payment_reference = "confirmed-payment-001"

    with TestingSessionLocal() as db:
        user = db.get(User, user_id)

        cycle = pay_cycles.process_confirmed_payment(
            db=db,
            user=user,
            gross_income_kobo=gross_income_kobo,
            payment_reference=payment_reference,
        )

        data = pay_cycles.format_pay_cycle(cycle)

        assert cycle.status == PayCycleStatus.REJECTED
        assert cycle.rejection_reason is not None
        assert "12000000 kobo" in cycle.rejection_reason
        assert "10000000 kobo" in cycle.rejection_reason

        assert data["gross_income_kobo"] == gross_income_kobo
        assert data["total_allocated_kobo"] == 0
        assert data["remaining_kobo"] == gross_income_kobo
        assert data["transactions"] == []

        entries = db.scalars(
            select(LedgerEntry).where(
                LedgerEntry.pay_cycle_id == cycle.id
            )
        ).all()

        assert len(entries) == 2

        debit = next(
            entry for entry in entries
            if entry.direction == LedgerDirection.DEBIT
        )

        credit = next(
            entry for entry in entries
            if entry.direction == LedgerDirection.CREDIT
        )

        assert debit.account_code == "external_salary_source"
        assert credit.account_code == "user_available"

        assert debit.amount_kobo == gross_income_kobo
        assert credit.amount_kobo == gross_income_kobo

        assert debit.amount_kobo == credit.amount_kobo

        transaction_count = db.scalar(
            select(func.count()).select_from(Transaction).where(
                Transaction.pay_cycle_id == cycle.id
            )
        )

        assert transaction_count == 0


def test_repeated_rejected_confirmed_payment_does_not_duplicate_records(
    test_environment,
    monkeypatch,
):
    _, TestingSessionLocal, user_id, destination_id = test_environment

    rule = SimpleNamespace(
        id=1,
        destination_id=destination_id,
        rule_type=RuleType.FIXED,
        fixed_amount_kobo=12000000,
        percentage_basis_points=None,
        priority=1,
        is_active=True,
    )

    monkeypatch.setattr(
        pay_cycles,
        "get_user_active_rules",
        lambda db, current_user_id: [rule],
    )

    gross_income_kobo = 10000000
    payment_reference = "confirmed-payment-002"

    with TestingSessionLocal() as db:
        user = db.get(User, user_id)

        first = pay_cycles.process_confirmed_payment(
            db=db,
            user=user,
            gross_income_kobo=gross_income_kobo,
            payment_reference=payment_reference,
        )

        first_cycle_id = first.id

        second = pay_cycles.process_confirmed_payment(
            db=db,
            user=user,
            gross_income_kobo=gross_income_kobo,
            payment_reference=payment_reference,
        )

        assert second.id == first_cycle_id
        assert second.status == PayCycleStatus.REJECTED

        cycle_count = db.scalar(
            select(func.count()).select_from(PayCycle).where(
                PayCycle.user_id == user_id
            )
        )

        transaction_count = db.scalar(
            select(func.count()).select_from(Transaction).where(
                Transaction.pay_cycle_id == first_cycle_id
            )
        )

        ledger_count = db.scalar(
            select(func.count()).select_from(LedgerEntry).where(
                LedgerEntry.pay_cycle_id == first_cycle_id
            )
        )

        assert cycle_count == 1
        assert transaction_count == 0
        assert ledger_count == 2
