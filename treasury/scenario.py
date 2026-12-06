"""End-to-end scenarios derived from the exercise brief.

Every amount is integer cents. The "value" (值) unit from the brief is 100.00,
so the five/six/seven/four-value figures become 500/600/700/400.

Bond side
* Sinking-fund series ``SF26`` of 100.00-face serials; only named serials are
  called at a time.
* 5 % coupon before the call, 4 % for periods starting after the paid-through
  date.
* A screen-confirmed transfer before the registration cutoff changes who holds
  a serial.

Pension cash desk
* ``ORD-Q4`` ordinary, five values (500.00), due today at 12:00.
* ``TGT-Q4`` targeted, six values (600.00), due tomorrow at 12:00.
* ``REC-EARLY-7`` seven values (700.00), received today 08:00, usable for
  either class.
* ``REC-COUPON-4`` four values (400.00), targeted use only, really credited at
  today 14:00.
"""

from __future__ import annotations

from typing import Optional

from . import bonds, pension
from .db import connect, money

VAL = 100 * 100  # one "值" = 100.00

TODAY = "2026-12-04"
TOMORROW = "2026-12-05"


def _ts(date: str, time: str = "00:00:00") -> str:
    return f"{date}T{time}"


# ---------------------------------------------------------------------------
# Bond book
# ---------------------------------------------------------------------------

def seed_bonds(conn: sqlite3.Connection, with_announcement: bool = True) -> dict:
    periods = [
        ("2026-01-01", "2026-07-01", "2026-07-01"),
        ("2026-07-01", "2027-01-01", "2027-01-01"),
    ]
    bonds.create_series(
        conn,
        code="SF26",
        name="Sinking-fund 5% notes",
        face_cents=VAL,
        coupon_rate_bp=500,
        post_call_rate_bp=400,
        coupon_paid_through="2026-07-01",
        maturity_date="2027-01-01",
        periods=periods,
        created_at=_ts("2026-01-01"),
    )
    for serial in ("A-1", "A-2", "A-3", "A-4"):
        bonds.issue_bond(conn, "SF26", serial, "Holder-A", created_at=_ts("2026-01-01"))

    # A confirmed transfer of A-2 to Holder-B, dated before the cutoff.
    bonds.transfer_bond(conn, "SF26", "A-2", "Holder-B", _ts("2026-06-15", "10:00:00"))

    ann = None
    if with_announcement:
        ann = bonds.create_announcement(
            conn,
            label="CALL-2026-01",
            series_code="SF26",
            redemption_date="2026-07-01",
            registration_cutoff="2026-06-20",
            bond_serials=["A-1", "A-3"],
            created_at=_ts("2026-06-01"),
            note="Sinking-fund call: only the named serials are redeemed",
        )
    return {"ann": ann}


def redeem_named_two_batches(conn: sqlite3.Connection) -> dict:
    """Pay the two named serials in two separate real receipts."""
    # coupon (2.48) + principal (100.00) each = 102.48
    first = bonds.apply_redemption_receipt(
        conn, "CALL-2026-01", "RC-1", 102 * 100 + 48,
        _ts("2026-07-01", "09:00:00"), ["A-1"],
        note="first batch names only A-1",
    )
    second = bonds.apply_redemption_receipt(
        conn, "CALL-2026-01", "RC-2", 102 * 100 + 48,
        _ts("2026-07-02", "11:00:00"), ["A-3"],
        note="second batch names only A-3",
    )
    return {"first": first, "second": second}


# ---------------------------------------------------------------------------
# Pension desk
# ---------------------------------------------------------------------------

def seed_pensions(conn: sqlite3.Connection) -> dict:
    ord_id = pension.create_obligation(
        conn, "ORD-Q4", "Quarter-end ordinary benefit", "ordinary", "Pensioner-O",
        5 * VAL, _ts(TODAY, "12:00:00"), "AGR-ORD-001", created_at=_ts(TODAY, "08:00:00"),
    )
    tgt_id = pension.create_obligation(
        conn, "TGT-Q4", "Targeted benefit", "targeted", "Pensioner-T",
        6 * VAL, _ts(TOMORROW, "12:00:00"), "AGR-TGT-001", created_at=_ts(TODAY, "08:00:00"),
    )
    early = pension.add_receipt(
        conn, "REC-EARLY-7", "early-redemption", 7 * VAL,
        _ts(TODAY, "08:00:00"), usable_for="any", source_ref="CALL-2026-01",
        evidence_ref="redemption advice RC-1/RC-2",
        note="received 08:00, usable for either class",
        created_at=_ts(TODAY, "08:00:00"),
    )
    coupon = pension.add_receipt(
        conn, "REC-COUPON-4", "coupon", 4 * VAL,
        _ts(TODAY, "14:00:00"), usable_for="targeted", source_ref="SF26 coupon",
        evidence_ref="coupon advice",
        note="really credited only at 14:00; targeted use",
        created_at=_ts(TODAY, "14:00:00"),
    )
    return {
        "ord": ord_id,
        "tgt": tgt_id,
        "early": early,
        "coupon": coupon,
    }


