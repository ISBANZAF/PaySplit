
import hashlib
import hmac
import json
from decimal import Decimal, InvalidOperation
from uuid import uuid4

import httpx

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    status,
)
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.core.security import (
    encrypt_account_number,
    decrypt_account_number,
)
from app.database.connection import get_db
from app.database.models import (
    User,
    VirtualAccount,
    PayCycle,
    Transaction,
    TransactionStatus,
)
from app.schemas.virtual_account import VirtualAccountCreateRequest
from app.services.monnify import (
    get_monnify_access_token,
    create_reserved_account,
    get_bank_transfer_status,
)
from app.routers.pay_cycles import process_confirmed_payment


router = APIRouter(
    prefix="/monnify",
    tags=["Monnify Payments"],
)


# ---------------------------------------------------------
# VIRTUAL ACCOUNT HELPERS
# ---------------------------------------------------------

def format_virtual_account(account: VirtualAccount):
    account_number = None

    if account.account_number:
        account_number = decrypt_account_number(
            account.account_number
        )

    return {
        "id": account.id,
        "account_reference": account.account_reference,
        "account_number": account_number,
        "account_name": account.account_name,
        "bank_name": account.bank_name,
        "bank_code": account.bank_code,
        "currency_code": account.currency_code,
        "status": account.status,
        "created_at": account.created_at,
    }


# ---------------------------------------------------------
# WEBHOOK SIGNATURE VERIFICATION
# ---------------------------------------------------------

def verify_monnify_signature(
    raw_body: bytes,
    signature: str | None,
) -> bool:
    secret = settings.monnify_secret_key

    if not secret or not signature:
        return False

    expected_signature = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha512,
    ).hexdigest()

    return hmac.compare_digest(
        expected_signature.lower(),
        signature.strip().lower(),
    )


def verify_webhook_request(
    request: Request,
    raw_body: bytes,
) -> None:
    """
    Verify the Monnify webhook signature.

    Unsigned sandbox requests are allowed for local testing.
    Production requests must always have a valid signature.
    """

    signature = request.headers.get("monnify-signature")

    is_sandbox = (
        "sandbox.monnify.com"
        in settings.monnify_base_url.lower()
    )

    if signature:
        if not verify_monnify_signature(raw_body, signature):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid Monnify webhook signature.",
            )

    elif not is_sandbox:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Monnify webhook signature.",
        )


# ---------------------------------------------------------
# INCOMING PAYMENT VERIFICATION
# ---------------------------------------------------------

async def verify_monnify_transaction(
    payment_reference: str,
) -> dict:
    """
    Verify an incoming payment directly with Monnify.
    Never rely only on the webhook payload.
    """

    token = await get_monnify_access_token()

    url = (
        f"{settings.monnify_base_url.rstrip('/')}"
        "/api/v2/merchant/transactions/query"
    )

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                url,
                params={
                    "paymentReference": payment_reference,
                },
                headers={
                    "Authorization": f"Bearer {token}",
                },
            )

        response.raise_for_status()

        data = response.json()

        if not data.get("requestSuccessful"):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Monnify could not verify the transaction.",
            )

        transaction = data.get("responseBody")

        if not isinstance(transaction, dict):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Monnify returned an invalid transaction response.",
            )

        return transaction

    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                "Monnify transaction verification failed. "
                f"Provider HTTP status: {exc.response.status_code}."
            ),
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not connect to Monnify to verify payment.",
        )

    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Monnify returned an invalid transaction response.",
        )


# ---------------------------------------------------------
# OUTGOING DISBURSEMENT HELPERS
# ---------------------------------------------------------

def extract_disbursement_data(result: dict) -> dict:
    """
    Normalize the response returned by the Monnify
    disbursement status service.
    """

    if not isinstance(result, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Monnify returned an invalid transfer response.",
        )

    response_body = result.get("responseBody")

    if isinstance(response_body, dict):
        return response_body

    return result


def extract_disbursement_status(result: dict) -> str | None:
    data = extract_disbursement_data(result)

    value = (
        data.get("status")
        or data.get("transactionStatus")
    )

    if value is None:
        return None

    return str(value).strip().upper()


