"""
OAuth state 簽章

把 LINE user_id 與 PKCE code_verifier 包進 Google OAuth flow 的 state 參數,
用 HMAC-SHA256 防偽造,並帶 TTL 防 replay。

格式:  base64url( <json_payload> + b"." + <hmac_sig> )
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

_DEFAULT_TTL = 600  # 10 分鐘


def _secret() -> bytes:
    s = os.environ.get("OAUTH_STATE_SECRET", "")
    if not s:
        raise RuntimeError("OAUTH_STATE_SECRET 未設定 — 請在 .env 填入足夠長的隨機字串")
    return s.encode("utf-8")


def make_state(line_user_id: str, code_verifier: str, ttl_seconds: int = _DEFAULT_TTL) -> str:
    payload = {
        "uid": line_user_id,
        "cv": code_verifier,
        "exp": int(time.time()) + ttl_seconds,
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(_secret(), body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(body + b"." + sig).decode("ascii")


def verify_state(state: str) -> tuple[str, str] | None:
    """驗證 state,回傳 (line_user_id, code_verifier);失敗或過期回 None。"""
    try:
        raw = base64.urlsafe_b64decode(state.encode("ascii"))
        body, sig = raw.rsplit(b".", 1)
        expected = hmac.new(_secret(), body, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(body)
        if payload.get("exp", 0) < int(time.time()):
            return None
        uid = payload.get("uid")
        cv = payload.get("cv")
        if not uid or not cv:
            return None
        return uid, cv
    except Exception:
        return None
