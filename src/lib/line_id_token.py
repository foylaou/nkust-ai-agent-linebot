"""
LINE ID Token 驗證

呼叫 LINE 官方 verify endpoint,驗 LIFF 前端拿到的 ID token,
回傳 payload(含 sub = LINE user_id)。

文件: https://developers.line.biz/en/reference/line-login/#verify-id-token
"""

from __future__ import annotations

import logging
import os
from typing import Any

import requests

logger = logging.getLogger(__name__)

_VERIFY_URL = "https://api.line.me/oauth2/v2.1/verify"


def verify_id_token(id_token: str) -> dict[str, Any] | None:
    """
    驗證 LINE LIFF 給的 ID token。

    Returns:
        dict: 成功的話包含 sub / aud / exp / name / picture 等欄位
        None: 驗證失敗 / token 過期 / channel id 不符
    """
    channel_id = os.environ.get("LINE_CHANNEL_ID", "").strip()
    if not channel_id:
        raise RuntimeError(
            "LINE_CHANNEL_ID 未設定 — 請填 LINE Login channel 的 Channel ID\n"
            "(注意:LIFF 已改掛在 LINE Login channel,不是 Messaging API channel)"
        )

    try:
        resp = requests.post(
            _VERIFY_URL,
            data={"id_token": id_token, "client_id": channel_id},
            timeout=5,
        )
    except requests.RequestException as e:
        logger.warning("LINE verify endpoint 連線失敗: %s", e)
        return None

    if resp.status_code != 200:
        logger.warning("LINE verify 失敗 [%s]: %s", resp.status_code, resp.text[:200])
        return None
    return resp.json()
