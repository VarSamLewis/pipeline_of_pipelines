"""Database connection construction, independent of business operations."""

from __future__ import annotations

from typing import Any

from config import get_settings
from sqlalchemy import Engine, event
from sqlmodel import Session, create_engine

APPLICATION_SCHEMA = "pipeline"
_engine: Engine | None = None


def get_engine(database_url: str | None = None) -> Engine:
    """Return the application's pooled engine."""
    global _engine
    if _engine is None:
        _engine = create_engine(
            database_url or get_settings().database_url,
            execution_options={"schema_translate_map": {None: APPLICATION_SCHEMA}},
        )
        event.listen(_engine, "connect", _set_application_search_path)
    return _engine


def _set_application_search_path(dbapi_connection: Any, _: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"SET search_path TO {APPLICATION_SCHEMA}, public")
        dbapi_connection.commit()
    finally:
        cursor.close()


def get_session(engine: Engine | None = None) -> Session:
    """Construct a session; its caller owns commit/rollback and lifetime."""
    return Session(engine if engine is not None else get_engine())
