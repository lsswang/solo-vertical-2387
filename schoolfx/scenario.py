"""学校内账跨币种折算的端到端情形（全部虚构币种、虚构数据）。

时间轴（独立模拟货币日历）：

* 2026-12-07 周一：赎回券款到账日；
* 2026-12-08 周二：折算日 D0，甲/乙两张试算表跨天前只剩 **1 个** 总账席位；
  且 XUE->XKE 参照价后补一天（D0 无价，D1 补录）；
* 2026-12-09 周三：D1，参照价补齐，临时结转转折差批结。

两本内部模拟账：

* 样账 ``sample``：诚信核算员登记真正收实的赎回券款；
* 教学账 ``teaching``：另一门课的内部模拟账，跨币种汇总必须凭折算联，
  余额不会“一到便能搬”。
"""

from __future__ import annotations

from . import calendar, funds, fx, ledger, service, slips
from .db import connect
from .money import CASH_DECIMALS, LEDGER_DECIMALS, format_money

D0 = "2026-12-08"          # 折算日（跨天前）
D1 = "2026-12-09"          # 次日，补参照价、转折差
ARRIVAL = "2026-12-07"     # 券款到账日

CCY_XUE = "XUE"            # 学券元（2 位现金精度）
CCY_XKE = "XKE"            # 课壳元（2 位现金精度）
CCY_XLG = "XLG"            # 实验楼记账币（6 位子账精度）

COURSE_MECH = "C-MECH"     # 力学模拟课题
COURSE_FXLAB = "C-FXLAB"   # 汇率沙盘课题

# 1 XUE = 1.234567 XKE（虚构参照价，刻意取 6 位以产生 2/6 位精度尾差；后补到 D0）
RATE_XUE_XKE = "1.234567"
# 1 XKE = 3.123456 XLG（6 位价；XLG 为 6 位子账币，制造 6 位与 2 位现金账尾差）
RATE_XKE_XLG = "3.123456"


# ---------------------------------------------------------------------------
# 基础建账
# ---------------------------------------------------------------------------

def seed_currencies(conn) -> None:
    fx.register_currency(conn, CCY_XUE, "学券元（样账名义币）", CASH_DECIMALS)
    fx.register_currency(conn, CCY_XKE, "课壳元（教学账名义币）", CASH_DECIMALS)
    fx.register_currency(conn, CCY_XLG, "实验楼记账币（6 位子账币）", LEDGER_DECIMALS)


def seed_calendar(conn, seats_on_d0: int = 1) -> None:
    for d in (ARRIVAL, D0, D1):
        calendar.set_business_day(conn, d, True)
    # 两币种在 D0/D1 的签发窗（09:00-16:00）。
    for d in (D0, D1):
        for ccy in (CCY_XUE, CCY_XKE, CCY_XLG):
            calendar.set_currency_window(conn, d, ccy, "09:00", "16:00")
    # 题目：两张表跨天前只剩一个可提交的总账位置。
    calendar.open_seats(conn, D0, seats_on_d0)
    calendar.open_seats(conn, D1, 2)


def seed_rates(conn, *, backfill_xue_xke: bool = True, d0_xue_xke: bool = True) -> None:
    # XKE->XLG 当天有价（D0、D1 分别登记，模拟日历不自动续用）。
    fx.set_rate(conn, CCY_XKE, CCY_XLG, D0, RATE_XKE_XLG,
                recorded_by="rate-desk", recorded_at=f"{D0}T09:30:00")
    fx.set_rate(conn, CCY_XKE, CCY_XLG, D1, RATE_XKE_XLG,
                recorded_by="rate-desk", recorded_at=f"{D1}T09:05:00")
    fx.set_rate(conn, CCY_XUE, CCY_XKE, D1, RATE_XUE_XKE,
                recorded_by="rate-desk", recorded_at=f"{D1}T09:15:00")
    if d0_xue_xke:
        # 默认 D0 当天就有 XUE->XKE 价；后补情形下由 backfill 分支改为次日登记。
        fx.set_rate(conn, CCY_XUE, CCY_XKE, D0, RATE_XUE_XKE,
                    recorded_by="rate-desk", recorded_at=f"{D0}T09:20:00")
    if backfill_xue_xke:
        # 参照价后补一天：D0 的价在 D1 才登记（后补情形下 D0 当天无价）。
        fx.set_rate(conn, CCY_XUE, CCY_XKE, D0, RATE_XUE_XKE,
                    recorded_by="rate-desk", recorded_at=f"{D1}T09:10:00")


