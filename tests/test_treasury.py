"""Behavioural tests for the treasury exercise (stdlib unittest)."""

from __future__ import annotations

import os
import tempfile
import unittest

from treasury import bonds, pension
from treasury.db import connect, money
from treasury.scenario import (
    TOMORROW,
    TODAY,
    VAL,
    redeem_named_two_batches,
    scenario_amendment,
    scenario_cross_day,
    scenario_cross_day_full_targeted,
    scenario_happy_path,
    scenario_new_entry,
    scenario_reload,
    scenario_restriction_swap,
    seed_bonds,
    seed_pensions,
)


class BondCallTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        seed_bonds(self.conn)

    def test_only_named_serials_are_called(self):
        redeem_named_two_batches(self.conn)
        rep = bonds.announcement_report(self.conn, "CALL-2026-01")
        called = {b["serial"] for b in rep["bonds"] if b["status"] == "redeemed"}
        self.assertEqual(called, {"A-1", "A-3"})
        # Same-face neighbours are untouched.
        for serial in ("A-2", "A-4"):
            row = self.conn.execute(
                "SELECT status FROM bonds b JOIN series s ON s.id=b.series_id "
                "WHERE s.code='SF26' AND b.serial=?", (serial,)
            ).fetchone()
            self.assertEqual(row["status"], "outstanding")

    def test_batch_receipt_does_not_pay_whole_coupon_period(self):
        # First batch only covers A-1. A-3 must remain unpaid until its own batch.
        first = bonds.apply_redemption_receipt(
            self.conn, "CALL-2026-01", "RC-ONLY-1", 102 * 100 + 48,
            f"{TODAY}T09:00:00", ["A-1"],
        )
        self.assertTrue(first["applied"][0]["redeemed"])
        a3_coupon = self.conn.execute(
            "SELECT c.status AS status, c.paid_cents AS paid_cents FROM coupons c "
            "JOIN bonds b ON b.id=c.bond_id WHERE b.serial='A-3' AND c.pay_date=?",
            ("2026-07-01T00:00:00",),
        ).fetchone()
        self.assertEqual(a3_coupon["status"], "scheduled")
        self.assertEqual(int(a3_coupon["paid_cents"]), 0)

    def test_future_coupons_terminate_for_redeemed_serials(self):
        redeem_named_two_batches(self.conn)
        for serial in ("A-1", "A-3"):
            rows = self.conn.execute(
                "SELECT c.status AS status FROM coupons c JOIN bonds b ON b.id=c.bond_id "
                "WHERE b.serial=? AND c.pay_date=?",
                (serial, "2027-01-01T00:00:00"),
            ).fetchall()
            self.assertTrue(all(r["status"] == "cancelled" for r in rows))
        # Uncalled A-2 keeps its future coupon scheduled.
        row = self.conn.execute(
            "SELECT c.status AS status FROM coupons c JOIN bonds b ON b.id=c.bond_id "
            "WHERE b.serial='A-2' AND c.pay_date=?",
            ("2027-01-01T00:00:00",),
        ).fetchone()
        self.assertEqual(row["status"], "scheduled")

    def test_holder_of_record_and_uncalled_face(self):
        redeem_named_two_batches(self.conn)
        holder_b = bonds.holder_report(self.conn, "Holder-B")
        row = [x for x in holder_b["bonds"] if x["serial"] == "A-2"][0]
        self.assertEqual(row["status"], "outstanding")
        self.assertEqual(row["uncalled_face_cents"], VAL)
        holder_a = bonds.holder_report(self.conn, "Holder-A")
        redeemed = {x["serial"] for x in holder_a["bonds"] if x["status"] == "redeemed"}
        self.assertEqual(redeemed, {"A-1", "A-3"})

    def test_coupon_inquiry_recalls_announcement_and_holder(self):
        redeem_named_two_batches(self.conn)
        inq = bonds.coupon_inquiry(self.conn, "SF26")
        # The 2027 period: called serials cancelled, uncalled keep income.
        last = inq["periods"][-1]
        by_serial = {b["serial"]: b for b in last["bonds"]}
        self.assertEqual(by_serial["A-1"]["coupon_status"], "cancelled")
        self.assertEqual(by_serial["A-3"]["coupon_status"], "cancelled")
        self.assertEqual(by_serial["A-2"]["coupon_status"], "scheduled")
        # The old announcement and cutoff are still discoverable.
        self.assertEqual(by_serial["A-1"]["called_by"], "CALL-2026-01")
        self.assertEqual(by_serial["A-1"]["call_cutoff"], "2026-06-20T00:00:00")
        self.assertEqual(by_serial["A-1"]["holder_at_cutoff"], "Holder-A")


