"""Sinking-fund / callable bond book.

Key invariants enforced here:

* Calling a series early only affects the serials explicitly named in the
  announcement (``announcement_bonds``), never every bond with the same face.
* A receipt arriving in batches is allocated serial by serial; it never marks
  a whole coupon period paid for bonds that are not in that batch.
* Once a serial is genuinely redeemed its future coupons are cancelled, so a
  late inquiry cannot resurrect coupon income for a called serial.
* Holder of record is snapshotted at the registration cutoff, and an
  amendment can swap the named serial without touching neighbours.
"""

from __future__ import annotations

import sqlite3
from typing import Optional, Sequence

from .db import end_of_day, get_holder, get_or_create_holder, norm_dt, now_iso, parse_dt


class TreasuryError(ValueError):
    """Raised when a book-keeping invariant would be violated."""


def _day_count(start: str, end: str) -> int:
    return (parse_dt(end).date() - parse_dt(start).date()).days


def _round_half_up(numerator: int, denominator: int) -> int:
    return (numerator * 2 + denominator) // (2 * denominator)


def coupon_amount(face_cents: int, rate_bp: int, start: str, end: str) -> int:
    days = _day_count(start, end)
    if days <= 0:
        raise TreasuryError("coupon period must have positive length")
    return _round_half_up(face_cents * rate_bp * days, 10000 * 365)


# ---------------------------------------------------------------------------
# Series & bonds
# ---------------------------------------------------------------------------

