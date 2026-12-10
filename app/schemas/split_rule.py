
from pydantic import BaseModel, Field, model_validator
from app.database.models import RuleType


class SplitRuleCreate(BaseModel):
    destination_id: int = Field(gt=0)
    rule_type: RuleType
    fixed_amount_kobo: int | None = Field(default=None, gt=0)
    percentage_basis_points: int | None = Field(default=None, gt=0, le=10000)
    priority: int = Field(default=1, ge=1)
    is_active: bool = True

    @model_validator(mode="after")
    def validate_rule_amount(self):
        if self.rule_type == RuleType.FIXED:
            if self.fixed_amount_kobo is None:
                raise ValueError("Fixed rules require fixed_amount_kobo.")
            if self.percentage_basis_points is not None:
                raise ValueError("Fixed rules cannot have percentage_basis_points.")

        elif self.rule_type == RuleType.PERCENTAGE:
            if self.percentage_basis_points is None:
                raise ValueError("Percentage rules require percentage_basis_points.")
            if self.fixed_amount_kobo is not None:
                raise ValueError("Percentage rules cannot have fixed_amount_kobo.")

        return self


class SplitRuleUpdate(BaseModel):
    destination_id: int | None = Field(default=None, gt=0)
    rule_type: RuleType | None = None
    fixed_amount_kobo: int | None = Field(default=None, gt=0)
    percentage_basis_points: int | None = Field(default=None, gt=0, le=10000)
    priority: int | None = Field(default=None, ge=1)
    is_active: bool | None = None


class SplitRuleResponse(BaseModel):
    id: int
    destination_id: int
    rule_type: RuleType
    fixed_amount_kobo: int | None
    percentage_basis_points: int | None
    priority: int
    is_active: bool

    model_config = {"from_attributes": True}