class AmendmentTests(unittest.TestCase):
    def test_switch_named_serial_to_same_series_neighbour(self):
        res = scenario_amendment()
        rep = bonds.announcement_report(res["conn"], "CALL-2026-01")
        serials = {b["serial"] for b in rep["bonds"]}
        self.assertIn("A-2", serials)
        self.assertNotIn("A-1", serials)
        # Holder-B receives the cash; Holder-A keeps A-1's face.
        b = [x for x in res["holder_b"]["bonds"] if x["serial"] == "A-2"][0]
        self.assertEqual(b["status"], "redeemed")
        self.assertEqual(b["principal_received_cents"], VAL)
        a = [x for x in res["holder_a"]["bonds"] if x["serial"] == "A-1"][0]
        self.assertEqual(a["status"], "outstanding")
        self.assertEqual(a["uncalled_face_cents"], VAL)
        self.assertEqual(a["principal_received_cents"], 0)

    def test_amendment_records_reason(self):
        conn = connect(":memory:")
        seed_bonds(conn)
        bonds.amend_announcement(
            conn, "CALL-2026-01", f"{TODAY}T10:00:00",
            remove_serial="A-1", add_serial="A-2", reason="correction",
        )
        row = conn.execute("SELECT * FROM announcement_amendments").fetchone()
        self.assertEqual(row["reason"], "correction")


