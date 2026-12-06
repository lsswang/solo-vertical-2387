"""SQLite schema and connection helpers for the treasury exercise.

All money is stored as integer minor units (cents) so that re-loading the
database can never introduce floating point drift.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from typing import Optional

Schema = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS holders (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS series (
    id                  INTEGER PRIMARY KEY,
    code                TEXT NOT NULL UNIQUE,
    name                TEXT NOT NULL,
    face_cents          INTEGER NOT NULL,
    coupon_rate_bp      INTEGER NOT NULL,
    post_call_rate_bp   INTEGER NOT NULL,
    coupon_paid_through TEXT NOT NULL,
    maturity_date       TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS coupon_periods (
    id          INTEGER PRIMARY KEY,
    series_id   INTEGER NOT NULL REFERENCES series(id),
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    pay_date    TEXT NOT NULL,
    UNIQUE(series_id, start_date, end_date)
);

CREATE TABLE IF NOT EXISTS bonds (
    id                 INTEGER PRIMARY KEY,
    serial             TEXT NOT NULL,
    series_id          INTEGER NOT NULL REFERENCES series(id),
    original_holder_id INTEGER NOT NULL REFERENCES holders(id),
    status             TEXT NOT NULL DEFAULT 'outstanding',
    called_at          TEXT,
    redeemed_at        TEXT,
    created_at         TEXT NOT NULL,
    UNIQUE(series_id, serial)
);

CREATE TABLE IF NOT EXISTS transfers (
    id             INTEGER PRIMARY KEY,
    bond_id        INTEGER NOT NULL REFERENCES bonds(id),
    from_holder_id INTEGER REFERENCES holders(id),
    to_holder_id   INTEGER NOT NULL REFERENCES holders(id),
    confirmed_at   TEXT NOT NULL,
    note           TEXT
);

CREATE TABLE IF NOT EXISTS announcements (
    id                  INTEGER PRIMARY KEY,
    label               TEXT NOT NULL UNIQUE,
    series_id           INTEGER NOT NULL REFERENCES series(id),
    redemption_date     TEXT NOT NULL,
    registration_cutoff TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    note                TEXT
);

CREATE TABLE IF NOT EXISTS announcement_bonds (
    announcement_id INTEGER NOT NULL REFERENCES announcements(id),
    bond_id         INTEGER NOT NULL REFERENCES bonds(id),
    sequence        INTEGER NOT NULL,
    PRIMARY KEY (announcement_id, bond_id)
);

CREATE TABLE IF NOT EXISTS announcement_amendments (
    id              INTEGER PRIMARY KEY,
    announcement_id INTEGER NOT NULL REFERENCES announcements(id),
    remove_bond_id  INTEGER REFERENCES bonds(id),
    add_bond_id     INTEGER REFERENCES bonds(id),
    amended_at      TEXT NOT NULL,
    reason          TEXT,
    CHECK (remove_bond_id IS NOT NULL OR add_bond_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS announcement_holders (
    announcement_id INTEGER NOT NULL REFERENCES announcements(id),
    bond_id         INTEGER NOT NULL REFERENCES bonds(id),
    holder_id       INTEGER NOT NULL REFERENCES holders(id),
    PRIMARY KEY (announcement_id, bond_id)
);

CREATE TABLE IF NOT EXISTS coupons (
    id           INTEGER PRIMARY KEY,
    bond_id      INTEGER NOT NULL REFERENCES bonds(id),
    period_start TEXT NOT NULL,
    period_end   TEXT NOT NULL,
    pay_date     TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    paid_cents   INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'scheduled',
    UNIQUE(bond_id, period_start, period_end)
);

CREATE TABLE IF NOT EXISTS redemption_receipts (
    id              INTEGER PRIMARY KEY,
    announcement_id INTEGER NOT NULL REFERENCES announcements(id),
    label           TEXT NOT NULL UNIQUE,
    amount_cents    INTEGER NOT NULL,
    received_at     TEXT NOT NULL,
    unapplied_cents INTEGER NOT NULL DEFAULT 0,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS redemption_allocations (
    id              INTEGER PRIMARY KEY,
    receipt_id      INTEGER NOT NULL REFERENCES redemption_receipts(id),
    bond_id         INTEGER NOT NULL REFERENCES bonds(id),
    principal_cents INTEGER NOT NULL,
    coupon_cents    INTEGER NOT NULL,
    allocated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS obligations (
    id              INTEGER PRIMARY KEY,
    label           TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('ordinary', 'targeted')),
    beneficiary     TEXT NOT NULL,
    amount_due_cents INTEGER NOT NULL,
    due_at          TEXT NOT NULL,
    agreement_ref   TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    id                 INTEGER PRIMARY KEY,
    label              TEXT NOT NULL UNIQUE,
    source_type        TEXT NOT NULL,
    source_ref         TEXT,
    amount_cents       INTEGER NOT NULL,
    unreceived_cents   INTEGER NOT NULL DEFAULT 0,
    received_at        TEXT NOT NULL,
    usable_for         TEXT NOT NULL CHECK (usable_for IN ('any', 'ordinary', 'targeted')),
    restricted_object_id INTEGER REFERENCES obligations(id),
    evidence_ref       TEXT,
    note               TEXT,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS earmarks (
    id            INTEGER PRIMARY KEY,
    receipt_id    INTEGER NOT NULL REFERENCES receipts(id),
    obligation_id INTEGER NOT NULL REFERENCES obligations(id),
    amount_cents  INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    released_at   TEXT
);

CREATE TABLE IF NOT EXISTS daily_authorities (
    id              INTEGER PRIMARY KEY,
    authority_date  TEXT NOT NULL,
    obligation_id   INTEGER NOT NULL REFERENCES obligations(id),
    receipt_id      INTEGER NOT NULL REFERENCES receipts(id),
    confirmed_at    TEXT NOT NULL,
    confirmed_by    TEXT NOT NULL,
    note            TEXT,
    UNIQUE(authority_date, obligation_id, receipt_id)
);

CREATE TABLE IF NOT EXISTS payments (
    id               INTEGER PRIMARY KEY,
    flow_ref         TEXT NOT NULL UNIQUE,
    obligation_id    INTEGER NOT NULL REFERENCES obligations(id),
    amount_due_cents INTEGER NOT NULL,
    amount_paid_cents INTEGER NOT NULL DEFAULT 0,
    status           TEXT NOT NULL,
    reason           TEXT,
    voucher_id       INTEGER,
    attempted_at     TEXT NOT NULL,
    on_time          INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vouchers (
    id           INTEGER PRIMARY KEY,
    voucher_no   TEXT NOT NULL UNIQUE,
    kind         TEXT NOT NULL CHECK (kind IN ('payment', 'iou')),
    total_cents  INTEGER NOT NULL,
    payment_id   INTEGER,
    note         TEXT,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS voucher_lines (
    id            INTEGER PRIMARY KEY,
    voucher_id    INTEGER NOT NULL REFERENCES vouchers(id),
    receipt_id    INTEGER REFERENCES receipts(id),
    obligation_id INTEGER REFERENCES obligations(id),
    amount_cents  INTEGER NOT NULL,
    description   TEXT
);

CREATE TABLE IF NOT EXISTS receipt_allocations (
    id          INTEGER PRIMARY KEY,
    receipt_id  INTEGER NOT NULL REFERENCES receipts(id),
    payment_id  INTEGER NOT NULL REFERENCES payments(id),
    amount_cents INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_debits (
    id          INTEGER PRIMARY KEY,
    payment_id  INTEGER NOT NULL UNIQUE REFERENCES payments(id),
    account     TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    posted_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ious (
    id             INTEGER PRIMARY KEY,
    obligation_id  INTEGER NOT NULL REFERENCES obligations(id),
    amount_cents   INTEGER NOT NULL,
    voucher_id     INTEGER NOT NULL REFERENCES vouchers(id),
    unreceived_ref TEXT NOT NULL,
    signed_at      TEXT NOT NULL,
    note           TEXT
);
"""


