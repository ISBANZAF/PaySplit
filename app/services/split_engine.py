
from fastapi import HTTPException

from app.database.models import RuleType


def calculate_split(
    gross_income_kobo: int,
    rules: list,
    *,
    reject_if_insufficient: bool = True,
):
    if gross_income_kobo <= 0:
        raise HTTPException(
            status_code=422,
            detail="Salary must be greater than zero.",
        )

    active_rules = [rule for rule in rules if rule.is_active]
    active_rules.sort(key=lambda rule: (rule.priority, rule.id))

    allocations = []
    total_allocated = 0

    for rule in active_rules:
        if rule.rule_type == RuleType.FIXED:
            amount = rule.fixed_amount_kobo

        elif rule.rule_type == RuleType.PERCENTAGE:
            amount = (
                gross_income_kobo * rule.percentage_basis_points
            ) // 10000

        else:
            raise HTTPException(
                status_code=422,
                detail="Unsupported split rule type.",
            )

        if amount is None or amount <= 0:
            continue

        allocations.append({
            "rule_id": rule.id,
            "destination_id": rule.destination_id,
            "amount_kobo": amount,
        })

        total_allocated += amount

    sufficient = total_allocated <= gross_income_kobo

    if not sufficient:
        if reject_if_insufficient:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Your active split rules allocate more "
                    "than your salary."
                ),
            )

        return {
            "allocations": [],
            "total_allocated_kobo": 0,
            "remaining_kobo": gross_income_kobo,
            "sufficient": False,
            "required_total_kobo": total_allocated,
        }

    result = {
        "allocations": allocations,
        "total_allocated_kobo": total_allocated,
        "remaining_kobo": gross_income_kobo - total_allocated,
    }

    if not reject_if_insufficient:
        result["sufficient"] = True
        result["required_total_kobo"] = total_allocated

    return result
