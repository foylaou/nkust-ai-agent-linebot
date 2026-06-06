"""店家分類器:用 Google Places API (New) v1 判斷店名是飲料店還是餐廳,結果存 DB 快取。

對外只有 `classify_session_unit(title)` 一個 async 函式:
  - 從 title 抽店名(剝掉日期/時間/結單/滿X送之類雜訊)
  - 查 DB cache,30 天內 hit 就直接回
  - miss → 打 Places API → 把結果存 cache → 回單位
  - API 失敗或店名查無 → 回 None,讓 caller 走 keyword fallback

env:
  GOOGLE_PLACES_API_KEY  必要,沒設就直接回 None
  PLACES_CACHE_TTL_DAYS  快取存活天數(預設 30)
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Optional

import psycopg2

logger = logging.getLogger(__name__)

# ── Primary type → 單位 ────────────────────────────────────────────────────────

_DRINK_TYPES = {
    "tea_house", "coffee_shop", "bubble_tea_store", "juice_shop",
    "cafe", "ice_cream_shop", "cat_cafe", "dog_cafe",
    "bar", "pub", "wine_bar",
}
_FOOD_TYPES = {
    # 通用
    "restaurant", "fast_food_restaurant", "fine_dining_restaurant",
    "meal_takeaway", "meal_delivery", "food_court", "cafeteria",
    "diner", "buffet_restaurant",
    # 亞洲
    "chinese_restaurant", "japanese_restaurant", "korean_restaurant",
    "thai_restaurant", "vietnamese_restaurant", "indian_restaurant",
    "indonesian_restaurant", "asian_restaurant",
    "ramen_restaurant", "sushi_restaurant", "dumpling_restaurant",
    "dim_sum_restaurant", "noodle_restaurant",
    # 西方
    "italian_restaurant", "mexican_restaurant", "french_restaurant",
    "spanish_restaurant", "greek_restaurant", "american_restaurant",
    "brazilian_restaurant", "mediterranean_restaurant",
    "lebanese_restaurant", "middle_eastern_restaurant",
    "turkish_restaurant", "african_restaurant", "afghani_restaurant",
    # 特定品類
    "pizza_restaurant", "hamburger_restaurant", "steak_house",
    "barbecue_restaurant", "bar_and_grill", "seafood_restaurant",
    "vegan_restaurant", "vegetarian_restaurant",
    "breakfast_restaurant", "brunch_restaurant",
    "deli", "sandwich_shop", "bagel_shop", "donut_shop",
    "bakery", "confectionery", "candy_store", "chocolate_shop",
    "dessert_restaurant", "dessert_shop",
}


# 過於泛用的 type 不視為「確定的食物」,讓 caller 走 keyword fallback。
# 例如「茶湯會」會被 Places 標成 generic restaurant,但 title 含「茶」應該是飲料。
_GENERIC_TYPES = {"restaurant", "meal_takeaway", "meal_delivery", "food_court"}


def _primary_type_to_unit(primary_type: str) -> Optional[str]:
    if primary_type in _DRINK_TYPES:
        return "杯"
    if primary_type in _GENERIC_TYPES:
        return None
    if primary_type in _FOOD_TYPES:
        return "份"
    return None


# ── 店名萃取 ──────────────────────────────────────────────────────────────────

_NOISE_PATTERNS = [
    re.compile(r"\d{1,2}/\d{1,2}"),              # 5/29
    re.compile(r"\d{4}-\d{1,2}-\d{1,2}"),        # 2026-06-05
    re.compile(r"\d{1,2}:\d{1,2}"),              # 10:30
    re.compile(r"\([^)]*\)"),                    # (滿400送)
    re.compile(r"（[^）]*）"),                    # 全形括號
    re.compile(r"滿\d+送\d*"),                   # 滿400送50
    re.compile(r"(結單|截止|快速團|代訂|代購|外送|內用|外帶|自取)"),
]
_TRAILING_TAGS = re.compile(r"[團組批包]$")

# 通用詞跳過 Places 查詢,直接讓 caller 走 keyword fallback。
# Places 對「下午茶」「晚餐」等模糊詞會 fuzzy match 到任意餐廳。
_GENERIC_WORDS = {
    "晚餐", "午餐", "早餐", "宵夜", "點心", "便當", "餐",
    "下午茶", "飲料", "飲品", "茶", "咖啡",
    "訂餐", "訂單", "訂飲", "外送", "外帶",
}


def _clean_title(title: str) -> str:
    """從接龍標題剝出店名。"""
    t = title or ""
    for p in _NOISE_PATTERNS:
        t = p.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = _TRAILING_TAGS.sub("", t).strip()
    return t


def _is_generic(name: str) -> bool:
    """判斷清乾淨的名稱是否只是通用詞、不值得打 Places API。"""
    if not name or len(name) < 2:
        return True
    return name in _GENERIC_WORDS


# ── DB 快取 ───────────────────────────────────────────────────────────────────

def _db_params() -> dict:
    return dict(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "adk_memory"),
        user=os.getenv("POSTGRES_USER", "postgres"),
        password=os.getenv("POSTGRES_PASSWORD", "secret"),
    )


_table_ready = False


def _ensure_table() -> None:
    global _table_ready
    if _table_ready:
        return
    try:
        with psycopg2.connect(**_db_params()) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS place_classification (
                        name         TEXT        PRIMARY KEY,
                        unit         CHAR(1),
                        primary_type TEXT,
                        queried_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                """)
            conn.commit()
        _table_ready = True
    except Exception as e:
        logger.warning("places_classifier: create table failed: %s", e)


