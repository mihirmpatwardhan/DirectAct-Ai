"""
DirectAct-AI — FastAPI Application Entry Point
"""
import logging
import os
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.core.config import settings
from app.core.database import init_db
from app.api.router import api_router
from app.api.routes.websocket import router as ws_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan — runs setup on startup, teardown on shutdown."""
    # Startup
    logger.info(f"🚀 Starting {settings.app_name} v{settings.app_version}")
    settings.warn_weak_secrets()
    os.makedirs(os.path.dirname(settings.audit_log_path), exist_ok=True)
    os.makedirs(settings.screenshot_path, exist_ok=True)
    await init_db()
    from app.services import memory_hooks
    memory_hooks.install()
    logger.info("✅ Database initialized")
    logger.info(f"🌐 CORS origins: {settings.cors_origins}")
    logger.info(f"🤖 LLM provider: {settings.llm_provider}")
    # google-generativeai is expensive to import on Windows. Warm it in a
    # worker thread while the UI loads so the first chat does not look frozen.
    from app.services.llm_service import llm_service
    warmup_task = asyncio.create_task(llm_service.warm_up())
    # Desktop mode: read the installed applications once in the background (seconds on a typical PC) so the
    # first desktop task does not wait for it. The list is refreshed in the background when it gets old.
    from app.services.desktop import runtime as desktop_runtime
    apps_task = asyncio.create_task(desktop_runtime.prefetch())
    yield
    # Shutdown
    for t in (warmup_task, apps_task):
        if not t.done():
            t.cancel()
    # Persist any in-flight memory writes (bounded wait).
    from app.services.memory_service import memory_recorder
    try:
        await asyncio.wait_for(memory_recorder.flush(), timeout=10)
    except asyncio.TimeoutError:
        logger.warning("Memory flush timed out at shutdown")
    # Drop CDP connections only — Chrome windows, tabs and logins stay open.
    from app.services.browser_session import browser_sessions
    await browser_sessions.detach_all()
    logger.info(f"🛑 Shutting down {settings.app_name}")


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description=(
        "DirectAct-AI — Define. Direct. Done.\n\n"
        "AI Copilot for Browser Automation with Security-First Architecture."
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# Middleware
from app.core.security_headers import SecurityHeadersMiddleware  # noqa: E402
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(api_router)
app.include_router(ws_router)

# The built React app (production). Registered last so API and WebSocket routes win.
from pathlib import Path  # noqa: E402
from app.core.spa import default_dist_dir, mount_spa  # noqa: E402

if not (settings.serve_frontend and mount_spa(app, Path(settings.frontend_dist_dir) if settings.frontend_dist_dir
                                                  else default_dist_dir())):
    @app.get("/", tags=["root"])
    async def root():
        return {"app": settings.app_name, "status": "running", "health": "/api/v1/health"}
