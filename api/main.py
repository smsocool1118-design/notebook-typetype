# Load environment variables
from dotenv import load_dotenv

load_dotenv()

import asyncio
import io
import json
import os
import re
import time
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.auth import (
    JWTAuthMiddleware,
    PasswordAuthMiddleware,
    TenantContextMiddleware,
    get_auth_mode,
)
from api.routers import (
    auth,
    chat,
    config,
    context,
    credentials,
    embedding,
    embedding_rebuild,
    episode_profiles,
    insights,
    languages,
    models,
    notebooks,
    notes,
    podcasts,
    search,
    settings,
    source_chat,
    sources,
    speaker_profiles,
    transformations,
)
from api.routers import commands as commands_router
from open_notebook.ai.models import Model, model_manager
from open_notebook.database.async_migrate import AsyncMigrationManager
from open_notebook.database.backup import (
    create_manual_backup,
    create_pre_migration_backup,
    list_backups,
)
from open_notebook.database.repository import (
    close_database_pool,
    initialize_database_pool,
    repo_query,
)
from open_notebook.exceptions import (
    AuthenticationError,
    ConfigurationError,
    ExternalServiceError,
    InvalidInputError,
    NetworkError,
    NotFoundError,
    OpenNotebookError,
    RateLimitError,
)
from open_notebook.utils.encryption import get_secret_from_env


def _parse_cors_origins(raw: str) -> list[str]:
    """Parse CORS_ORIGINS env value into a list of origins."""
    value = raw.strip()
    if value == "*":
        return ["*"]
    return [origin.strip() for origin in value.split(",") if origin.strip()]


# Parsed once at module load; CORS_ORIGINS changes require a restart.
_cors_origins_raw = os.getenv("CORS_ORIGINS")
CORS_ALLOWED_ORIGINS = _parse_cors_origins(_cors_origins_raw or "*")
CORS_IS_DEFAULT_WILDCARD = _cors_origins_raw is None


def _cors_headers(request: Request) -> dict[str, str]:
    """
    Build CORS headers for error responses.

    Mirrors Starlette CORSMiddleware behavior: reflects the request Origin
    when the origin is allowed (or when wildcard is configured, since
    browsers reject `Access-Control-Allow-Origin: *` combined with
    credentials). Omits `Access-Control-Allow-Origin` for disallowed
    origins so the browser blocks the error body from leaking cross-origin.
    """
    origin = request.headers.get("origin")
    headers: dict[str, str] = {
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Methods": "*",
        "Access-Control-Allow-Headers": "*",
    }

    if origin and ("*" in CORS_ALLOWED_ORIGINS or origin in CORS_ALLOWED_ORIGINS):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Vary"] = "Origin"

    return headers


# Import commands to register them in the API process
try:
    logger.info("Commands imported in API process")