def create_series(
    conn: sqlite3.Connection,
    code: str,
    name: str,
    face_cents: int,
    coupon_rate_bp: int,
    post_call_rate_bp: int,
    coupon_paid_through: str,
    maturity_date: str,
    periods: Sequence[Sequence[str]],
    created_at: Optional[str] = None,
) -> int:
    """Create a bond series and its coupon calendar.

    ``periods`` is a sequence of ``(start_date, end_date, pay_date)`` triples.
    Coupon periods starting on/after ``coupon_paid_through`` accrue at the
    post-call rate, earlier ones at the original coupon rate.
    """
    created = norm_dt(created_at or now_iso())
    cur = conn.execute(
        """INSERT INTO series(code, name, face_cents, coupon_rate_bp,
               post_call_rate_bp, coupon_paid_through, maturity_date, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (
            code,
            name,
            face_cents,
            coupon_rate_bp,
            post_call_rate_bp,
            norm_dt(coupon_paid_through),
            norm_dt(maturity_date),
            created,
        ),
    )
    series_id = int(cur.lastrowid)
    for start, end, pay in periods:
        conn.execute(
            "INSERT INTO coupon_periods(series_id, start_date, end_date, pay_date) VALUES (?,?,?,?)",
            (series_id, norm_dt(start), norm_dt(end), norm_dt(pay)),
        )
    conn.commit()
    return series_id


def _series_row(conn: sqlite3.Connection, series_code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM series WHERE code = ?", (series_code,)).fetchone()
    if row is None:
        raise TreasuryError(f"unknown series: {series_code}")
    return row


def issue_bond(
    conn: sqlite3.Connection,
    series_code: str,
    serial: str,
    holder_name: str,
    created_at: Optional[str] = None,
) -> int:
    series = _series_row(conn, series_code)
    holder_id = get_or_create_holder(conn, holder_name)
    created = norm_dt(created_at or now_iso())
    try:
        cur = conn.execute(
            """INSERT INTO bonds(serial, series_id, original_holder_id, status, created_at)
               VALUES (?,?,?, 'outstanding', ?)""",
            (serial, series["id"], holder_id, created),
        )
    except sqlite3.IntegrityError as exc:
        raise TreasuryError(f"serial {serial} already exists in series {series_code}") from exc
    bond_id = int(cur.lastrowid)
    for period in conn.execute(
        "SELECT * FROM coupon_periods WHERE series_id = ? ORDER BY start_date",
        (series["id"],),
    ):
        start = period["start_date"]
        rate = (
            series["post_call_rate_bp"]
            if parse_dt(start) >= parse_dt(series["coupon_paid_through"])
            else series["coupon_rate_bp"]
        )
        amount = coupon_amount(int(series["face_cents"]), int(rate), start, period["end_date"])
        conn.execute(
            """INSERT INTO coupons(bond_id, period_start, period_end, pay_date, amount_cents)
               VALUES (?,?,?,?,?)""",
            (bond_id, start, period["end_date"], period["pay_date"], amount),
        )
    conn.commit()
    return bond_id


def _bond_row(conn: sqlite3.Connection, series_code: str, serial: str) -> sqlite3.Row:
    series = _series_row(conn, series_code)
    row = conn.execute(
        "SELECT * FROM bonds WHERE series_id = ? AND serial = ?",
        (series["id"], serial),
    ).fetchone()
    if row is None:
        raise TreasuryError(f"unknown bond {series_code}/{serial}")
    return row


def holder_at(conn: sqlite3.Connection, bond_id: int, as_of: Optional[str] = None) -> int:
    """Return the holder of record for a bond at (or before) ``as_of``."""
    if as_of is None:
        last = conn.execute(
            "SELECT to_holder_id FROM transfers WHERE bond_id = ? ORDER BY confirmed_at DESC, id DESC LIMIT 1",
            (bond_id,),
        ).fetchone()
        if last:
            return int(last["to_holder_id"])
        orig = conn.execute(
            "SELECT original_holder_id FROM bonds WHERE id = ?", (bond_id,)
        ).fetchone()
        return int(orig["original_holder_id"])
    cutoff = end_of_day(as_of)
    last = conn.execute(
        """SELECT to_holder_id FROM transfers
           WHERE bond_id = ? AND confirmed_at <= ?
           ORDER BY confirmed_at DESC, id DESC LIMIT 1""",
        (bond_id, cutoff),
    ).fetchone()
    if last:
        return int(last["to_holder_id"])
    orig = conn.execute(
        "SELECT original_holder_id, created_at FROM bonds WHERE id = ?", (bond_id,)
    ).fetchone()
    if parse_dt(orig["created_at"]) > parse_dt(cutoff):
        raise TreasuryError("bond did not exist at the requested as-of date")
    return int(orig["original_holder_id"])


def transfer_bond(
    conn: sqlite3.Connection,
    series_code: str,
    serial: str,
    to_holder_name: str,
    confirmed_at: str,
    note: Optional[str] = None,
) -> int:
    """Record an on-screen confirmed transfer (does not cancel a call)."""
    bond = _bond_row(conn, series_code, serial)
    if bond["status"] != "outstanding":
        raise TreasuryError(f"cannot transfer {serial}: status is {bond['status']}")
    confirmed = norm_dt(confirmed_at)
    frm = holder_at(conn, int(bond["id"]), confirmed)
    to_id = get_or_create_holder(conn, to_holder_name)
    cur = conn.execute(
        """INSERT INTO transfers(bond_id, from_holder_id, to_holder_id, confirmed_at, note)
           VALUES (?,?,?,?,?)""",
        (int(bond["id"]), frm, to_id, confirmed, note),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Announcements & amendments
# ---------------------------------------------------------------------------

def _snapshot_holder(conn: sqlite3.Connection, ann_id: int, bond_id: int, cutoff: str) -> int:
    h = holder_at(conn, bond_id, cutoff)
    conn.execute(
        "INSERT INTO announcement_holders(announcement_id, bond_id, holder_id) VALUES (?,?,?)",
        (ann_id, bond_id, h),
    )
    return h


def _next_sequence(conn: sqlite3.Connection, ann_id: int) -> int:
    row = conn.execute(
        "SELECT MAX(sequence) AS s FROM announcement_bonds WHERE announcement_id = ?",
        (ann_id,),
    ).fetchone()
    return int(row["s"] or 0) + 1


def _named_in_other(conn: sqlite3.Connection, bond_id: int, ann_id: int) -> bool:
    dup = conn.execute(
        """SELECT 1 FROM announcement_bonds ab
           JOIN announcements a ON a.id = ab.announcement_id
           WHERE ab.bond_id = ? AND a.id <> ?""",
        (bond_id, ann_id),
    ).fetchone()
    return dup is not None


def create_announcement(
    conn: sqlite3.Connection,
    label: str,
    series_code: str,
    redemption_date: str,
    registration_cutoff: str,
    bond_serials: Sequence[str],
    created_at: Optional[str] = None,
    note: Optional[str] = None,
) -> int:
    """Register a call announcement naming a specific subset of serials."""
    series = _series_row(conn, series_code)
    if not bond_serials:
        raise TreasuryError("announcement must name at least one serial")
    created = norm_dt(created_at or now_iso())
    cutoff = norm_dt(registration_cutoff)
    try:
        cur = conn.execute(
            """INSERT INTO announcements(label, series_id, redemption_date,
                   registration_cutoff, created_at, note)
               VALUES (?,?,?,?,?,?)""",
            (label, series["id"], norm_dt(redemption_date), cutoff, created, note),
        )
    except sqlite3.IntegrityError as exc:
        raise TreasuryError(f"announcement {label} already exists") from exc
    ann_id = int(cur.lastrowid)
    for seq, serial in enumerate(bond_serials, start=1):
        bond = _bond_row(conn, series_code, serial)
        if bond["status"] != "outstanding":
            raise TreasuryError(f"{serial} is not outstanding; cannot announce")
        if _named_in_other(conn, int(bond["id"]), ann_id):
            raise TreasuryError(f"{serial} already named in another announcement")
        conn.execute(
            "INSERT INTO announcement_bonds(announcement_id, bond_id, sequence) VALUES (?,?,?)",
            (ann_id, int(bond["id"]), seq),
        )
        _snapshot_holder(conn, ann_id, int(bond["id"]), cutoff)
    conn.commit()
    return ann_id


def _announcement_row(conn: sqlite3.Connection, label: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM announcements WHERE label = ?", (label,)).fetchone()
    if row is None:
        raise TreasuryError(f"unknown announcement: {label}")
    return row


def amend_announcement(
    conn: sqlite3.Connection,
    label: str,
    amended_at: str,
    remove_serial: Optional[str] = None,
    add_serial: Optional[str] = None,
    reason: Optional[str] = None,
) -> int:
    """Swap a named serial in an existing announcement.

    Only the single named serial is affected; other names in the announcement
    and every other bond of the series are untouched.
    """
    ann = _announcement_row(conn, label)
    ann_id = int(ann["id"])
    series = conn.execute("SELECT * FROM series WHERE id = ?", (ann["series_id"],)).fetchone()
    removed_bond_id = None
    added_bond_id = None

    if remove_serial:
        removed = _bond_row(conn, series["code"], remove_serial)
        named = conn.execute(
            "SELECT 1 FROM announcement_bonds WHERE announcement_id = ? AND bond_id = ?",
            (ann_id, int(removed["id"])),
        ).fetchone()
        if not named:
            raise TreasuryError(f"{remove_serial} is not named in {label}")
        if removed["status"] != "outstanding":
            raise TreasuryError(f"{remove_serial} is already redeemed; cannot amend it out")
        removed_bond_id = int(removed["id"])

    if add_serial:
        added = _bond_row(conn, series["code"], add_serial)
        if added["status"] != "outstanding":
            raise TreasuryError(f"{add_serial} is not outstanding; cannot announce")
        already = conn.execute(
            "SELECT 1 FROM announcement_bonds WHERE announcement_id = ? AND bond_id = ?",
            (ann_id, int(added["id"])),
        ).fetchone()
        if already:
            raise TreasuryError(f"{add_serial} is already named in {label}")
        if _named_in_other(conn, int(added["id"]), ann_id):
            raise TreasuryError(f"{add_serial} already named in another announcement")
        added_bond_id = int(added["id"])

    if removed_bond_id is None and added_bond_id is None:
        raise TreasuryError("amendment must remove and/or add a serial")

    if removed_bond_id is not None:
        conn.execute(
            "DELETE FROM announcement_bonds WHERE announcement_id = ? AND bond_id = ?",
            (ann_id, removed_bond_id),
        )
        conn.execute(
            "DELETE FROM announcement_holders WHERE announcement_id = ? AND bond_id = ?",
            (ann_id, removed_bond_id),
        )
    if added_bond_id is not None:
        conn.execute(
            "INSERT INTO announcement_bonds(announcement_id, bond_id, sequence) VALUES (?,?,?)",
            (ann_id, added_bond_id, _next_sequence(conn, ann_id)),
        )
        _snapshot_holder(conn, ann_id, added_bond_id, ann["registration_cutoff"])

    cur = conn.execute(
        """INSERT INTO announcement_amendments(announcement_id, remove_bond_id,
               add_bond_id, amended_at, reason)
           VALUES (?,?,?,?,?)""",
        (ann_id, removed_bond_id, added_bond_id, norm_dt(amended_at), reason),
    )
    conn.commit()
    return int(cur.lastrowid)


def named_bonds(
    conn: sqlite3.Connection, ann_label: str, include_redeemed: bool = True
) -> list[sqlite3.Row]:
    ann = _announcement_row(conn, ann_label)
    rows = conn.execute(
        """SELECT b.*, ab.sequence, ah.holder_id
           FROM announcement_bonds ab
           JOIN bonds b ON b.id = ab.bond_id
           JOIN announcement_holders ah
                ON ah.announcement_id = ab.announcement_id AND ah.bond_id = ab.bond_id
           WHERE ab.announcement_id = ?
           ORDER BY ab.sequence""",
        (int(ann["id"]),),
    ).fetchall()
    if not include_redeemed:
        return [r for r in rows if r["status"] == "outstanding"]
    return list(rows)


# ---------------------------------------------------------------------------
# Redemption receipts (real cash, batch by batch)
# ---------------------------------------------------------------------------

def coupons_due_by(conn: sqlite3.Connection, bond_id: int, as_of: str) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM coupons
           WHERE bond_id = ? AND status IN ('scheduled','paid_partial')
             AND pay_date <= ?
           ORDER BY pay_date""",
        (bond_id, end_of_day(as_of)),
    ).fetchall()


