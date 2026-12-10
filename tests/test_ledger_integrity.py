
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.database.models import (
    User,
    PayCycle,
    LedgerEntry,
    LedgerDirection,
    PayCycleStatus,
    RuleType,
)
from app.routers.pay_cycles import validate_pay_cycle_ledger
from app.services.split_engine import calculate_split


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
        email="ledger-test@example.com",
        full_name="Ledger Test User",
        hashed_password="test-password-hash",
        is_active=True,
        is_verified=True,
    )

    db.add(user)
    db.flush()

    cycle = PayCycle(
        user_id=user.id,
        gross_income_kobo=100000,
        idempotency_key="ledger-test-001",
        status=PayCycleStatus.PROCESSING,
    )

    db.add(cycle)
    db.commit()

    yield db, cycle.id

    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def add_entry(db, cycle_id, account, direction, amount):
    db.add(
        LedgerEntry(
            pay_cycle_id=cycle_id,
            account_code=account,
            direction=direction,
            amount_kobo=amount,
        )
    )
    db.flush()


def test_balanced_ledger_is_accepted(db_session):
    db, cycle_id = db_session

    add_entry(
        db,
        cycle_id,
        "external_salary_source",
        LedgerDirection.DEBIT,
        100000,
    )

    add_entry(
        db,
        cycle_id,
        "user_available",
        LedgerDirection.CREDIT,
        100000,
    )

    result = validate_pay_cycle_ledger(db, cycle_id)

    assert result["balanced"] is True

    total_debits = db.scalar(
        select(func.sum(LedgerEntry.amount_kobo)).where(
            LedgerEntry.pay_cycle_id == cycle_id,
            LedgerEntry.direction == LedgerDirection.DEBIT,
        )
    )

    total_credits = db.scalar(
        select(func.sum(LedgerEntry.amount_kobo)).where(
            LedgerEntry.pay_cycle_id == cycle_id,
            LedgerEntry.direction == LedgerDirection.CREDIT,
        )
    )

    assert total_debits == 100000
    assert total_credits == 100000
    assert total_debits == total_credits


def test_unbalanced_ledger_is_rejected(db_session):
    db, cycle_id = db_session

    add_entry(
        db,
        cycle_id,
        "external_salary_source",
        LedgerDirection.DEBIT,
        100000,
    )

    add_entry(
        db,
        cycle_id,
        "user_available",
        LedgerDirection.CREDIT,
        90000,
    )

    with pytest.raises(HTTPException) as error:
        validate_pay_cycle_ledger(db, cycle_id)

    assert error.value.status_code == 500


def test_zero_amount_ledger_entry_is_rejected(db_session):
    db, cycle_id = db_session

    add_entry(
        db,
        cycle_id,
        "external_salary_source",
        LedgerDirection.DEBIT,
        0,
    )

    add_entry(
        db,
        cycle_id,
        "user_available",
        LedgerDirection.CREDIT,
        0,
    )

    with pytest.raises(HTTPException) as error:
        validate_pay_cycle_ledger(db, cycle_id)

    assert error.value.status_code == 500


def test_allocations_cannot_exceed_salary():
    rules = [
        SimpleNamespace(
            id=1,
            destination_id=1,
            rule_type=RuleType.FIXED,
            fixed_amount_kobo=120000,
            percentage_basis_points=None,
            priority=1,
            is_active=True,
        )
    ]

    with pytest.raises(HTTPException) as error:
        calculate_split(
            gross_income_kobo=100000,
            rules=rules,
        )

    assert error.value.status_code == 422
