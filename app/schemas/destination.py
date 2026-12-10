
from datetime import datetime

from pydantic import BaseModel, Field, model_validator

from app.database.models import DestinationType


class DestinationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    destination_type: DestinationType
    bank_name: str | None = Field(default=None, max_length=100)
    bank_code: str | None = Field(default=None, max_length=20)
    account_number: str | None = Field(
        default=None, min_length=10, max_length=50
    )

    @model_validator(mode="after")
    def validate_destination(self):
        if self.destination_type == DestinationType.BANK_TRANSFER:
            if (
                not self.bank_name
                or not self.bank_code
                or not self.account_number
            ):
                raise ValueError(
                    "Bank name, bank code, and account number "
                    "are required for bank transfers."
                )

        return self


class DestinationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    destination_type: DestinationType | None = None
    bank_name: str | None = Field(default=None, max_length=100)
    bank_code: str | None = Field(default=None, max_length=20)
    account_number: str | None = Field(
        default=None, min_length=10, max_length=50
    )
    is_active: bool | None = None


class DestinationResponse(BaseModel):
    id: int
    name: str
    destination_type: DestinationType
    bank_name: str | None
    bank_code: str | None
    account_number: str | None
    verified_account_name: str | None
    account_verified: bool
    account_verified_at: datetime | None
    is_active: bool