def pending_coupon_cents(conn: sqlite3.Connection, bond_id: int, as_of: str) -> int:
    return sum(
        int(r["amount_cents"]) - int(r["paid_cents"]) for r in coupons_due_by(conn, bond_id, as_of)
    )


def apply_redemption_receipt(
    conn: sqlite3.Connection,
    announcement_label: str,
    receipt_label: str,
    amount_cents: int,
    received_at: str,
    bond_serials: Sequence[str],
    note: Optional[str] = None,
) -> dict:
    """Allocate a real redemption receipt to the serials it actually covers.

    The receipt is consumed serial by serial: accrued coupon first, then
    principal. A bond is only marked redeemed when its principal is fully
    allocated. Bonds not listed in ``bond_serials`` are untouched, and they
    keep their future coupons because they were not truly redeemed.
    """
    if amount_cents <= 0:
        raise TreasuryError("receipt amount must be positive")
    ann = _announcement_row(conn, announcement_label)
    series = conn.execute("SELECT * FROM series WHERE id = ?", (ann["series_id"],)).fetchone()

    named = {r["serial"]: r for r in named_bonds(conn, announcement_label)}
    if len(set(bond_serials)) != len(bond_serials):
        raise TreasuryError("duplicate serial in receipt batch")
    batches = []
    for serial in bond_serials:
        if serial not in named:
            raise TreasuryError(f"{serial} is not named in announcement {announcement_label}")
        bond = _bond_row(conn, series["code"], serial)
        if bond["status"] == "redeemed":
            raise TreasuryError(f"{serial} is already redeemed")
        batches.append(bond)

    received = norm_dt(received_at)
    try:
        conn.execute(
            """INSERT INTO redemption_receipts(announcement_id, label, amount_cents,
                   received_at, unapplied_cents, note)
               VALUES (?,?,?,?,?,?)""",
            (int(ann["id"]), receipt_label, int(amount_cents), received, int(amount_cents), note),
        )
    except sqlite3.IntegrityError as exc:
        raise TreasuryError(f"receipt {receipt_label} already exists") from exc
    receipt_id = int(
        conn.execute("SELECT id FROM redemption_receipts WHERE label = ?", (receipt_label,))
        .fetchone()["id"]
    )

    remaining = int(amount_cents)
    applied = []
    for bond in batches:
        bond_id = int(bond["id"])
        due = pending_coupon_cents(conn, bond_id, ann["redemption_date"])
        already_principal = int(
            conn.execute(
                "SELECT COALESCE(SUM(principal_cents),0) AS p FROM redemption_allocations WHERE bond_id = ?",
                (bond_id,),
            ).fetchone()["p"]
        )
        principal_outstanding = max(0, int(series["face_cents"]) - already_principal)

        coupon_part = min(remaining, due)
        remaining -= coupon_part
        principal_part = min(remaining, principal_outstanding)
        remaining -= principal_part

        if coupon_part == 0 and principal_part == 0:
            break
        conn.execute(
            """INSERT INTO redemption_allocations(receipt_id, bond_id, principal_cents,
                   coupon_cents, allocated_at)
               VALUES (?,?,?,?,?)""",
            (receipt_id, bond_id, principal_part, coupon_part, received),
        )
        if coupon_part:
            _apply_coupon_cash(conn, bond_id, coupon_part, ann["redemption_date"])
        total_principal = already_principal + principal_part
        if total_principal >= int(series["face_cents"]):
            _mark_redeemed(conn, bond_id, ann["redemption_date"])
        applied.append(
            {
                "serial": bond["serial"],
                "principal_cents": principal_part,
                "coupon_cents": coupon_part,
                "redeemed": total_principal >= int(series["face_cents"]),
            }
        )

    conn.execute(
        "UPDATE redemption_receipts SET unapplied_cents = ? WHERE id = ?",
        (remaining, receipt_id),
    )
    conn.commit()
    return {"receipt_id": receipt_id, "applied": applied, "unapplied_cents": remaining}


