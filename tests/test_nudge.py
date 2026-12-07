"""Nudge (monitor._check_nudge): a meal still untouched 10 and 25 min after serving gets
the meal-call sound (playAudio), or a double ping (two same-value child-lock writes, 2 s
apart) when no sound is set, in quiet hours, or if the sound fails. Simulated feeder."""
import asyncio, json, sys, tempfile, time, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor as M
from monpatch import patch
from riko import RikoStatus

def status(state=0, bowl_in=1, aud=None, dnd=None):
    raw = {"deviceState": {"value": {"state": state, "param": 0}},
           "childLockOnOff": {"value": 0},
           "bowlStatus": {"value": {"bBowlIn": bowl_in, "curWeight": 95, "bowlGram": 68}}}
    if aud is not None:
        raw["feedAudCfg"] = {"value": aud}
    if dnd is not None:
        raw["DND_Mode"] = {"value": dnd}
    return RikoStatus(raw)

def make(food=5, water=35, nudge=True, record=None, sound=True, sound_fails=False):
    notes, writes, sleeps = [], [], []
    bowl = {"g": food + water}
    class Feeder:
        async def set_property(self, k, v): writes.append((k, v))
        async def summon(self):
            if sound_fails:
                raise RuntimeError("no answer")
            writes.append(("playAudio", None))
        async def live_scale(self):
            return (0.0, 68) if bowl["g"] is None else (68 + bowl["g"], 68)
    n = types.SimpleNamespace(action_needed=lambda t, b: notes.append(t) or True,
                              fyi=lambda t, b: notes.append(t) or True)
    d = Path(tempfile.mkdtemp())
    mon = M.Monitor(Feeder(), M.Store(d / "m.db"), n, M.Policy(killswitch=d / "KILL", nudge=nudge, nudge_sound=sound),
                    0, False, device_name="dev")
    async def fake_sleep(s): sleeps.append(s)
    mon._sleep = fake_sleep
    feed = record or {"feed_time": int(time.time()), "status": 1, "way": "auto", "feed_weight": food,
                      "water_weight": water, "plan_feed_weight": food, "plan_water_weight": water,
                      "left_weight": food + water}
    mon._nudge_arm(feed)
    def at(minutes):     # pretend the meal was served this many minutes ago
        p = json.loads(mon.store.get_setting("nudge_pending") or "null")
        if p:
            p["feed_time"] = int(time.time() - minutes * 60)
            mon.store.put_setting("nudge_pending", json.dumps(p))
    def actions():
        return [(k, r) for k, r in mon.store.db.execute("SELECT kind, result FROM remediations")]
    return mon, writes, sleeps, bowl, at, actions, notes

