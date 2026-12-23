"""PostgreSQL connection management and migration helpers using psycopg."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import psycopg
from psycopg.rows import dict_row

logger = logging.getLogger("flipcheck.db")

DEFAULT_MIGRATION_PATH = Path(__file__).resolve().parents[2] / "db" / "migrations" / "001_init.sql"


class Database:
    """Lightweight async connection pool over psycopg.AsyncConnection.

    Uses standard-library asyncio primitives to avoid extra third-party pool
    dependencies, enforces READ COMMITTED by default, and retries transient
    connection failures (e.g., Neon scale-to-zero wakeups).
    """

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 10,
        schema: str | None = None,
        connect_retries: int = 3,
        retry_delay_seconds: float = 0.5,
    ) -> None:
        self.dsn = dsn
        self.min_size = max(0, min_size)
        self.max_size = max(1, max_size)
        self.schema = schema
        self.connect_retries = max(1, connect_retries)
        self.retry_delay_seconds = retry_delay_seconds
        self._pool: asyncio.Queue[psycopg.AsyncConnection[dict[str, Any]]] = asyncio.Queue(maxsize=self.max_size)
        self._total = 0
        self._lock = asyncio.Lock()
        self._closed = False

    async def _open_connection(self) -> psycopg.AsyncConnection[dict[str, Any]]:
        last_exc: Exception | None = None
        for attempt in range(self.connect_retries):
            conn: psycopg.AsyncConnection[dict[str, Any]] | None = None
            try:
                conn = await psycopg.AsyncConnection.connect(
                    self.dsn,
                    autocommit=True,
                    row_factory=dict_row,
                )
                if self.schema:
                    await conn.execute(f"SET search_path TO {self.schema}, public")
                await conn.execute("SET default_transaction_isolation TO 'read committed'")
                return conn
            except psycopg.OperationalError as exc:
                last_exc = exc
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await conn.close()
                if attempt + 1 < self.connect_retries:
                    await asyncio.sleep(self.retry_delay_seconds * (2**attempt))
        assert last_exc is not None
        raise last_exc

    async def _discard_connection(self, conn: psycopg.AsyncConnection[dict[str, Any]]) -> None:
        with contextlib.suppress(Exception):
            await conn.close()
        async with self._lock:
            self._total = max(0, self._total - 1)

    async def _is_connection_alive(self, conn: psycopg.AsyncConnection[dict[str, Any]]) -> bool:
        """Validate a pooled connection on checkout without running any periodic idle queries."""
        if conn.closed or getattr(conn, "broken", False):
            return False
        try:
            await conn.execute("SELECT 1")
            return True
        except (psycopg.OperationalError, psycopg.InterfaceError, OSError):
            return False

    async def open(self) -> None:
        self._closed = False
        async with self._lock:
            while self._total < self.min_size:
                conn = await self._open_connection()
                self._total += 1
                self._pool.put_nowait(conn)

    async def close(self) -> None:
        self._closed = True
        async with self._lock:
            while not self._pool.empty():
                conn = self._pool.get_nowait()
                try:
                    await conn.close()
                except Exception:
                    pass
                self._total = max(0, self._total - 1)

    async def _acquire(self) -> psycopg.AsyncConnection[dict[str, Any]]:
        while True:
            if self._closed:
                raise RuntimeError("Database pool is closed")
            while not self._pool.empty():
                conn = self._pool.get_nowait()
                if await self._is_connection_alive(conn):
                    return conn
                await self._discard_connection(conn)

            should_open = False
            async with self._lock:
                if self._closed:
                    raise RuntimeError("Database pool is closed")
                if self._total < self.max_size:
                    self._total += 1
                    should_open = True
            if should_open:
                try:
                    return await self._open_connection()
                except Exception:
                    async with self._lock:
                        self._total = max(0, self._total - 1)
                    raise

            conn = await self._pool.get()
            if self._closed:
                await self._discard_connection(conn)
                raise RuntimeError("Database pool is closed")
            if await self._is_connection_alive(conn):
                return conn
            await self._discard_connection(conn)

    async def _release(self, conn: psycopg.AsyncConnection[dict[str, Any]]) -> None:
        if self._closed or conn.closed or getattr(conn, "broken", False):
            await self._discard_connection(conn)
            return
        try:
            await conn.set_autocommit(True)
            self._pool.put_nowait(conn)
        except Exception:
            await self._discard_connection(conn)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[dict[str, Any]]]:
        conn = await self._acquire()
        try:
            yield conn
        finally:
            await self._release(conn)

    @asynccontextmanager
    async def transaction(
        self, *, isolation: str = "READ COMMITTED"
    ) -> AsyncIterator[psycopg.AsyncConnection[dict[str, Any]]]:
        async with self.connection() as conn:
            await conn.set_autocommit(False)
            try:
                if isolation.upper() != "READ COMMITTED":
                    await conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
                else:
                    await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                yield conn
                await conn.commit()
            except BaseException:
                try:
                    await conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                if not conn.closed:
                    try:
                        await conn.set_autocommit(True)
                    except Exception:
                        pass

    async def open_dedicated_connection(self) -> psycopg.AsyncConnection[dict[str, Any]]:
        """Open a dedicated non-pooled connection (used for session advisory locks)."""
        return await self._open_connection()

    async def apply_migrations(self, migration_path: Path = DEFAULT_MIGRATION_PATH) -> None:
        sql = migration_path.read_text(encoding="utf-8")
        async with self.connection() as conn:
            await conn.execute(sql)

    @property
    def is_closed(self) -> bool:
        return self._closed

    async def ping(self) -> bool:
        async with self.connection() as conn:
            cur = await conn.execute("SELECT 1 AS ok")
            row = await cur.fetchone()
            return bool(row and row["ok"] == 1)


async def append_run_step(
    conn: psycopg.AsyncConnection[dict[str, Any]],
    *,
    run_id: Any,
    step_type: str,
    status: str,
    model_id: str | None = None,
    provider: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: Any = 0,
    latency_ms: int = 0,
    payload: dict[str, Any] | None = None,
    error_text: str | None = None,
) -> dict[str, Any]:
    """Atomically append the next monotonic run_step row for run_id."""
    from psycopg.types.json import Jsonb

    await conn.execute("SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (run_id,))
    cur = await conn.execute(
        """
        INSERT INTO run_steps (
            run_id, step_index, step_type, status, model_id, provider,
            input_tokens, output_tokens, cost_usd, latency_ms, payload_json, error_text
        )
        VALUES (
            %s,
            (SELECT COALESCE(MAX(step_index), -1) + 1 FROM run_steps WHERE run_id = %s),
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        RETURNING *
        """,
        (
            run_id,
            run_id,
            step_type,
            status,
            model_id,
            provider,
            max(0, int(input_tokens)),
            max(0, int(output_tokens)),
            cost_usd,
            max(0, int(latency_ms)),
            Jsonb(payload or {}),
            error_text,
        ),
    )
    row = await cur.fetchone()
    assert row is not None
    return row
