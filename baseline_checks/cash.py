"""同一实际到款因支持用途不同而可用性变化。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from treasury.scenario import scenario_restriction_swap

result = scenario_restriction_swap()
assert result["paid_before"]["status"] == "paid"
assert result["after"]["status"] == "held" and result["receipt_after"]["usable_for"] == "targeted"
print("Changing only the use restriction changes which existing cash may be used.")
