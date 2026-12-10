
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.core.security import decrypt_account_number
from app.database.connection import get_db
from app.database.models import (
    User,
    Transaction,
    TransactionStatus,
    PayCycle,
    PayCycleStatus,
    Destination,
    DestinationType,
    LedgerEntry,
    LedgerDirection,
)
from app.services.monnify import (
    initiate_bank_transfer,
    authorize_bank_transfer,
    resend_bank_transfer_otp,
    get_bank_transfer_status,
)


router = APIRouter(
    prefix="/transfers",
    tags=["Transfers"],
)


# ---------------------------------------------------------
# REQUEST SCHEMAS
# ---------------------------------------------------------

class TransferAuthorizationRequest(BaseModel):
    authorization_code: str = Field(
        min_length=4,
        max_length=20,
    )


# ---------------------------------------------------------
# HELPERS
# ---------------------------------------------------------

def current_time():
    return datetime.now(timezone.utc)


def get_transaction_for_user(
    db: Session,
    transaction_id: int,
    user_id: int,
) -> Transaction:

    statement = (
        select(Transaction)
        .join(PayCycle, Transaction.pay_cycle_id == PayCycle.id)
        .where(
            Transaction.id == transaction_id,
            PayCycle.user_id == user_id,
        )
    )

    transaction = db.scalar(statement)

    if transaction is None:
        raise HTTPException(
            status_code=404,
            detail="Transaction not found.",
        )

    return transaction


def get_verified_bank_destination(
    db: Session,
    transaction: Transaction,
    user_id: int,
) -> Destination:

    destination = db.get(
        Destination,
        transaction.destination_id,
    )

    if destination is None or not destination.is_active:
        raise HTTPException(
            status_code=400,
            detail="The transaction destination is unavailable.",
        )

    if destination.user_id != user_id:
        raise HTTPException(
            status_code=403,
            detail="This destination does not belong to the transaction owner.",
        )

    if destination.destination_type != DestinationType.BANK_TRANSFER:
        raise HTTPException(
            status_code=400,
            detail="This destination does not support bank transfers.",
        )

    if not destination.account_verified:
        raise HTTPException(
            status_code=400,
            detail="The beneficiary bank account has not been verified.",
        )

    if not destination.verified_account_name:
        raise HTTPException(
            status_code=400,
            detail="The beneficiary's verified account name is missing.",
        )

    if not all([
        destination.account_number,
        destination.bank_code,
    ]):
        raise HTTPException(
            status_code=400,
            detail="The beneficiary bank details are incomplete.",
        )

    return destination


def format_transfer(transaction: Transaction) -> dict:
    return {
        "transaction_id": transaction.id,
        "destination_id": transaction.destination_id,
        "amount_kobo": transaction.amount_kobo,
        "status": transaction.status.value,
        "provider_reference": transaction.provider_reference,
        "provider_status": transaction.provider_status,
        "provider_message": transaction.provider_message,
        "initiated_at": transaction.initiated_at,
        "settled_at": transaction.settled_at,
        "failed_at": transaction.failed_at,
        "reversed_at": transaction.reversed_at,
    }


def extract_provider_status(result: dict) -> str | None:
    value = (
        result.get("status")
        or result.get("transactionStatus")
        or result.get("paymentStatus")
    )

    if value is None:
        return None

    return str(value).strip().upper()


def extract_provider_message(result: dict) -> str | None:
    value = (
        result.get("message")
        or result.get("responseMessage")
        or result.get("narration")
    )

    if value is None:
        return None

    return str(value)[:500]


def update_provider_details(
    transaction: Transaction,
    result: dict,
) -> None:

    provider_status = extract_provider_status(result)
    provider_message = extract_provider_message(result)

    if provider_status:
        transaction.provider_status = provider_status

    if provider_message:
        transaction.provider_message = provider_message


# ---------------------------------------------------------
# PAY CYCLE LIFECYCLE RECONCILIATION
# ---------------------------------------------------------

