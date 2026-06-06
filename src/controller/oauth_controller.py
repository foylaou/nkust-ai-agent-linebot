"""
OAuth Controller — Google 授權的 web flow

兩個 endpoint:
  GET /oauth/google/start    : 接 LIFF 過來的 LINE ID token,302 到 Google 授權頁
  GET /oauth/google/callback : Google 授權回來,換 token、存 DB、redirect /liff/done
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets

# 必須在 import oauthlib / google_auth_oauthlib 之前設定:
# 當使用者已授權過舊 scope (calendar.events),Google 在換 token 時會把舊+新 scope
# 都列出,oauthlib 預設會擋下「scope 比要求的多」的情況。放寬此檢查。
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import RedirectResponse
from google_auth_oauthlib.flow import Flow

from line_id_token import verify_id_token
from oauth_state import make_state, verify_state
from oauth_store import save_credentials

logger = logging.getLogger(__name__)
router = APIRouter()


GOOGLE_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    # 需要 full calendar 才能列出 calendarList 與寫入副日曆;
    # `calendar.events` 只有 event-level 權限,無法 list calendars。
    "https://www.googleapis.com/auth/calendar",
    "https://mail.google.com/",
]


def _client_secrets_path() -> str:
    p = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRETS", "src/secret/credentials.local.json")
    if not os.path.exists(p):
        raise RuntimeError(
            f"找不到 Google OAuth client secrets: {p}\n"
            "請從 GCP Console 下載 Web Application 類型的 client,放到該路徑。"
        )
    return p


def _redirect_uri() -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if not base:
        raise RuntimeError(
            "PUBLIC_BASE_URL 未設定 — 例如 https://xxx.ngrok-free.app 或正式網域"
        )
    return f"{base}/oauth/google/callback"


def _build_flow() -> Flow:
    return Flow.from_client_secrets_file(
        _client_secrets_path(),
        scopes=GOOGLE_SCOPES,
        redirect_uri=_redirect_uri(),
    )


def _generate_pkce() -> tuple[str, str]:
    """回傳 (code_verifier, code_challenge)，使用 S256 method。"""
    code_verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


# ============================================================
# /oauth/google/start
# ============================================================

@router.get("/oauth/google/start")
async def oauth_start(id_token: str = Query(..., description="LINE LIFF 給的 ID token")):
    profile = verify_id_token(id_token)
    if not profile or "sub" not in profile:
        raise HTTPException(status_code=401, detail="Invalid LINE ID token")

    line_user_id: str = profile["sub"]

    code_verifier, code_challenge = _generate_pkce()
    state = make_state(line_user_id, code_verifier)

    flow = _build_flow()
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        state=state,
        include_granted_scopes="true",
        code_challenge=code_challenge,
        code_challenge_method="S256",
    )
    logger.info("[oauth] redirect to Google for user %s", line_user_id)
    return RedirectResponse(url=auth_url, status_code=302)


# ============================================================
# /oauth/google/callback
# ============================================================

@router.get("/oauth/google/callback")
async def oauth_callback(
    code: str = Query(...),
    state: str = Query(...),
):
    result = verify_state(state)
    if not result:
        raise HTTPException(status_code=400, detail="Invalid or expired state")

    line_user_id, code_verifier = result

    flow = _build_flow()
    try:
        flow.fetch_token(code=code, code_verifier=code_verifier)
    except Exception as e:  # noqa: BLE001
        logger.exception("fetch_token failed")
        raise HTTPException(status_code=400, detail=f"Failed to exchange code: {e}")

    creds = flow.credentials
    save_credentials(line_user_id, creds, GOOGLE_SCOPES, provider="google")
    logger.info("[oauth] saved token for %s", line_user_id)

    return RedirectResponse(url="/liff/done", status_code=302)
