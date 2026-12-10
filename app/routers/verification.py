
import json
import logging
from datetime import datetime, timezone

import didit
import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import (
    Table,
    Column,
    String,
    DateTime,
    MetaData,
    insert,
    select,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.database.connection import get_db, engine
from app.database.models import User, VerificationRecord


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/verification",
    tags=["Verification"],
)

webhook_router = APIRouter(
    prefix="/webhooks",
    tags=["Webhooks"],
)


# --------------------------------------------------
# WEBHOOK EVENT STORAGE
# --------------------------------------------------

# Keep this table separate from Base.metadata because
# it is currently managed independently of the ORM models.

webhook_metadata = MetaData()

webhook_events = Table(
    "didit_webhook_events",
    webhook_metadata,
    Column("event_id", String(150), primary_key=True),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
    ),
)

# Create the table if it does not already exist.
webhook_metadata.create_all(
    bind=engine,
    checkfirst=True,
)


# --------------------------------------------------
# START VERIFICATION
# --------------------------------------------------

@router.post("/start")
async def start_verification(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user.is_verified:
        raise HTTPException(
            status_code=400,
            detail="Your account is already verified.",
        )

    if not settings.didit_api_key or not settings.didit_workflow_id:
        raise HTTPException(
            status_code=503,
            detail="Didit configuration is missing.",
        )

    didit_url = "https://verification.didit.me/v3/session/"

    payload = {
        "workflow_id": settings.didit_workflow_id,
        "vendor_data": str(current_user.id),
    }

    headers = {
        "x-api-key": settings.didit_api_key,
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                didit_url,
                json=payload,
                headers=headers,
            )

        response.raise_for_status()
        didit_data = response.json()

    except httpx.HTTPStatusError as exc:
        logger.error(
            "Didit session creation failed with status %s",
            exc.response.status_code,
        )

        raise HTTPException(
            status_code=502,
            detail={
                "message": "Didit rejected the verification request.",
                "provider_status": exc.response.status_code,
            },
        )

    except httpx.RequestError:
        logger.exception("Could not connect to Didit")

        raise HTTPException(
            status_code=502,
            detail="Could not connect to Didit.",
        )

    except ValueError:
        logger.exception("Didit returned an invalid response")

        raise HTTPException(
            status_code=502,
            detail="Didit returned an invalid response.",
        )

    session_id = didit_data.get("session_id")
    verification_url = didit_data.get("url")

    if not session_id or not verification_url:
        logger.error("Didit returned an incomplete session response")

        raise HTTPException(
            status_code=502,
            detail="Didit returned an incomplete session response.",
        )

    verification_record = VerificationRecord(
        user_id=current_user.id,
        verification_type="didit_kyc",
        status="pending",
        reference=session_id,
    )

    try:
        db.add(verification_record)
        db.commit()
        db.refresh(verification_record)

    except SQLAlchemyError:
        db.rollback()
        logger.exception("Could not save Didit verification session")

        raise HTTPException(
            status_code=500,
            detail="Could not save verification session.",
        )

    return {
        "message": "Verification session created successfully.",
        "verification_id": verification_record.id,
        "session_id": session_id,
        "verification_url": verification_url,
        "status": "pending",
    }


# --------------------------------------------------
# DIDIT WEBHOOK
# --------------------------------------------------

@webhook_router.post("/didit")
async def didit_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    secret = settings.didit_webhook_secret

    if not secret:
        logger.error("Didit webhook secret is not configured")

        raise HTTPException(
            status_code=503,
            detail="Didit webhook secret is not configured.",
        )

    # Read the exact request bytes.
    raw_body = await request.body()

    # Verify the webhook signature before processing anything.
    try:
        didit.webhooks.verify(
            raw_body,
            request.headers,
            secret,
        )

    except Exception as exc:
        reason = getattr(exc, "reason", "verification_failed")

        logger.warning(
            "Didit webhook signature verification failed: %s",
            reason,
        )

        raise HTTPException(
            status_code=401,
            detail="Didit webhook signature verification failed.",
        )

    # Parse the payload only after signature verification.
    try:
        body = json.loads(raw_body)

    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook JSON.",
        )

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=400,
            detail="Invalid webhook payload.",
        )

    # Ignore event types that this endpoint does not process.
    event_type = body.get("webhook_type")

    if event_type != "status.updated":
        logger.info(
            "Received unsupported Didit event type: %s",
            event_type,
        )

        return {
            "message": "Event received but not processed.",
            "event_type": event_type,
        }

    # Validate the environment.
    webhook_environment = str(
        body.get("environment", "")
    ).lower()

    configured_environment = str(
        settings.didit_environment
    ).lower()

    if webhook_environment != configured_environment:
        logger.warning("Didit webhook environment mismatch")

        raise HTTPException(
            status_code=400,
            detail="Webhook environment mismatch.",
        )

    # Validate the workflow.
    if body.get("workflow_id") != settings.didit_workflow_id:
        logger.warning("Didit webhook workflow mismatch")

        raise HTTPException(
            status_code=400,
            detail="Webhook workflow mismatch.",
        )

    event_id = body.get("event_id")
    session_id = body.get("session_id")
    vendor_data = body.get("vendor_data")
    didit_status = body.get("status")

    if not all(
        [event_id, session_id, vendor_data, didit_status]
    ):
        raise HTTPException(
            status_code=400,
            detail="Incomplete Didit webhook payload.",
        )

    if not isinstance(didit_status, str):
        raise HTTPException(
            status_code=400,
            detail="Invalid verification status.",
        )

    try:
        user_id = int(vendor_data)

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid user reference.",
        )

    # Find the original verification session.
    record = (
        db.query(VerificationRecord)
        .filter(
            VerificationRecord.reference == session_id,
            VerificationRecord.user_id == user_id,
        )
        .first()
    )

    if not record:
        logger.warning(
            "Didit webhook references an unknown verification session"
        )

        raise HTTPException(
            status_code=404,
            detail="Verification session not found.",
        )

    user = (
        db.query(User)
        .filter(User.id == user_id)
        .first()
    )

    if not user:
        raise HTTPException(
            status_code=404,
            detail="PaySplit user not found.",
        )

    # Normalize the provider status.
    normalized_status = (
        didit_status.strip().lower().replace(" ", "_")
    )

    # --------------------------------------------------
    # PROCESS EVENT ATOMICALLY
    # --------------------------------------------------

    try:
        db.execute(
            insert(webhook_events).values(
                event_id=str(event_id),
                created_at=datetime.now(timezone.utc),
            )
        )

        record.status = normalized_status

        if normalized_status == "approved":
            user.is_verified = True

        elif normalized_status in {
            "declined",
            "abandoned",
            "kyc_expired",
            "expired",
        }:
            user.is_verified = False

        db.commit()

    except IntegrityError:
        db.rollback()

        # Only treat this as a duplicate if this event ID
        # already exists. Do not hide unrelated integrity errors.
        existing_event = db.execute(
            select(webhook_events.c.event_id).where(
                webhook_events.c.event_id == str(event_id)
            )
        ).scalar_one_or_none()

        if existing_event is not None:
            logger.info(
                "Duplicate Didit webhook ignored: %s",
                event_id,
            )

            return {
                "message": "Duplicate webhook event ignored.",
                "event_id": event_id,
            }

        logger.exception(
            "Database integrity error processing Didit webhook"
        )

        raise HTTPException(
            status_code=500,
            detail="Could not process verification webhook.",
        )

    except SQLAlchemyError:
        db.rollback()

        logger.exception(
            "Database error processing Didit webhook"
        )

        raise HTTPException(
            status_code=500,
            detail="Could not update verification status.",
        )

    except Exception:
        db.rollback()

        logger.exception(
            "Unexpected error processing Didit webhook"
        )

        raise HTTPException(
            status_code=500,
            detail="Unexpected webhook processing error.",
        )

    logger.info(
        "Didit verification updated for user %s: %s",
        user_id,
        normalized_status,
    )

    return {
        "message": "Didit verification status updated.",
        "event_id": event_id,
        "verification_status": normalized_status,
        "user_verified": user.is_verified,
    }