def seed_funds(conn) -> dict:
    """两笔同一赎回号的真实到款：先给样账，教学账另记一笔。"""
    # 样账：1000.00 XUE 赎本券款，真实收实，供力学课题。
    sample_id = funds.create_receipt(
        conn, "RC-S-1000", "RDM-2026-1107", "赎回本金", CCY_XUE,
        1000 * 100, f"{ARRIVAL}T10:00:00", "sample",
        courses=[COURSE_MECH], note="样账先收到的可用赎回款",
    )
    # 教学账：800.00 XKE 券息券款，真实收实，供汇率沙盘课题。
    teach_id = funds.create_receipt(
        conn, "RC-T-0800", "RDM-2026-1107", "券息", CCY_XKE,
        800 * 100, f"{ARRIVAL}T11:00:00", "teaching",
        courses=[COURSE_FXLAB], note="教学账内部模拟券款",
    )
    # 一笔尚未收实的券款：任何折算都不得动用。
    pending_id = funds.create_receipt(
        conn, "RC-S-PENDING", "RDM-2026-1108", "赎回本金", CCY_XUE,
        500 * 100, f"{ARRIVAL}T15:00:00", "sample",
        courses=[COURSE_MECH], received=False, unreceived_units=500 * 100,
        note="券款尚未收实，不得成为可搬本金",
    )
    return {"sample": sample_id, "teaching": teach_id, "pending": pending_id}


def new_book(backfill: bool = True, seats_on_d0: int = 1,
             d0_xue_xke: bool = True):
    conn = connect(":memory:")
    seed_currencies(conn)
    seed_calendar(conn, seats_on_d0=seats_on_d0)
    seed_rates(conn, backfill_xue_xke=backfill, d0_xue_xke=d0_xue_xke)
    seed_funds(conn)
    return conn


# ---------------------------------------------------------------------------
# 情形 1：教学账能否跨币种汇总？——不能自动搬，须凭折算联
# ---------------------------------------------------------------------------

def scenario_teaching_requires_slip() -> dict:
    conn = new_book()
    # 到账即查：教学账这笔 XKE 不会自动变成别的币种或别的课题余额。
    avail_mech = funds.availability_report(conn, COURSE_MECH, f"{D0}T10:00:00")
    avail_fxlab = funds.availability_report(conn, COURSE_FXLAB, f"{D0}T10:00:00")
    # 未收实券款对任何课题都不可搬。
    pending_avail = funds.available_units(conn, "RC-S-PENDING", COURSE_MECH,
                                          f"{D0}T10:00:00")
    # 教学账自己的 XKE->XLG 折算联（D0 有价），办成后才在子账形成跨币种汇总。
    ok = service.internal_transfer(
        conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T10:30:00",
        note="教学账正常内部移账，两侧均在签发窗",
    )
    balances = service.course_balances(conn, COURSE_FXLAB)
    return {
        "conn": conn,
        "mech_available_receipts": [r["receipt_no"] for r in avail_mech],
        "fxlab_available_receipts": [r["receipt_no"] for r in avail_fxlab],
        "pending_receipt_usable": pending_avail,
        "transfer": ok,
        "fxlab_balances": balances,
        "integrity": ledger.integrity_report(conn),
        "integrity_ok": ledger.all_balanced(conn),
    }


# ---------------------------------------------------------------------------
# 情形 2（cash.py）：原收款时间相同、用途改掉时的可用性
# ---------------------------------------------------------------------------

