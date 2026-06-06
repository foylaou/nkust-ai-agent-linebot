import importlib.util
import os
import sys
from datetime import datetime

import pytz
from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.tools.agent_tool import AgentTool


load_dotenv()

tz = pytz.timezone('Asia/Taipei')
now = datetime.now(tz)
current_time_str = now.strftime("%Y-%m-%d %A %H:%M:%S")

_agent_mode = os.getenv("AGENT_MODE", "gemini").lower()

# ==========================================
# 模型設定
# ==========================================
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
from model_factory import get_root_model, get_sub_model

ROOT_MODEL = get_root_model()
SUB_MODEL = get_sub_model()

# 搜尋工具：只有 gemini 模式能用 google_search（Gemini 原生 grounding）；
# 其他走 LiteLLM 的模式（ollama / litellm）改用 ollama_web_search。
if _agent_mode == "gemini":
    from google.adk.tools import google_search
    search_tool = google_search
else:
    from ollama_tools import ollama_web_search
    search_tool = ollama_web_search


# ==========================================
# 載入 keyword_agent (sibling 目錄, 用 spec_from_file_location 避免套件路徑問題)
# ==========================================

def _load_module(module_name: str, rel_path: str):
    base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base, "..", rel_path)
    spec = importlib.util.spec_from_file_location(module_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

_kw_mod = _load_module("keyword_agent_mod", "keyword_agent/keyword_agent.py")
keyword_agent = _kw_mod.keyword_agent

# 用 AgentTool 包裝, 讓 search_agent 可以像呼叫工具一樣呼叫 keyword_agent
keyword_tool = AgentTool(agent=keyword_agent)


# ==========================================
# search_agent
# ==========================================

search_agent = Agent(
    name="search_agent",
    model=ROOT_MODEL,
    description="負責搜尋網際網路上的外部資訊,例如新聞、天氣、技術問題。不處理問候或系統內部查詢。",
    instruction=(
        f"你是網路搜尋專員（Web Searcher）。\n"
        f"【系統資訊】現在的台灣系統時間是：{current_time_str}（年份 {now.year}，月份 {now.month:02d}）。\n"
        f"\n"
        f"【執行流程 — 嚴格依序】\n"
        f"  Step 1. 收到任何使用者訊息, 第一件事是呼叫工具 `keyword_agent`,\n"
        f"          把使用者的原話直接當作輸入傳入, 取得搜尋關鍵字串 (簡稱 KW)。\n"
        f"  Step 2. 檢查 KW:\n"
        f"          - 若 KW 等於字串 `__NO_TOPIC__`, 直接用繁體中文回覆「請問您想查什麼主題?」, 不執行 Step 3。\n"
        f"          - 否則進入 Step 3。\n"
        f"  Step 3. 呼叫工具 `{search_tool.__name__ if hasattr(search_tool, '__name__') else 'ollama_web_search'}`, query 參數使用 Step 1 拿到的 KW。\n"
        f"  Step 4. 收到搜尋結果後, 用繁體中文整理一段精準扣題的摘要回覆使用者,\n"
        f"          重點條列, 若資料時間明顯落差過大, 在回覆中註明資料時間。\n"
        f"\n"
        f"【絕對禁止】\n"
        f"  - 禁止跳過 Step 1, 不要自己猜關鍵字。\n"
        f"  - 禁止在 Step 1 之前就反問「請提供關鍵字」、「請提供主題」 — KW 取得後再判斷。\n"
        f"  - 禁止輸出 \"The user wants...\"、\"Thinking Process:\"、\"Step 1:\" 等任何思考過程或英文分析段落。\n"
        f"  - 只輸出最終的繁體中文答案 (或 Step 2 的反問句)。\n"
        f"\n"
        f"【非本職責訊息 — 強制轉派】\n"
        f"  使用者下一句若明顯不是搜尋資訊（例如訂餐、行事曆、郵件、純閒聊），\n"
        f"  必須呼叫 transfer_to_agent(agent_name='root_agent') 交回給總管再分派，\n"
        f"  絕對不要自己嘗試呼叫不存在的工具。\n"
        f"<|channel>thought\n<channel|>"
    ),
    tools=[keyword_tool, search_tool],
)
