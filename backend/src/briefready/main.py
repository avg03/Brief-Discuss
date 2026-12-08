"""FastAPI entry point."""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from briefready.api.projects import router as projects_router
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
    api = FastAPI(title="BriefReady API", version="0.1.0")
    for router in (projects_router, requirements_router, extraction_router, briefs_router, questions_router,
                   simulation_router, secondary_router, quality_router, delivery_router, owner_shares_router,
                   public_shares_router):
        api.include_router(router)
    api.add_api_route("/api/health", health, methods=["GET"])

    return CORSMiddleware(
        api,
        allow_origins=cors_allowed_origins(),
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Share-Token"],
        expose_headers=["Content-Disposition"],
    )


app = create_app()