async def main():
    st = status()
    # 1. untouched: ping x2 at 10 min, again at 25, final look at 35 -> "still untouched"
    mon, writes, sleeps, bowl, at, actions, notes = make()
    at(5); await mon._check_nudge(st)
    assert writes == [], "too early"
    at(10.5); await mon._check_nudge(st)
    assert writes == [("childLockOnOff", 0)] * 2 and sleeps == [2.0], (writes, sleeps)
    await mon._check_nudge(st)
    assert len(writes) == 2, "once per mark"
    at(25.5); await mon._check_nudge(st)
    assert len(writes) == 4
    at(35.5); await mon._check_nudge(st)
    assert len(writes) == 4 and mon.store.get_setting("nudge_pending") == ""
    a = actions()
    assert [k for k, _ in a] == ["nudge", "nudge", "nudge result"] and "still untouched" in a[2][1], a
    assert notes == [], "no phone alerts"
    print("1 ok:", a[2][1])

    # 2. he comes after the first nudge -> recorded, no second ping
    mon, writes, sleeps, bowl, at, actions, _ = make()
    at(10.5); await mon._check_nudge(st)
    bowl["g"] = 22
    at(25.5); await mon._check_nudge(st)
    assert len(writes) == 2 and "he came after 1 nudge" in actions()[-1][1], actions()
    print("2 ok:", actions()[-1][1])

    # 3. eating before 10 min -> no ping, nothing recorded
    mon, writes, sleeps, bowl, at, actions, _ = make()
    bowl["g"] = 30
    at(10.5); await mon._check_nudge(st)
    assert writes == [] and actions() == [] and mon.store.get_setting("nudge_pending") == ""
    # a 2 g dip is not eating (scale noise)
    mon, writes, sleeps, bowl, at, actions, _ = make()
    bowl["g"] = 38
    at(10.5); await mon._check_nudge(st)
    assert len(writes) == 2
    print("3 ok: eating early = no ping; 2 g dip still pings")

    # 4. bowl off / feeder busy / on battery -> stop watching, no ping
    for s, b in ((status(bowl_in=0), 40), (status(state=1), 40), (st, None)):
        mon, writes, sleeps, bowl, at, actions, _ = make()
        bowl["g"] = b
        at(10.5); await mon._check_nudge(s)
        assert writes == [] and mon.store.get_setting("nudge_pending") == "", (s.state, b)
    mon, writes, sleeps, bowl, at, actions, _ = make()
    real = M._on_battery
    patch("_on_battery", lambda s: True)
    at(10.5); await mon._check_nudge(st)
    patch("_on_battery", real)
    assert writes == []
    print("4 ok: bowl off, busy, unweighable, battery -> no ping")

    # 5. nudge off -> watched and logged, never pings
    mon, writes, sleeps, bowl, at, actions, _ = make(nudge=False)
    at(10.5); await mon._check_nudge(st); at(25.5); await mon._check_nudge(st)
    at(35.5); await mon._check_nudge(st)
    assert writes == [] and actions() == []
    print("5 ok: RIKO_NUDGE=off never pings")

    # 6. not armed: water-only, failed, misweigh (11-24 07:55), old record
    now = int(time.time())
    base = {"feed_time": now, "status": 1, "feed_weight": 5, "water_weight": 35,
            "plan_feed_weight": 5, "plan_water_weight": 35, "left_weight": 40}
    for rec in (dict(base, feed_weight=0, plan_feed_weight=0), dict(base, status=0),
                dict(base, feed_weight=192, water_weight=7, left_weight=12),
                dict(base, left_weight=0), dict(base, feed_time=now - 3600)):
        mon, writes, *_ = make(record=rec)
        assert not mon.store.get_setting("nudge_pending"), rec
    print("6 ok: water-only, failed, misweigh, no reading, stale -> not watched")

    # 7. monitor down through the 10 min mark -> one nudge at 25, not two at once
    mon, writes, sleeps, bowl, at, actions, _ = make()
    at(26); await mon._check_nudge(st)
    assert len(writes) == 2
    await mon._check_nudge(st)
    assert len(writes) == 2
    print("7 ok: catches up with one nudge")

    # 8. the meal-call sound: played when set; ping when none is set, in quiet hours,
    #    with RIKO_NUDGE_SOUND=off, or when the call fails
    lt = time.localtime(); now_s = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
    aud = {"volume": 100, "audIdx": 2}
    quiet = {"active": 1, "bAudioDND": 1, "weekRept": 127, "startTime": (now_s - 600) % 86400, "endTime": (now_s + 600) % 86400}
    loud = {"active": 1, "bAudioDND": 1, "weekRept": 127, "startTime": (now_s + 3600) % 86400, "endTime": (now_s + 7200) % 86400}
    for kw, s8, want, why in (
            (dict(), status(aud=aud, dnd=loud), [("playAudio", None)], "played the meal call"),
            (dict(), status(aud=aud), [("playAudio", None)], "played the meal call"),
            (dict(), status(aud={"volume": 100, "audIdx": -1}), [("childLockOnOff", 0)] * 2, "no meal-call sound"),
            (dict(), status(aud={"volume": 0, "audIdx": 2}), [("childLockOnOff", 0)] * 2, "volume is 0"),
            (dict(), status(aud=aud, dnd=quiet), [("childLockOnOff", 0)] * 2, "quiet hours"),
            (dict(sound=False), status(aud=aud), [("childLockOnOff", 0)] * 2, "RIKO_NUDGE_SOUND"),
            (dict(sound_fails=True), status(aud=aud), [("childLockOnOff", 0)] * 2, "the sound failed")):
        mon, writes, sleeps, bowl, at, actions, _ = make(**kw)
        at(10.5); await mon._check_nudge(s8)
        assert writes == want and why in actions()[-1][1], (kw, writes, actions())
    # quiet hours that wrap midnight (22:00-06:00) are handled
    wrap = status(aud=aud, dnd={"active": 1, "bAudioDND": 1, "weekRept": 127, "startTime": 79200, "endTime": 21600})
    assert M.Monitor._sound_unavailable(wrap, 23 * 3600) == "quiet hours"
    assert M.Monitor._sound_unavailable(wrap, 3 * 3600) == "quiet hours"
    assert M.Monitor._sound_unavailable(wrap, 12 * 3600) == ""
    # ours: quiet hours configured but the master switch off (active 0) -> not quiet
    off = status(aud=aud, dnd={"active": 0, "bAudioDND": 1, "weekRept": 127, "startTime": 79200, "endTime": 21600})
    assert M.Monitor._sound_unavailable(off, 23 * 3600) == ""
    print("8 ok: meal-call sound; ping when unset, volume 0, quiet hours (wrapping), off, or failed")

asyncio.run(main())
print("nudge: all ok")
