"""net_watchdog's decision logic: radio reset at 3 min down, reboot at 8, at most once an
hour, nothing while failover has taken over or it's disabled, and a short blip resets."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import net_watchdog as N

M = 60.0


def run(steps, last_reboot=None, stand_aside=False):
    """steps: list of (minute, up). Returns the actions taken, with their minute."""
    w, out = N.Watch(), []
    for minute, up in steps:
        d = w.observe(minute * M, up, stand_aside, last_reboot)
        if d.action:
            out.append((minute, d.action))
    return out


down = [(m / 2, False) for m in range(0, 21)]          # down from 0 to 10 min, every 30 s

assert run(down) == [(3.0, "radio_reset"), (8.0, "reboot"), (8.5, "reboot"), (9.0, "reboot"),
                     (9.5, "reboot"), (10.0, "reboot")], run(down)
print("ok: radio reset once at 3 min, reboot from 8 min")

# rebooted 30 min ago: no second reboot (a long router outage), the radio reset still runs
assert run(down, last_reboot=-30 * M) == [(3.0, "radio_reset")]
assert run(down, last_reboot=-61 * M)[-1] == (10.0, "reboot")
print("ok: at most one reboot an hour")

assert run(down, stand_aside=True) == []
print("ok: nothing while failover has taken over or DISABLE_NETWATCH exists")

blip = [(0, False), (2.5, False), (3, True), (3.5, False), (6, False), (6.5, False)]
assert run(blip) == [(6.5, "radio_reset")], run(blip)
print("ok: coming back up resets the clock")
