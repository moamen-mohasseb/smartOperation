-- Manual bidirectional links between mills_profile.terminal_id and mch_merchants.id.
-- Non-destructive: safe to apply on existing production databases.
CREATE TABLE IF NOT EXISTS mill_merchant_links(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    terminal_id TEXT NOT NULL,
    merchant_id INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(terminal_id, merchant_id)
);
CREATE INDEX IF NOT EXISTS ix_mml_terminal ON mill_merchant_links(terminal_id);
CREATE INDEX IF NOT EXISTS ix_mml_merchant ON mill_merchant_links(merchant_id);
