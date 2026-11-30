"""Replace a name for the tests in monitor.py and every monitor_*.py module that has it.

The monitor is split into modules (monitor_clock.py, monitor_battery.py, ...), and each
one imports time, _near_a_feed_slot and so on itself, so setting M.time alone would
only reach the code left in monitor.py."""
import sys


def patch(name, value):
    hit = False
    for modname, mod in list(sys.modules.items()):
        if (modname == "monitor" or modname.startswith("monitor_")) and name in vars(mod):
            setattr(mod, name, value)
            hit = True
    assert hit, f"no monitor module has {name!r}"
    return value
