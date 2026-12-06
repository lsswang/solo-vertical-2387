"""学校内账折算联（conversion slip）。

折算联是把一笔真实到款从一种名义币搬成另一种名义币、并落入预定课题余额的
唯一凭证。关键规则：

* 券款未收实 / 课题未授权 / 金额超出可用本金，一律不得开联（不可搬）；
* 参照价当日缺失时只开 ``rate_pending`` 联并挂跨日未确认账，次日补价后
  再转折差批结；
* 业务键 ``business_key`` 稳定：重开会生成新版本号，但旧键、旧联永久可查；
* 撤席会红冲已过账分录并把联置为 reversed，来源本金随之解锁；
* 每条折算联都带赎回号，可从赎回号完整追溯到到款、分录与差额。
"""

from __future__ import annotations

import sqlite3

from . import calendar, funds, ledger
from .db import day_of, norm_dt, now_iso
from .fx import get_rate
from .money import format_money


class SlipError(ValueError):
    """折算联规则被违反时抛出。"""


VALID_STATUSES = (
    "drafted", "rate_pending", "posted", "reopened",
    "superseded", "rejected", "reversed",
)


def _receipt(conn: sqlite3.Connection, receipt_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM fx_fund_receipts WHERE receipt_no=?", (receipt_no,)
    ).fetchone()
    if row is None:
        raise SlipError(f"未知到款 {receipt_no}")
    return row


def _slip_row(conn: sqlite3.Connection, ref: str | int) -> sqlite3.Row:
    if isinstance(ref, int):
        row = conn.execute("SELECT * FROM fx_conversion_slips WHERE id=?", (ref,)).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM fx_conversion_slips WHERE slip_no=?", (ref,)
        ).fetchone()
    if row is None:
        raise SlipError(f"未知折算联 {ref}")
    return row


def _next_slip_no(conn: sqlite3.Connection) -> str:
    n = conn.execute("SELECT COUNT(*) AS n FROM fx_conversion_slips").fetchone()["n"]
    return f"CS-{int(n) + 1:05d}"


def _business_key(redemption_no: str, course_code: str,
                  from_ccy: str, to_ccy: str) -> str:
    return f"{redemption_no}|{course_code}|{from_ccy}->{to_ccy}"


# ---------------------------------------------------------------------------
# 开联
# ---------------------------------------------------------------------------