def earmark_then_attempt(
    conn: sqlite3.Connection,
    mode: str = "earmark",
    ord_earmark: int = 5 * VAL,
    tgt_coupon_earmark: int = 4 * VAL,
    tgt_leftover_earmark: int = 0,
) -> dict:
    """Reserve received cash for objects, then run the cross-day request set.

    Default reserves five values of the early cash for the ordinary payment
    and four values of the coupon for the targeted payment. The two leftover
    values of early cash are deliberately *not* reserved, so the targeted
    payment is short and must be held/signed off, while the ordinary payment
    completes with a common voucher.
    """
    if mode == "earmark":
        pension.earmark_funds(conn, "REC-EARLY-7", "ORD-Q4", ord_earmark, _ts(TODAY, "09:00:00"))
        pension.earmark_funds(conn, "REC-COUPON-4", "TGT-Q4", tgt_coupon_earmark,
                              _ts(TODAY, "14:30:00"))
        if tgt_leftover_earmark:
            pension.earmark_funds(conn, "REC-EARLY-7", "TGT-Q4", tgt_leftover_earmark,
                                  _ts(TODAY, "15:00:00"))
    else:
        pension.confirm_daily_authority(conn, TODAY, "ORD-Q4", "REC-EARLY-7", "cashier")
        pension.confirm_daily_authority(conn, TOMORROW, "TGT-Q4", "REC-COUPON-4", "cashier")
        if tgt_leftover_earmark:
            pension.confirm_daily_authority(conn, TOMORROW, "TGT-Q4", "REC-EARLY-7", "cashier")

    requests = [
        {"obligation": "ORD-Q4", "as_of": _ts(TODAY, "12:00:00")},
        {"obligation": "TGT-Q4", "as_of": _ts(TOMORROW, "12:00:00")},
    ]
    return pension.run_requests(conn, requests, mode=mode)


# ---------------------------------------------------------------------------
# Scenario entry points used by the tests / demo
# ---------------------------------------------------------------------------

def scenario_happy_path(db_path: str = ":memory:") -> dict:
    """One registered bond called, principal+interest arrive in time, the
    benefit has authority and money is enough -> paid with a common voucher."""
    conn = connect(db_path)
    seed_bonds(conn)
    redeem_named_two_batches(conn)
    pen = seed_pensions(conn)
    # Use the real early-redemption cash (received 08:00) for the ordinary
    # payment at noon, having reserved five values of it.
    pension.earmark_funds(conn, "REC-EARLY-7", "ORD-Q4", 5 * VAL, _ts(TODAY, "09:00:00"))
    res = pension.attempt_payment(conn, "ORD-Q4", _ts(TODAY, "12:00:00"), mode="earmark")
    return {"conn": conn, "payment": res}


def scenario_cross_day(db_path: str = ":memory:") -> dict:
    """The brief's cross-day comparison in earmark mode.

    Ordinary (5 values, due today noon) is fully reserved from the 08:00 early
    cash and pays on time. Targeted (6 values, due tomorrow) only has the four
    value coupon reserved at 14:00, so it is a genuine gap of two values; the
    two unreserved early values are not treated as authority.
    """
    conn = connect(db_path)
    seed_bonds(conn)
    redeem_named_two_batches(conn)
    pen = seed_pensions(conn)
    earmark_then_attempt(conn, mode="earmark")
    ord_sum = pension.payment_summary(conn, "ORD-Q4#1")
    tgt_sum = pension.payment_summary(conn, "TGT-Q4#1")
    return {"conn": conn, "pension": pen, "ordinary": ord_sum, "targeted": tgt_sum}


