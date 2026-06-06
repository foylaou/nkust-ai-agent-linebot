"""
OAuth Token 儲存(Postgres)

按 (line_user_id, provider) 隔離每個 LINE 使用者的 Google token。
load_credentials 會自動處理 refresh — token 過期時刷新,並把新 token 寫回 DB。

DB schema 由 db/init.sql 建立。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Iterable

logger = logging.getLogger(__name__)

# Lazy import,讓沒裝 psycopg2 的測試環境也能 import 此模組(只是不能用)
try:
    import psycopg2
    import psycopg2.extras
    _PG_AVAILABLE = True
except ImportError:
    _PG_AVAILABLE = False

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleAuthRequest


# ============================================================
# DSN
# ============================================================

def _dsn() -> str:
    dsn = os.environ.get("POSTGRES_DSN")
    if dsn:
        return dsn
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    db = os.environ.get("POSTGRES_DB", "adk_memory")
    user = os.environ.get("POSTGRES_USER", "postgres")
    password = os.environ.get("POSTGRES_PASSWORD", "")
    return f"host={host} port={port} dbname={db} user={user} password={password}"


def _check_pg():
    if not _PG_AVAILABLE:
        raise RuntimeError("psycopg2 未安裝,請執行: pip install psycopg2-binary")


# ============================================================
# Public API
# ============================================================

def save_credentials(
    line_user_id: str,
    creds: Credentials,
    scopes: Iterable[str],
    provider: str = "google",
) -> None:
    """寫入或更新 token(UPSERT)。"""
    _check_pg()
    payload = json.loads(creds.to_json())  # 已含 access/refresh/client_id 等
    scopes_list = list(scopes)
    with psycopg2.connect(_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO oauth_tokens
                    (line_user_id, provider, scopes, token_json, updated_at)
                VALUES
                    (%s, %s, %s, %s::jsonb, now())
                ON CONFLICT (line_user_id, provider) DO UPDATE
                SET scopes     = EXCLUDED.scopes,
                    token_json = EXCLUDED.token_json,
                    updated_at = now()
                """,
                (line_user_id, provider, scopes_list, json.dumps(payload)),
            )
    logger.info("[oauth_store] saved token for %s (%s)", line_user_id, provider)


def load_credentials(
    line_user_id: str,
    provider: str = "google",
) -> Credentials | None:
    """
    讀取 token,若已過期則用 refresh_token 自動刷新並寫回 DB。

    Returns:
        Credentials: 可直接用 google.googleapiclient.discovery.build(..., credentials=creds)
        None: 該使用者尚未授權,或 refresh 失敗(refresh token revoked 等)
    """
    _check_pg()
    with psycopg2.connect(_dsn()) as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(
                """
                SELECT token_json, scopes
                FROM oauth_tokens
                WHERE line_user_id = %s AND provider = %s
                """,
                (line_user_id, provider),
            )
            row = cur.fetchone()
    if not row:
        return None

    info = row["token_json"]
    if isinstance(info, str):
        info = json.loads(info)
    scopes = list(row["scopes"])
    creds = Credentials.from_authorized_user_info(info, scopes=scopes)

    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(GoogleAuthRequest())
            save_credentials(line_user_id, creds, scopes, provider=provider)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "[oauth_store] refresh failed for %s: %s", line_user_id, e
            )
            return None
    return creds


def delete_credentials(line_user_id: str, provider: str = "google") -> None:
    """撤銷:從 DB 刪除該使用者的 token。"""
    _check_pg()
    with psycopg2.connect(_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM oauth_tokens WHERE line_user_id = %s AND provider = %s",
                (line_user_id, provider),
            )
    logger.info("[oauth_store] deleted token for %s (%s)", line_user_id, provider)
