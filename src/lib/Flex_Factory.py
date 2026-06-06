from __future__ import annotations
import re
from collections import Counter

# 常見甜度/冰塊關鍵字，用來拆 品項 vs 規格
_SPEC_RE = re.compile(
    r'(無糖|微糖|少糖|半糖|\d+分糖|正常糖|全糖|去冰|少冰|微冰|常溫|正常冰|全冰|多冰)'
)


def _parse_item_spec(raw: str) -> tuple[str, str]:
    """把一行訂單文字拆成 (品項, 規格)。"""
    m = _SPEC_RE.search(raw)
    if m:
        return raw[:m.start()].strip(), raw[m.start():].strip()
    return raw.strip(), ""


def _fmt_dt(iso_str: str) -> str:
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.strftime("%m/%d %H:%M")
    except Exception:
        return str(iso_str)[:10]


# 飲料關鍵字 → 用「杯」;其他預設「份」。看 session.title 判斷。
_DRINK_KEYWORDS = (
    "飲料", "飲品", "下午茶", "茶", "咖啡", "coffee", "tea",
    "手搖", "珍奶", "奶茶", "果汁", "汽水", "可樂", "氣泡",
)


def order_unit(session) -> str:
    """判斷單位。優先序:session.unit(DB 存的 Places 結果)→ 飲料關鍵字 → 「份」。"""
    stored = getattr(session, "unit", None)
    if stored in ("杯", "份"):
        return stored
    title = (getattr(session, "title", "") or "").lower()
    if any(kw in title for kw in _DRINK_KEYWORDS):
        return "杯"
    return "份"


# 單品 keyword heuristic — normalizer 失敗 fallback 時用,或 item_type=other 時推斷
_DRINK_ITEM_KEYWORDS = (
    "茶", "咖啡", "coffee", "latte", "拿鐵", "奶茶", "可樂", "汽水",
    "氣泡", "果汁", "珍奶", "思慕昔", "冰沙", "雪花冰", "刨冰",
    "可可", "豆漿", "牛奶", "優酪", "養樂多",
)
_FOOD_ITEM_KEYWORDS = (
    "飯", "麵", "粥", "便當", "餐盒", "排骨", "雞腿", "漢堡", "薯",
    "餃", "湯", "麵線", "滷", "小菜", "麵包", "蛋糕", "三明治",
    "壽司", "握壽司", "捲", "鍋",
)


def guess_item_type(category: str) -> str:
    """從品項名稱猜 drink/food/other。regex fallback 與 other 推斷時使用。"""
    name = (category or "")
    if any(kw in name for kw in _DRINK_ITEM_KEYWORDS):
        return "drink"
    if any(kw in name for kw in _FOOD_ITEM_KEYWORDS):
        return "food"
    return "other"


def _unit_for_type(item_type: str, session_unit: str) -> str:
    """依 item_type 決定該列單位;other 沿用 session 預設。"""
    if item_type == "drink":
        return "杯"
    if item_type == "food":
        return "份"
    return session_unit