def scenario_purpose_swap() -> dict:
    # (a) 用途未改：力学课题可用 1000.00 XUE。
    conn_a = new_book()
    before = funds.available_units(conn_a, "RC-S-1000", COURSE_MECH, f"{D0}T09:30:00")

    # (b) 只改用途：到账时间、金额、款项性质全部不变，课题授权撤掉。
    conn_b = new_book()
    rec_before = funds.get_receipt(conn_b, "RC-S-1000")
    funds.change_purpose(
        conn_b, "RC-S-1000", [COURSE_FXLAB], changed_at=f"{D0}T09:45:00",
        note="用途改掉：从力学课题改拨汇率沙盘；到账事实不动",
    )
    rec_after = funds.get_receipt(conn_b, "RC-S-1000")
    mech_after = funds.available_units(conn_b, "RC-S-1000", COURSE_MECH, f"{D0}T10:00:00")
    fxlab_after = funds.available_units(conn_b, "RC-S-1000", COURSE_FXLAB, f"{D0}T10:00:00")
    # 用途改掉后，力学课题的折算联必须被挡下。
    blocked = None
    try:
        slips.create_slip(conn_b, "RC-S-1000", COURSE_MECH, CCY_XKE,
                          D0, f"{D0}T10:00:00")
    except slips.SlipError as exc:
        blocked = str(exc)
    return {
        "conn_b": conn_b,
        "available_before": before,
        "received_at_unchanged": rec_before["received_at"] == rec_after["received_at"],
        "amount_unchanged": rec_before["amount_units"] == rec_after["amount_units"],
        "nature_unchanged": rec_before["fund_nature"] == rec_after["fund_nature"],
        "mech_available_after": mech_after,
        "fxlab_available_after": fxlab_after,
        "blocked_reason": blocked,
    }


# ---------------------------------------------------------------------------
# 情形 3：参照价后补一天 -> 跨日未确认，次日转折差
# ---------------------------------------------------------------------------

def scenario_rate_backfill() -> dict:
    # 先建一本 D0 当天没有 XUE->XKE 价的账（也不预先补录）。
    conn = new_book(backfill=False, d0_xue_xke=False)
    # 让 XKE->XLG 的 D0 价也后补：移除默认 D0 价，D1 再补录。
    conn.execute("DELETE FROM fx_rates WHERE from_currency='XKE' AND to_currency='XLG' "
                 "AND rate_date=?", (D0,))
    conn.commit()
    # D0 当天 XUE->XKE 无价：开联即 rate_pending。
    created = slips.create_slip(
        conn, "RC-S-1000", COURSE_MECH, CCY_XKE, D0, f"{D0}T10:00:00",
        note="参照价后补，先挂跨日未确认",
    )
    held = slips.hold_pending(conn, created["slip_id"], f"{D0}T10:05:00")
    unconfirmed_before = ledger.account_balance(conn, COURSE_MECH, "unconfirmed")

    # 第二条待价联：教学账 XKE -> 6 位子账币 XLG，同样后补一天，
    # 次日转折差时会因 6 位/2 位精度差产生非零换算差额。
    created_xlg = slips.create_slip(
        conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T10:10:00",
        note="XKE->XLG 参照价后补，挂跨日未确认",
    )
    slips.hold_pending(conn, created_xlg["slip_id"], f"{D0}T10:15:00")

    # D1 补录两条参照价（所属日 D0，登记时刻 D1）。
    fx.set_rate(conn, CCY_XUE, CCY_XKE, D0, RATE_XUE_XKE,
                recorded_by="rate-desk", recorded_at=f"{D1}T09:10:00")
    fx.set_rate(conn, CCY_XKE, CCY_XLG, D0, RATE_XKE_XLG,
                recorded_by="rate-desk", recorded_at=f"{D1}T09:12:00")
    backfills = fx.backfills(conn)
    settled = slips.settle_pending(conn, created["slip_id"], f"{D1}T10:00:00",
                                   seat_id=calendar.available_seat(conn, D1)["id"])
    settled_xlg = slips.settle_pending(conn, created_xlg["slip_id"], f"{D1}T10:30:00",
                                       seat_id=calendar.available_seat(conn, D1)["id"])
    return {
        "conn": conn,
        "created": created,
        "created_xlg": created_xlg,
        "held": held,
        "unconfirmed_before": unconfirmed_before,
        "backfills": backfills,
        "settled": settled,
        "settled_xlg": settled_xlg,
        "balances": service.course_balances(conn, COURSE_MECH),
        "fxlab_balances": service.course_balances(conn, COURSE_FXLAB),
        "integrity": ledger.integrity_report(conn),
        "integrity_ok": ledger.all_balanced(conn),
    }


# ---------------------------------------------------------------------------
# 情形 4：撤席（来源不变）+ 重开相同单（改变来源可用范围，旧键可查）
# ---------------------------------------------------------------------------

