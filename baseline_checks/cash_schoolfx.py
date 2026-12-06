"""cash.py —— 先弄清“原收款时间相同、用途改掉时的可用性”。

同一笔可用赎回款先给了样账；教学账能不能做跨币种汇总，不取决于余额是否到账，
而取决于这笔真实到款在该时刻：(1) 是否真正收实；(2) 是否仍授权给该课题；
(3) 还有多少未被未了结折算联锁住。诚信核算员只认到账券款，券款尚未收实
不得成为折算的可搬本金。

本脚本只使用虚构币种 XUE/XKE/XLG 与虚构数据，断言下列结论：

* 只改用途（课题授权）时，到账时间、金额、款项性质完全不变；
* 用途改掉后，原课题立即失去这笔钱，新课题获得等额可用性；
* 未收实券款对任何课题的可搬本金恒为 0，开折算联会被拒绝。
"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from schoolfx import funds, ledger, slips
from schoolfx.scenario import (
    CCY_XKE,
    COURSE_FXLAB,
    COURSE_MECH,
    D0,
    new_book,
)

# (a) 用途未改：同一到账时刻，样账赎回款对力学课题完全可用。
conn_a = new_book()
t0 = f"{D0}T09:30:00"
before = funds.available_units(conn_a, "RC-S-1000", COURSE_MECH, t0)
assert before == 1000 * 100, before

# (b) 只改用途：到账时间、金额、款项性质一律不动，仅撤换可使用课题。
conn_b = new_book()
rec_before = funds.get_receipt(conn_b, "RC-S-1000")
funds.change_purpose(
    conn_b, "RC-S-1000", [COURSE_FXLAB], changed_at=f"{D0}T09:45:00",
    note="用途改掉：力学 -> 汇率沙盘；到账事实不变",
)
rec_after = funds.get_receipt(conn_b, "RC-S-1000")

# 原收款时间相同（用途改掉不触碰任何到账事实）。
assert rec_before["received_at"] == rec_after["received_at"]
assert rec_before["amount_units"] == rec_after["amount_units"]
assert rec_before["fund_nature"] == rec_after["fund_nature"]
assert rec_before["redemption_no"] == rec_after["redemption_no"]

# 可用性随用途改变：原课题归零，新课题拿到等额可用本金。
t1 = f"{D0}T10:00:00"
mech_after = funds.available_units(conn_b, "RC-S-1000", COURSE_MECH, t1)
fxlab_after = funds.available_units(conn_b, "RC-S-1000", COURSE_FXLAB, t1)
assert mech_after == 0, mech_after
assert fxlab_after == 1000 * 100, fxlab_after

# 原课题再开折算联必须被挡下（钱还在，但已不供该课题使用）。
try:
    slips.create_slip(conn_b, "RC-S-1000", COURSE_MECH, CCY_XKE, D0, t1)
except slips.SlipError as exc:
    blocked = str(exc)
else:  # pragma: no cover - 防御性
    raise AssertionError("用途改掉后原课题的折算联不应被受理")
assert "不供课题" in blocked

# 铁律：券款尚未收实，永远不是可搬本金，也开不出折算联。
for course in (COURSE_MECH, COURSE_FXLAB):
    assert funds.available_units(conn_b, "RC-S-PENDING", course, t1) == 0
try:
    slips.create_slip(conn_b, "RC-S-PENDING", COURSE_MECH, CCY_XKE, D0, t1)
except slips.SlipError as exc:
    pending_blocked = str(exc)
else:  # pragma: no cover
    raise AssertionError("未收实券款不得成为可搬本金")
assert "尚未收实" in pending_blocked

# 全账此刻没有任何越权分录（被挡的折算联不产生子账分录）。
assert ledger.all_balanced(conn_b)

print("同一到账事实（时间/金额/款项性质/赎回号）不变，仅用途改掉：")
print(f"  改用途前 {COURSE_MECH} 可用 = {before} 最小单位")
print(f"  改用途后 {COURSE_MECH} 可用 = {mech_after}；{COURSE_FXLAB} 可用 = {fxlab_after}")
print(f"  原课题折算联被挡：{blocked}")
print(f"  未收实券款被挡  ：{pending_blocked}")
print("结论：可用性由真实收实 + 课题授权 + 未锁本金共同决定，余额到账不等于可跨币种搬。")
