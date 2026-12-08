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
    event_name TEXT,
    event_date TEXT,
    quantity INTEGER,
    seats TEXT,
    resale_price REAL,
    resale_fees REAL,
    resale_platform TEXT,
    sold_at TEXT,
    notes TEXT,
    attachment TEXT,
    extraction TEXT,
    status TEXT NOT NULL DEFAULT 'a_valider',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS deleted_messages (
    account_id INTEGER,
    message_id TEXT,
    deleted_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (account_id, message_id)
);

CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER,
    message_id TEXT,
    platform TEXT,
    order_no TEXT,
    event_name TEXT,
    event_date TEXT,
    venue TEXT,
    quantity INTEGER,
    seats TEXT,
    price_each REAL,
    total REAL,
    currency TEXT,
    total_orig REAL,
    sold_at TEXT,
    email_subject TEXT,
    expense_id INTEGER,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(account_id, message_id)
);
CREATE TABLE IF NOT EXISTS alerts_sent (
    key TEXT PRIMARY KEY,
    sent_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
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


MIGRATIONS = [
    "ALTER TABLE expenses ADD COLUMN event_name TEXT",
    "ALTER TABLE expenses ADD COLUMN event_date TEXT",
    "ALTER TABLE expenses ADD COLUMN quantity INTEGER",
    "ALTER TABLE expenses ADD COLUMN resale_price REAL",
    "ALTER TABLE expenses ADD COLUMN resale_fees REAL",
    "ALTER TABLE expenses ADD COLUMN resale_platform TEXT",
    "ALTER TABLE expenses ADD COLUMN sold_at TEXT",
    "ALTER TABLE expenses ADD COLUMN seats TEXT",
    "ALTER TABLE expenses ADD COLUMN amount_orig REAL",
    "ALTER TABLE expenses ADD COLUMN fx_rate REAL",
    "ALTER TABLE expenses ADD COLUMN tickets_ready TEXT",
]


def init():
    with get() as c:
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(expenses)")}
        for m in MIGRATIONS:
            if m.split("COLUMN ")[1].split()[0] not in cols:
                c.execute(m)
        # Les anciennes lignes « ignorées » sont effacées (le message reste noté pour ne pas être réimporté)
        ids = [r[0] for r in c.execute("SELECT id FROM expenses WHERE status='ignore'")]
    if ids:
        delete_expenses(ids)


def delete_expenses(ids) -> int:
    """Efface des dépenses. L'e-mail d'origine est mémorisé pour que la relève ne le réimporte pas.
    La pièce jointe est supprimée si plus aucune autre dépense ne l'utilise. Les e-mails ne sont jamais touchés."""
    import os
    ids = [int(i) for i in ids]
    if not ids:
        return 0
    q = ",".join("?" * len(ids))
    with get() as c:
        rows = c.execute(f"SELECT id, account_id, message_id, attachment FROM expenses WHERE id IN ({q})", ids).fetchall()
        for r in rows:
            if r["account_id"] is not None and r["message_id"]:
                c.execute("INSERT OR IGNORE INTO deleted_messages (account_id, message_id) VALUES (?,?)",
                          (r["account_id"], r["message_id"]))
        c.execute(f"DELETE FROM expenses WHERE id IN ({q})", ids)
        for att in {r["attachment"] for r in rows if r["attachment"]}:
            if not c.execute("SELECT 1 FROM expenses WHERE attachment=?", (att,)).fetchone():
                path = os.path.join(config.ATTACH_DIR, att)
                if os.path.isfile(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
    return len(rows)


def is_deleted(conn, account_id, message_id) -> bool:
    return bool(conn.execute("SELECT 1 FROM deleted_messages WHERE account_id=? AND message_id=?",
                             (account_id, message_id)).fetchone())


def get_setting(key: str, default=None):
    with get() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_setting(key: str, value: str):
    with get() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
