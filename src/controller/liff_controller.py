"""
LIFF Controller — 渲染 LIFF 入口與完成頁

  GET /liff/oauth : LIFF 入口,前端拿 ID token 後 redirect 到 /oauth/google/start
  GET /liff/done  : 授權成功後的完成頁,1.5 秒自動 closeWindow()
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

router = APIRouter()

# templates 在專案根的 templates/
_TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


def _liff_id() -> str:
    v = os.environ.get("LIFF_ID", "").strip()
    if not v:
        raise RuntimeError(
            "LIFF_ID 未設定 — 在 LINE Developers Console → LINE Login channel → LIFF 取得\n"
            "(LIFF 已改掛在 LINE Login channel,需先建立並連結到 Messaging API channel)"
        )
    return v


@router.get("/liff/oauth", response_class=HTMLResponse)
async def liff_oauth(request: Request):
    return templates.TemplateResponse(
        "liff_oauth.html", {"request": request, "liff_id": _liff_id()}
    )


@router.get("/liff/done", response_class=HTMLResponse)
async def liff_done(request: Request):
    return templates.TemplateResponse(
        "liff_done.html", {"request": request, "liff_id": _liff_id()}
    )
