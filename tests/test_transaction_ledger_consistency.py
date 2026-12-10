
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select, func
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.database.models import (
    User,
    PayCycle,
    Transaction,
    LedgerEntry,
    LedgerDirection,
    TransactionStatus,
    RuleType,
)
from app.routers import pay_cycles


@pytest.fixture
def db_session():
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
    db = TestingSessionLocal()

    user = User(
        email="transaction-test@example.com",
        full_name="Transaction Test User",
        hashed_password="test-password-hash",
        is_active=True,
        is_verified=True,
    )

    db.add(user)
    db.commit()
    db.refresh(user)

    yield db, user

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def mock_active_rules(monkeypatch):
    rule = SimpleNamespace(
        id=1,
        destination_id=1,
        rule_type=RuleType.FIXED,
        fixed_amount_kobo=30000,
        percentage_basis_points=None,
        priority=1,
        is_active=True,
    )

    monkeypatch.setattr(
        pay_cycles,
        "get_user_active_rules",
        lambda db, user_id: [rule],
    )


def test_transaction_has_matching_ledger_entries(
    db_session,
    monkeypatch,
):
    db, user = db_session
    mock_active_rules(monkeypatch)

    cycle = pay_cycles.process_confirmed_payment(
        db=db,
        user=user,
        gross_income_kobo=100000,
        payment_reference="PAYMENT-REF-001",
    )

    transaction = db.scalar(
        select(Transaction).where(
            Transaction.pay_cycle_id == cycle.id
        )
    )

    assert transaction is not None
    assert transaction.amount_kobo == 30000
    assert transaction.status == TransactionStatus.PENDING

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
    assert credit.account_code == "destination:1"

    assert debit.amount_kobo == transaction.amount_kobo
    assert credit.amount_kobo == transaction.amount_kobo


def test_duplicate_payment_does_not_create_extra_records(
    db_session,
    monkeypatch,
):
    db, user = db_session
    mock_active_rules(monkeypatch)

    first_cycle = pay_cycles.process_confirmed_payment(
        db=db,
        user=user,
        gross_income_kobo=100000,
        payment_reference="PAYMENT-REF-002",
    )

    second_cycle = pay_cycles.process_confirmed_payment(
        db=db,
        user=user,
        gross_income_kobo=100000,
        payment_reference="PAYMENT-REF-002",
    )

    assert first_cycle.id == second_cycle.id

    transaction_count = db.scalar(
        select(func.count()).select_from(Transaction)
    )

    ledger_count = db.scalar(
        select(func.count()).select_from(LedgerEntry)
    )

    cycle_count = db.scalar(
        select(func.count()).select_from(PayCycle)
    )

    assert cycle_count == 1
    assert transaction_count == 1
    assert ledger_count == 4


def test_duplicate_payment_with_different_amount_is_rejected(
    db_session,
    monkeypatch,
):
    db, user = db_session
    mock_active_rules(monkeypatch)

    pay_cycles.process_confirmed_payment(
        db=db,
        user=user,
        gross_income_kobo=100000,
        payment_reference="PAYMENT-REF-003",
    )

    with pytest.raises(HTTPException) as error:
        pay_cycles.process_confirmed_payment(
            db=db,
            user=user,
            gross_income_kobo=120000,
            payment_reference="PAYMENT-REF-003",
        )

    assert error.value.status_code == 409

    cycle_count = db.scalar(
        select(func.count()).select_from(PayCycle)
    )

    transaction_count = db.scalar(
        select(func.count()).select_from(Transaction)
    )

    assert cycle_count == 1
    assert transaction_count == 1
