"""学校折算台命令行（针对 SQLite 文件，全部虚构币种/数据）。

示例::

    python3 -m schoolfx.cli init /tmp/fx.sqlite
    python3 -m schoolfx.cli avail /tmp/fx.sqlite C-MECH 2026-12-08T10:00:00
    python3 -m schoolfx.cli transfer /tmp/fx.sqlite RC-T-0800 C-FXLAB XLG \
        2026-12-08 2026-12-08T10:30:00
    python3 -m schoolfx.cli trace /tmp/fx.sqlite RDM-2026-1107
    python3 -m schoolfx.cli seats /tmp/fx.sqlite 2026-12-08
    python3 -m schoolfx.cli integrity /tmp/fx.sqlite
"""

from __future__ import annotations

import argparse
import sys

from . import calendar, funds, ledger, service, slips
from .db import connect
from .money import format_money
from .scenario import (
    seed_calendar,
    seed_currencies,
    seed_funds,
    seed_rates,
)


def _open(path: str):
    return connect(path)


def cmd_init(args):
    conn = _open(args.path)
    seed_currencies(conn)
    seed_calendar(conn)
    seed_rates(conn)
    seed_funds(conn)
    print("seeded fictional currencies XUE/XKE/XLG, calendar, rates and receipts")
    print("  receipts RC-S-1000 (sample, received) and RC-T-0800 (teaching, received)")
    print("  RC-S-PENDING is explicitly NOT received and can never be moved")


def cmd_avail(args):
    conn = _open(args.path)
    rows = funds.availability_report(conn, args.course, args.as_of)
    if not rows:
        print("(no moveable received cash for this course at this time)")
    for r in rows:
        print(f"  {r['receipt_no']} redemption={r['redemption_no']} "
              f"nature={r['fund_nature']} book={r['ledger_book']} "
              f"nominal={r['nominal_currency']} available={r['available_text']}")


def cmd_transfer(args):
    conn = _open(args.path)
    try:
        out = service.internal_transfer(
            conn, args.receipt, args.course, args.to_ccy,
            args.rate_date, args.as_of,
        )
    except service.ServiceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    p = out["posting"]
    print(f"slip {out['slip']['slip_no']} [{p['status']}] seat={out['seat_no']} "
          f"rounding={p['rounding_text']}")


def cmd_trace(args):
    conn = _open(args.path)
    trace = slips.trace_redemption(conn, args.redemption_no)
    print(f"redemption {trace['redemption_no']}")
    for rec in trace["receipts"]:
        courses = [c["course_code"] for c in rec["courses"] if c["revoked_at"] is None]
        seg_ccys = [s["currency"] for s in rec["segments"]]
        print(f"  receipt {rec['receipt_no']} book={rec['ledger_book']} "
              f"nature={rec['fund_nature']} received={bool(rec['received'])} "
              f"amount={format_money(rec['amount_units'], rec['decimals'], rec['currency'])} "
              f"courses={courses} nominal_segments={seg_ccys}")
    for s in trace["slips"]:
        print(f"  slip {s['slip_no']} v{s['version']} [{s['status']}] "
              f"{s['from_currency']}->{s['to_currency']} course={s['target_course']} "
              f"rate_date={s['rate_date']} key={s['business_key']} entries={len(s['entries'])}")


def cmd_seats(args):
    for s in calendar.seat_report(_open(args.path), args.day):
        print(f"  seat {s['seat_no']} on {s['seat_date']}: {s['status']} "
              f"slip_id={s['slip_id']} reason={s['withdraw_reason']}")


def cmd_integrity(args):
    conn = _open(args.path)
    report = ledger.integrity_report(conn)
    if not report:
        print("(no slips)")
        return 0
    ok = True
    for slip_no, item in report.items():
        flag = "OK " if item["ok"] else "BAD"
        ok = ok and item["ok"]
        print(f"  [{flag}] {slip_no} [{item['status']}] "
              f"debit={item['debit']} credit={item['credit']} {item['reason']}")
    print(f"reversal nets zero: {ledger.reversal_nets_zero(conn)}")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="schoolfx.cli", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init"); s.add_argument("path"); s.set_defaults(func=cmd_init)
    s = sub.add_parser("avail")
    s.add_argument("path"); s.add_argument("course"); s.add_argument("as_of")
    s.set_defaults(func=cmd_avail)
    s = sub.add_parser("transfer")
    s.add_argument("path"); s.add_argument("receipt"); s.add_argument("course")
    s.add_argument("to_ccy"); s.add_argument("rate_date"); s.add_argument("as_of")
    s.set_defaults(func=cmd_transfer)
    s = sub.add_parser("trace")
    s.add_argument("path"); s.add_argument("redemption_no")
    s.set_defaults(func=cmd_trace)
    s = sub.add_parser("seats")
    s.add_argument("path"); s.add_argument("day"); s.set_defaults(func=cmd_seats)
    s = sub.add_parser("integrity")
    s.add_argument("path"); s.set_defaults(func=cmd_integrity)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
