"""FastAPI entry point."""

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from briefready.api.auth import (
    invalid_credentials, require_private_account, require_project_account, require_shared_account, router as auth_router,
)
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

def health() -> dict[str, str]:
    """Report that the API process is available, without claiming service readiness."""
    return {"status": "ok"}


def create_app() -> CORSMiddleware:
    load_settings()
    api = FastAPI(title="BriefReady API", version="0.1.0", openapi_url=None)

    @api.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if request.url.path.rstrip("/") == "/api/auth/login":
            return await http_exception_handler(request, invalid_credentials())
        return await request_validation_exception_handler(request, error)

    for router in (projects_router, requirements_router, extraction_router, briefs_router, questions_router,
                   simulation_router, secondary_router, quality_router, owner_shares_router,
                   conversation_router, speech_router, living_brief_router, recommendations_router):
        api.include_router(router, dependencies=[Depends(require_project_account)])
    api.include_router(delivery_router, dependencies=[Depends(require_project_account), Depends(require_private_account)])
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