def scenario_cross_day_full_targeted(db_path: str = ":memory:") -> dict:
    """Same request set, but the two leftover early values are also reserved
    for the targeted object, producing one common voucher spanning two
    receipts (an early-cash line and a coupon line)."""
    conn = connect(db_path)
    seed_bonds(conn)
    redeem_named_two_batches(conn)
    seed_pensions(conn)
    earmark_then_attempt(conn, mode="earmark", tgt_leftover_earmark=2 * VAL)
    return {
        "conn": conn,
        "ordinary": pension.payment_summary(conn, "ORD-Q4#1"),
        "targeted": pension.payment_summary(conn, "TGT-Q4#1"),
    }


def scenario_amendment(db_path: str = ":memory:") -> dict:
    """Amend the named serial to a same-series, same-face neighbour.

    A-1 (Holder-A) and A-3 are announced. Before any cash arrives the desk
    removes A-1 and adds A-2, the serial Holder-B holds. The receipt then
    pays A-2; A-1 keeps its face and its coupons.
    """
    conn = connect(db_path)
    seed_bonds(conn)
    bonds.amend_announcement(
        conn, "CALL-2026-01", _ts("2026-06-25", "10:00:00"),
        remove_serial="A-1", add_serial="A-2",
        reason="registration correction: A-2 is the true called serial",
    )
    # A-2 coupon 2.48 + principal 100.00.
    res = bonds.apply_redemption_receipt(
        conn, "CALL-2026-01", "RC-AMEND", 102 * 100 + 48,
        _ts("2026-07-01", "09:00:00"), ["A-2"],
    )
    holder_b = bonds.holder_report(conn, "Holder-B")
    holder_a = bonds.holder_report(conn, "Holder-A")
    return {"conn": conn, "receipt": res, "holder_b": holder_b, "holder_a": holder_a}


def scenario_restriction_swap(db_path: str = ":memory:") -> dict:
    """Keep the receipt's arrival fact but restrict it to another object.

    First the ordinary payment succeeds from the early cash. Then, on a fresh
    database, the early cash is received exactly as before *and* earmarked for
    the ordinary payment; only afterwards is it re-restricted to a different
    targeted object. The cash fact is unchanged yet the ordinary payment must
    stop.
    """
    # (a) unrestricted: ordinary pays.
    conn_a = connect(":memory:")
    seed_pensions(conn_a)
    pension.earmark_funds(conn_a, "REC-EARLY-7", "ORD-Q4", 5 * VAL, _ts(TODAY, "09:00:00"))
    paid = pension.attempt_payment(conn_a, "ORD-Q4", _ts(TODAY, "12:00:00"), mode="earmark")

    # (b) same real receipt and same earmark, but restricted to another object.
    conn_b = connect(":memory:")
    seed_pensions(conn_b)
    pension.earmark_funds(conn_b, "REC-EARLY-7", "ORD-Q4", 5 * VAL, _ts(TODAY, "09:00:00"))
    # A different object the ordinary payment cannot legally touch.
    pension.create_obligation(
        conn_b, "TGT-OTHER", "Other targeted benefit", "targeted", "Pensioner-X",
        5 * VAL, _ts(TOMORROW, "12:00:00"), "AGR-TGT-002",
    )
    pension.set_receipt_restriction(
        conn_b, "REC-EARLY-7", "targeted", "TGT-OTHER",
        note="restricted to another object; arrival unchanged",
    )
    try:
        stopped = pension.attempt_payment(conn_b, "ORD-Q4", _ts(TODAY, "12:00:00"), mode="earmark")
    except pension.PaymentError as exc:  # pragma: no cover - defensive
        stopped = {"status": "error", "error": str(exc)}
    rec = conn_b.execute("SELECT * FROM receipts WHERE label = 'REC-EARLY-7'").fetchone()
    earmarks = conn_b.execute(
        "SELECT COUNT(*) AS n FROM earmarks WHERE released_at IS NULL"
    ).fetchone()["n"]
    return {
        "paid_before": paid,
        "after": stopped,
        "receipt_after": dict(rec),
        "earmarks_still_open": int(earmarks),
        "conn_b": conn_b,
    }