def _apply_coupon_cash(conn: sqlite3.Connection, bond_id: int, cash: int, as_of: str) -> None:
    for row in coupons_due_by(conn, bond_id, as_of):
        if cash <= 0:
            break
        room = int(row["amount_cents"]) - int(row["paid_cents"])
        take = min(cash, room)
        if take <= 0:
            continue
        new_paid = int(row["paid_cents"]) + take
        status = "paid" if new_paid >= int(row["amount_cents"]) else "paid_partial"
        conn.execute(
            "UPDATE coupons SET paid_cents = ?, status = ? WHERE id = ?",
            (new_paid, status, int(row["id"])),
        )
        cash -= take


def _mark_redeemed(conn: sqlite3.Connection, bond_id: int, redemption_date: str) -> None:
    conn.execute(
        """UPDATE bonds SET status = 'redeemed', redeemed_at = ?, called_at = ?
           WHERE id = ?""",
        (norm_dt(redemption_date), norm_dt(redemption_date), bond_id),
    )
    # Future coupons terminate with the true redemption.
    for row in conn.execute(
        "SELECT * FROM coupons WHERE bond_id = ? AND status IN ('scheduled','paid_partial')",
        (bond_id,),
    ).fetchall():
        if parse_dt(row["pay_date"]) > parse_dt(redemption_date):
            conn.execute("UPDATE coupons SET status = 'cancelled' WHERE id = ?", (int(row["id"]),))


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def _holder_name(conn: sqlite3.Connection, holder_id: int) -> str:
    return conn.execute("SELECT name FROM holders WHERE id = ?", (holder_id,)).fetchone()["name"]


