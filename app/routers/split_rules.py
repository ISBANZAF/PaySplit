
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user
from app.database.connection import get_db
from app.database.models import (
    User,
    Destination,
    SplitRule,
    RuleType,
)
from app.schemas.split_rule import (
    SplitRuleCreate,
    SplitRuleUpdate,
    SplitRuleResponse,
)


router = APIRouter(
    prefix="/split-rules",
    tags=["Split Rules"],
)


def validate_rule_configuration(
    rule_type,
    fixed_amount_kobo,
    percentage_basis_points,
):
    if rule_type == RuleType.FIXED:
        if fixed_amount_kobo is None or fixed_amount_kobo <= 0:
            raise HTTPException(
                status_code=422,
                detail="Fixed rules require a positive fixed_amount_kobo.",
            )
        if percentage_basis_points is not None:
            raise HTTPException(
                status_code=422,
                detail="Fixed rules cannot contain percentage_basis_points.",
            )

    elif rule_type == RuleType.PERCENTAGE:
        if percentage_basis_points is None or not 1 <= percentage_basis_points <= 10000:
            raise HTTPException(
                status_code=422,
                detail="Percentage rules must be between 1 and 10000 basis points.",
            )
        if fixed_amount_kobo is not None:
            raise HTTPException(
                status_code=422,
                detail="Percentage rules cannot contain fixed_amount_kobo.",
            )


def validate_percentage_total(
    db: Session,
    user_id: int,
    percentage_basis_points: int,
    exclude_rule_id: int | None = None,
):
    query = select(
        func.coalesce(func.sum(SplitRule.percentage_basis_points), 0)
    ).where(
        SplitRule.user_id == user_id,
        SplitRule.rule_type == RuleType.PERCENTAGE,
        SplitRule.is_active == True,
    )

    if exclude_rule_id is not None:
        query = query.where(SplitRule.id != exclude_rule_id)

    current_total = db.scalar(query) or 0

    if current_total + percentage_basis_points > 10000:
        raise HTTPException(
            status_code=422,
            detail="Active percentage rules cannot exceed 100%.",
        )


@router.post(
    "/",
    response_model=SplitRuleResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_split_rule(
    data: SplitRuleCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    destination = db.scalar(
        select(Destination).where(
            Destination.id == data.destination_id,
            Destination.user_id == current_user.id,
        )
    )

    if destination is None:
        raise HTTPException(
            status_code=404,
            detail="Destination not found.",
        )

    if data.is_active and data.rule_type == RuleType.PERCENTAGE:
        validate_percentage_total(
            db,
            current_user.id,
            data.percentage_basis_points,
        )

    rule = SplitRule(
        user_id=current_user.id,
        destination_id=data.destination_id,
        rule_type=data.rule_type,
        fixed_amount_kobo=data.fixed_amount_kobo,
        percentage_basis_points=data.percentage_basis_points,
        priority=data.priority,
        is_active=data.is_active,
    )

    db.add(rule)
    db.commit()
    db.refresh(rule)

    return rule


@router.get("/", response_model=list[SplitRuleResponse])
def list_split_rules(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return db.scalars(
        select(SplitRule)
        .where(SplitRule.user_id == current_user.id)
        .order_by(SplitRule.priority, SplitRule.id)
    ).all()


@router.patch(
    "/{rule_id}",
    response_model=SplitRuleResponse,
)
def update_split_rule(
    rule_id: int,
    data: SplitRuleUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rule = db.scalar(
        select(SplitRule).where(
            SplitRule.id == rule_id,
            SplitRule.user_id == current_user.id,
        )
    )

    if rule is None:
        raise HTTPException(
            status_code=404,
            detail="Split rule not found.",
        )

    updates = data.model_dump(exclude_unset=True)

    new_destination_id = updates.get("destination_id", rule.destination_id)
    new_rule_type = updates.get("rule_type", rule.rule_type)
    new_fixed_amount = updates.get("fixed_amount_kobo", rule.fixed_amount_kobo)
    new_percentage = updates.get(
        "percentage_basis_points",
        rule.percentage_basis_points,
    )
    new_is_active = updates.get("is_active", rule.is_active)

    destination = db.scalar(
        select(Destination).where(
            Destination.id == new_destination_id,
            Destination.user_id == current_user.id,
        )
    )

    if destination is None:
        raise HTTPException(
            status_code=404,
            detail="Destination not found.",
        )

    validate_rule_configuration(
        new_rule_type,
        new_fixed_amount,
        new_percentage,
    )

    if new_is_active and new_rule_type == RuleType.PERCENTAGE:
        validate_percentage_total(
            db,
            current_user.id,
            new_percentage,
            exclude_rule_id=rule.id,
        )

    for field, value in updates.items():
        setattr(rule, field, value)

    db.commit()
    db.refresh(rule)

    return rule


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_split_rule(
    rule_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    rule = db.scalar(
        select(SplitRule).where(
            SplitRule.id == rule_id,
            SplitRule.user_id == current_user.id,
        )
    )

    if rule is None:
        raise HTTPException(
            status_code=404,
            detail="Split rule not found.",
        )

    db.delete(rule)
    db.commit()
    return None