def _ttl_days() -> int:
    try:
        return int(os.getenv("PLACES_CACHE_TTL_DAYS", "30"))
    except ValueError:
        return 30


def _cache_get(name: str) -> Optional[str]:
    """快取 hit → 回 unit;miss / 過期 / DB 失敗 → None。"""
    _ensure_table()
    cutoff = datetime.utcnow() - timedelta(days=_ttl_days())
    try:
        with psycopg2.connect(**_db_params()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT unit FROM place_classification "
                    "WHERE name=%s AND queried_at >= %s",
                    (name, cutoff),
                )
                row = cur.fetchone()
                return row[0] if row else None
    except Exception as e:
        logger.warning("places_classifier: cache get failed: %s", e)
        return None


def _cache_put(name: str, unit: Optional[str], primary_type: Optional[str]) -> None:
    _ensure_table()
    try:
        with psycopg2.connect(**_db_params()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO place_classification (name, unit, primary_type, queried_at) "
                    "VALUES (%s, %s, %s, NOW()) "
                    "ON CONFLICT (name) DO UPDATE SET "
                    "  unit = EXCLUDED.unit, "
                    "  primary_type = EXCLUDED.primary_type, "
                    "  queried_at = EXCLUDED.queried_at",
                    (name, unit, primary_type),
                )
            conn.commit()
    except Exception as e:
        logger.warning("places_classifier: cache put failed: %s", e)


# ── Places API call ──────────────────────────────────────────────────────────

_PLACES_ENDPOINT = "https://places.googleapis.com/v1/places:searchText"


async def _call_places_api(query: str) -> Optional[str]:
    """回 primaryType 字串,失敗 / 無結果 → None。"""
    api_key = os.getenv("GOOGLE_PLACES_API_KEY")
    if not api_key:
        return None

    import httpx
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "places.displayName,places.primaryType,places.types",
    }
    payload = {
        "textQuery": query,
        "languageCode": "zh-TW",
        "regionCode": "TW",
        # 拿多筆,因為連鎖店第一筆常常是「品牌總部」沒有具體 primaryType,
        # 後面的分店才會有 bubble_tea_store / restaurant 等。
        "maxResultCount": 5,
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(_PLACES_ENDPOINT, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        places = data.get("places") or []
        if not places:
            return None

        # 驗證:Places 是 fuzzy match,query 跟 displayName 至少要有子字串重疊,
        # 不然「春日飲品」會錯誤匹配到「春日和食」這種無關的店。
        # normalize 空白和常見標點,讓「CoCo都可」能匹配到「CoCo 都可」。
        def _norm(s: str) -> str:
            s = s.lower()
            return re.sub(r"[\s\-_·・·.，,。、（）()\[\]【】]", "", s)
        q_norm = _norm(query)

        def _match(p: dict) -> bool:
            name_norm = _norm((p.get("displayName") or {}).get("text") or "")
            return bool(name_norm) and (q_norm in name_norm or name_norm in q_norm)

        valid = [p for p in places if _match(p)]
        if not valid:
            return None

        # 第一輪:挑 primaryType 屬於我們認得集合的
        for p in valid:
            primary = p.get("primaryType")
            if primary and (primary in _DRINK_TYPES or primary in _FOOD_TYPES):
                return primary
        # 第二輪:任何認得的 types[] 元素
        for p in valid:
            for t in (p.get("types") or []):
                if t in _DRINK_TYPES or t in _FOOD_TYPES:
                    return t
        # 第三輪:至少回第一個有 primaryType 的(讓 caller / cache 留紀錄)
        for p in valid:
            if p.get("primaryType"):
                return p["primaryType"]
        return None
    except Exception as e:
        logger.warning("places_classifier: API call failed for %r: %s", query, e)
        return None


# ── 對外 API ─────────────────────────────────────────────────────────────────

async def classify_session_unit(title: str) -> Optional[str]:
    """從訂單標題判斷單位。"杯"/"份"/None。

    流程: 萃取店名 → 查 cache → miss 就打 Places API → 存 cache → 回單位。
    完全失敗 / 沒結果 → None,讓 caller 走 keyword fallback。
    """
    name = _clean_title(title)
    if not name or _is_generic(name):
        return None

    cached = await asyncio.to_thread(_cache_get, name)
    if cached:
        return cached

    primary_type = await _call_places_api(name)
    unit = _primary_type_to_unit(primary_type) if primary_type else None

    # 即使 unit 是 None 也要存,避免一直重打 API
    await asyncio.to_thread(_cache_put, name, unit, primary_type)
    return unit