def holder_report(
    conn: sqlite3.Connection, holder_name: str, as_of: Optional[str] = None
) -> dict:
    """Per-holder receivable, cash actually received and uncalled face."""
    holder = get_holder(conn, holder_name)
    hid = int(holder["id"])
    bonds = []
    for bond in conn.execute(
        """SELECT b.*, s.code AS series_code, s.face_cents
           FROM bonds b JOIN series s ON s.id = b.series_id
           ORDER BY s.code, b.serial"""
    ).fetchall():
        if holder_at(conn, int(bond["id"]), as_of) != hid:
            continue
        alloc = conn.execute(
            """SELECT COALESCE(SUM(principal_cents),0) AS p,
                      COALESCE(SUM(coupon_cents),0) AS c
               FROM redemption_allocations WHERE bond_id = ?""",
            (int(bond["id"]),),
        ).fetchone()
        frm = conn.execute(
            """SELECT a.label FROM announcement_bonds ab
               JOIN announcements a ON a.id = ab.announcement_id
               WHERE ab.bond_id = ? ORDER BY a.id DESC LIMIT 1""",
            (int(bond["id"]),),
        ).fetchone()
        entry = {
            "series": bond["series_code"],
            "serial": bond["serial"],
            "status": bond["status"],
            "face_cents": int(bond["face_cents"]),
            "announcement": frm["label"] if frm else None,
            "principal_received_cents": int(alloc["p"]),
            "coupon_received_cents": int(alloc["c"]),
        }
        if bond["status"] == "redeemed":
            entry["future_coupons_cancelled"] = int(
                conn.execute(
                    "SELECT COUNT(*) AS n FROM coupons WHERE bond_id = ? AND status = 'cancelled'",
                    (int(bond["id"]),),
                ).fetchone()["n"]
            )
            entry["uncalled_face_cents"] = 0
            entry["next_coupon"] = None
        else:
            entry["uncalled_face_cents"] = int(bond["face_cents"])
            nxt = conn.execute(
                """SELECT * FROM coupons WHERE bond_id = ? AND status = 'scheduled'
                   ORDER BY pay_date LIMIT 1""",
                (int(bond["id"]),),
            ).fetchone()
            entry["next_coupon"] = dict(nxt) if nxt else None
            entry["future_coupons_cancelled"] = 0
        bonds.append(entry)
    return {"holder": holder_name, "bonds": bonds}


