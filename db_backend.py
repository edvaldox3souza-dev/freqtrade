"""
Camada unificada de persistência — SQLite local (desenvolvimento/testes) & PostgreSQL/Supabase (produção).
Seleciona automaticamente PostgreSQL quando DATABASE_URL / SUPABASE_DB_URL estiver configurada.
"""

import logging
import os
import sqlite3
import threading
from typing import Any, Optional

logger = logging.getLogger("db_backend")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "brazilsms_users.db"))

DATABASE_URL = (
    os.getenv("DATABASE_URL")
    or os.getenv("SUPABASE_DB_URL")
    or ""
).strip()
IS_POSTGRES = DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")

if IS_POSTGRES:
    import psycopg2
    import psycopg2.extensions
    from psycopg2.pool import ThreadedConnectionPool

    _PG_POOL: Optional[ThreadedConnectionPool] = None
    _PG_LOCK = threading.Lock()


def _translate_qmarks(sql: str) -> str:
    """Converte placeholders '?' fora de literais entre aspas simples para '%s' do psycopg2."""
    if "?" not in sql:
        return sql
    out: list[str] = []
    in_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class _PgCursorWrapper:
    def __init__(self, raw_conn: Any, raw_cur: Any) -> None:
        self._conn = raw_conn
        self._cur = raw_cur

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount)

    def execute(self, sql: str, params: Any = ()) -> "_PgCursorWrapper":
        stripped = sql.strip()
        if stripped.upper() == "BEGIN IMMEDIATE":
            if self._conn.status == psycopg2.extensions.STATUS_READY:
                self._cur.execute("BEGIN")
            return self
        pg_sql = _translate_qmarks(sql)
        if params:
            self._cur.execute(pg_sql, params)
        else:
            self._cur.execute(pg_sql)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    def close(self) -> None:
        self._cur.close()


class _PgConnWrapper:
    def __init__(self, pool: Any, raw_conn: Any) -> None:
        self._pool = pool
        self._conn = raw_conn
        self._closed = False

    def cursor(self) -> _PgCursorWrapper:
        return _PgCursorWrapper(self._conn, self._conn.cursor())

    def execute(self, sql: str, params: Any = ()) -> _PgCursorWrapper:
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._conn.closed:
                if self._conn.status != psycopg2.extensions.STATUS_READY:
                    self._conn.rollback()
                self._pool.putconn(self._conn)
                return
        except Exception:
            pass
        try:
            self._pool.putconn(self._conn, close=True)
        except Exception:
            pass


def _get_pg_pool() -> Any:
    global _PG_POOL
    if _PG_POOL is None:
        with _PG_LOCK:
            if _PG_POOL is None:
                dsn = DATABASE_URL
                if "sslmode=" not in dsn:
                    sep = "&" if "?" in dsn else "?"
                    dsn = f"{dsn}{sep}sslmode=require"
                _PG_POOL = ThreadedConnectionPool(
                    minconn=1,
                    maxconn=8,
                    dsn=dsn,
                    connect_timeout=15,
                )
    return _PG_POOL


def _acquire_healthy_pg_conn() -> _PgConnWrapper:
    pool = _get_pg_pool()
    for _ in range(2):
        raw = pool.getconn()
        try:
            if raw.closed:
                pool.putconn(raw, close=True)
                continue
            if raw.status != psycopg2.extensions.STATUS_READY:
                raw.rollback()
            with raw.cursor() as test_cur:
                test_cur.execute("SELECT 1")
            raw.rollback()
            return _PgConnWrapper(pool, raw)
        except Exception as exc:
            logger.debug(f"Descartando conexão Postgres ociosa/inválida: {exc}")
            try:
                pool.putconn(raw, close=True)
            except Exception:
                pass
    raw = pool.getconn()
    return _PgConnWrapper(pool, raw)


def db_connect() -> Any:
    """Abre conexão com Supabase PostgreSQL (produção) ou SQLite WAL (local)."""
    if IS_POSTGRES:
        return _acquire_healthy_pg_conn()
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def db_exists() -> bool:
    return True if IS_POSTGRES else os.path.exists(DB_PATH)


def db_label() -> str:
    return "PostgreSQL (Supabase)" if IS_POSTGRES else "SQLite local"
