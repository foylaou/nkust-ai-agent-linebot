"""
LINE Bot + Google ADK
=====================

FastAPI 伺服器,接收 LINE Messaging API 的 webhook,
把使用者訊息轉送給 ADK agent,再把 agent 的回覆送回 LINE。

啟動:
    uvicorn main:app --reload --port 8000

LINE webhook URL 範例(用 ngrok):
    https://<your-ngrok-id>.ngrok-free.app/callback
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from linebot.v3 import WebhookParser
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    AsyncApiClient,
    AsyncMessagingApi,
    Configuration,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    TextMessage,
    FlexMessage,
)
from linebot.v3.webhooks import (
    MessageEvent, TextMessageContent, PostbackEvent,
    GroupSource, RoomSource,
)

from agent import (
    chat,
    confirm_calendar_create, cancel_calendar_create,
    confirm_calendar_delete,  cancel_calendar_delete,
    confirm_calendar_update,  cancel_calendar_update,
    confirm_email_send,       cancel_email_send,
    order_deadline_watcher,
)

# agent.py 已把 src/lib、src/muilt-agents 加進 sys.path,
# 這裡再補 src/controller 讓 controllers 可被 import
import sys
from pathlib import Path
_CTRL_DIR = Path(__file__).resolve().parent / "src" / "controller"
if str(_CTRL_DIR) not in sys.path:
    sys.path.insert(0, str(_CTRL_DIR))

from oauth_controller import router as oauth_router  # noqa: E402
from liff_controller import router as liff_router  # noqa: E402
from quote_store import get_quote_store  # noqa: E402

_quote_store = get_quote_store()

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("line-adk")


# ==========================================
# 環境變數檢查
# ==========================================

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")

if not LINE_CHANNEL_SECRET or not LINE_CHANNEL_ACCESS_TOKEN:
    raise RuntimeError(
        "請在 .env 設定 LINE_CHANNEL_SECRET 與 LINE_CHANNEL_ACCESS_TOKEN"
    )


# ==========================================
# LINE SDK 初始化(v3)
# AsyncApiClient 內部用 aiohttp,需要在 event loop 中建立,
# 所以放在 webhook handler 裡用 async with 取得。
# ==========================================

_configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
parser = WebhookParser(LINE_CHANNEL_SECRET)


# ==========================================
# FastAPI app
# ==========================================

def _strip_mentions(text: str, mentionees) -> str:
    """把 @BotName 等 mention 標記從訊息文字中移除。"""
    # 從後往前刪，避免 index 位移
    spans = sorted(
        [(m.index, m.index + m.length) for m in mentionees],
        reverse=True,
    )
    chars = list(text)
    for start, end in spans:
        del chars[start:end]
    return "".join(chars).strip()


def _remember_sent_messages(resp, messages, user_id: str) -> None:
    """把 reply API 回應裡的 message id 與訊息內容存到 QuoteStore,
    之後使用者用 LINE 回覆功能引用這些訊息時, 可以撈回原文當作 context。"""
    sent = getattr(resp, "sent_messages", None) if resp else None
    if not sent:
        return
    for sent_msg, msg in zip(sent, messages):
        msg_id = getattr(sent_msg, "id", None)
        if not msg_id:
            continue
        if isinstance(msg, TextMessage):
            text = msg.text
            mtype = "text"
        elif isinstance(msg, FlexMessage):
            text = getattr(msg, "alt_text", "") or "(Flex 訊息)"
            mtype = "flex"
        else:
            text = getattr(msg, "alt_text", None) or str(type(msg).__name__)
            mtype = "other"
        try:
            _quote_store.remember(
                msg_id,
                text=text,
                author="bot",
                user_id=user_id,
                message_type=mtype,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to remember sent message id=%s", msg_id)


app = FastAPI(title="LINE Bot x Google ADK")


@app.on_event("startup")
async def _startup():
    import asyncio
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    asyncio.create_task(order_deadline_watcher(token))

_templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
app.mount("/public", StaticFiles(directory=str(Path(__file__).resolve().parent / "public")), name="public")

# OAuth 與 LIFF 路由
app.include_router(oauth_router)
app.include_router(liff_router)


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return _templates.TemplateResponse("home.html", {"request": request})


@app.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request):
    return _templates.TemplateResponse("privacy.html", {"request": request})


@app.get("/terms", response_class=HTMLResponse)
async def terms(request: Request):
    return _templates.TemplateResponse("terms.html", {"request": request})


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "line-adk-bot"}


@app.post("/callback")
async def callback(
    request: Request,
    x_line_signature: str = Header(None),
):
    """LINE webhook entrypoint."""
    body = (await request.body()).decode("utf-8")
    logger.info("Received webhook body: %s", body)

    if not x_line_signature:
        raise HTTPException(status_code=400, detail="Missing X-Line-Signature header")

    try:
        events = parser.parse(body, x_line_signature)
    except InvalidSignatureError:
        logger.warning("Invalid signature")
        raise HTTPException(status_code=400, detail="Invalid signature")

    # AsyncApiClient 需要在 event loop 中建立,因此每次 webhook 用 async with
    async with AsyncApiClient(_configuration) as api_client:
        line_api = AsyncMessagingApi(api_client)

        for event in events:
            # ── Postback（Flex 按鈕回呼）──────────────────────────────
            if isinstance(event, PostbackEvent):
                data    = event.postback.data
                user_id = event.source.user_id or "anonymous"

                _POSTBACK = {
                    "calendar:confirm":        confirm_calendar_create,
                    "calendar:cancel":         cancel_calendar_create,
                    "calendar:confirm_delete": confirm_calendar_delete,
                    "calendar:cancel_delete":  cancel_calendar_delete,
                    "calendar:confirm_update": confirm_calendar_update,
                    "calendar:cancel_update":  cancel_calendar_update,
                    "email:confirm_send":      confirm_email_send,
                    "email:cancel_send":       cancel_email_send,
                }
                handler = _POSTBACK.get(data)
                if handler is None:
                    continue

                # 顯示「正在輸入中」動畫（僅 1:1 聊天有效）
                pb_is_group = isinstance(event.source, (GroupSource, RoomSource))
                if not pb_is_group and event.source.user_id:
                    try:
                        await line_api.show_loading_animation(
                            ShowLoadingAnimationRequest(
                                chatId=event.source.user_id,
                                loadingSeconds=20,
                            )
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("Failed to show loading animation (postback)")

                reply_text, flex_data = await handler(user_id)

                pb_message = TextMessage(text=reply_text)
                try:
                    resp = await line_api.reply_message(
                        ReplyMessageRequest(reply_token=event.reply_token, messages=[pb_message])
                    )
                    _remember_sent_messages(resp, [pb_message], user_id)
                except Exception:
                    logger.exception("Failed to reply postback")
                continue

            # ── 文字訊息 ─────────────────────────────────────────────
            if not isinstance(event, MessageEvent):
                continue
            if not isinstance(event.message, TextMessageContent):
                continue

            user_id   = event.source.user_id or "anonymous"
            user_text = event.message.text
            is_group  = isinstance(event.source, (GroupSource, RoomSource))

            # 把使用者送來的訊息也記下來, 之後若被他人 (或自己) 回覆引用可以撈回原文
            try:
                _quote_store.remember(
                    event.message.id,
                    text=user_text,
                    author="user",
                    user_id=user_id,
                )
            except Exception:  # noqa: BLE001
                logger.exception("Failed to remember incoming message")

            # 若使用者用 LINE「回覆」功能引用一則訊息, 撈回原文當作 context
            quoted_id = getattr(event.message, "quoted_message_id", None)
            if quoted_id:
                quoted = _quote_store.lookup(quoted_id)
                if quoted and quoted.get("text"):
                    role = "你" if quoted.get("author") == "bot" else "對方"
                    user_text = (
                        f"[使用者引用了{role}先前的訊息: \"{quoted['text']}\"]\n\n"
                        f"{user_text}"
                    )
                    logger.info("[%s] quoted_message_id=%s resolved", user_id, quoted_id)
                else:
                    logger.info("[%s] quoted_message_id=%s not found in store", user_id, quoted_id)

            # 群組/聊天室：只在 @mention 機器人時才回應
            if is_group:
                mention = getattr(event.message, "mention", None)
                mentionees = (mention.mentionees or []) if mention else []
                bot_mentioned = any(getattr(m, "is_self", False) for m in mentionees)
                if not bot_mentioned:
                    continue
                # 把所有 @tag 文字從訊息中移除，只保留真正的問題
                user_text = _strip_mentions(user_text, mentionees)
                if not user_text:
                    continue

            logger.info("[%s%s] %s", user_id, " (group)" if is_group else "", user_text)

            # 顯示「正在輸入中」動畫（僅 1:1 聊天有效，群組/聊天室不支援）
            if not is_group and event.source.user_id:
                try:
                    await line_api.show_loading_animation(
                        ShowLoadingAnimationRequest(
                            chat_id=event.source.user_id,
                            loading_seconds=20,
                        )
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("Failed to show loading animation")

            # 呼叫 ADK multi-agent，回傳 (文字, Flex dict | None)
            group_id = getattr(event.source, "group_id", None) or getattr(event.source, "room_id", None)
            try:
                reply_text, flex_data = await chat(
                    user_id=user_id, text=user_text, group_id=group_id
                )
            except Exception as e:  # noqa: BLE001
                logger.exception("Agent error")
                reply_text, flex_data = f"抱歉，我這邊出了點狀況：{e}", None

            # 組 LINE 訊息
            # flex_data 可以是單張 dict 或多張 list[dict]
            # 每張 dict 可帶 prepend_text（先送文字再送 Flex 卡）
            messages = []
            if flex_data:
                cards = flex_data if isinstance(flex_data, list) else [flex_data]
                for card in cards:
                    prepend = card.pop("prepend_text", None)
                    if prepend:
                        messages.append(TextMessage(text=prepend[:5000]))
                    messages.append(FlexMessage.from_dict({
                        "type": "flex",
                        "altText": card.get("altText", reply_text[:100]),
                        "contents": card["contents"],
                    }))
                # LINE 一次最多 5 則
                messages = messages[:5]
            else:
                if len(reply_text) > 5000:
                    reply_text = reply_text[:4990] + "...(略)"
                messages = [TextMessage(text=reply_text)]

            # 回覆 LINE（reply token 只能用一次，有效期約 30 秒）
            try:
                resp = await line_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=messages,
                    )
                )
                _remember_sent_messages(resp, messages, user_id)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to reply LINE")

    return {"status": "ok"}
