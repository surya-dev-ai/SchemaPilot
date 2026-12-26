"""Explicit schema bootstrap for the disposable Phase 10I application database."""

from __future__ import annotations

from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.session import create_app_engine
from app.services.workflow_store import create_tables


def main() -> None:
    settings = get_settings()
    if (
        not settings.phase10i_integration_test
        or settings.target_execution_enabled
        or settings.allow_app_migrations
    ):
        raise SystemExit("Phase 10I application bootstrap safety checks failed.")
    app_url = make_url(settings.app_database_url or "")
    if (
        app_url.host != "phase10i-app-db"
        or app_url.port != 5432
        or app_url.database != "schemapilot_phase10i_app"
    ):
        raise SystemExit("Refusing to initialize an unapproved application database.")
    engine = create_app_engine(settings)
    try:
        create_tables(engine)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