def reconcile_pay_cycle_status(
    db: Session,
    pay_cycle_id: int,
) -> None:
    """
    Recalculate the parent PayCycle after a confirmed
    outgoing transfer status transition.

    Rules:
        Any pending transaction:
            PROCESSING

        All transactions terminal, at least one failed
        or reversed:
            FAILED

        All transactions successful:
            COMPLETED

    executed_at is only populated when every transaction
    has reached a terminal state.
    """

    db.flush()

    pay_cycle = db.scalar(
        select(PayCycle)
        .where(PayCycle.id == pay_cycle_id)
        .with_for_update()
    )

    if pay_cycle is None:
        raise HTTPException(
            status_code=409,
            detail="The parent pay cycle could not be found.",
        )

    transaction_statuses = db.scalars(
        select(Transaction.status).where(
            Transaction.pay_cycle_id == pay_cycle_id
        )
    ).all()

    if not transaction_statuses:
        return

    has_pending = any(
        status == TransactionStatus.PENDING
        for status in transaction_statuses
    )

    has_failed = any(
        status in {
            TransactionStatus.FAILED,
            TransactionStatus.REVERSED,
        }
        for status in transaction_statuses
    )

    if has_pending:
        pay_cycle.status = PayCycleStatus.PROCESSING
        pay_cycle.executed_at = None

    elif has_failed:
        pay_cycle.status = PayCycleStatus.FAILED
        pay_cycle.executed_at = current_time()

    else:
        pay_cycle.status = PayCycleStatus.COMPLETED
        pay_cycle.executed_at = current_time()


# ---------------------------------------------------------
# ALLOCATION LEDGER VALIDATION
# ---------------------------------------------------------

def get_original_allocation_entries(
    db: Session,
    transaction: Transaction,
) -> list[LedgerEntry]:
    """
    Retrieve and validate the two original allocation entries.

    Expected:
        DEBIT  user_available
        CREDIT destination:{destination_id}

    Reversal entries are added only after this validation.
    """

    entries = db.scalars(
        select(LedgerEntry).where(
            LedgerEntry.transaction_id == transaction.id
        )
    ).all()

    if len(entries) != 2:
        raise HTTPException(
            status_code=409,
            detail=(
                "The transaction ledger is not in the expected "
                "state. Automatic reversal was stopped."
            ),
        )

    debit_entries = [
        entry for entry in entries
        if entry.direction == LedgerDirection.DEBIT
    ]

    credit_entries = [
        entry for entry in entries
        if entry.direction == LedgerDirection.CREDIT
    ]

    if len(debit_entries) != 1 or len(credit_entries) != 1:
        raise HTTPException(
            status_code=409,
            detail=(
                "The transaction ledger does not contain one "
                "debit and one credit. Automatic reversal was stopped."
            ),
        )

    debit_entry = debit_entries[0]
    credit_entry = credit_entries[0]

    if (
        debit_entry.account_code != "user_available"
        or credit_entry.account_code
        != f"destination:{transaction.destination_id}"
        or debit_entry.amount_kobo != transaction.amount_kobo
        or credit_entry.amount_kobo != transaction.amount_kobo
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "The transaction ledger does not match the "
                "expected allocation. Automatic reversal was stopped."
            ),
        )

    return entries


# ---------------------------------------------------------
# FAILED ALLOCATION REVERSAL
# ---------------------------------------------------------

def reverse_failed_allocation(
    db: Session,
    transaction: Transaction,
) -> None:
    """
    Reverse the original allocation after Monnify confirms failure.

    Original allocation:
        DEBIT  user_available
        CREDIT destination:{id}

    Reversal:
        CREDIT user_available
        DEBIT  destination:{id}

    This must run in the same database transaction as the
    PENDING -> FAILED status update.
    """

    entries = get_original_allocation_entries(
        db,
        transaction,
    )

    for entry in entries:
        opposite_direction = (
            LedgerDirection.CREDIT
            if entry.direction == LedgerDirection.DEBIT
            else LedgerDirection.DEBIT
        )

        db.add(
            LedgerEntry(
                pay_cycle_id=transaction.pay_cycle_id,
                transaction_id=transaction.id,
                account_code=entry.account_code,
                direction=opposite_direction,
                amount_kobo=entry.amount_kobo,
            )
        )


