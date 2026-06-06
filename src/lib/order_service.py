"""訂餐接龍服務 — 管理群組訂單 session 與每人的品項。"""
from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import psycopg2
import pytz

TZ = pytz.timezone("Asia/Taipei")

# 每次有群組訊息時更新，讓 order_agent tools 可以拿到 group_id
_user_group_ctx: dict[str, str] = {}


def set_user_group(user_id: str, group_id: str) -> None:
    _user_group_ctx[user_id] = group_id


def get_user_group(user_id: str) -> str:
    return _user_group_ctx.get(user_id, "")


@dataclass
class OrderSession:
    id: int
    group_id: str
    title: str
    deadline: Optional[datetime]
    status: str          # 'open' | 'closed'
    creator_id: str
    created_at: datetime
    unit: Optional[str] = None   # '杯' | '份' | None(沿用 keyword fallback)


@dataclass
class OrderItem:
    session_id: int
    user_id: str
    display_name: str
    items: list[str]
    updated_at: datetime


class OrderService:
    """
    所有操作都提供 async 介面（asyncio.to_thread 包裝 psycopg2）。
    """

    def __init__(self):
        self._params = dict(
            host=os.getenv("POSTGRES_HOST", "localhost"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            dbname=os.getenv("POSTGRES_DB", "adk_memory"),
            user=os.getenv("POSTGRES_USER", "postgres"),
            password=os.getenv("POSTGRES_PASSWORD", "secret"),
        )
        self._ensure_tables()

    # ── 連線 ──────────────────────────────────────────────────────────────────

    def _conn(self):
        return psycopg2.connect(**self._params)

    def _ensure_tables(self):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS order_sessions (
                        id          SERIAL PRIMARY KEY,
                        group_id    TEXT        NOT NULL,
                        title       TEXT        NOT NULL DEFAULT '訂單',
                        deadline    TIMESTAMPTZ,
                        status      TEXT        NOT NULL DEFAULT 'open',
                        creator_id  TEXT        NOT NULL,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        unit        TEXT
                    );
                    ALTER TABLE order_sessions ADD COLUMN IF NOT EXISTS unit TEXT;
                    CREATE TABLE IF NOT EXISTS order_items (
                        id           SERIAL PRIMARY KEY,
                        session_id   INT         NOT NULL REFERENCES order_sessions(id) ON DELETE CASCADE,
                        user_id      TEXT        NOT NULL,
                        display_name TEXT        NOT NULL,
                        items        TEXT[]      NOT NULL DEFAULT '{}',
                        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE(session_id, user_id)
                    );
                    CREATE TABLE IF NOT EXISTS user_nicknames (
                        user_id     TEXT PRIMARY KEY,
                        nickname    TEXT        NOT NULL,
                        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """)
            conn.commit()

    # ── Session ───────────────────────────────────────────────────────────────

    async def start_session(self, group_id: str, title: str,
                            deadline: Optional[datetime], creator_id: str) -> OrderSession:
        return await asyncio.to_thread(self._start_session, group_id, title, deadline, creator_id)

    def _start_session(self, group_id, title, deadline, creator_id) -> OrderSession:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE order_sessions SET status='closed' WHERE group_id=%s AND status='open'",
                    (group_id,)
                )
                cur.execute(
                    """INSERT INTO order_sessions (group_id, title, deadline, creator_id)
                       VALUES (%s,%s,%s,%s)
                       RETURNING id, group_id, title, deadline, status, creator_id, created_at, unit""",
                    (group_id, title, deadline, creator_id)
                )
                row = cur.fetchone()
            conn.commit()
        return OrderSession(*row)

    async def get_active_session(self, group_id: str) -> Optional[OrderSession]:
        return await asyncio.to_thread(self._get_active_session, group_id)

    def _get_active_session(self, group_id) -> Optional[OrderSession]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, group_id, title, deadline, status, creator_id, created_at, unit
                       FROM order_sessions WHERE group_id=%s AND status='open' LIMIT 1""",
                    (group_id,)
                )
                row = cur.fetchone()
        return OrderSession(*row) if row else None

    async def get_active_sessions_for_user(self, user_id: str) -> list[OrderSession]:
        return await asyncio.to_thread(self._active_sessions_for_user, user_id)

    def _active_sessions_for_user(self, user_id) -> list[OrderSession]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, group_id, title, deadline, status, creator_id, created_at, unit
                       FROM order_sessions WHERE status='open'"""
                )
                rows = cur.fetchall()
        return [OrderSession(*r) for r in rows]

    async def set_session_unit(self, session_id: int, unit: str) -> None:
        await asyncio.to_thread(self._set_session_unit, session_id, unit)

    def _set_session_unit(self, session_id: int, unit: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE order_sessions SET unit=%s WHERE id=%s",
                    (unit, session_id),
                )
            conn.commit()

    async def close_session(self, session_id: int) -> None:
        await asyncio.to_thread(self._close_session, session_id)

    def _close_session(self, session_id):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE order_sessions SET status='closed' WHERE id=%s", (session_id,))
            conn.commit()

    async def get_expired_sessions(self) -> list[OrderSession]:
        return await asyncio.to_thread(self._get_expired)

    def _get_expired(self) -> list[OrderSession]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, group_id, title, deadline, status, creator_id, created_at, unit
                       FROM order_sessions
                       WHERE status='open' AND deadline IS NOT NULL AND deadline <= NOW()"""
                )
                rows = cur.fetchall()
        return [OrderSession(*r) for r in rows]

    # ── Order items ───────────────────────────────────────────────────────────

    async def add_order(self, session_id: int, user_id: str,
                        display_name: str, items: list[str]) -> None:
        await asyncio.to_thread(self._add_order, session_id, user_id, display_name, items)

    def _add_order(self, session_id, user_id, display_name, items):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO order_items (session_id, user_id, display_name, items)
                       VALUES (%s,%s,%s,%s)
                       ON CONFLICT (session_id, user_id) DO UPDATE
                       SET display_name=EXCLUDED.display_name,
                           items=order_items.items || EXCLUDED.items,
                           updated_at=NOW()""",
                    (session_id, user_id, display_name, items)
                )
            conn.commit()

    async def cancel_order(self, session_id: int, user_id: str) -> bool:
        return await asyncio.to_thread(self._cancel_order, session_id, user_id)

    def _cancel_order(self, session_id, user_id) -> bool:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM order_items WHERE session_id=%s AND user_id=%s",
                    (session_id, user_id)
                )
                deleted = cur.rowcount > 0
            conn.commit()
        return deleted

    async def get_orders(self, session_id: int) -> list[OrderItem]:
        return await asyncio.to_thread(self._get_orders, session_id)

    def _get_orders(self, session_id) -> list[OrderItem]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT session_id, user_id, display_name, items, updated_at
                       FROM order_items WHERE session_id=%s ORDER BY updated_at""",
                    (session_id,)
                )
                rows = cur.fetchall()
        return [OrderItem(*r) for r in rows]

    # ── Nicknames ─────────────────────────────────────────────────────────────

    async def bind_nickname(self, user_id: str, nickname: str) -> None:
        await asyncio.to_thread(self._bind_nickname, user_id, nickname)

    def _bind_nickname(self, user_id, nickname):
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO user_nicknames (user_id, nickname) VALUES (%s,%s)
                       ON CONFLICT (user_id) DO UPDATE SET nickname=EXCLUDED.nickname, updated_at=NOW()""",
                    (user_id, nickname)
                )
            conn.commit()

    async def get_nickname(self, user_id: str) -> Optional[str]:
        return await asyncio.to_thread(self._get_nickname, user_id)

    def _get_nickname(self, user_id) -> Optional[str]:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT nickname FROM user_nicknames WHERE user_id=%s", (user_id,))
                row = cur.fetchone()
        return row[0] if row else None


# ── 工具函式 ──────────────────────────────────────────────────────────────────

def parse_deadline(text: str) -> Optional[datetime]:
    """從字串（如「截止09:30」「10點半」）解析今日/明日的截止時間。"""
    now = datetime.now(TZ)

    m = re.search(r'(\d{1,2})[：:](\d{2})', text)
    if m:
        h, mn = int(m.group(1)), int(m.group(2))
    else:
        m2 = re.search(r'(\d+)點半', text)
        if m2:
            h, mn = int(m2.group(1)), 30
        else:
            m3 = re.search(r'(\d+)點', text)
            if m3:
                h, mn = int(m3.group(1)), 0
            else:
                return None

    dt = now.replace(hour=h, minute=mn, second=0, microsecond=0)
    if dt <= now:
        dt += timedelta(days=1)
    return dt


def parse_items(text: str) -> list[str]:
    """將使用者輸入的訂單文字拆成品項清單。"""
    # 先按換行拆，再過濾空行
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines if lines else [text.strip()]


def get_line_display_name(user_id: str, group_id: Optional[str] = None) -> str:
    """透過 LINE API 取得使用者顯示名稱，失敗時回傳 user_id 前 8 碼。"""
    import requests
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        if group_id:
            url = f"https://api.line.me/v2/bot/group/{group_id}/member/{user_id}"
        else:
            url = f"https://api.line.me/v2/bot/profile/{user_id}"
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.ok:
            return resp.json().get("displayName", user_id[:8])
    except Exception:
        pass
    return user_id[:8]


def format_relay_text(session: OrderSession, orders: list[OrderItem]) -> str:
    """產生傳統接龍格式文字。"""
    from Flex_Factory import order_unit
    cutoff = (session.deadline.astimezone(TZ).strftime("%H:%M")
              if session.deadline else "手動結單")
    lines = [f"📋 {session.title}（截止 {cutoff}）\n"]
    total = 0
    for order in orders:
        for i, item in enumerate(order.items):
            prefix = f"{order.display_name}-" if i == 0 else "   "
            lines.append(f"{prefix}{item}")
            total += 1
    lines.append(f"\n共 {len(orders)} 人，{total} {order_unit(session)}")
    return "\n".join(lines)
