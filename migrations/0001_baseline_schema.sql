-- Baseline non-destructive schema migration for SMART core auth & settings tables.
-- Safe to run on existing smart.db databases (IF NOT EXISTS only).

CREATE TABLE IF NOT EXISTS app_users(
    username TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_permissions(
    username TEXT PRIMARY KEY,
    perms TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS cash_period_base(
    id INTEGER PRIMARY KEY CHECK(id=1),
    start_date TEXT NOT NULL,
    opening REAL NOT NULL,
    first_month_id INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS reserve_settings(
    id INTEGER PRIMARY KEY CHECK(id=1),
    opening_cents INTEGER NOT NULL DEFAULT 0,
    opening_date TEXT NOT NULL
);