# ---------------------------------------------------------
# SUCCESSFUL ALLOCATION REVERSAL
# ---------------------------------------------------------

def reverse_successful_allocation(
    db: Session,
    transaction: Transaction,
) -> None:
    """
    Reverse an allocation after Monnify confirms that a
    previously successful transfer has been reversed.

    This restores the allocated amount to user_available.

    The original allocation must still consist of exactly
    two entries. This prevents a duplicate reversal from
    creating additional ledger entries.
    """

    entries = get_original_allocation_entries(
        db,
        transaction,
    )

    for entry in entries:
        opposite_direction = (
            LedgerDirection.CREDIT
            if entry.direction == LedgerDirection.DEBIT
            else LedgerDirection.DEBIT
        )

        db.add(
            LedgerEntry(
                pay_cycle_id=transaction.pay_cycle_id,
                transaction_id=transaction.id,
                account_code=entry.account_code,
                direction=opposite_direction,
                amount_kobo=entry.amount_kobo,
            )
        )


# ---------------------------------------------------------
# ATOMIC TRANSFER CLAIM
# ---------------------------------------------------------

def claim_transfer_for_initiation(
    db: Session,
    transaction: Transaction,
) -> str:
    """
    Atomically claim a transaction before submitting it to Monnify.

    Only one request can claim a pending transaction that has
    no provider reference and no initiation timestamp.
    """

    reference = f"PAYSPLIT-TX-{transaction.id}"
    initiated_at = current_time()

    statement = (
        update(Transaction)
        .where(
            Transaction.id == transaction.id,
            Transaction.status == TransactionStatus.PENDING,
            Transaction.provider_reference.is_(None),
            Transaction.initiated_at.is_(None),
        )
        .values(
            provider_reference=reference,
            initiated_at=initiated_at,
        )
        .execution_options(synchronize_session=False)
    )

    result = db.execute(statement)

    if result.rowcount != 1:
        db.rollback()

        raise HTTPException(
            status_code=409,
            detail=(
                "This transfer has already been claimed or submitted. "
                "Check its status instead of initiating it again."
            ),
        )

    db.commit()
    db.refresh(transaction)

    return reference


# ---------------------------------------------------------
# INITIATE TRANSFER
# ---------------------------------------------------------

@router.post("/{transaction_id}/initiate")
async def initiate_transfer(
    transaction_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    if not current_user.is_verified:
        raise HTTPException(
            status_code=403,
            detail="Identity verification is required before transfers.",
        )

    transaction = get_transaction_for_user(
        db,
        transaction_id,
        current_user.id,
    )

    if transaction.status != TransactionStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail="Only pending transactions can be initiated.",
        )

    if transaction.provider_reference or transaction.initiated_at:
        raise HTTPException(
            status_code=409,
            detail=(
                "This transfer has already been submitted or may have "
                "been submitted. Check its status instead of initiating "
                "it again."
            ),
        )

    destination = get_verified_bank_destination(
        db,
        transaction,
        current_user.id,
    )

    if not settings.monnify_source_account_number:
        raise HTTPException(
            status_code=503,
            detail="The Monnify funding account is not configured.",
        )

    try:
        account_number = decrypt_account_number(
            destination.account_number
        )
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Could not securely retrieve the beneficiary account.",
        )

    try:
        reference = claim_transfer_for_initiation(
            db,
            transaction,
        )
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Could not safely claim this transfer for initiation.",
        )

    try:
        result = await initiate_bank_transfer(
            amount_kobo=transaction.amount_kobo,
            reference=reference,
            narration=f"PaySplit transfer {transaction.id}",
            destination_bank_code=destination.bank_code,
            destination_account_number=account_number,
            destination_account_name=destination.verified_account_name,
            source_account_number=settings.monnify_source_account_number,
        )

        update_provider_details(transaction, result)

        db.commit()
        db.refresh(transaction)

        return {
            "message": (
                "Transfer submitted to Monnify. "
                "Check the transfer status for the next step."
            ),
            **format_transfer(transaction),
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=502,
            detail=(
                "The transfer result could not be confirmed. "
                "Check its status using the saved provider reference."
            ),
        )