class PensionFundingTests(unittest.TestCase):
    def test_noon_ordinary_pays_from_0800_cash(self):
        res = scenario_happy_path()
        self.assertEqual(res["payment"]["status"], "paid")
        self.assertEqual(res["payment"]["amount_paid_cents"], 5 * VAL)
        self.assertTrue(res["payment"]["on_time"])
        self.assertIn("REC-EARLY-7", res["payment"]["sources"])

    def test_1400_coupon_not_usable_for_noon_ordinary(self):
        # At 12:00 the 14:00 coupon has not been received yet, so even with
        # plenty of targeted-only cash the ordinary payment cannot use it.
        conn = connect(":memory:")
        seed_pensions(conn)
        # Reserve the four-value coupon for the ordinary object's class? It is
        # targeted-only, so earmarking it for ORD-Q4 must be rejected outright.
        with self.assertRaises(pension.PaymentError):
            pension.earmark_funds(conn, "REC-COUPON-4", "ORD-Q4", 4 * VAL, f"{TODAY}T10:00:00")

    def test_cross_day_gap_vs_full(self):
        gap = scenario_cross_day()
        self.assertEqual(gap["ordinary"]["status"], "paid")
        self.assertEqual(gap["targeted"]["status"], "gap")
        self.assertEqual(gap["targeted"]["amount_paid_cents"], 0)

        full = scenario_cross_day_full_targeted()
        self.assertEqual(full["ordinary"]["status"], "paid")
        self.assertEqual(full["targeted"]["status"], "paid")
        # Two sources: early cash leftover + 14:00 coupon.
        sources = full["targeted"]["voucher_no"]
        self.assertIsNotNone(sources)
        self.assertEqual(full["targeted"]["amount_paid_cents"], 6 * VAL)

    def test_common_voucher_total_equals_due(self):
        full = scenario_cross_day_full_targeted()
        txt = full["conn"].execute(
            "SELECT total_cents FROM vouchers WHERE voucher_no=?",
            (full["targeted"]["voucher_no"],),
        ).fetchone()
        self.assertEqual(int(txt["total_cents"]), 6 * VAL)
        lines = full["conn"].execute(
            "SELECT amount_cents FROM voucher_lines v JOIN vouchers x ON x.id=v.voucher_id "
            "WHERE x.voucher_no=?", (full["targeted"]["voucher_no"],)
        ).fetchall()
        self.assertEqual(sum(int(l["amount_cents"]) for l in lines), 6 * VAL)

    def test_unreceived_portion_is_not_spendable(self):
        conn = connect(":memory:")
        seed_pensions(conn)
        # Replace evidence: 700 received but 300 clearly still unreceived.
        rec = conn.execute("SELECT id FROM receipts WHERE label='REC-EARLY-7'").fetchone()
        conn.execute("UPDATE receipts SET amount_cents=?, unreceived_cents=? WHERE id=?",
                     (7 * VAL, 3 * VAL, int(rec["id"])))
        conn.commit()
        pension.earmark_funds(conn, "REC-EARLY-7", "ORD-Q4", 4 * VAL, f"{TODAY}T09:00:00")
        # Free cash is now 400; a fifth value cannot be reserved.
        with self.assertRaises(pension.PaymentError):
            pension.earmark_funds(conn, "REC-EARLY-7", "ORD-Q4", 1 * VAL, f"{TODAY}T09:00:00")

    def test_daily_authority_mode_matches_earmark_outcome(self):
        conn = connect(":memory:")
        seed_pensions(conn)
        pension.confirm_daily_authority(conn, TODAY, "ORD-Q4", "REC-EARLY-7", "cashier")
        res = pension.attempt_payment(conn, "ORD-Q4", f"{TODAY}T12:00:00", mode="authority")
        self.assertEqual(res["status"], "paid")
        self.assertEqual(res["amount_paid_cents"], 5 * VAL)

    def test_authority_wrong_day_does_not_fund(self):
        conn = connect(":memory:")
        seed_pensions(conn)
        pension.confirm_daily_authority(conn, TODAY, "ORD-Q4", "REC-EARLY-7", "cashier")
        res = pension.attempt_payment(conn, "ORD-Q4", f"{TOMORROW}T12:00:00", mode="authority")
        self.assertEqual(res["status"], "held")


class RestrictionSwapTests(unittest.TestCase):
    def test_restriction_stops_payment_without_changing_arrival(self):
        swap = scenario_restriction_swap()
        self.assertEqual(swap["paid_before"]["status"], "paid")
        self.assertEqual(swap["after"]["status"], "held")
        self.assertEqual(swap["receipt_after"]["amount_cents"], 7 * VAL)
        self.assertEqual(swap["receipt_after"]["received_at"], f"{TODAY}T08:00:00")
        self.assertEqual(swap["receipt_after"]["usable_for"], "targeted")


class ReloadTests(unittest.TestCase):
    def test_single_account_debit_after_reload(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "treasury.sqlite")
            res = scenario_reload(path)
            self.assertIsNotNone(res["before"])
            self.assertIsNotNone(res["after"])
            self.assertEqual(res["debit_count"], 1)
            self.assertEqual(res["before"]["amount_cents"], res["after"]["amount_cents"])
            res["conn"].close()


class NewEntryTests(unittest.TestCase):
    def test_clerk_can_add_serial_and_obligation_and_pay(self):
        res = scenario_new_entry()
        self.assertEqual(res["payment"]["status"], "paid")
        self.assertEqual(res["payment"]["amount_paid_cents"], 2 * VAL)
        self.assertIsNotNone(res["payment"]["debit"])
        # The new serial appears with its own face; it was never announced.
        self.assertEqual(res["holder_c"]["bonds"][0]["serial"], "A-9")
        self.assertEqual(res["holder_c"]["bonds"][0]["status"], "outstanding")


class MoneyFormatTests(unittest.TestCase):
    def test_money(self):
        self.assertEqual(money(250), "2.50")
        self.assertEqual(money(-5), "-0.05")
        self.assertEqual(money(0), "0.00")


if __name__ == "__main__":
    unittest.main(verbosity=2)
