
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user
from app.database.connection import get_db
from app.database.models import (
    User,
    Destination,
    DestinationType,
    SplitRule,
    PayCycle,
    Transaction,
    LedgerEntry,
    PayCycleStatus,
    TransactionStatus,
    LedgerDirection,
)
from app.schemas.pay_cycle import PayCycleCreate, PayCycleResponse
from app.services.split_engine import calculate_split


router = APIRouter(prefix="/pay-cycles", tags=["Pay Cycles"])


def format_pay_cycle(cycle):
    transactions = list(cycle.transactions)
    allocated = sum(item.amount_kobo for item in transactions)

    return {
        "id": cycle.id,
        "gross_income_kobo": cycle.gross_income_kobo,
        "status": cycle.status,
        "rejection_reason": cycle.rejection_reason,
        "created_at": cycle.created_at,
        "executed_at": cycle.executed_at,
        "total_allocated_kobo": allocated,
        "remaining_kobo": cycle.gross_income_kobo - allocated,
        "transactions": transactions,
    }


def validate_destination_for_payout(destination: Destination):
    """
    Prevent bank transfers to destinations whose account details
    have not been verified by Monnify.
    """

    if destination.destination_type == DestinationType.BANK_TRANSFER:
        if not destination.account_verified:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Destination '{destination.name}' has not been "
                    "verified. Verify its bank account before payout."
                ),
            )

        if not destination.verified_account_name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Destination '{destination.name}' has no "
                    "verified account holder name."
                ),
            )


def validate_pay_cycle_ledger(db: Session, pay_cycle_id: int):
    """
    Ensure all ledger entries for a pay cycle are positive
    and total debits equal total credits.
    """

    db.flush()

    entries = db.scalars(
        select(LedgerEntry).where(
            LedgerEntry.pay_cycle_id == pay_cycle_id
        )
    ).all()

    if not entries:
        raise HTTPException(
            status_code=500,
            detail="Ledger validation failed: no ledger entries found.",
        )

    if any(entry.amount_kobo <= 0 for entry in entries):
        raise HTTPException(
            status_code=500,
            detail=(
                "Ledger validation failed: "
                "ledger amounts must be positive."
            ),
        )

    total_debits = sum(
        entry.amount_kobo
        for entry in entries
        if entry.direction == LedgerDirection.DEBIT
    )

    total_credits = sum(
        entry.amount_kobo
        for entry in entries
        if entry.direction == LedgerDirection.CREDIT
    )

    if total_debits != total_credits:
        raise HTTPException(
            status_code=500,
            detail={
                "message": (
                    "Ledger is unbalanced. "
                    "Pay cycle was not committed."
                ),
                "total_debits_kobo": total_debits,
                "total_credits_kobo": total_credits,
            },
        )

    return {
        "total_debits_kobo": total_debits,
        "total_credits_kobo": total_credits,
        "balanced": True,
    }


def get_existing_cycle(db, user_id, idempotency_key):
    return db.scalar(
        select(PayCycle).where(
            PayCycle.user_id == user_id,
            PayCycle.idempotency_key == idempotency_key,
        )
    )


def get_user_active_rules(db, user_id):
    rules = db.scalars(
        select(SplitRule)
        .where(
            SplitRule.user_id == user_id,
            SplitRule.is_active.is_(True),
        )
        .order_by(SplitRule.priority, SplitRule.id)
    ).all()

    for rule in rules:
        destination = db.scalar(
            select(Destination).where(
                Destination.id == rule.destination_id,
                Destination.user_id == user_id,
            )
        )

        if destination is None or not destination.is_active:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Active rule {rule.id} uses an unavailable "
                    "destination. Disable or update that rule first."
                ),
            )

    return rules


def get_rule_destinations(db, rules, user_id):
    """
    Load and validate the destinations associated with active rules.
    """

    destinations = {}

    for rule in rules:
        destination = db.scalar(
            select(Destination).where(
                Destination.id == rule.destination_id,
                Destination.user_id == user_id,
            )
        )

        if destination is None or not destination.is_active:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Destination for active rule {rule.id} "
                    "is unavailable."
                ),
            )

        destinations[destination.id] = destination

    return destinations