# ---------------------------------------------------------
# AUTHORIZE TRANSFER WITH OTP
# ---------------------------------------------------------

@router.post("/{transaction_id}/authorize")
async def authorize_transfer(
    transaction_id: int,
    payload: TransferAuthorizationRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    transaction = get_transaction_for_user(
        db,
        transaction_id,
        current_user.id,
    )

    if transaction.status != TransactionStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail="This transaction is no longer pending.",
        )

    if not transaction.provider_reference or not transaction.initiated_at:
        raise HTTPException(
            status_code=409,
            detail="This transfer has not been initiated.",
        )

    if transaction.provider_status != "PENDING_AUTHORIZATION":
        raise HTTPException(
            status_code=409,
            detail="This transfer is not awaiting OTP authorization.",
        )

    try:
        result = await authorize_bank_transfer(
            reference=transaction.provider_reference,
            authorization_code=payload.authorization_code,
        )

        update_provider_details(transaction, result)

        db.commit()
        db.refresh(transaction)

        return {
            "message": (
                "Authorization request submitted. "
                "The transfer is not considered successful until "
                "Monnify confirms settlement."
            ),
            **format_transfer(transaction),
        }

    except HTTPException:
        db.rollback()
        raise


# ---------------------------------------------------------
# RESEND OTP
# ---------------------------------------------------------

