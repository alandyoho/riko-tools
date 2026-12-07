"""monitor_nudge.py — A meal left untouched gets the feeder's meal-call sound (playAudio, as
the app's "trigger sound" button), or a double settings ping when the sound can't play.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import json
import logging
import time

from riko import FeederState, RikoStatus
import topup
from monitor_base import _on_battery

log = logging.getLogger("riko.monitor")


class NudgeChecks:
    # ---- nudge: ping when a meal sits untouched -----------------------------------
    def _nudge_arm(self, feed: dict) -> None:
        """A meal was just served: watch whether he comes to it (see _check_nudge)."""
        food, left = feed.get("feed_weight") or 0, feed.get("left_weight") or 0
        if feed.get("status") != 1 or food <= 0 or left <= 0 or topup.implausible_record(feed):
            return                     # failed, water-only, no bowl reading, or a misweigh
        if time.time() - feed.get("feed_time", 0) > self.p.nudge_outcome_min * 60:
            return
        self.store.put_setting("nudge_pending", json.dumps(
            {"feed_time": int(feed["feed_time"]), "left": float(left), "done": 0, "nudged": []}))

    async def _ping(self, st: RikoStatus) -> None:
        """Make the feeder ping without changing anything: rewrite child lock with the
        value it already has. One ping per write, if they are at least ~1 s apart."""
        value = st._p("childLockOnOff", 0)   # noqa: SLF001
        for i in range(self.p.nudge_pings):
            if i:
                await self._sleep(self.p.nudge_gap_s)
            await self.r.set_property("childLockOnOff", value)

    @staticmethod
    def _sound_unavailable(st: RikoStatus, now_s: float) -> str:
        """Why the meal-call sound can't be used right now ("" if it can): none chosen in
        the app (audIdx -1, the app's own guard), volume 0, or the feeder's audio quiet
        hours (DND_Mode: only when its master switch `active` is on; startTime/endTime
        are seconds from midnight, may wrap)."""
        aud = st._p("feedAudCfg", {}) or {}   # noqa: SLF001
        if aud.get("audIdx", -1) == -1:
            return "no meal-call sound is set"
        if aud.get("volume", 1) == 0:
            return "the feeder's volume is 0"
        dnd = st._p("DND_Mode", {}) or {}     # noqa: SLF001
        if dnd.get("active") and dnd.get("bAudioDND") and dnd.get("weekRept", 127):
            start, end = dnd.get("startTime", 0), dnd.get("endTime", 0)
            inside = start <= now_s < end if start <= end else (now_s >= start or now_s < end)
            if inside:
                return "quiet hours"
        return ""

    async def _call_him(self, st: RikoStatus) -> str:
        """Play the meal-call sound; fall back to the double ping. Returns what was done."""
        lt = time.localtime()
        why = "the sound is off (RIKO_NUDGE_SOUND)" if not self.p.nudge_sound else \
            self._sound_unavailable(st, lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
        if not why:
            try:
                await self.r.summon()
                return "played the meal call"
            except Exception as exc:
                log.warning("nudge: meal-call sound failed (%r); pinging instead", exc)
                why = "the sound failed"
        await self._ping(st)
        return f"pinged x{self.p.nudge_pings} ({why})"

    async def _check_nudge(self, st: RikoStatus) -> None:
        """If a meal is still untouched nudge_after_min after serving, call him: the
        meal-call sound, or a double ping if it can't play (_call_him), at most once per
        entry in nudge_after_min. A last look at
        nudge_outcome_min records whether he came. "Untouched" = the live bowl is no
        more than water_topup_eaten_g under what was in it after serving. Gives up on
        the meal if the bowl is off, the feeder is busy or asleep (battery), or he ate."""
        raw = self.store.get_setting("nudge_pending")
        if not raw:
            return
        try:
            pend = json.loads(raw)
        except ValueError:
            self.store.put_setting("nudge_pending", "")
            return
        marks = list(self.p.nudge_after_min) + [self.p.nudge_outcome_min]
        done = int(pend.get("done", 0))
        age = time.time() - pend["feed_time"]
        if done >= len(marks) or age < marks[done] * 60:
            return
        while done + 1 < len(marks) and age >= marks[done + 1] * 60:
            done += 1                    # missed a mark (monitor down): skip to the latest
        when = time.strftime("%H:%M", time.localtime(pend["feed_time"]))
        nudged = pend.get("nudged", [])

        def finish(result: str | None) -> None:
            self.store.put_setting("nudge_pending", "")
            if result and nudged:
                self.store.record_remediation(when, "nudge result", result)
            if result:
                log.info("nudge %s: %s", when, result)

        if _on_battery(st) or st.state != FeederState.IDLE or not st.bowl_in:
            return finish("stopped watching: the feeder is asleep, busy or the bowl is off")
        bowl = await self._bowl_now()
        if bowl is None:
            return finish("stopped watching: the bowl couldn't be weighed")
        mins = round(age / 60)
        if bowl < pend["left"] - self.p.water_topup_eaten_g:
            after = f" after {len(nudged)} nudge(s)" if nudged else ", no nudge needed"
            return finish(f"he came{after}: {bowl:.0f} g of {pend['left']:g} g left at {mins} min")
        if done == len(marks) - 1:
            return finish(f"still untouched at {mins} min ({bowl:.0f} g of {pend['left']:g} g), "
                          f"after {len(nudged)} nudge(s)")
        pend["done"] = done + 1
        if not self.p.nudge or self.dry_run or self.p.killswitch.exists():
            log.info("nudge %s: untouched at %d min (%.0f g); nudge is off, not pinging", when, mins, bowl)
        else:
            did = await self._call_him(st)
            nudged.append(mins)
            pend["nudged"] = nudged
            self.store.record_remediation(when, "nudge", f"untouched at {mins} min ({bowl:.0f} g): {did}")
            log.info("nudge %s: untouched at %d min (%.0f g of %g g) - %s", when, mins, bowl, pend["left"], did)
        self.store.put_setting("nudge_pending", json.dumps(pend))
