"""独立的模拟货币日历。

三件事都由总账管理员自己的模拟日历决定，与系统时钟无关：

1. 某天是否为营业日；
2. 每个币种在该日的签发窗（内部移账要求两侧币种都在窗内）；
3. 每个折算日有限的轧账席位，席位可被占用，也可被撤回。
"""

from __future__ import annotations

import sqlite3

from .db import day_of, norm_dt, now_iso


class CalendarError(ValueError):
    """违反模拟日历规则时抛出。"""


# ---------------------------------------------------------------------------
# 营业日与币种签发窗
# ---------------------------------------------------------------------------

def set_business_day(conn: sqlite3.Connection, day: str, is_business: bool,
                     note: str | None = None) -> None:
    d = day_of(day)
    conn.execute(
        """INSERT INTO fx_calendar_days(day, is_business, note) VALUES (?,?,?)
           ON CONFLICT(day) DO UPDATE SET is_business=excluded.is_business,
               note=COALESCE(excluded.note, fx_calendar_days.note)""",
        (d, 1 if is_business else 0, note),
    )
    conn.commit()


def is_business_day(conn: sqlite3.Connection, day: str) -> bool:
    row = conn.execute(
        "SELECT is_business FROM fx_calendar_days WHERE day=?", (day_of(day),)
    ).fetchone()
    # 未登记的日期默认按非营业日处理，迫使场景显式建日历。
    return bool(row and row["is_business"])


def set_currency_window(conn: sqlite3.Connection, day: str, currency: str,
                        opens_at: str, closes_at: str) -> None:
    d = day_of(day)
    o = norm_dt(f"{d}T{opens_at}" if len(opens_at) == 5 else opens_at)
    c = norm_dt(f"{d}T{closes_at}" if len(closes_at) == 5 else closes_at)
    if c <= o:
        raise CalendarError("签发窗关闭时刻必须晚于开启时刻")
    conn.execute(
        """INSERT INTO fx_currency_windows(day, currency, opens_at, closes_at)
           VALUES (?,?,?,?)
           ON CONFLICT(day, currency) DO UPDATE SET
               opens_at=excluded.opens_at, closes_at=excluded.closes_at""",
        (d, currency, o, c),
    )
    conn.commit()


def currency_window(conn: sqlite3.Connection, day: str, currency: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM fx_currency_windows WHERE day=? AND currency=?",
        (day_of(day), currency),
    ).fetchone()


def within_window(conn: sqlite3.Connection, ts: str, currency: str) -> bool:
    """该时刻是否落在币种当日签发窗内（含边界）。"""
    t = norm_dt(ts)
    win = currency_window(conn, t, currency)
    if win is None:
        return False
    return norm_dt(win["opens_at"]) <= t <= norm_dt(win["closes_at"])


def both_windows_open(conn: sqlite3.Connection, ts: str, ccy_a: str, ccy_b: str) -> bool:
    """内部移账的硬条件：两侧币种都在各自签发窗内。"""
    return within_window(conn, ts, ccy_a) and within_window(conn, ts, ccy_b)


# ---------------------------------------------------------------------------
# 可撤回的轧账席位
# ---------------------------------------------------------------------------

def open_seats(conn: sqlite3.Connection, day: str, count: int) -> list[int]:
    """为某折算日开放 ``count`` 个轧账席位。"""
    if count <= 0:
        raise CalendarError("seat count must be positive")
    d = day_of(day)
    ids = []
    for n in range(1, count + 1):
        cur = conn.execute(
            """INSERT INTO fx_gl_seats(seat_date, seat_no, status) VALUES (?,?, 'open')
               ON CONFLICT(seat_date, seat_no) DO UPDATE SET
                   seat_date=fx_gl_seats.seat_date
               RETURNING id""",
            (d, n),
        )
        ids.append(int(cur.fetchone()["id"]))
    conn.commit()
    return ids


def _seat_row(conn: sqlite3.Connection, seat_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM fx_gl_seats WHERE id=?", (seat_id,)).fetchone()
    if row is None:
        raise CalendarError(f"unknown seat id {seat_id}")
    return row


def available_seat(conn: sqlite3.Connection, day: str) -> sqlite3.Row | None:
    """返回当日第一个仍可占用的席位；没有则 None（今日席位已满）。"""
    return conn.execute(
        "SELECT * FROM fx_gl_seats WHERE seat_date=? AND status='open' "
        "ORDER BY seat_no LIMIT 1",
        (day_of(day),),
    ).fetchone()


def occupy_seat(conn: sqlite3.Connection, seat_id: int, slip_id: int,
                occupied_at: str | None = None) -> None:
    seat = _seat_row(conn, seat_id)
    if seat["status"] != "open":
        raise CalendarError(f"seat {seat['seat_no']} on {seat['seat_date']} is {seat['status']}")
    conn.execute(
        "UPDATE fx_gl_seats SET status='occupied', slip_id=?, occupied_at=? WHERE id=?",
        (slip_id, norm_dt(occupied_at or now_iso()), seat_id),
    )
    conn.commit()


def withdraw_seat(conn: sqlite3.Connection, seat_id: int, reason: str,
                  withdrawn_at: str | None = None) -> None:
    """总账管理员撤下某折算日的执行席。

    已被折算联占用的席位撤下时，联动把该联标记为 reversed 并冲销其分录；
    空席位直接置为 withdrawn，当日不再分配。
    """
    seat = _seat_row(conn, seat_id)
    if seat["status"] == "withdrawn":
        raise CalendarError("seat already withdrawn")
    conn.execute(
        "UPDATE fx_gl_seats SET status='withdrawn', withdrawn_at=?, withdraw_reason=? WHERE id=?",
        (norm_dt(withdrawn_at or now_iso()), reason, seat_id),
    )
    conn.commit()


def seat_report(conn: sqlite3.Connection, day: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM fx_gl_seats WHERE seat_date=? ORDER BY seat_no", (day_of(day),)
    ).fetchall()
    return [dict(r) for r in rows]
