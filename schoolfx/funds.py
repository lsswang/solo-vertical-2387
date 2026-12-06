"""实际到款（券款）登记与可用性判定。

一条到款必须带齐题目要求的三个标注：

* 款项性质 ``fund_nature``（如赎本、券息、临时结转款）；
* 可供使用的课题 ``fx_fund_courses``（可授权、可撤销，撤销即“用途改掉”）；
* 每段生效的名义币种 ``fx_fund_segments``（同一到款可在不同日期段切换名义币）。

铁律：券款尚未收实（``received=0`` 或含未收实部分）不得成为折算的可搬本金。
诚信核算员只认真正到账的券款，申报人不保证余额一到就能跨币种搬走。
"""

from __future__ import annotations

import sqlite3

from .db import day_of, norm_dt, now_iso
from .fx import currency
from .money import format_money

# 这些状态的折算联已经（暂时或正式）锁住到款本金，可用性查询要扣减。
LOCKING_STATUSES = ("rate_pending", "posted")


class FundError(ValueError):
    """到款登记或可用性规则被违反时抛出。"""


# ---------------------------------------------------------------------------
# 到款登记
# ---------------------------------------------------------------------------

def create_receipt(
    conn: sqlite3.Connection,
    receipt_no: str,
    redemption_no: str,
    fund_nature: str,
    ccy: str,
    amount_units: int,
    received_at: str,
    ledger_book: str,
    courses: list[str],
    received: bool = True,
    unreceived_units: int = 0,
    note: str | None = None,
    created_at: str | None = None,
) -> int:
    """登记一笔实际到款；``received=False`` 表示券款尚未收实。"""
    if amount_units <= 0:
        raise FundError("到款金额必须为正")
    if unreceived_units < 0 or unreceived_units > amount_units:
        raise FundError("未收实部分必须介于 0 与到款金额之间")
    if ledger_book not in ("sample", "teaching"):
        raise FundError("ledger_book 仅支持 sample（样账）/ teaching（教学账）")
    cur_row = currency(conn, ccy)
    try:
        cur = conn.execute(
            """INSERT INTO fx_fund_receipts(receipt_no, redemption_no, fund_nature, currency,
                   amount_units, decimals, received_at, received, unreceived_units,
                   ledger_book, note, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (receipt_no, redemption_no, fund_nature, ccy, int(amount_units),
             int(cur_row["decimals"]), norm_dt(received_at), 1 if received else 0,
             int(unreceived_units), ledger_book, note, norm_dt(created_at or now_iso())),
        )
    except sqlite3.IntegrityError as exc:
        raise FundError(f"到款 {receipt_no} 已存在") from exc
    receipt_id = int(cur.lastrowid)
    # 初始名义币种段自到账时刻起生效。
    add_segment(conn, receipt_id, ccy, received_at, None)
    for course in dict.fromkeys(courses):  # 去重保序
        grant_course(conn, receipt_id, course, granted_at=received_at)
    conn.commit()
    return receipt_id


def mark_received(conn: sqlite3.Connection, receipt_no: str,
                  received_at: str | None = None) -> None:
    """券款实际收实后补盖收讫标记；未收实前一直不可搬。"""
    rec = _receipt_row(conn, receipt_no)
    conn.execute(
        "UPDATE fx_fund_receipts SET received=1, unreceived_units=0, received_at=? WHERE id=?",
        (norm_dt(received_at or rec["received_at"]), int(rec["id"])),
    )
    conn.commit()


def _receipt_row(conn: sqlite3.Connection, receipt_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM fx_fund_receipts WHERE receipt_no=?", (receipt_no,)
    ).fetchone()
    if row is None:
        raise FundError(f"未知到款: {receipt_no}")
    return row


def get_receipt(conn: sqlite3.Connection, receipt_no: str) -> dict:
    return dict(_receipt_row(conn, receipt_no))


def receipts_for_redemption(conn: sqlite3.Connection, redemption_no: str) -> list[dict]:
    """从赎回号追到全部相关到款（折算联追溯链的入口）。"""
    rows = conn.execute(
        "SELECT * FROM fx_fund_receipts WHERE redemption_no=? ORDER BY received_at, id",
        (redemption_no,),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 名义币种分段
# ---------------------------------------------------------------------------

def add_segment(conn: sqlite3.Connection, receipt_no: str | int, ccy: str,
                valid_from: str, valid_to: str | None) -> int:
    receipt_id = _resolve_receipt_id(conn, receipt_no)
    currency(conn, ccy)
    seq_row = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 AS s FROM fx_fund_segments WHERE receipt_id=?",
        (receipt_id,),
    ).fetchone()
    cur = conn.execute(
        """INSERT INTO fx_fund_segments(receipt_id, currency, valid_from, valid_to, seq)
           VALUES (?,?,?,?,?)""",
        (receipt_id, ccy, norm_dt(valid_from),
         norm_dt(valid_to) if valid_to else None, int(seq_row["s"])),
    )
    conn.commit()
    return int(cur.lastrowid)


def active_segment(conn: sqlite3.Connection, receipt_no: str | int,
                   as_of: str) -> sqlite3.Row:
    """返回某时刻生效的名义币种段（按 seq 倒序找第一个 valid_from <= as_of）。"""
    receipt_id = _resolve_receipt_id(conn, receipt_no)
    t = norm_dt(as_of)
    row = conn.execute(
        """SELECT * FROM fx_fund_segments
           WHERE receipt_id=? AND valid_from <= ?
             AND (valid_to IS NULL OR valid_to > ?)
           ORDER BY seq DESC LIMIT 1""",
        (receipt_id, t, t),
    ).fetchone()
    if row is None:
        raise FundError(f"到款 {receipt_id} 在 {t} 没有生效的名义币种段")
    return row


def _resolve_receipt_id(conn: sqlite3.Connection, ref: str | int) -> int:
    if isinstance(ref, int):
        return ref
    return int(_receipt_row(conn, ref)["id"])


# ---------------------------------------------------------------------------
# 课题授权与“用途改掉”
# ---------------------------------------------------------------------------

def grant_course(conn: sqlite3.Connection, receipt_no: str | int, course_code: str,
                 granted_at: str | None = None) -> int:
    receipt_id = _resolve_receipt_id(conn, receipt_no)
    existing = conn.execute(
        "SELECT id FROM fx_fund_courses WHERE receipt_id=? AND course_code=?",
        (receipt_id, course_code),
    ).fetchone()
    if existing is not None:
        # 已撤销过的同一课题重新授权：复用行并清空撤销时刻。
        conn.execute(
            "UPDATE fx_fund_courses SET granted_at=?, revoked_at=NULL WHERE id=?",
            (norm_dt(granted_at or now_iso()), int(existing["id"])),
        )
        conn.commit()
        return int(existing["id"])
    cur = conn.execute(
        """INSERT INTO fx_fund_courses(receipt_id, course_code, granted_at)
           VALUES (?,?,?)""",
        (receipt_id, course_code, norm_dt(granted_at or now_iso())),
    )
    conn.commit()
    return int(cur.lastrowid)


def revoke_course(conn: sqlite3.Connection, receipt_no: str | int, course_code: str,
                  revoked_at: str | None = None) -> None:
    receipt_id = _resolve_receipt_id(conn, receipt_no)
    conn.execute(
        """UPDATE fx_fund_courses SET revoked_at=?
           WHERE receipt_id=? AND course_code=? AND revoked_at IS NULL""",
        (norm_dt(revoked_at or now_iso()), receipt_id, course_code),
    )
    conn.commit()


def change_purpose(conn: sqlite3.Connection, receipt_no: str, new_courses: list[str],
                   changed_at: str | None = None, note: str | None = None) -> None:
    """只改用途（可供使用的课题），到账时间、金额、款项性质一律不动。

    这是 cash.py 的核心情形：原收款时间相同、用途改掉时，原本合格的课题
    立即失去这笔钱；钱本身没有任何变化。
    """
    rec = _receipt_row(conn, receipt_no)
    t = norm_dt(changed_at or now_iso())
    old = active_courses(conn, receipt_no)
    for course in old:
        if course not in new_courses:
            revoke_course(conn, int(rec["id"]), course, t)
    for course in new_courses:
        if course not in old:
            grant_course(conn, int(rec["id"]), course, t)
    if note:
        conn.execute(
            "UPDATE fx_fund_receipts SET note=? WHERE id=?", (note, int(rec["id"]))
        )
        conn.commit()


def active_courses(conn: sqlite3.Connection, receipt_no: str | int,
                   as_of: str | None = None) -> list[str]:
    receipt_id = _resolve_receipt_id(conn, receipt_no)
    if as_of is None:
        rows = conn.execute(
            "SELECT course_code FROM fx_fund_courses WHERE receipt_id=? AND revoked_at IS NULL "
            "ORDER BY id",
            (receipt_id,),
        ).fetchall()
    else:
        t = norm_dt(as_of)
        rows = conn.execute(
            """SELECT course_code FROM fx_fund_courses
               WHERE receipt_id=? AND granted_at <= ?
                 AND (revoked_at IS NULL OR revoked_at > ?)
               ORDER BY id""",
            (receipt_id, t, t),
        ).fetchall()
    return [r["course_code"] for r in rows]


# ---------------------------------------------------------------------------
# 可用性（cash.py 的判定函数）
# ---------------------------------------------------------------------------

def locked_units(conn: sqlite3.Connection, receipt_id: int) -> int:
    """已被未了结折算联（含跨日未确认联）锁住的本金。"""
    row = conn.execute(
        """SELECT COALESCE(SUM(l.units),0) AS a
           FROM fx_slip_lines l
           JOIN fx_conversion_slips s ON s.id=l.slip_id
           WHERE l.receipt_id=? AND s.status IN (?, ?)""",
        (receipt_id, *LOCKING_STATUSES),
    ).fetchone()
    return int(row["a"])


def available_units(conn: sqlite3.Connection, receipt_no: str | int,
                    course_code: str, as_of: str) -> int:
    """某课题在某时刻可从这笔到款搬走的本金（整数，原币最小单位）。"""
    rec = conn.execute(
        "SELECT * FROM fx_fund_receipts WHERE id=?",
        (_resolve_receipt_id(conn, receipt_no),),
    ).fetchone()
    t = norm_dt(as_of)
    # 1) 必须真实到账。
    if not rec["received"] or norm_dt(rec["received_at"]) > t:
        return 0
    # 2) 课题在该时刻仍被授权。
    if course_code not in active_courses(conn, int(rec["id"]), t):
        return 0
    spendable = int(rec["amount_units"]) - int(rec["unreceived_units"])
    # 3) 扣减已被未了结折算联锁住的部分。
    return max(0, spendable - locked_units(conn, int(rec["id"])))


def availability_report(conn: sqlite3.Connection, course_code: str,
                        as_of: str, ledger_book: str | None = None) -> list[dict]:
    """列出某课题在某时刻全部可用到款（含名义币种、款项性质、赎回号）。"""
    t = norm_dt(as_of)
    sql = "SELECT * FROM fx_fund_receipts WHERE received=1 AND received_at <= ?"
    params: list = [t]
    if ledger_book:
        sql += " AND ledger_book=?"
        params.append(ledger_book)
    out = []
    for rec in conn.execute(sql + " ORDER BY received_at, id", params).fetchall():
        free = available_units(conn, int(rec["id"]), course_code, t)
        if free <= 0:
            continue
        seg = active_segment(conn, int(rec["id"]), t)
        out.append({
            "receipt_no": rec["receipt_no"],
            "redemption_no": rec["redemption_no"],
            "fund_nature": rec["fund_nature"],
            "ledger_book": rec["ledger_book"],
            "nominal_currency": seg["currency"],
            "currency": rec["currency"],
            "available_units": free,
            "decimals": rec["decimals"],
            "available_text": format_money(free, int(rec["decimals"]), rec["currency"]),
        })
    return out
