
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum as SQLAlchemyEnum,
    ForeignKey,
    Index,
    Integer,
    BigInteger,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


def current_time():
    return datetime.now(timezone.utc)


class DestinationType(str, Enum):
    SAVINGS = "savings"
    BANK_TRANSFER = "bank_transfer"


class RuleType(str, Enum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class PayCycleStatus(str, Enum):
    RECEIVED = "received"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class TransactionStatus(str, Enum):
    PENDING = "pending"
    SUCCESSFUL = "successful"
    FAILED = "failed"
    REVERSED = "reversed"


class LedgerDirection(str, Enum):
    DEBIT = "debit"
    CREDIT = "credit"


def enum_column(enum_class):
    return SQLAlchemyEnum(
        enum_class,
        native_enum=False,
        validate_strings=True,
        values_callable=lambda enum: [item.value for item in enum],
    )


# 1. USERS

class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    email: Mapped[str] = mapped_column(
        String(255), unique=True, index=True, nullable=False
    )

    full_name: Mapped[str | None] = mapped_column(
        String(150), nullable=True
    )

    hashed_password: Mapped[str] = mapped_column(
        String(255), nullable=False
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )

    is_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=current_time,
        nullable=False
    )

    destinations: Mapped[list["Destination"]] = relationship(
        back_populates="owner",
        cascade="all, delete-orphan"
    )

    split_rules: Mapped[list["SplitRule"]] = relationship(
        back_populates="owner",
        cascade="all, delete-orphan"
    )

    pay_cycles: Mapped[list["PayCycle"]] = relationship(
        back_populates="owner"
    )

    virtual_account: Mapped["VirtualAccount | None"] = relationship(
        back_populates="owner",
        cascade="all, delete-orphan",
        uselist=False
    )


# 2. DESTINATIONS

class Destination(Base):
    __tablename__ = "destinations"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True
    )

    name: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    destination_type: Mapped[DestinationType] = mapped_column(
        enum_column(DestinationType), nullable=False
    )

    bank_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )

    bank_code: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )

    account_number: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )

    verified_account_name: Mapped[str | None] = mapped_column(
        String(150), nullable=True
    )

    account_verified: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )

    account_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )

    owner: Mapped["User"] = relationship(
        back_populates="destinations"
    )

    split_rules: Mapped[list["SplitRule"]] = relationship(
        back_populates="destination"
    )


# 3. SPLIT RULES

class SplitRule(Base):
    __tablename__ = "split_rules"

    __table_args__ = (
        CheckConstraint(
            """
            (
                rule_type = 'fixed'
                AND fixed_amount_kobo IS NOT NULL
                AND fixed_amount_kobo > 0
                AND percentage_basis_points IS NULL
            )
            OR
            (
                rule_type = 'percentage'
                AND percentage_basis_points IS NOT NULL
                AND percentage_basis_points > 0
                AND percentage_basis_points <= 10000
                AND fixed_amount_kobo IS NULL
            )
            """,
            name="valid_split_rule_amount"
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True
    )

    destination_id: Mapped[int] = mapped_column(
        ForeignKey("destinations.id"), nullable=False
    )

    rule_type: Mapped[RuleType] = mapped_column(
        enum_column(RuleType), nullable=False
    )

    fixed_amount_kobo: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )

    percentage_basis_points: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )

    priority: Mapped[int] = mapped_column(
        Integer, default=1, nullable=False
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )

    owner: Mapped["User"] = relationship(
        back_populates="split_rules"
    )

    destination: Mapped["Destination"] = relationship(
        back_populates="split_rules"
    )


# 4. PAY CYCLES

