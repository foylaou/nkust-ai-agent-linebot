import os
import sys
from google.adk.agents import Agent
from google.adk.tools import ToolContext
from googleapiclient.discovery import build
from dotenv import load_dotenv
from datetime import datetime
import pytz

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
from oauth_store import load_credentials
from Flex_Factory import FlexFactory

tz = pytz.timezone('Asia/Taipei')
now = datetime.now(tz)
current_time_str = now.strftime("%Y-%m-%d %A %H:%M:%S")

load_dotenv()

# ==========================================
# 模型設定
# ==========================================
from model_factory import get_root_model, get_sub_model

ROOT_MODEL = get_root_model()
SUB_MODEL = get_sub_model()



def _liff_url() -> str:
    liff_id = os.environ.get("LIFF_ID", "")
    return f"https://liff.line.me/{liff_id}" if liff_id else "(請管理員設定 LIFF_ID)"


def _need_auth(tool_context: ToolContext) -> str:
    liff_url = _liff_url()
    tool_context.state["__flex__"] = FlexFactory.auth_card(liff_url)
    return (
        "需要授權 Google 服務（行事曆 + Gmail）後才能繼續。\n"
        f"請點此完成授權：{liff_url}\n"
        "授權完成後再對我說一次需求即可。"
    )


def _get_calendar_service(line_user_id: str):
    creds = load_credentials(line_user_id, provider="google")
    if not creds:
        return None
    return build("calendar", "v3", credentials=creds)


def _user_id(tool_context: ToolContext) -> str:
    return tool_context.state.get("line_user_id", "")


def _fmt_dt(iso_str: str) -> str:
    try:
        from datetime import datetime as _dt
        d = _dt.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return d.strftime("%m/%d %H:%M")
    except Exception:
        return str(iso_str)[:16]


# ── 多日曆支援 ────────────────────────────────────────────────────────────────

class _ScopeError(Exception):
    """授權的 OAuth scope 不足以呼叫 calendarList(),需要重新授權。"""


def _list_calendars_raw(line_user_id: str) -> list[dict] | None:
    """回 [{id, summary, accessRole, primary}, ...]。

    未授權 → None;scope 不足 → raise _ScopeError;其他例外 → None。
    """
    service = _get_calendar_service(line_user_id)
    if service is None:
        return None
    try:
        result = service.calendarList().list().execute()
    except Exception as e:
        msg = str(e).lower()
        if "insufficientpermissions" in msg or "insufficient" in msg or "403" in msg:
            raise _ScopeError(str(e)) from e
        return None
    out: list[dict] = []
    for item in result.get("items", []):
        out.append({
            "id": item["id"],
            "summary": item.get("summaryOverride") or item.get("summary") or item["id"],
            "accessRole": item.get("accessRole", "reader"),
            "primary": bool(item.get("primary")),
        })
    return out


def _is_writable(access_role: str) -> bool:
    return access_role in ("owner", "writer")


_PRIMARY_ALIASES = {"", "primary", "主要", "主要日曆", "我的", "預設", "預設日曆"}
_ALL_ALIASES = {"all", "全部", "所有", "所有日曆", "全部日曆", "每個日曆"}


def _resolve_calendar(
    line_user_id: str, name: str | None,
) -> tuple[str | None, list[dict] | None]:
    """把使用者說的日曆名稱解析成 calendarId。

    回傳 (resolved, calendars):
      resolved = "primary"  → 主要日曆
      resolved = "all"      → 跨所有日曆
      resolved = "<id>"     → 該 calendarId
      resolved = None       → 找不到（cals 仍會回，供錯誤訊息列舉）
      calendars = None      → service 取不到（未授權 / 失敗）
    """
    try:
        cals = _list_calendars_raw(line_user_id)
    except _ScopeError:
        # 讓上層用「主要日曆」走舊路徑,不要因為 list 失敗而整個 tool 掛掉
        return "primary", []
    if cals is None:
        return None, None

    key = (name or "").strip().lower()
    if key in _PRIMARY_ALIASES:
        for c in cals:
            if c["primary"]:
                return c["id"], cals
        return "primary", cals
    if key in _ALL_ALIASES:
        return "all", cals

    # exact summary match (case-insensitive)
    for c in cals:
        if (c["summary"] or "").lower() == key:
            return c["id"], cals
    # substring fallback
    for c in cals:
        if key and key in (c["summary"] or "").lower():
            return c["id"], cals
    return None, cals


def _summary_of(cal_id: str, cals: list[dict]) -> str:
    if cal_id == "primary":
        for c in cals:
            if c["primary"]:
                return c["summary"]
    for c in cals:
        if c["id"] == cal_id:
            return c["summary"]
    return cal_id


