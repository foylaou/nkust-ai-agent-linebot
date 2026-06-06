# LINE Bot x Google ADK

用 [Google Agent Development Kit (ADK)](https://google.github.io/adk-docs/) 打造的 LINE Bot 範本。
LINE 使用者訊息會被送進 ADK agent,agent 可以呼叫工具(範例:查詢時間),最終把回應送回 LINE。

## 架構

```
LINE App  ──>  LINE Platform  ──>  /callback (FastAPI)
                                        │
                                        ▼
                              ADK Runner + Agent (Gemini)
                                        │
                                        ▼ (tools / sub_agents)
                              get_current_time / 你自己的工具
```

- `agent.py` — 定義 ADK Agent、Runner、InMemorySessionService。每個 LINE user 對應一個 session,有對話記憶。
- `main.py` — FastAPI server。`POST /callback` 接 LINE webhook,驗簽 → 呼叫 `agent.chat()` → 回覆 LINE。
- `.env` — 放 LINE 與 Gemini 的金鑰(請從 `.env.example` 複製)。

## 1. 安裝

`.venv/` 已經建好(Python 3.13)。啟用後安裝套件:

```bash
source .venv/bin/activate
pip install -r requirements.txt
```

## 2. 設定環境變數

```bash
cp .env.example .env
```

需要填:

| 變數 | 取得方式 |
|---|---|
| `LINE_CHANNEL_SECRET` | [LINE Developers Console](https://developers.line.biz/console/) → 你的 Provider → Messaging API channel → **Basic settings** → Channel secret |
| `LINE_CHANNEL_ACCESS_TOKEN` | 同上 channel → **Messaging API** 分頁 → Channel access token (long-lived),按 Issue 產生 |
| `GOOGLE_API_KEY` | [Google AI Studio](https://aistudio.google.com/app/apikey) 產生 |
| `MODEL_NAME` | 選填,預設 `gemini-2.0-flash`。也可填 `gemini-2.5-flash` 等 |

## 3. 啟動本機伺服器

```bash
uvicorn main:app --reload --port 8000
```

打開瀏覽器看 [http://localhost:8000](http://localhost:8000) 應該回 `{"status":"ok"}`。

## 4. 用 ngrok 把 LINE webhook 接到本機

LINE 平台需要 **HTTPS** webhook URL。本機開發用 ngrok 最快:

```bash
# 安裝(macOS)
brew install ngrok

# 註冊後設定 authtoken(只需一次)
ngrok config add-authtoken <YOUR_NGROK_AUTHTOKEN>

# 把 8000 port 暴露出去
ngrok http 8000
```

ngrok 會給你一個 `https://xxxx.ngrok-free.app` 的網址。

## 5. 設定 LINE Channel

到 LINE Developers Console → 你的 channel → **Messaging API** 分頁:

1. **Webhook URL** 填: `https://xxxx.ngrok-free.app/callback`
2. **Use webhook** 開啟
3. 點 **Verify** 應該回 Success
4. **Auto-reply messages** 關掉(否則會跟你的 bot 搶回應)
5. **Greeting messages** 看你要不要關
6. 用手機掃 channel 的 QR code 加好友,傳訊息測試

## 6. 使用者授權 Google 服務(LIFF + OAuth)

`alert_agent` 跟 `email_agent` 需要使用者本人授權自己的 Google Calendar / Gmail。
這裡用 LIFF 包 Google OAuth web flow,使用者點一個連結就能在 LINE 內完成。

### 6.1 GCP 設定

到 [GCP Console → Credentials](https://console.cloud.google.com/apis/credentials):

1. **OAuth client ID** 類型選 **Web application**(不是 Desktop)
2. **Authorized redirect URIs** 加:
   - 本地 ngrok:`https://xxxx.ngrok-free.app/oauth/google/callback`
   - 正式部署:`https://你的網域/oauth/google/callback`
3. 下載 JSON 命名 `credentials.local.json`,放到 `src/secret/`(已被 `.dockerignore` 排除)
4. 啟用 **Calendar API** 跟 **Gmail API**

### 6.2 LINE LIFF 設定

到 LINE Developers Console → 你的 Messaging API channel → **LIFF** 分頁:

1. **Add** 新 LIFF App
2. **Endpoint URL**:`https://你的網域/liff/oauth`
3. **Size**:`Tall` 或 `Full`
4. **Scopes**:勾 `profile` + `openid`(必要,後端要從 ID token 取 user_id)
5. **Bot link feature**:On
6. 取得 **LIFF ID** 填進 `.env` 的 `LIFF_ID`
7. 同 channel 的 **Channel ID** 也填進 `.env` 的 `LINE_CHANNEL_ID`

### 6.3 .env 必填

```
PUBLIC_BASE_URL=https://xxxx.ngrok-free.app
LINE_CHANNEL_ID=1234567890
LIFF_ID=2001234567-AbCdEfGh
GOOGLE_OAUTH_CLIENT_SECRETS=src/secret/credentials.local.json
OAUTH_STATE_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(48))")
```

### 6.4 流程

1. 使用者問 bot:「幫我寄信給 john@example.com」
2. `email_agent` 發現 DB 沒這個 user 的 token,回:
   `「需要授權 Google 服務,請點 https://liff.line.me/{LIFF_ID}」`
3. 使用者點連結 → LIFF 在 LINE 內開啟 → 自動拿 ID token → 跳到 Google 授權頁
4. 同意 → 回到 `/liff/done` → 1.5 秒後 LIFF 自動關閉,回到 LINE 聊天
5. token 已存進 `oauth_tokens` 表,使用者再說一次「幫我寄信」就成功

### 6.5 撤銷授權

在 DB:
```sql
DELETE FROM oauth_tokens WHERE line_user_id = 'Uxxxxx';
```
或寫個 `/oauth/revoke` endpoint(目前未實作)。

## 7. 加更多工具 / 改 prompt

打開 `agent.py`:

- 改 `SYSTEM_INSTRUCTION` 調整 bot 個性與規則
- 在 `tools=[...]` 加入更多 Python 函式(ADK 會自動把 docstring 變成 tool schema)
- 想做多代理,把 `Agent(...)` 加上 `sub_agents=[...]`,參考 nkust-ai-agent 的 `root_agent` 寫法

例如加一個查匯率的工具:

```python
def get_exchange_rate(base: str, target: str) -> dict:
    """查詢即時匯率。

    Args:
        base: 來源幣別代碼,例如 'USD'
        target: 目標幣別代碼,例如 'TWD'
    """
    # ... 呼叫某個匯率 API ...
    return {"rate": 31.5}

root_agent = Agent(
    name="line_assistant",
    model=MODEL_NAME,
    instruction=SYSTEM_INSTRUCTION,
    tools=[get_current_time, get_exchange_rate],
)
```

## Docker 部署

提供兩份 compose,差別在 **PG 是否暴露**、**app port 綁哪**、**worker 數**。

### 本地測試 — `docker-compose.yml`

```bash
cp .env.example .env   # 填好 LINE_*、GOOGLE_API_KEY
docker compose up --build
```

- App: `http://localhost:8000`
- Postgres: `localhost:5432`(可用 DBeaver / `psql -h localhost -U postgres -d adk_memory` 連入觀察 memory 表)
- Memory backend 由 compose 強制覆蓋為 `postgres`,連到容器內的 `db` 服務
- pgvector + pg_trgm extension 由 `db/init.sql` 在首次啟動時自動建立

要看 LINE webhook,本機端再開一個 ngrok:`ngrok http 8000`。

### 生產 — `docker-compose.prod.yml`

```bash
docker compose -f docker-compose.prod.yml up -d --build
```

差異:

| 項目 | local | prod |
|---|---|---|
| `db.ports` | `5432:5432` 暴露 | **無 ports**(僅 `expose: 5432`,只在 docker network 內可達) |
| `app.ports` | `8000:8000` (所有介面) | `127.0.0.1:8000:8000`(只給 host 上的反向代理) |
| `restart` | `unless-stopped` | `always` |
| uvicorn workers | 1 | 2(可改 compose `command`) |
| `POSTGRES_PASSWORD` | 預設 `secret` | **必填**,沒給會直接拒絕啟動 |

LINE 平台只接 HTTPS,prod 前面務必加反向代理 + TLS。Nginx 範例:

```nginx
server {
    listen 443 ssl http2;
    server_name bot.example.com;
    # ssl_certificate / ssl_certificate_key ...

    location /callback {
        proxy_pass http://127.0.0.1:8000/callback;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 60s;
    }
}
```

### 進到 prod DB(因為 port 沒暴露)

```bash
# 從 host 用 docker exec 進去
docker compose -f docker-compose.prod.yml exec db \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"

# 或臨時暴露 port,只給自己 ssh tunnel
ssh -L 5432:localhost:5432 prod-host
# 然後 host 上用 docker run 的 client 連 db service
```

### 升級程式碼

```bash
git pull
docker compose -f docker-compose.prod.yml build --no-cache app
docker compose -f docker-compose.prod.yml up -d
```

DB volume `pgdata-prod` 不會動到,memory 會保留。

## 注意事項

- `InMemorySessionService` 是「記憶在記憶體裡」,server 重啟對話就消失。要持久化請換 `DatabaseSessionService` 或 `VertexAiSessionService`。
- LINE reply token 只能用一次、有效約 30 秒。若 ADK 回應太慢,改用 `push_message` 主動推送(需要 user_id)。
- 想部署到雲端建議 Cloud Run 或 Vertex AI Agent Engine。

## 檔案一覽

```
line-adk/
├── agent.py            # ADK Agent + Runner 包裝
├── main.py             # FastAPI + LINE webhook
├── requirements.txt
├── .env.example
├── .gitignore
└── README.md
```
