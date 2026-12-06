"""学校内账跨币种折算台的行为测试（stdlib unittest，全部虚构币种/数据）。"""

from __future__ import annotations

import os
import tempfile
import unittest

from schoolfx import calendar, funds, fx, ledger, service, slips
from schoolfx.db import connect
from schoolfx.money import convert, parse_rate, quantize, split_precision
from schoolfx.scenario import (
    ARRIVAL,
    CCY_XKE,
    CCY_XLG,
    CCY_XUE,
    COURSE_FXLAB,
    COURSE_MECH,
    D0,
    D1,
    RATE_XKE_XLG,
    RATE_XUE_XKE,
    new_book,
    scenario_ab_batched_approve,
    scenario_ab_one_slot_provisional,
    scenario_happy_internal_transfer,
    scenario_purpose_swap,
    scenario_rate_backfill,
    scenario_teaching_requires_slip,
    scenario_withdraw_and_reopen,
    seed_calendar,
    seed_currencies,
    seed_funds,
    seed_rates,
)


class MoneyAndRateTests(unittest.TestCase):
    def test_parse_rate_integer_ratio(self):
        self.assertEqual(parse_rate("1.25"), (125, 100))
        self.assertEqual(parse_rate("3.123456"), (3123456, 1_000_000))

    def test_convert_uses_integer_math_and_rounds_half_up(self):
        # 1000.00 XUE * 1.234567 -> XKE（均 2 位）。
        num, den = parse_rate(RATE_XUE_XKE)
        self.assertEqual(convert(1000 * 100, num, den, 2, 2), 123457)  # 1234.57

    def test_quantize_and_split_precision_rounding_tail(self):
        # 1.234567（6 位）降到 2 位：1.23（第三位 4 舍去）；升位补零。
        self.assertEqual(quantize(1234567, 6, 2), 123)
        self.assertEqual(quantize(123, 2, 6), 123_0000)
        # 场景真实值：800 XKE * 3.123456 = 2498.764800 XLG（6 位单位 2498764800）。
        # 现金账按 2 位记 2498.76（2 位单位 249876），子账保留 6 位，尾差 0.004800。
        cash, led, tail = split_precision(2498_764800, 6)
        self.assertEqual(led, 2498_764800)
        self.assertEqual(cash, 249876)
        self.assertEqual(tail, 4800)
        # 不变量：现金账额升到 6 位 + 尾差 = 子账额。
        self.assertEqual(quantize(cash, 2, 6) + tail, led)


class AvailabilityTests(unittest.TestCase):
    def setUp(self):
        self.conn = new_book()

    def test_unreceived_receipt_is_never_moveable(self):
        for course in (COURSE_MECH, COURSE_FXLAB):
            self.assertEqual(
                funds.available_units(self.conn, "RC-S-PENDING", course, f"{D0}T10:00:00"),
                0,
            )
        with self.assertRaises(slips.SlipError):
            slips.create_slip(self.conn, "RC-S-PENDING", COURSE_MECH,
                              CCY_XKE, D0, f"{D0}T10:00:00")

    def test_purpose_swap_keeps_arrival_fact_but_moves_availability(self):
        r = scenario_purpose_swap()
        self.assertTrue(r["received_at_unchanged"])
        self.assertTrue(r["amount_unchanged"])
        self.assertTrue(r["nature_unchanged"])
        self.assertEqual(r["mech_available_after"], 0)
        self.assertEqual(r["fxlab_available_after"], 1000 * 100)
        self.assertIn("不供课题", r["blocked_reason"])

    def test_cannot_use_before_arrival_time(self):
        self.assertEqual(
            funds.available_units(self.conn, "RC-S-1000", COURSE_MECH,
                                  f"{ARRIVAL}T09:00:00"),
            0,
        )

    def test_locked_principal_reduces_availability(self):
        before = funds.available_units(self.conn, "RC-T-0800", COURSE_FXLAB,
                                       f"{D0}T10:00:00")
        service.internal_transfer(self.conn, "RC-T-0800", COURSE_FXLAB,
                                  CCY_XLG, D0, f"{D0}T10:30:00")
        after = funds.available_units(self.conn, "RC-T-0800", COURSE_FXLAB,
                                      f"{D0}T11:00:00")
        self.assertEqual(before - after, 800 * 100)
        self.assertEqual(after, 0)


