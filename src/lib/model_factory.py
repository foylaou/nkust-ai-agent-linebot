"""共用模型工廠。

依 `AGENT_MODE` 決定回傳的模型物件型態：

- `gemini`  → 直接回傳模型名稱字串，讓 ADK 走 Google GenAI / Vertex 路徑。
- `ollama`  → 回傳 `LiteLlm`，把本機 Ollama 當成 OpenAI-compatible endpoint。
- `litellm` → 回傳 `LiteLlm`，可指向任何 OpenAI-compatible proxy（例如自架的
              LiteLLM Gateway），或讓 LiteLLM 依模型字串前綴自己路由到對應 provider。

呼叫端只用 `get_root_model()` / `get_sub_model()` / `get_keyword_model()` 即可，
不必再各自重複 `if _agent_mode == "ollama": ...` 的邏輯。
"""

from __future__ import annotations

import os
from typing import Any

_DEFAULT_GEMINI_ROOT = "gemini-2.0-flash"
_DEFAULT_GEMINI_SUB = "gemini-2.5-flash"
_DEFAULT_OLLAMA_ROOT = "gemma4:31b"

_initialized = False


def _agent_mode() -> str:
    return os.getenv("AGENT_MODE", "gemini").strip().lower()


def _ssl_verify() -> bool:
    """是否驗證 TLS 憑證。預設 False 以相容自簽 / 內網憑證。"""
    return os.getenv("LITELLM_SSL_VERIFY", "0").strip().lower() in ("1", "true", "yes")


def _init_litellm_session_once() -> None:
    """為 litellm 本身設一個 verify 設定。

    注意：litellm 內部走 OpenAI 路徑時會自己建立 `AsyncOpenAI`，這個 session
    不一定會被使用；真正可靠的方式是直接把 `api_base` / `api_key` 當作 kwargs
    傳給 `LiteLlm(...)`（見 `_wrap_litellm`）。這裡保留只是維持與舊行為相容。
    """
    global _initialized
    if _initialized:
        return

    import httpx
    import litellm

    litellm.aclient_session = httpx.AsyncClient(verify=_ssl_verify())
    _initialized = True


def _proxy_config() -> tuple[str | None, str | None]:
    """回傳 (api_base, api_key)，會把 base URL 自動補 /v1。"""
    mode = _agent_mode()
    if mode == "ollama":
        base = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        return base, os.getenv("OLLAMA_API_KEY") or "ollama"

    if mode == "litellm":
        base = os.getenv("LITELLM_BASE_URL") or os.getenv("LITELLM_API_BASE")
        api_key = os.getenv("LITELLM_API_KEY")
        if base:
            base = base.rstrip("/")
            if not base.endswith("/v1"):
                base = f"{base}/v1"
        return base, api_key

    return None, None


def _wrap_litellm(model_name: str) -> Any:
    """把模型名稱轉成 `LiteLlm` 實例。

    - 若 `model_name` 已含 provider 前綴（含 `/`），原樣使用。
    - 否則預設加 `openai/` 前綴（OpenAI-compatible proxy / Ollama 走這條）。
    - 直接把 `api_base` / `api_key` 當作 kwargs 傳入，避免 litellm 內部 OpenAI
      client 不讀 env var 造成連線錯誤。
    """
    from google.adk.models.lite_llm import LiteLlm

    _init_litellm_session_once()
    name = model_name if "/" in model_name else f"openai/{model_name}"

    api_base, api_key = _proxy_config()
    kwargs: dict[str, Any] = {"model": name}
    if api_base:
        kwargs["api_base"] = api_base
    if api_key:
        kwargs["api_key"] = api_key
    return LiteLlm(**kwargs)


def _build(model_name: str) -> Any:
    mode = _agent_mode()
    if mode in ("ollama", "litellm"):
        return _wrap_litellm(model_name)
    return model_name  # gemini


def get_root_model() -> Any:
    """Root agent 用模型。"""
    mode = _agent_mode()
    if mode == "ollama":
        name = os.getenv("ROOT_MODEL", _DEFAULT_OLLAMA_ROOT)
    elif mode == "litellm":
        name = os.getenv("ROOT_MODEL") or os.getenv("MODEL_NAME", "")
        if not name:
            raise RuntimeError("AGENT_MODE=litellm 需設定 ROOT_MODEL 或 MODEL_NAME")
    else:
        name = os.getenv("ROOT_MODEL", _DEFAULT_GEMINI_ROOT)
    return _build(name)


def get_sub_model() -> Any:
    """子 agent 用模型（對應原本 `SUB_MODEL` / `MODEL_NAME`）。"""
    name = os.getenv("MODEL_NAME", _DEFAULT_GEMINI_SUB)
    return _build(name)


def get_keyword_model() -> Any:
    """keyword_agent 用模型；可獨立用 `KEYWORD_MODEL` 指定較小的模型。"""
    name = os.getenv("KEYWORD_MODEL") or os.getenv("MODEL_NAME", _DEFAULT_GEMINI_SUB)
    return _build(name)
