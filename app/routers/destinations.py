
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user
from app.core.security import (
    encrypt_account_number,
    decrypt_account_number,
    mask_account_number,
)
from app.database.connection import get_db
from app.database.models import User, Destination, DestinationType
from app.schemas.destination import (
    DestinationCreate,
    DestinationUpdate,
    DestinationResponse,
)
from app.services.monnify import validate_bank_account

router = APIRouter(prefix="/destinations", tags=["Destinations"])


def format_destination(destination: Destination):
    account_number = None

    if destination.account_number:
        original_number = decrypt_account_number(
            destination.account_number
        )
        account_number = mask_account_number(original_number)

    return {
        "id": destination.id,
        "name": destination.name,
        "destination_type": destination.destination_type,
        "bank_name": destination.bank_name,
        "bank_code": destination.bank_code,
        "account_number": account_number,
        "verified_account_name": destination.verified_account_name,
        "account_verified": destination.account_verified,
        "account_verified_at": destination.account_verified_at,
        "is_active": destination.is_active,
    }


def validate_bank_destination(destination: Destination):
    if destination.destination_type == DestinationType.BANK_TRANSFER:
        if (
            not destination.bank_name
            or not destination.bank_code
            or not destination.account_number
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Bank name, bank code, and account number "
                    "are required for bank transfers."
                ),
            )


@router.post(
    "/",
    response_model=DestinationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_destination(
    data: DestinationCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    encrypted_number = None

    if data.account_number:
        encrypted_number = encrypt_account_number(data.account_number)

    destination = Destination(
        user_id=current_user.id,
        name=data.name,
        destination_type=data.destination_type,
        bank_name=data.bank_name,
        bank_code=data.bank_code,
        account_number=encrypted_number,
        verified_account_name=None,
        account_verified=False,
        account_verified_at=None,
    )

    db.add(destination)

    try:
        db.commit()
        db.refresh(destination)
    except Exception:
        db.rollback()
        raise

    return format_destination(destination)


@router.get("/", response_model=list[DestinationResponse])
def list_destinations(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    destinations = db.scalars(
        select(Destination).where(
            Destination.user_id == current_user.id
        )
    ).all()

    return [format_destination(item) for item in destinations]


@router.post(
    "/{destination_id}/verify-bank-account",
    response_model=DestinationResponse,
)
async def verify_destination_bank_account(
    destination_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    destination = db.scalar(
        select(Destination).where(
            Destination.id == destination_id,
            Destination.user_id == current_user.id,
        )
    )

    if destination is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Destination not found.",
        )

    if destination.destination_type != DestinationType.BANK_TRANSFER:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only bank-transfer destinations can be verified.",
        )

    if not destination.account_number or not destination.bank_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bank account number and bank code are required.",
        )

    account_number = decrypt_account_number(
        destination.account_number
    )

    # Ask Monnify to verify the account details.
    result = await validate_bank_account(
        account_number=account_number,
        bank_code=destination.bank_code,
        bank_name=destination.bank_name,
    )

    # Save the provider-confirmed details.
    destination.bank_name = result["bank_name"]
    destination.verified_account_name = result["account_name"]
    destination.account_verified = True
    destination.account_verified_at = datetime.now(timezone.utc)

    try:
        db.commit()
        db.refresh(destination)
    except Exception:
        db.rollback()
        raise

    return format_destination(destination)


@router.patch(
    "/{destination_id}",
    response_model=DestinationResponse,
)
def update_destination(
    destination_id: int,
    data: DestinationUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    destination = db.scalar(
        select(Destination).where(
            Destination.id == destination_id,
            Destination.user_id == current_user.id,
        )
    )

    if destination is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Destination not found.",
        )

    updates = data.model_dump(exclude_unset=True)

    bank_details_changed = False

    for field, value in updates.items():
        if field in {"account_number", "bank_name", "bank_code"}:
            bank_details_changed = True

        if field == "account_number":
            destination.account_number = (
                encrypt_account_number(value) if value else None
            )
        else:
            setattr(destination, field, value)

    validate_bank_destination(destination)

    if bank_details_changed:
        destination.verified_account_name = None
        destination.account_verified = False
        destination.account_verified_at = None

    try:
        db.commit()
        db.refresh(destination)
    except Exception:
        db.rollback()
        raise

    return format_destination(destination)


@router.delete("/{destination_id}")
def delete_destination(
    destination_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    destination = db.scalar(
        select(Destination).where(
            Destination.id == destination_id,
            Destination.user_id == current_user.id,
        )
    )

    if destination is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Destination not found.",
        )

    if destination.split_rules:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot delete a destination that has split rules. "
                "Remove those rules first."
            ),
        )

    try:
        db.delete(destination)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return {"message": "Destination deleted successfully."}
