"""
Quote mapping store: LINE message_id -> message text content.

當使用者用 LINE 的「回覆」功能引用一則舊訊息時, webhook 只會帶
`quotedMessageId`, 不會夾帶原文. 這個模組負責把 bot 送出的訊息與
使用者送來的訊息都記下來, 之後可用 message id 撈回內容當作 context.

後端選擇:
  QUOTE_BACKEND=postgres  -> PostgreSQL (table: line_quote_messages, 含 expires_at)
  QUOTE_BACKEND=redis     -> Redis (含 TTL)
  QUOTE_BACKEND=inmemory  -> 內建 LRU dict
  未設定                   -> 跟著 MEMORY_BACKEND, 否則 inmemory
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import OrderedDict
from threading import RLock
from typing import Optional

logger = logging.getLogger(__name__)

_DEFAULT_TTL_SECONDS = 7 * 24 * 3600   # 7 天
_INMEMORY_MAX_ENTRIES = 5000


class _InMemoryStore:
    def __init__(self, max_size: int = _INMEMORY_MAX_ENTRIES) -> None:
        self._data: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._lock = RLock()
        self._max = max_size

    def set(self, key: str, value: dict, ttl: int) -> None:
        expires = time.time() + ttl
        with self._lock:
            self._data[key] = (expires, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def get(self, key: str) -> Optional[dict]:
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            expires, value = item
            if expires < time.time():
                self._data.pop(key, None)
                return None
            return value


class _RedisStore:
    _PREFIX = "line:quote:"

    def __init__(self) -> None:
        import redis  # type: ignore
        host = os.environ.get("REDIS_HOST", "localhost")
        port = int(os.environ.get("REDIS_PORT", "6379"))
        password = os.environ.get("REDIS_PASSWORD") or None
        db = int(os.environ.get("REDIS_DB", "0"))
        self._client = redis.Redis(
            host=host, port=port, password=password, db=db,
            decode_responses=True,
        )
        self._client.ping()
        logger.info("[QuoteStore] Redis 後端就緒 host=%s db=%d", host, db)

    def set(self, key: str, value: dict, ttl: int) -> None:
        self._client.setex(
            f"{self._PREFIX}{key}",
            ttl,
            json.dumps(value, ensure_ascii=False),
        )

    def get(self, key: str) -> Optional[dict]:
        raw = self._client.get(f"{self._PREFIX}{key}")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None


class _PostgresStore:
    """PostgreSQL 後端. Table 自動建立, TTL 以 expires_at 欄位實作."""

    _CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS line_quote_messages (
            message_id    TEXT        PRIMARY KEY,
            text          TEXT        NOT NULL,
            author        TEXT        NOT NULL,
            user_id       TEXT,
            message_type  TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at    TIMESTAMPTZ NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_line_quote_expires
            ON line_quote_messages (expires_at);
    """

    def __init__(self) -> None:
        import psycopg2  # type: ignore
        self._psycopg2 = psycopg2

        dsn = os.environ.get("POSTGRES_DSN")
        if not dsn:
            host = os.environ.get("POSTGRES_HOST", "localhost")
            port = os.environ.get("POSTGRES_PORT", "5432")
            dbname = os.environ.get("POSTGRES_DB", "adk_memory")
            user = os.environ.get("POSTGRES_USER", "postgres")
            password = os.environ.get("POSTGRES_PASSWORD", "")
            dsn = (
                f"host={host} port={port} dbname={dbname} "
                f"user={user} password={password}"
            )
        self._dsn = dsn

        conn = self._psycopg2.connect(self._dsn)
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(self._CREATE_TABLE)
        finally:
            conn.close()
        logger.info("[QuoteStore] PostgreSQL 後端就緒, table=line_quote_messages")

    def set(self, key: str, value: dict, ttl: int) -> None:
        from datetime import datetime, timedelta, timezone
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
        conn = self._psycopg2.connect(self._dsn)
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO line_quote_messages
                            (message_id, text, author, user_id, message_type, expires_at)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (message_id) DO UPDATE SET
                            text         = EXCLUDED.text,
                            author       = EXCLUDED.author,
                            user_id      = EXCLUDED.user_id,
                            message_type = EXCLUDED.message_type,
                            expires_at   = EXCLUDED.expires_at
                        """,
                        (
                            key,
                            value.get("text", ""),
                            value.get("author", ""),
                            value.get("user_id", "") or None,
                            value.get("message_type", "text"),
                            expires_at,
                        ),
                    )
        finally:
            conn.close()

    def get(self, key: str) -> Optional[dict]:
        conn = self._psycopg2.connect(self._dsn)
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT text, author, user_id, message_type,
                               EXTRACT(EPOCH FROM created_at)::BIGINT,
                               expires_at
                        FROM line_quote_messages
                        WHERE message_id = %s
                        """,
                        (key,),
                    )
                    row = cur.fetchone()
        finally:
            conn.close()
        if not row:
            return None
        text, author, user_id, message_type, ts, expires_at = row
        # TTL 過期就丟棄 (順便刪掉)
        from datetime import datetime, timezone
        if expires_at and expires_at < datetime.now(timezone.utc):
            try:
                conn = self._psycopg2.connect(self._dsn)
                with conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM line_quote_messages WHERE message_id = %s",
                            (key,),
                        )
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            return None
        return {
            "text":         text,
            "author":       author,
            "user_id":      user_id or "",
            "message_type": message_type or "text",
            "ts":           int(ts) if ts else 0,
        }


class QuoteStore:
    def __init__(self) -> None:
        backend = (
            os.environ.get("QUOTE_BACKEND")
            or os.environ.get("MEMORY_BACKEND")
            or "inmemory"
        ).lower().strip()

        if backend == "postgres":
            try:
                self._impl = _PostgresStore()
                self._name = "postgres"
            except Exception as e:  # noqa: BLE001
                logger.warning("[QuoteStore] Postgres 初始化失敗 (%s), 改用 inmemory", e)
                self._impl = _InMemoryStore()
                self._name = "inmemory"
        elif backend == "redis":
            try:
                self._impl = _RedisStore()
                self._name = "redis"
            except Exception as e:  # noqa: BLE001
                logger.warning("[QuoteStore] Redis 初始化失敗 (%s), 改用 inmemory", e)
                self._impl = _InMemoryStore()
                self._name = "inmemory"
        else:
            self._impl = _InMemoryStore()
            self._name = "inmemory"

        logger.info("[QuoteStore] 使用後端: %s", self._name)

    def remember(
        self,
        message_id: str,
        *,
        text: str,
        author: str,                # "user" / "bot"
        user_id: Optional[str] = None,
        message_type: str = "text",  # "text" / "flex" / "other"
        ttl: int = _DEFAULT_TTL_SECONDS,
    ) -> None:
        if not message_id or not text:
            return
        try:
            self._impl.set(
                message_id,
                {
                    "text":         text[:5000],
                    "author":       author,
                    "user_id":      user_id or "",
                    "message_type": message_type,
                    "ts":           int(time.time()),
                },
                ttl,
            )
        except Exception:
            logger.exception("[QuoteStore] remember 失敗 id=%s", message_id)

    def lookup(self, message_id: str) -> Optional[dict]:
        if not message_id:
            return None
        try:
            return self._impl.get(message_id)
        except Exception:
            logger.exception("[QuoteStore] lookup 失敗 id=%s", message_id)
            return None


_singleton: Optional[QuoteStore] = None


def get_quote_store() -> QuoteStore:
    global _singleton
    if _singleton is None:
        _singleton = QuoteStore()
    return _singleton
