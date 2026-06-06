# syntax=docker/dockerfile:1.7

FROM python:3.12-slim AS base

# 系統相依:psycopg2-binary 不需要編譯依賴,但留 build-essential 給其他套件保險
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# tzdata 讓 pytz / zoneinfo 可用,curl 給 healthcheck
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先複製 requirements 利用 layer cache
COPY requirements.txt ./
RUN pip install -r requirements.txt

# 複製程式碼
COPY agent.py main.py ./
COPY src ./src
COPY templates ./templates
COPY public ./public

EXPOSE 8000

# Production 用 uvicorn 直接啟,worker 數可在 compose 透過 command 覆蓋
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