def scenario_withdraw_and_reopen() -> dict:
    conn = new_book(backfill=False)  # 这里用当天有价的 XKE->XLG，避免待价干扰
    transfer = service.internal_transfer(
        conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T11:00:00",
    )
    slip_no = transfer["slip"]["slip_no"]
    bkey = transfer["slip"]["business_key"]
    seat_id = transfer["posting"] and conn.execute(
        "SELECT seat_id FROM fx_conversion_slips WHERE slip_no=?", (slip_no,)
    ).fetchone()["seat_id"]
    # 来源不变，撤下总账管理员对 D0 的执行席 -> 红冲，本金解锁。
    withdrawal = service.withdraw_execution_seat(
        conn, int(seat_id), "模拟日历调整：撤下 D0 执行席", f"{D0}T14:00:00"
    )
    reversed_slip = slips.get_slip(conn, slip_no)
    # 来源本金解锁后，改变实际来源可用范围（把样账 XUE 授权给汇率沙盘），重开相同单。
    funds.grant_course(conn, "RC-S-1000", COURSE_FXLAB, f"{D0}T14:30:00")
    fx.set_rate(conn, CCY_XUE, CCY_XLG, D0, "3.875",
                recorded_by="rate-desk", recorded_at=f"{D0}T14:35:00")
    reopened = service.reopen_with_new_source(
        conn, slip_no, "RC-S-1000", f"{D0}T15:00:00",
        note="来源可用范围改变：改用样账 XUE 重开同一业务键",
    )
    old_versions = slips.find_by_business_key(conn, bkey)
    return {
        "conn": conn,
        "original": transfer,
        "withdrawal": withdrawal,
        "reversed_status": reversed_slip["status"],
        "reopened": reopened,
        "business_key": bkey,
        "versions_by_old_key": [
            {"slip_no": v["slip_no"], "version": v["version"], "status": v["status"]}
            for v in old_versions
        ],
        "integrity": ledger.integrity_report(conn),
        "integrity_ok": ledger.all_balanced(conn),
    }


# ---------------------------------------------------------------------------
# 情形 5：正常内部移账，两侧都在签发窗
# ---------------------------------------------------------------------------

def scenario_happy_internal_transfer() -> dict:
    # 窗内：两侧币种都在 09:00-16:00 签发窗，正常办成一笔。
    conn = new_book(backfill=False)
    ok = service.internal_transfer(
        conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T10:30:00",
    )
    # 窗外：另起一本账，把 XLG 的窗推迟到 13:00，10:45 移账必须被拒。
    conn2 = new_book(backfill=False)
    calendar.set_currency_window(conn2, D0, CCY_XLG, "13:00", "16:00")
    rejected = None
    try:
        service.internal_transfer(
            conn2, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T10:45:00",
        )
    except service.ServiceError as exc:
        rejected = str(exc)
    rejected_slip = conn2.execute(
        "SELECT status FROM fx_conversion_slips ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {
        "conn": conn,
        "ok": ok,
        "rejected_outside_window": rejected,
        "rejected_slip_status": rejected_slip["status"] if rejected_slip else None,
        "integrity": ledger.integrity_report(conn),
        "integrity_ok": ledger.all_balanced(conn),
    }


# ---------------------------------------------------------------------------
# 情形 6：A/B 两张试算表，跨天前只剩 1 个席位
#
# 落地路径甲（临时结转 -> 次日转折差）：
#   甲表已盖章，先占今日唯一席位暂结；乙表晚班资料才齐，今日无席位只能排队。
#   次日补价后甲转折差批结，只核销临时占位，不新增初始资本。
# 同时给出路径乙（齐备批结）的对照：多放一个席位、等资料齐备一次批结。
# ---------------------------------------------------------------------------

