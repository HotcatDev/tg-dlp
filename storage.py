from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class Storage:
    """Small SQLite store for auth state, per-user preferences and audit history."""

    def __init__(self, path: Path):
        self.path = str(path)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._conn() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT NOT NULL DEFAULT '',
                authorized INTEGER NOT NULL DEFAULT 0,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS auth_attempts (
                user_id INTEGER PRIMARY KEY,
                failures INTEGER NOT NULL DEFAULT 0,
                locked_until REAL NOT NULL DEFAULT 0
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS preferences (
                user_id INTEGER PRIMARY KEY,
                quality TEXT,
                codec TEXT,
                audio_only INTEGER,
                cookie_browser TEXT,
                locale TEXT
            )""")
            cols = {row["name"] for row in db.execute("PRAGMA table_info(preferences)").fetchall()}
            if "locale" not in cols:
                db.execute("ALTER TABLE preferences ADD COLUMN locale TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                url TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                files TEXT NOT NULL DEFAULT ''
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS say_prompts (
                target_user_id INTEGER NOT NULL,
                bot_message_id INTEGER NOT NULL,
                prompt_text TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY(target_user_id, bot_message_id)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_say_prompts_expiry ON say_prompts(expires_at)")

    def touch_user(self, user_id: int, username: str | None, full_name: str) -> None:
        now = time.time()
        with self._lock, self._conn() as db:
            db.execute("""INSERT INTO users(user_id, username, full_name, first_seen, last_seen)
                VALUES(?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username,
                    full_name=excluded.full_name,
                    last_seen=excluded.last_seen""",
                (user_id, username, full_name, now, now))

    def get_user_locale(self, user_id: int) -> str | None:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT locale FROM preferences WHERE user_id=?", (user_id,)).fetchone()
            return str(row["locale"]) if row and row["locale"] else None


    def is_authorized(self, user_id: int) -> bool:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT authorized FROM users WHERE user_id=?", (user_id,)).fetchone()
            return bool(row and row["authorized"])

    def set_authorized(self, user_id: int, value: bool) -> None:
        with self._lock, self._conn() as db:
            db.execute("UPDATE users SET authorized=? WHERE user_id=?", (int(value), user_id))

    def auth_lock_remaining(self, user_id: int) -> int:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT locked_until FROM auth_attempts WHERE user_id=?", (user_id,)).fetchone()
            return max(0, int((row["locked_until"] if row else 0) - time.time()))

    def register_bad_password(self, user_id: int, max_attempts: int, lock_seconds: int) -> tuple[int, int]:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT failures, locked_until FROM auth_attempts WHERE user_id=?", (user_id,)).fetchone()
            failures = int(row["failures"]) if row else 0
            locked_until = float(row["locked_until"]) if row else 0
            now = time.time()
            if locked_until > now:
                return failures, int(locked_until - now)
            failures += 1
            if failures >= max_attempts:
                locked_until = now + lock_seconds
                failures = 0
            db.execute("""INSERT INTO auth_attempts(user_id, failures, locked_until) VALUES(?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET failures=excluded.failures, locked_until=excluded.locked_until""",
                (user_id, failures, locked_until))
            return failures, max(0, int(locked_until - now))

    def clear_bad_passwords(self, user_id: int) -> None:
        with self._lock, self._conn() as db:
            db.execute("DELETE FROM auth_attempts WHERE user_id=?", (user_id,))

    def get_preferences(self, user_id: int, defaults: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._conn() as db:
            row = db.execute("SELECT * FROM preferences WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return dict(defaults)
        return {
            "quality": row["quality"] or defaults["quality"],
            "codec": row["codec"] or defaults["codec"],
            "audio_only": bool(row["audio_only"]) if row["audio_only"] is not None else defaults["audio_only"],
        }

    def set_preference(self, user_id: int, key: str, value: Any) -> None:
        # Cookies are a host-wide runtime setting, never a per-user preference.
        columns = {"quality", "codec", "audio_only", "locale"}
        if key not in columns:
            raise ValueError(f"Unsupported preference: {key}")
        if key == "audio_only":
            value = int(bool(value))
        with self._lock, self._conn() as db:
            db.execute(f"""INSERT INTO preferences(user_id, {key}) VALUES(?, ?)
                ON CONFLICT(user_id) DO UPDATE SET {key}=excluded.{key}""", (user_id, value))


    def start_download(self, user_id: int, username: str | None, url: str) -> int:
        with self._lock, self._conn() as db:
            cur = db.execute("INSERT INTO downloads(user_id, username, url, status, created_at) VALUES(?,?,?,?,?)",
                             (user_id, username, url, "running", time.time()))
            return int(cur.lastrowid)

    def finish_download(self, download_id: int, status: str, files: list[str] | None = None) -> None:
        with self._lock, self._conn() as db:
            db.execute("UPDATE downloads SET status=?, files=? WHERE id=?",
                       (status, "\n".join(files or []), download_id))

    def find_user(self, username: str) -> tuple[int, str] | None:
        username = username.lstrip("@").casefold()
        with self._lock, self._conn() as db:
            row = db.execute("""SELECT user_id, COALESCE(username,'') AS username
                FROM users WHERE lower(username)=? ORDER BY last_seen DESC LIMIT 1""", (username,)).fetchone()
        return (int(row["user_id"]), row["username"]) if row else None

    def recent_downloads(self, limit: int = 10) -> list[sqlite3.Row]:
        with self._lock, self._conn() as db:
            return list(db.execute("""SELECT user_id, username, url, status, created_at
                FROM downloads ORDER BY id DESC LIMIT ?""", (limit,)).fetchall())

    def user_count(self) -> int:
        with self._lock, self._conn() as db:
            return int(db.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def add_say_prompt(self, target_user_id: int, bot_message_id: int, prompt_text: str,
                       ttl_seconds: int = 24 * 60 * 60) -> None:
        now = time.time()
        with self._lock, self._conn() as db:
            db.execute("""INSERT OR REPLACE INTO say_prompts
                (target_user_id, bot_message_id, prompt_text, created_at, expires_at)
                VALUES(?,?,?,?,?)""",
                (target_user_id, bot_message_id, prompt_text, now, now + ttl_seconds))
            # Keep the table bounded; stale reply prompts have no further purpose.
            db.execute("DELETE FROM say_prompts WHERE expires_at <= ?", (now,))

    def get_say_prompt(self, target_user_id: int, bot_message_id: int) -> str | None:
        now = time.time()
        with self._lock, self._conn() as db:
            row = db.execute("""SELECT prompt_text FROM say_prompts
                WHERE target_user_id=? AND bot_message_id=? AND expires_at>?""",
                (target_user_id, bot_message_id, now)).fetchone()
        return str(row["prompt_text"]) if row else None
