"""
ADK Multi-Agent Runner for LINE Bot
====================================

把 src/muilt-agents/root_agent (multi-agent 架構) 包成一個
給 LINE webhook 用的介面: `chat(user_id, text) -> (str, dict | None)`

回傳值:
  str       : 給 LINE 的文字回覆
  dict|None : FlexFactory 產生的 Flex dict（有時才有），格式為
              {"altText": str, "contents": dict}
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

_PROJ_ROOT = Path(__file__).resolve().parent
_SRC = _PROJ_ROOT / "src"
for _p in (_SRC / "lib", _SRC / "muilt-agents"):
    p_str = str(_p)
    if p_str not in sys.path:
        sys.path.insert(0, p_str)

import re

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types


def _strip_thinking(text: str) -> str:
    """移除 Gemma 4 / 思考模型輸出的思考過程文字。

    處理三種格式：
    - <think>...</think> 標籤
    - "Thinking Process:" 開頭的數字步驟清單
    - 開頭的英文 chain-of-thought（如 "The user wants..."），後接繁體中文答案
    """
    # 1. 移除 <think>...</think>
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()

    # 2. 偵測「英文 CoT 後接中文答案」格式
    #    若文字以英文句子（含特定 CoT 起手式）開頭，且後續存在 CJK 段落，
    #    保留從第一個中文段落（前面有空行）開始的部分。
    cot_starters = (
        r"^(?:The user (?:wants|is asking|asked|wishes)|"
        r"Based on (?:the|my)|"
        r"Looking at|"
        r"From the search results|"
        r"Summary (?:for|of)|"
        r"Here(?:'s| is) (?:a|the) summary|"
        r"Let me (?:search|analy[sz]e|think))"
    )
    if re.match(cot_starters, text):
        # 取第一個前面有空行的繁體中文段落為實際回覆起點
        m = re.search(r"\n\s*\n([^\n]*[一-鿿][^\n]*)", text)
        if m:
            return text[m.start(1):].strip()

    # 3. 移除 "Thinking Process:" 塊（Gemma 4 格式）
    if not re.match(r"Thinking Process:", text, re.IGNORECASE):
        return text

    # 找到最後一個數字步驟「N.  **xxx:**」
    steps = list(re.finditer(r"(?m)^\d+\.\s+\*\*", text))
    if not steps:
        # 沒有結構化步驟，找第一個 CJK 字元開始
        cjk = re.search(r"[一-鿿]", text)
        return text[cjk.start():].strip() if cjk else text

    last_step_pos = steps[-1].start()
    after_last = text[last_step_pos:]

    # 最後一步的第一行（可能在同一行末尾夾帶實際回覆）
    first_nl = after_last.find("\n")
    first_line = after_last[:first_nl] if first_nl != -1 else after_last

    cjk_in_line = re.search(r"[一-鿿]", first_line)
    if cjk_in_line:
        # 實際回覆從這行的 CJK 開始
        response = first_line[cjk_in_line.start():]
        if first_nl != -1:
            response += after_last[first_nl:]
    else:
        # 實際回覆在空行之後
        blank = re.search(r"\n\n+", after_last)
        response = after_last[blank.end():] if blank else after_last

    return response.strip()

from root_agent import root_agent
from UnifiedMemoryService import UnifiedMemoryService
from order_service import set_user_group
from conversation_logger import log_chat as _log_chat


APP_NAME = "line_adk_bot"

_session_service = InMemorySessionService()
_memory_service  = UnifiedMemoryService()

_runner = Runner(
    agent=root_agent,
    app_name=APP_NAME,
    session_service=_session_service,
    memory_service=_memory_service.backend,
)

_known_sessions: set[str] = set()


def _clear_stored_state(user_id: str, session_id: str, *keys: str) -> None:
    """直接清除 InMemorySessionService 儲存的 session state。

    InMemorySessionService.get_session() 回傳 deep copy，所以在 copy 上
    呼叫 pop() 不會影響實際儲存的 session。這個函式直接修改原始 storage。
    """
    try:
        stored = _session_service.sessions.get(APP_NAME, {}).get(user_id, {}).get(session_id)
        if stored:
            for key in keys:
                stored.state.pop(key, None)
    except Exception:
        pass


async def _ensure_session(user_id: str, session_id: str) -> None:
    key = f"{user_id}:{session_id}"
    if key in _known_sessions:
        return
    await _session_service.create_session(
        app_name=APP_NAME,
        user_id=user_id,
        session_id=session_id,
        state={"line_user_id": user_id},
    )
    _known_sessions.add(key)


async def confirm_calendar_create(user_id: str) -> tuple[str, dict | None]:
    """使用者按「同意」後，從 session state 取出待建行程並實際呼叫 Google Calendar API。"""
    import sys
    from pathlib import Path
    _lib = str(_PROJ_ROOT / "src" / "lib")
    if _lib not in sys.path:
        sys.path.insert(0, _lib)
    from oauth_store import load_credentials
    from googleapiclient.discovery import build

    session_id = user_id
    try:
        session = await _session_service.get_session(
            app_name=APP_NAME, user_id=user_id, session_id=session_id
        )
        if session and "__pending_calendar_create__" in session.state:
            pending = session.state["__pending_calendar_create__"]
            _clear_stored_state(user_id, session_id, "__pending_calendar_create__")
        else:
            pending = None
    except Exception:
        pending = None

    if not pending:
        return "此行程確認已處理或逾期，若需新增請重新說一次需求。", None

    creds = load_credentials(user_id, provider="google")
    if not creds:
        return "找不到授權資訊，請先完成 Google 授權。", None

    try:
        service = build("calendar", "v3", credentials=creds)
        event_body = {
            "summary": pending["summary"],
            "description": "由 PUPU Agent 自動建立",
            "start": {"dateTime": pending["start_time"], "timeZone": "Asia/Taipei"},
            "end":   {"dateTime": pending["end_time"],   "timeZone": "Asia/Taipei"},
        }
        cal_id = pending.get("calendar_id", "primary")
        cal_name = pending.get("calendar_name", "主要")
        result = service.events().insert(calendarId=cal_id, body=event_body).execute()
        return (
            f"✅ 行程「{pending['summary']}」已成功新增到「{cal_name}」！\n"
            f"連結：{result.get('htmlLink')}",
            None,
        )
    except Exception as e:
        return f"建立行事曆失敗：{e}", None


async def cancel_calendar_create(user_id: str) -> tuple[str, dict | None]:
    """使用者按「拒絕」後，清除 session state 中的待建行程。"""
    _clear_stored_state(user_id, user_id, "__pending_calendar_create__")
    return "已取消新增行程。", None


async def confirm_calendar_delete(user_id: str) -> tuple[str, dict | None]:
    """確認刪除行程。"""
    from oauth_store import load_credentials
    from googleapiclient.discovery import build

    try:
        session = await _session_service.get_session(app_name=APP_NAME, user_id=user_id, session_id=user_id)
        if session and "__pending_calendar_delete__" in session.state:
            pending = session.state["__pending_calendar_delete__"]
            _clear_stored_state(user_id, user_id, "__pending_calendar_delete__")
        else:
            pending = None
    except Exception:
        pending = None

    if not pending:
        return "此刪除確認已處理或逾期，若需刪除請重新說一次需求。", None

    creds = load_credentials(user_id, provider="google")
    if not creds:
        return "找不到授權資訊，請先完成 Google 授權。", None
    try:
        service = build("calendar", "v3", credentials=creds)
        cal_id = pending.get("calendar_id", "primary")
        cal_name = pending.get("calendar_name", "主要")
        service.events().delete(calendarId=cal_id, eventId=pending["event_id"]).execute()
        return f"✅ 已從「{cal_name}」刪除行程「{pending['summary']}」。", None
    except Exception as e:
        return f"刪除失敗：{e}", None


async def cancel_calendar_delete(user_id: str) -> tuple[str, dict | None]:
    _clear_stored_state(user_id, user_id, "__pending_calendar_delete__")
    return "已取消刪除行程。", None


async def confirm_calendar_update(user_id: str) -> tuple[str, dict | None]:
    """確認修改行程。"""
    from oauth_store import load_credentials
    from googleapiclient.discovery import build

    try:
        session = await _session_service.get_session(app_name=APP_NAME, user_id=user_id, session_id=user_id)
        if session and "__pending_calendar_update__" in session.state:
            pending = session.state["__pending_calendar_update__"]
            _clear_stored_state(user_id, user_id, "__pending_calendar_update__")
        else:
            pending = None
    except Exception:
        pending = None

    if not pending:
        return "此修改確認已處理或逾期，若需修改請重新說一次需求。", None

    creds = load_credentials(user_id, provider="google")
    if not creds:
        return "找不到授權資訊，請先完成 Google 授權。", None
    try:
        service = build("calendar", "v3", credentials=creds)
        cal_id = pending.get("calendar_id", "primary")
        cal_name = pending.get("calendar_name", "主要")
        event = service.events().get(calendarId=cal_id, eventId=pending["event_id"]).execute()
        if pending.get("new_summary"):
            event["summary"] = pending["new_summary"]
        if pending.get("new_start_time"):
            event["start"] = {"dateTime": pending["new_start_time"], "timeZone": "Asia/Taipei"}
        if pending.get("new_end_time"):
            event["end"] = {"dateTime": pending["new_end_time"], "timeZone": "Asia/Taipei"}
        updated = service.events().update(
            calendarId=cal_id, eventId=pending["event_id"], body=event,
        ).execute()
        return f"✅ 已更新「{cal_name}」中的行程！\n連結：{updated.get('htmlLink')}", None
    except Exception as e:
        return f"更新失敗：{e}", None


async def cancel_calendar_update(user_id: str) -> tuple[str, dict | None]:
    _clear_stored_state(user_id, user_id, "__pending_calendar_update__")
    return "已取消修改行程。", None


async def confirm_email_send(user_id: str) -> tuple[str, dict | None]:
    """確認發送郵件。"""
    import base64
    from email.message import EmailMessage
    from oauth_store import load_credentials
    from googleapiclient.discovery import build

    try:
        session = await _session_service.get_session(app_name=APP_NAME, user_id=user_id, session_id=user_id)
        if session and "__pending_email_send__" in session.state:
            pending = session.state["__pending_email_send__"]
            _clear_stored_state(user_id, user_id, "__pending_email_send__")
        else:
            pending = None
    except Exception:
        pending = None

    if not pending:
        return "此郵件確認已處理或逾期，若需發送請重新說一次需求。", None

    creds = load_credentials(user_id, provider="google")
    if not creds:
        return "找不到授權資訊，請先完成 Google 授權。", None
    try:
        service = build("gmail", "v1", credentials=creds)
        message = EmailMessage()
        message.set_content(pending["body_text"])
        message["To"] = pending["to_email"]
        message["Subject"] = pending["subject"]
        encoded = base64.urlsafe_b64encode(message.as_bytes()).decode()
        sent = service.users().messages().send(userId="me", body={"raw": encoded}).execute()
        return f"✅ 郵件已成功發送！郵件 ID: {sent['id']}", None
    except Exception as e:
        return f"發送郵件失敗：{e}", None


async def cancel_email_send(user_id: str) -> tuple[str, dict | None]:
    _clear_stored_state(user_id, user_id, "__pending_email_send__")
    return "已取消發送郵件。", None


async def chat(
    user_id: str,
    text: str,
    session_id: str | None = None,
    group_id: str | None = None,
) -> tuple[str, dict | None]:
    """把使用者訊息送進 multi-agent，取回 (文字回覆, Flex dict | None)。

    Flex dict 格式：{"altText": str, "contents": dict}
    由 FlexFactory 產生，main.py 用 FlexMessage.from_dict() 發送。
    """
    session_id = session_id or user_id
    await _ensure_session(user_id, session_id)

    # group_id 寫入 session state（盡力）且同步更新模組層級 registry（確保可靠）
    if group_id:
        set_user_group(user_id, group_id)
        try:
            _sess = await _session_service.get_session(
                app_name=APP_NAME, user_id=user_id, session_id=session_id
            )
            if _sess:
                _sess.state["current_group_id"] = group_id
        except Exception:
            pass

    new_message = types.Content(role="user", parts=[types.Part(text=text)])
    final_text_parts: list[str] = []
    all_events: list = []

    import time
    _t0 = time.time()
    _err: str | None = None

    try:
        async for event in _runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=new_message,
        ):
            all_events.append(event)
            if event.is_final_response() and event.content and event.content.parts:
                for part in event.content.parts:
                    if getattr(part, "text", None):
                        final_text_parts.append(part.text)
    except Exception as e:
        _err = f"{type(e).__name__}: {e}"
        raise
    finally:
        reply = _strip_thinking("".join(final_text_parts).strip()) or "(沒有回應，請再試一次)"

        # 從 session state 取出 Flex 資料（由 tool 寫入的 __flex__）
        flex_data: dict | None = None
        try:
            session = await _session_service.get_session(
                app_name=APP_NAME,
                user_id=user_id,
                session_id=session_id,
            )
            if session and "__flex__" in session.state:
                flex_data = session.state["__flex__"]
                _clear_stored_state(user_id, session_id, "__flex__")
        except Exception:
            pass

        _log_chat(
            user_id=user_id,
            text=text,
            group_id=group_id,
            session_id=session_id,
            events=all_events,
            final_text=reply,
            flex_data=flex_data,
            duration_ms=int((time.time() - _t0) * 1000),
            error=_err,
        )

    return reply, flex_data


# ── 自動結單背景任務 ──────────────────────────────────────────────────────────

async def order_deadline_watcher(line_access_token: str) -> None:
    """每分鐘檢查是否有到期的訂單 session，自動結單並 push 到群組。"""
    import asyncio
    from order_service import OrderService, format_relay_text
    from Flex_Factory import FlexFactory
    from order_normalizer import normalize_orders
    from linebot.v3.messaging import (
        AsyncApiClient, AsyncMessagingApi, Configuration,
        PushMessageRequest, TextMessage, FlexMessage,
    )

    svc = OrderService()
    cfg = Configuration(access_token=line_access_token)

    while True:
        await asyncio.sleep(60)
        try:
            expired = await svc.get_expired_sessions()
            for session in expired:
                orders = await svc.get_orders(session.id)
                await svc.close_session(session.id)

                raw_items  = [it for o in orders for it in o.items]
                aggregated = await normalize_orders(raw_items) if raw_items else None

                relay      = format_relay_text(session, orders)
                relay_card = FlexFactory.order_relay_card(session, orders)
                agg_card   = FlexFactory.order_aggregate_card(session, orders, aggregated=aggregated)

                async with AsyncApiClient(cfg) as api_client:
                    line_api = AsyncMessagingApi(api_client)
                    msgs = [TextMessage(text=relay)]
                    if orders:
                        for card in [relay_card, agg_card]:
                            msgs.append(FlexMessage.from_dict({
                                "type": "flex",
                                "altText": card.get("altText", "訂單結單"),
                                "contents": card["contents"],
                            }))
                    await line_api.push_message(
                        PushMessageRequest(to=session.group_id, messages=msgs[:5])
                    )
        except Exception:
            pass