class FlexFactory:
    """
    產生 linebot v3 FlexMessage.from_dict() 可接受的原始 dict。
    每個 public method 回傳 {"altText": str, "contents": dict}，
    使用端再包成 FlexMessage.from_dict({"type":"flex", **result})。
    """

    # ------------------------------------------------------------------
    # Calendar
    # ------------------------------------------------------------------

    @staticmethod
    def calendar_bubble(event: dict) -> dict:
        title = event.get("summary", "無標題")
        start = event.get("start", {})
        end = event.get("end", {})
        start_str = _fmt_dt(start.get("dateTime", start.get("date", "")))
        end_str   = _fmt_dt(end.get("dateTime", end.get("date", "")))
        event_id  = event.get("id", "")
        short_id  = event_id[:10] + "…" if len(event_id) > 10 else event_id

        return {
            "type": "bubble",
            "size": "kilo",
            "header": {
                "type": "box",
                "layout": "vertical",
                "paddingAll": "8px",
                "backgroundColor": "#06C755",
                "contents": [
                    {"type": "text", "text": "📅 行事曆", "color": "#FFFFFF", "size": "xs", "weight": "bold"}
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "paddingAll": "12px",
                "contents": [
                    {"type": "text", "text": title, "weight": "bold", "size": "sm", "wrap": True},
                    {"type": "text", "text": f"⏰ {start_str} ～ {end_str}", "size": "xs", "color": "#555555"},
                    {"type": "text", "text": f"ID: {short_id}", "size": "xxs", "color": "#AAAAAA"},
                ],
            },
        }

    @staticmethod
    def calendar_carousel(events: list[dict]) -> dict:
        bubbles = [FlexFactory.calendar_bubble(e) for e in events[:10]]
        return {
            "altText": f"找到 {len(bubbles)} 筆行程",
            "contents": {"type": "carousel", "contents": bubbles},
        }

    # ------------------------------------------------------------------
    # Email
    # ------------------------------------------------------------------

    @staticmethod
    def email_bubble(msg: dict) -> dict:
        subject = msg.get("subject", "無主旨")
        sender  = msg.get("sender", "未知寄件者")
        # 只留顯示名稱，去掉 <email>
        if "<" in sender:
            sender = sender.split("<")[0].strip().strip('"')
        msg_id   = msg.get("id", "")
        short_id = msg_id[:10] + "…" if len(msg_id) > 10 else msg_id

        return {
            "type": "bubble",
            "size": "kilo",
            "header": {
                "type": "box",
                "layout": "vertical",
                "paddingAll": "8px",
                "backgroundColor": "#EA4335",
                "contents": [
                    {"type": "text", "text": "✉️ Gmail", "color": "#FFFFFF", "size": "xs", "weight": "bold"}
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "paddingAll": "12px",
                "contents": [
                    {"type": "text", "text": subject, "weight": "bold", "size": "sm", "wrap": True},
                    {"type": "text", "text": f"寄件者: {sender}", "size": "xs", "color": "#555555", "wrap": True},
                    {"type": "text", "text": f"ID: {short_id}", "size": "xxs", "color": "#AAAAAA"},
                ],
            },
        }

    @staticmethod
    def email_carousel(emails: list[dict]) -> dict:
        bubbles = [FlexFactory.email_bubble(e) for e in emails[:10]]
        return {
            "altText": f"有 {len(bubbles)} 封未讀郵件",
            "contents": {"type": "carousel", "contents": bubbles},
        }

    # ------------------------------------------------------------------
    # Calendar event confirmation
    # ------------------------------------------------------------------

    @staticmethod
    def confirm_event_card(summary: str, start_time: str, end_time: str) -> dict:
        """新增行事曆前的確認卡，含「同意」「拒絕」postback 按鈕。"""
        start_display = _fmt_dt(start_time)
        end_display   = _fmt_dt(end_time)
        return {
            "altText": f"確認新增行程：{summary}",
            "contents": {
                "type": "bubble",
                "header": {
                    "type": "box",
                    "layout": "vertical",
                    "paddingAll": "10px",
                    "backgroundColor": "#06C755",
                    "contents": [
                        {"type": "text", "text": "📅 新增行事曆", "color": "#FFFFFF", "weight": "bold", "size": "md"}
                    ],
                },
                "body": {
                    "type": "box",
                    "layout": "vertical",
                    "spacing": "md",
                    "paddingAll": "14px",
                    "contents": [
                        {"type": "text", "text": summary, "weight": "bold", "size": "lg", "wrap": True},
                        {
                            "type": "box",
                            "layout": "vertical",
                            "spacing": "xs",
                            "contents": [
                                {"type": "text", "text": f"開始：{start_display}", "size": "sm", "color": "#444444"},
                                {"type": "text", "text": f"結束：{end_display}",   "size": "sm", "color": "#444444"},
                            ],
                        },
                    ],
                },
                "footer": {
                    "type": "box",
                    "layout": "horizontal",
                    "spacing": "sm",
                    "contents": [
                        {
                            "type": "button",
                            "action": {"type": "postback", "label": "✅ 同意", "data": "calendar:confirm"},
                            "style": "primary",
                            "color": "#06C755",
                            "flex": 1,
                        },
                        {
                            "type": "button",
                            "action": {"type": "postback", "label": "❌ 拒絕", "data": "calendar:cancel"},
                            "style": "secondary",
                            "flex": 1,
                        },
                    ],
                },
            },
        }

    @staticmethod
    def confirm_delete_event_card(summary: str, event_id: str) -> dict:
        """刪除行程確認卡。"""
        short_id = event_id[:10] + "…" if len(event_id) > 10 else event_id
        return {
            "altText": f"確認刪除行程：{summary}",
            "contents": {
                "type": "bubble",
                "header": {
                    "type": "box", "layout": "vertical", "paddingAll": "10px",
                    "backgroundColor": "#E53935",
                    "contents": [{"type": "text", "text": "🗑️ 刪除行程確認", "color": "#FFFFFF", "weight": "bold"}],
                },
                "body": {
                    "type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px",
                    "contents": [
                        {"type": "text", "text": summary, "weight": "bold", "size": "lg", "wrap": True},
                        {"type": "text", "text": "確定要永久刪除此行程嗎？", "size": "sm", "color": "#666666", "wrap": True},
                        {"type": "text", "text": f"ID: {short_id}", "size": "xxs", "color": "#AAAAAA"},
                    ],
                },
                "footer": {
                    "type": "box", "layout": "horizontal", "spacing": "sm",
                    "contents": [
                        {"type": "button", "action": {"type": "postback", "label": "✅ 確認刪除", "data": "calendar:confirm_delete"}, "style": "primary", "color": "#E53935", "flex": 1},
                        {"type": "button", "action": {"type": "postback", "label": "❌ 取消", "data": "calendar:cancel_delete"}, "style": "secondary", "flex": 1},
                    ],
                },
            },
        }

    @staticmethod
    def confirm_update_event_card(current_summary: str, new_summary: str | None, new_start: str | None, new_end: str | None) -> dict:
        """修改行程確認卡。"""
        changes = []
        if new_summary:
            changes.append(f"新標題：{new_summary}")
        if new_start:
            changes.append(f"新開始：{_fmt_dt(new_start)}")
        if new_end:
            changes.append(f"新結束：{_fmt_dt(new_end)}")
        change_text = "　".join(changes) if changes else "（無變更）"
        return {
            "altText": f"確認修改行程：{current_summary}",
            "contents": {
                "type": "bubble",
                "header": {
                    "type": "box", "layout": "vertical", "paddingAll": "10px",
                    "backgroundColor": "#FB8C00",
                    "contents": [{"type": "text", "text": "✏️ 修改行程確認", "color": "#FFFFFF", "weight": "bold"}],
                },
                "body": {
                    "type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px",
                    "contents": [
                        {"type": "text", "text": current_summary, "weight": "bold", "size": "md", "wrap": True},
                        {"type": "separator"},
                        {"type": "text", "text": change_text, "size": "sm", "color": "#444444", "wrap": True},
                    ],
                },
                "footer": {
                    "type": "box", "layout": "horizontal", "spacing": "sm",
                    "contents": [
                        {"type": "button", "action": {"type": "postback", "label": "✅ 確認修改", "data": "calendar:confirm_update"}, "style": "primary", "color": "#FB8C00", "flex": 1},
                        {"type": "button", "action": {"type": "postback", "label": "❌ 取消", "data": "calendar:cancel_update"}, "style": "secondary", "flex": 1},
                    ],
                },
            },
        }

    @staticmethod
    def confirm_send_email_card(to_email: str, subject: str, body_preview: str) -> dict:
        """寄信確認卡。"""
        preview = body_preview[:60] + "…" if len(body_preview) > 60 else body_preview
        return {
            "altText": f"確認寄信：{subject}",
            "contents": {
                "type": "bubble",
                "header": {
                    "type": "box", "layout": "vertical", "paddingAll": "10px",
                    "backgroundColor": "#1565C0",
                    "contents": [{"type": "text", "text": "✉️ 發送郵件確認", "color": "#FFFFFF", "weight": "bold"}],
                },
                "body": {
                    "type": "box", "layout": "vertical", "spacing": "sm", "paddingAll": "14px",
                    "contents": [
                        {"type": "text", "text": f"收件者：{to_email}", "size": "sm", "color": "#444444", "wrap": True},
                        {"type": "text", "text": f"主旨：{subject}", "weight": "bold", "size": "sm", "wrap": True},
                        {"type": "separator"},
                        {"type": "text", "text": preview, "size": "xs", "color": "#777777", "wrap": True},
                    ],
                },
                "footer": {
                    "type": "box", "layout": "horizontal", "spacing": "sm",
                    "contents": [
                        {"type": "button", "action": {"type": "postback", "label": "✅ 確認發送", "data": "email:confirm_send"}, "style": "primary", "color": "#1565C0", "flex": 1},
                        {"type": "button", "action": {"type": "postback", "label": "❌ 取消", "data": "email:cancel_send"}, "style": "secondary", "flex": 1},
                    ],
                },
            },
        }

    # ------------------------------------------------------------------
    # Auth prompt
    # ------------------------------------------------------------------

    @staticmethod
    def auth_card(liff_url: str) -> dict:
        return {
            "altText": "需要授權 Google 服務",
            "contents": {
                "type": "bubble",
                "header": {
                    "type": "box",
                    "layout": "vertical",
                    "paddingAll": "8px",
                    "backgroundColor": "#FF6B35",
                    "contents": [
                        {"type": "text", "text": "🔐 需要授權", "color": "#FFFFFF", "weight": "bold"}
                    ],
                },
                "body": {
                    "type": "box",
                    "layout": "vertical",
                    "spacing": "sm",
                    "contents": [
                        {"type": "text", "text": "需要授權 Google 服務（行事曆 + Gmail）才能繼續。", "wrap": True, "size": "sm"},
                        {"type": "text", "text": "授權完成後請再說一次需求。", "size": "xs", "color": "#666666", "wrap": True},
                    ],
                },
                "footer": {
                    "type": "box",
                    "layout": "vertical",
                    "contents": [
                        {
                            "type": "button",
                            "action": {"type": "uri", "label": "立即授權 Google", "uri": liff_url},
                            "style": "primary",
                            "color": "#06C755",
                        }
                    ],
                },
            },
        }

    # ------------------------------------------------------------------
    # 訂單卡 — 接龍模式（人 | 品項）
    # ------------------------------------------------------------------

    @staticmethod
    def order_relay_card(session, orders: list) -> dict:
        """
        接龍模式：顯示每人的品項，用 separator 分隔每個人。
        session: OrderSession, orders: list[OrderItem]
        """
        import pytz as _pytz
        _tz = _pytz.timezone("Asia/Taipei")
        cutoff = (
            session.deadline.astimezone(_tz).strftime("%H:%M")
            if session.deadline else "手動"
        )
        total_cups = sum(len(o.items) for o in orders)

        def _col(text, flex, **kw):
            return {"type": "text", "text": text, "flex": flex,
                    "size": "sm", "wrap": True, **kw}

        body_rows = [
            # 欄位標頭
            {
                "type": "box", "layout": "horizontal", "spacing": "md",
                "contents": [
                    _col("人", 2, weight="bold", color="#888888", size="xs"),
                    _col("品項", 5, weight="bold", color="#888888", size="xs"),
                ],
            },
            {"type": "separator", "margin": "sm"},
        ]

        for i, order in enumerate(orders):
            if i > 0:
                body_rows.append({"type": "separator", "margin": "xs", "color": "#EEEEEE"})
            for j, item in enumerate(order.items):
                body_rows.append({
                    "type": "box", "layout": "horizontal", "spacing": "md",
                    "margin": "xs",
                    "contents": [
                        _col(order.display_name if j == 0 else "　", 2,
                             weight="bold" if j == 0 else "regular",
                             color="#222222" if j == 0 else "#FFFFFF"),
                        _col(item or "—", 5, color="#444444"),
                    ],
                })

        unit = order_unit(session)
        icon = "🧋" if unit == "杯" else "🍱"
        return {
            "altText": f"接龍清單：{session.title}（{len(orders)} 人 {total_cups} {unit}）",
            "contents": {
                "type": "bubble", "size": "mega",
                "header": {
                    "type": "box", "layout": "vertical", "paddingAll": "12px",
                    "backgroundColor": "#06C755",
                    "contents": [
                        {"type": "text", "text": f"{icon} {session.title}　接龍清單",
                         "color": "#FFFFFF", "weight": "bold", "size": "md"},
                        {"type": "text", "text": f"截止 {cutoff} · {len(orders)} 人 · {total_cups} {unit}",
                         "color": "#CCFFCC", "size": "xs", "margin": "sm"},
                    ],
                },
                "body": {
                    "type": "box", "layout": "vertical",
                    "paddingAll": "12px", "spacing": "none",
                    "contents": body_rows,
                },
            },
        }

    # ------------------------------------------------------------------
    # 訂單卡 — 訂單模式（品項 | 規格 | 數量）
    # ------------------------------------------------------------------

    @staticmethod
    def order_aggregate_card(
        session,
        orders: list,
        aggregated: list[tuple] | None = None,
    ) -> dict:
        """
        訂單模式：把所有人的品項彙整，相同品項合併計數。
        session: OrderSession, orders: list[OrderItem]

        aggregated: 預先正規化過的列表，由 LLM normalizer 產生。支援三種格式：
            - 5-tuple [(category, size, modifier, qty, item_type), ...]  （含 per-item 單位）
            - 4-tuple [(category, size, modifier, qty), ...]              （舊版,無 item_type）
            - 3-tuple [(category, modifier, qty), ...]                    （更舊版）
            若為 None，退回原 regex 邏輯（用 keyword heuristic 推 item_type）。
            每列數量欄會依 item_type 顯示對應單位（drink→杯 / food→份 / other→session 預設）。
            混合複合店時 header 會顯示「共 X 項（A 份 + B 杯）」。
        """
        import pytz as _pytz
        _tz = _pytz.timezone("Asia/Taipei")
        cutoff = (
            session.deadline.astimezone(_tz).strftime("%H:%M")
            if session.deadline else "手動"
        )

        session_unit = order_unit(session)

        # 彙整:(品項, 尺寸, 規格, item_type) → 數量。
        counter: Counter = Counter()
        if aggregated is not None:
            for row in aggregated:
                if len(row) == 5:
                    cat, size, mod, qty, itype = row
                elif len(row) == 4:
                    cat, size, mod, qty = row
                    itype = guess_item_type(cat)
                elif len(row) == 3:
                    cat, mod, qty = row
                    size = ""
                    itype = guess_item_type(cat)
                else:
                    continue
                if itype not in ("drink", "food", "other"):
                    itype = "other"
                counter[(cat, size, mod, itype)] += qty
        else:
            for order in orders:
                for item in order.items:
                    cat, mod = _parse_item_spec(item)
                    counter[(cat, "", mod, guess_item_type(cat))] += 1

        # 統計每類數量 → 決定 header 文案
        type_totals = {"drink": 0, "food": 0, "other": 0}
        for (_c, _s, _m, itype), cnt in counter.items():
            type_totals[itype] += cnt
        total_items = sum(type_totals.values())

        drink_n = type_totals["drink"]
        food_n  = type_totals["food"]
        if drink_n and food_n:
            header_summary = f"共 {total_items} 項（{food_n} 份 + {drink_n} 杯）"
            alt_summary    = f"共 {total_items} 項({food_n} 份 + {drink_n} 杯)"
        elif drink_n and not food_n:
            unit = "杯" if not type_totals["other"] else session_unit
            header_summary = f"共 {total_items} {unit}"
            alt_summary    = header_summary
        elif food_n and not drink_n:
            unit = "份" if not type_totals["other"] else session_unit
            header_summary = f"共 {total_items} {unit}"
            alt_summary    = header_summary
        else:
            header_summary = f"共 {total_items} {session_unit}"
            alt_summary    = header_summary

        def _col(text, flex, **kw):
            return {"type": "text", "text": str(text), "flex": flex,
                    "size": "sm", "wrap": True, **kw}

        body_rows = [
            # 欄位標頭 — 4 欄:品項/尺寸/規格/數量
            {
                "type": "box", "layout": "horizontal", "spacing": "sm",
                "contents": [
                    _col("品項", 4, weight="bold", color="#888888", size="xs"),
                    _col("尺寸", 2, weight="bold", color="#888888", size="xs"),
                    _col("規格", 3, weight="bold", color="#888888", size="xs"),
                    _col("數量", 2, weight="bold", color="#888888",
                         size="xs", align="end"),
                ],
            },
            {"type": "separator", "margin": "sm"},
        ]

        for (item_name, size_, spec, itype), count in sorted(counter.items()):
            row_unit = _unit_for_type(itype, session_unit)
            body_rows.append({
                "type": "box", "layout": "horizontal", "spacing": "sm",
                "margin": "xs",
                "contents": [
                    _col(item_name or "—", 4, color="#222222"),
                    _col(size_ or "—", 2, color="#666666"),
                    _col(spec or "—", 3, color="#666666"),
                    _col(f"{count} {row_unit}", 2, color="#06C755",
                         weight="bold", align="end"),
                ],
            })

        return {
            "altText": f"訂單彙整：{session.title}（{alt_summary}）",
            "contents": {
                "type": "bubble", "size": "mega",
                "header": {
                    "type": "box", "layout": "vertical", "paddingAll": "12px",
                    "backgroundColor": "#1565C0",
                    "contents": [
                        {"type": "text", "text": f"📋 {session.title}　訂單彙整",
                         "color": "#FFFFFF", "weight": "bold", "size": "md"},
                        {"type": "text", "text": f"截止 {cutoff} · {header_summary}",
                         "color": "#BBDEFB", "size": "xs", "margin": "sm"},
                    ],
                },
                "body": {
                    "type": "box", "layout": "vertical",
                    "paddingAll": "12px", "spacing": "none",
                    "contents": body_rows,
                },
            },
        }

    # 向後相容，保留舊名稱
    @staticmethod
    def order_summary_card(session, orders: list) -> dict:
        return FlexFactory.order_relay_card(session, orders)

    # ------------------------------------------------------------------
    # 通用小卡 (backward compat, 改回傳 dict)
    # ------------------------------------------------------------------

    @staticmethod
    def simple_card(title: str, subtitle: str, btn_label: str, btn_data: str, image_url: str | None = None) -> dict:
        body_contents = [
            {"type": "text", "text": title, "weight": "bold", "size": "xl"},
            {"type": "text", "text": subtitle, "size": "sm", "color": "#666666"},
        ]
        contents: dict = {
            "type": "bubble",
            "body": {"type": "box", "layout": "vertical", "contents": body_contents},
            "footer": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "button",
                        "action": {"type": "postback", "label": btn_label, "data": btn_data},
                        "style": "primary",
                    }
                ],
            },
        }
        if image_url:
            contents["hero"] = {"type": "image", "url": image_url, "size": "full", "aspectMode": "cover"}
        return {"altText": title, "contents": contents}
