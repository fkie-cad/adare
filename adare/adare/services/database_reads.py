"""Read-only database access for list and lookup commands that tells "empty" from "unreadable".

``StructuredDataApi`` reads through the ``safe_query_*`` helpers, which turn a failed query into
an empty result: an outdated or corrupt database looks like one without rows. Inside the
readers below a failed query raises ``UnreadableDatabaseError`` instead.
"""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.engine import Engine, ExceptionContext
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from adare.database.exceptions import DatabaseError

if TYPE_CHECKING:
    from adare.database.api.structured_data import StructuredDataApi

log = logging.getLogger(__name__)

SOLUTIONS = ['Apply pending schema changes: adare db migrate', 'Check the databases: adare db check --all']

_strict: ContextVar[bool] = ContextVar('strict_database_reads', default=False)


class UnreadableDatabaseError(DatabaseError):
    """A database could not be read: outdated schema, not a database, locked, ..."""

    def __init__(self, db_path: Path | str | None, cause: BaseException) -> None:
        self.reason = str(cause.orig) if isinstance(cause, DBAPIError) and cause.orig else str(cause)
        super().__init__(log, f'Cannot read database {db_path}: {self.reason}', SOLUTIONS)


def _raise_unreadable(context: ExceptionContext) -> None:
    """Engine error hook. The helpers only swallow SQLAlchemy and sqlite3 errors, so this one gets through."""
    if _strict.get():
        database = context.engine.url.database if context.engine else None
        raise UnreadableDatabaseError(database, context.original_exception) from context.original_exception


def _watch(engine: Engine) -> None:
    if not event.contains(engine, 'handle_error', _raise_unreadable):
        event.listen(engine, 'handle_error', _raise_unreadable)


@contextmanager
def read_database(db_path: Path | None = None) -> Iterator['StructuredDataApi']:
    """Open a database for reading; a query that fails inside the block raises.

    Args:
        db_path: A project's database, which is never migrated here. None opens the global
            database, created and migrated first as every other command does.

    Raises:
        UnreadableDatabaseError: If the database cannot be opened or a query fails
        DatabaseError: If the global database cannot be created or migrated
    """
    from adare.database.api.base import GlobalDatabaseApi
    from adare.database.api.structured_data import StructuredDataApi

    if db_path is None:
        GlobalDatabaseApi()
    api = StructuredDataApi(db_path=db_path)
    _watch(api.engine)
    token = _strict.set(True)
    try:
        with api:
            try:
                api._session.connection()
            except (SQLAlchemyError, sqlite3.DatabaseError) as e:
                raise UnreadableDatabaseError(api.db_path, e) from e
            yield api
    finally:
        _strict.reset(token)
