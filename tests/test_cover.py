"""Hopper/cover off (code 12): one alert per episode, even across a monitor restart; and a
meal the feeder flags as failed but served in full is a note, not a "Feed failed" alert.
Built from 2026-12-14 07:46-07:56. Simulated feeder, ledger and clock."""
import asyncio, json, sys, tempfile, time as real, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor as M
from monpatch import patch
from riko import RikoStatus

T = lambda h, m: int(real.mktime((2026, 12, 14, h, m, 0, 0, 0, -1)))
clock = {"now": T(7, 46)}
patch("time", types.SimpleNamespace(
    time=lambda: clock["now"], localtime=lambda t=None: real.localtime(clock["now"] if t is None else t),
    gmtime=real.gmtime, mktime=real.mktime, monotonic=lambda: clock["now"],
    strftime=lambda fmt, t=None: real.strftime(fmt, real.localtime(clock["now"]) if t is None else t)))
patch("_near_a_feed_slot", lambda st, *a: True)
PLAN = {"bEn": [1], "bDayEn": [1], "time": [28500], "rept": [127], "food": [5], "water": [40], "aud": [2], "type": [1]}
ALERT = ("ACT", "Feeder suspended: cover missing")

def st(state, param=0):
    return RikoStatus({"deviceState": {"value": {"state": state, "param": param}},
                       "fdPlanStr": {"value": json.dumps(PLAN)},
                       "bowlStatus": {"value": {"bBowlIn": 1, "curWeight": 68, "bowlGram": 68}}})

notes, net = [], {"up": True}
n = types.SimpleNamespace(action_needed=lambda t, b: notes.append(("ACT", t)) or net["up"],
                          fyi=lambda t, b: notes.append(("FYI", t)) or net["up"])

class F:
    async def live_scale(self): return 68.0, 68

def make(db, ledger=None):
    return M.Monitor(F(), M.Store(db), n, M.Policy(killswitch=db.parent / "KILL", water_topup=False),
                     0, False, neakasa=ledger, device_name="dev")

def newdb():
    return Path(tempfile.mkdtemp()) / "m.db"

async def passes(mon, count, code=12):
    for _ in range(count):
        await mon._check_state(st(3, code)); clock["now"] += 30

async def flagged(reason=2, param=12, **kw):
    """Notes for one feed logged as failed; default is the 12-14 07:56 record."""
    rec = {"feed_time": T(7, 56), "status": 2, "way": "auto", "feed_weight": 2, "water_weight": 16,
           "plan_feed_weight": 2, "plan_water_weight": 16, "left_weight": 49,
           "fail_reason": json.dumps({"reason": reason, "resParam": param}), **kw}
    class L:
        async def ledger(self, *a, **k): return {"feed_list": [rec], "eat_list": []}
    notes.clear()
    mon = make(newdb(), L())
    mon.store.put_setting("ledger_last_feed_time", str(T(7, 40)))
    await mon.check_ledger_failures(st(0))
    return list(notes)

async def main():
    # 10 minutes with the cover off and a restart halfway: one alert
    db = newdb(); mon = make(db)
    await passes(mon, 12)
    mon = make(db)
    await passes(mon, 30)
    assert notes == [ALERT], notes
    # back on, then off again: a new episode
    await mon._check_state(st(0)); await passes(mon, 3)
    assert notes == [ALERT] * 2, notes
    # the monitor was down for longer than the gap: don't assume it's the same episode
    clock["now"] += 3600; await passes(make(db), 2)
    assert notes == [ALERT] * 3, notes
    print("1 ok: one alert per episode, across a restart; a new episode alerts again")

    # a push that doesn't get out is retried, then quiet
    notes.clear(); net["up"] = False; mon = make(newdb())
    await passes(mon, 2); net["up"] = True; await passes(mon, 3)
    assert notes == [ALERT] * 3, notes
    print("2 ok: a failed send is retried until it gets out")

    # other codes with no auto-fix keep alerting every pass
    notes.clear(); await passes(make(newdb()), 3, code=40)
    assert len(notes) == 3, notes
    print("3 ok: other codes unchanged")

    clock["now"] = T(7, 57)
    note, fail = [("FYI", "07:56 meal served in full, but flagged")], ("ACT", "Feed failed at 07:56")
    assert await flagged() == note, notes
    assert await flagged(water_weight=15) == note, notes            # normal meals run 1 g under
    for kw in ({"feed_weight": 1}, {"feed_weight": 0, "water_weight": 0}, {"water_weight": 14},
               {"param": 20}, {"param": 21}, {"param": 22}):        # short, or the bowl was the fault
        got = await flagged(**kw)
        assert fail in got and note[0] not in got, (kw, got)
    print("4 ok: flagged but served in full -> note; short or a bowl fault -> Feed failed alert")

asyncio.run(main())