def create_slip(
    conn: sqlite3.Connection,
    receipt_no: str,
    course_code: str,
    to_currency: str,
    rate_date: str,
    as_of: str,
    *,
    provisional: bool = False,
    note: str | None = None,
    business_key: str | None = None,
) -> dict:
    """开一张折算联并（在条件满足时）过账。

    ``provisional=True`` 表示按签表时点暂结：占用今日最后席位、先挂临时结转，
    次日再转折差。详见 service 模块的编排。
    """
    rec = _receipt(conn, receipt_no)
    t = norm_dt(as_of)
    rday = day_of(rate_date)
    if not calendar.is_business_day(conn, rday):
        raise SlipError(f"{rday} 不是模拟营业日，不能开折算联")

    # 铁律一：券款必须已收实。
    if not rec["received"]:
        raise SlipError(f"到款 {receipt_no} 券款尚未收实，不得作为可搬本金")
    if norm_dt(rec["received_at"]) > t:
        raise SlipError(f"到款 {receipt_no} 在 {t} 尚未到账")

    # 铁律二：课题必须仍被授权（用途改掉即在此被挡下）。
    if course_code not in funds.active_courses(conn, int(rec["id"]), t):
        raise SlipError(
            f"到款 {receipt_no} 当前不供课题 {course_code} 使用（用途可能已改掉）"
        )

    # 铁律三：可搬本金不得超过真实可用余额（扣未收实、扣已锁本金）。
    available = funds.available_units(conn, int(rec["id"]), course_code, t)
    src_units = int(rec["amount_units"]) - int(rec["unreceived_units"])
    if src_units <= 0:
        raise SlipError(f"到款 {receipt_no} 没有收实部分可搬")
    if src_units > available:
        raise SlipError(
            f"申请搬 {src_units} 但 {receipt_no} 对 {course_code} 仅余 {available} 可搬"
        )

    seg = funds.active_segment(conn, int(rec["id"]), t)
    from_ccy = seg["currency"]
    if from_ccy == to_currency:
        raise SlipError("源名义币与目标名义币相同，无需折算联")

    rate = get_rate(conn, from_ccy, to_currency, rday)
    rate_pending = rate is None
    bkey = business_key or _business_key(rec["redemption_no"], course_code,
                                         from_ccy, to_currency)
    status = "rate_pending" if rate_pending else "drafted"
    cur = conn.execute(
        """INSERT INTO fx_conversion_slips(slip_no, business_key, version, redemption_no,
               source_receipt_id, from_currency, to_currency, from_amount_units,
               to_amount_units, rate_date, rate_id, rate_pending, target_course,
               status, provisional, created_at, note)
           VALUES (?,?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_next_slip_no(conn), bkey, rec["redemption_no"], int(rec["id"]),
         from_ccy, to_currency, src_units, 0, rday,
         int(rate["id"]) if rate else None, 1 if rate_pending else 0,
         course_code, status, 1 if provisional else 0, t, note),
    )
    slip_id = int(cur.lastrowid)
    slip_no = conn.execute("SELECT slip_no FROM fx_conversion_slips WHERE id=?",
                           (slip_id,)).fetchone()["slip_no"]
    conn.execute(
        """INSERT INTO fx_slip_lines(slip_id, receipt_id, segment_id, units, currency)
           VALUES (?,?,?,?,?)""",
        (slip_id, int(rec["id"]), int(seg["id"]), src_units, from_ccy),
    )
    conn.commit()
    return {"slip_id": slip_id, "slip_no": slip_no, "business_key": bkey,
            "status": status, "rate_pending": rate_pending,
            "from_ccy": from_ccy, "to_ccy": to_currency, "src_units": src_units}


# ---------------------------------------------------------------------------
# 过账 / 暂结 / 次日转折差
# ---------------------------------------------------------------------------

def post_slip(conn: sqlite3.Connection, slip_ref: str | int, posted_at: str,
              seat_id: int | None = None) -> dict:
    """参照价齐备时正式过账：占用席位、消耗来源、写课题余额与换算差额。"""
    slip = _slip_row(conn, slip_ref)
    if slip["status"] not in ("drafted",):
        raise SlipError(f"折算联状态为 {slip['status']}，不能过账")
    rate = get_rate(conn, slip["from_currency"], slip["to_currency"], slip["rate_date"])
    if rate is None:
        raise SlipError("参照价仍未补录，不能正式过账")
    from .money import convert
    dst_units = convert(
        slip["from_amount_units"], int(rate["rate_num"]), int(rate["rate_den"]),
        _decimals(conn, slip["from_currency"]), _decimals(conn, slip["to_currency"]),
    )
    if seat_id is not None:
        calendar.occupy_seat(conn, seat_id, int(slip["id"]), posted_at)
    res = ledger.post_conversion(
        conn, int(slip["id"]), slip["slip_no"], slip["target_course"],
        slip["from_currency"], slip["to_currency"],
        int(slip["from_amount_units"]), _decimals(conn, slip["from_currency"]),
        dst_units, _decimals(conn, slip["to_currency"]), posted_at,
    )
    conn.execute(
        """UPDATE fx_conversion_slips SET status='posted', to_amount_units=?,
               rate_id=?, rate_pending=0, seat_id=COALESCE(?, seat_id), posted_at=?
           WHERE id=?""",
        (dst_units, int(rate["id"]), seat_id, norm_dt(posted_at), int(slip["id"])),
    )
    conn.commit()
    return {"slip_no": slip["slip_no"], "status": "posted",
            "dst_units": dst_units, **res}


def hold_pending(conn: sqlite3.Connection, slip_ref: str | int, as_of: str,
                 seat_id: int | None = None) -> dict:
    """参照价后补：占席位（若给）、挂跨日未确认账，联留 rate_pending。"""
    slip = _slip_row(conn, slip_ref)
    if slip["status"] != "rate_pending":
        raise SlipError(f"折算联状态为 {slip['status']}，不是待价联")
    if seat_id is not None:
        calendar.occupy_seat(conn, seat_id, int(slip["id"]), as_of)
        conn.execute("UPDATE fx_conversion_slips SET seat_id=? WHERE id=?",
                     (seat_id, int(slip["id"])))
    eid = ledger.post_unconfirmed(
        conn, int(slip["id"]), slip["slip_no"], slip["target_course"],
        slip["from_currency"], int(slip["from_amount_units"]),
        _decimals(conn, slip["from_currency"]), norm_dt(as_of),
    )
    conn.commit()
    return {"slip_no": slip["slip_no"], "status": "rate_pending",
            "unconfirmed_entry_id": eid, "seat_id": seat_id}


def settle_pending(conn: sqlite3.Connection, pending_slip_ref: str | int,
                   settled_at: str, seat_id: int | None = None) -> dict:
    """次日参照价补齐后转折差：红冲未确认账，正式过账为课题余额。

    核销原临时结转/未确认占位，确保同一入款不会在次日再被记成一笔新的初始资本。
    """
    old = _slip_row(conn, pending_slip_ref)
    if old["status"] != "rate_pending":
        raise SlipError(f"折算联 {old['slip_no']} 不是待价状态，无法转折差")
    rate = get_rate(conn, old["from_currency"], old["to_currency"], old["rate_date"])
    if rate is None:
        raise SlipError("参照价仍未补录，无法转折差")
    from .money import convert
    dst_units = convert(
        old["from_amount_units"], int(rate["rate_num"]), int(rate["rate_den"]),
        _decimals(conn, old["from_currency"]), _decimals(conn, old["to_currency"]),
    )
    # 红冲跨日未确认。
    ledger.settle_unconfirmed(
        conn, old["slip_no"], old["slip_no"], old["target_course"],
        old["from_currency"], int(old["from_amount_units"]),
        _decimals(conn, old["from_currency"]), norm_dt(settled_at),
    )
    res = ledger.post_conversion(
        conn, int(old["id"]), old["slip_no"], old["target_course"],
        old["from_currency"], old["to_currency"],
        int(old["from_amount_units"]), _decimals(conn, old["from_currency"]),
        dst_units, _decimals(conn, old["to_currency"]), norm_dt(settled_at),
    )
    if seat_id is not None:
        calendar.occupy_seat(conn, seat_id, int(old["id"]), settled_at)
    conn.execute(
        """UPDATE fx_conversion_slips SET status='posted', to_amount_units=?,
               rate_id=?, rate_pending=0, provisional=0,
               seat_id=COALESCE(?, seat_id), posted_at=? WHERE id=?""",
        (dst_units, int(rate["id"]), seat_id, norm_dt(settled_at), int(old["id"])),
    )
    # 核销临时结转占位。
    conn.execute(
        """UPDATE fx_provisional_carry SET status='settled', settled_by_slip_id=?
           WHERE slip_id=? AND status='open'""",
        (int(old["id"]), int(old["id"])),
    )
    conn.commit()
    return {"slip_no": old["slip_no"], "status": "posted",
            "dst_units": dst_units, **res}


# ---------------------------------------------------------------------------
# 撤席 / 冲销
# ---------------------------------------------------------------------------

def reverse_slip(conn: sqlite3.Connection, slip_ref: str | int, reason: str,
                 reversed_at: str | None = None) -> dict:
    """撤下执行席并红冲折算联：来源本金解锁，临时占位一并反转。"""
    slip = _slip_row(conn, slip_ref)
    ts = norm_dt(reversed_at or now_iso())
    if slip["status"] == "reversed":
        raise SlipError("折算联已冲销")
    ledger.reverse_slip_entries(conn, int(slip["id"]), slip["slip_no"], ts)
    if slip["seat_id"] is not None:
        calendar.withdraw_seat(conn, int(slip["seat_id"]), reason, ts)
    conn.execute(
        """UPDATE fx_provisional_carry SET status='reversed'
           WHERE slip_id=? AND status='open'""",
        (int(slip["id"]),),
    )
    conn.execute(
        "UPDATE fx_conversion_slips SET status='reversed', reversed_at=?, note=? WHERE id=?",
        (ts, reason, int(slip["id"])),
    )
    conn.commit()
    return {"slip_no": slip["slip_no"], "status": "reversed", "reason": reason}


# ---------------------------------------------------------------------------
# 重开（来源可用范围改变后，按相同业务键开新版本）
# ---------------------------------------------------------------------------

def reopen_slip(conn: sqlite3.Connection, old_slip_ref: str | int,
                new_receipt_no: str, as_of: str,
                note: str | None = None) -> dict:
    """改变实际来源可用范围后重开相同单。

    旧联保留（置 superseded，旧键可查），新联沿用同一 business_key、版本号 +1。
    撤席红冲过的旧联（reversed）也可作为重开基底：重开时改记为 superseded，
    其红冲分录保留，来源本金已解锁，供新联重新消耗。
    """
    old = _slip_row(conn, old_slip_ref)
    if old["status"] == "superseded":
        raise SlipError(f"旧联 {old['slip_no']} 已被新版本取代，不能再作重开基底")
    if old["status"] == "posted":
        reverse_slip(conn, int(old["id"]), "重开相同单：红冲旧来源", as_of)
    if old["status"] == "reversed":
        # 撤席已红冲过，这里仅改状态，不再重复红冲。
        conn.execute(
            "UPDATE fx_conversion_slips SET status='superseded' WHERE id=?",
            (int(old["id"]),),
        )
    elif old["status"] != "posted":
        conn.execute(
            "UPDATE fx_conversion_slips SET status='superseded' WHERE id=?",
            (int(old["id"]),),
        )
    new_version = int(old["version"]) + 1
    created = create_slip(
        conn, new_receipt_no, old["target_course"], old["to_currency"],
        old["rate_date"], as_of,
        note=note or f"重开自 {old['slip_no']}（业务键不变）",
        business_key=old["business_key"],
    )
    conn.execute(
        "UPDATE fx_conversion_slips SET version=? WHERE id=?",
        (new_version, int(created["slip_id"])),
    )
    conn.commit()
    created["version"] = new_version
    created["superseded"] = old["slip_no"]
    return created


# ---------------------------------------------------------------------------
# 查询（旧键 / 赎回号追溯）
# ---------------------------------------------------------------------------

def find_by_business_key(conn: sqlite3.Connection, business_key: str) -> list[dict]:
    """按旧业务键查询：返回该键的全部版本（含已被取代/冲销的旧联）。"""
    rows = conn.execute(
        "SELECT * FROM fx_conversion_slips WHERE business_key=? ORDER BY version, id",
        (business_key,),
    ).fetchall()
    return [dict(r) for r in rows]


def trace_redemption(conn: sqlite3.Connection, redemption_no: str) -> dict:
    """从赎回号追到：到款、名义币段、课题授权、全部折算联及其分录。"""
    receipts = funds.receipts_for_redemption(conn, redemption_no)
    slips = [dict(r) for r in conn.execute(
        "SELECT * FROM fx_conversion_slips WHERE redemption_no=? ORDER BY id",
        (redemption_no,),
    ).fetchall()]
    for s in slips:
        s["lines"] = [dict(r) for r in conn.execute(
            "SELECT * FROM fx_slip_lines WHERE slip_id=?", (s["id"],)
        ).fetchall()]
        s["entries"] = ledger.entries_for_slip(conn, int(s["id"]))
    out = {"redemption_no": redemption_no, "receipts": [], "slips": slips}
    for rec in receipts:
        rid = rec["id"]
        rec_out = dict(rec)
        rec_out["segments"] = [dict(r) for r in conn.execute(
            "SELECT * FROM fx_fund_segments WHERE receipt_id=? ORDER BY seq", (rid,)
        ).fetchall()]
        rec_out["courses"] = [dict(r) for r in conn.execute(
            "SELECT * FROM fx_fund_courses WHERE receipt_id=? ORDER BY id", (rid,)
        ).fetchall()]
        out["receipts"].append(rec_out)
    return out


def get_slip(conn: sqlite3.Connection, slip_ref: str | int) -> dict:
    return dict(_slip_row(conn, slip_ref))


def _decimals(conn: sqlite3.Connection, code: str) -> int:
    return int(conn.execute(
        "SELECT decimals FROM fx_currencies WHERE code=?", (code,)
    ).fetchone()["decimals"])


def describe(slip: dict) -> str:
    return (
        f"{slip['slip_no']} v{slip['version']} [{slip['status']}] "
        f"{slip['redemption_no']} {slip['from_currency']}->{slip['to_currency']} "
        f"course={slip['target_course']} rate_date={slip['rate_date']} "
        f"provisional={bool(slip['provisional'])} key={slip['business_key']}"
    )