class PayCycle(Base):
    __tablename__ = "pay_cycles"

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="unique_user_pay_cycle_key"
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True
    )

    gross_income_kobo: Mapped[int] = mapped_column(
        BigInteger, nullable=False
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    status: Mapped[PayCycleStatus] = mapped_column(
        enum_column(PayCycleStatus),
        default=PayCycleStatus.RECEIVED,
        nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=current_time,
        nullable=False
    )

    executed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    owner: Mapped["User"] = relationship(
        back_populates="pay_cycles"
    )

    transactions: Mapped[list["Transaction"]] = relationship(
        back_populates="pay_cycle"
    )


# 5. TRANSACTIONS

class Transaction(Base):
    __tablename__ = "transactions"

    __table_args__ = (
        UniqueConstraint(
            "pay_cycle_id",
            "idempotency_key",
            name="unique_cycle_transaction_key"
        ),
        CheckConstraint(
            "amount_kobo > 0",
            name="positive_transaction_amount"
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    pay_cycle_id: Mapped[int] = mapped_column(
        ForeignKey("pay_cycles.id"), nullable=False, index=True
    )

    destination_id: Mapped[int] = mapped_column(
        ForeignKey("destinations.id"), nullable=False
    )

    amount_kobo: Mapped[int] = mapped_column(
        BigInteger, nullable=False
    )

    status: Mapped[TransactionStatus] = mapped_column(
        enum_column(TransactionStatus),
        default=TransactionStatus.PENDING,
        nullable=False
    )

    idempotency_key: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    provider_reference: Mapped[str | None] = mapped_column(
        String(150), nullable=True, unique=True
    )

    # Latest status reported by Monnify.
    provider_status: Mapped[str | None] = mapped_column(
        String(50), nullable=True
    )

    # Latest provider message. Do not store OTPs or credentials here.
    provider_message: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )

    # Time the outgoing transfer was submitted to Monnify.
    initiated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Only populated after successful settlement is confirmed.
    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Only populated after a confirmed transfer failure.
    failed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Only populated after Monnify confirms a transfer reversal.
    reversed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=current_time,
        nullable=False
    )

    pay_cycle: Mapped["PayCycle"] = relationship(
        back_populates="transactions"
    )

    ledger_entries: Mapped[list["LedgerEntry"]] = relationship(
        back_populates="transaction"
    )


# 6. LEDGER ENTRIES

class LedgerEntry(Base):
    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    pay_cycle_id: Mapped[int] = mapped_column(
        ForeignKey("pay_cycles.id"), nullable=False, index=True
    )

    transaction_id: Mapped[int | None] = mapped_column(
        ForeignKey("transactions.id"), nullable=True
    )

    account_code: Mapped[str] = mapped_column(
        String(100), nullable=False
    )

    direction: Mapped[LedgerDirection] = mapped_column(
        enum_column(LedgerDirection), nullable=False
    )

    amount_kobo: Mapped[int] = mapped_column(
        BigInteger, nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=current_time,
        nullable=False
    )

    transaction: Mapped["Transaction | None"] = relationship(
        back_populates="ledger_entries"
    )


# 7. VERIFICATION RECORDS

class VerificationRecord(Base):
    __tablename__ = "verification_records"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, index=True
    )

    verification_type: Mapped[str] = mapped_column(
        String(50), nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(30), default="pending", nullable=False
    )

    reference: Mapped[str | None] = mapped_column(
        String(150), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=current_time,
        nullable=False
    )


# 8. VIRTUAL ACCOUNTS

class VirtualAccount(Base):
    __tablename__ = "virtual_accounts"

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            name="unique_user_virtual_account"
        ),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True
    )

    account_reference: Mapped[str] = mapped_column(
        String(100), nullable=False, unique=True
    )

    reservation_reference: Mapped[str | None] = mapped_column(
        String(150), nullable=True, unique=True
    )

    account_number: Mapped[str | None] = mapped_column(
        String(30), nullable=True, unique=True
    )

    account_name: Mapped[str] = mapped_column(
        String(150), nullable=False
    )

    bank_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )

    bank_code: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )

    currency_code: Mapped[str] = mapped_column(
        String(10), default="NGN", nullable=False
    )

    status: Mapped[str] = mapped_column(
        String(30), default="pending", nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=current_time,
        nullable=False
    )

    owner: Mapped["User"] = relationship(
        back_populates="virtual_account"
    )