def validate_allocations_for_payout(db, rules, user_id):
    """
    Validate every destination before marking simulated allocations
    as successful.

    Real outgoing transfers must perform this validation again
    immediately before calling the payment provider.
    """

    destinations = get_rule_destinations(db, rules, user_id)

    for destination in destinations.values():
        validate_destination_for_payout(destination)


def process_confirmed_payment(
    db: Session,
    user: User,
    gross_income_kobo: int,
    payment_reference: str,
):
    """
    Process an incoming payment already verified by Monnify.

    The incoming payment is always recorded once verified.

    If the configured allocations exceed the received amount,
    the entire split is rejected. No beneficiary transactions
    are created, and the full amount remains in user_available.

    This function does not initiate real bank transfers.
    """

    if gross_income_kobo <= 0:
        raise HTTPException(
            status_code=422,
            detail="Payment amount must be greater than zero.",
        )

    if not payment_reference or len(payment_reference) > 100:
        raise HTTPException(
            status_code=422,
            detail="Invalid payment reference.",
        )

    existing = get_existing_cycle(
        db,
        user.id,
        payment_reference,
    )

    if existing:
        if existing.gross_income_kobo != gross_income_kobo:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Payment reference already exists "
                    "with a different amount."
                ),
            )

        return existing

    rules = get_user_active_rules(db, user.id)

    # Calculate without raising when allocations exceed income.
    # In that case, the result contains zero allocations.
    result = calculate_split(
        gross_income_kobo,
        rules,
        reject_if_insufficient=False,
    )

    split_rejected = not result["sufficient"]
    has_allocations = bool(result["allocations"])

    try:
        if split_rejected:
            cycle_status = PayCycleStatus.REJECTED
            rejection_reason = (
                "Insufficient income: configured allocations require "
                f"{result['required_total_kobo']} kobo, but only "
                f"{gross_income_kobo} kobo was received. "
                "No allocations were made."
            )

        elif has_allocations:
            cycle_status = PayCycleStatus.PROCESSING
            rejection_reason = None

        else:
            # No active rules, or all percentage allocations rounded
            # down to zero. No outgoing transfers are necessary.
            cycle_status = PayCycleStatus.COMPLETED
            rejection_reason = None

        cycle = PayCycle(
            user_id=user.id,
            gross_income_kobo=gross_income_kobo,
            idempotency_key=payment_reference,
            status=cycle_status,
            rejection_reason=rejection_reason,
            executed_at=(
                datetime.now(timezone.utc)
                if split_rejected or not has_allocations
                else None
            ),
        )

        db.add(cycle)
        db.flush()

        # Record the complete, provider-confirmed incoming payment.
        db.add_all([
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=None,
                account_code="external_salary_source",
                direction=LedgerDirection.DEBIT,
                amount_kobo=gross_income_kobo,
            ),
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=None,
                account_code="user_available",
                direction=LedgerDirection.CREDIT,
                amount_kobo=gross_income_kobo,
            ),
        ])

        # Create beneficiary transactions only when the entire
        # allocation can be satisfied.
        if not split_rejected:
            for allocation in result["allocations"]:
                transaction = Transaction(
                    pay_cycle_id=cycle.id,
                    destination_id=allocation["destination_id"],
                    amount_kobo=allocation["amount_kobo"],
                    status=TransactionStatus.PENDING,
                    idempotency_key=(
                        f"paycycle-{cycle.id}-rule-{allocation['rule_id']}"
                    ),
                    provider_reference=None,
                )

                db.add(transaction)
                db.flush()

                db.add_all([
                    LedgerEntry(
                        pay_cycle_id=cycle.id,
                        transaction_id=transaction.id,
                        account_code="user_available",
                        direction=LedgerDirection.DEBIT,
                        amount_kobo=allocation["amount_kobo"],
                    ),
                    LedgerEntry(
                        pay_cycle_id=cycle.id,
                        transaction_id=transaction.id,
                        account_code=(
                            f"destination:{allocation['destination_id']}"
                        ),
                        direction=LedgerDirection.CREDIT,
                        amount_kobo=allocation["amount_kobo"],
                    ),
                ])

        # For a rejected split, there are no allocation entries.
        # The incoming credit therefore remains entirely available.
        validate_pay_cycle_ledger(db, cycle.id)

        db.commit()
        db.refresh(cycle)

        return cycle

    except IntegrityError:
        db.rollback()

        existing = get_existing_cycle(
            db,
            user.id,
            payment_reference,
        )

        if existing:
            if existing.gross_income_kobo != gross_income_kobo:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Payment reference already exists "
                        "with a different amount."
                    ),
                )

            return existing

        raise HTTPException(
            status_code=409,
            detail="Could not record this incoming payment.",
        )

    except Exception:
        db.rollback()
        raise


