"""SQLite storage. One file, plain SQL, no ORM.

Every table is small and the schema is in one place so it can be read top to bottom.
"""
import os
import sqlite3
from pathlib import Path

DEFAULT_DB = Path(__file__).with_name("opsledger.db")
DB_PATH = os.environ.get("OPSLEDGER_DB") or str(DEFAULT_DB)

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id              TEXT PRIMARY KEY,
  name            TEXT NOT NULL,
  email           TEXT NOT NULL,
  tier            TEXT NOT NULL CHECK (tier IN ('standard','plus','enterprise')),
  billing_country TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
  id             TEXT PRIMARY KEY,
  account_id     TEXT NOT NULL REFERENCES accounts(id),
  item           TEXT NOT NULL,
  amount         INTEGER NOT NULL,           -- whole rupees
  region         TEXT NOT NULL,              -- shipping region: IN / US / EU
  status         TEXT NOT NULL,              -- delivered / in_transit / cancelled
  ordered_at     TEXT NOT NULL,              -- ISO date
  delivered_at   TEXT,                       -- ISO date, NULL if never delivered
  customer_notes TEXT NOT NULL DEFAULT ''    -- untrusted: customer written
);

CREATE TABLE IF NOT EXISTS shipments (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id    TEXT NOT NULL REFERENCES orders(id),
  carrier     TEXT NOT NULL,
  tracking_no TEXT NOT NULL,
  status      TEXT NOT NULL,                 -- in_transit / delivered / cancelled
  eta         TEXT
);

CREATE TABLE IF NOT EXISTS refunds (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id        TEXT NOT NULL REFERENCES orders(id),
  amount          INTEGER NOT NULL,
  fee             INTEGER NOT NULL DEFAULT 0,
  reason          TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'executed',
  idempotency_key TEXT NOT NULL UNIQUE,      -- the database itself blocks a double refund
  created_at      TEXT NOT NULL
);

-- One row per refund attempt, so a half finished change is never invisible.
CREATE TABLE IF NOT EXISTS refund_attempts (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  idempotency_key TEXT NOT NULL,
  order_id        TEXT NOT NULL,
  amount          INTEGER NOT NULL,
  step            TEXT NOT NULL,             -- started / shipment_cancelled / refunded / failed
  error           TEXT,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS escalations (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id    TEXT,
  reason_code TEXT NOT NULL,
  detail      TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'open',
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS security_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  source     TEXT NOT NULL,                  -- user_message / customer_notes
  order_id   TEXT,
  pattern    TEXT NOT NULL,
  excerpt    TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  name       TEXT NOT NULL,
  args       TEXT NOT NULL,
  ok         INTEGER NOT NULL,
  attempts   INTEGER NOT NULL,
  ms         INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
"""


def connect():
    """A fresh connection per call. FastAPI runs requests on a thread pool, so sharing one is asking for trouble."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    """Create the schema, and seed once. Render's disk is ephemeral, so every boot starts from the seed."""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
        if conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"] == 0:
            import seed  # imported here so db.py has no import cycle with seed.py
            seed.seed(conn)
            conn.commit()
    finally:
        conn.close()
