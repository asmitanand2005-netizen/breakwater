CREATE TABLE tool_policy (
    tenant      text NOT NULL,
    server      text NOT NULL,
    tool        text NOT NULL,
    scope       text NOT NULL,
    tool_hash   bytea NOT NULL,             -- the definition that was approved, see mcp/registry.py
    version     integer NOT NULL DEFAULT 1,
    approved_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant, server, tool)
);

CREATE TABLE audit_head (
    chain_id  text PRIMARY KEY,             -- one chain per tenant
    sequence  bigint NOT NULL,
    head_hash bytea NOT NULL
);

CREATE TABLE audit_log (
    chain_id      text NOT NULL,
    sequence      bigint NOT NULL,
    event         text NOT NULL,            -- the exact text that was hashed
    previous_hash bytea NOT NULL,
    row_hash      bytea NOT NULL,
    PRIMARY KEY (chain_id, sequence)
);

CREATE TABLE audit_anchor (
    chain_id     text NOT NULL,
    sequence     bigint NOT NULL,
    head_hash    bytea NOT NULL,
    signature    text NOT NULL,
    published_at text NOT NULL,             -- repository and commit
    PRIMARY KEY (chain_id, sequence)
);
