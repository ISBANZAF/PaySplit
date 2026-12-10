# PaySplit — Automated Salary Splitting API

PaySplit is a backend application built with **FastAPI and Python** that helps users automatically distribute their incoming salary across multiple financial destinations using configurable allocation rules.

Users can define fixed-amount and percentage-based allocations, manage beneficiary accounts, verify bank account details, and track payment cycles and transactions.

The goal is to make salary management more organized, automated, transparent, and reliable.

## Features

### User Authentication
- User registration and login.
- JWT-based authentication.
- Secure password hashing.
- Protected API endpoints.
- User profile management.

### Destination Management
- Create, view, update, and delete destinations.
- Support for savings and bank-transfer destinations.
- Secure encryption of beneficiary account numbers.
- Masked account numbers in API responses.
- Bank account verification through Monnify.
- Verification status tracking.

### Split Rules
- Create fixed-amount allocation rules.
- Create percentage-based allocation rules.
- Set rule priorities.
- Enable or disable individual rules.
- Validate allocation totals before processing.

### Salary Processing
- Calculate salary allocations automatically.
- Process fixed and percentage-based rules.
- Prevent allocations from exceeding available income.
- Calculate the remaining unallocated balance.
- Support idempotency to prevent duplicate processing.

### Transaction and Ledger Management
- Track payment cycles and transactions.
- Maintain a double-entry financial ledger.
- Validate ledger balance before committing transactions.
- Track pending, successful, failed, and reversed transactions.
- Record provider references and transaction timestamps.
- Support transaction reconciliation.

### Payment Integration
- Monnify integration for virtual accounts.
- Incoming payment verification through webhooks.
- Bank account name enquiry.
- Bank transfer initiation and authorization.
- Transfer status verification and reconciliation.

### KYC Verification
- Didit integration for identity verification.
- Webhook-based verification updates.
- KYC status controls for payment operations.

### Background Processing
- Configurable automatic transfer worker.
- Periodic processing of eligible pending transfers.
- Transfer status reconciliation.
- Error logging and graceful worker shutdown.

## Technology Stack

| Technology | Purpose |
|---|---|
| Python | Backend programming language |
| FastAPI | REST API framework |
| SQLAlchemy | Database ORM |
| PostgreSQL | Production database |
| SQLite | Local development and testing |
| Alembic | Database migrations |
| Pydantic | Data validation and settings |
| JWT | Authentication |
| Cryptography | Sensitive account data encryption |
| Monnify | Payment and bank integration |
| Didit | Identity verification |
| Pytest | Automated testing |

## Project Structure

```text
PaySplit/
│
├── app/
│   ├── core/
│   │   ├── config.py
│   │   ├── security.py
│   │   └── dependencies.py
│   │
│   ├── database/
│   │   ├── base.py
│   │   ├── connection.py
│   │   ├── models.py
│   │   └── init_db.py
│   │
│   ├── routers/
│   ├── schemas/
│   ├── services/
│   ├── scheduler/
│   │   └── jobs.py
│   │
│   └── main.py
│
├── alembic/
│   ├── versions/
│   └── env.py
│
├── tests/
│
├── .env.example
├── .gitignore
├── alembic.ini
├── requirements.txt
└── README.md
```

## Getting Started

### Requirements

- Python 3.11 or newer.
- Git.
- PostgreSQL for production deployment.

### 1. Clone the repository

```bash
git clone https://github.com/ISBANZAF/PaySplit.git
cd PaySplit
```

### 2. Create a virtual environment

```bash
python -m venv .venv
```

Activate it on Windows:

```bash
.venv\Scripts\activate
```

### 3. Install dependencies

```bash
python -m pip install -r requirements.txt
```

### 4. Configure environment variables

Create a `.env` file in the project root using `.env.example` as a template.

Configure your application secret, database URL, Monnify credentials, and Didit credentials.

**Never commit your actual `.env` file or expose provider credentials publicly.**

### 5. Run database migrations

```bash
alembic upgrade head
```

### 6. Start the application

```bash
uvicorn app.main:app --reload
```

The API will be available at:

```text
http://127.0.0.1:8000
```

Interactive API documentation:

```text
http://127.0.0.1:8000/docs
```

Alternative documentation:

```text
http://127.0.0.1:8000/redoc
```

