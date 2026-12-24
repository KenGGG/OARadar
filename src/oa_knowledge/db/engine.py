from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError
import sqlite3
import time


def sqlite_busy(exc: OperationalError) -> bool:
    code = getattr(exc.orig, "sqlite_errorcode", None)
    return code is not None and (code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def schema_revision(engine: Engine) -> str | None:
    """Read the schema used at worker startup without applying migrations."""
    with engine.connect() as connection:
        if connection.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'").scalar():
            return connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
    return None


def begin_immediate(session: Session, *, timeout: float = 60) -> None:
    """Retry only acquisition of a writer, before any business writes occur."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            session.connection().exec_driver_sql('BEGIN IMMEDIATE')
            return
        except OperationalError as exc:
            session.rollback()
            if not sqlite_busy(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))


def acquire_claim_writer(session: Session) -> bool:
    """Yield after prolonged contention. Never replay a transaction or job body."""
    try:
        begin_immediate(session, timeout=15)
    except OperationalError as exc:
        if not sqlite_busy(exc):
            raise
        return False
    return True


def create_readonly_engine(path: Path) -> Engine:
    """Open an existing SQLite archive without creating or migrating it."""
    uri = path.resolve().as_uri() + "?mode=ro"
    return create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True, timeout=15.0))


def create_db_engine(path: Path) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{path}", future=True)
    wal_initialized = False

    @event.listens_for(engine, "savepoint")
    def ensure_outer_transaction(connection, _name) -> None:
        # sqlite3 defers BEGIN until DML. Releasing a first SAVEPOINT would
        # otherwise commit the database before the outer publication decides.
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")

    @event.listens_for(engine, "connect")
    def configure_sqlite(dbapi_connection, _record) -> None:
        nonlocal wal_initialized
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        if not wal_initialized:
            cursor.execute("PRAGMA journal_mode=WAL")
            wal_initialized = True
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()

    return engine


@contextmanager
def managed_engine(settings: Any, engine: Engine | None = None) -> Iterator[Engine]:
    """Borrow an application engine or dispose the engine created for this call."""
    if engine is not None:
        yield engine
        return
    owned = create_db_engine(settings.database_path)
    try:
        yield owned
    finally:
        owned.dispose()


@contextmanager
def db_session(settings: Any) -> Iterator[Session]:
    """Yield a SQLAlchemy Session bound to a fresh engine for ``settings``.

    Centralizes engine creation and disposal so call sites no longer repeat the
    ``create_db_engine`` + ``with Session`` + ``engine.dispose()`` boilerplate.
    """
    with managed_engine(settings) as engine, Session(engine) as session:
        yield session


@contextmanager
def managed_session(settings: Any, engine: Engine | None = None) -> Iterator[Session]:
    """Yield a Session using ``engine`` if provided, otherwise manage a temporary one."""
    if engine is not None:
        with Session(engine) as session:
            yield session
        return
    with db_session(settings) as session:
        yield session


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    session = Session(engine)
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
