"""学校折算台的 SQLite 结构与连接助手。

与既有 ``treasury`` 债券/养老金表完全隔离：本模块所有表以 ``fx_`` 前缀命名，
可与旧库存放在同一个数据库文件里互不干扰。所有金额都是各币种最小记账单位的
整数；参照价存为整数比 (rate_num/rate_den)，避免浮点漂移。
"""

from __future__ import annotations

import datetime as _dt
import sqlite3

Schema = """
PRAGMA foreign_keys = ON;

-- 虚构币种 ---------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fx_currencies (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    decimals    INTEGER NOT NULL CHECK (decimals BETWEEN 0 AND 12)
);

-- 独立模拟货币日历 --------------------------------------------------------
CREATE TABLE IF NOT EXISTS fx_calendar_days (
    day             TEXT PRIMARY KEY,           -- YYYY-MM-DD
    is_business     INTEGER NOT NULL DEFAULT 1,
    note            TEXT
);

-- 每个币种在某日的签发窗（内部移账要求两侧币种都在窗内）
CREATE TABLE IF NOT EXISTS fx_currency_windows (
    id          INTEGER PRIMARY KEY,
    day         TEXT NOT NULL,
    currency    TEXT NOT NULL REFERENCES fx_currencies(code),
    opens_at    TEXT NOT NULL,
    closes_at   TEXT NOT NULL,
    UNIQUE(day, currency)
);

-- 总账管理员可撤回的轧账席位（每个折算日席位有限）
CREATE TABLE IF NOT EXISTS fx_gl_seats (
    id              INTEGER PRIMARY KEY,
    seat_date       TEXT NOT NULL,
    seat_no         INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open','occupied','withdrawn')),
    slip_id         INTEGER,
    occupied_at     TEXT,
    withdrawn_at    TEXT,
    withdraw_reason TEXT,
    UNIQUE(seat_date, seat_no)
);

-- 虚构参照价；允许次日补录，补录动作另行登记在 fx_rate_backfills
CREATE TABLE IF NOT EXISTS fx_rates (
    id                  INTEGER PRIMARY KEY,
    from_currency       TEXT NOT NULL REFERENCES fx_currencies(code),
    to_currency         TEXT NOT NULL REFERENCES fx_currencies(code),
    rate_date           TEXT NOT NULL,
    rate_num            INTEGER NOT NULL,
    rate_den            INTEGER NOT NULL,
    recorded_at         TEXT NOT NULL,
    recorded_by         TEXT NOT NULL,
    UNIQUE(from_currency, to_currency, rate_date)
);

CREATE TABLE IF NOT EXISTS fx_rate_backfills (
    id          INTEGER PRIMARY KEY,
    rate_id     INTEGER NOT NULL REFERENCES fx_rates(id),
    rate_date   TEXT NOT NULL,
    filled_at   TEXT NOT NULL,           -- 实际补录发生的日期（晚于 rate_date）
    filled_by   TEXT NOT NULL,
    note        TEXT
);

-- 实际到款（券款）。只登记真正收实的钱；未收实不得成为可搬本金 -----------
CREATE TABLE IF NOT EXISTS fx_fund_receipts (
    id              INTEGER PRIMARY KEY,
    receipt_no      TEXT NOT NULL UNIQUE,
    redemption_no   TEXT NOT NULL,               -- 赎回号，折算联的追溯键
    fund_nature     TEXT NOT NULL,               -- 款项性质
    currency        TEXT NOT NULL REFERENCES fx_currencies(code),
    amount_units    INTEGER NOT NULL CHECK (amount_units > 0),
    decimals        INTEGER NOT NULL,
    received_at     TEXT NOT NULL,               -- 真实到账时刻
    received        INTEGER NOT NULL DEFAULT 1,  -- 0 = 券款尚未收实
    unreceived_units INTEGER NOT NULL DEFAULT 0,
    ledger_book     TEXT NOT NULL,               -- sample / teaching
    note            TEXT,
    created_at      TEXT NOT NULL
);

-- 每段生效的名义币种（同一到款可分段切换名义币）
CREATE TABLE IF NOT EXISTS fx_fund_segments (
    id          INTEGER PRIMARY KEY,
    receipt_id  INTEGER NOT NULL REFERENCES fx_fund_receipts(id),
    currency    TEXT NOT NULL REFERENCES fx_currencies(code),
    valid_from  TEXT NOT NULL,
    valid_to    TEXT,                            -- NULL = 至今有效
    seq         INTEGER NOT NULL,
    UNIQUE(receipt_id, seq)
);

-- 到款可供使用的课题
CREATE TABLE IF NOT EXISTS fx_fund_courses (
    id          INTEGER PRIMARY KEY,
    receipt_id  INTEGER NOT NULL REFERENCES fx_fund_receipts(id),
    course_code TEXT NOT NULL,
    granted_at  TEXT NOT NULL,
    revoked_at  TEXT,
    UNIQUE(receipt_id, course_code)
);

-- 折算联（学校内账折算联），旧键永久可查 ---------------------------------
CREATE TABLE IF NOT EXISTS fx_conversion_slips (
    id                  INTEGER PRIMARY KEY,
    slip_no             TEXT NOT NULL UNIQUE,
    business_key        TEXT NOT NULL,           -- 稳定业务键（重开保留旧键）
    version             INTEGER NOT NULL DEFAULT 1,
    redemption_no       TEXT NOT NULL,
    source_receipt_id   INTEGER NOT NULL REFERENCES fx_fund_receipts(id),
    from_currency       TEXT NOT NULL REFERENCES fx_currencies(code),
    to_currency         TEXT NOT NULL REFERENCES fx_currencies(code),
    from_amount_units   INTEGER NOT NULL,
    to_amount_units     INTEGER NOT NULL,
    rate_date           TEXT NOT NULL,
    rate_id             INTEGER REFERENCES fx_rates(id),
    rate_pending        INTEGER NOT NULL DEFAULT 0,   -- 参照价后补：跨日未确认
    target_course       TEXT NOT NULL,
    seat_id             INTEGER REFERENCES fx_gl_seats(id),
    status              TEXT NOT NULL
                        CHECK (status IN (
                            'drafted','rate_pending','posted','reopened',
                            'superseded','rejected','reversed')),
    provisional         INTEGER NOT NULL DEFAULT 0,   -- 临时结转（席位暂结）
    created_at          TEXT NOT NULL,
    posted_at           TEXT,
    reversed_at         TEXT,
    note                TEXT
);
CREATE INDEX IF NOT EXISTS idx_slips_redemption ON fx_conversion_slips(redemption_no);
CREATE INDEX IF NOT EXISTS idx_slips_bkey ON fx_conversion_slips(business_key);

-- 折算联逐行：消耗了哪些到款段
CREATE TABLE IF NOT EXISTS fx_slip_lines (
    id          INTEGER PRIMARY KEY,
    slip_id     INTEGER NOT NULL REFERENCES fx_conversion_slips(id),
    receipt_id  INTEGER NOT NULL REFERENCES fx_fund_receipts(id),
    segment_id  INTEGER NOT NULL REFERENCES fx_fund_segments(id),
    units       INTEGER NOT NULL,
    currency    TEXT NOT NULL
);

-- 真实合成子账分录 --------------------------------------------------------
CREATE TABLE IF NOT EXISTS fx_ledger_entries (
    id              INTEGER PRIMARY KEY,
    entry_no        TEXT NOT NULL UNIQUE,
    slip_id         INTEGER REFERENCES fx_conversion_slips(id),
    course_code     TEXT NOT NULL,
    account         TEXT NOT NULL,               -- source-pool/target-balance/fx-diff/unconfirmed
    currency        TEXT NOT NULL,
    debit_units     INTEGER NOT NULL DEFAULT 0,
    credit_units    INTEGER NOT NULL DEFAULT 0,
    decimals        INTEGER NOT NULL,
    posted_at       TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE         -- 重放不产生第二笔
);
CREATE INDEX IF NOT EXISTS idx_entries_course ON fx_ledger_entries(course_code, account);

-- 临时结转占位：次日转折差时据此核销，防止同一入款再记一笔初始资本
CREATE TABLE IF NOT EXISTS fx_provisional_carry (
    id                  INTEGER PRIMARY KEY,
    slip_id             INTEGER NOT NULL REFERENCES fx_conversion_slips(id),
    receipt_id          INTEGER NOT NULL REFERENCES fx_fund_receipts(id),
    course_code         TEXT NOT NULL,
    currency            TEXT NOT NULL,
    provisional_units   INTEGER NOT NULL,
    seat_date           TEXT NOT NULL,
    settled_by_slip_id  INTEGER,                 -- 次日折差联核销
    status              TEXT NOT NULL DEFAULT 'open'
                        CHECK (status IN ('open','settled','reversed')),
    created_at          TEXT NOT NULL,
    UNIQUE(receipt_id, course_code, status)
);
"""


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(Schema)
    conn.commit()
    return conn


def norm_dt(value) -> str:
    if isinstance(value, _dt.datetime):
        return value.replace(microsecond=0).isoformat()
    if isinstance(value, _dt.date):
        return _dt.datetime(value.year, value.month, value.day).isoformat()
    text = str(value).strip()
    if len(text) == 10:
        _dt.date.fromisoformat(text)
        return text + "T00:00:00"
    return _dt.datetime.fromisoformat(text).replace(microsecond=0).isoformat()


def day_of(value) -> str:
    return norm_dt(value)[:10]


def now_iso() -> str:
    return _dt.datetime.now().replace(microsecond=0).isoformat()