## How Salary Splitting Works

For example, assume a user receives a salary of ₦600,000 and configures these rules:

| Destination | Allocation | Amount |
|---|---:|---:|
| Savings | 20% | ₦120,000 |
| Mother | Fixed | ₦100,000 |
| Brother | Fixed | ₦50,000 |
| Investments | 10% | ₦60,000 |
| Remaining balance | — | ₦270,000 |

PaySplit calculates the allocations using the configured rules and keeps the remaining balance available to the user.

Percentage rules are calculated from gross income.

All monetary calculations use integer kobo to avoid floating-point precision errors.

If the total allocations exceed the incoming salary, processing is rejected.

## API Overview

The API provides endpoints for:

- Authentication and user profiles.
- Beneficiary destination management.
- Bank account verification.
- Split rule management.
- Salary processing and pay cycles.
- Transaction tracking.
- Monnify virtual accounts and payment webhooks.
- Transfer initiation, authorization, and reconciliation.
- Health checks.

For the complete endpoint list and request schemas, visit `/docs` while the application is running.

## Financial Integrity and Security

PaySplit is designed with financial correctness and security in mind.

Key safeguards include:

- JWT-based authentication.
- Password hashing.
- Encryption of beneficiary account numbers.
- Masking of sensitive account information.
- Ownership checks on user resources.
- Integer-based monetary calculations.
- Idempotency protection against duplicate processing.
- Double-entry ledger records.
- Ledger balance validation.
- Atomic database transactions.
- Provider status verification.
- Webhook signature verification.
- KYC verification before eligible payout operations.

## Testing

The project uses Pytest for automated testing.

Run the complete test suite:

```bash
python -m pytest -v
```

Tests cover authentication, payment processing, ledger integrity, transaction consistency, transfer operations, webhook handling, worker behavior, and production configuration.

## Payment Processing Modes

PaySplit distinguishes between simulated operations and actual provider-confirmed transactions.

- **Simulated salary processing:** The manual processing endpoint demonstrates allocation calculations and ledger recording without moving real money.
- **Incoming payments:** Monnify integration supports verification of incoming payment notifications.
- **Outgoing transfers:** Transfer initiation and reconciliation are integrated with Monnify, subject to provider account activation, disbursement approval, and production configuration.

A successful simulated transaction must not be interpreted as a real bank transfer.

## Environment Configuration

Important environment variables include:

| Variable | Purpose |
|---|---|
| `APP_ENV` | Application environment |
| `SECRET_KEY` | Application security secret |
| `DATABASE_URL` | Database connection |
| `DIDIT_API_KEY` | Didit API authentication |
| `DIDIT_WORKFLOW_ID` | Didit verification workflow |
| `DIDIT_WEBHOOK_SECRET` | Didit webhook verification |
| `MONNIFY_API_KEY` | Monnify API authentication |
| `MONNIFY_SECRET_KEY` | Monnify secret |
| `MONNIFY_CONTRACT_CODE` | Monnify contract |
| `MONNIFY_BASE_URL` | Monnify API environment |
| `MONNIFY_SOURCE_ACCOUNT_NUMBER` | Funding account for transfers |
| `TRANSFER_WORKER_ENABLED` | Enables or disables background transfer processing |

Use sandbox credentials for development and configure production credentials only after the relevant provider approvals.

## Deployment

The intended production deployment setup uses:

- Render for API hosting.
- PostgreSQL for persistent database storage.
- Environment variables for application and provider configuration.
- Alembic for database migrations.

Production deployment requires valid production provider credentials, a secure application secret, a persistent PostgreSQL database, HTTPS, and the required provider approvals.

The automatic transfer worker should remain disabled until its production configuration and payment-provider permissions have been verified.

## Current Project Status

PaySplit is under active development.

The backend includes authentication, destination management, split rules, salary processing, ledger management, payment-provider integrations, transfer tracking, background processing, and automated tests.

Production deployment and live payment operations remain subject to final configuration, provider approval, and end-to-end verification.

## Author

**Abdullateef Basit**

- GitHub: https://github.com/ISBANZAF
- LinkedIn: https://www.linkedin.com/in/abdul-basit-96193030a/

## License

This project is currently under development. Licensing terms have not yet been specified.