def connect(path: str = ":memory:") -> sqlite3.Connection:
    """Open (and initialise if needed) a treasury database."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(Schema)
    conn.commit()
    return conn


def norm_dt(value) -> str:
    """Normalise a date/datetime to a sortable ISO string.

    Date-only values are interpreted as midnight; see ``end_of_day`` when a
    record date needs to include the whole day.
    """
    if isinstance(value, _dt.datetime):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, _dt.date):
        return _dt.datetime(value.year, value.month, value.day).isoformat()
    text = str(value).strip()
    if len(text) == 10:
        _dt.date.fromisoformat(text)  # validate
        return text + "T00:00:00"
    return _dt.datetime.fromisoformat(text).replace(microsecond=0).isoformat()


def end_of_day(value) -> str:
    if isinstance(value, _dt.datetime):
        return value.replace(hour=23, minute=59, second=59, microsecond=0).isoformat()
    if isinstance(value, _dt.date):
        return _dt.datetime(value.year, value.month, value.day, 23, 59, 59).isoformat()
    text = str(value).strip()
    if len(text) == 10:
        return text + "T23:59:59"
    return _dt.datetime.fromisoformat(text).replace(hour=23, minute=59, second=59, microsecond=0).isoformat()


def parse_dt(value) -> _dt.datetime:
    return _dt.datetime.fromisoformat(norm_dt(value))


def now_iso() -> str:
    return _dt.datetime.now().replace(microsecond=0).isoformat()


def get_holder(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM holders WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise ValueError(f"unknown holder: {name}")
    return row


def get_or_create_holder(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM holders WHERE name = ?", (name,)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute("INSERT INTO holders(name) VALUES (?)", (name,))
    return int(cur.lastrowid)


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(int(cents))
    return f"{sign}{cents // 100}.{cents % 100:02d}"


Optional  # re-exported for type hints in calling modules
