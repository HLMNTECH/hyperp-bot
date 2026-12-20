CREATE TABLE IF NOT EXISTS control (
 account text PRIMARY KEY, paused boolean DEFAULT true NOT NULL,
 cursor_ms bigint DEFAULT 0 NOT NULL, tg_offset bigint DEFAULT 0 NOT NULL
);
CREATE TABLE IF NOT EXISTS intents (
 id uuid PRIMARY KEY, account text NOT NULL REFERENCES control,
 owner_id bigint NOT NULL, source text NOT NULL, plan jsonb NOT NULL,
 expires timestamptz NOT NULL, state text NOT NULL DEFAULT 'preview',
 result jsonb, created timestamptz DEFAULT now(), UNIQUE(account,source)
);
CREATE TABLE IF NOT EXISTS journal (
 seq bigserial PRIMARY KEY, account text NOT NULL REFERENCES control,
 kind text NOT NULL, ref text, data jsonb NOT NULL, created timestamptz DEFAULT now(),
 UNIQUE(account,kind,ref)
);
CREATE INDEX IF NOT EXISTS history ON journal(account,kind,seq DESC);
CREATE OR REPLACE VIEW trades AS SELECT account,seq,data,created,
 (data->>'closedPnl')::numeric AS realized, (data->>'fee')::numeric AS fee
 FROM journal WHERE kind='fill';