@router.post(
    "/process",
    response_model=PayCycleResponse,
    status_code=status.HTTP_201_CREATED,
)
def process_salary(
    data: PayCycleCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Manual simulation endpoint. It does not prove real payment.
    existing = get_existing_cycle(
        db,
        current_user.id,
        data.idempotency_key,
    )

    if existing:
        if existing.gross_income_kobo != data.gross_income_kobo:
            raise HTTPException(
                status_code=409,
                detail=(
                    "This idempotency key was already used "
                    "with a different salary amount."
                ),
            )

        return format_pay_cycle(existing)

    rules = get_user_active_rules(db, current_user.id)

    # Do not simulate a successful payout to an unverified bank account.
    validate_allocations_for_payout(
        db,
        rules,
        current_user.id,
    )

    # Manual simulation retains strict insufficient-allocation behavior.
    result = calculate_split(
        data.gross_income_kobo,
        rules,
    )

    try:
        cycle = PayCycle(
            user_id=current_user.id,
            gross_income_kobo=data.gross_income_kobo,
            idempotency_key=data.idempotency_key,
            status=PayCycleStatus.PROCESSING,
        )

        db.add(cycle)
        db.flush()

        # Record simulated incoming salary.
        db.add_all([
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=None,
                account_code="external_salary_source",
                direction=LedgerDirection.DEBIT,
                amount_kobo=data.gross_income_kobo,
            ),
            LedgerEntry(
                pay_cycle_id=cycle.id,
                transaction_id=None,
                account_code="user_available",
                direction=LedgerDirection.CREDIT,
                amount_kobo=data.gross_income_kobo,
            ),
        ])

        # Create simulated successful allocations.
        for allocation in result["allocations"]:
            transaction = Transaction(
                pay_cycle_id=cycle.id,
                destination_id=allocation["destination_id"],
                amount_kobo=allocation["amount_kobo"],
                status=TransactionStatus.SUCCESSFUL,
                idempotency_key=(
                    f"paycycle-{cycle.id}-rule-{allocation['rule_id']}"
                ),
                provider_reference=f"SIM-{uuid4().hex[:20].upper()}",
            )

            db.add(transaction)
            db.flush()

            db.add_all([
                LedgerEntry(
                    pay_cycle_id=cycle.id,
                    transaction_id=transaction.id,
                    account_code="user_available",
                    direction=LedgerDirection.DEBIT,
                    amount_kobo=allocation["amount_kobo"],
                ),
                LedgerEntry(
                    pay_cycle_id=cycle.id,
                    transaction_id=transaction.id,
                    account_code=(
                        f"destination:{allocation['destination_id']}"
                    ),
                    direction=LedgerDirection.CREDIT,
                    amount_kobo=allocation["amount_kobo"],
                ),
            ])

        validate_pay_cycle_ledger(db, cycle.id)

        cycle.status = PayCycleStatus.COMPLETED
        cycle.executed_at = datetime.now(timezone.utc)

        db.commit()
        db.refresh(cycle)

        return format_pay_cycle(cycle)

    except IntegrityError:
        db.rollback()

        existing = get_existing_cycle(
            db,
            current_user.id,
            data.idempotency_key,
        )

        if existing:
            if existing.gross_income_kobo != data.gross_income_kobo:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "This idempotency key was already used "
                        "with a different salary amount."
                    ),
                )

            return format_pay_cycle(existing)

        raise HTTPException(
            status_code=409,
            detail=(
                "The salary request could not be created "
                "because of a database conflict."
            ),
        )

    except Exception:
        db.rollback()
        raise


@router.get("/", response_model=list[PayCycleResponse])
def list_pay_cycles(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    cycles = db.scalars(
        select(PayCycle)
        .where(PayCycle.user_id == current_user.id)
        .order_by(PayCycle.created_at.desc())
    ).all()

    return [format_pay_cycle(cycle) for cycle in cycles]
