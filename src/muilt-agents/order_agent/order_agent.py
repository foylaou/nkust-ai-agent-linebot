"""訂餐接龍 Agent — 管理群組訂餐流程。"""
from __future__ import annotations

import os
import sys

from google.adk.agents import Agent
from google.adk.tools import ToolContext
from dotenv import load_dotenv

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
from order_service import (
    OrderService, parse_deadline, parse_items,
    get_line_display_name, format_relay_text,
    set_user_group, get_user_group,
)
from Flex_Factory import FlexFactory
from order_normalizer import normalize_orders

load_dotenv()

# ==========================================
# 模型設定
# ==========================================
from model_factory import get_root_model, get_sub_model

ROOT_MODEL = get_root_model()
SUB_MODEL = get_sub_model()

_svc = OrderService()


def _uid(tc: ToolContext) -> str:
    return tc.state.get("line_user_id", "")

def _gid(tc: ToolContext) -> str:
    # session state 優先，fallback 到模組層級的 registry（由 main.py 每輪更新）
    return tc.state.get("current_group_id") or get_user_group(_uid(tc))


# ── tools（全部 async，直接 await OrderService）────────────────────────────────

async def start_order(tool_context: ToolContext, title: str, deadline_str: str = ""):
    """
    開始一個新的訂餐接龍。
    title: 訂單名稱，如「下午茶」「飲料」。
    deadline_str: 截止時間字串，如「09:30」「10點半」，不填則無截止時間。
    只能在群組中使用。
    """
    group_id = _gid(tool_context)
    if not group_id:
        return "請在群組中使用此功能。"

    deadline = parse_deadline(deadline_str) if deadline_str else None
    session = await _svc.start_session(group_id, title, deadline, _uid(tool_context))

    # 用 Places API 自動分類店家是飲料店還是餐廳。失敗 / 查無 → keyword fallback
    try:
        from places_classifier import classify_session_unit
        unit = await classify_session_unit(title)
        if unit:
            await _svc.set_session_unit(session.id, unit)
            session.unit = unit
    except Exception:
        pass

    import pytz
    cutoff_display = (
        session.deadline.astimezone(pytz.timezone("Asia/Taipei")).strftime("%H:%M")
        if session.deadline else "手動結單"
    )
    return (
        f"✅ 訂單「{title}」已開始！截止時間：{cutoff_display}\n"
        "請 DM 我或 @我 你的品項，我會幫你記錄。\n"
        "格式：品項1（換行）品項2，或直接說你要什麼。"
    )


async def submit_order(tool_context: ToolContext, items_text: str):
    """
    送出我的訂單品項。
    items_text: 品項描述，多品項請用換行分隔，例如：
      秋青無糖正常冰
      琥珀珍珠微冰
    """
    user_id  = _uid(tool_context)
    group_id = _gid(tool_context)

    if not group_id:
        sessions = await _svc.get_active_sessions_for_user(user_id)
        if not sessions:
            return "目前沒有進行中的訂單，請等群組開始接龍後再試。"
        if len(sessions) > 1:
            titles = "、".join(f"「{s.title}」" for s in sessions)
            return f"您有多個進行中的訂單（{titles}），請在對應群組中 @我 下單。"
        group_id = sessions[0].group_id

    session = await _svc.get_active_session(group_id)
    if not session:
        return "此群組目前沒有進行中的訂單。"

    nickname = await _svc.get_nickname(user_id)
    display_name = nickname or get_line_display_name(user_id, group_id)

    items = parse_items(items_text)
    await _svc.add_order(session.id, user_id, display_name, items)

    items_display = "\n  ".join(items)
    return f"✅ 已記錄 {display_name} 的訂單：\n  {items_display}"


async def cancel_my_order(tool_context: ToolContext):
    """取消我在目前進行中訂單的品項。"""
    user_id  = _uid(tool_context)
    group_id = _gid(tool_context)

    if not group_id:
        sessions = await _svc.get_active_sessions_for_user(user_id)
        if not sessions:
            return "目前沒有進行中的訂單。"
        group_id = sessions[0].group_id

    session = await _svc.get_active_session(group_id)
    if not session:
        return "此群組目前沒有進行中的訂單。"

    deleted = await _svc.cancel_order(session.id, user_id)
    return "✅ 已取消你的訂單。" if deleted else "找不到你的訂單，可能尚未下單。"


