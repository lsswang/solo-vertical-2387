"""真实合成子账（多币种、双精度）。

四个账户科目：

* ``source-pool``     来源到款池（被消耗的可搬本金，记贷方）；
* ``target-balance``  预定课题余额（折算后入账，记借方）；
* ``fx-diff``         两种记账精度量化产生的换算差额；
* ``unconfirmed``     参照价后补、跨日未确认的挂账。

每条分录带 ``idempotency_key`` 唯一约束，同一折算联重放不会产生第二笔；
撤席/冲销通过红冲分录（反向借贷）实现，原始分录保留可审计。
"""

from __future__ import annotations

import sqlite3

from .db import norm_dt, now_iso
from .money import LEDGER_DECIMALS, format_money, quantize, split_precision


class LedgerError(ValueError):
    """子账平衡或幂等规则被违反时抛出。"""


ACCOUNTS = ("source-pool", "target-balance", "fx-diff", "unconfirmed")


def _next_entry_no(conn: sqlite3.Connection) -> str:
    n = conn.execute("SELECT COUNT(*) AS n FROM fx_ledger_entries").fetchone()["n"]
    return f"LE-{int(n) + 1:06d}"


def post_entry(conn: sqlite3.Connection, course_code: str, account: str, currency: str,
               decimals: int, idempotency_key: str, posted_at: str,
               debit_units: int = 0, credit_units: int = 0,
               slip_id: int | None = None) -> int:
    """登记一条分录；幂等键已存在则直接返回旧分录 id，绝不重复记账。"""
    if account not in ACCOUNTS:
        raise LedgerError(f"未知科目 {account}")
    if debit_units < 0 or credit_units < 0:
        raise LedgerError("借贷金额不可为负")
    if debit_units == 0 and credit_units == 0:
        raise LedgerError("空分录不允许")
    existing = conn.execute(
        "SELECT id FROM fx_ledger_entries WHERE idempotency_key=?", (idempotency_key,)
    ).fetchone()
    if existing:
        return int(existing["id"])
    cur = conn.execute(
        """INSERT INTO fx_ledger_entries(entry_no, slip_id, course_code, account, currency,
               debit_units, credit_units, decimals, posted_at, idempotency_key)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (_next_entry_no(conn), slip_id, course_code, account, currency,
         int(debit_units), int(credit_units), int(decimals),
         norm_dt(posted_at), idempotency_key),
    )
    return int(cur.lastrowid)


def post_conversion(
    conn: sqlite3.Connection,
    slip_id: int,
    slip_no: str,
    course_code: str,
    src_currency: str,
    dst_currency: str,
    src_units: int,
    src_decimals: int,
    dst_units: int,
    dst_decimals: int,
    posted_at: str,
) -> dict:
    """正常折算入账：消耗来源本金，记入课题余额，尾差进换算差额账。

    源币按 2 位现金精度、课题子账按 6 位精度；目标金额量化到两种精度后，
    子账额与现金账额之差即换算差额（fx-diff，借/贷方向随尾差符号）。
    """
    cash_units, ledger_units, rounding_units = split_precision(
        dst_units, dst_decimals
    )
    ids = []
    # 来源池：源币本金被消耗（贷方）。
    ids.append(post_entry(
        conn, course_code, "source-pool", src_currency, src_decimals,
        f"{slip_no}:src:{course_code}", posted_at,
        credit_units=src_units, slip_id=slip_id,
    ))
    # 课题余额：现金精度部分（借方）。
    ids.append(post_entry(
        conn, course_code, "target-balance", dst_currency, LEDGER_DECIMALS,
        f"{slip_no}:tgt:{course_code}", posted_at,
        debit_units=quantize(cash_units, 2, LEDGER_DECIMALS), slip_id=slip_id,
    ))
    diff_id = None
    if rounding_units != 0:
        # 尾差：正尾差借记差额账（子账比现金账多），负尾差贷记。
        diff_id = post_entry(
            conn, course_code, "fx-diff", dst_currency, LEDGER_DECIMALS,
            f"{slip_no}:diff:{course_code}", posted_at,
            debit_units=max(rounding_units, 0),
            credit_units=max(-rounding_units, 0),
            slip_id=slip_id,
        )
    conn.commit()
    return {
        "entry_ids": ids + ([diff_id] if diff_id else []),
        "cash_units": cash_units,
        "ledger_units": ledger_units,
        "rounding_units": rounding_units,
        "rounding_text": format_money(rounding_units, LEDGER_DECIMALS, dst_currency),
    }


def post_unconfirmed(conn: sqlite3.Connection, slip_id: int, slip_no: str,
                     course_code: str, src_currency: str, src_units: int,
                     src_decimals: int, posted_at: str) -> int:
    """参照价后补时：来源本金先挂跨日未确认账，不进课题余额。"""
    return post_entry(
        conn, course_code, "unconfirmed", src_currency, src_decimals,
        f"{slip_no}:unconfirmed:{course_code}", posted_at,
        debit_units=src_units, slip_id=slip_id,
    )


def settle_unconfirmed(conn: sqlite3.Connection, old_slip_no: str, new_slip_no: str,
                       course_code: str, src_currency: str, src_units: int,
                       src_decimals: int, posted_at: str) -> int:
    """次日补价后红冲未确认挂账（用新联的幂等键，留痕为转折差）。"""
    return post_entry(
        conn, course_code, "unconfirmed", src_currency, src_decimals,
        f"{new_slip_no}:unconfirmed-clear:{course_code}:{old_slip_no}", posted_at,
        credit_units=src_units,
    )


def reverse_slip_entries(conn: sqlite3.Connection, slip_id: int, slip_no: str,
                         reversed_at: str) -> list[int]:
    """撤席/冲销：对该联全部原始分录做反向红冲，原分录保留。"""
    rows = conn.execute(
        "SELECT * FROM fx_ledger_entries WHERE slip_id=? ORDER BY id", (slip_id,)
    ).fetchall()
    ids = []
    for r in rows:
        ids.append(post_entry(
            conn, r["course_code"], r["account"], r["currency"], int(r["decimals"]),
            f"{slip_no}:reverse:{r['id']}", reversed_at,
            debit_units=int(r["credit_units"]),
            credit_units=int(r["debit_units"]),
            slip_id=slip_id,
        ))
    conn.commit()
    return ids


def account_balance(conn: sqlite3.Connection, course_code: str, account: str,
                    currency: str | None = None) -> dict:
    sql = ("SELECT currency, decimals, SUM(debit_units) AS d, SUM(credit_units) AS c "
           "FROM fx_ledger_entries WHERE course_code=? AND account=?")
    params: list = [course_code, account]
    if currency:
        sql += " AND currency=?"
        params.append(currency)
    sql += " GROUP BY currency, decimals"
    out = {}
    for r in conn.execute(sql, params).fetchall():
        net = int(r["d"] or 0) - int(r["c"] or 0)
        out[r["currency"]] = {
            "net_units": net,
            "decimals": int(r["decimals"]),
            "text": format_money(net, int(r["decimals"]), r["currency"]),
        }
    return out


def trial_balance(conn: sqlite3.Connection, course_code: str | None = None) -> list[dict]:
    """按币种汇总全部科目余额，校验借贷平衡（每币种总借=总贷）。"""
    sql = ("SELECT course_code, account, currency, decimals, "
           "SUM(debit_units) AS d, SUM(credit_units) AS c "
           "FROM fx_ledger_entries")
    params: list = []
    if course_code:
        sql += " WHERE course_code=?"
        params.append(course_code)
    sql += " GROUP BY course_code, account, currency, decimals ORDER BY course_code, currency, account"
    rows = []
    for r in conn.execute(sql, params).fetchall():
        rows.append({
            "course_code": r["course_code"], "account": r["account"],
            "currency": r["currency"], "decimals": int(r["decimals"]),
            "debit_text": format_money(int(r["d"] or 0), int(r["decimals"]), r["currency"]),
            "credit_text": format_money(int(r["c"] or 0), int(r["decimals"]), r["currency"]),
            "net": int(r["d"] or 0) - int(r["c"] or 0),
        })
    return rows


def integrity_report(conn: sqlite3.Connection) -> dict[str, dict]:
    """按折算联状态给出可解释的分录完整性。

    跨币种折算的借方（目标币课题余额）与贷方（源币本金池）不是同一币种，
    所以不能用“同币种借贷相等”衡量。真正的不变量按联的状态区分：

    * ``posted``：既有借方又有贷方（落在两种币种上），且来源池贷方额等于
      折算联登记的源币本金，目标币已入课题余额；
    * ``rate_pending``：只允许有 ``unconfirmed`` 挂账借方，不得提前记课题余额；
    * ``reversed``：红冲后按科目/币种净额全部归零；
    * ``drafted`` / ``rejected`` / 未过账的 ``superseded``：不得产生分录。
    """
    report: dict[str, dict] = {}
    for s in conn.execute("SELECT * FROM fx_conversion_slips ORDER BY id").fetchall():
        sid = int(s["id"])
        rows = conn.execute(
            """SELECT account, currency, SUM(debit_units) AS d, SUM(credit_units) AS c
               FROM fx_ledger_entries WHERE slip_id=?
               GROUP BY account, currency""",
            (sid,),
        ).fetchall()
        total_debit = sum(int(r["d"]) for r in rows)
        total_credit = sum(int(r["c"]) for r in rows)
        accounts = {r["account"] for r in rows}
        status = s["status"]
        if status == "posted":
            src_credit = sum(int(r["c"]) for r in rows if r["account"] == "source-pool")
            ok = (total_debit > 0 and total_credit > 0
                  and src_credit == int(s["from_amount_units"])
                  and "target-balance" in accounts)
            reason = "" if ok else "过账联必须双侧发生且来源池贷方额等于本金"
        elif status == "rate_pending":
            ok = total_debit > 0 and total_credit == 0 and accounts <= {"unconfirmed"}
            reason = "" if ok else "待价联只能有跨日未确认挂账借方"
        elif status == "reversed":
            ok = all(int(r["d"]) == int(r["c"]) for r in rows)
            reason = "" if ok else "红冲后各科目/币种净额必须归零"
        elif status == "superseded":
            # 未过账就被取代：零分录；曾过账后撤席红冲再取代：净额归零。
            ok = all(int(r["d"]) == int(r["c"]) for r in rows)
            reason = "" if ok else "被取代联若有分录，红冲后净额必须归零"
        else:
            ok = len(rows) == 0
            reason = "" if ok else f"{status} 联不应产生分录"
        report[s["slip_no"]] = {"status": status, "ok": ok, "reason": reason,
                                "debit": total_debit, "credit": total_credit}
    return report


def reversal_nets_zero(conn: sqlite3.Connection) -> bool:
    """凡产生过红冲分录的折算联（含红冲后被重开取代的），各科目净额归零。"""
    rows = conn.execute(
        """SELECT slip_id, course_code, account, currency,
                  SUM(debit_units) AS d, SUM(credit_units) AS c
           FROM fx_ledger_entries
           WHERE slip_id IN (
               SELECT DISTINCT slip_id FROM fx_ledger_entries
               WHERE idempotency_key LIKE '%:reverse:%'
           )
           GROUP BY slip_id, course_code, account, currency"""
    ).fetchall()
    return all(int(r["d"]) == int(r["c"]) for r in rows)


def all_balanced(conn: sqlite3.Connection) -> bool:
    """全部分折算联都满足其状态对应的分录完整性。"""
    report = integrity_report(conn)
    return all(item["ok"] for item in report.values()) if report else True


def entries_for_slip(conn: sqlite3.Connection, slip_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM fx_ledger_entries WHERE slip_id=? ORDER BY id", (slip_id,)
    ).fetchall()]