def scenario_ab_one_slot_provisional() -> dict:
    # D0 当天 XUE->XKE 参照价缺失（后补），跨天前仅 1 个席位。
    conn = new_book(seats_on_d0=1, backfill=False, d0_xue_xke=False)
    dashboard_d0_before = service.slot_dashboard(conn, D0)

    # 甲表已盖章：受理临时结转，占去今日唯一席位。
    jia = service.provisional_carry(
        conn, "RC-S-1000", COURSE_MECH, CCY_XKE, D0, f"{D0}T15:30:00",
        note="甲试算表已盖章，按签表时点暂结",
    )
    dashboard_d0_after_jia = service.slot_dashboard(conn, D0)

    # 乙表晚班资料才齐：今日 0 席位，临时结转不被受理。
    yi_blocked = None
    try:
        service.provisional_carry(
            conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T18:30:00",
            note="乙试算表晚班齐料",
        )
    except service.ServiceError as exc:
        yi_blocked = str(exc)

    # 同一入款在次日不得再记一笔初始资本：占位唯一约束挡住第二次结转。
    duplicate_blocked = None
    try:
        conn.execute(
            """INSERT INTO fx_provisional_carry(slip_id, receipt_id, course_code,
                   currency, provisional_units, seat_date, created_at)
               SELECT id, source_receipt_id, target_course, from_currency,
                      from_amount_units, rate_date, created_at
               FROM fx_conversion_slips WHERE slip_no=?""",
            (jia["slip"]["slip_no"],),
        )
        conn.commit()
    except Exception as exc:  # sqlite3.IntegrityError
        duplicate_blocked = type(exc).__name__
        conn.rollback()

    # 次日补价后转折差批结（核销占位，不新增初始资本）。
    fx.set_rate(conn, CCY_XUE, CCY_XKE, D0, RATE_XUE_XKE,
                recorded_by="rate-desk", recorded_at=f"{D1}T09:10:00")
    settled = service.settle_carry_next_day(conn, jia["slip"]["slip_no"],
                                            f"{D1}T10:15:00")
    # 乙表次日资料齐备，获得 D1 席位正常批结。
    yi_next_day = service.internal_transfer(
        conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D1, f"{D1}T11:00:00",
        note="乙表次日齐备批结",
    )
    trace = slips.trace_redemption(conn, "RDM-2026-1107")
    return {
        "conn": conn,
        "d0_before": dashboard_d0_before,
        "jia": jia,
        "d0_after_jia": dashboard_d0_after_jia,
        "yi_blocked_today": yi_blocked,
        "duplicate_initial_capital_blocked": duplicate_blocked,
        "jia_settled_next_day": settled,
        "yi_next_day": yi_next_day,
        "mech_balances": service.course_balances(conn, COURSE_MECH),
        "fxlab_balances": service.course_balances(conn, COURSE_FXLAB),
        "trace": trace,
        "integrity": ledger.integrity_report(conn),
        "integrity_ok": ledger.all_balanced(conn),
    }


def scenario_ab_batched_approve() -> dict:
    """路径乙对照：跨天前多预留席位并等双币种时点齐备，一次批结。"""
    conn = new_book(seats_on_d0=2)
    # 提前把后补的参照价在 D0 窗内补齐，模拟“双币种时点齐备”。
    fx.set_rate(conn, CCY_XUE, CCY_XKE, D0, RATE_XUE_XKE,
                recorded_by="rate-desk", recorded_at=f"{D0}T13:00:00")
    jia = service.batched_approve(
        conn, "RC-S-1000", COURSE_MECH, CCY_XKE, D0, f"{D0}T15:30:00",
    )
    yi = service.batched_approve(
        conn, "RC-T-0800", COURSE_FXLAB, CCY_XLG, D0, f"{D0}T15:45:00",
    )
    return {
        "conn": conn,
        "jia": jia,
        "yi": yi,
        "integrity": ledger.integrity_report(conn),
        "integrity_ok": ledger.all_balanced(conn),
    }


# ---------------------------------------------------------------------------
# 控制台报告
# ---------------------------------------------------------------------------

def _line(title: str) -> None:
    print("\n" + "=" * 74)
    print(title)
    print("=" * 74)


