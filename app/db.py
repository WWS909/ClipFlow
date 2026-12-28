"""Database engine and sessions. SQLite in data/ by default."""

from __future__ import annotations

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings as env


class Base(DeclarativeBase):
    pass


engine = None
SessionLocal = sessionmaker(autoflush=False, expire_on_commit=False)


def init_engine(url: str | None = None) -> None:
    global engine
    url = url or env.database_url
    if url.startswith("sqlite"):
        env.data_dir.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30},
                               pool_pre_ping=True)

        @event.listens_for(engine, "connect")
        def _pragmas(conn, _record):  # noqa: ANN001
            conn.create_function("clipflow_casefold", 1, str.casefold, deterministic=True)
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    else:
        engine = create_engine(url, pool_pre_ping=True)
    SessionLocal.configure(bind=engine)


def create_all() -> None:
    from . import models  # noqa: F401 — registers the tables
    Base.metadata.create_all(engine)
    _add_missing_columns()


def _add_missing_columns() -> None:
    """Columns added by newer versions: ALTER TABLE ADD COLUMN for each one
    the table lacks (SQLite and PostgreSQL both accept this form)."""
    from sqlalchemy import BigInteger, Integer, inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"]: c["type"] for c in insp.get_columns(table.name)}
            # Older PostgreSQL schemas used 32-bit integers for Telegram IDs.
            # SQLite's existing INTEGER values already support the full range.
            if conn.dialect.name == "postgresql":
                for target, field in (("profiles", "group_id"), ("members", "tg_id"), ("posts", "tg_chat")):
                    if table.name == target and isinstance(have.get(field), Integer) and not isinstance(
                            have[field], BigInteger):
                        conn.execute(text(f'ALTER TABLE "{target}" ALTER COLUMN "{field}" TYPE BIGINT'))
            for col in table.columns:
                if col.name in have:
                    continue
                ddl = col.type.compile(dialect=engine.dialect)
                default = ""
                if col.default is not None and getattr(col.default, "is_scalar", False):
                    value = col.default.arg
                    if isinstance(value, bool):
                        default = " DEFAULT TRUE" if value else " DEFAULT FALSE"
                    else:
                        default = f" DEFAULT {value!r}" if not isinstance(value, str) else f" DEFAULT '{value}'"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {ddl}{default}'))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def lock_schedule(db) -> None:
    """Serialize slot selection and its write, including shared-address spacing.

    Call only when saving, before reading reservations. Both locks expire at
    transaction end. Reading a preview never takes a writer lock.
    """
    conn = db.connection()
    if conn.dialect.name == "postgresql":
        conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext('clipflow/schedule'))")
    elif conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
