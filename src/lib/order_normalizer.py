"""訂單彙整 LLM normalizer（production）。

雙階段策略：
  1. FAST_MODEL（簡單任務）跑一次
  2. 用 _estimate_total 校驗總份數是否等於原始輸入筆數
  3. 校驗失敗 → 退回 SLOW_MODEL（複雜任務）
  4. 兩階段都失敗或超出總時間預算 → 回 None，由 caller 退回 regex

支援 provider：
  - gemini（雲端，需 GOOGLE_API_KEY）
  - ollama（本地 Ollama server）
  - litellm（任何 OpenAI-compatible proxy / LiteLLM Gateway）

env 解析優先序：
  Provider:  NORMALIZER_PROVIDER > AGENT_MODE > "gemini"
  Fast:      NORMALIZER_FAST_MODEL > MODEL_NAME      （簡單）
  Slow:      NORMALIZER_SLOW_MODEL > ROOT_MODEL      （複雜）
  Ollama:    OLLAMA_HOST > http://localhost:11434
  LiteLLM:   LITELLM_BASE_URL + LITELLM_API_KEY
  Budget:    NORMALIZER_BUDGET_S（預設 20.0 秒）
  Legacy:    NORMALIZER_MODEL（若設則強制單模型，不 fallback）

提示：unit-test-agent/normalize_orders.py 是 prompt 驗證的 sandbox，與此檔案 prompt 設計需保持一致。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Optional

logger = logging.getLogger(__name__)

# ── Provider 與模型解析 ──────────────────────────────────────────────────────

PROVIDER = (
    os.getenv("NORMALIZER_PROVIDER")
    or os.getenv("AGENT_MODE")
    or "gemini"
).lower()

if PROVIDER in ("ollama", "litellm"):
    _FAST_DEFAULT = "gemma4:e4b"
    _SLOW_DEFAULT = "gemma4:31b"
else:  # gemini
    _FAST_DEFAULT = "gemini-2.5-flash-lite"
    _SLOW_DEFAULT = "gemini-2.5-flash"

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

TOTAL_BUDGET_S = float(os.getenv("NORMALIZER_BUDGET_S", "20.0"))
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://localhost:11434")

if _legacy := os.getenv("NORMALIZER_MODEL"):
    FAST_MODEL = SLOW_MODEL = _legacy


# ── Prompt 與 Schema ─────────────────────────────────────────────────────────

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
                    "category":  {"type": "string"},
                    "size":      {"type": "string"},
                    "modifier":  {"type": "string"},
                    "quantity":  {"type": "integer"},
                    "item_type": {"type": "string", "enum": ["drink", "food", "other"]},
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
_QTY_RE = re.compile(r"(\d+|[一兩二三四五六七八九十])\s*[杯份碗個]")


def _estimate_qty(line: str) -> int:
    m = _QTY_RE.search(line)
    if not m:
        return 1
    raw = m.group(1)
    return int(raw) if raw.isdigit() else _CN_NUM.get(raw, 1)


def _estimate_total(raw_items: list[str]) -> int:
    return sum(_estimate_qty(x) for x in raw_items)


# ── LLM 呼叫 ─────────────────────────────────────────────────────────────────


def _extract_items(content: str) -> list[dict]:
    """寬鬆解析 LLM 回傳:接受 `{"items":[...]}`/`{"orders":[...]}`/任意 dict-with-list/
    純 list,並剝掉 markdown code fence。"""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()

    parsed = json.loads(text)

    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for key in ("items", "orders", "data", "result", "results"):
            v = parsed.get(key)
            if isinstance(v, list):
                return v
        for v in parsed.values():
            if isinstance(v, list):
                return v
    return []


async def _call_gemini(model: str, user_text: str) -> list[dict]:
    """async Gemini 呼叫。"""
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
    response = await client.aio.models.generate_content(
        model=model, contents=user_text, config=config,
    )
    if not response.text:
        fr = (getattr(response.candidates[0], "finish_reason", "unknown")
              if response.candidates else "no-candidates")
        raise RuntimeError(f"Gemini 回傳空字串。finish_reason={fr}")
    return _extract_items(response.text)


async def _call_ollama(model: str, user_text: str) -> list[dict]:
    """async Ollama 呼叫（透過 native /api/chat + format JSON schema）。"""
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
        "format": _RESPONSE_SCHEMA,    # Ollama 0.5+ 直接吃 JSON schema
        "options": {"temperature": 0.0},
        "stream": False,
        "keep_alive": "30m",          # 跑完保留 30 分鐘避免下次冷啟動
    }
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(f"{OLLAMA_HOST}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()

    content = (data.get("message") or {}).get("content", "")
    if not content:
        raise RuntimeError(f"Ollama 回傳空字串。response={data}")
    return _extract_items(content)


async def _call_litellm(model: str, user_text: str) -> list[dict]:
    """OpenAI-compatible 呼叫（LiteLLM Gateway / 任何 OAI 兼容 proxy）。

    用 `LITELLM_BASE_URL` + `LITELLM_API_KEY`,httpx POST `/chat/completions`。
    `response_format: json_object` 提示 proxy 進 JSON mode,如果不支援會被忽略,
    系統 prompt 仍要求只輸出 JSON,實務上沒差。
    """
    try:
        import httpx
    except ImportError as e:
        raise RuntimeError(
            "litellm provider 需要 httpx,請執行: pip install httpx"
        ) from e

    base = (os.getenv("LITELLM_BASE_URL") or os.getenv("LITELLM_API_BASE") or "").rstrip("/")
    if not base:
        raise RuntimeError("AGENT_MODE=litellm 需設定 LITELLM_BASE_URL")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    api_key = os.getenv("LITELLM_API_KEY") or ""

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    async with httpx.AsyncClient(timeout=120, verify=False) as client:
        resp = await client.post(f"{base}/chat/completions", json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as e:
        raise RuntimeError(f"LiteLLM 回傳結構異常: {data}") from e
    if not content:
        raise RuntimeError(f"LiteLLM 回傳空字串。response={data}")

    return _extract_items(content)


async def _call_llm(model: str, raw_items: list[str]) -> list[dict]:
    """Provider dispatcher。失敗 raise。"""
    user_text = "原始訂單列表：\n" + "\n".join(f"- {x}" for x in raw_items)
    if PROVIDER == "ollama":
        return await _call_ollama(model, user_text)
    if PROVIDER == "litellm":
        return await _call_litellm(model, user_text)
    return await _call_gemini(model, user_text)


# ── 對外 API ─────────────────────────────────────────────────────────────────

async def normalize_orders(
    raw_items: list[str],
) -> Optional[list[tuple[str, str, str, int, str]]]:
    """彙整訂單品項。

    Returns:
        [(category, size, modifier, quantity, item_type), ...]  成功
        []                                                       輸入空 list
        None                                                     兩階段都失敗或超預算（caller 應 regex fallback）

    item_type ∈ {"drink", "food", "other"}；無法解析時填 "other"。
    """
    if not raw_items:
        return []

    expected = _estimate_total(raw_items)

    async def _two_stage() -> Optional[list[dict]]:
        # Stage 1: fast
        fast_result: Optional[list[dict]] = None
        try:
            fast_result = await _call_llm(FAST_MODEL, raw_items)
            actual = sum(it.get("quantity", 0) for it in fast_result)
            if actual == expected:
                logger.info(
                    "normalizer fast OK (%s, %d/%d items)", FAST_MODEL, actual, expected,
                )
                return fast_result
            logger.info(
                "normalizer fast 校驗失敗 (%s) actual=%d expected=%d → fallback slow",
                FAST_MODEL, actual, expected,
            )
        except Exception as e:
            logger.warning("normalizer fast 失敗 (%s): %s → fallback slow", FAST_MODEL, e)

        if FAST_MODEL == SLOW_MODEL:
            # 強制單模型，沒有 fallback 對象
            return fast_result

        # Stage 2: slow
        try:
            slow_result = await _call_llm(SLOW_MODEL, raw_items)
            actual = sum(it.get("quantity", 0) for it in slow_result)
            if actual != expected:
                logger.warning(
                    "normalizer slow 也校驗失敗 (%s) actual=%d expected=%d",
                    SLOW_MODEL, actual, expected,
                )
            return slow_result
        except Exception as e:
            logger.warning("normalizer slow 失敗 (%s): %s", SLOW_MODEL, e)
            return None

    try:
        result = await asyncio.wait_for(_two_stage(), timeout=TOTAL_BUDGET_S)
    except asyncio.TimeoutError:
        logger.warning("normalizer 超出總預算 %.1fs", TOTAL_BUDGET_S)
        return None

    if not result:
        return None

    try:
        return [
            (
                it["category"],
                it.get("size", "") or "",
                it.get("modifier", "") or "",
                int(it["quantity"]),
                _coerce_item_type(it.get("item_type")),
            )
            for it in result
        ]
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("normalizer 結果結構不符: %s", e)
        return None


_VALID_TYPES = {"drink", "food", "other"}


def _coerce_item_type(value) -> str:
    if isinstance(value, str) and value.lower() in _VALID_TYPES:
        return value.lower()
    return "other"