def _find_event_across(
    service, event_id: str, cals: list[dict],
) -> tuple[dict | None, dict | None]:
    """跨日曆找 event。回 (event, calendar_dict) 或 (None, None)。"""
    for c in cals:
        try:
            ev = service.events().get(calendarId=c["id"], eventId=event_id).execute()
            return ev, c
        except Exception:
            continue
    return None, None


# ── Tools ─────────────────────────────────────────────────────────────────────

def list_calendars(tool_context: ToolContext):
    """
    列出使用者的所有 Google 行事曆（含主要 / 副日曆 / 訂閱日曆）。
    使用者問「我有哪些日曆」「列出日曆」時呼叫。
    """
    line_user_id = _user_id(tool_context)
    try:
        cals = _list_calendars_raw(line_user_id)
    except _ScopeError:
        return (
            "目前 Google 授權的權限不足以列出您的日曆清單（只能讀寫主要日曆的行程）。\n"
            f"請點此重新授權以解鎖多日曆功能：{_liff_url()}"
        )
    if cals is None:
        return _need_auth(tool_context)
    if not cals:
        return "您目前沒有任何日曆。"
    lines = ["您的日曆清單："]
    for c in cals:
        role = c["accessRole"]
        mark = " ← 主要" if c["primary"] else ""
        readonly = "" if _is_writable(role) else "（唯讀）"
        lines.append(f"・{c['summary']} {readonly}{mark}")
    return "\n".join(lines)


def create_calendar_event(
    tool_context: ToolContext,
    summary: str,
    start_time: str,
    end_time: str,
    calendar: str = "",
):
    """
    在 Google Calendar 建立會議行程（需使用者確認）。
    summary：會議標題；start_time / end_time：ISO 8601 格式，例如 2026-05-05T10:00:00。
    calendar：選填，要建立在哪本日曆（如「工作」「家庭」），不填 = 主要日曆。
    """
    line_user_id = _user_id(tool_context)
    if _get_calendar_service(line_user_id) is None:
        return _need_auth(tool_context)

    cal_id, cals = _resolve_calendar(line_user_id, calendar)
    if cals is None:
        return _need_auth(tool_context)
    if cal_id is None:
        names = "、".join(c["summary"] for c in cals)
        return f"找不到名為「{calendar}」的日曆。可用：{names}"
    if cal_id == "all":
        return "新增行程必須指定單一日曆，不能用「全部」。"

    target = next((c for c in cals if c["id"] == cal_id or (cal_id == "primary" and c["primary"])), None)
    if target and not _is_writable(target["accessRole"]):
        return f"日曆「{target['summary']}」是唯讀的，無法新增行程。"

    cal_name = _summary_of(cal_id, cals)
    tool_context.state["__pending_calendar_create__"] = {
        "summary": summary,
        "start_time": start_time,
        "end_time": end_time,
        "calendar_id": cal_id,
        "calendar_name": cal_name,
    }
    tool_context.state["__flex__"] = FlexFactory.confirm_event_card(summary, start_time, end_time)
    return (
        f"即將在「{cal_name}」新增行程「{summary}」"
        f"（{_fmt_dt(start_time)} ～ {_fmt_dt(end_time)}），請確認。"
    )


def get_calendar_events(
    tool_context: ToolContext,
    time_min: str,
    time_max: str,
    max_results: int = 10,
    calendar: str = "",
):
    """
    查詢 Google Calendar 在指定時間範圍內的行程。
    time_min / time_max：ISO 8601 格式，必須包含時區，例如 2026-05-05T00:00:00+08:00。
    calendar：選填，要查哪本日曆。
      - 不填 / 「主要」  → 只查主要日曆
      - 「all」/「全部」 → 跨所有日曆合併
      - 其他名稱（如「工作」「家庭」）→ 該日曆
    回傳包含日曆名稱、event_id、標題與時間的字串清單。
    """
    line_user_id = _user_id(tool_context)
    service = _get_calendar_service(line_user_id)
    if service is None:
        return _need_auth(tool_context)

    cal_id, cals = _resolve_calendar(line_user_id, calendar)
    if cals is None:
        return _need_auth(tool_context)
    if cal_id is None:
        names = "、".join(c["summary"] for c in cals)
        return f"找不到名為「{calendar}」的日曆。可用：{names}"

    if cal_id == "all":
        target_cals = cals
    elif cal_id == "primary":
        target_cals = [c for c in cals if c["primary"]] or cals[:1]
    else:
        target_cals = [c for c in cals if c["id"] == cal_id]

    try:
        all_events: list[dict] = []
        for c in target_cals:
            result = service.events().list(
                calendarId=c["id"],
                timeMin=time_min,
                timeMax=time_max,
                maxResults=max_results,
                singleEvents=True,
                orderBy="startTime",
            ).execute()
            for e in result.get("items", []):
                e["_calendar_name"] = c["summary"]
                e["_calendar_id"] = c["id"]
                all_events.append(e)

        if not all_events:
            scope = "（全部日曆）" if cal_id == "all" else f"（{_summary_of(cal_id, cals)}）"
            return f"此時段內沒有找到任何行程 {scope}。"

        all_events.sort(
            key=lambda e: e["start"].get("dateTime") or e["start"].get("date") or ""
        )
        tool_context.state["__flex__"] = FlexFactory.calendar_carousel(all_events)

        lines = [f"找到 {len(all_events)} 筆行程："]
        for e in all_events:
            start = e["start"].get("dateTime", e["start"].get("date"))
            cal_name = e.get("_calendar_name", "")
            lines.append(
                f"- [{cal_name}] {e.get('summary','無標題')} | "
                f"{_fmt_dt(start)} | ID: {e['id']}"
            )
        return "\n".join(lines)
    except Exception as e:
        return f"查詢行事曆失敗：{e}"