def announcement_report(conn: sqlite3.Connection, label: str) -> dict:
    ann = _announcement_row(conn, label)
    series = conn.execute("SELECT code FROM series WHERE id = ?", (ann["series_id"],)).fetchone()
    rows = []
    for b in named_bonds(conn, label):
        alloc = conn.execute(
            """SELECT COALESCE(SUM(principal_cents),0) AS p,
                      COALESCE(SUM(coupon_cents),0) AS c
               FROM redemption_allocations WHERE bond_id = ?""",
            (int(b["id"]),),
        ).fetchone()
        cancelled = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM coupons WHERE bond_id = ? AND status = 'cancelled'",
                (int(b["id"]),),
            ).fetchone()["n"]
        )
        rows.append(
            {
                "serial": b["serial"],
                "sequence": int(b["sequence"]),
                "holder_at_cutoff": _holder_name(conn, int(b["holder_id"])),
                "status": b["status"],
                "principal_received_cents": int(alloc["p"]),
                "coupon_received_cents": int(alloc["c"]),
                "future_coupons_cancelled": cancelled,
            }
        )
    return {
        "label": label,
        "series": series["code"],
        "redemption_date": ann["redemption_date"],
        "registration_cutoff": ann["registration_cutoff"],
        "bonds": rows,
    }


def coupon_inquiry(conn: sqlite3.Connection, series_code: str) -> dict:
    """Recall, for each coupon period, the old announcement and the holder
    of record at its cutoff. Proves that called serials terminate future
    coupon income while uncalled serials keep theirs, and that audit can
    still see who held each serial."""
    series = _series_row(conn, series_code)
    periods = conn.execute(
        "SELECT * FROM coupon_periods WHERE series_id = ? ORDER BY pay_date",
        (int(series["id"]),),
    ).fetchall()
    bonds = conn.execute(
        "SELECT * FROM bonds WHERE series_id = ? ORDER BY serial", (int(series["id"]),)
    ).fetchall()
    out = []
    for p in periods:
        per_bond = []
        for b in bonds:
            coupon = conn.execute(
                """SELECT status, amount_cents, paid_cents FROM coupons
                   WHERE bond_id = ? AND period_start = ? AND period_end = ?""",
                (int(b["id"]), p["start_date"], p["end_date"]),
            ).fetchone()
            call = conn.execute(
                """SELECT a.label, a.registration_cutoff, ah.holder_id
                   FROM announcement_bonds ab
                   JOIN announcements a ON a.id = ab.announcement_id
                   JOIN announcement_holders ah
                        ON ah.announcement_id = ab.announcement_id AND ah.bond_id = ab.bond_id
                   WHERE ab.bond_id = ? ORDER BY a.id DESC LIMIT 1""",
                (int(b["id"]),),
            ).fetchone()
            per_bond.append(
                {
                    "serial": b["serial"],
                    "status": b["status"],
                    "coupon_status": coupon["status"] if coupon else None,
                    "coupon_amount_cents": int(coupon["amount_cents"]) if coupon else 0,
                    "coupon_paid_cents": int(coupon["paid_cents"]) if coupon else 0,
                    "called_by": call["label"] if call else None,
                    "call_cutoff": call["registration_cutoff"] if call else None,
                    "holder_at_cutoff": _holder_name(conn, int(call["holder_id"])) if call else None,
                }
            )
        out.append({"period": dict(p), "bonds": per_bond})
    return {"series": series_code, "periods": out}
