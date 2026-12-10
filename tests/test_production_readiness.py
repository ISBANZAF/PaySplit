
import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app


# ---------------------------------------------------------
# PRODUCTION CONFIGURATION VALIDATION
# ---------------------------------------------------------

def valid_production_settings():
    return {
        "app_env": "production",
        "secret_key": "a" * 64,
        "database_url": (
            "postgresql://user:password@localhost:5432/paysplit"
        ),
        "monnify_api_key": "test-api-key",
        "monnify_secret_key": "test-secret-key",
        "monnify_contract_code": "test-contract",
        "monnify_base_url": "https://api.monnify.com",
        "didit_api_key": "test-didit-key",
        "didit_workflow_id": "test-workflow",
        "didit_webhook_secret": "test-webhook-secret",
        "didit_environment": "production",
    }


def test_production_accepts_valid_configuration():
    settings = Settings(**valid_production_settings())

    assert settings.app_env == "production"
    assert settings.database_url.startswith("postgresql")
    assert settings.transfer_worker_enabled is False


def test_production_rejects_development_secret():
    config = valid_production_settings()
    config["secret_key"] = "development-only-change-me"

    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(**config)


def test_production_rejects_short_secret():
    config = valid_production_settings()
    config["secret_key"] = "short-secret"

    with pytest.raises(ValueError, match="SECRET_KEY"):
        Settings(**config)


def test_production_rejects_sqlite():
    config = valid_production_settings()
    config["database_url"] = "sqlite:///./paysplit.db"

    with pytest.raises(ValueError, match="SQLite"):
        Settings(**config)


def test_production_rejects_monnify_sandbox():
    config = valid_production_settings()
    config["monnify_base_url"] = (
        "https://sandbox.monnify.com"
    )

    with pytest.raises(ValueError, match="sandbox"):
        Settings(**config)


def test_production_rejects_missing_didit_credentials():
    config = valid_production_settings()
    config["didit_api_key"] = None

    with pytest.raises(ValueError, match="DIDIT_API_KEY"):
        Settings(**config)


def test_enabled_worker_requires_monnify_credentials():
    config = {
        "transfer_worker_enabled": True,
        "monnify_api_key": None,
        "monnify_secret_key": None,
        "monnify_contract_code": None,
        "monnify_source_account_number": None,
    }

    with pytest.raises(ValueError, match="MONNIFY_API_KEY"):
        Settings(**config)


# ---------------------------------------------------------
# HEALTH ENDPOINT
# ---------------------------------------------------------

def test_health_reports_worker_disabled(monkeypatch):
    monkeypatch.setattr(
        "app.main.settings.transfer_worker_enabled",
        False,
    )

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200

    data = response.json()

    assert data["status"] == "healthy"
    assert data["transfer_worker"]["enabled"] is False
    assert data["transfer_worker"]["running"] is False


# ---------------------------------------------------------
# WORKER LIFECYCLE
# ---------------------------------------------------------

def test_worker_starts_and_stops_cleanly(monkeypatch):
    state = {
        "started": False,
        "stopped": False,
    }

    async def fake_transfer_worker():
        state["started"] = True

        try:
            await asyncio.Event().wait()
        finally:
            state["stopped"] = True

    monkeypatch.setattr(
        "app.main.settings.transfer_worker_enabled",
        True,
    )

    monkeypatch.setattr(
        "app.main.transfer_worker",
        fake_transfer_worker,
    )

    with TestClient(app):
        worker_task = app.state.transfer_worker_task

        assert worker_task is not None
        assert worker_task.done() is False
        assert state["started"] is True
        assert state["stopped"] is False

    assert state["stopped"] is True
    assert worker_task.cancelled() is True
    assert app.state.transfer_worker_task is None