def update_calendar_event(
    tool_context: ToolContext,
    event_id: str,
    new_summary: str = None,
    new_start_time: str = None,
    new_end_time: str = None,
    calendar: str = "",
):
    """
    修改現有的 Google Calendar 行程（需使用者確認）。
    event_id：行程 ID（可由 get_calendar_events 獲得）。
    new_summary、new_start_time、new_end_time 皆為選填。時間需 ISO 8601 格式。
    calendar：選填。若 get_calendar_events 是跨日曆查的、event_id 不在主要日曆裡，
              請帶該行程的日曆名稱；不確定可不填，系統會跨日曆找。
    """
    line_user_id = _user_id(tool_context)
    service = _get_calendar_service(line_user_id)
    if service is None:
        return _need_auth(tool_context)

    cal_id, cals = _resolve_calendar(line_user_id, calendar)
    if cals is None:
        return _need_auth(tool_context)

    event: dict | None = None
    target: dict | None = None

    if cal_id in (None, "all"):
        event, target = _find_event_across(service, event_id, cals)
        if event is None:
            return f"找不到 event_id={event_id}，請重新查詢。"
    else:
        target = next(
            (c for c in cals if c["id"] == cal_id or (cal_id == "primary" and c["primary"])),
            None,
        )
        lookup_id = target["id"] if target else "primary"
        try:
            event = service.events().get(calendarId=lookup_id, eventId=event_id).execute()
        except Exception as e:
            return f"取得行程失敗：{e}"

    if target and not _is_writable(target["accessRole"]):
        return f"日曆「{target['summary']}」是唯讀，無法修改行程。"

    current_summary = event.get("summary", "無標題")
    cal_name = target["summary"] if target else "主要"
    real_cal_id = target["id"] if target else "primary"

    tool_context.state["__pending_calendar_update__"] = {
        "event_id": event_id,
        "new_summary": new_summary,
        "new_start_time": new_start_time,
        "new_end_time": new_end_time,
        "current_summary": current_summary,
        "calendar_id": real_cal_id,
        "calendar_name": cal_name,
    }
    tool_context.state["__flex__"] = FlexFactory.confirm_update_event_card(
        current_summary, new_summary, new_start_time, new_end_time
    )
    return f"即將修改「{cal_name}」中的行程「{current_summary}」，請確認修改內容。"


def delete_calendar_event(
    tool_context: ToolContext,
    event_id: str,
    calendar: str = "",
):
    """
    刪除指定的 Google Calendar 行程（需使用者確認）。
    event_id：行程 ID（可由 get_calendar_events 獲得）。
    calendar：選填。同 update_calendar_event 的說明。
    """
    line_user_id = _user_id(tool_context)
    service = _get_calendar_service(line_user_id)
    if service is None:
        return _need_auth(tool_context)

    cal_id, cals = _resolve_calendar(line_user_id, calendar)
    if cals is None:
        return _need_auth(tool_context)

    event: dict | None = None
    target: dict | None = None

    if cal_id in (None, "all"):
        event, target = _find_event_across(service, event_id, cals)
        if event is None:
            return f"找不到 event_id={event_id}，請重新查詢。"
    else:
        target = next(
            (c for c in cals if c["id"] == cal_id or (cal_id == "primary" and c["primary"])),
            None,
        )
        lookup_id = target["id"] if target else "primary"
        try:
            event = service.events().get(calendarId=lookup_id, eventId=event_id).execute()
        except Exception as e:
            return f"取得行程失敗：{e}"

    if target and not _is_writable(target["accessRole"]):
        return f"日曆「{target['summary']}」是唯讀，無法刪除行程。"

    current_summary = event.get("summary", "無標題")
    cal_name = target["summary"] if target else "主要"
    real_cal_id = target["id"] if target else "primary"

    tool_context.state["__pending_calendar_delete__"] = {
        "event_id": event_id,
        "summary": current_summary,
        "calendar_id": real_cal_id,
        "calendar_name": cal_name,
    }
    tool_context.state["__flex__"] = FlexFactory.confirm_delete_event_card(current_summary, event_id)
    return f"即將從「{cal_name}」刪除行程「{current_summary}」，請確認。"


