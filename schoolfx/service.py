"""总账管理员编排层。

在折算联原语之上实现“一个可提交的总账位置”的资源约束与两条正常日路径：

* 资源：每个折算日有限的轧账席位，先到先占，撤席可回收/红冲；
* 路径甲（临时结转）：甲表已盖章先占今日席位暂结，挂临时结转+跨日未确认，
  次日参照价补齐后转折差批结；乙表资料晚到，今日无席位只能排队；
* 路径乙（齐备批结）：等双币种时点齐备后一次批结，不占临时席位；
* 防重：临时结转占位按 (到款, 课题) 唯一，次日转折差只核销占位，
  同一入款绝不会再生成一笔新的初始资本。
"""

from __future__ import annotations

import sqlite3

from . import calendar, funds, ledger, slips
from .db import day_of, norm_dt, now_iso
from .fx import get_rate
from .money import format_money


class ServiceError(ValueError):
    """总账编排规则被违反时抛出。"""


# ---------------------------------------------------------------------------
# 内部移账：两侧都在签发窗的正常一笔
# ---------------------------------------------------------------------------

def internal_transfer(conn: sqlite3.Connection, receipt_no: str, course_code: str,
                      to_currency: str, rate_date: str, as_of: str,
                      note: str | None = None) -> dict:
    """正常办成一笔明确两侧都在签发窗内的内部移账。"""
    t = norm_dt(as_of)
    rday = day_of(rate_date)
    if not calendar.is_business_day(conn, rday):
        raise ServiceError(f"{rday} 非营业日")
    created = slips.create_slip(
        conn, receipt_no, course_code, to_currency, rday, t, note=note
    )
    # 硬条件：两侧币种都在各自签发窗内。
    if not calendar.both_windows_open(conn, t, created["from_ccy"], to_currency):
        conn.execute(
            "UPDATE fx_conversion_slips SET status='rejected', note=? WHERE id=?",
            (f"两侧币种未同时在签发窗内 @ {t}", int(created["slip_id"])),
        )
        conn.commit()
        raise ServiceError(f"内部移账被拒：{created['from_ccy']}/{to_currency} 未同时开窗")
    if created["rate_pending"]:
        raise ServiceError("参照价后补：应走临时结转路径，而不是直接内部移账")
    seat = calendar.available_seat(conn, rday)
    if seat is None:
        raise ServiceError(f"{rday} 已无可提交的总账席位")
    posted = slips.post_slip(conn, created["slip_id"], t, seat_id=int(seat["id"]))
    return {"slip": created, "posting": posted, "seat_no": int(seat["seat_no"])}


# ---------------------------------------------------------------------------
# 路径甲：临时结转（占今日席位）+ 次日转折差
# ---------------------------------------------------------------------------

