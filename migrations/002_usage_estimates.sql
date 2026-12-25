ALTER TABLE usage
    ALTER COLUMN tokens_in TYPE bigint,
    ALTER COLUMN tokens_out TYPE bigint,
    ADD COLUMN estimated boolean NOT NULL DEFAULT false;  -- the provider never told us the token counts
