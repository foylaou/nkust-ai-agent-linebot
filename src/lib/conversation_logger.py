"""每次 chat() 互動寫一行 JSONL 到 logs/conversations/YYYY-MM-DD.jsonl，方便事後 debug。

每筆 record 包含：
  - 時間戳、user_id、group_id、session_id
  - 使用者輸入
  - events 列表（含 tool_call args 與 tool_response，用於追蹤 agent 流程）
  - 最終回覆文字、Flex 摘要
  - 處理時間（ms）
  - fallback 旗標（是否落到「沒有回應，請再試一次」）

寫檔失敗不會阻斷 chat()，只記 logger.warning。

env 控制：
  CONVERSATION_LOG_DIR  覆寫 log 目錄（預設 <project_root>/logs/conversations/）
  CONVERSATION_LOG_DISABLED=1  關掉 log
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_DIR = Path(__file__).resolve().parents[2] / "logs" / "conversations"
LOG_DIR = Path(os.getenv("CONVERSATION_LOG_DIR", _DEFAULT_DIR))
DISABLED = os.getenv("CONVERSATION_LOG_DISABLED", "").lower() in ("1", "true", "yes")


def extract_event_summary(event: Any) -> dict:
    """從 ADK Event 抽出 debug 用摘要，含 tool_call / tool_response 完整 args。"""
    out: dict = {"author": getattr(event, "author", None)}

    content = getattr(event, "content", None)
    if not content or not getattr(content, "parts", None):
        if hasattr(event, "is_final_response") and event.is_final_response():
            out["is_final"] = True
        return out

    parts_summary: list[dict] = []
    for part in content.parts:
        p: dict = {}
        if text := getattr(part, "text", None):
            p["text"] = text
        if fc := getattr(part, "function_call", None):
            args = getattr(fc, "args", None)
            p["function_call"] = {
                "name": getattr(fc, "name", None),
                "args": dict(args) if args else {},
            }
        if fr := getattr(part, "function_response", None):
            resp = getattr(fr, "response", None)
            p["function_response"] = {
                "name": getattr(fr, "name", None),
                "response": _safe_jsonable(resp) if resp else {},
            }
        if p:
            parts_summary.append(p)

    if parts_summary:
        out["parts"] = parts_summary
    if hasattr(event, "is_final_response") and event.is_final_response():
        out["is_final"] = True
    return out


def _safe_jsonable(obj: Any) -> Any:
    """把 tool response 之類的東西做最大努力轉成可 json.dumps 的形式。"""
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _safe_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_safe_jsonable(v) for v in obj]
    try:
        return json.loads(json.dumps(obj, default=str, ensure_ascii=False))
    except Exception:
        return repr(obj)


def _flex_summary(flex_data: Any) -> tuple[bool, Any]:
    """回 (有沒有 flex, alt 文字摘要)。"""
    if flex_data is None:
        return False, None
    if isinstance(flex_data, dict):
        return True, flex_data.get("altText")
    if isinstance(flex_data, list):
        return True, [c.get("altText") for c in flex_data if isinstance(c, dict)]
    return True, repr(flex_data)


def log_chat(
    *,
    user_id: str,
    text: str,
    group_id: str | None = None,
    session_id: str | None = None,
    events: list[Any] | None = None,
    final_text: str = "",
    flex_data: Any = None,
    duration_ms: int = 0,
    error: str | None = None,
) -> None:
    """寫一筆 chat 互動到當日 jsonl。"""
    if DISABLED:
        return

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LOG_DIR / f"{datetime.now().strftime('%Y-%m-%d')}.jsonl"

        has_flex, flex_alt = _flex_summary(flex_data)
        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "user_id": user_id,
            "group_id": group_id,
            "session_id": session_id,
            "input": text,
            "events": [extract_event_summary(e) for e in (events or [])],
            "final_text": final_text,
            "has_flex": has_flex,
            "flex_alt": flex_alt,
            "duration_ms": duration_ms,
            "fallback": final_text == "(沒有回應，請再試一次)",
        }
        if error:
            record["error"] = error

        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning("conversation log write failed: %s", e)
