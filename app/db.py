from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import get_settings

_pool: ConnectionPool | None = None
_pool_lock = Lock()


def get_pool() -> ConnectionPool:
    global _pool
    # Concurrent cold-start requests must share one fully opened pool.
    with _pool_lock:
        if _pool is None:
            pool = ConnectionPool(
                conninfo=get_settings().database_url,
                kwargs={"row_factory": dict_row},
                min_size=2,
                max_size=2,
                check=ConnectionPool.check_connection,
                open=False,
            )
            pool.open()
            _pool = pool
        return _pool


@contextmanager
def connection() -> Iterator[Any]:
    with get_pool().connection() as conn:
        yield conn


@contextmanager
def user_transaction(user_id: UUID) -> Iterator[Any]:
    with get_pool().connection() as conn, conn.transaction():
        conn.execute(
            "select set_config('app.current_user_id', %(user_id)s, true)",
            {"user_id": str(user_id)},
        )
        yield conn


def close_pool() -> None:
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.close()
            _pool = None