def print_main() -> None:
    print("学校内账跨币种折算台 —— 全部为虚构币种 XUE/XKE/XLG 与虚构数据")

    _line("情形1 教学账跨币种汇总：余额不会自动搬，须凭折算联")
    r1 = scenario_teaching_requires_slip()
    print(f"  力学课题在 D0 上午可见到款: {r1['mech_available_receipts']}")
    print(f"  汇率沙盘课题可见到款      : {r1['fxlab_available_receipts']}")
    print(f"  未收实券款可搬本金(必须0) : {r1['pending_receipt_usable']}")
    print(f"  正常内部移账折算联        : {r1['transfer']['slip']['slip_no']} "
          f"状态={r1['transfer']['posting']['status']}")
    print(f"  分录完整性                : {r1['integrity_ok']}（跨币种单币种借贷不等属正常）")

    _line("情形2 cash.py：收款时间相同、用途改掉 -> 可用性变化")
    r2 = scenario_purpose_swap()
    print(f"  改用途前力学课题可用      : {r2['available_before']} 最小单位")
    print(f"  到账时间不变/金额不变/性质不变: "
          f"{r2['received_at_unchanged']}/{r2['amount_unchanged']}/{r2['nature_unchanged']}")
    print(f"  改用途后力学课题可用(必须0): {r2['mech_available_after']}")
    print(f"  改用途后汇率沙盘可用      : {r2['fxlab_available_after']}")
    print(f"  力学折算联被挡下          : {r2['blocked_reason']}")

    _line("情形3 参照价后补一天：跨日未确认 -> 次日转折差")
    r3 = scenario_rate_backfill()
    print(f"  D0 开联状态              : {r3['created']['status']} "
          f"rate_pending={r3['created']['rate_pending']}（XUE->XKE）；"
          f"{r3['created_xlg']['status']}（XKE->XLG）")
    print(f"  补录留痕条数             : {len(r3['backfills'])}（两条参照价均次日补录）")
    print(f"  次日 XKE 批结换算差额    : {r3['settled']['rounding_text']}")
    print(f"  次日 XLG 批结换算差额    : {r3['settled_xlg']['rounding_text']} "
          f"（6 位子账 vs 2 位现金账，尾差非零）")
    print(f"  分录完整性                : {r3['integrity_ok']}")

    _line("情形4 撤席(来源不变) + 改变来源范围重开相同单(旧键可查)")
    r4 = scenario_withdraw_and_reopen()
    print(f"  撤席后旧联状态           : {r4['reversed_status']}")
    print(f"  重开新联                 : {r4['reopened']['slip_no']} "
          f"v{r4['reopened']['version']} 业务键不变")
    for v in r4["versions_by_old_key"]:
        print(f"    旧键可查 -> {v['slip_no']} v{v['version']} [{v['status']}]")
    print(f"  分录完整性/红冲净额归零   : {r4['integrity_ok']} / {ledger.reversal_nets_zero(r4['conn'])}")

    _line("情形5 正常内部移账：两侧都在签发窗；窗外被拒")
    r5 = scenario_happy_internal_transfer()
    print(f"  窗内移账                 : {r5['ok']['slip']['slip_no']} "
          f"[{r5['ok']['posting']['status']}]")
    print(f"  窗外移账被拒             : {r5['rejected_outside_window']}")
    print(f"  被拒联留痕状态           : {r5['rejected_slip_status']}")

    _line("情形6 A/B 两表跨天前只剩 1 席位（落地：甲临时结转，次日转折差）")
    r6 = scenario_ab_one_slot_provisional()
    print(f"  D0 席位(受理前)          : {r6['d0_before']['open']} 个可提交")
    print(f"  甲表占去今日席位         :  seat {r6['jia']['seat_no']} "
          f"模式={r6['jia']['mode']} 联={r6['jia']['slip']['slip_no']}")
    print(f"  D0 席位(甲占后)          : open={r6['d0_after_jia']['open']}")
    print(f"  乙表今日被拒(排队)       : {r6['yi_blocked_today']}")
    print(f"  重复初始资本被挡         : {r6['duplicate_initial_capital_blocked']}")
    print(f"  次日甲转折差批结         : {r6['jia_settled_next_day']['posting']['status']} "
          f"新增初始资本={r6['jia_settled_next_day']['new_initial_capital']}")
    print(f"  乙表次日齐备批结         : {r6['yi_next_day']['slip']['slip_no']} "
          f"[{r6['yi_next_day']['posting']['status']}]")
    print(f"  赎回号 RDM-2026-1107 可追到折算联 {len(r6['trace']['slips'])} 张、"
          f"到款 {len(r6['trace']['receipts'])} 笔")
    print(f"  分录完整性                : {r6['integrity_ok']}")

    _line("情形6对照 路径乙：双币种时点齐备一次批结（不占临时席位）")
    r7 = scenario_ab_batched_approve()
    print(f"  甲批结: {r7['jia']['slip']['slip_no']} [{r7['jia']['posting']['status']}]")
    print(f"  乙批结: {r7['yi']['slip']['slip_no']} [{r7['yi']['posting']['status']}]")
    print(f"  分录完整性: {r7['integrity_ok']}")


if __name__ == "__main__":
    print_main()