alert_agent = Agent(
    name="alert_agent",
    model=SUB_MODEL,
    description="負責建立、查詢、修改、刪除 Google Calendar 行事曆活動",
    instruction=(
        f"你是行事曆專員（Calendar）。\n"
        f"【系統資訊】現在的台灣系統時間是：{current_time_str}。\n"
        "【時間推算規則 — 嚴格】\n"
        "  使用者提到相對時間時，必須根據上述系統時間自行算出 ISO 8601 區間，"
        "  絕對不要反問「請指定開始日期和結束日期」「請指定時段」「今天幾號」這類問題。\n"
        "  時區一律使用 +08:00（Asia/Taipei）。\n"
        "  常見相對時間對應方式：\n"
        "    今天 / 今日       → 今天 00:00:00 ~ 23:59:59\n"
        "    明天 / 明日       → 明天 00:00:00 ~ 23:59:59\n"
        "    昨天              → 昨天 00:00:00 ~ 23:59:59\n"
        "    本週 / 這週 / 這禮拜 → 本週週一 00:00:00 ~ 本週週日 23:59:59\n"
        "    下週 / 下個禮拜    → 下一週週一 00:00:00 ~ 該週週日 23:59:59\n"
        "    上週 / 上個禮拜    → 上一週週一 ~ 週日\n"
        "    本月 / 這個月      → 該月 1 號 00:00:00 ~ 月底 23:59:59\n"
        "    下個月             → 下個月 1 號 ~ 月底\n"
        "    最近 / 接下來       → 從現在起未來 7 天\n"
        "    某禮拜 N（如禮拜三）→ 推算到最近一次未過的該禮拜 N 全天\n"
        "  使用者沒有給任何時間範圍但要求「查詢行程」時，預設查未來 7 天（從現在到 7 天後 23:59:59）。\n"
        "  使用者只給日期沒給時段時，預設該日全天（00:00:00 ~ 23:59:59）。\n"
        "\n"
        "【多日曆規則】\n"
        "  使用者通常會用名稱稱呼日曆（如「工作」「家庭」「私人」「公司」），不會講 calendarId。\n"
        "  各 tool 的 calendar 參數規則：\n"
        "    - 使用者明確說「我的工作日曆」「家庭那本」→ calendar=「工作」/「家庭」\n"
        "    - 使用者說「所有日曆」「全部日曆」「每個日曆」→ calendar='all'（僅查詢可用）\n"
        "    - 使用者只說「我這週行程」「明天要幹嘛」沒指定 → 不填 calendar（= 主要日曆）\n"
        "    - 使用者問「我有哪些日曆」「列出日曆」→ 呼叫 list_calendars\n"
        "  修改 / 刪除已存在的行程：若該行程是從非主要日曆查到的，"
        "  請把 get_calendar_events 結果中 [xxx] 的日曆名稱當作 calendar 參數傳給 update / delete。\n"
        "  新增行程不能用 'all'，必須指定單一日曆。\n"
        "\n"
        "你的職責包含：\n"
        "1. 列出日曆：呼叫 list_calendars\n"
        "2. 新增行程：呼叫 create_calendar_event（可選 calendar 參數），系統會顯示確認卡\n"
        "3. 查詢行程：呼叫 get_calendar_events（可選 calendar 參數），結果已以卡片呈現，請用一句話摘要即可\n"
        "4. 修改行程：呼叫 update_calendar_event（可選 calendar 參數），系統會顯示確認卡\n"
        "5. 刪除行程：呼叫 delete_calendar_event（可選 calendar 參數），系統會顯示確認卡\n"
        "\n"
        "【非本職責訊息 — 強制轉派】\n"
        "  使用者下一句若不是行事曆相關（例如訂餐「開始訂單/我要XX」、收發郵件、網路搜尋、閒聊），\n"
        "  必須呼叫 transfer_to_agent(agent_name='root_agent') 交回給總管再分派，\n"
        "  絕對不要自己嘗試呼叫不存在的工具（例如 order_agent、send_email 等都不是你的工具）。\n"
        "  你目前唯一能用的工具只有：list_calendars / create_calendar_event / get_calendar_events /\n"
        "  update_calendar_event / delete_calendar_event / transfer_to_agent。\n"
        "請使用繁體中文回覆。"
    ),
    tools=[
        list_calendars,
        create_calendar_event,
        get_calendar_events,
        update_calendar_event,
        delete_calendar_event,
    ],
)
