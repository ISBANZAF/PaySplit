
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "PaySplit API"
    app_env: str = "development"
    secret_key: str = "development-only-change-me"
    database_url: str = "sqlite:///./paysplit.db"
    access_token_expire_minutes: int = Field(default=30, ge=1)

    # Didit KYC
    didit_api_key: str | None = None
    didit_workflow_id: str | None = None
    didit_webhook_secret: str | None = None
    didit_environment: str = "sandbox"

    # Monnify
    monnify_api_key: str | None = None
    monnify_secret_key: str | None = None
    monnify_contract_code: str | None = None
    monnify_base_url: str = "https://sandbox.monnify.com"

    # Monnify disbursement funding account
    monnify_source_account_number: str | None = None

    # Automatic transfer worker
    transfer_worker_enabled: bool = False
    transfer_worker_interval_seconds: int = Field(
        default=30,
        ge=10,
    )
    transfer_worker_batch_size: int = Field(
        default=25,
        ge=1,
        le=100,
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def validate_settings(self):
        self.app_env = self.app_env.strip().lower()
        self.monnify_base_url = self.monnify_base_url.rstrip("/")

        if self.app_env not in {
            "development",
            "staging",
            "production",
        }:
            raise ValueError(
                "APP_ENV must be development, staging, or production."
            )

        if self.transfer_worker_enabled:
            required_monnify_settings = {
                "MONNIFY_API_KEY": self.monnify_api_key,
                "MONNIFY_SECRET_KEY": self.monnify_secret_key,
                "MONNIFY_CONTRACT_CODE": self.monnify_contract_code,
                "MONNIFY_SOURCE_ACCOUNT_NUMBER": (
                    self.monnify_source_account_number
                ),
            }

            missing = [
                name
                for name, value in required_monnify_settings.items()
                if not value
            ]

            if missing:
                raise ValueError(
                    "Automatic transfers require these settings: "
                    + ", ".join(missing)
                )

        if self.app_env == "production":
            if (
                self.secret_key == "development-only-change-me"
                or len(self.secret_key) < 32
            ):
                raise ValueError(
                    "Production requires a SECRET_KEY of at least "
                    "32 characters. Do not use the development key."
                )

            if self.database_url.startswith("sqlite"):
                raise ValueError(
                    "Production requires a persistent production "
                    "database. SQLite is not supported."
                )

            if not self.database_url.startswith(
                ("postgresql://", "postgresql+")
            ):
                raise ValueError(
                    "Production DATABASE_URL must use PostgreSQL."
                )

            if not self.database_url.startswith(
                ("postgresql://", "postgresql+")
            ):
                raise ValueError(
                    "Production DATABASE_URL must use PostgreSQL."
                )

            if not self.monnify_api_key:
                raise ValueError(
                    "Production requires MONNIFY_API_KEY."
                )

            if not self.monnify_secret_key:
                raise ValueError(
                    "Production requires MONNIFY_SECRET_KEY."
                )

            if not self.monnify_contract_code:
                raise ValueError(
                    "Production requires MONNIFY_CONTRACT_CODE."
                )

            if "sandbox" in self.monnify_base_url.lower():
                raise ValueError(
                    "Production cannot use the Monnify sandbox URL."
                )

            if not self.monnify_base_url.startswith("https://"):
                raise ValueError(
                    "Production Monnify URL must use HTTPS."
                )

            if not self.didit_api_key:
                raise ValueError("Production requires DIDIT_API_KEY.")

            if not self.didit_workflow_id:
                raise ValueError("Production requires DIDIT_WORKFLOW_ID.")

            if not self.didit_webhook_secret:
                raise ValueError(
                    "Production requires DIDIT_WEBHOOK_SECRET."
                )

            if self.didit_environment.lower() == "sandbox":
                raise ValueError(
                    "Production cannot use the Didit sandbox environment."
                )

        return self


settings = Settings()