def provisional_carry(conn: sqlite3.Connection, receipt_no: str, course_code: str,
                      to_currency: str, rate_date: str, as_of: str,
                      note: str | None = None) -> dict:
    """按签表时点暂结：占用今日一个席位，挂临时结转与跨日未确认。

    返回里明确“谁占去了今日席位”——就是本折算联。
    """
    t = norm_dt(as_of)
    rday = day_of(rate_date)
    seat = calendar.available_seat(conn, rday)
    if seat is None:
        raise ServiceError(
            f"{rday} 只剩 0 个可提交总账席位，临时结转不被受理（资料晚到者排队）"
        )
    created = slips.create_slip(
        conn, receipt_no, course_code, to_currency, rday, t,
        provisional=True, note=note,
    )
    if not created["rate_pending"]:
        # 参照价已齐：直接正常过账，无需临时结转。
        posted = slips.post_slip(conn, created["slip_id"], t, seat_id=int(seat["id"]))
        return {"mode": "direct", "slip": created, "posting": posted,
                "seat_no": int(seat["seat_no"])}

    held = slips.hold_pending(conn, created["slip_id"], t, seat_id=int(seat["id"]))
    # 临时结转占位：(到款, 课题, open) 唯一，次日据此核销，防止重复初始资本。
    rec = slips._receipt(conn, receipt_no)
    try:
        conn.execute(
            """INSERT INTO fx_provisional_carry(slip_id, receipt_id, course_code,
                   currency, provisional_units, seat_date, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (int(created["slip_id"]), int(rec["id"]), course_code,
             created["from_ccy"], int(rec["amount_units"]) - int(rec["unreceived_units"]),
             rday, t),
        )
    except sqlite3.IntegrityError as exc:
        raise ServiceError(
            f"到款 {receipt_no} 对课题 {course_code} 已有未了结临时结转，"
            "次日不得再记一笔初始资本"
        ) from exc
    conn.commit()
    return {"mode": "provisional", "slip": created, "hold": held,
            "seat_no": int(seat["seat_no"]),
            "occupies_today_slot": True}


def settle_carry_next_day(conn: sqlite3.Connection, pending_slip_ref: str | int,
                          settled_at: str) -> dict:
    """次日参照价补齐后转折差：核销临时占位，正式批结，不新增初始资本。"""
    t = norm_dt(settled_at)
    slip = slips.get_slip(conn, pending_slip_ref)
    carry = conn.execute(
        "SELECT * FROM fx_provisional_carry WHERE slip_id=? AND status='open'",
        (int(slip["id"]),),
    ).fetchone()
    if carry is None:
        raise ServiceError("没有待核销的临时结转占位（可能已结算，谨防重复初始资本）")
    seat = calendar.available_seat(conn, t)
    if seat is None:
        raise ServiceError(f"{day_of(t)} 无席位承接折差批结")
    res = slips.settle_pending(conn, int(slip["id"]), t, seat_id=int(seat["id"]))
    conn.commit()
    return {"mode": "settled", "slip_no": slip["slip_no"], "posting": res,
            "carry_settled": True, "new_initial_capital": False,
            "seat_no": int(seat["seat_no"])}


# ---------------------------------------------------------------------------
# 路径乙：双币种时点齐备后一次批结（不占临时席位）
# ---------------------------------------------------------------------------

def batched_approve(conn: sqlite3.Connection, receipt_no: str, course_code: str,
                    to_currency: str, rate_date: str, approve_at: str,
                    note: str | None = None) -> dict:
    """等双币种时点与参照价齐备后批结；当天直接正式过账。"""
    t = norm_dt(approve_at)
    rday = day_of(rate_date)
    if get_rate(conn, _nominal(conn, receipt_no, t), to_currency, rday) is None:
        raise ServiceError("双币种时点未齐备（参照价缺失），不能批结，请走临时结转或等待")
    return internal_transfer(conn, receipt_no, course_code, to_currency,
                             rday, t, note=note or "双币种时点齐备批结")


def _nominal(conn: sqlite3.Connection, receipt_no: str, as_of: str) -> str:
    rec = slips._receipt(conn, receipt_no)
    return funds.active_segment(conn, int(rec["id"]), as_of)["currency"]


# ---------------------------------------------------------------------------
# 撤席（来源不变，撤下总账管理员对某折算日的执行席）
# ---------------------------------------------------------------------------

def withdraw_execution_seat(conn: sqlite3.Connection, seat_id: int, reason: str,
                            withdrawn_at: str | None = None) -> dict:
    ts = norm_dt(withdrawn_at or now_iso())
    seat = conn.execute("SELECT * FROM fx_gl_seats WHERE id=?", (seat_id,)).fetchone()
    if seat is None:
        raise ServiceError(f"未知席位 {seat_id}")
    if seat["status"] == "withdrawn":
        raise ServiceError("席位已撤下")
    reversed_slip = None
    if seat["slip_id"] is not None:
        # 来源不变：仅因撤席而红冲该联，到款本身的授权与金额完全不动。
        reversed_slip = slips.reverse_slip(
            conn, int(seat["slip_id"]), reason, ts
        )
    else:
        calendar.withdraw_seat(conn, seat_id, reason, ts)
    return {"seat_id": seat_id, "seat_date": seat["seat_date"],
            "seat_no": int(seat["seat_no"]), "reversed_slip": reversed_slip}


# ---------------------------------------------------------------------------
# 重开：改变实际来源可用范围后，按相同单重开
# ---------------------------------------------------------------------------

def reopen_with_new_source(conn: sqlite3.Connection, old_slip_ref: str | int,
                           new_receipt_no: str, as_of: str,
                           note: str | None = None) -> dict:
    return slips.reopen_slip(conn, old_slip_ref, new_receipt_no,
                             norm_dt(as_of), note=note)


# ---------------------------------------------------------------------------
# 报表
# ---------------------------------------------------------------------------

def slot_dashboard(conn: sqlite3.Connection, day: str) -> dict:
    seats = calendar.seat_report(conn, day)
    return {
        "day": day_of(day),
        "total": len(seats),
        "open": sum(1 for s in seats if s["status"] == "open"),
        "occupied": sum(1 for s in seats if s["status"] == "occupied"),
        "withdrawn": sum(1 for s in seats if s["status"] == "withdrawn"),
        "seats": seats,
    }


def course_balances(conn: sqlite3.Connection, course_code: str) -> dict:
    return {acct: ledger.account_balance(conn, course_code, acct)
            for acct in ledger.ACCOUNTS}
