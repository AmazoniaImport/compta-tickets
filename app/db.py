import sqlite3
from contextlib import contextmanager
from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 993,
    username TEXT NOT NULL,
    password_enc TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT 'INBOX',
    since_date TEXT,
    uidvalidity INTEGER,
    last_uid INTEGER NOT NULL DEFAULT 0,
    last_sync TEXT,
    last_error TEXT,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY,
    account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    message_id TEXT,
    email_subject TEXT,
    email_from TEXT,
    email_to TEXT,
    date TEXT,
    vendor TEXT,
    amount_ttc REAL,
    amount_ht REAL,
    vat REAL,
    vat_rate REAL,
    currency TEXT DEFAULT 'EUR',
    category TEXT,
    invoice_number TEXT,
    payment_method TEXT,
    notes TEXT,
    attachment TEXT,
    extraction TEXT,
    status TEXT NOT NULL DEFAULT 'a_valider',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_expense_msg ON expenses(account_id, message_id, attachment);
"""


def connect():
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init():
    with get() as c:
        c.executescript(SCHEMA)