class WindowAndSeatTests(unittest.TestCase):
    def test_transfer_requires_both_windows_open(self):
        r = scenario_happy_internal_transfer()
        self.assertEqual(r["ok"]["posting"]["status"], "posted")
        self.assertIn("未同时开窗", r["rejected_outside_window"])
        self.assertEqual(r["rejected_slip_status"], "rejected")

    def test_single_slot_is_consumed_by_first_accepted_sheet(self):
        r = scenario_ab_one_slot_provisional()
        self.assertEqual(r["d0_before"]["open"], 1)
        self.assertEqual(r["d0_after_jia"]["open"], 0)
        self.assertTrue(r["jia"]["occupies_today_slot"])
        self.assertIn("0 个可提交总账席位", r["yi_blocked_today"])


class BackfillAndCarryTests(unittest.TestCase):
    def test_rate_backfill_creates_unconfirmed_then_settles_with_diff(self):
        r = scenario_rate_backfill()
        self.assertEqual(r["created"]["status"], "rate_pending")
        self.assertEqual(len(r["backfills"]), 2)
        # 6 位子账币 XLG 出现非零换算尾差，XKE（同为 2 位）尾差为 0。
        self.assertNotEqual(r["settled_xlg"]["rounding_units"], 0)
        self.assertEqual(r["settled"]["rounding_units"], 0)
        self.assertEqual(r["settled_xlg"]["status"], "posted")
        self.assertTrue(ledger.all_balanced(r["conn"]))

    def test_provisional_carry_settles_without_new_initial_capital(self):
        r = scenario_ab_one_slot_provisional()
        self.assertEqual(r["duplicate_initial_capital_blocked"], "IntegrityError")
        self.assertFalse(r["jia_settled_next_day"]["new_initial_capital"])
        self.assertTrue(r["jia_settled_next_day"]["carry_settled"])
        # 次日未确认账已被红冲清零。
        unconf = ledger.account_balance(r["conn"], COURSE_MECH, "unconfirmed")
        self.assertTrue(all(v["net_units"] == 0 for v in unconf.values()))

    def test_batched_approve_path_posts_both_when_ready(self):
        r = scenario_ab_batched_approve()
        self.assertEqual(r["jia"]["posting"]["status"], "posted")
        self.assertEqual(r["yi"]["posting"]["status"], "posted")
        self.assertTrue(ledger.all_balanced(r["conn"]))


class WithdrawReopenTests(unittest.TestCase):
    def test_withdraw_reverses_and_reopen_keeps_business_key_queryable(self):
        r = scenario_withdraw_and_reopen()
        self.assertEqual(r["reversed_status"], "reversed")
        self.assertEqual(r["reopened"]["version"], 2)
        self.assertEqual(r["reopened"]["business_key"], r["business_key"])
        statuses = {v["status"] for v in r["versions_by_old_key"]}
        self.assertIn("superseded", statuses)
        self.assertTrue(ledger.reversal_nets_zero(r["conn"]))
        self.assertTrue(ledger.all_balanced(r["conn"]))

        # 重开联可在 D1 正式过账；过账后旧键仍能查到两个版本。
        seat = calendar.available_seat(r["conn"], D1)
        slips.post_slip(r["conn"], r["reopened"]["slip_no"],
                        f"{D1}T11:30:00", seat_id=seat["id"])
        versions = slips.find_by_business_key(r["conn"], r["business_key"])
        self.assertEqual([v["version"] for v in versions], [1, 2])
        self.assertEqual(versions[-1]["status"], "posted")
        self.assertTrue(ledger.all_balanced(r["conn"]))

    def test_withdraw_empty_seat_does_not_touch_source(self):
        conn = new_book()
        seats = calendar.seat_report(conn, D0)
        open_seat = next(s for s in seats if s["status"] == "open")
        out = service.withdraw_execution_seat(conn, open_seat["id"], "空席位撤回测试",
                                              f"{D0}T12:00:00")
        self.assertIsNone(out["reversed_slip"])
        # 到款可用性完全不受影响。
        self.assertEqual(
            funds.available_units(conn, "RC-S-1000", COURSE_MECH, f"{D0}T12:30:00"),
            1000 * 100,
        )


