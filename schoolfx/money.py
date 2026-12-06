"""多币种整数金额与两种记账精度。

全部金额都以“最小记账单位的整数倍”存储，绝不使用浮点：

* 现金/券款类账户（cash desk）按 2 位小数记账；
* 课题合成子账（subledger）按 6 位小数记账，保留折算尾差；
* 参照价以十进制字符串登记，解析成 ``(num, den)`` 整数比，换算全程整数运算。

两个精度之间量化产生的尾差就是“换算差额”，由调用方写入差额账，不在此处吞掉。
"""

from __future__ import annotations

from dataclasses import dataclass

# 两种账户记账精度（题目要求）。
CASH_DECIMALS = 2
LEDGER_DECIMALS = 6


@dataclass(frozen=True)
class Currency:
    """虚构币种。decimals 是该币种自身的最小登记精度。"""

    code: str
    name: str
    decimals: int

    @property
    def scale(self) -> int:
        return 10 ** self.decimals


def scale_for(decimals: int) -> int:
    return 10 ** decimals


def round_half_up(numerator: int, denominator: int) -> int:
    """对整数比 numerator/denominator 做四舍五入（半数向上）。"""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator < 0:
        return -round_half_up(-numerator, denominator)
    return (2 * numerator + denominator) // (2 * denominator)


def quantize(units: int, src_decimals: int, dst_decimals: int) -> int:
    """把以 ``src_decimals`` 存储的整数金额量化到 ``dst_decimals`` 精度。

    降精度时四舍五入；升精度时补零。返回目标精度下的整数。
    """
    if src_decimals == dst_decimals:
        return units
    if dst_decimals < src_decimals:
        factor = scale_for(src_decimals - dst_decimals)
        return round_half_up(units, factor)
    return units * scale_for(dst_decimals - src_decimals)


def parse_rate(rate_text: str) -> tuple[int, int]:
    """把十进制参照价（如 ``"1.234567"``）解析成最简整数比 (num, den)。"""
    text = str(rate_text).strip()
    if not text:
        raise ValueError("empty rate")
    sign = 1
    if text[0] in "+-":
        if text[0] == "-":
            raise ValueError("fx rate must be positive")
        text = text[1:]
    if "." in text:
        whole, frac = text.split(".", 1)
    else:
        whole, frac = text, ""
    if not whole:
        whole = "0"
    if not whole.isdigit() or not frac.isdigit():
        raise ValueError(f"bad decimal rate: {rate_text!r}")
    den = scale_for(len(frac))
    num = int(whole) * den + (int(frac) if frac else 0)
    if num <= 0:
        raise ValueError("fx rate must be positive")
    return num, den


def convert(
    src_units: int,
    rate_num: int,
    rate_den: int,
    src_decimals: int,
    dst_decimals: int,
) -> int:
    """按整数比参照价把源币整数金额换算为目标币整数金额（四舍五入）。"""
    if src_units < 0:
        return -convert(-src_units, rate_num, rate_den, src_decimals, dst_decimals)
    num = src_units * rate_num * scale_for(dst_decimals)
    den = rate_den * scale_for(src_decimals)
    return round_half_up(num, den)


def split_precision(
    src_units: int,
    src_decimals: int,
    cash_decimals: int = CASH_DECIMALS,
    ledger_decimals: int = LEDGER_DECIMALS,
) -> tuple[int, int, int]:
    """同一笔子账金额拆成（现金精度额, 子账精度额, 尾差）。

    子账保留 6 位小数；现金账只登记 2 位小数，差额单独挂账。三者满足
    ``ledger_units（按 6 位）= cash_units（按 2 位扩到 6 位）+ rounding_units``。
    """
    ledger_units = quantize(src_units, src_decimals, ledger_decimals)
    cash_units = quantize(ledger_units, ledger_decimals, cash_decimals)
    cash_up = quantize(cash_units, cash_decimals, ledger_decimals)
    rounding_units = ledger_units - cash_up
    return cash_units, ledger_units, rounding_units


def format_money(units: int, decimals: int, code: str = "") -> str:
    """把整数金额格式化成可读字符串（仅用于展示，不参与记账）。"""
    sign = "-" if units < 0 else ""
    units = abs(int(units))
    scale = scale_for(decimals)
    whole, frac = divmod(units, scale)
    text = f"{sign}{whole}.{frac:0{decimals}d}" if decimals else f"{sign}{whole}"
    return f"{text} {code}".rstrip()


# ---------------------------------------------------------------------------
# 虚构币种登记（仅用于内部模拟，无任何真实货币含义）
# ---------------------------------------------------------------------------

FICTIONAL_CURRENCIES: tuple[Currency, ...] = (
    Currency("XUE", "学券元（样账名义币）", CASH_DECIMALS),
    Currency("XKE", "课壳元（教学账名义币）", CASH_DECIMALS),
    Currency("XLG", "实验楼记账币（6 位子账币）", LEDGER_DECIMALS),
)


def currency_codes() -> tuple[str, ...]:
    return tuple(c.code for c in FICTIONAL_CURRENCIES)
