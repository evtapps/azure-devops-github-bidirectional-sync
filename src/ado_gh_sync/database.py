from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def make_engine():
    settings = get_settings()
    connect_args = {}
    if settings.database_url.startswith('sqlite'):
        # SQLite uses SingletonThreadPool / NullPool depending on URL — pool sizing
        # kwargs are no-ops there, and passing them would just be noise. Keep this
        # branch minimal so local/test runs don't depend on Postgres-only knobs.
        connect_args['check_same_thread'] = False
        return create_engine(
            settings.database_url, future=True, pool_pre_ping=True, connect_args=connect_args
        )
    return create_engine(
        settings.database_url,
        future=True,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        pool_recycle=settings.db_pool_recycle,
        # LIFO checkout reuses the most recently released connection first, which
        # plays better with bursty webhook traffic: idle connections age out via
        # pool_recycle instead of being kept warm artificially.
        pool_use_lifo=True,
        connect_args=connect_args,
    )


ENGINE = make_engine()
SessionLocal = sessionmaker(
    bind=ENGINE, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session
)


def apply_pending_migrations(engine: Engine) -> None:
    # `Base.metadata.create_all` only creates missing TABLES. When a column is added to
    # the ORM in a release, existing tables don't pick it up — production starts erroring
    # with `UndefinedColumn` until someone runs an ALTER manually. This is a minimal
    # stand-in: it diffs the ORM against the live schema and adds nullable columns via
    # ALTER TABLE. It deliberately does NOT alter, drop, rename, or add NOT-NULL columns;
    # those need a real migration tool (Alembic) once the project grows that big.
    inspector = inspect(engine)
    preparer = engine.dialect.identifier_preparer
    is_postgres = engine.dialect.name == 'postgresql'

    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {col['name'] for col in inspector.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing:
                continue
            if not col.nullable:
                logger.warning(
                    'Schema drift: column %s.%s is NOT NULL in the ORM but missing in the database. '
                    'Skipping; this requires a manual migration with a default or backfill.',
                    table.name,
                    col.name,
                )
                continue
            type_sql = col.type.compile(engine.dialect)
            qualified = preparer.format_table(table)
            quoted_col = preparer.quote(col.name)
            if is_postgres:
                ddl = f'ALTER TABLE {qualified} ADD COLUMN IF NOT EXISTS {quoted_col} {type_sql}'
            else:
                ddl = f'ALTER TABLE {qualified} ADD COLUMN {quoted_col} {type_sql}'
            try:
                with engine.begin() as conn:
                    conn.exec_driver_sql(ddl)
                logger.info(
                    'Schema migration: added %s.%s (%s, NULL)', table.name, col.name, type_sql
                )
            except Exception:
                # Concurrent replicas may race the same ALTER on Postgres; the second loses
                # with "column already exists" if IF NOT EXISTS was somehow not honored, or
                # on older SQLite without IF NOT EXISTS support. Re-inspect: if the column
                # is now present, treat as benign; otherwise re-raise.
                inspector_after = inspect(engine)
                cols_after = {c['name'] for c in inspector_after.get_columns(table.name)}
                if col.name in cols_after:
                    logger.info(
                        'Schema migration: %s.%s already present after race; continuing',
                        table.name,
                        col.name,
                    )
                    continue
                raise


@contextmanager
def session_scope() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def detached(session: Session) -> Iterator[None]:
    # Release the session's underlying DB connection back to the pool for the
    # duration of the enclosed block. Use this around long HTTP/git work that
    # would otherwise pin a connection while waiting on remote I/O. We commit
    # first so pending writes survive, then close() — which in SQLAlchemy 2.x
    # releases the connection AND leaves the Session itself reusable. The next
    # ORM operation after the block transparently checks out a fresh connection
    # via the sessionmaker's bind, so no explicit reattach is needed.
    #
    # Hard guard against a SAVEPOINT-active caller: SQLAlchemy 2.x's
    # `Session.commit()` always commits the topmost transaction, so calling
    # commit() inside `with session.begin_nested():` invalidates that wrapper's
    # SessionTransaction handle. The wrapper then raises "Can't operate on
    # closed transaction inside context manager" on its __exit__, regardless of
    # what the caller does in between. Detect and reject that misuse here so a
    # silent-data-loss bug shows up as a loud RuntimeError at the offending
    # call site rather than a delayed, hard-to-trace teardown failure.
    if session.in_nested_transaction():
        raise RuntimeError(
            'detached() called inside an active SAVEPOINT. Restructure the '
            'caller so the HTTP/git work happens outside any '
            'session.begin_nested() block.'
        )
    session.commit()
    session.close()
    yield