@router.post("/{transaction_id}/resend-otp")
async def resend_transfer_otp(
    transaction_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    transaction = get_transaction_for_user(
        db,
        transaction_id,
        current_user.id,
    )

    if transaction.status != TransactionStatus.PENDING:
        raise HTTPException(
            status_code=409,
            detail="This transaction is no longer pending.",
        )

    if not transaction.provider_reference:
        raise HTTPException(
            status_code=409,
            detail="This transfer has not been initiated.",
        )

    if transaction.provider_status != "PENDING_AUTHORIZATION":
        raise HTTPException(
            status_code=409,
            detail="This transfer is not awaiting OTP authorization.",
        )

    try:
        result = await resend_bank_transfer_otp(
            reference=transaction.provider_reference,
        )

        update_provider_details(transaction, result)

        db.commit()
        db.refresh(transaction)

        return {
            "message": "OTP resend request submitted to Monnify.",
            **format_transfer(transaction),
        }

    except HTTPException:
        db.rollback()
        raise


# ---------------------------------------------------------
# CHECK AND RECONCILE TRANSFER STATUS
# ---------------------------------------------------------

@router.get("/{transaction_id}/status")
async def check_transfer_status(
    transaction_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):

    transaction = get_transaction_for_user(
        db,
        transaction_id,
        current_user.id,
    )

    # Already reconciled states.
    if transaction.status == TransactionStatus.SUCCESSFUL:
        return {
            "message": "Transfer has been confirmed successful.",
            **format_transfer(transaction),
        }

    if transaction.status == TransactionStatus.FAILED:
        return {
            "message": "Transfer has been confirmed failed.",
            **format_transfer(transaction),
        }

    if transaction.status == TransactionStatus.REVERSED:
        return {
            "message": "Transfer reversal has been confirmed.",
            **format_transfer(transaction),
        }

    if not transaction.provider_reference:
        raise HTTPException(
            status_code=409,
            detail="This transaction has not been submitted to Monnify.",
        )

    try:
        result = await get_bank_transfer_status(
            reference=transaction.provider_reference,
        )

        provider_status = extract_provider_status(result)

        successful_statuses = {
            "SUCCESS",
            "SUCCESSFUL",
            "COMPLETED",
        }

        failed_statuses = {
            "FAILED",
            "FAILURE",
            "REJECTED",
            "CANCELLED",
            "CANCELED",
            "EXPIRED",
        }

        update_provider_details(transaction, result)

        # -------------------------------------------------
        # ATOMIC SUCCESS TRANSITION
        # -------------------------------------------------

        if provider_status in successful_statuses:
            settled_at = current_time()

            claim = db.execute(
                update(Transaction)
                .where(
                    Transaction.id == transaction.id,
                    Transaction.status == TransactionStatus.PENDING,
                )
                .values(
                    status=TransactionStatus.SUCCESSFUL,
                    settled_at=settled_at,
                    provider_status=provider_status,
                )
                .execution_options(synchronize_session=False)
            )

            if claim.rowcount != 1:
                db.rollback()
                db.refresh(transaction)

                return {
                    "message": "Transfer was already reconciled.",
                    **format_transfer(transaction),
                }

            transaction.status = TransactionStatus.SUCCESSFUL
            transaction.settled_at = settled_at
            transaction.provider_status = provider_status

            reconcile_pay_cycle_status(
                db,
                transaction.pay_cycle_id,
            )

        # -------------------------------------------------
        # ATOMIC FAILURE TRANSITION AND LEDGER REVERSAL
        # -------------------------------------------------

        elif provider_status in failed_statuses:
            failed_at = current_time()

            claim = db.execute(
                update(Transaction)
                .where(
                    Transaction.id == transaction.id,
                    Transaction.status == TransactionStatus.PENDING,
                )
                .values(
                    status=TransactionStatus.FAILED,
                    failed_at=failed_at,
                    provider_status=provider_status,
                )
                .execution_options(synchronize_session=False)
            )

            if claim.rowcount != 1:
                db.rollback()
                db.refresh(transaction)

                return {
                    "message": "Transfer was already reconciled.",
                    **format_transfer(transaction),
                }

            transaction.status = TransactionStatus.FAILED
            transaction.failed_at = failed_at
            transaction.provider_status = provider_status

            reverse_failed_allocation(
                db,
                transaction,
            )

            reconcile_pay_cycle_status(
                db,
                transaction.pay_cycle_id,
            )

        # -------------------------------------------------
        # ATOMIC REVERSAL TRANSITION AND LEDGER REVERSAL
        # -------------------------------------------------

        elif provider_status == "REVERSED":
            reversed_at = current_time()

            # A reversal may arrive before the successful
            # notification was processed. PENDING is allowed
            # because the allocation was already booked in
            # the ledger when the pay cycle was created.
            claim = db.execute(
                update(Transaction)
                .where(
                    Transaction.id == transaction.id,
                    Transaction.status.in_([
                        TransactionStatus.PENDING,
                        TransactionStatus.SUCCESSFUL,
                    ]),
                )
                .values(
                    status=TransactionStatus.REVERSED,
                    reversed_at=reversed_at,
                    provider_status=provider_status,
                )
                .execution_options(synchronize_session=False)
            )

            if claim.rowcount != 1:
                db.rollback()
                db.refresh(transaction)

                return {
                    "message": "Transfer was already reconciled.",
                    **format_transfer(transaction),
                }

            transaction.status = TransactionStatus.REVERSED
            transaction.reversed_at = reversed_at
            transaction.provider_status = provider_status

            reverse_successful_allocation(
                db,
                transaction,
            )

            reconcile_pay_cycle_status(
                db,
                transaction.pay_cycle_id,
            )

        # Unknown and processing statuses remain pending.
        # Provider details are still saved for reconciliation.

        db.commit()
        db.refresh(transaction)

        return {
            "message": "Transfer status retrieved from Monnify.",
            **format_transfer(transaction),
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=502,
            detail="Could not reconcile the transfer status.",
        )
