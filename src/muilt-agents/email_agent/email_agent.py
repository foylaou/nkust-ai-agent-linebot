import os
import sys
import base64
from email.message import EmailMessage
from google.adk.agents import Agent
from googleapiclient.discovery import build
from dotenv import load_dotenv
from google.adk.tools import ToolContext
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
    """授權提示：存 Flex auth_card 到 state，並回傳文字給 LLM。"""
    liff_url = _liff_url()
    tool_context.state["__flex__"] = FlexFactory.auth_card(liff_url)
    return (
        "需要授權 Google 服務（行事曆 + Gmail）後才能繼續。\n"
        f"請點此完成授權：{liff_url}\n"
        "授權完成後再對我說一次需求即可。"
    )


def _user_id(tool_context: ToolContext) -> str:
    return tool_context.state.get("line_user_id", "")


def _get_gmail_service(line_user_id: str):
    creds = load_credentials(line_user_id, provider="google")
    if not creds:
        return None
    return build("gmail", "v1", credentials=creds)


def send_email(tool_context: ToolContext, to_email: str, subject: str, body_text: str):
    """
    發送電子郵件（需使用者確認）。
    to_email：收件者信箱；subject：信件主旨；body_text：信件內文。
    """
    if _get_gmail_service(_user_id(tool_context)) is None:
        return _need_auth(tool_context)

    tool_context.state["__pending_email_send__"] = {
        "to_email": to_email, "subject": subject, "body_text": body_text,
    }
    tool_context.state["__flex__"] = FlexFactory.confirm_send_email_card(to_email, subject, body_text)
    return f"即將寄信給 {to_email}，主旨：{subject}，請確認。"


def get_unread_emails(tool_context: ToolContext, max_results: int = 5):
    """
    查詢收件匣中的未讀郵件。
    回傳：包含郵件 ID、寄件者與主旨的清單。
    """
    service = _get_gmail_service(_user_id(tool_context))
    if service is None:
        return _need_auth(tool_context)
    try:
        results = service.users().messages().list(
            userId="me", labelIds=["UNREAD"], maxResults=max_results
        ).execute()
        messages = results.get("messages", [])

        if not messages:
            return "目前收件匣沒有未讀郵件。"

        emails = []
        for msg in messages:
            msg_data = service.users().messages().get(
                userId="me", id=msg["id"], format="metadata",
                metadataHeaders=["Subject", "From"]
            ).execute()
            headers = msg_data["payload"]["headers"]
            subject = next((h["value"] for h in headers if h["name"] == "Subject"), "無主旨")
            sender  = next((h["value"] for h in headers if h["name"] == "From"), "未知寄件者")
            emails.append({"id": msg["id"], "subject": subject, "sender": sender})

        # 存 Flex carousel 到 session state
        tool_context.state["__flex__"] = FlexFactory.email_carousel(emails)

        # 回傳文字摘要給 LLM
        lines = [f"找到 {len(emails)} 封未讀郵件："]
        for e in emails:
            lines.append(f"- ID: {e['id']} | 寄件者: {e['sender'][:20]} | 主旨: {e['subject']}")
        return "\n".join(lines)
    except Exception as e:
        return f"查詢未讀郵件失敗：{e}"


def mark_email_as_read(tool_context: ToolContext, msg_id: str):
    """
    將指定的郵件標記為已讀。
    msg_id：郵件 ID（可由 get_unread_emails 獲得）。
    """
    service = _get_gmail_service(_user_id(tool_context))
    if service is None:
        return _need_auth(tool_context)
    try:
        service.users().messages().modify(
            userId="me", id=msg_id, body={"removeLabelIds": ["UNREAD"]}
        ).execute()
        return f"郵件（ID: {msg_id}）已成功標記為已讀！"
    except Exception as e:
        return f"標記已讀失敗：{e}"


email_agent = Agent(
    name="email_agent",
    model=SUB_MODEL,
    description="負責收發電子郵件、檢查未讀信件並管理收件匣狀態",
    instruction=(
        f"你是電子郵件專員（Email Assistant）。\n"
        f"【系統資訊】現在的台灣系統時間是：{current_time_str}。\n"
        "你的職責包含：\n"
        "1. 發送郵件：呼叫 send_email，確保內容禮貌專業。\n"
        "2. 查詢未讀：呼叫 get_unread_emails，結果已以卡片呈現，請用一句話摘要即可。\n"
        "3. 標記已讀：呼叫 mark_email_as_read。\n"
        "\n"
        "【非本職責訊息 — 強制轉派】\n"
        "  使用者下一句若不是郵件相關（例如訂餐、行事曆、網路搜尋、閒聊），\n"
        "  必須呼叫 transfer_to_agent(agent_name='root_agent') 交回給總管再分派，\n"
        "  絕對不要自己嘗試呼叫不存在的工具。\n"
        "  你目前唯一能用的工具：send_email / get_unread_emails / mark_email_as_read / transfer_to_agent。\n"
        "請使用繁體中文回覆。"
    ),
    tools=[
        send_email,
        get_unread_emails,
        mark_email_as_read,
    ],
)
