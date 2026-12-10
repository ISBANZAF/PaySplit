
import json
import httpx
import didit

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import Table, Column, String, DateTime, MetaData, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.dependencies import get_current_user
from app.database.connection import get_db, engine
from app.database.models import User, VerificationRecord


router = APIRouter(prefix="/verification", tags=["Verification"])
webhook_router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


# Store processed webhook event IDs to prevent duplicate processing.
webhook_metadata = MetaData()

webhook_events = Table(
    "didit_webhook_events",
    webhook_metadata,
    Column("event_id", String(150), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

webhook_metadata.create_all(bind=engine, checkfirst=True)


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
        raise HTTPException(
            status_code=502,
            detail={
                "message": "Didit rejected the verification request.",
                "provider_status": exc.response.status_code,
            },
        )

    except httpx.RequestError:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to Didit.",
        )

    session_id = didit_data.get("session_id")
    verification_url = didit_data.get("url")

    if not session_id or not verification_url:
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

    db.add(verification_record)
    db.commit()
    db.refresh(verification_record)

    return {
        "message": "Verification session created successfully.",
        "verification_id": verification_record.id,
        "session_id": session_id,
        "verification_url": verification_url,
        "status": "pending",
    }


@webhook_router.post("/didit")
async def didit_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    secret = settings.didit_webhook_secret

    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Didit webhook secret is not configured.",
        )

    # Preserve the exact bytes received from Didit.
    raw_body = await request.body()

    # Verify signature and timestamp using Didit's official SDK.
    try:
        didit.webhooks.verify(
            raw_body,
            request.headers,
            secret,
        )

    except Exception as exc:
        reason = getattr(exc, "reason", "verification_failed")

        print("Didit SDK webhook verification failed:", reason)

        raise HTTPException(
            status_code=401,
            detail="Didit webhook signature verification failed.",
        )

    # Only parse and process the payload after successful verification.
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

    if body.get("webhook_type") != "status.updated":
        return {
            "message": "Event received but not processed.",
            "event_type": body.get("webhook_type"),
        }

    if body.get("environment") != settings.didit_environment:
        raise HTTPException(
            status_code=400,
            detail="Webhook environment mismatch.",
        )

    if body.get("workflow_id") != settings.didit_workflow_id:
        raise HTTPException(
            status_code=400,
            detail="Webhook workflow mismatch.",
        )

    event_id = body.get("event_id")
    session_id = body.get("session_id")
    vendor_data = body.get("vendor_data")
    didit_status = body.get("status")

    if not all([event_id, session_id, vendor_data, didit_status]):
        raise HTTPException(
            status_code=400,
            detail="Incomplete Didit webhook payload.",
        )

    try:
        user_id = int(vendor_data)

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid user reference.",
        )

    record = (
        db.query(VerificationRecord)
        .filter(
            VerificationRecord.reference == session_id,
            VerificationRecord.user_id == user_id,
        )
        .first()
    )

    if not record:
        raise HTTPException(
            status_code=404,
            detail="Verification session not found.",
        )

    user = db.query(User).filter(User.id == user_id).first()

    if not user:
        raise HTTPException(
            status_code=404,
            detail="PaySplit user not found.",
        )

    try:
        # Save event ID and update verification atomically.
        db.execute(
            insert(webhook_events).values(
                event_id=str(event_id),
                created_at=datetime.now(timezone.utc),
            )
        )

        record.status = didit_status.lower().replace(" ", "_")

        if didit_status == "Approved":
            user.is_verified = True

        elif didit_status in (
            "Declined",
            "Abandoned",
            "Kyc Expired",
            "Expired",
        ):
            user.is_verified = False

        db.commit()
        db.refresh(record)

    except IntegrityError:
        db.rollback()

        return {
            "message": "Duplicate webhook event ignored.",
            "event_id": event_id,
        }

    except Exception:
        db.rollback()
        raise

    return {
        "message": "Didit verification status updated.",
        "event_id": event_id,
        "verification_status": record.status,
        "user_verified": user.is_verified,
    }
