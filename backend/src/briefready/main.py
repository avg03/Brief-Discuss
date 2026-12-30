"""FastAPI entry point."""

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import os

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from briefready.api.auth import (
    invalid_credentials, require_invited_workspace, require_project_account, require_shared_account,
    router as auth_router,
)
from briefready.api.common import engine
from briefready.api.projects import router as projects_router
from briefready.api.conversation import router as conversation_router
from briefready.api.speech import router as speech_router
from briefready.api.living_brief import router as living_brief_router
from briefready.api.recommendations import router as recommendations_router
from briefready.api.requirements import router as requirements_router
from briefready.api.extraction import router as extraction_router
from briefready.api.briefs import router as briefs_router
from briefready.api.questions import router as questions_router
from briefready.api.simulation import router as simulation_router
from briefready.api.secondary import router as secondary_router
from briefready.api.quality import router as quality_router
from briefready.api.delivery import router as delivery_router
from briefready.api.shares import owner_router as owner_shares_router, public_router as public_shares_router
from briefready.config import cors_allowed_origins, load_settings
from briefready.input_screening import InputScreeningError
from briefready.public_trial import TrialUnavailable
from briefready.trial_cleanup import purge_expired_trial_projects

logger = logging.getLogger(__name__)


async def sweep_trial_projects() -> None:
    while True:
        try:
            count = await run_in_threadpool(purge_expired_trial_projects, engine())
            if count:
                logger.info("public_trial_projects_expired count=%d", count)
        except (SQLAlchemyError, HTTPException, RuntimeError, ValueError) as exc:
            logger.warning("public_trial_cleanup_failed type=%s", type(exc).__name__)
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Keep sweeping past trial projects when public admission is switched off.
    task = asyncio.create_task(sweep_trial_projects()) if os.getenv("DATABASE_URL") else None
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

def health() -> dict[str, str]:
    """Report that the API process is available, without claiming service readiness."""
    return {"status": "ok"}


def create_app() -> CORSMiddleware:
    load_settings()
    api = FastAPI(title="BriefReady API", version="0.1.0", openapi_url=None, lifespan=lifespan)

    @api.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if request.url.path.rstrip("/") == "/api/auth/login":
            return await http_exception_handler(request, invalid_credentials())
        details = [{key: item[key] for key in ("loc", "type", "msg")} for item in error.errors()]
        return JSONResponse({"detail": details}, status_code=422, headers={"Cache-Control": "no-store"})

    @api.exception_handler(TrialUnavailable)
    @api.exception_handler(InputScreeningError)
    async def input_gate_error(_: Request, error: TrialUnavailable | InputScreeningError):
        return JSONResponse({"detail": {"code": error.code, "message": str(error)}}, status_code=error.status,
                            headers={"Cache-Control": "no-store"})

    for router in (projects_router, requirements_router, extraction_router, briefs_router, questions_router,
                   simulation_router, secondary_router, quality_router,
                   conversation_router, living_brief_router, recommendations_router):
        api.include_router(router, dependencies=[Depends(require_project_account)])
    for router in (owner_shares_router, speech_router, delivery_router):
        api.include_router(router, dependencies=[Depends(require_project_account), Depends(require_invited_workspace)])
    api.include_router(public_shares_router, dependencies=[Depends(require_shared_account)])
    api.include_router(auth_router)
    api.add_api_route("/api/health", health, methods=["GET"])

    return CORSMiddleware(
        api,
        allow_origins=cors_allowed_origins(),
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Project-Token", "X-Share-Token"],
        expose_headers=["Content-Disposition", "Retry-After"],
    )


app = create_app()

