"""虚构参照价登记与跨币种换算。

参照价有时后补一天：折算日当天没有价时，折算联只能以 ``rate_pending``
状态跨日挂为“未确认”，等次日价补录后再转折差、批结。补录动作本身留痕。
"""

from __future__ import annotations

import sqlite3

from .db import day_of, norm_dt, now_iso
from .money import convert, parse_rate


class FxError(ValueError):
    """参照价或换算规则被违反时抛出。"""


def register_currency(conn: sqlite3.Connection, code: str, name: str, decimals: int) -> None:
    conn.execute(
        """INSERT INTO fx_currencies(code, name, decimals) VALUES (?,?,?)
           ON CONFLICT(code) DO UPDATE SET name=excluded.name, decimals=excluded.decimals""",
        (code, name, int(decimals)),
    )
    conn.commit()


def currency(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM fx_currencies WHERE code=?", (code,)).fetchone()
    if row is None:
        raise FxError(f"unknown fictional currency: {code}")
    return row


def set_rate(conn: sqlite3.Connection, from_ccy: str, to_ccy: str, rate_date: str,
             rate_text: str, recorded_by: str = "rate-desk",
             recorded_at: str | None = None) -> dict:
    """登记（或覆盖）某日参照价。

    若登记时刻晚于参照价所属日，自动记一条次日（或更晚）补录留痕。
    """
    d = day_of(rate_date)
    num, den = parse_rate(rate_text)
    recorded = norm_dt(recorded_at or now_iso())
    currency(conn, from_ccy)
    currency(conn, to_ccy)
    conn.execute(
        """INSERT INTO fx_rates(from_currency, to_currency, rate_date, rate_num,
               rate_den, recorded_at, recorded_by)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(from_currency, to_currency, rate_date) DO UPDATE SET
               rate_num=excluded.rate_num, rate_den=excluded.rate_den,
               recorded_at=excluded.recorded_at, recorded_by=excluded.recorded_by""",
        (from_ccy, to_ccy, d, num, den, recorded, recorded_by),
    )
    rate_id = int(conn.execute(
        "SELECT id FROM fx_rates WHERE from_currency=? AND to_currency=? AND rate_date=?",
        (from_ccy, to_ccy, d),
    ).fetchone()["id"])
    backfilled = day_of(recorded) > d
    if backfilled:
        conn.execute(
            """INSERT INTO fx_rate_backfills(rate_id, rate_date, filled_at, filled_by, note)
               VALUES (?,?,?,?,?)""",
            (rate_id, d, recorded, recorded_by,
             f"参照价 {from_ccy}->{to_ccy} 所属日 {d} 于 {day_of(recorded)} 补录"),
        )
    conn.commit()
    return {"rate_id": rate_id, "rate_date": d, "backfilled": backfilled,
            "rate_num": num, "rate_den": den}


def get_rate(conn: sqlite3.Connection, from_ccy: str, to_ccy: str,
             rate_date: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM fx_rates WHERE from_currency=? AND to_currency=? AND rate_date=?",
        (from_ccy, to_ccy, day_of(rate_date)),
    ).fetchone()


def backfills(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM fx_rate_backfills ORDER BY filled_at, id"
    ).fetchall()
    return [dict(r) for r in rows]


def convert_amount(conn: sqlite3.Connection, from_ccy: str, to_ccy: str,
                   rate_date: str, src_units: int) -> int:
    """用当日参照价把源币整数金额换成目标币整数金额；无价时抛错。"""
    rate = get_rate(conn, from_ccy, to_ccy, rate_date)
    if rate is None:
        raise FxError(
            f"参照价 {from_ccy}->{to_ccy} 在 {day_of(rate_date)} 尚未登记（可能次日补录）"
        )
    src_dec = int(currency(conn, from_ccy)["decimals"])
    dst_dec = int(currency(conn, to_ccy)["decimals"])
    return convert(src_units, int(rate["rate_num"]), int(rate["rate_den"]),
                   src_dec, dst_dec)
