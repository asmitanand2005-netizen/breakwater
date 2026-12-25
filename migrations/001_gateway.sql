CREATE TABLE api_key (
    key_hash   bytea PRIMARY KEY,           -- SHA-256 of the key; the key itself is never stored
    tenant     text NOT NULL,
    label      text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);

CREATE TABLE usage (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id  text NOT NULL,
    tenant      text NOT NULL,
    model       text NOT NULL,
    provider    text,
    tokens_in   bigint NOT NULL,
    tokens_out  bigint NOT NULL,
    estimated   boolean NOT NULL,           -- the provider never told us the token counts
    cost        double precision NOT NULL,  -- dollars at list price
    overhead_ms double precision,           -- null for streams
    status      text NOT NULL,
    stream      boolean NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX usage_tenant_time ON usage (tenant, created_at);
