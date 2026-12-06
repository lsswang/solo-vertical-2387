"""Pension cash desk: obligations, received-fund evidence, paying or IOU.

Rules modelled here:

* The desk only accepts evidence of money that has actually arrived
  (``receipts.amount_cents``) together with an explicit, clearly written
  unreceived portion (``unreceived_cents``). It never treats an announced but
  uncredited amount as spendable.
* A receipt can be spent only for the class of obligation its agreement
  permits (``usable_for`` = any / ordinary / targeted) and, when restricted,
  only for the named object.
* Funding may be reserved ahead of time per object (earmarks) or authorised
  at the due window for that day (daily authorities). Either route still
  yields one common voucher for the full amount when funds are complete.
* Each executed payment produces exactly one account debit keyed to its
  payment flow, so reloading the database cannot double-post.
"""

from __future__ import annotations

import sqlite3
from typing import Optional, Sequence

from .db import end_of_day, norm_dt, now_iso, parse_dt


class PaymentError(ValueError):
    """Raised when a payment cannot be made under the desk's rules."""


# ---------------------------------------------------------------------------
# Setup: obligations, receipts
# ---------------------------------------------------------------------------

def create_obligation(
    conn: sqlite3.Connection,
    label: str,
    name: str,
    kind: str,
    beneficiary: str,
    amount_due_cents: int,
    due_at: str,
    agreement_ref: str,
    created_at: Optional[str] = None,
) -> int:
    """Enter a liability-book obligation governed by an independent agreement."""
    if kind not in ("ordinary", "targeted"):
        raise PaymentError("kind must be 'ordinary' or 'targeted'")
    if amount_due_cents <= 0:
        raise PaymentError("amount due must be positive")
    created = norm_dt(created_at or now_iso())
    try:
        cur = conn.execute(
            """INSERT INTO obligations(label, name, kind, beneficiary, amount_due_cents,
                   due_at, agreement_ref, status, created_at)
               VALUES (?,?,?,?,?,?,?, 'open', ?)""",
            (label, name, kind, beneficiary, int(amount_due_cents), norm_dt(due_at),
             agreement_ref, created),
        )
    except sqlite3.IntegrityError as exc:
        raise PaymentError(f"obligation {label} already exists") from exc
    conn.commit()
    return int(cur.lastrowid)


