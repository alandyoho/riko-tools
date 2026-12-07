"""monitor_deterrent.py — When he gets in the way of a meal being made (cat interference,
codes 15/63/72), the feeder plays a "deterrent" sound.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...).

The feeder plays one sound on demand: playAudio with no arguments plays whichever of
its 4 slots is selected in feedAudCfg (0 = built-in default, 1-3 = sounds added in
the app; the meal call is one of them). So the deterrent selects its own slot, plays,
and selects the meal call again. Every settings write and every play pings first
(2026-12-07), so it sounds like: ping, ping + deterrent, ping. Do-not-disturb doesn't
mute any of it.

Off until RIKO_DETERRENT_SOUND names a slot (0-3). Once per meal: the stop lasts up to
~10 min and the monitor sees it every 30 s, but the sound plays only the first time.
The suspension alert itself is unchanged."""
from __future__ import annotations

import logging

from riko import RikoStatus
from monitor_base import _on_battery, _today

log = logging.getLogger("riko.monitor")

CAT_INTERFERENCE = (15, 63, 72)   # while adding food / weighing / adding water


class DeterrentChecks:
    def _deterred(self, slot: str) -> bool:
        return self.store.db.execute(
            "SELECT 1 FROM remediations WHERE day=? AND slot=? AND kind='deterrent' LIMIT 1",
            (_today(), slot)).fetchone() is not None

    async def _deter(self, st: RikoStatus, code: int, slot: str) -> None:
        """Play the deterrent sound once for this meal's cat-interference stop."""
        idx = self.p.deterrent_sound
        if code not in CAT_INTERFERENCE or idx is None or self._deterred(slot):
            return
        if self.dry_run or self.p.killswitch.exists() or _on_battery(st):
            log.info("deterrent: cat interference (code %s) at %s; not playing (dry run, "
                     "killswitch or battery)", code, slot)
            return
        cur = st._p("feedAudCfg", {}) or {}   # noqa: SLF001
        meal_call, volume = cur.get("audIdx", -1), cur.get("volume", 100)
        switch = idx != meal_call
        result = f"code {code}: played sound {idx}"
        try:
            if switch:
                await self.r.set_property("feedAudCfg", {"audIdx": idx, "volume": volume})
                await self._sleep(self.p.deterrent_switch_s)
            await self.r.summon()
            if switch:
                await self._sleep(self.p.deterrent_restore_s)   # let it finish before switching back
        except Exception as exc:
            result = f"code {code}: failed ({exc!r})"
            log.warning("deterrent failed: %r", exc)
        finally:
            if switch:
                try:
                    await self.r.set_property("feedAudCfg", {"audIdx": meal_call, "volume": volume})
                except Exception as exc:
                    result += f"; couldn't select sound {meal_call} again ({exc!r})"
                    log.warning("deterrent: couldn't restore the meal-call sound %s: %r", meal_call, exc)
                    self.n.action_needed("Meal sound not restored",
                                         f"The deterrent changed the feeder's sound to {idx} and "
                                         f"couldn't set it back to {meal_call}. Pick it again in the app.")
        self.store.record_remediation(slot, "deterrent", result)
        log.info("deterrent %s: %s", slot, result)