def scenario_new_entry(db_path: str = ":memory:") -> dict:
    """Clerk enters a brand-new serial and a brand-new liability-book entry,
    then completes a payment that was never on the original list."""
    conn = connect(db_path)
    seed_bonds(conn)
    seed_pensions(conn)

    # A new serial in the same series, never in any announcement or receipt.
    bonds.issue_bond(conn, "SF26", "A-9", "Holder-C", created_at=_ts(TODAY, "09:00:00"))

    # A new liability-book obligation typed in by the clerk.
    pension.create_obligation(
        conn, "ORD-NEW", "Ad-hoc ordinary benefit", "ordinary", "Pensioner-N",
        2 * VAL, _ts(TODAY, "15:00:00"), "AGR-ORD-002", created_at=_ts(TODAY, "13:00:00"),
    )
    # The remaining two values of the early cash fund this new payment.
    pension.earmark_funds(conn, "REC-EARLY-7", "ORD-NEW", 2 * VAL, _ts(TODAY, "13:30:00"))
    res = pension.attempt_payment(conn, "ORD-NEW", _ts(TODAY, "15:00:00"), mode="earmark")
    flow = pension.payment_summary(conn, res["flow_ref"])
    new_bond = bonds.holder_report(conn, "Holder-C")
    return {"conn": conn, "payment": flow, "holder_c": new_bond}


def scenario_reload(db_path: str) -> dict:
    """Persist the cross-day run, reopen the file, verify the debit is unique."""
    conn = connect(db_path)
    seed_bonds(conn)
    redeem_named_two_batches(conn)
    seed_pensions(conn)
    earmark_then_attempt(conn, mode="earmark")
    flow = "ORD-Q4#1"
    before = pension.flow_debit(conn, flow)
    conn.commit()
    conn.close()

    conn2 = connect(db_path)
    after = pension.flow_debit(conn2, flow)
    count = conn2.execute(
        """SELECT COUNT(*) AS n FROM account_debits d
           JOIN payments p ON p.id = d.payment_id WHERE p.flow_ref = ?""",
        (flow,),
    ).fetchone()["n"]
    return {"before": before, "after": after, "debit_count": int(count), "conn": conn2}


# ---------------------------------------------------------------------------
# Console report
# ---------------------------------------------------------------------------

def _fmt_flow(summary: Optional[dict]) -> str:
    if summary is None:
        return "<none>"
    return (
        f"{summary['flow_ref']}: status={summary['status']} "
        f"due={money(summary['amount_due_cents'])} paid={money(summary['amount_paid_cents'])} "
        f"voucher={summary.get('voucher_no')} on_time={bool(summary['on_time'])}"
    )


def print_main() -> None:
    res = scenario_cross_day()
    conn = res["conn"]
    print("=" * 72)
    print("BOND SIDE")
    print("=" * 72)
    for label in ("Holder-A", "Holder-B"):
        rep = bonds.holder_report(conn, label)
        print(f"\n{label}:")
        for b in rep["bonds"]:
            print(
                f"  {b['series']}/{b['serial']} status={b['status']} "
                f"face={money(b['face_cents'])} "
                f"principal_received={money(b['principal_received_cents'])} "
                f"coupon_received={money(b['coupon_received_cents'])} "
                f"uncalled_face={money(b['uncalled_face_cents'])}"
            )
    print("\nAnnouncement CALL-2026-01")
    for b in bonds.announcement_report(conn, "CALL-2026-01")["bonds"]:
        print(
            f"  #{b['sequence']} {b['serial']} holder_at_cutoff={b['holder_at_cutoff']} "
            f"status={b['status']} cancelled_future_coupons={b['future_coupons_cancelled']}"
        )

    print("\n" + "=" * 72)
    print("PENSION SIDE (same cross-day request set, earmark mode)")
    print("=" * 72)
    print("  " + _fmt_flow(res["ordinary"]))
    print("  " + _fmt_flow(res["targeted"]))

    full = scenario_cross_day_full_targeted()
    print("\nWith the two leftover early values also reserved for the targeted payment:")
    print("  " + _fmt_flow(full["ordinary"]))
    print("  " + _fmt_flow(full["targeted"]))

    print("\n" + "=" * 72)
    print("RESTRICTION SWAP")
    print("=" * 72)
    swap = scenario_restriction_swap()
    print(f"  before restriction: {swap['paid_before']['status']}")
    print(f"  after restriction : {swap['after']['status']} "
          f"(receipt amount unchanged = {money(swap['receipt_after']['amount_cents'])}, "
          f"received_at = {swap['receipt_after']['received_at']})")


if __name__ == "__main__":
    print_main()
