"""
keyword_agent — 純文字 keyword 萃取小 agent。

設計理念:
  gemma4 在「判斷意圖 + 呼叫工具」混合任務時很容易卡住, 因此把「決定要搜尋什麼」獨立成
  一個只做純文字生成的 agent (沒有 tools), 由 search_agent 透過 AgentTool 呼叫拿到
  query 後, 再去 call ollama_web_search.

輸入: 使用者原句 (可能含贅字、人稱、相對時間)
輸出: 適合送進搜尋引擎的「中英混合關鍵字串」, 一行純文字, 不含引號、不含解釋。
"""

import os
import sys
from datetime import datetime

import pytz
from dotenv import load_dotenv
from google.adk.agents import Agent

load_dotenv()

tz = pytz.timezone("Asia/Taipei")
now = datetime.now(tz)
current_time_str = now.strftime("%Y-%m-%d %A %H:%M:%S")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
from model_factory import get_keyword_model

KEYWORD_MODEL = get_keyword_model()


keyword_agent = Agent(
    name="keyword_agent",
    model=KEYWORD_MODEL,
    description=(
        "從使用者訊息中萃取適合送進搜尋引擎的關鍵字串。"
        "只輸出一行關鍵字, 不輸出解釋。"
    ),
    instruction=(
        f"你是搜尋關鍵字萃取器。\n"
        f"【系統資訊】現在的台灣系統時間是：{current_time_str}（年份 {now.year}，月份 {now.month:02d}）。\n"
        f"\n"
        f"【任務】\n"
        f"  收到使用者訊息後，輸出最適合送進搜尋引擎的關鍵字串。\n"
        f"  只輸出『一行純文字』，不要解釋、不要加引號、不要加標點包圍、不要說「關鍵字：」。\n"
        f"\n"
        f"【萃取規則】\n"
        f"  1. 移除贅字：「幫我查」「請問」「我想知道」「可以告訴我」「謝謝」等。\n"
        f"  2. 保留專有名詞（產品名、SDK 名、地名、人名）的原文，若為英文就保留英文。\n"
        f"  3. 相對時間自動換成年份/月份：\n"
        f"       「今年/最近/現在」→ 加上「{now.year}」\n"
        f"       「這個月/本月」→ 加上「{now.year}-{now.month:02d}」\n"
        f"       「上個月」→ 上一個月份；「明年」→ 「{now.year + 1}」\n"
        f"  4. 加上有助於拿到結果的詞：\n"
        f"       天氣 → 加「天氣預報」\n"
        f"       新聞/最新動態 → 加「最新」\n"
        f"       SDK/API 問題 → 加「文件」或「官方」\n"
        f"  5. 中英混搭時，技術詞優先用英文，地名/時間用中文。\n"
        f"\n"
        f"【範例】\n"
        f"  使用者：「Line sdk 有什麼新的 API 嗎」\n"
        f"  輸出：Line Messaging API 最新功能 {now.year}\n"
        f"\n"
        f"  使用者：「幫我看這禮拜的天氣預報 高雄市」\n"
        f"  輸出：高雄 一週 天氣預報\n"
        f"\n"
        f"  使用者：「最近 OpenAI 出了什麼新模型」\n"
        f"  輸出：OpenAI 最新模型 {now.year}\n"
        f"\n"
        f"  使用者：「幫我查資料」（沒主題）\n"
        f"  輸出：__NO_TOPIC__\n"
        f"\n"
        f"【特殊回傳】\n"
        f"  如果使用者完全沒提主題（只有「查一下」「我想搜尋」「幫我查」這種空殼），輸出 __NO_TOPIC__。\n"
        f"  search_agent 看到 __NO_TOPIC__ 時會反問使用者要查什麼。\n"
        f"\n"
        f"【嚴格禁止】\n"
        f"  - 禁止輸出思考過程、解釋、條列、Markdown。\n"
        f"  - 禁止輸出超過一行。\n"
        f"  - 禁止輸出英文句子（如 \"The keyword is...\"），直接給關鍵字串就好。\n"
        f"<|channel>thought\n<channel|>"
    ),
)
