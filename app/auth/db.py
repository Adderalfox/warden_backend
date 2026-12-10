"""User-account storage. PostgreSQL when WARDEN_DATABASE_URL / DATABASE_URL is set, otherwise SQLite.

The public API (the Database methods below) is identical for both, so callers don't care which is in use.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from app.core.config import settings

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger("warden.auth")

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    email          TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name           TEXT NOT NULL,
    password_hash  TEXT NOT NULL,
    token_version  INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    last_login_at  REAL
);
"""

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id             BIGSERIAL PRIMARY KEY,
    email          TEXT NOT NULL,
    name           TEXT NOT NULL,
    password_hash  TEXT NOT NULL,
    token_version  INTEGER NOT NULL DEFAULT 0,
    created_at     DOUBLE PRECISION NOT NULL,
    last_login_at  DOUBLE PRECISION
);
CREATE UNIQUE INDEX IF NOT EXISTS users_email_lower_idx ON users (lower(email));
"""


def resolve_path(path: str) -> str:
    if path == ":memory:":
        return path
    p = Path(path)
    return str(p if p.is_absolute() else _BACKEND_ROOT / p)


def is_demo_email(email: str) -> bool:
    return settings.demo_user_enabled and email.strip().lower() == settings.demo_user_email.strip().lower()


def _normalize_url(url: str) -> str:
    # Some providers hand out the legacy "postgres://" scheme; libpq accepts both, but be explicit.
    return "postgresql://" + url[len("postgres://"):] if url.startswith("postgres://") else url


class Database:
    def __init__(self, path: str, url: Optional[str] = None) -> None:
        self.url = _normalize_url(url) if url else None
        self.is_postgres = self.url is not None
        self.path = self.url or resolve_path(path)     # identity key, see db()
        self._lock = threading.Lock()

        if self.is_postgres:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            self._pool = ConnectionPool(
                self.url,
                min_size=1,
                max_size=5,
                open=False,
                # autocommit: every statement is its own transaction (we only run single statements).
                # prepare_threshold=None: required behind PgBouncer / Supabase / Neon pooled endpoints.
                kwargs={
                    "row_factory": dict_row,
                    "autocommit": True,
                    "prepare_threshold": None,
                    "client_encoding": "UTF8",
                },
            )
            self._pool.open(wait=True, timeout=30)
            with self._pool.connection() as conn:
                conn.execute(_PG_SCHEMA)
        else:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                self._conn.executescript(_SQLITE_SCHEMA)
                self._conn.commit()

    # --- helpers (SQL is written with "?" placeholders; converted for Postgres) ---
    def _pg(self, sql: str) -> str:
        return sql.replace("?", "%s")

    def one(self, sql: str, params: tuple = ()) -> Optional[Any]:
        if self.is_postgres:
            with self._pool.connection() as conn:
                return conn.execute(self._pg(sql), params).fetchone()
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def run(self, sql: str, params: tuple = ()) -> int:
        """Execute a write. For INSERTs returns the new row id."""
        if self.is_postgres:
            is_insert = sql.lstrip().upper().startswith("INSERT")
            stmt = self._pg(sql) + (" RETURNING id" if is_insert else "")
            with self._pool.connection() as conn:
                cur = conn.execute(stmt, params)
                if is_insert:
                    row = cur.fetchone()
                    return int(row["id"]) if row else 0
                return 0
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.lastrowid or 0

    def close(self) -> None:
        if self.is_postgres:
            self._pool.close()
        else:
            self._conn.close()

    # --- users ---
    def count_users(self) -> int:
        """Real accounts only: the built-in demo user doesn't count (first-account signup depends on this)."""
        if settings.demo_user_enabled:
            row = self.one("SELECT COUNT(*) AS n FROM users WHERE lower(email) <> lower(?)", (settings.demo_user_email.strip(),))
        else:
            row = self.one("SELECT COUNT(*) AS n FROM users")
        return int(row["n"])

    def create_user(self, email: str, name: str, password_hash: str) -> int:
        return self.run(
            "INSERT INTO users (email, name, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (email.strip(), name.strip(), password_hash, time.time()),
        )

    def user_by_email(self, email: str) -> Optional[Any]:
        # lower() on both sides = case-insensitive match, same as SQLite's COLLATE NOCASE column.
        return self.one("SELECT * FROM users WHERE lower(email) = lower(?)", (email.strip(),))

    def user_by_id(self, user_id: int) -> Optional[Any]:
        return self.one("SELECT * FROM users WHERE id = ?", (user_id,))

    def touch_login(self, user_id: int) -> None:
        self.run("UPDATE users SET last_login_at = ? WHERE id = ?", (time.time(), user_id))

    def update_name(self, user_id: int, name: str) -> None:
        self.run("UPDATE users SET name = ? WHERE id = ?", (name.strip(), user_id))

    def set_password(self, user_id: int, password_hash: str) -> int:
        """Store a new hash and bump token_version (invalidates every existing session)."""
        self.run(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
            (password_hash, user_id),
        )
        return int(self.user_by_id(user_id)["token_version"])


def seed_demo_user(database: Database) -> None:
    """Create (or repair) the demo account so it always matches the configured credentials."""
    if not settings.demo_user_enabled:
        return
    from app.auth.security import hash_password, verify_password   # local import: avoids import cycles

    email, name, pw = settings.demo_user_email.strip(), settings.demo_user_name.strip(), settings.demo_user_password
    try:
        row = database.user_by_email(email)
        if row is None:
            database.create_user(email, name, hash_password(pw))
            return
        if not verify_password(pw, row["password_hash"]):
            database.set_password(row["id"], hash_password(pw))
        if row["name"] != name:
            database.update_name(row["id"], name)
    except Exception as e:  # noqa: BLE001 - e.g. two cold starts racing to insert; never block startup
        log.warning("could not seed demo user: %s", e)


_db: Optional[Database] = None


def _wanted_key() -> str:
    return _normalize_url(settings.database_url) if settings.database_url else resolve_path(settings.database_path)


def db() -> Database:
    """Process-wide handle; re-opened if the configured database changes (tests)."""
    global _db
    if _db is None or _db.path != _wanted_key():
        if _db is not None:
            _db.close()
        _db = Database(settings.database_path, settings.database_url)
        seed_demo_user(_db)
    return _db


def reset_db() -> None:
    global _db
    if _db is not None:
        try:
            _db.close()
        except Exception:
            pass
    _db = None


def public_user(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"] if "last_login_at" in row.keys() else None,
        "is_demo": is_demo_email(row["email"]),
    }
