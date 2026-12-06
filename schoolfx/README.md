# 学校内账跨币种折算台（内部模拟 · 仅虚构币种与数据）

无第三方依赖（仅标准库）、SQLite 持久化的跨币种折算模型。所有币种均为虚构：

| 代码 | 含义 | 记账精度 |
| --- | --- | --- |
| `XUE` | 学券元（样账名义币） | 2 位（现金账精度） |
| `XKE` | 课壳元（教学账名义币） | 2 位（现金账精度） |
| `XLG` | 实验楼记账币 | 6 位（合成子账精度） |

## 题目要求 → 实现位置

| 题目要求 | 实现 |
| --- | --- |
| 同一笔可用赎回款先给样账，另一本教学账能否跨币种汇总 | 余额不会“一到便搬”；必须开**折算联** `slips.create_slip` 并过账后才在子账形成跨币种余额 |
| 诚信核算员只认到账券款；申报人不保证余额可即搬 | `funds.available_units` 同时校验真实收实、课题授权、未锁本金 |
| 用 cash.py 弄清“收款时间相同、用途改掉”的可用性 | `baseline_checks/cash_schoolfx.py` + `funds.change_purpose`（只动课题授权，不碰到账事实） |
| 外币参照价有时后补一天 | `fx.set_rate` 对晚于所属日的登记写 `fx_rate_backfills`；待价联 `rate_pending` 挂 `unconfirmed` |
| 给实际到款标款项性质、可供课题、每段名义币种 | `fx_fund_receipts.fund_nature`、`fx_fund_courses`、`fx_fund_segments` |
| 生成能从赎回号追到的学校内账折算联 | 每张联带 `redemption_no`；`slips.trace_redemption` 追到到款、名义段、授权、逐行、分录 |
| 券款未收实不得成为可搬本金 | `received=0` 的到款可用性恒为 0，开联直接拒绝（`RC-S-PENDING`） |
| 独立模拟货币日历 | `calendar.py`：营业日、币种签发窗、可撤回轧账席位 |
| 两种账户记账精度 | `money.CASH_DECIMALS=2`、`money.LEDGER_DECIMALS=6`；尾差进 `fx-diff` |
| 可撤回的轧账位 | `fx_gl_seats` + `service.withdraw_execution_seat`（撤席红冲、本金解锁） |
| 消耗折算联，在合成子账转移课题余额、写换算差额与跨日未确认 | `ledger.post_conversion` / `post_unconfirmed` / `settle_unconfirmed` |
| 可按旧键查询 | 稳定 `business_key`；`slips.find_by_business_key` 返回全部版本 |
| 改变实际来源可用范围再重开相同单 | `service.reopen_with_new_source` → 旧联 `superseded`、新联版本 +1、键不变 |
| 来源不变，撤下总账管理员对某折算日的执行席 | `withdraw_execution_seat` 只红冲联与席位，到款授权/金额不动 |
| 正常办成两侧都在签发窗的内部移账 | `service.internal_transfer` 强制 `both_windows_open`，窗外联留痕 `rejected` |
| A 表盖章可次日补折差；B 表晚班齐料，跨天前只剩 1 席位 | 路径甲 `provisional_carry` + `settle_carry_next_day`；路径乙 `batched_approve` |
| 不把同一入款在次日多作一笔初始资本 | `fx_provisional_carry` 按 (到款,课题,open) 唯一；次日只核销占位，不新增资本 |

## 两条正常日路径（A/B 两表，跨天前仅 1 席位）

* **路径甲（已落地为默认演示）——按签表时点暂结、次日转折差**
  甲试算表已盖章，先占今日唯一席位开临时结转联（`rate_pending` + 跨日未确认挂账）；
  乙表晚班才齐料，今日 `0 席位` 被拒排队。次日参照价补齐，甲红冲未确认、
  转折差正式批结（核销临时占位，`new_initial_capital=False`），乙再正常批结。
* **路径乙——待双币种时点齐备一次批结**
  预留 2 席位并在窗内补齐参照价，`batched_approve` 两张表当天直接正式过账，
  不占用临时结转。

两条路径都通过 `ledger.integrity_report` 的状态化完整性检查。

## 换算差额从哪里来

全程整数运算，参照价解析为整数比（`money.parse_rate`）。6 位子账金额量化到
2 位现金账时的尾差不被吞掉，而是单独记入 `fx-diff`。例如
`800.00 XKE × 3.123456 = 2498.764800 XLG`，现金账记 `2498.76`，换算差额
`0.004800 XLG`。

## 运行

```bash
python3 -m schoolfx.scenario                 # 六个情形的可读报告
python3 baseline_checks/cash_schoolfx.py     # cash.py：用途改掉 vs 可用性
python3 -m unittest tests.test_schoolfx -v   # 18 个折算台行为测试
python3 -m unittest discover -s tests        # 含基线共 36 个测试

python3 -m schoolfx.cli init /tmp/fx.sqlite
python3 -m schoolfx.cli avail /tmp/fx.sqlite C-MECH 2026-12-08T10:00:00
python3 -m schoolfx.cli transfer /tmp/fx.sqlite RC-T-0800 C-FXLAB XLG \
    2026-12-08 2026-12-08T10:30:00
python3 -m schoolfx.cli trace /tmp/fx.sqlite RDM-2026-1107
python3 -m schoolfx.cli integrity /tmp/fx.sqlite
```

## 模块

* `money.py` 多币种整数金额、双精度、量化与整数比换算
* `db.py` `fx_` 前缀表结构（与既有 treasury 表隔离，可同库存放）
* `calendar.py` 营业日 / 币种签发窗 / 可撤回席位
* `fx.py` 虚构参照价、次日补录留痕、换算
* `funds.py` 到款三标注、用途变更、可用性判定
* `ledger.py` 合成子账四科目、幂等分录、红冲、状态化完整性
* `slips.py` 折算联生命周期、跨日未确认、重开、赎回号追溯
* `service.py` 总账管理员编排：席位、两条正常日路径、撤席
* `scenario.py` / `cli.py` 端到端情形与命令行

## 关键不变量

* 未收实券款的可搬本金恒为 0，任何折算联都开不出来。
* 用途变更只改课题授权，到账时间、金额、款项性质、赎回号一律不变。
* 每条分录有唯一 `idempotency_key`，重放不产生第二笔；撤席用红冲而非删除。
* 临时结转占位按 (到款, 课题) 唯一，次日转折差只核销占位，绝不新增初始资本。
* 折算联业务键稳定，重开保留全部历史版本，旧键永久可查。