def validate_disbursement_amount(
    amount,
    expected_amount_kobo: int,
) -> bool:
    """
    Monnify reports disbursement amounts in naira.
    Convert to integer kobo without using floats.
    """

    try:
        amount_naira = Decimal(str(amount))

        if (
            not amount_naira.is_finite()
            or amount_naira <= 0
            or amount_naira
            != amount_naira.quantize(Decimal("0.01"))
        ):
            return False

        actual_amount_kobo = int(
            amount_naira * Decimal("100")
        )

        return actual_amount_kobo == expected_amount_kobo

    except (InvalidOperation, TypeError, ValueError):
        return False


async def verify_monnify_disbursement(
    reference: str,
    expected_transaction_reference: str | None,
    expected_amount_kobo: int,
) -> dict:
    """
    Query Monnify directly before changing the local ledger.

    The webhook signature proves the notification's origin.
    The status query confirms the provider's current state.
    """

    try:
        result = await get_bank_transfer_status(
            reference=reference,
        )

        data = extract_disbursement_data(result)

        provider_status = extract_disbursement_status(result)

        if not provider_status:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Monnify did not return a transfer status.",
            )

        provider_reference = data.get("reference")

        if (
            provider_reference
            and provider_reference != reference
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Transfer reference does not match Monnify's record.",
            )

        provider_transaction_reference = data.get(
            "transactionReference"
        )

        if (
            expected_transaction_reference
            and provider_transaction_reference
            and provider_transaction_reference
            != expected_transaction_reference
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Monnify transaction reference does not "
                    "match the webhook."
                ),
            )

        provider_amount = data.get("amount")

        if provider_amount is not None:
            if not validate_disbursement_amount(
                provider_amount,
                expected_amount_kobo,
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Transfer amount does not match Monnify's record.",
                )

        return data

    except HTTPException:
        raise

    except Exception:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not verify the disbursement with Monnify.",
        )


# ---------------------------------------------------------
# MONNIFY AUTHENTICATION
# ---------------------------------------------------------

@router.get("/auth-check")
async def monnify_auth_check(
    current_user: User = Depends(get_current_user),
):
    token = await get_monnify_access_token()

    return {
        "message": "Monnify authentication successful.",
        "authenticated": True,
        "token_received": bool(token),
        "environment": (
            "sandbox"
            if "sandbox" in settings.monnify_base_url.lower()
            else "production"
        ),
    }


# ---------------------------------------------------------
# CREATE VIRTUAL ACCOUNT
# ---------------------------------------------------------

@router.post(
    "/virtual-account",
    status_code=status.HTTP_201_CREATED,
)
async def create_user_virtual_account(
    account_data: VirtualAccountCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Complete identity verification before "
                "creating a virtual account."
            ),
        )

    if not current_user.full_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Complete your profile with your full name first.",
        )

    existing_account = db.query(VirtualAccount).filter(
        VirtualAccount.user_id == current_user.id
    ).first()

    if existing_account:
        return {
            "message": "You already have a virtual account.",
            "account": format_virtual_account(existing_account),
        }

    account_reference = (
        f"PAYSPLIT-{uuid4().hex[:24].upper()}"
    )

    monnify_response = await create_reserved_account(
        account_reference=account_reference,
        customer_name=current_user.full_name,
        customer_email=current_user.email,
        bvn=account_data.bvn,
        nin=account_data.nin,
    )

    accounts = monnify_response.get("accounts", [])

    if accounts:
        bank_account = accounts[0]
    else:
        bank_account = monnify_response

    account_number = bank_account.get("accountNumber")

    if not account_number:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Monnify did not return a virtual account number.",
        )

    new_account = VirtualAccount(
        user_id=current_user.id,
        account_reference=account_reference,
        reservation_reference=monnify_response.get(
            "reservationReference"
        ),
        account_number=encrypt_account_number(
            str(account_number)
        ),
        account_name=bank_account.get(
            "accountName",
            current_user.full_name,
        ),
        bank_name=bank_account.get("bankName"),
        bank_code=bank_account.get("bankCode"),
        currency_code=monnify_response.get(
            "currencyCode",
            "NGN",
        ),
        status=str(
            monnify_response.get("status", "pending")
        ).lower(),
    )

    db.add(new_account)

    try:
        db.commit()
        db.refresh(new_account)

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Could not save the virtual account. "
                "Check whether an account already exists."
            ),
        )

    return {
        "message": "Virtual account created successfully.",
        "account": format_virtual_account(new_account),
    }


