"""FastAPI application factory.

Startup creates the HTTP app and CORS policy only. It does not open a database
connection, create tables, or run Alembic.
"""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.sessions import SessionMiddleware

from app.api.auth import register_oidc
from app.api.phase10i import router as phase10i_router
from app.api.router import api_router
from app.core.config import Settings, get_settings
from app.db.session import assert_startup_will_not_migrate
from app.services.target_execution_runtime import (
    TargetExecutionRuntimeConfigurationError,
    build_target_execution_runtime,
)


def create_app(
    settings: Settings | None = None,
    *,
    execution_runtime_factory=build_target_execution_runtime,
) -> FastAPI:
    active_settings = settings or get_settings()
    assert_startup_will_not_migrate(active_settings)

    app = FastAPI(
        title=active_settings.app_name,
        version="0.1.0",
        summary="SchemaPilot migration workspace. Target execution is disabled.",
        docs_url=None if active_settings.authentication_available else "/docs",
        redoc_url=None if active_settings.authentication_available else "/redoc",
        openapi_url=None if active_settings.authentication_available else "/openapi.json",
    )
    app.state.settings = active_settings
    # Populated only by trusted server bootstrap when execution has been
    # explicitly provisioned. Normal application startup leaves it absent/off.
    app.state.target_execution_runtime = None
    app.state.target_execution_runtime_error = None
    if active_settings.target_execution_enabled:
        if not active_settings.authentication_available:
            app.state.target_execution_runtime_error = "authentication_unavailable"
        else:
            try:
                # Each app instance receives its own runtime and engine. No module
                # global is mutated or shared between applications or tests.
                app.state.target_execution_runtime = execution_runtime_factory(active_settings)
            except TargetExecutionRuntimeConfigurationError as exc:
                app.state.target_execution_runtime_error = exc.code
    app.state.oidc_oauth = register_oidc(active_settings)
    if active_settings.authentication_available:
        session_secret = active_settings.auth_session_secret
        if active_settings.auth_session_secret_file:
            session_secret = _read_session_secret(active_settings.auth_session_secret_file)
        if not session_secret or len(session_secret) < 32:
            raise RuntimeError("authentication session credentials are unavailable")
        app.add_middleware(
            SessionMiddleware,
            secret_key=session_secret,
            session_cookie="schemapilot_session",
            max_age=8 * 60 * 60,
            same_site="lax",
            https_only=active_settings.auth_cookie_secure,
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=active_settings.cors_origin_list,
        allow_credentials=active_settings.authentication_available,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Accept", "Content-Type", "X-CSRF-Token"],
    )
    app.include_router(api_router, prefix=active_settings.api_v1_prefix)
    if active_settings.phase10i_integration_test:
        app.include_router(phase10i_router, prefix=active_settings.api_v1_prefix)

    @app.exception_handler(RequestValidationError)
    async def reject_malformed_request(
        _request: Request,
        _exc: RequestValidationError,
    ) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": {"error": "malformed_request"}})

    return app


def _read_session_secret(path: str) -> str:
    from pathlib import Path

    try:
        value = Path(path).read_text(encoding="ascii")
    except (OSError, UnicodeError):
        raise RuntimeError("authentication session credentials are unavailable") from None
    if "\n" in value or "\r" in value or len(value) > 1024:
        raise RuntimeError("authentication session credentials are unavailable")
    return value


app = create_app()
