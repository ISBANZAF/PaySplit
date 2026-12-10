
import asyncio
import logging

from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import settings
from app.database.connection import SessionLocal
from app.database.models import (
    Destination,
    DestinationType,
    PayCycle,
    Transaction,
    TransactionStatus,
    User,
)
from app.routers.transfers import (
    check_transfer_status,
    initiate_transfer,
)


logger = logging.getLogger(__name__)


async def run_transfer_worker_once() -> dict:
    """
    Process a batch of pending transfers.

    - Transactions without provider references are submitted once.
    - Transactions with provider references are reconciled with Monnify.
    - Transactions are never blindly resubmitted after a timeout.
    """
    with SessionLocal() as db:
        transaction_ids = db.scalars(
            select(Transaction.id)
            .where(Transaction.status == TransactionStatus.PENDING)
            .order_by(Transaction.created_at.asc())
            .limit(settings.transfer_worker_batch_size)
        ).all()

    results = {
        "checked": 0,
        "submitted": 0,
        "reconciled": 0,
        "skipped": 0,
        "errors": 0,
    }

    for transaction_id in transaction_ids:
        with SessionLocal() as db:
            try:
                transaction = db.get(Transaction, transaction_id)

                if (
                    transaction is None
                    or transaction.status != TransactionStatus.PENDING
                ):
                    results["skipped"] += 1
                    continue

                cycle = db.get(PayCycle, transaction.pay_cycle_id)

                if cycle is None:
                    results["skipped"] += 1
                    continue

                user = db.get(User, cycle.user_id)

                if user is None:
                    results["skipped"] += 1
                    continue

                results["checked"] += 1

                # A reference means the provider submission may already
                # have happened. Reconcile it; never submit it again.
                if transaction.provider_reference:
                    await check_transfer_status(
                        transaction_id=transaction_id,
                        db=db,
                        current_user=user,
                    )

                    results["reconciled"] += 1
                    continue

                # Do not initiate transfers for users who have not
                # completed identity verification.
                if not user.is_active or not user.is_verified:
                    results["skipped"] += 1
                    continue

                if not settings.monnify_source_account_number:
                    results["skipped"] += 1
                    continue

                destination = db.get(
                    Destination,
                    transaction.destination_id,
                )

                if (
                    destination is None
                    or destination.user_id != user.id
                    or not destination.is_active
                    or destination.destination_type
                    != DestinationType.BANK_TRANSFER
                    or not destination.account_verified
                    or not destination.verified_account_name
                    or not destination.account_number
                    or not destination.bank_code
                ):
                    results["skipped"] += 1
                    continue

                await initiate_transfer(
                    transaction_id=transaction_id,
                    db=db,
                    current_user=user,
                )

                results["submitted"] += 1

            except HTTPException as exc:
                # A provider timeout or rejection must not cause a blind
                # retry. The saved provider reference is reconciled later.
                logger.warning(
                    "Transfer %s was not processed: %s",
                    transaction_id,
                    exc.detail,
                )
                results["errors"] += 1

            except Exception:
                logger.exception(
                    "Unexpected error processing transfer %s",
                    transaction_id,
                )
                results["errors"] += 1

    return results


async def transfer_worker() -> None:
    """
    Run the transfer worker continuously.

    The first run happens after the configured interval, not immediately
    when the API starts.
    """
    interval = max(
        10,
        settings.transfer_worker_interval_seconds,
    )

    logger.info(
        "PaySplit transfer worker started. Interval: %s seconds",
        interval,
    )

    while True:
        await asyncio.sleep(interval)

        try:
            results = await run_transfer_worker_once()
            logger.info("Transfer worker results: %s", results)

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception("Transfer worker cycle failed")
