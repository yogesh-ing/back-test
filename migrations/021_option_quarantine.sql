-- Migration 021: Option position quarantine (ADR-03 §2.3)
-- Purpose: hold positions the venue reports and no structure explains, until a
--          human closes them. The reconciler writes here and never adopts or
--          auto-closes an unknown position.
-- Date: 2026-11-28
-- Impact: additive; one new table, one index. No existing table is touched.

BEGIN;

CREATE TABLE IF NOT EXISTS option_quarantine (
    quarantine_id   VARCHAR(40)  NOT NULL PRIMARY KEY,
    broker          VARCHAR(32)  NOT NULL,
    symbol          VARCHAR(64)  NOT NULL,
    net_quantity    INTEGER      NOT NULL,
    source          VARCHAR(16)  NOT NULL DEFAULT 'timer',
    first_seen_utc  TIMESTAMP WITH TIME ZONE NOT NULL,
    last_seen_utc   TIMESTAMP WITH TIME ZONE NOT NULL,
    state           VARCHAR(16)  NOT NULL DEFAULT 'open',
    resolved_by     VARCHAR(64),
    resolved_at_utc TIMESTAMP WITH TIME ZONE,
    note            TEXT
);

-- The read path is "open items", and the write path looks one up by
-- (broker, symbol, state) so a sweep updates the episode instead of duplicating
-- it on every pass.
CREATE INDEX IF NOT EXISTS ix_option_quarantine_state_symbol
    ON option_quarantine (state, symbol);
CREATE INDEX IF NOT EXISTS ix_option_quarantine_open_episode
    ON option_quarantine (broker, symbol, state);

COMMIT;