def _obligation_row(conn: sqlite3.Connection, label: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM obligations WHERE label = ?", (label,)).fetchone()
    if row is None:
        raise PaymentError(f"unknown obligation: {label}")
    return row


def add_receipt(
    conn: sqlite3.Connection,
    label: str,
    source_type: str,
    amount_cents: int,
    received_at: str,
    usable_for: str = "any",
    source_ref: Optional[str] = None,
    unreceived_cents: int = 0,
    restricted_object: Optional[str] = None,
    evidence_ref: Optional[str] = None,
    note: Optional[str] = None,
    created_at: Optional[str] = None,
) -> int:
    """Record money actually credited to the desk plus any unreceived portion.

    ``amount_cents`` is the real cash that arrived; ``unreceived_cents`` is the
    part the counterparty has clearly declared still outstanding. Only the
    received part is spendable.
    """
    if amount_cents <= 0:
        raise PaymentError("receipt amount must be positive")
    if unreceived_cents < 0 or unreceived_cents > amount_cents:
        raise PaymentError("unreceived portion must be between 0 and the amount")
    if usable_for not in ("any", "ordinary", "targeted"):
        raise PaymentError("usable_for must be any/ordinary/targeted")
    restricted_id = None
    if restricted_object is not None:
        restricted_id = int(_obligation_row(conn, restricted_object)["id"])
        if usable_for == "any":
            raise PaymentError("a restricted receipt must name ordinary/targeted class")
    created = norm_dt(created_at or now_iso())
    try:
        cur = conn.execute(
            """INSERT INTO receipts(label, source_type, source_ref, amount_cents,
                   unreceived_cents, received_at, usable_for, restricted_object_id,
                   evidence_ref, note, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (label, source_type, source_ref, int(amount_cents), int(unreceived_cents),
             norm_dt(received_at), usable_for, restricted_id, evidence_ref, note, created),
        )
    except sqlite3.IntegrityError as exc:
        raise PaymentError(f"receipt {label} already exists") from exc
    conn.commit()
    return int(cur.lastrowid)


def _receipt_row(conn: sqlite3.Connection, label: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM receipts WHERE label = ?", (label,)).fetchone()
    if row is None:
        raise PaymentError(f"unknown receipt: {label}")
    return row


def set_receipt_restriction(
    conn: sqlite3.Connection,
    receipt_label: str,
    usable_for: str,
    restricted_object: Optional[str],
    note: Optional[str] = None,
) -> int:
    """Change only the *usage restriction* of a receipt.

    The amount, arrival time and evidence reference are left intact: the
    receipt still records the same real cash, but it may no longer lawfully
    fund the previously eligible obligation.
    """
    if usable_for not in ("any", "ordinary", "targeted"):
        raise PaymentError("usable_for must be any/ordinary/targeted")
    rec = _receipt_row(conn, receipt_label)
    restricted_id = None
    if restricted_object is not None:
        restricted_id = int(_obligation_row(conn, restricted_object)["id"])
        if usable_for == "any":
            raise PaymentError("a restricted receipt must name ordinary/targeted class")
    conn.execute(
        "UPDATE receipts SET usable_for = ?, restricted_object_id = ?, note = COALESCE(?, note) WHERE id = ?",
        (usable_for, restricted_id, note, int(rec["id"])),
    )
    # Any not-yet-executed attempt that relied on the old permission is paused,
    # evaluated against the *new* restriction (write-then-read inside the txn).
    rec_after = _receipt_row(conn, receipt_label)
    for p in conn.execute(
        "SELECT id, obligation_id FROM payments WHERE status IN ('held','gap')",
    ).fetchall():
        if not _obligation_eligible(conn, int(p["obligation_id"]), rec_after):
            conn.execute(
                "UPDATE payments SET status = 'suspended', reason = ? WHERE id = ?",
                ("receipt restriction changed; authority withdrawn", int(p["id"])),
            )
    conn.commit()
    return int(rec["id"])


def _receipt_eligible_for(conn: sqlite3.Connection, rec: sqlite3.Row, ob: sqlite3.Row) -> bool:
    if rec["restricted_object_id"] is not None:
        return int(rec["restricted_object_id"]) == int(ob["id"])
    return rec["usable_for"] in ("any", ob["kind"])


def _obligation_eligible(conn: sqlite3.Connection, obligation_id: int, rec: sqlite3.Row) -> bool:
    ob = conn.execute("SELECT * FROM obligations WHERE id = ?", (obligation_id,)).fetchone()
    return ob is not None and _receipt_eligible_for(conn, rec, ob)


# ---------------------------------------------------------------------------
# Earmarks and daily authorities
# ---------------------------------------------------------------------------

def receipt_free_cents(
    conn: sqlite3.Connection, rec: sqlite3.Row, target_obligation_id: Optional[int]
) -> int:
    """Spendable remainder of a receipt.

    Earmarks reserved for *other* obligations are protected; an earmark for
    the target itself is counted as available for the target.
    """
    received = int(rec["amount_cents"]) - int(rec["unreceived_cents"])
    allocated = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS a FROM receipt_allocations WHERE receipt_id = ?",
            (int(rec["id"]),),
        ).fetchone()["a"]
    )
    earmarked_others = 0
    for em in conn.execute(
        "SELECT obligation_id, amount_cents FROM earmarks WHERE receipt_id = ? AND released_at IS NULL",
        (int(rec["id"]),),
    ).fetchall():
        if target_obligation_id is None or int(em["obligation_id"]) != target_obligation_id:
            earmarked_others += int(em["amount_cents"])
    return max(0, received - allocated - earmarked_others)


def receipt_earmarkable_cents(conn: sqlite3.Connection, rec: sqlite3.Row) -> int:
    """How much more of a receipt may be reserved (no target exemptions)."""
    received = int(rec["amount_cents"]) - int(rec["unreceived_cents"])
    allocated = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) AS a FROM receipt_allocations WHERE receipt_id = ?",
            (int(rec["id"]),),
        ).fetchone()["a"]
    )
    reserved = int(
        conn.execute(
            """SELECT COALESCE(SUM(amount_cents),0) AS a FROM earmarks
               WHERE receipt_id = ? AND released_at IS NULL""",
            (int(rec["id"]),),
        ).fetchone()["a"]
    )
    return max(0, received - allocated - reserved)


def earmark_funds(
    conn: sqlite3.Connection,
    receipt_label: str,
    obligation_label: str,
    amount_cents: int,
    created_at: Optional[str] = None,
) -> int:
    """Reserve received cash for a specific object ahead of the due date."""
    if amount_cents <= 0:
        raise PaymentError("earmark amount must be positive")
    rec = _receipt_row(conn, receipt_label)
    ob = _obligation_row(conn, obligation_label)
    if not _receipt_eligible_for(conn, rec, ob):
        raise PaymentError(
            f"receipt {receipt_label} is not usable for {obligation_label} ({ob['kind']})"
        )
    available = receipt_earmarkable_cents(conn, rec)
    if amount_cents > available:
        raise PaymentError(f"only {available} cents of {receipt_label} can still be earmarked")
    cur = conn.execute(
        "INSERT INTO earmarks(receipt_id, obligation_id, amount_cents, created_at) VALUES (?,?,?,?)",
        (int(rec["id"]), int(ob["id"]), int(amount_cents), norm_dt(created_at or now_iso())),
    )
    conn.commit()
    return int(cur.lastrowid)


def release_earmark(conn: sqlite3.Connection, earmark_id: int, released_at: Optional[str] = None) -> None:
    conn.execute(
        "UPDATE earmarks SET released_at = ? WHERE id = ? AND released_at IS NULL",
        (norm_dt(released_at or now_iso()), int(earmark_id)),
    )
    conn.commit()


def confirm_daily_authority(
    conn: sqlite3.Connection,
    authority_date: str,
    obligation_label: str,
    receipt_label: str,
    confirmed_by: str,
    note: Optional[str] = None,
) -> int:
    """At the due window, confirm that this receipt may fund this object today."""
    rec = _receipt_row(conn, receipt_label)
    ob = _obligation_row(conn, obligation_label)
    if not _receipt_eligible_for(conn, rec, ob):
        raise PaymentError(
            f"receipt {receipt_label} is not usable for {obligation_label} ({ob['kind']})"
        )
    day = norm_dt(authority_date)[:10]
    try:
        cur = conn.execute(
            """INSERT INTO daily_authorities(authority_date, obligation_id, receipt_id,
                   confirmed_at, confirmed_by, note)
               VALUES (?,?,?,?,?,?)""",
            (day, int(ob["id"]), int(rec["id"]), norm_dt(now_iso()), confirmed_by, note),
        )
    except sqlite3.IntegrityError as exc:
        raise PaymentError("authority already confirmed for this object/receipt/day") from exc
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------

def _receipts_received_by(conn: sqlite3.Connection, as_of: str) -> list[sqlite3.Row]:
    cutoff = end_of_day(as_of)
    return conn.execute(
        "SELECT * FROM receipts WHERE received_at <= ? ORDER BY received_at, id",
        (cutoff,),
    ).fetchall()


def available_funds(
    conn: sqlite3.Connection,
    obligation_label: str,
    as_of: str,
    mode: str,
) -> list[dict]:
    """List compliant, received cash available for an obligation.

    ``mode='earmark'`` uses active earmarks for the object; ``mode='authority'``
    uses the day's confirmed authorities. Both enforce usable_for / object
    restrictions and ignore money not yet received by ``as_of``.
    """
    if mode not in ("earmark", "authority"):
        raise PaymentError("mode must be 'earmark' or 'authority'")
    ob = _obligation_row(conn, obligation_label)
    oid = int(ob["id"])
    day = norm_dt(as_of)[:10]
    out = []
    for rec in _receipts_received_by(conn, as_of):
        if not _receipt_eligible_for(conn, rec, ob):
            continue
        free = receipt_free_cents(conn, rec, oid)
        if free <= 0:
            continue
        if mode == "earmark":
            reserved = int(
                conn.execute(
                    """SELECT COALESCE(SUM(amount_cents),0) AS a FROM earmarks
                       WHERE receipt_id = ? AND obligation_id = ? AND released_at IS NULL""",
                    (int(rec["id"]), oid),
                ).fetchone()["a"]
            )
            amount = min(reserved, free)
        else:
            auth = conn.execute(
                """SELECT 1 FROM daily_authorities
                   WHERE receipt_id = ? AND obligation_id = ? AND authority_date = ?""",
                (int(rec["id"]), oid, day),
            ).fetchone()
            amount = free if auth else 0
        if amount > 0:
            out.append({"receipt": rec, "available_cents": amount})
    return out


# ---------------------------------------------------------------------------
# Payment execution
# ---------------------------------------------------------------------------

def _payment_label(conn: sqlite3.Connection, obligation_label: str) -> str:
    n = conn.execute(
        "SELECT COUNT(*) AS n FROM payments p JOIN obligations o ON o.id = p.obligation_id WHERE o.label = ?",
        (obligation_label,),
    ).fetchone()["n"]
    return f"{obligation_label}#{int(n) + 1}"


def _post_account_debit(
    conn: sqlite3.Connection,
    payment_id: int,
    account: str,
    amount_cents: int,
    posted_at: str,
) -> None:
    # payment_id is UNIQUE in account_debits -> one debit per flow, even on reload.
    conn.execute(
        """INSERT INTO account_debits(payment_id, account, amount_cents, posted_at)
           VALUES (?,?,?,?)""",
        (payment_id, account, int(amount_cents), norm_dt(posted_at)),
    )


def attempt_payment(
    conn: sqlite3.Connection,
    obligation_label: str,
    as_of: str,
    mode: str = "earmark",
    account: str = "pension-operating",
    confirmed_by: str = "cashier",
    force: bool = False,
) -> dict:
    """Try to pay an obligation at ``as_of`` using compliant received cash.

    If funds cover the full amount a payment is posted with one common voucher
    and one account debit. If not, the attempt is recorded as ``held`` (zero
    funds) or ``gap`` (partial funds) and no money moves; the desk can then
    sign an IOU for the shortfall.
    """
    ob = _obligation_row(conn, obligation_label)
    oid = int(ob["id"])
    as_of_n = norm_dt(as_of)
    existing_paid = conn.execute(
        "SELECT * FROM payments WHERE obligation_id = ? AND status = 'paid'", (oid,)
    ).fetchone()
    if existing_paid and not force:
        raise PaymentError(f"{obligation_label} is already paid")

    due = int(ob["amount_due_cents"])
    pool = available_funds(conn, obligation_label, as_of, mode)
    total_available = sum(p["available_cents"] for p in pool)
    on_time = 1 if parse_dt(as_of_n) <= parse_dt(ob["due_at"]) else 0
    flow_ref = _payment_label(conn, obligation_label)

    if total_available < due:
        status = "held" if total_available == 0 else "gap"
        cur = conn.execute(
            """INSERT INTO payments(flow_ref, obligation_id, amount_due_cents, amount_paid_cents,
                   status, reason, attempted_at, on_time, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (flow_ref, oid, due, 0, status,
             f"compliant funds {total_available} < due {due}" if status == "gap"
             else "no compliant received funds at due time",
             as_of_n, on_time, now_iso()),
        )
        conn.commit()
        return {
            "flow_ref": flow_ref,
            "status": status,
            "amount_due_cents": due,
            "amount_paid_cents": 0,
            "shortfall_cents": due - total_available,
            "available_cents": total_available,
            "on_time": bool(on_time),
            "sources": [p["receipt"]["label"] for p in pool],
        }

    # Full funding: allocate across receipts and write ONE common voucher.
    remaining = due
    allocations = []
    for p in pool:
        if remaining <= 0:
            break
        rec = p["receipt"]
        free = receipt_free_cents(conn, rec, oid)
        take = min(remaining, p["available_cents"], free)
        if take <= 0:
            continue
        remaining -= take
        allocations.append((rec, take))
    if remaining > 0:
        # Should not happen, but never silently overpay.
        raise PaymentError("funding computation did not cover the full amount")

    cur = conn.execute(
        """INSERT INTO payments(flow_ref, obligation_id, amount_due_cents, amount_paid_cents,
               status, reason, attempted_at, on_time, created_at)
           VALUES (?,?,?,?, 'paid', NULL, ?,?,?)""",
        (flow_ref, oid, due, due, as_of_n, on_time, now_iso()),
    )
    payment_id = int(cur.lastrowid)

    cur = conn.execute(
        """INSERT INTO vouchers(voucher_no, kind, total_cents, payment_id, note, created_at)
           VALUES (?, 'payment', ?, ?, 'common voucher: full amount', ?)""",
        (f"V-{flow_ref}", due, payment_id, norm_dt(as_of_n)),
    )
    voucher_id = int(cur.lastrowid)
    for rec, amount in allocations:
        conn.execute(
            """INSERT INTO voucher_lines(voucher_id, receipt_id, obligation_id,
                   amount_cents, description)
               VALUES (?,?,?,?,?)""",
            (voucher_id, int(rec["id"]), oid, amount,
             f"{rec['label']} received {rec['received_at']}"),
        )
        conn.execute(
            """INSERT INTO receipt_allocations(receipt_id, payment_id, amount_cents, created_at)
               VALUES (?,?,?,?)""",
            (int(rec["id"]), payment_id, amount, norm_dt(as_of_n)),
        )
    # Ear marks that have now been spent are retired so they are not counted
    # as still reserving cash that this payment has already consumed.
    conn.execute(
        """UPDATE earmarks SET released_at = ?
           WHERE obligation_id = ? AND released_at IS NULL""",
        (norm_dt(as_of_n), oid),
    )
    _post_account_debit(conn, payment_id, account, due, as_of_n)
    conn.execute(
        "UPDATE payments SET voucher_id = ? WHERE id = ?", (voucher_id, payment_id)
    )
    conn.execute("UPDATE obligations SET status = 'paid' WHERE id = ?", (oid,))
    conn.commit()
    return {
        "flow_ref": flow_ref,
        "status": "paid",
        "amount_due_cents": due,
        "amount_paid_cents": due,
        "shortfall_cents": 0,
        "available_cents": total_available,
        "on_time": bool(on_time),
        "voucher_no": f"V-{flow_ref}",
        "voucher_id": voucher_id,
        "sources": [rec["label"] for rec, _ in allocations],
        "allocations": [{"receipt": rec["label"], "amount_cents": amt} for rec, amt in allocations],
    }


def sign_iou(
    conn: sqlite3.Connection,
    obligation_label: str,
    unreceived_ref: str,
    amount_cents: Optional[int] = None,
    note: Optional[str] = None,
    signed_at: Optional[str] = None,
) -> dict:
    """Sign an IOU (欠付证明) for the part of an obligation not yet funded."""
    ob = _obligation_row(conn, obligation_label)
    if amount_cents is None:
        amount_cents = int(ob["amount_due_cents"])
    if amount_cents <= 0:
        raise PaymentError("IOU amount must be positive")
    signed = norm_dt(signed_at or now_iso())
    label = f"I-{obligation_label}-{unreceived_ref}"
    cur = conn.execute(
        """INSERT INTO vouchers(voucher_no, kind, total_cents, note, created_at)
           VALUES (?, 'iou', ?, ?, ?)""",
        (label, int(amount_cents), note, signed),
    )
    voucher_id = int(cur.lastrowid)
    conn.execute(
        """INSERT INTO ious(obligation_id, amount_cents, voucher_id, unreceived_ref,
               signed_at, note)
           VALUES (?,?,?,?,?,?)""",
        (int(ob["id"]), int(amount_cents), voucher_id, unreceived_ref, signed, note),
    )
    conn.execute("UPDATE obligations SET status = 'iou' WHERE id = ?", (int(ob["id"]),))
    conn.commit()
    return {"voucher_no": label, "amount_cents": int(amount_cents), "voucher_id": voucher_id}


# ---------------------------------------------------------------------------
# Cross-day request batch
# ---------------------------------------------------------------------------

def run_requests(
    conn: sqlite3.Connection,
    requests: Sequence[dict],
    mode: str,
    account: str = "pension-operating",
    confirmed_by: str = "cashier",
) -> list[dict]:
    """Run a set of (obligation, as_of) attempts in date order.

    ``requests`` items are ``{"obligation": label, "as_of": ISO}``. This is
    the "same cross-day request set" used to compare scenarios.
    """
    results = []
    for req in sorted(requests, key=lambda r: norm_dt(r["as_of"])):
        try:
            res = attempt_payment(
                conn,
                req["obligation"],
                req["as_of"],
                mode=mode,
                account=account,
                confirmed_by=confirmed_by,
                force=req.get("force", False),
            )
        except PaymentError as exc:
            res = {"obligation": req["obligation"], "status": "error", "error": str(exc)}
        res["obligation"] = req["obligation"]
        res["as_of"] = norm_dt(req["as_of"])
        results.append(res)
    return results


# ---------------------------------------------------------------------------
# Audit / reload checks
# ---------------------------------------------------------------------------

def flow_debit(conn: sqlite3.Connection, flow_ref: str) -> Optional[dict]:
    """Return the single account debit for a payment flow (or None)."""
    return _as_dict(
        conn.execute(
            """SELECT d.*, p.flow_ref FROM account_debits d
               JOIN payments p ON p.id = d.payment_id
               WHERE p.flow_ref = ?""",
            (flow_ref,),
        ).fetchone()
    )


def _as_dict(row) -> Optional[dict]:
    return dict(row) if row is not None else None


def payment_summary(conn: sqlite3.Connection, flow_ref: str) -> Optional[dict]:
    row = conn.execute(
        """SELECT p.*, o.label AS obligation, o.beneficiary,
                  v.voucher_no, v.total_cents AS voucher_total_cents
           FROM payments p
           JOIN obligations o ON o.id = p.obligation_id
           LEFT JOIN vouchers v ON v.id = p.voucher_id
           WHERE p.flow_ref = ?""",
        (flow_ref,),
    ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["debit"] = flow_debit(conn, flow_ref)
    return out
