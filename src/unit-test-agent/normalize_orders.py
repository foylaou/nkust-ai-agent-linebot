"""
獨立驗證腳本：用 LLM 正規化群組訂單，輸出彙整結果。

執行方式（從 project root）：
    python src/unit-test-agent/normalize_orders.py

支援 provider：
  - gemini（預設，需 GOOGLE_API_KEY）
  - ollama（用本地 Ollama server，需 OLLAMA_HOST 與已 pull 的模型）

env 解析優先序：
  Provider:  NORMALIZER_PROVIDER > AGENT_MODE > "gemini"
  Fast:      NORMALIZER_FAST_MODEL > MODEL_NAME      （簡單任務）
  Slow:      NORMALIZER_SLOW_MODEL > ROOT_MODEL      （複雜任務）
  Ollama:    OLLAMA_HOST > http://localhost:11434
  Legacy:    NORMALIZER_MODEL（若設則強制單模型，不 fallback）
"""
from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from pathlib import Path

from dotenv import load_dotenv

_PROJ_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(_PROJ_ROOT / ".env")

# ── Provider 與模型解析 ──────────────────────────────────────────────────────

PROVIDER = (
    os.getenv("NORMALIZER_PROVIDER")
    or os.getenv("AGENT_MODE")
    or "gemini"
).lower()

# fast = 簡單任務模型；slow = 複雜任務模型
_FAST_DEFAULT = "gemma4:e4b" if PROVIDER == "ollama" else "gemini-2.5-flash-lite"
_SLOW_DEFAULT = "gemma4:31b" if PROVIDER == "ollama" else "gemini-2.5-flash"

FAST_MODEL = (
    os.getenv("NORMALIZER_FAST_MODEL")
    or os.getenv("MODEL_NAME")
    or _FAST_DEFAULT
)
SLOW_MODEL = (
    os.getenv("NORMALIZER_SLOW_MODEL")
    or os.getenv("ROOT_MODEL")
    or _SLOW_DEFAULT
)

# legacy：若指定 NORMALIZER_MODEL 則強制兩階段都用同一個模型（不 fallback，方便單獨測一個 model）
if _legacy := os.getenv("NORMALIZER_MODEL"):
    FAST_MODEL = SLOW_MODEL = _legacy

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")


# ── LLM 正規化 ───────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = """你是訂單彙整助手。會收到一份群組接龍的原始訂單列表（每筆是一個人輸入的自由文字），請拆成五個欄位：category / size / modifier / quantity / item_type。

1. category 品項本體：
   - **加料/配料（「+琥珀珍珠」「+海帶根」「加珍珠」）視為品項本體一部分**,因為要算錢
     例:「秋青+琥珀珍珠 無糖常溫」→ category=「秋青+琥珀珍珠」
   - 「排骨」「排骨飯」「排骨便當」視為同款 → 以**原始輸入裡出現次數最多**的寫法為代表;同樣常見則選最完整的
   - **嚴禁過度合併**:只差一字但語意不同的不要合(「榨菜」≠「榨雪菜」、「拉麵」≠「冬粉」≠「米粉」、「秋青」≠「春青」)。不確定時寧可分開

2. size 尺寸:
   - 飲料:大杯/中杯/小杯/大/中/小 → size=「大」/「中」/「小」
   - 餐點:大碗/小碗/大份/小份 → size=「大碗」/「小碗」/「大份」/「小份」
   - 沒明確尺寸就 size=""(空字串)。不要把「半熟」「常溫」這類非尺寸的字塞進去。

3. modifier 客製/規格(尺寸以外的偏好):
   - 飲料:糖度、冰塊 → 例「一分糖少冰」、「無糖微冰」、「去冰」
   - 餐點:加料去料、湯/乾、辣度 → 例「加菜」、「不要蔥」、「不要滷肉 加酸菜 半熟蛋」、「湯 不油」
   - 全形破折號「—」「–」常常是「一」的錯字(「一分糖」被打成「—分糖」),請修正回「一」
   - 詞序差異(「完全去冰」vs「去冰完全」)視為相同
   - 沒有客製就 modifier=""

