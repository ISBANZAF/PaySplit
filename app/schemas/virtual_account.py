
from pydantic import BaseModel, Field, model_validator


class VirtualAccountCreateRequest(BaseModel):
    bvn: str | None = Field(
        default=None,
        pattern=r"^\d{11}$",
        description="Customer's 11-digit BVN."
    )

    nin: str | None = Field(
        default=None,
        pattern=r"^\d{11}$",
        description="Customer's 11-digit NIN."
    )

    @model_validator(mode="after")
    def validate_identity_number(self):
        if not self.bvn and not self.nin:
            raise ValueError("Provide either a BVN or NIN.")

        return self