async def view_orders(tool_context: ToolContext):
    """查看目前進行中訂單的所有品項。"""
    group_id = _gid(tool_context)
    if not group_id:
        return "請在群組中使用此功能。"

    session = await _svc.get_active_session(group_id)
    if not session:
        return "此群組目前沒有進行中的訂單。"

    orders = await _svc.get_orders(session.id)
    if not orders:
        return f"訂單「{session.title}」還沒有人下單。"

    relay = format_relay_text(session, orders)
    # 查看時只顯示接龍模式
    tool_context.state["__flex__"] = FlexFactory.order_relay_card(session, orders)
    return relay


async def close_order(tool_context: ToolContext):
    """
    結單：關閉目前群組的訂單，輸出接龍文字 + 接龍卡 + 訂單彙整卡（共三則）。
    只有在群組中才能使用。
    """
    group_id = _gid(tool_context)
    if not group_id:
        return "請在群組中使用結單功能。"

    session = await _svc.get_active_session(group_id)
    if not session:
        return "此群組目前沒有進行中的訂單。"

    orders = await _svc.get_orders(session.id)
    await _svc.close_session(session.id)

    if not orders:
        return f"訂單「{session.title}」沒有人下單，已關閉。"

    relay = format_relay_text(session, orders)

    # LLM normalize 彙整品項；失敗回 None，order_aggregate_card 會 regex fallback
    raw_items = [it for o in orders for it in o.items]
    aggregated = await normalize_orders(raw_items)

    relay_card = FlexFactory.order_relay_card(session, orders)
    agg_card   = FlexFactory.order_aggregate_card(session, orders, aggregated=aggregated)

    # 用 list 儲存兩張卡，main.py 會逐一發送；prepend_text 放在第一張
    relay_card["prepend_text"] = relay
    tool_context.state["__flex__"] = [relay_card, agg_card]

    return relay


async def bind_nickname(tool_context: ToolContext, nickname: str):
    """
    綁定我的暱稱，訂單清單會用這個名字顯示。
    nickname: 希望在訂單中顯示的名字，如「威」「小婷」。
    """
    await _svc.bind_nickname(_uid(tool_context), nickname)
    return f"✅ 已將你的顯示名稱設為「{nickname}」，之後訂單都會用這個名字。"


# ── Agent ─────────────────────────────────────────────────────────────────────

order_agent = Agent(
    name="order_agent",
    model=ROOT_MODEL,
    description="管理群組訂餐接龍：開始/結束訂單、記錄每人品項、查看清單、綁定暱稱",
    instruction=(
        "你是訂餐接龍專員（Order）。\n\n"
        "【職責】\n"
        "1. 開始接龍：呼叫 start_order，需要標題與截止時間\n"
        "2. 記錄品項：呼叫 submit_order，接受多品項（換行分隔）\n"
        "3. 取消訂單：呼叫 cancel_my_order\n"
        "4. 查看清單：呼叫 view_orders\n"
        "5. 結單：呼叫 close_order，結果已以卡片呈現，請簡短回應即可\n"
        "6. 綁定暱稱：呼叫 bind_nickname\n\n"
        "【規則】\n"
        "- 使用者說要訂什麼食物/飲料，一律視為 submit_order\n"
        "- 「我叫XXX」「我的名字是XXX」→ bind_nickname\n"
        "- 不要重複輸出接龍清單文字（已由系統自動發送）\n"
        "\n"
        "【非本職責訊息 — 強制轉派】\n"
        "  使用者下一句若不是訂餐相關（行事曆、郵件、搜尋、閒聊），\n"
        "  必須呼叫 transfer_to_agent(agent_name='root_agent') 交回給總管再分派，\n"
        "  絕對不要自己嘗試呼叫不存在的工具。\n"
        "  你目前能用的工具僅有：start_order / submit_order / cancel_my_order /\n"
        "  view_orders / close_order / bind_nickname / transfer_to_agent。\n"
        "請使用繁體中文回覆。"
        "<|channel>thought\n<channel|>"
    ),
    tools=[start_order, submit_order, cancel_my_order, view_orders, close_order, bind_nickname],
)