except Exception as e:
    logger.error(f"Failed to import commands in API process: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan event handler for the FastAPI application.
    Runs database migrations automatically on startup.
    """
    # Startup: Security checks
    logger.info("Starting API initialization...")

    await initialize_database_pool()

    # Security check: Encryption key
    if not get_secret_from_env("OPEN_NOTEBOOK_ENCRYPTION_KEY"):
        logger.warning(
            "OPEN_NOTEBOOK_ENCRYPTION_KEY not set. "
            "API key encryption will fail until this is configured. "
            "Set OPEN_NOTEBOOK_ENCRYPTION_KEY to any secret string."
        )

    # Run database migrations

    try:
        migration_manager = AsyncMigrationManager()
        current_version = await migration_manager.get_current_version()
        logger.info(f"Current database version: {current_version}")

        if await migration_manager.needs_migration():
            logger.warning("Database migrations are pending. Running migrations...")
            backup_path = await create_pre_migration_backup(
                current_version,
                migration_manager.latest_version,
            )
            logger.info(f"Created pre-migration backup at {backup_path}")
            await migration_manager.run_migration_up()
            new_version = await migration_manager.get_current_version()
            logger.success(
                f"Migrations completed successfully. Database is now at version {new_version}"
            )
        else:
            logger.info(
                "Database is already at the latest version. No migrations needed."
            )
    except Exception as e:
        logger.error(f"CRITICAL: Database migration failed: {str(e)}")
        logger.exception(e)
        # Fail fast - don't start the API with an outdated database schema
        raise RuntimeError(f"Failed to run database migrations: {str(e)}") from e

    # Run podcast profile data migration (legacy strings -> Model registry)
    try:
        from open_notebook.podcasts.migration import migrate_podcast_profiles

        await migrate_podcast_profiles()
    except Exception as e:
        logger.warning(f"Podcast profile migration encountered errors: {e}")
        # Non-fatal: profiles can be migrated manually via UI

    # Preload managed (cloud-service) model config from config/models.yaml.
    # When present, the app runs in managed mode: models are configured by the
    # operator and end users never touch model settings. Absence is fine — the
    # app falls back to the original database-based configuration.
    try:
        from open_notebook.ai.model_config import ModelConfigProvider

        provider = ModelConfigProvider.get_instance()
        if provider.is_available():
            logger.success(
                f"Managed model mode enabled: tiers={provider.list_tiers()}, "
                f"default='{provider.get_default_tier()}'. "
                f"Users will not see model configuration UI."
            )
        else:
            logger.info(
                "Managed model mode disabled (no config/models.yaml). "
                "Using database-based model configuration."
            )
    except Exception as e:
        logger.warning(f"Could not load managed model config: {e}")

    from open_notebook.graphs.chat import ensure_chat_graph_ready
    from open_notebook.graphs.source_chat import ensure_source_chat_graph_ready

    await ensure_chat_graph_ready()
    await ensure_source_chat_graph_ready()

    logger.success("API initialization completed successfully")

    try:
        yield
    finally:
        from open_notebook.graphs.chat import close_chat_graph
        from open_notebook.graphs.source_chat import close_source_chat_graph

        await close_source_chat_graph()
        await close_chat_graph()
        await close_database_pool()
        logger.info("API shutdown complete")


app = FastAPI(
    title="Open Notebook API",
    description="API for Open Notebook - Research Assistant",
    lifespan=lifespan,
)

if CORS_IS_DEFAULT_WILDCARD:
    logger.warning(
        "CORS_ORIGINS is not set - API accepts cross-origin requests from any "
        "origin (default: '*'). For production deployments, set CORS_ORIGINS to "
        "your frontend origin(s), e.g. "
        "CORS_ORIGINS=https://notebook.example.com"
    )
else:
    logger.info(f"CORS allowed origins: {CORS_ALLOWED_ORIGINS}")

# --- Auth middleware: pick based on AUTH_MODE env var ---------------------
#   none     (default): no auth (single-user / local dev)
#   password:          legacy deployment password (OPEN_NOTEBOOK_PASSWORD)
#   jwt:               multi-tenant cloud-service mode (email+password → JWT)
_auth_mode = get_auth_mode()
if _auth_mode in {"password", "jwt"} and "*" in CORS_ALLOWED_ORIGINS:
    if _cors_origins_raw == "*":
        raise RuntimeError(
            "CORS_ORIGINS='*' is not allowed when authentication is enabled"
        )
    frontend_origin = os.getenv("FRONTEND_URL", "http://127.0.0.1:3000").rstrip("/")
    CORS_ALLOWED_ORIGINS = [
        frontend_origin,
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    CORS_ALLOWED_ORIGINS = list(dict.fromkeys(CORS_ALLOWED_ORIGINS))
    CORS_IS_DEFAULT_WILDCARD = False
    logger.warning(
        "Authentication is enabled and CORS_ORIGINS is unset; restricting "
        f"cross-origin access to {CORS_ALLOWED_ORIGINS}"
    )
_auth_excluded_paths = [
    "/",
    "/health",
    "/health/live",
    "/health/ready",
    "/docs",
    "/openapi.json",
    "/redoc",
    "/api/auth/status",
    "/api/config",
]

if _auth_mode == "jwt":
    # Multi-tenant: also expose register/login publicly.
    _auth_excluded_paths += ["/api/auth/login", "/api/auth/register"]
    import os

    if not os.environ.get("JWT_SECRET_KEY"):
        logger.warning(
            "AUTH_MODE=jwt but JWT_SECRET_KEY is not set. "
            "Generate one with: openssl rand -hex 32"
        )
    # Middleware execution order is the REVERSE of registration order in
    # Starlette. We register TenantContext first so it runs LAST (after
    # JWTAuthMiddleware has set request.state.user_id).
    app.add_middleware(TenantContextMiddleware)
    app.add_middleware(JWTAuthMiddleware, excluded_paths=_auth_excluded_paths)
    logger.info("Auth mode: jwt (multi-tenant). User login required.")
elif _auth_mode == "password":
    app.add_middleware(
        PasswordAuthMiddleware, excluded_paths=_auth_excluded_paths
    )
    logger.info("Auth mode: password (deployment-level).")
else:
    # Still register PasswordAuthMiddleware: it no-ops when no password is set.
    app.add_middleware(
        PasswordAuthMiddleware, excluded_paths=_auth_excluded_paths
    )
    logger.info("Auth mode: none (single-user / local dev).")

# Add CORS middleware last (so it processes first)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Custom exception handler to ensure CORS headers are included in error responses
# This helps when errors occur before the CORS middleware can process them
def _error_content(error_code: str, detail: object, **params: object) -> dict:
    return {
        "detail": str(detail),
        "error_code": error_code,
        "params": params,
    }


@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """
    Custom exception handler that ensures CORS headers are included in error responses.
    This is particularly important for 413 (Payload Too Large) errors during file uploads.

    Note: If a reverse proxy (nginx, traefik) returns 413 before the request reaches
    FastAPI, this handler won't be called. In that case, configure your reverse proxy
    to add CORS headers to error responses.
    """
    status_codes = {
        400: "invalid_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        409: "conflict",
        413: "payload_too_large",
        422: "validation_failed",
        429: "rate_limited",
        500: "internal_error",
        502: "external_service_error",
        503: "service_unavailable",
    }
    if isinstance(exc.detail, dict) and exc.detail.get("error_code"):
        content = exc.detail
    else:
        content = _error_content(
            status_codes.get(exc.status_code, f"http_{exc.status_code}"), exc.detail
        )
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
        headers={**(exc.headers or {}), **_cors_headers(request)},
    )


@app.exception_handler(NotFoundError)
async def not_found_error_handler(request: Request, exc: NotFoundError):
    return JSONResponse(
        status_code=404,
        content=_error_content("not_found", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(InvalidInputError)
async def invalid_input_error_handler(request: Request, exc: InvalidInputError):
    return JSONResponse(
        status_code=400,
        content=_error_content("invalid_input", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(AuthenticationError)
async def authentication_error_handler(request: Request, exc: AuthenticationError):
    return JSONResponse(
        status_code=401,
        content=_error_content("authentication_failed", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(RateLimitError)
async def rate_limit_error_handler(request: Request, exc: RateLimitError):
    return JSONResponse(
        status_code=429,
        content=_error_content("rate_limited", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(ConfigurationError)
async def configuration_error_handler(request: Request, exc: ConfigurationError):
    return JSONResponse(
        status_code=422,
        content=_error_content("configuration_error", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(NetworkError)
async def network_error_handler(request: Request, exc: NetworkError):
    return JSONResponse(
        status_code=502,
        content=_error_content("network_error", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(ExternalServiceError)
async def external_service_error_handler(request: Request, exc: ExternalServiceError):
    return JSONResponse(
        status_code=502,
        content=_error_content("external_service_error", exc),
        headers=_cors_headers(request),
    )


@app.exception_handler(OpenNotebookError)
async def open_notebook_error_handler(request: Request, exc: OpenNotebookError):
    return JSONResponse(
        status_code=500,
        content=_error_content("internal_error", exc),
        headers=_cors_headers(request),
    )


# Include routers
app.include_router(auth.router, prefix="/api", tags=["auth"])
app.include_router(config.router, prefix="/api", tags=["config"])
app.include_router(notebooks.router, prefix="/api", tags=["notebooks"])
app.include_router(search.router, prefix="/api", tags=["search"])
app.include_router(models.router, prefix="/api", tags=["models"])
app.include_router(transformations.router, prefix="/api", tags=["transformations"])
app.include_router(notes.router, prefix="/api", tags=["notes"])
app.include_router(embedding.router, prefix="/api", tags=["embedding"])
app.include_router(
    embedding_rebuild.router, prefix="/api/embeddings", tags=["embeddings"]
)
app.include_router(settings.router, prefix="/api", tags=["settings"])
app.include_router(context.router, prefix="/api", tags=["context"])
app.include_router(sources.router, prefix="/api", tags=["sources"])
app.include_router(insights.router, prefix="/api", tags=["insights"])
app.include_router(commands_router.router, prefix="/api", tags=["commands"])
app.include_router(podcasts.router, prefix="/api", tags=["podcasts"])
app.include_router(episode_profiles.router, prefix="/api", tags=["episode-profiles"])
app.include_router(speaker_profiles.router, prefix="/api", tags=["speaker-profiles"])
app.include_router(chat.router, prefix="/api", tags=["chat"])
app.include_router(source_chat.router, prefix="/api", tags=["source-chat"])
app.include_router(credentials.router, prefix="/api", tags=["credentials"])
app.include_router(languages.router, prefix="/api", tags=["languages"])


_model_health_cache: dict = {"checked_at": 0.0, "value": None}


async def _get_model_health() -> dict:
    now = time.monotonic()
    cached = _model_health_cache.get("value")
    if cached and now - float(_model_health_cache["checked_at"]) < 30:
        return cached

    defaults = await model_manager.get_defaults()
    slots = {
        "chat": defaults.default_chat_model,
        "large_context": defaults.large_context_model,
        "embedding": defaults.default_embedding_model,
        "speech_to_text": defaults.default_speech_to_text_model,
        "text_to_speech": defaults.default_text_to_speech_model,
    }
    checked_at = datetime.now(timezone.utc).isoformat()
    details: dict[str, dict] = {}
    for slot, model_id in slots.items():
        if not model_id:
            details[slot] = {
                "status": "not_configured",
                "model_id": None,
                "last_checked_at": checked_at,
                "fault": "default_model_missing",
            }
            continue
        try:
            model = await Model.get(str(model_id))
            details[slot] = {
                "status": "ready",
                "model_id": str(model_id),
                "name": model.name,
                "provider": model.provider,
                "last_checked_at": checked_at,
                "fault": None,
            }
        except Exception as exc:
            details[slot] = {
                "status": "unavailable",
                "model_id": str(model_id),
                "last_checked_at": checked_at,
                "fault": type(exc).__name__,
            }

    required_ready = all(
        details[slot]["status"] == "ready" for slot in ("chat", "embedding")
    )
    value = {
        "status": "ready" if required_ready else "degraded",
        "configured": {
            slot: detail["status"] == "ready" for slot, detail in details.items()
        },
        "details": details,
        "last_checked_at": checked_at,
        "cache_ttl_seconds": 30,
    }
    _model_health_cache.update({"checked_at": now, "value": value})
    return value


@app.get("/")
async def root():
    return {"message": "Open Notebook API is running"}


@app.get("/health")
async def health():
    """Lightweight liveness probe.

    Kept cheap on purpose: load balancers, container healthchecks and the
    documented connectivity check (`curl .../health` → {"status": "ok"}) hit
    this frequently, so it must not touch the database or probe models. Use
    `/health/ready` for the full readiness report (DB, migrations, worker,
    models).
    """
    return {"status": "ok"}


@app.get("/health/live")
async def liveness():
    return {"status": "alive"}


async def _system_status() -> dict:
    database = {"status": "unavailable"}
    migrations = {"status": "unknown"}
    worker = {"status": "unavailable", "heartbeat_at": None}
    models = {"status": "degraded", "configured": {}}

    try:
        await asyncio.wait_for(repo_query("RETURN true"), timeout=2)
        database = {"status": "ready"}

        manager = AsyncMigrationManager()
        current = await manager.get_current_version()
        migrations = {
            "status": "ready" if current == manager.latest_version else "pending",
            "current": current,
            "latest": manager.latest_version,
        }

        heartbeat_rows = await repo_query("SELECT * FROM system_runtime:worker")
        if heartbeat_rows:
            heartbeat_at = heartbeat_rows[0].get("heartbeat_at")
            parsed = heartbeat_at
            if isinstance(parsed, str):
                parsed = datetime.fromisoformat(parsed.replace("Z", "+00:00"))
            age = (
                (datetime.now(timezone.utc) - parsed).total_seconds()
                if isinstance(parsed, datetime)
                else None
            )
            worker = {
                "status": "ready" if age is not None and age <= 15 else "stale",
                "heartbeat_at": str(heartbeat_at),
                "age_seconds": round(age, 1) if age is not None else None,
            }

        models = await _get_model_health()
    except Exception as exc:
        database = {"status": "unavailable", "error": type(exc).__name__}

    ready = all(
        component.get("status") == "ready"
        for component in (database, migrations, worker)
    )
    return {
        "status": "ready" if ready else "degraded",
        "database": database,
        "migrations": migrations,
        "worker": worker,
        "models": models,
    }


@app.get("/health/ready")
async def readiness():
    return await _system_status()


def require_system_admin(request: Request) -> None:
    """Gate operational endpoints (status/backups/diagnostics).

    In jwt (multi-tenant) mode these expose cross-tenant operational data —
    worker/DB health, backups, and redacted server logs — so restrict them to
    an ADMIN_EMAILS member. In single-tenant modes (none/password) the whole
    deployment is a single operator, so access stays open.
    """
    if get_auth_mode() != "jwt":
        return
    email = (getattr(request.state, "user_email", None) or "").lower()
    admin_emails = os.environ.get("ADMIN_EMAILS", "")
    admin_set = {e.strip().lower() for e in admin_emails.split(",") if e.strip()}
    if not email or email not in admin_set:
        raise HTTPException(status_code=403, detail="Admin privileges required.")


@app.get("/api/system/status")
async def system_status(_: None = Depends(require_system_admin)):
    return await _system_status()


@app.get("/api/system/backups")
async def system_backups(_: None = Depends(require_system_admin)):
    return {"backups": list_backups()}


@app.post("/api/system/backups")
async def create_system_backup(_: None = Depends(require_system_admin)):
    backup_path = await create_manual_backup()
    return {"status": "completed", "backup_id": backup_path.name}


def _redact_diagnostic_text(value: str) -> str:
    patterns = (
        (r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"']+", r"\1[REDACTED]"),
        (r"(?i)(api[_-]?key\s*[:=]\s*)[^\s\"']+", r"\1[REDACTED]"),
        (r"\bsk-[A-Za-z0-9_-]{12,}\b", "[REDACTED_API_KEY]"),
    )
    for pattern, replacement in patterns:
        value = re.sub(pattern, replacement, value)
    return value


@app.get("/api/system/diagnostics")
async def system_diagnostics(_: None = Depends(require_system_admin)):
    """Return a secret-scrubbed support bundle without user document data."""
    status = await _system_status()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "system-status.json",
            json.dumps(status, ensure_ascii=True, indent=2, default=str),
        )
        archive.writestr(
            "environment.json",
            json.dumps(
                {
                    "auth_mode": get_auth_mode(),
                    "surreal_endpoint": re.sub(
                        r"//[^/@]+@", "//[REDACTED]@", os.getenv("SURREAL_URL", "")
                    ),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                },
                ensure_ascii=True,
                indent=2,
            ),
        )
        log_root = Path(__file__).resolve().parent.parent / "logs"
        for log_path in sorted(log_root.glob("*.log")):
            try:
                lines = log_path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()[-200:]
                archive.writestr(
                    f"logs/{log_path.name}",
                    _redact_diagnostic_text("\n".join(lines)),
                )
            except OSError:
                continue
    return Response(
        payload.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": "attachment; filename=open-notebook-diagnostics.zip"
        },
    )
