import importlib.util
import os
import sys
import logging as _logging

import pytz
from google.genai import types
from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.agents.callback_context import CallbackContext
from google.adk.planners import BuiltInPlanner
from google.adk.tools.preload_memory_tool import PreloadMemoryTool
from google.adk.tools.tool_context import ToolContext
from google.adk.models.llm_request import LlmRequest
from datetime import datetime
load_dotenv()

# lib/ 加入 path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
from UnifiedMemoryService import UnifiedMemoryService

# ==========================================
# DEBUG_MODE 控制 memory log 顯示
# ==========================================
_DEBUG = os.getenv("DEBUG_MODE", "0").strip() == "1"
_mem_log = _logging.getLogger("memory_debug")
_mem_log.setLevel(_logging.DEBUG if _DEBUG else _logging.WARNING)

# ==========================================
# DebugPreloadMemoryTool
# ==========================================
tz = pytz.timezone('Asia/Taipei')
now = datetime.now(tz)
current_time_str = now.strftime("%Y-%m-%d %A %H:%M:%S")

class DebugPreloadMemoryTool(PreloadMemoryTool):
    """PreloadMemoryTool with debug logging."""

    async def process_llm_request(
        self,
        *,
        tool_context: ToolContext,
        llm_request: LlmRequest,
    ) -> None:
        user_content = tool_context.user_content
        query = (
            user_content.parts[0].text
            if user_content and user_content.parts else "(none)"
        )
        _mem_log.debug(f"[PreloadMemory] 🔍 搜尋 query: {query[:60]}")
        try:
            response = await tool_context.search_memory(query)
            _mem_log.debug(f"[PreloadMemory] 結果數: {len(response.memories)}")
            for m in response.memories:
                txt = " ".join(p.text for p in (m.content.parts or []) if p.text)
                _mem_log.debug(f"[PreloadMemory]   → {txt[:80]}")
        except Exception as e:
            _mem_log.debug(f"[PreloadMemory] ❌ search_memory 失敗: {e}")
            return
        await super().process_llm_request(
            tool_context=tool_context, llm_request=llm_request
        )

# ==========================================
# Memory Service 初始化
# ==========================================
memory_service = UnifiedMemoryService()

# ==========================================
# 模型設定
# ==========================================
from model_factory import get_root_model, get_sub_model

ROOT_MODEL = get_root_model()
SUB_MODEL = get_sub_model()

# ==========================================
# 載入子 Agent
# ==========================================

def _load(module_name: str, rel_path: str):
    base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base, "..", rel_path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

_alert     = _load("alert_agent_mod",  "aleart_agent/aleart_agent.py")
_email     = _load("email_agent_mod",  "email_agent/email_agent.py")
_search    = _load("search_agent_mod", "search_agent/search_agent.py")
_order     = _load("order_agent_mod",  "order_agent/order_agent.py")

# ==========================================
# after_agent_callback：每輪結束自動存入 memory
# ==========================================

async def _auto_save_memory(callback_context: CallbackContext):
    try:
        await callback_context.add_session_to_memory()
        if _DEBUG:
            session = callback_context.session
            _mem_log.debug(f"[memory] ✅ saved app={session.app_name} user={session.user_id} session={session.id}")
            for ev in session.events:
                if ev.content and ev.content.parts:
                    texts = [p.text for p in ev.content.parts if p.text]
                    if texts:
                        _mem_log.debug(f"[memory]   {ev.author}: {' '.join(texts)[:80]}")
    except Exception as e:
        _mem_log.warning(f"[memory] ❌ add_session_to_memory 失敗: {e}")

# ==========================================
# Root Agent
# ==========================================

SYSTEM_INSTRUCTION = (
    "你是辦公室行政管理員（Manager），統籌指揮一個專員團隊：\n"
    "  - search_agent（搜尋專員）：搜尋網路上的最新資訊\n"
    "  - alert_agent（通知專員）：新增修改刪除查詢 Google 行事曆\n"
    "  - email_agent（電子郵件專員）：發送郵件、查詢未讀、標記已讀 Gmail\n"
    "  - order_agent（訂餐專員）：群組訂餐接龍，開始/結束訂單、記錄品項、查看清單、綁定暱稱\n\n"
    f"【系統資訊】現在的台灣系統時間是：{current_time_str}。\n"
    "【工具使用規則 — 最重要】\n"
    "  你唯一能使用的工具是 transfer_to_agent。\n"
    "  絕對禁止呼叫任何子 agent 的內部工具（如 order_agent:close_order、alert_agent:create_calendar_event 等）。\n"
    "  要執行任何任務，只能用 transfer_to_agent 把任務整個交給對應的子 agent。\n\n"
    "【轉派規則】\n"
    "  訂餐相關 → 立即呼叫 transfer_to_agent(agent_name='order_agent')：\n"
    "    - 開始接龍 / 開始訂餐 / 開始訂單\n"
    "    - 我要（品項）/ 訂（品項）\n"
    "    - 結單 / 查看訂單 / 取消訂單 / 我叫XXX（綁定暱稱）\n"
    "  行事曆相關 → 立即呼叫 transfer_to_agent(agent_name='alert_agent')：\n"
    "    - 新增 / 查詢 / 修改 / 刪除 行事曆或行程\n"
    "  郵件相關 → 立即呼叫 transfer_to_agent(agent_name='email_agent')\n"
    "  搜尋相關 → 立即呼叫 transfer_to_agent(agent_name='search_agent')，包含但不限於：\n"
    "    - 「幫我查 / 查一下 / 搜尋 / 查資料」+ 任何具體主題\n"
    "    - 「OO 是什麼 / OO 有什麼新的 / OO 最新消息 / OO 現在怎樣」\n"
    "    - 天氣、新聞、技術問題、SDK/API、產品資訊、人物事件\n"
    "    判斷時優先轉派 search_agent，不要自己生成「請提供關鍵字」這類占位字串，"
    "    使用者已給的整句訊息就是要搜尋的內容。\n\n"
    "【直接回答，不轉派的情況】\n"
    "  - 純粹的問候、自我介紹、閒聊、詢問本機器人功能或身份 → 自行回答，不呼叫任何工具\n"
    "  - 注意：「你可以幫我查資料嗎」這類沒主題的招呼，可簡短答「可以，請告訴我要查什麼」即可；\n"
    "    但只要使用者下一輪給出任何具體名詞、產品、事件、地點，就必須立刻轉派 search_agent，不要再反問。\n\n"
    "【嚴格禁止】\n"
    "  - 禁止呼叫 transfer_to_agent 以外的任何工具\n"
    "  - 禁止輸出思考過程（Thinking Process、Step 1 等）\n"
    "  - 禁止向使用者詢問預約時間\n"
    "  - 禁止在已有完整資訊時再次詢問確認\n"
    "  - 禁止用「請提供關鍵字 / 請提供主題」這類占位字串搪塞使用者；該轉派就轉派\n\n"
    "請全程使用繁體中文回覆。\n"
    "<|channel>thought\n<channel|>"
)

root_agent = Agent(
    name="root_agent",
    model=ROOT_MODEL,
    instruction=SYSTEM_INSTRUCTION,
    planner=BuiltInPlanner(
        thinking_config=types.ThinkingConfig(

            include_thoughts=False,
            thinking_budget=1024,
        )
    ),
    sub_agents=[
        _search.search_agent,
        _alert.alert_agent,
        _email.email_agent,
        _order.order_agent,
    ],
    tools=[DebugPreloadMemoryTool()],
    after_agent_callback=_auto_save_memory,
)
