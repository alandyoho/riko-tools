"""Failed-feed reasons read as plain English, including the firmware-0007 cat codes."""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from monitor_base import decode_fail_reason as D, error_name

r = lambda reason, param=None: D(json.dumps({"reason": reason, "resParam": param}))
cases = {
    r(2, 72): "the cat got in the way while it added water (code 72)",   # 2026-12-02 15:56
    r(2, 15): "the cat got in the way while it added food (code 15)",    # 2026-11-29 23:57
    r(2, 63): "the cat got in the way while it weighed (code 63)",
    r(2, 13): "food jammed the grinder (code 13)",
    r(2, 99): "error code 99, not one we know",
    r(4, 1): "the feeder was busy (preparing a meal) and turned it away",
    r(1): "stopped manually",                                            # monitor_meals compares this
}
for got, want in cases.items():
    assert got == want, (got, want)
assert "errCode" not in r(2, 72) and "param" not in r(2, 72)
assert error_name(10) == "grinder head missing (code 10)"   # not in the app table: from riko.ERROR_CODES
print("codes: all ok -", r(2, 72))
