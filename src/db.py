"""Pooled PostgreSQL access and read-only schema verification."""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)
_pool = None
_pool_lock = threading.Lock()


class StoreUnavailableError(RuntimeError):
    """A database operation failed or the configured schema is incompatible."""

    def __init__(self, message: str, pgcode: str | None = None) -> None:
        super().__init__(message)
        self.pgcode = pgcode


def get_pool():
    """Create and return the process-wide threaded connection pool."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                url = os.getenv("DATABASE_URL", "").strip()
                if not url:
                    raise StoreUnavailableError("DATABASE_URL is not configured")
                try:
                    from psycopg2.pool import ThreadedConnectionPool

                    _pool = ThreadedConnectionPool(
                        1, int(os.getenv("DB_POOL_MAX", "8")), url,
                        sslmode="require", connect_timeout=8,
                    )
                except Exception as exc:
                    raise StoreUnavailableError("Database connection pool unavailable", getattr(exc, "pgcode", None)) from exc
    return _pool


def _discard(pool, connection) -> None:
    """Return healthy connections or close broken connections."""
    if connection is None:
        return
    try:
        pool.putconn(connection, close=True)
    except Exception:
        logger.warning("Could not discard a broken database connection")


class _RetryCursor:
    """Cursor proxy that replays an uncommitted transaction once after stale I/O."""

    def __init__(self, pool, connection, timeout_ms: int) -> None:
        from psycopg2.extras import RealDictCursor

        self.pool = pool
        self.connection = connection
        self.timeout_ms = timeout_ms
        self.history: list[tuple[str, object, bool]] = []
        self.broken = False
        self.raw = self.connection.cursor(cursor_factory=RealDictCursor)
        self._set_timeout(self.connection)

    def _set_timeout(self, connection) -> None:
        with connection.cursor() as setup:
            setup.execute("SELECT set_config('statement_timeout', %s, true)", (str(self.timeout_ms),))

    def _reconnect_and_replay(self) -> None:
        """Discard the stale connection and replay prior uncommitted statements."""
        try:
            self.raw.close()
        except Exception:
            pass
        try:
            self.connection.rollback()
        except Exception:
            pass
        stale_connection = self.connection
        self.connection = None
        try:
            self.pool.putconn(stale_connection, close=True)
        except Exception:
            pass
        self.connection = self.pool.getconn()
        self._set_timeout(self.connection)
        from psycopg2.extras import RealDictCursor

        self.raw = self.connection.cursor(cursor_factory=RealDictCursor)
        for statement, parameters, many in self.history:
            if many:
                self.raw.executemany(statement, parameters)
            else:
                self.raw.execute(statement, parameters)

    def _run(self, method: str, statement: str, parameters) -> None:
        from psycopg2 import InterfaceError, OperationalError

        try:
            getattr(self.raw, method)(statement, parameters)
        except (OperationalError, InterfaceError):
            try:
                self._reconnect_and_replay()
                getattr(self.raw, method)(statement, parameters)
            except Exception:
                self.broken = True
                raise
        self.history.append((statement, parameters, method == "executemany"))

    def execute(self, statement: str, parameters=None):
        """Execute a statement with one connection recovery attempt."""
        self._run("execute", statement, parameters)
        return self

    def executemany(self, statement: str, parameters):
        """Execute a batch with one connection recovery attempt."""
        self._run("executemany", statement, list(parameters))
        return self

    def _fetch(self, method: str, *args):
        from psycopg2 import InterfaceError, OperationalError

        try:
            return getattr(self.raw, method)(*args)
        except (OperationalError, InterfaceError):
            try:
                self._reconnect_and_replay()
                return getattr(self.raw, method)(*args)
            except Exception:
                self.broken = True
                raise

    def fetchone(self):
        """Fetch one row, retrying once if the pooled connection went stale."""
        return self._fetch("fetchone")

    def fetchall(self):
        """Fetch all rows, retrying once if the pooled connection went stale."""
        return self._fetch("fetchall")

    def fetchmany(self, size=None):
        """Fetch a batch, retrying once if the pooled connection went stale."""
        return self._fetch("fetchmany", size) if size is not None else self._fetch("fetchmany")

    def close(self) -> None:
        """Close the active cursor."""
        self.raw.close()

    def __getattr__(self, name):
        return getattr(self.raw, name)


@contextmanager
def cursor(statement_timeout: int | None = None) -> Iterator[object]:
    """Yield a retrying dict cursor with transaction commit/rollback semantics."""
    from psycopg2 import InterfaceError, OperationalError

    timeout_ms = statement_timeout if statement_timeout is not None else int(os.getenv("QUERY_STATEMENT_TIMEOUT_SECONDS", "15")) * 1000
    pool = get_pool()
    connection = None
    for attempt in range(2):
        try:
            connection = pool.getconn()
            proxy = _RetryCursor(pool, connection, timeout_ms)
            break
        except (OperationalError, InterfaceError) as exc:
            if connection is not None:
                try:
                    pool.putconn(connection, close=True)
                except Exception:
                    pass
                connection = None
            if attempt == 1:
                raise StoreUnavailableError("Database connection failed", getattr(exc, "pgcode", None)) from exc
        except Exception as exc:
            if connection is not None:
                try:
                    pool.putconn(connection, close=True)
                except Exception:
                    pass
            raise StoreUnavailableError("Could not acquire a database connection", getattr(exc, "pgcode", None)) from exc
    if connection is None:
        raise StoreUnavailableError("Could not acquire a database connection")
    try:
        yield proxy
        proxy.connection.commit()
    except (OperationalError, InterfaceError) as exc:
        try:
            proxy.connection.rollback()
        except Exception:
            pass
        proxy.broken = True
        raise StoreUnavailableError("Database operation failed", getattr(exc, "pgcode", None)) from exc
    except StoreUnavailableError:
        try:
            proxy.connection.rollback()
        except Exception:
            pass
        raise
    except Exception as exc:
        try:
            proxy.connection.rollback()
        except Exception:
            pass
        raise StoreUnavailableError("Database operation failed", getattr(exc, "pgcode", None)) from exc
    finally:
        try:
            proxy.close()
        except Exception:
            pass
        if proxy.connection is not None:
            pool.putconn(proxy.connection, close=proxy.broken)


def verify_schema() -> bool:
    """Check required objects without creating or altering schema objects."""
    tables = (
        "knowledge_sources", "documents", "document_chunks",
        "user_space_permissions", "sync_runs", "query_logs",
    )
    with cursor() as cur:
        for table in tables:
            cur.execute("SELECT to_regclass(%s) AS found", (f"public.{table}",))
            found = bool(cur.fetchone()["found"])
            logger.info("Schema table %s: %s", table, "OK" if found else "MISSING")
            if not found:
                raise StoreUnavailableError("Required database schema is missing")

        cur.execute(
            "SELECT format_type(a.atttypid,a.atttypmod) AS typ "
            "FROM pg_attribute a WHERE a.attrelid='public.document_chunks'::regclass "
            "AND a.attname='embedding' AND NOT a.attisdropped"
        )
        row = cur.fetchone()
        if not row or row["typ"] != "vector(384)":
            logger.error("Schema embedding dimension: MISMATCH")
            raise StoreUnavailableError("Embedding dimension must be vector(384)")
        logger.info("Schema embedding dimension: OK")

        cur.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname='public' "
            "AND tablename IN ('knowledge_sources','documents','document_chunks','user_space_permissions')"
        )
        definitions = [str(row["indexdef"]).lower() for row in cur.fetchall()]
        constraints = (
            ("source", "(provider, space_key)"),
            ("document", "(source_id, external_doc_id)"),
            ("chunk", "(document_id, chunk_index)"),
            ("permission", "(user_email, space_key)"),
        )
        for label, columns in constraints:
            found = any("unique" in definition and columns in definition for definition in definitions)
            logger.info("Schema %s unique constraint: %s", label, "OK" if found else "MISSING")
            if not found:
                raise StoreUnavailableError("Required database uniqueness constraint is missing")

        cur.execute("SELECT to_regprocedure('public.match_documents_hybrid(vector,text,integer,text[])') AS rpc")
        found = bool(cur.fetchone()["rpc"])
        logger.log(logging.INFO if found else logging.WARNING, "Hybrid RPC: %s", "OK" if found else "MISSING; inline fallback enabled")
    return True
