
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import settings
from app.scheduler.jobs import transfer_worker

from app.routers.destinations import router as destinations_router
from app.routers.split_rules import router as split_rules_router
from app.routers.auth import router as auth_router
from app.routers.pay_cycles import router as pay_cycles_router
from app.routers.monnify import router as monnify_router
from app.routers.transfers import router as transfers_router

from app.routers.verification import (
    router as verification_router,
    webhook_router,
)


logger = logging.getLogger(__name__)


def log_worker_exit(task: asyncio.Task):
    """Log unexpected worker termination."""

    if task.cancelled():
        return

    try:
        exception = task.exception()
    except asyncio.CancelledError:
        return

    if exception:
        logger.error(
            "Transfer worker terminated unexpectedly.",
            exc_info=(
                type(exception),
                exception,
                exception.__traceback__,
            ),
        )
    else:
        logger.error(
            "Transfer worker stopped unexpectedly."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker_task = None

    app.state.transfer_worker_task = None

    if settings.transfer_worker_enabled:
        existing_task = app.state.transfer_worker_task

        if existing_task is not None and not existing_task.done():
            logger.warning(
                "Transfer worker is already running."
            )
        else:
            worker_task = asyncio.create_task(
                transfer_worker(),
                name="paysplit-transfer-worker",
            )

            worker_task.add_done_callback(log_worker_exit)

            app.state.transfer_worker_task = worker_task

            logger.info(
                "Automatic transfer processing is enabled."
            )
    else:
        logger.info(
            "Automatic transfer processing is disabled."
        )

    try:
        yield

    finally:
        if worker_task is not None:
            logger.info(
                "Stopping PaySplit transfer worker..."
            )

            worker_task.cancel()

            try:
                await worker_task

            except asyncio.CancelledError:
                logger.info(
                    "PaySplit transfer worker stopped cleanly."
                )

            except Exception:
                logger.exception(
                    "Error while stopping transfer worker."
                )

            finally:
                app.state.transfer_worker_task = None


app = FastAPI(
    title="PaySplit API",
    description="Backend API for automated salary distribution",
    version="0.1.0",
    lifespan=lifespan,
)


app.include_router(auth_router)
app.include_router(destinations_router)
app.include_router(split_rules_router)
app.include_router(pay_cycles_router)

app.include_router(verification_router)
app.include_router(webhook_router)

app.include_router(monnify_router)
app.include_router(transfers_router)


@app.get("/")
def home():
    return {
        "message": "Welcome to PaySplit API",
        "status": "running",
    }


@app.get("/health")
def health():
    worker_task = getattr(
        app.state,
        "transfer_worker_task",
        None,
    )

    return {
        "status": "healthy",
        "transfer_worker": {
            "enabled": settings.transfer_worker_enabled,
            "running": (
                worker_task is not None
                and not worker_task.done()
            ),
        },
    }
