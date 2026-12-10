
from datetime import datetime

from pydantic import BaseModel, Field


class PayCycleCreate(BaseModel):
    gross_income_kobo: int = Field(gt=0)
    idempotency_key: str = Field(min_length=8, max_length=100)


class TransactionResponse(BaseModel):
    id: int
    destination_id: int
    amount_kobo: int
    status: str
    provider_reference: str | None

    model_config = {"from_attributes": True}


class PayCycleResponse(BaseModel):
    id: int
    gross_income_kobo: int
    status: str
    rejection_reason: str | None = None
    created_at: datetime
    executed_at: datetime | None
    total_allocated_kobo: int
    remaining_kobo: int
    transactions: list[TransactionResponse]
