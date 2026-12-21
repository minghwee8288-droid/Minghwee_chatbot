"""FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__, forwarded
from app.api.admin import router as admin_router
from app.api.health import router as health_router
from app.api.webhook import debouncer
from app.api.webhook import router as webhook_router
from app.config import settings
from app.graph.graph import close_graph, init_graph
from app.whapi.client import whapi

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info("Starting Ming Hwee chatbot %s (%s)", __version__, settings.environment)

    missing = [
        name
        for name, value in (
            ("SUPABASE_URL", settings.supabase_url),
            ("SUPABASE_SERVICE_ROLE_KEY", settings.supabase_service_role_key),
            ("WHAPI_API_TOKEN", settings.whapi_api_token),
            ("OPENROUTER_API_KEY", settings.openrouter_api_key),
            # Either EMBEDDING_API_KEY or OPENAI_API_KEY, depending on whether
            # embeddings go through OpenRouter or straight to OpenAI.
            ("EMBEDDING_API_KEY/OPENAI_API_KEY", settings.resolved_embedding_key),
            ("TENANT_ID", settings.tenant_id),
        )
        if not value
    ]
    if missing:
        message = f"Missing required environment variables: {', '.join(missing)}"
        if settings.is_production:
            raise RuntimeError(message)
        logger.warning("%s — the bot will not work end to end", message)

    if settings.gate_enabled:
        logger.info(
            "Safety gate ON — the bot will only reply to %s. Every other client "
            "conversation is left to the portal.",
            ", ".join(sorted(settings.allowed_numbers)) or "(no valid numbers — nobody)",
        )
    else:
        logger.warning(
            "Safety gate OFF (BOT_ALLOWED_NUMBERS is empty) — the bot will reply to "
            "EVERY client on this WhatsApp number."
        )
    logger.info("Forwarded headers are believed only from %s", forwarded.allowed_ips())
    # ADLC: the model id is logged so a deploy can be checked against the eval
    # set that was run, and an alias that changes underneath us is refused in
    # production (CLAUDE.md section 7: changing the model = run the eval first).
    logger.info("LLM model: %s (reasoning=%s, embeddings=%s)", settings.openrouter_model,
                settings.llm_reasoning, settings.embedding_model)
    if not settings.model_is_pinned:
        message = (f"OPENROUTER_MODEL={settings.openrouter_model!r} is not a pinned version id "
                   "(an alias such as ~…-latest can change without a deploy)")
        if settings.is_production:
            raise RuntimeError(message)
        logger.warning(message)
    logger.info("Event log (cb_bot_events): %s; monitoring API: %s",
                "on" if settings.monitor_events_enabled else "off",
                "registered" if settings.monitor_api_key else "off (MONITOR_API_KEY empty)")

    await init_graph()

    # ADLC: the startup event, after the graph is up, so a dashboard can see
    # every restart with its version and model.
    from app.services import monitor_events

    monitor_events.record(monitor_events.STARTUP, reason="process started",
                          details={"version": __version__, "model": settings.openrouter_model,
                                   "environment": settings.environment})

    # Off by default (app/services/recovery.py). Started here so "until" is
    # taken before the first live request, and not awaited, so a slow turn does
    # not hold up the port opening.
    recovery_task = None
    if settings.startup_recovery_scan:
        from app.services import recovery

        recovery_task = asyncio.create_task(recovery.run(datetime.now(timezone.utc)))

    # What was said on phone calls (app/services/call_context.py). Off by default.
    call_task = None
    if settings.call_context_enabled:
        from app.services import call_context

        call_task = asyncio.create_task(call_context.run_forever())

    yield

    logger.info("Shutting down")
    if call_task is not None:
        call_task.cancel()
    if recovery_task is not None and not recovery_task.done():
        recovery_task.cancel()
    await debouncer.shutdown()
    await whapi.close()
    await close_graph()


async def root() -> dict[str, str]:
    return {"service": "minghwee-chatbot", "version": __version__}


def create_app() -> FastAPI:
    """Build the app from the current settings.

    A function rather than module-level code so selfcheck_kb_prep.py can build
    it with the preview secret set and unset and check what each exposes.
    """
    docs = settings.enable_api_docs
    application = FastAPI(
        title="Ming Hwee WhatsApp Chatbot",
        description="WhatsApp assistant for Ming Hwee Employment Agency (MOM Licence 12C6072)",
        version=__version__,
        lifespan=lifespan,
        # Off unless ENABLE_API_DOCS=true: they list every route (§9.33).
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.include_router(health_router)
    application.include_router(webhook_router)
    # With no secret the preview route does not exist at all: 404 whatever the
    # body, and nothing in the schema. Checking the key inside the handler was
    # not enough - FastAPI validated the body first, so a bodiless POST
    # answered 422 and confirmed the route was there (§9.32).
    if settings.admin_preview_secret:
        application.include_router(admin_router)
    # POST /internal/suggest (Smart Inbox reply drafts, read-only): registered
    # only when SUGGEST_SECRET is set, like the preview route above.
    import os
    if os.environ.get("SUGGEST_SECRET"):
        from app.suggest.router import router as suggest_router
        application.include_router(suggest_router)
    # GET /internal/monitor/* (the dashboard's read-only API): registered only when
    # MONITOR_API_KEY is set, like the two routes above.
    if settings.monitor_api_key:
        from app.monitor.router import router as monitor_router
        application.include_router(monitor_router)
    application.add_api_route("/", root, methods=["GET"])
    return application


app = create_app()