4. quantity 數量:
   - 「兩份」「一杯」「x2」「兩」之類 → 轉成數字,**不要**留在 modifier 裡
   - 沒寫數量預設 1

5. item_type 品項分類(複合餐飲店要分開算單位):
   - **drink**:茶、咖啡、拿鐵、奶茶、汽水、可樂、果汁、氣泡水、珍奶、手搖飲、冰沙、思慕昔
     也包含冰品/甜點類的「飲品化」品項(冰淇淋、雪花冰、刨冰)。
   - **food**:飯、麵、粥、便當、餐盒、排骨、雞腿、漢堡、薯條、餃、湯、麵線、滷味、小菜、麵包、蛋糕
   - **other**:不確定或非飲料非餐點(例如「環保杯費」「加購餐具」「+10 元加大」)
   - 加料(琥珀珍珠 / 海帶根)的 item_type 跟主品項一致

6. 合併規則:category + size + modifier 三項皆完全相同才能加總 quantity;任一不同必須拆成不同列。item_type 跟著合併後的品項走。

7. 輸出格式:**最外層 key 一定要叫 "items"**,不要用 "orders" / "data" / "result"。不要包 markdown code fence、不要解釋。
   範例輸入:
     - 紅燒牛肉麵 大碗 不要蔥
     - 秋青 大 無糖微冰
     - 秋青 大 無糖微冰
     - 大薯 x1
     - 可樂 中 去冰
   範例輸出:
     {"items":[
       {"category":"紅燒牛肉麵","size":"大碗","modifier":"不要蔥","quantity":1,"item_type":"food"},
       {"category":"秋青","size":"大","modifier":"無糖微冰","quantity":2,"item_type":"drink"},
       {"category":"大薯","size":"","modifier":"","quantity":1,"item_type":"food"},
       {"category":"可樂","size":"中","modifier":"去冰","quantity":1,"item_type":"drink"}
     ]}"""


_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category":  {"type": "string", "description": "品項本體名稱"},
                    "size":      {"type": "string", "description": "尺寸,沒有就空字串"},
                    "modifier":  {"type": "string", "description": "客製/規格,沒有就空字串"},
                    "quantity":  {"type": "integer", "description": "數量,至少 1"},
                    "item_type": {"type": "string", "enum": ["drink", "food", "other"],
                                  "description": "品項分類,複合店時用來決定單位(杯/份)"},
                },
                "required": ["category", "size", "modifier", "quantity", "item_type"],
            },
        }
    },
    "required": ["items"],
}


# ── 總數校驗 ─────────────────────────────────────────────────────────────────

_CN_NUM = {"一": 1, "兩": 2, "二": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 抓 「兩份」「3杯」「一碗」這類「數字+量詞」字串
_QTY_RE = re.compile(r"(\d+|[一兩二三四五六七八九十])\s*[杯份碗個]")


def _estimate_qty(line: str) -> int:
    """估這一行訂單應該是幾份。沒寫量詞預設 1。"""
    m = _QTY_RE.search(line)
    if not m:
        return 1
    raw = m.group(1)
    return int(raw) if raw.isdigit() else _CN_NUM.get(raw, 1)


def _estimate_total(raw_items: list[str]) -> int:
    """估算原始輸入總共應該是幾份（用於校驗 LLM 結果是否漏單）。"""
    return sum(_estimate_qty(x) for x in raw_items)


# ── LLM 呼叫 ─────────────────────────────────────────────────────────────────

def _call_gemini(model: str, user_text: str) -> list[dict]:
    """單次同步 Gemini call。"""
    from google import genai
    from google.genai import types as _gtypes

    client = genai.Client(
        api_key=os.getenv("GOOGLE_API_KEY"),
        http_options=_gtypes.HttpOptions(timeout=60_000),
    )
    config = _gtypes.GenerateContentConfig(
        system_instruction=_SYSTEM_PROMPT,
        response_mime_type="application/json",
        response_schema=_RESPONSE_SCHEMA,
        temperature=0.0,
    )
    response = client.models.generate_content(
        model=model, contents=user_text, config=config,
    )
    if not response.text:
        fr = (getattr(response.candidates[0], "finish_reason", "unknown")
              if response.candidates else "no-candidates")
        raise RuntimeError(f"Gemini 回傳空字串。finish_reason={fr}")
    return json.loads(response.text).get("items", [])


def _call_ollama(model: str, user_text: str) -> list[dict]:
    """單次同步 Ollama call（透過 native /api/chat + format JSON schema）。"""
    try:
        import httpx
    except ImportError as e:
        raise RuntimeError(
            "ollama provider 需要 httpx，請執行: pip install httpx"
        ) from e

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user",   "content": user_text},
        ],
        "format": _RESPONSE_SCHEMA,    # Ollama 0.5+ 支援直接吃 JSON schema
        "options": {"temperature": 0.0},
        "stream": False,
        "keep_alive": "30m",          # 跑完保留 30 分鐘避免下次冷啟動
    }
    with httpx.Client(timeout=120) as client:
        resp = client.post(f"{OLLAMA_HOST}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()

    content = (data.get("message") or {}).get("content", "")
    if not content:
        raise RuntimeError(f"Ollama 回傳空字串。response={data}")
    return json.loads(content).get("items", [])


def _call_llm(model: str, raw_items: list[str], max_retries: int = 1) -> list[dict]:
    """單次 LLM call（含 retry），不做總數校驗。Provider 由全域 PROVIDER 決定。"""
    import time

    user_text = "原始訂單列表：\n" + "\n".join(f"- {x}" for x in raw_items)

    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        suffix = "" if attempt == 0 else f" (retry {attempt})"
        print(f"  → calling {PROVIDER}/{model}{suffix} ...", end="", flush=True)
        t0 = time.time()
        try:
            if PROVIDER == "ollama":
                items = _call_ollama(model, user_text)
            else:
                items = _call_gemini(model, user_text)
            print(f" done ({time.time()-t0:.1f}s)")
            return items
        except Exception as e:
            print(f" FAILED ({time.time()-t0:.1f}s): {type(e).__name__}: {e}")
            last_err = e

    raise RuntimeError(f"LLM call 重試 {max_retries} 次後仍失敗：{last_err}") from last_err


def normalize_orders(raw_items: list[str]) -> list[dict]:
    """雙階段：先跑 FAST_MODEL，總數對得上就回；對不上退回 SLOW_MODEL。"""
    if not raw_items:
        return []

    expected = _estimate_total(raw_items)

    # 第一輪：fast
    result = _call_llm(FAST_MODEL, raw_items)
    actual = sum(it.get("quantity", 0) for it in result)

    if actual == expected:
        print(f"  ✓ fast 校驗通過（{actual} 份）")
        return result

    # 校驗失敗
    print(f"  ⚠ fast 校驗失敗（預期 {expected} / 得到 {actual}）", end="")
    if FAST_MODEL == SLOW_MODEL:
        print(" — fast/slow 模型相同，不 fallback")
        return result

    print(f" — fallback → {SLOW_MODEL}")
    result = _call_llm(SLOW_MODEL, raw_items)
    actual = sum(it.get("quantity", 0) for it in result)
    if actual == expected:
        print(f"  ✓ slow 校驗通過（{actual} 份）")
    else:
        print(f"  ❌ slow 校驗仍失敗（預期 {expected} / 得到 {actual}）— 兩階段都不可靠")
    return result


# ── 測試案例 ─────────────────────────────────────────────────────────────────

CASE_DRINKS = {
    "title": "飲料 - 八曜和茶",
    "raw": [
        "柚香覺醒307—分糖少冰",
        "蜂見茶307，一分糖正常冰",
        "柚香覺醒307—分糖完全去冰",
        "和風307 無糖微冰",
        "和風308 無糖微冰",
        "明日清爽檸檬茶 無糖完全去冰",
        "柚香覺醒307—分糖完全去冰",
        "柚香覺醒307 一分糖少冰",
        "極上307無糖去冰 一杯",
        "究極308 無糖去冰",
    ],
    "expected_groups": [
        ("和風307", "無糖微冰", 1),
        ("和風308", "無糖微冰", 1),
        ("明日清爽檸檬茶", "無糖完全去冰", 1),
        ("柚香覺醒307", "一分糖少冰", 2),
        ("柚香覺醒307", "一分糖完全去冰", 2),
        ("極上307", "無糖去冰", 1),
        ("究極308", "無糖去冰", 1),
        ("蜂見茶307", "一分糖正常冰", 1),
    ],
}

CASE_FOOD = {
    "title": "餐點 - 便當店",
    "raw": [
        "排骨飯",
        "排骨飯",
        "排骨飯",
        "滷肉飯 加菜",
        "排骨飯",
        "排骨飯",
        "排骨飯",
        "排骨飯",
        "雞腿飯 加滷蛋",
        "排骨飯",
    ],
    "expected_groups": [
        ("排骨飯", "", 8),
        ("滷肉飯", "加菜", 1),
        ("雞腿飯", "加滷蛋", 1),
    ],
}

CASE_REAL_DRINKS = {
    "title": "飲料 - 青山（含加料/尺寸/一人多項）",
    "raw": [
        "秋青+琥珀珍珠 無糖常溫",          # Hsin
        "秋青 大 +琥珀珍珠 無糖微冰",       # 威（大杯）
        "天禪紅茶+琥珀珍珠 無糖微冰",      # 小婷
        "西穀蕎麥茶 無糖正常冰",           # 宸 (1/3)
        "山峰奶茶 3分糖微冰",              # 宸 (2/3)
        "菜燕春青 無糖少冰",               # 宸 (3/3)
        "蕎麥冬露 無糖去冰",               # 毅
        "杏仁凍春青 無糖去冰",             # 銓
        "杏仁凍春青 1分糖去冰",            # 敏 (1/2)
        "秋青 無糖微冰",                   # 敏 (2/2)
        "秋青+琥珀珍珠 微糖少冰",          # 靚
        "杏仁凍春青 無糖去冰",             # 江（與銓同款 → 應合併 ×2）
    ],
    "expected_groups": [
        ("秋青+琥珀珍珠", "無糖常溫", 1),
        ("秋青+琥珀珍珠", "大 無糖微冰", 1),
        ("天禪紅茶+琥珀珍珠", "無糖微冰", 1),
        ("西穀蕎麥茶", "無糖正常冰", 1),
        ("山峰奶茶", "3分糖微冰", 1),
        ("菜燕春青", "無糖少冰", 1),
        ("蕎麥冬露", "無糖去冰", 1),
        ("杏仁凍春青", "無糖去冰", 2),       # 銓 + 江
        ("杏仁凍春青", "1分糖去冰", 1),
        ("秋青", "無糖微冰", 1),
        ("秋青+琥珀珍珠", "微糖少冰", 1),
    ],
}

CASE_REAL_NOODLES = {
    "title": "餐點 - 北方麵食（括號規格/加料/相似品名陷阱）",
    "raw": [
        "榨雪菜肉絲米粉(小/湯)",            # TT
        "雪菜肉絲冬粉(小/湯)",              # 小婷
        "榨雪菜肉絲拉麵(小/湯)",            # 阿芷
        "榨雪菜肉絲拉麵(小/湯/不油)+海帶根",  # 宸（多客製 + 加料）
        "純肉絲冬粉(小/湯)",                # 毅
        "榨菜肉絲拉麵(小/乾)",              # HSIN（注意：榨菜 ≠ 榨雪菜）
        "榨雪菜肉絲冬粉(小/湯)",            # 靚
    ],
    "expected_groups": [
        # 7 筆全部品項或規格不同，不應合併
        ("榨雪菜肉絲米粉", "小 湯", 1),
        ("雪菜肉絲冬粉", "小 湯", 1),
        ("榨雪菜肉絲拉麵", "小 湯", 1),
        ("榨雪菜肉絲拉麵+海帶根", "小 湯 不油", 1),
        ("純肉絲冬粉", "小 湯", 1),
        ("榨菜肉絲拉麵", "小 乾", 1),
        ("榨雪菜肉絲冬粉", "小 湯", 1),
    ],
}

CASE_MIXED_TYPO = {
    "title": "邊界 - 同款不同寫法",
    "raw": [
        "排骨",
        "排骨飯",
        "排骨便當",
        "排骨飯 兩份",
        "雞腿 一份",
    ],
    "expected_groups": [
        ("排骨飯", "", 5),
        ("雞腿飯", "", 1),
    ],
}


# ── 顯示 ─────────────────────────────────────────────────────────────────────

def _strwidth(s: str) -> int:
    """計算字串在 monospace 終端機的視覺寬度（CJK 全形 = 2）。"""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)


def _pad(s: str, width: int, align: str = "left") -> str:
    diff = max(0, width - _strwidth(s))
    return (" " * diff + s) if align == "right" else (s + " " * diff)


def _print_table(rows: list[tuple[str, str, int]]) -> None:
    """印 名稱 ｜ 品項 ｜ 數量 三欄表格。"""
    headers = ("名稱", "品項", "數量")
    col0 = max([_strwidth(headers[0])] + [_strwidth(r[0]) for r in rows])
    col1 = max([_strwidth(headers[1])] + [_strwidth(r[1]) for r in rows])
    col2 = max([_strwidth(headers[2])] + [_strwidth(str(r[2])) for r in rows])

    print(f"  {_pad(headers[0], col0)} ｜ {_pad(headers[1], col1)} ｜ {_pad(headers[2], col2, 'right')}")
    print(f"  {'─' * (col0 + col1 + col2 + 8)}")
    for cat, mod, qty in rows:
        print(f"  {_pad(cat, col0)} ｜ {_pad(mod, col1)} ｜ {_pad(str(qty), col2, 'right')}")
    total = sum(r[2] for r in rows)
    print(f"  {'─' * (col0 + col1 + col2 + 8)}")
    print(f"  共 {total} 筆")


def run_case(case: dict) -> None:
    print(f"\n{'═'*60}")
    print(f"案例：{case['title']}（{len(case['raw'])} 筆）")
    print(f"{'═'*60}")

    print("\n[原始輸入]")
    for x in case["raw"]:
        print(f"  - {x}")

    print(f"\n[LLM 彙整結果]")
    try:
        normalized = normalize_orders(case["raw"])
    except Exception as e:
        print(f"  ❌ LLM call 失敗：{e}")
        return

    rows = [(it.get("category", ""), it.get("modifier", ""), it.get("quantity", 1)) for it in normalized]
    _print_table(rows)

    print("\n[期望結果]")
    _print_table(case["expected_groups"])


def main() -> None:
    # provider-specific 前置檢查
    if PROVIDER == "gemini" and not os.getenv("GOOGLE_API_KEY"):
        print("❌ provider=gemini 但缺少 GOOGLE_API_KEY 環境變數", file=sys.stderr)
        sys.exit(1)

    print(f"Provider: {PROVIDER}", end="")
    if PROVIDER == "ollama":
        print(f"  ({OLLAMA_HOST})")
    else:
        print()

    if FAST_MODEL == SLOW_MODEL:
        print(f"策略：單模型 {FAST_MODEL}（不 fallback）")
    else:
        print(f"策略：fast={FAST_MODEL}（簡單）→ 校驗失敗 fallback → slow={SLOW_MODEL}（複雜）")

    cases = [
        CASE_DRINKS,       # ✅ 通過（飲料-八曜和茶）
        CASE_FOOD,         # ✅ 通過（餐點-便當）
        CASE_REAL_DRINKS,  # ✅ 通過（青山飲料）
        CASE_REAL_NOODLES,   # 待測（北方麵食）
        # CASE_MIXED_TYPO,     # 待測（同款不同寫法）
    ]
    if len(sys.argv) > 1:
        idx = int(sys.argv[1])
        cases = [cases[idx]]

    for case in cases:
        run_case(case)

    print()


if __name__ == "__main__":
    main()
