import asyncio
import json
import os
import sqlite3
import time

from store import Event


class SQLiteStorage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    def _ensure_conn_sync(self) -> sqlite3.Connection:
        if self._conn is None:
            if self.db_path != ":memory:":
                parent = os.path.dirname(os.path.abspath(self.db_path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._create_tables_sync(self._conn)
        return self._conn

    def _create_tables_sync(self, conn: sqlite3.Connection):
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS message_state (
                id INTEGER PRIMARY KEY CHECK(id=1),
                refs TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                place TEXT NOT NULL,
                kind TEXT NOT NULL,
                confirmations INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS geocode_cache (
                query_key TEXT PRIMARY KEY,
                lat REAL,
                lon REAL,
                label TEXT,
                is_negative INTEGER NOT NULL DEFAULT 0,
                expires_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                label TEXT NOT NULL,
                origin_lat REAL,
                origin_lon REAL,
                home_lat REAL,
                home_lon REAL,
                home_label TEXT,
                work_lat REAL,
                work_lon REAL,
                work_label TEXT,
                radius_m INTEGER,
                alerts_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gemini_text_cache (
                cache_key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                expires_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notified_users (
                user_id INTEGER PRIMARY KEY,
                notified_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS support_targets (
                admin_msg_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_cursors (
                chat_id INTEGER PRIMARY KEY,
                last_msg_id INTEGER NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        conn.commit()

    async def init(self):
        async with self._lock:
            await asyncio.to_thread(self._ensure_conn_sync)

    async def close(self):
        async with self._lock:
            if self._conn is not None:
                conn = self._conn
                self._conn = None
                await asyncio.to_thread(conn.close)

    def _save_events_sync(self, events: list[Event], commit=True):
        conn = self._ensure_conn_sync()
        conn.execute("DELETE FROM events")
        conn.executemany(
            "INSERT INTO events (ts, lat, lon, place, kind, confirmations) VALUES (?, ?, ?, ?, ?, ?)",
            [(e.ts, e.lat, e.lon, e.place, e.kind, e.confirmations) for e in events],
        )
        if commit:
            conn.commit()

    async def save_events(self, events: list[Event]):
        async with self._lock:
            await asyncio.to_thread(self._save_events_sync, list(events))

    def _load_events_sync(self, min_ts: float) -> list[Event]:
        conn = self._ensure_conn_sync()
        rows = conn.execute(
            "SELECT ts, lat, lon, place, kind, confirmations FROM events WHERE ts >= ? ORDER BY ts ASC",
            (min_ts,),
        ).fetchall()
        return [
            Event(
                ts=float(r["ts"]),
                lat=float(r["lat"]),
                lon=float(r["lon"]),
                place=str(r["place"]),
                kind=str(r["kind"]),
                confirmations=int(r["confirmations"]),
            )
            for r in rows
        ]

    async def load_events(self, min_ts: float) -> list[Event]:
        async with self._lock:
            return await asyncio.to_thread(self._load_events_sync, min_ts)

    def _get_geocode_sync(self, key: str, now: float) -> tuple[bool, tuple[float, float, str] | None]:
        conn = self._ensure_conn_sync()
        row = conn.execute(
            "SELECT lat, lon, label, is_negative, expires_at FROM geocode_cache WHERE query_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return False, None
        if float(row["expires_at"]) < now:
            conn.execute("DELETE FROM geocode_cache WHERE query_key = ?", (key,))
            conn.commit()
            return False, None
        if int(row["is_negative"]) == 1:
            return True, None
        return True, (float(row["lat"]), float(row["lon"]), str(row["label"]))

    async def get_geocode_cache(self, key: str, now: float | None = None) -> tuple[bool, tuple[float, float, str] | None]:
        now = now if now is not None else time.time()
        async with self._lock:
            return await asyncio.to_thread(self._get_geocode_sync, key, now)

    def _set_geocode_sync(
        self,
        key: str,
        value: tuple[float, float, str] | None,
        ttl_seconds: float,
        max_entries: int,
        now: float,
    ):
        conn = self._ensure_conn_sync()
        expires_at = now + ttl_seconds
        if value is None:
            conn.execute(
                """
                INSERT INTO geocode_cache (query_key, lat, lon, label, is_negative, expires_at, updated_at)
                VALUES (?, NULL, NULL, NULL, 1, ?, ?)
                ON CONFLICT(query_key) DO UPDATE SET
                    lat=NULL, lon=NULL, label=NULL, is_negative=1,
                    expires_at=excluded.expires_at, updated_at=excluded.updated_at
                """,
                (key, expires_at, now),
            )
        else:
            lat, lon, label = value
            conn.execute(
                """
                INSERT INTO geocode_cache (query_key, lat, lon, label, is_negative, expires_at, updated_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(query_key) DO UPDATE SET
                    lat=excluded.lat, lon=excluded.lon, label=excluded.label, is_negative=0,
                    expires_at=excluded.expires_at, updated_at=excluded.updated_at
                """,
                (key, lat, lon, label, expires_at, now),
            )
        conn.execute("DELETE FROM geocode_cache WHERE expires_at < ?", (now,))
        if max_entries > 0:
            conn.execute(
                """
                DELETE FROM geocode_cache WHERE query_key IN (
                    SELECT query_key FROM geocode_cache
                    ORDER BY updated_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (max_entries,),
            )
        conn.commit()

    async def set_geocode_cache(
        self,
        key: str,
        value: tuple[float, float, str] | None,
        ttl_seconds: float,
        max_entries: int = 2000,
        now: float | None = None,
    ):
        now = now if now is not None else time.time()
        async with self._lock:
            await asyncio.to_thread(self._set_geocode_sync, key, value, ttl_seconds, max_entries, now)

    def _get_gemini_text_sync(self, key: str, now: float) -> str | None:
        conn = self._ensure_conn_sync()
        row = conn.execute(
            "SELECT value, expires_at FROM gemini_text_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) < now:
            conn.execute("DELETE FROM gemini_text_cache WHERE cache_key = ?", (key,))
            conn.commit()
            return None
        return str(row["value"])

    async def get_gemini_text_cache(self, key: str, now: float | None = None) -> str | None:
        now = now if now is not None else time.time()
        async with self._lock:
            return await asyncio.to_thread(self._get_gemini_text_sync, key, now)

    def _set_gemini_text_sync(
        self,
        key: str,
        value: str,
        ttl_seconds: float,
        max_entries: int,
        now: float,
    ):
        conn = self._ensure_conn_sync()
        conn.execute(
            """
            INSERT INTO gemini_text_cache (cache_key, value, expires_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                value=excluded.value,
                expires_at=excluded.expires_at, updated_at=excluded.updated_at
            """,
            (key, value, now + ttl_seconds, now),
        )
        conn.execute("DELETE FROM gemini_text_cache WHERE expires_at < ?", (now,))
        if max_entries > 0:
            conn.execute(
                """
                DELETE FROM gemini_text_cache WHERE cache_key IN (
                    SELECT cache_key FROM gemini_text_cache
                    ORDER BY updated_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (max_entries,),
            )
        conn.commit()

    async def set_gemini_text_cache(
        self,
        key: str,
        value: str,
        ttl_seconds: float,
        max_entries: int = 2000,
        now: float | None = None,
    ):
        now = now if now is not None else time.time()
        async with self._lock:
            await asyncio.to_thread(self._set_gemini_text_sync, key, value, ttl_seconds, max_entries, now)

    def _upsert_user_sync(self, user_id: int, label: str, now: float):
        conn = self._ensure_conn_sync()
        conn.execute(
            """
            INSERT INTO users (user_id, label, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET label=excluded.label, updated_at=excluded.updated_at
            """,
            (user_id, label, now),
        )
        conn.commit()

    async def upsert_user(self, user_id: int, label: str):
        async with self._lock:
            await asyncio.to_thread(self._upsert_user_sync, user_id, label, time.time())

    def _update_user_origin_sync(self, user_id: int, lat: float | None, lon: float | None, now: float):
        conn = self._ensure_conn_sync()
        conn.execute(
            """
            INSERT INTO users (user_id, label, origin_lat, origin_lon, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                origin_lat=excluded.origin_lat, origin_lon=excluded.origin_lon, updated_at=excluded.updated_at
            """,
            (user_id, f"id: {user_id}", lat, lon, now),
        )
        conn.commit()

    async def set_user_origin(self, user_id: int, lat: float | None, lon: float | None):
        async with self._lock:
            await asyncio.to_thread(self._update_user_origin_sync, user_id, lat, lon, time.time())

    def _set_saved_place_sync(self, user_id: int, slot: str, lat: float, lon: float, label: str, now: float):
        if slot not in {"home", "work"}:
            return
        conn = self._ensure_conn_sync()
        if slot == "home":
            conn.execute(
                """
                INSERT INTO users (user_id, label, home_lat, home_lon, home_label, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    home_lat=excluded.home_lat, home_lon=excluded.home_lon,
                    home_label=excluded.home_label, updated_at=excluded.updated_at
                """,
                (user_id, f"id: {user_id}", lat, lon, label, now),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (user_id, label, work_lat, work_lon, work_label, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    work_lat=excluded.work_lat, work_lon=excluded.work_lon,
                    work_label=excluded.work_label, updated_at=excluded.updated_at
                """,
                (user_id, f"id: {user_id}", lat, lon, label, now),
            )
        conn.commit()

    async def set_user_saved_place(self, user_id: int, slot: str, lat: float, lon: float, label: str):
        async with self._lock:
            await asyncio.to_thread(self._set_saved_place_sync, user_id, slot, lat, lon, label, time.time())

    def _set_user_pref_sync(self, user_id: int, radius_m: int | None, alerts_enabled: bool | None, now: float):
        conn = self._ensure_conn_sync()
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id, label, updated_at) VALUES (?, ?, ?)",
            (user_id, f"id: {user_id}", now),
        )
        if radius_m is not None:
            conn.execute(
                "UPDATE users SET radius_m = ?, updated_at = ? WHERE user_id = ?",
                (radius_m, now, user_id),
            )
        if alerts_enabled is not None:
            conn.execute(
                "UPDATE users SET alerts_enabled = ?, updated_at = ? WHERE user_id = ?",
                (1 if alerts_enabled else 0, now, user_id),
            )
        conn.commit()

    async def set_user_preferences(self, user_id: int, radius_m: int | None = None, alerts_enabled: bool | None = None):
        async with self._lock:
            await asyncio.to_thread(self._set_user_pref_sync, user_id, radius_m, alerts_enabled, time.time())

    def _delete_user_sync(self, user_id: int):
        conn = self._ensure_conn_sync()
        conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        conn.commit()

    async def delete_user(self, user_id: int):
        async with self._lock:
            await asyncio.to_thread(self._delete_user_sync, user_id)

    # Реестр «админу уже сообщали про этого нового пользователя».
    # Намеренно НЕ чистится в delete_user: вернувшийся после удаления
    # юзер не должен снова приходить как новый.
    def _mark_user_notified_sync(self, user_id: int, now: float) -> bool:
        conn = self._ensure_conn_sync()
        cur = conn.execute(
            "INSERT OR IGNORE INTO notified_users (user_id, notified_at) VALUES (?, ?)",
            (int(user_id), now),
        )
        conn.commit()
        return cur.rowcount == 1

    async def mark_user_notified(self, user_id: int, now: float | None = None) -> bool:
        now = now if now is not None else time.time()
        async with self._lock:
            return await asyncio.to_thread(self._mark_user_notified_sync, int(user_id), now)

    def _load_notified_users_sync(self) -> list[int]:
        conn = self._ensure_conn_sync()
        rows = conn.execute("SELECT user_id FROM notified_users ORDER BY user_id").fetchall()
        return [int(r["user_id"]) for r in rows]

    async def load_notified_users(self) -> list[int]:
        async with self._lock:
            return await asyncio.to_thread(self._load_notified_users_sync)

    def _load_users_sync(self) -> list[dict]:
        conn = self._ensure_conn_sync()
        rows = conn.execute("SELECT * FROM users").fetchall()
        return [dict(r) for r in rows]

    async def load_users(self) -> list[dict]:
        async with self._lock:
            return await asyncio.to_thread(self._load_users_sync)

    def _save_support_target_sync(self, admin_msg_id: int, user_id: int, now: float):
        conn = self._ensure_conn_sync()
        conn.execute(
            "INSERT OR REPLACE INTO support_targets (admin_msg_id, user_id, created_at) VALUES (?, ?, ?)",
            (admin_msg_id, user_id, now),
        )
        conn.execute(
            """
            DELETE FROM support_targets WHERE admin_msg_id IN (
                SELECT admin_msg_id FROM support_targets ORDER BY created_at DESC LIMIT -1 OFFSET 500
            )
            """
        )
        conn.commit()

    async def save_support_target(self, admin_msg_id: int, user_id: int):
        async with self._lock:
            await asyncio.to_thread(self._save_support_target_sync, admin_msg_id, user_id, time.time())

    def _get_cursor_sync(self, chat_id: int) -> int:
        conn = self._ensure_conn_sync()
        row = conn.execute(
            "SELECT last_msg_id FROM chat_cursors WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return int(row["last_msg_id"]) if row is not None else 0

    async def get_cursor(self, chat_id: int) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._get_cursor_sync, int(chat_id))

    def _set_cursors_sync(self, cursors: dict[int, int], now: float, commit=True):
        conn = self._ensure_conn_sync()
        conn.executemany(
            """
            INSERT INTO chat_cursors (chat_id, last_msg_id, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                last_msg_id = max(chat_cursors.last_msg_id, excluded.last_msg_id),
                updated_at = excluded.updated_at
            """,
            [(int(cid), int(mid), now) for cid, mid in cursors.items()],
        )
        if commit:
            conn.commit()

    async def set_cursors(self, cursors: dict[int, int]):
        # Курсор последнего обработанного сообщения по каждому чату: с ним
        # warmup после (ре)старта не гоняет в Gemini уже виденные сообщения.
        # Имеет смысл только вместе с БД на постоянном диске (см. README).
        if not cursors:
            return
        async with self._lock:
            await asyncio.to_thread(self._set_cursors_sync, dict(cursors), time.time())

    def _get_support_target_sync(self, admin_msg_id: int) -> int | None:
        conn = self._ensure_conn_sync()
        row = conn.execute(
            "SELECT user_id FROM support_targets WHERE admin_msg_id = ?",
            (admin_msg_id,),
        ).fetchone()
        return int(row["user_id"]) if row is not None else None

    async def get_support_target(self, admin_msg_id: int) -> int | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_support_target_sync, admin_msg_id)

    def _checkpoint_sync(self, events, cursors, refs, restore):
        conn = self._ensure_conn_sync()
        with conn:
            if restore is not None:
                # A local checkpoint is authoritative even when all events were cleared.
                for table in ("message_state", "events", "chat_cursors", "users", "notified_users"):
                    if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                        return False
                conn.executemany(
                    """INSERT INTO users (user_id,label,origin_lat,origin_lon,home_lat,home_lon,
                       home_label,work_lat,work_lon,work_label,radius_m,alerts_enabled,updated_at)
                       VALUES (:user_id,:label,:origin_lat,:origin_lon,:home_lat,:home_lon,
                       :home_label,:work_lat,:work_lon,:work_label,:radius_m,:alerts_enabled,:updated_at)""",
                    restore.get("users", []),
                )
                conn.executemany("INSERT OR IGNORE INTO notified_users VALUES (?, ?)",
                                 [(int(uid), time.time()) for uid in restore.get("notified_user_ids", [])])
            self._save_events_sync(events, commit=False)
            self._set_cursors_sync(cursors, time.time(), commit=False)
            conn.execute("INSERT OR REPLACE INTO message_state VALUES (1, ?)", (json.dumps(refs),))
        return True

    async def checkpoint(self, events, cursors, refs, restore=None):
        async with self._lock:
            return await asyncio.to_thread(self._checkpoint_sync, events, cursors, refs, restore)

    def _load_refs_sync(self):
        row = self._ensure_conn_sync().execute("SELECT refs FROM message_state WHERE id=1").fetchone()
        return json.loads(row[0]) if row else []

    async def load_refs(self):
        async with self._lock:
            return await asyncio.to_thread(self._load_refs_sync)
