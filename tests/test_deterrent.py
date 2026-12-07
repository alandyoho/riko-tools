"""Deterrent (monitor_deterrent): a cat-interference stop (codes 15/63/72) plays the
deterrent sound slot once per meal (select it, play, select the meal call again), and the
suspension alert is unchanged. Simulated feeder, no network."""
import asyncio, sys, tempfile, types
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor as M
from monpatch import patch
from riko import RikoStatus


def status(code, aud=None):
    return RikoStatus({"deviceState": {"value": {"state": 3, "param": code}},
                       "feedAudCfg": {"value": aud or {"volume": 100, "audIdx": 2}}})


def make(sound=1, fail_play=False, fail_restore=False):
    calls, notes, sleeps = [], [], []
    class Feeder:
        async def set_property(self, k, v):
            if fail_restore and v.get("audIdx") == 2:
                raise RuntimeError("cloud down")
            calls.append(("set", v["audIdx"], v["volume"]))
        async def summon(self):
            if fail_play:
                raise RuntimeError("no answer")
            calls.append(("play",))
    n = types.SimpleNamespace(action_needed=lambda t, b: notes.append(t) or True,
                              fyi=lambda t, b: notes.append(t) or True)
    d = Path(tempfile.mkdtemp())
    mon = M.Monitor(Feeder(), M.Store(d / "m.db"), n, M.Policy(killswitch=d / "KILL", deterrent_sound=sound),
                    0, False, device_name="dev")
    async def fake_sleep(s): sleeps.append(s)
    mon._sleep = fake_sleep
    patch("_current_slot_label", lambda st, tz: "07:55")
    def actions():
        return [r for (r,) in mon.store.db.execute("SELECT result FROM remediations WHERE kind='deterrent'")]
    return mon, calls, notes, sleeps, actions


async def main():
    # 1. code 72: select slot 1, play, select the meal call (2) again; alert as before
    mon, calls, notes, sleeps, actions = make()
    await mon._handle_suspension(status(72))
    assert calls == [("set", 1, 100), ("play",), ("set", 2, 100)], calls
    assert sleeps == [3.0, 15.0], sleeps
    assert len(notes) == 1 and notes[0].startswith("Feeder suspended"), notes
    assert actions() == ["code 72: played sound 1"], actions()
    # ...seen again 30 s later: alert again (frequency unchanged), no second sound
    await mon._handle_suspension(status(72))
    assert len(calls) == 3 and len(notes) == 2
    print("1 ok: code 72 -> select 1, play, select 2; once per meal; alert unchanged")

    # 2. codes 15 and 63 too; other suspension codes never
    for code, plays in ((15, True), (63, True), (40, False), (12, False)):
        mon, calls, *_ = make()
        await mon._handle_suspension(status(code))
        assert (("play",) in calls) == plays, (code, calls)
    print("2 ok: 15/63/72 play, other codes don't")

    # 3. deterrent slot = the meal-call slot: just play, no switching
    mon, calls, notes, sleeps, actions = make(sound=2)
    await mon._handle_suspension(status(72))
    assert calls == [("play",)] and sleeps == [], calls
    print("3 ok: same slot as the meal call -> play only")

    # 4. off (unset), dry run, killswitch, battery -> nothing played
    mon, calls, *_ = make(sound=None)
    await mon._handle_suspension(status(72)); assert calls == []
    mon, calls, *_ = make(); mon.dry_run = True
    await mon._handle_suspension(status(72)); assert calls == []
    mon, calls, *_ = make(); mon.p.killswitch.touch()
    await mon._handle_suspension(status(72)); assert calls == []
    mon, calls, *_ = make()
    real = M._on_battery
    patch("_on_battery", lambda s: True)
    await mon._handle_suspension(status(72))
    patch("_on_battery", real)
    assert calls == []
    print("4 ok: off, dry run, killswitch, battery -> nothing")

    # 5. play fails -> still selects the meal call again; restore fails -> alert
    mon, calls, notes, sleeps, actions = make(fail_play=True)
    await mon._handle_suspension(status(72))
    assert calls == [("set", 1, 100), ("set", 2, 100)] and "failed" in actions()[0], (calls, actions())
    mon, calls, notes, sleeps, actions = make(fail_restore=True)
    await mon._handle_suspension(status(72))
    assert "Meal sound not restored" in notes and "couldn't select sound 2" in actions()[0], (notes, actions())
    print("5 ok: a failed play still restores; a failed restore alerts")

    # 6. RIKO_DETERRENT_SOUND parsing
    assert [M._sound_slot(v) for v in ("", "off", "0", "3", " 1 ", "4", "x")] == [None, None, 0, 3, 1, None, None]
    print("6 ok: RIKO_DETERRENT_SOUND takes 0-3, anything else is off")

asyncio.run(main())
print("deterrent: all ok")