# ---------------------------------------------------------
# GET VIRTUAL ACCOUNT
# ---------------------------------------------------------

@router.get("/virtual-account")
def get_user_virtual_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    account = db.query(VirtualAccount).filter(
        VirtualAccount.user_id == current_user.id
    ).first()

    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="You do not have a virtual account yet.",
        )

    return {
        "account": format_virtual_account(account),
    }


# ---------------------------------------------------------
# INCOMING PAYMENT WEBHOOK
# ---------------------------------------------------------

@router.post("/webhook")
async def monnify_payment_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Public Monnify webhook for incoming payments.
    """

    raw_body = await request.body()

    verify_webhook_request(
        request,
        raw_body,
    )

    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook JSON payload.",
        )

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook payload.",
        )

    event_type = payload.get("eventType")
    event_data = payload.get("eventData", {})

    if event_type != "SUCCESSFUL_TRANSACTION":
        return {
            "message": "Webhook received.",
            "processed": False,
            "reason": "Unsupported event type.",
        }

    if not isinstance(event_data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid event data.",
        )

    if str(
        event_data.get("paymentStatus", "")
    ).upper() != "PAID":
        return {
            "message": "Payment is not marked as paid.",
            "processed": False,
        }

    webhook_currency = str(
        event_data.get("currencyCode")
        or event_data.get("currency")
        or ""
    ).upper()

    if webhook_currency != "NGN":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported payment currency.",
        )

    transaction_reference = event_data.get(
        "transactionReference"
    )

    payment_reference = event_data.get(
        "paymentReference"
    )

    product = event_data.get("product") or {}

    if not isinstance(product, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment product information.",
        )

    account_reference = product.get("reference")
    product_type = product.get("type")

    if not transaction_reference or not payment_reference:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing payment or transaction reference.",
        )

    if not account_reference:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing virtual account reference.",
        )

    if product_type and product_type != "RESERVED_ACCOUNT":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payment was not made to a reserved account.",
        )

    virtual_account = db.scalar(
        select(VirtualAccount).where(
            VirtualAccount.account_reference == account_reference
        )
    )

    if not virtual_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Virtual account was not found.",
        )

    user = db.get(User, virtual_account.user_id)

    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Virtual account owner is unavailable.",
        )

    verified_transaction = await verify_monnify_transaction(
        payment_reference
    )

    verified_status = str(
        verified_transaction.get("paymentStatus", "")
    ).upper()

    if verified_status != "PAID":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Monnify has not confirmed this payment as paid.",
        )

    verified_reference = verified_transaction.get(
        "transactionReference"
    )

    if verified_reference != transaction_reference:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Transaction reference does not match "
                "Monnify's record."
            ),
        )

    verified_payment_reference = verified_transaction.get(
        "paymentReference"
    )

    if (
        verified_payment_reference
        and verified_payment_reference != payment_reference
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payment reference does not match Monnify's record.",
        )

    verified_currency = str(
        verified_transaction.get("currencyCode")
        or verified_transaction.get("currency")
        or ""
    ).upper()

    if verified_currency != "NGN":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verified transaction is not in NGN.",
        )

    try:
        amount_naira = Decimal(
            str(verified_transaction.get("amountPaid"))
        )

        webhook_amount = Decimal(
            str(event_data.get("amountPaid"))
        )

        if (
            not amount_naira.is_finite()
            or amount_naira <= 0
            or amount_naira
            != amount_naira.quantize(Decimal("0.01"))
        ):
            raise ValueError

        if (
            not webhook_amount.is_finite()
            or webhook_amount != amount_naira
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Webhook amount does not match "
                    "the verified payment."
                ),
            )

        amount_kobo = int(amount_naira * 100)

    except (InvalidOperation, TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment amount.",
        )

    existing_cycle = db.scalar(
        select(PayCycle).where(
            PayCycle.user_id == user.id,
            PayCycle.idempotency_key == transaction_reference,
        )
    )

    if existing_cycle:
        if existing_cycle.gross_income_kobo != amount_kobo:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This payment reference already exists "
                    "with a different verified amount."
                ),
            )

        return {
            "message": "This payment has already been processed.",
            "processed": True,
            "duplicate": True,
            "pay_cycle_id": existing_cycle.id,
            "gross_income_kobo": existing_cycle.gross_income_kobo,
            "status": (
                existing_cycle.status.value
                if hasattr(existing_cycle.status, "value")
                else str(existing_cycle.status)
            ),
        }

    cycle = process_confirmed_payment(
        db=db,
        user=user,
        gross_income_kobo=amount_kobo,
        payment_reference=transaction_reference,
    )

    return {
        "message": "Monnify payment notification processed.",
        "processed": True,
        "duplicate": False,
        "pay_cycle_id": cycle.id,
        "gross_income_kobo": cycle.gross_income_kobo,
        "status": (
            cycle.status.value
            if hasattr(cycle.status, "value")
            else str(cycle.status)
        ),
    }


# ---------------------------------------------------------
# OUTGOING DISBURSEMENT WEBHOOK
# ---------------------------------------------------------

@router.post("/disbursement-webhook")
async def monnify_disbursement_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Public Monnify webhook for outgoing bank transfers.

    Supported:
        SUCCESSFUL_DISBURSEMENT
        FAILED_DISBURSEMENT
        REVERSED_DISBURSEMENT

    Every event is checked against Monnify's current
    disbursement status before local reconciliation.
    """

    raw_body = await request.body()

    # 1. Verify webhook authenticity.
    verify_webhook_request(
        request,
        raw_body,
    )

    # 2. Parse JSON.
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid disbursement webhook JSON.",
        )

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid disbursement webhook payload.",
        )

    event_type = payload.get("eventType")
    event_data = payload.get("eventData")

    if not isinstance(event_data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid disbursement event data.",
        )

    supported_events = {
        "SUCCESSFUL_DISBURSEMENT",
        "FAILED_DISBURSEMENT",
        "REVERSED_DISBURSEMENT",
    }

    if event_type not in supported_events:
        return {
            "message": "Disbursement webhook received.",
            "processed": False,
            "reason": "Unsupported event type.",
        }

    # 3. Validate event fields.
    reference = event_data.get("reference")
    provider_transaction_reference = event_data.get(
        "transactionReference"
    )

    if not reference or not provider_transaction_reference:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing disbursement reference.",
        )

    currency = str(
        event_data.get("currency")
        or event_data.get("currencyCode")
        or ""
    ).upper()

    if currency != "NGN":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported disbursement currency.",
        )

    # 4. Find the PaySplit transaction using our own reference.
    transaction = db.scalar(
        select(Transaction).where(
            Transaction.provider_reference == reference
        )
    )

    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="PaySplit transfer reference was not found.",
        )

    # 5. Validate webhook amount against stored amount.
    if not validate_disbursement_amount(
        event_data.get("amount"),
        transaction.amount_kobo,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Disbursement amount does not match "
                "the PaySplit transaction."
            ),
        )

    # 6. Verify the provider's current transaction state.
    verified_data = await verify_monnify_disbursement(
        reference=reference,
        expected_transaction_reference=(
            provider_transaction_reference
        ),
        expected_amount_kobo=transaction.amount_kobo,
    )

    verified_status = extract_disbursement_status(
        verified_data
    )

    expected_statuses = {
        "SUCCESSFUL_DISBURSEMENT": {
            "SUCCESS",
            "COMPLETED",
        },
        "FAILED_DISBURSEMENT": {
            "FAILED",
        },
        "REVERSED_DISBURSEMENT": {
            "REVERSED",
        },
    }

    if verified_status not in expected_statuses[event_type]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The webhook status does not match "
                "Monnify's verified transfer status."
            ),
        )

    # 7. Determine the requested local terminal state.
    target_status = {
        "SUCCESSFUL_DISBURSEMENT": TransactionStatus.SUCCESSFUL,
        "FAILED_DISBURSEMENT": TransactionStatus.FAILED,
        "REVERSED_DISBURSEMENT": TransactionStatus.REVERSED,
    }[event_type]

    # 8. Handle duplicate notifications.
    if transaction.status == target_status:
        return {
            "message": "This transfer has already been reconciled.",
            "processed": True,
            "duplicate": True,
            "transaction_id": transaction.id,
            "status": transaction.status.value,
        }

    # A reversal may arrive after SUCCESSFUL or before the
    # successful event has been processed locally.
    if target_status == TransactionStatus.REVERSED:
        allowed_previous_statuses = [
            TransactionStatus.PENDING,
            TransactionStatus.SUCCESSFUL,
        ]
    else:
        allowed_previous_statuses = [
            TransactionStatus.PENDING,
        ]

    if transaction.status not in allowed_previous_statuses:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The transaction is already in a conflicting "
                "terminal state and cannot be changed by this event."
            ),
        )

    # 9. Import existing lifecycle and ledger safeguards.
    # Local import avoids a module-level router cycle.
    from app.routers.transfers import (
        current_time,
        reconcile_pay_cycle_status,
        reverse_failed_allocation,
        reverse_successful_allocation,
    )

    provider_message = (
        verified_data.get("transactionDescription")
        or event_data.get("transactionDescription")
        or event_data.get("narration")
    )

    if provider_message:
        provider_message = str(provider_message)[:500]

    now = current_time()

    # 10. Atomically transition the transaction and update
    #     the corresponding ledger in the same DB transaction.
    try:
        if target_status == TransactionStatus.SUCCESSFUL:
            claim = db.execute(
                update(Transaction)
                .where(
                    Transaction.id == transaction.id,
                    Transaction.status == TransactionStatus.PENDING,
                )
                .values(
                    status=TransactionStatus.SUCCESSFUL,
                    settled_at=now,
                    provider_status=verified_status,
                    provider_message=provider_message,
                )
                .execution_options(synchronize_session=False)
            )

            if claim.rowcount != 1:
                db.rollback()
                db.refresh(transaction)

                return {
                    "message": "Transfer was already reconciled.",
                    "processed": True,
                    "duplicate": True,
                    "transaction_id": transaction.id,
                    "status": transaction.status.value,
                }

            transaction.status = TransactionStatus.SUCCESSFUL
            transaction.settled_at = now

        elif target_status == TransactionStatus.FAILED:
            claim = db.execute(
                update(Transaction)
                .where(
                    Transaction.id == transaction.id,
                    Transaction.status == TransactionStatus.PENDING,
                )
                .values(
                    status=TransactionStatus.FAILED,
                    failed_at=now,
                    provider_status=verified_status,
                    provider_message=provider_message,
                )
                .execution_options(synchronize_session=False)
            )

            if claim.rowcount != 1:
                db.rollback()
                db.refresh(transaction)

                return {
                    "message": "Transfer was already reconciled.",
                    "processed": True,
                    "duplicate": True,
                    "transaction_id": transaction.id,
                    "status": transaction.status.value,
                }

            transaction.status = TransactionStatus.FAILED
            transaction.failed_at = now

            reverse_failed_allocation(
                db,
                transaction,
            )

        elif target_status == TransactionStatus.REVERSED:
            claim = db.execute(
                update(Transaction)
                .where(
                    Transaction.id == transaction.id,
                    Transaction.status.in_(
                        [
                            TransactionStatus.PENDING,
                            TransactionStatus.SUCCESSFUL,
                        ]
                    ),
                )
                .values(
                    status=TransactionStatus.REVERSED,
                    reversed_at=now,
                    provider_status=verified_status,
                    provider_message=provider_message,
                )
                .execution_options(synchronize_session=False)
            )

            if claim.rowcount != 1:
                db.rollback()
                db.refresh(transaction)

                return {
                    "message": "Transfer was already reconciled.",
                    "processed": True,
                    "duplicate": True,
                    "transaction_id": transaction.id,
                    "status": transaction.status.value,
                }

            transaction.status = TransactionStatus.REVERSED
            transaction.reversed_at = now

            # Restore the original allocation to user_available.
            # This helper validates that the original allocation
            # exists and has not already been reversed.
            reverse_successful_allocation(
                db,
                transaction,
            )

        transaction.provider_status = verified_status
        transaction.provider_message = provider_message

        # 11. Reconcile the parent PayCycle.
        reconcile_pay_cycle_status(
            db,
            transaction.pay_cycle_id,
        )

        # 12. Commit status, ledger and cycle changes together.
        db.commit()
        db.refresh(transaction)

    except HTTPException:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not save disbursement reconciliation.",
        )

    return {
        "message": "Monnify disbursement webhook processed.",
        "processed": True,
        "duplicate": False,
        "transaction_id": transaction.id,
        "status": transaction.status.value,
        "provider_status": transaction.provider_status,
        "reversed_at": transaction.reversed_at,
    }