class RedemptionTraceTests(unittest.TestCase):
    def test_trace_from_redemption_number_covers_receipts_and_slips(self):
        r = scenario_ab_one_slot_provisional()
        trace = slips.trace_redemption(r["conn"], "RDM-2026-1107")
        self.assertEqual({x["receipt_no"] for x in trace["receipts"]},
                         {"RC-S-1000", "RC-T-0800"})
        # 每张折算联都带赎回号、逐行消耗与分录。
        for slip in trace["slips"]:
            self.assertEqual(slip["redemption_no"], "RDM-2026-1107")
            self.assertTrue(slip["lines"])
        self.assertGreaterEqual(len(trace["slips"]), 2)

    def test_receipt_carries_nature_courses_and_nominal_segments(self):
        conn = new_book()
        rec = funds.get_receipt(conn, "RC-S-1000")
        self.assertEqual(rec["fund_nature"], "赎回本金")
        self.assertIn(COURSE_MECH, funds.active_courses(conn, "RC-S-1000"))
        seg = funds.active_segment(conn, "RC-S-1000", f"{D0}T10:00:00")
        self.assertEqual(seg["currency"], CCY_XUE)


class IdempotencyAndPersistenceTests(unittest.TestCase):
    def test_reposting_same_slip_does_not_double_entry(self):
        conn = new_book(backfill=False)
        out = service.internal_transfer(conn, "RC-T-0800", COURSE_FXLAB,
                                        CCY_XLG, D0, f"{D0}T10:30:00")
        slip_id = out["slip"]["slip_id"]
        before = conn.execute("SELECT COUNT(*) AS n FROM fx_ledger_entries").fetchone()["n"]
        # 用同一幂等键再登记，必须返回旧分录而非新增。
        ledger.post_entry(conn, COURSE_FXLAB, "target-balance", CCY_XLG, 6,
                          f"{out['slip']['slip_no']}:tgt:{COURSE_FXLAB}",
                          f"{D0}T10:30:00", debit_units=1)
        after = conn.execute("SELECT COUNT(*) AS n FROM fx_ledger_entries").fetchone()["n"]
        self.assertEqual(before, after)
        self.assertTrue(ledger.all_balanced(conn))

    def test_persistence_reload_keeps_old_key_and_balances(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "schoolfx.sqlite")
            conn = connect(path)
            seed_currencies(conn)
            seed_calendar(conn)
            seed_rates(conn)
            seed_funds(conn)
            out = service.internal_transfer(conn, "RC-T-0800", COURSE_FXLAB,
                                            CCY_XLG, D0, f"{D0}T10:30:00")
            bkey = out["slip"]["business_key"]
            conn.commit()
            conn.close()

            conn2 = connect(path)
            versions = slips.find_by_business_key(conn2, bkey)
            self.assertEqual(len(versions), 1)
            self.assertEqual(versions[0]["slip_no"], out["slip"]["slip_no"])
            self.assertTrue(ledger.all_balanced(conn2))
            # 重载后余额仍可查，且不会因重放翻倍。
            bal = ledger.account_balance(conn2, COURSE_FXLAB, "target-balance")
            self.assertIn(CCY_XLG, bal)


if __name__ == "__main__":
    unittest.main(verbosity=2)
