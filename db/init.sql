-- 由 pgvector/pgvector 鏡像首次啟動時自動執行
-- (放在 /docker-entrypoint-initdb.d/ 內)
--
-- UnifiedMemoryService 的 Postgres backend 需要:
--   - vector   (pgvector,語意檢索)
--   - pg_trgm  (中英文模糊比對 fallback)

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- ----------------------------------------------------------------------------
-- oauth_tokens
-- 每個 LINE 使用者授權後,Google 給的 token 就存在這裡,用 line_user_id 隔離。
-- token_json 是 google.oauth2.credentials.Credentials.to_json() 的結果,
-- 內含 access_token / refresh_token / token_uri / client_id / scopes 等。
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS oauth_tokens (
    line_user_id TEXT        NOT NULL,
    provider     TEXT        NOT NULL,             -- 第一版只用 'google'
    scopes       TEXT[]      NOT NULL,
    token_json   JSONB       NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (line_user_id, provider)
);

CREATE INDEX IF NOT EXISTS idx_oauth_tokens_user
    ON oauth_tokens (line_user_id);
