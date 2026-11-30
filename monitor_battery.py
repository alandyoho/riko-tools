"""monitor_battery.py — The feeder on its own battery: alerts, the fast poll near meals, the rescue feed
when it wakes, and the SwitchBot press when it doesn't.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from riko import FeederState, RikoStatus, Schedule
from monitor_base import _tod, _on_battery, _next_slot

log = logging.getLogger("riko.monitor")


class BatteryChecks:
    # ---- the feeder on battery (BUGS.md #1, #12, #13) -------------------------------
    def _check_feeder_power(self, st: RikoStatus) -> None:
        """Alert when the FEEDER goes on battery, and when it is back on mains.

        On battery it sleeps and can't be reached between meals, and it has skipped its
        first scheduled meal every time (6 of 6, 2026-09 to 11-09). This is separate from
        _check_power, which watches the Pi's own UPS: a knocked-out feeder plug with the
        Pi still powered would otherwise go unnoticed until a meal was missed."""
        since = self.store.get_setting("feeder_battery_since")
        if _on_battery(st):
            if since:
                return
            t = st.reported_at("pwrStatus") or time.time()
            self.store.put_setting("feeder_battery_since", str(int(t)))
            nxt = _next_slot(st)
            meal = f"the {nxt} meal" if nxt else "its next meal"
            log.warning("feeder on battery since %s", time.strftime("%H:%M:%S", time.localtime(t)))
            self.n.action_needed(
                "Feeder is on battery",
                f"The feeder lost wall power at {time.strftime('%H:%M', time.localtime(t))} "
                f"({st.battery_pct}%). On battery it sleeps between meals and can't be reached, and "
                f"it has skipped its first meal on battery every time. The monitor will try to send "
                f"{meal} during the minute the feeder wakes before it; if that fails you'll get a "
                f"\"meal hasn't run\" alert. Plug it back in if you can.")
        elif since:
            self.store.put_setting("feeder_battery_since", "")
            mins = (time.time() - float(since)) / 60
            log.warning("feeder back on mains after %.0f min", mins)
            self.n.fyi("Feeder back on wall power",
                       f"It ran on battery for about {mins:.0f} min ({st.battery_pct}% left).")

    def fast_poll_s(self, on_cellular: bool) -> float | None:
        """How often to poll between full passes, or None for the normal interval. Fast
        only while the feeder is on battery and a meal is near, or one is still owed:
        its pre-meal wake lasts 23-59 s and the normal pass is 30 s. Polls read the
        cloud's copy of the status, which never touches (or wakes) the feeder."""
        st = self._battery_st
        if st is None or not _on_battery(st) or not self.p.battery_rescue:
            return None
        sched = Schedule.from_status(st)
        if sched is None:
            return None
        now = _tod()
        near = any(-self.p.battery_watch_before_min * 60
                   <= Schedule.seconds_since(sl.seconds_from_midnight, now)
                   <= self.p.battery_watch_after_min * 60 for _, sl in sched.active_today())
        if near:
            return self.p.battery_fast_poll_cellular_s if on_cellular else self.p.battery_fast_poll_s
        if self._battery_owed_hint:                 # a meal is owed: catch a button-press wake
            return self.p.battery_owed_poll_cellular_s if on_cellular else self.p.battery_fast_poll_s
        return None

    async def battery_tick(self) -> None:
        """The fast poll: status only, plus a rescue if the feeder has just woken."""
        try:
            st = await self.r.status()
        except Exception as exc:
            log.debug("battery tick: status failed: %r", exc)
            return
        self._battery_st = st
        if st.state == FeederState.SERVING and (self._served_at is None or time.time() - self._served_at > 600):
            self._served_at = time.time()
        await self._battery_rescue(st)
        await self._battery_press(st)

    def _battery_seen(self) -> list[str]:
        raw = self.store.get_setting("battery_meals_done")
        try:
            return json.loads(raw) if raw else []
        except ValueError:
            return []

    def _battery_mark(self, keys: list[str]) -> None:
        done = [k for k in self._battery_seen() if k not in keys] + keys
        self.store.put_setting("battery_meals_done", json.dumps(done[-30:]))

    def _owed_meals(self, st: RikoStatus, ledger: dict | None) -> list[tuple[float, FeedSlot, str]]:
        """Meals the feeder should have prepared while on battery and hasn't: on battery
        at its prep time, no record, not already sent or seen, and from 12 min before
        it is due until the NEXT meal starts preparing. After that it is dropped, never
        sent alongside the next meal: two meals back to back is worse than one missed.
        Includes a meal still to come once its prep time has passed - that's the one
        the brief pre-meal wake is for."""
        since_raw = self.store.get_setting("feeder_battery_since")
        if not since_raw:
            return []
        since, now, done = float(since_raw), time.time(), self._battery_seen()
        occ = self._slot_occurrences(st)
        dues = sorted({d for d, _, _ in occ} | {d + 86400 for d, _, _ in occ})
        owed = []
        for due, sl, key in occ:
            later = [d for d in dues if d > due]
            expires = min(due + self.p.battery_rescue_max_age_h * 3600,
                          (later[0] - 10 * 60) if later else due + 86400)
            if not (due - 12 * 60 <= now < expires):
                continue
            if since > due - 10 * 60 or key in done:
                continue                            # on mains when it should have started
            if self._meal_seen_at(due, ledger):
                self._battery_mark([key])
                continue
            owed.append((due, sl, key))
        return sorted(owed)

    async def _battery_clock(self, st: RikoStatus) -> None:
        """Check (and fix) the feeder's clock each time it is awake on battery: when it
        switches over (it stays up ~30-40 s) and at every wake after. Asleep it gains
        ~1 min/hour, and once it jumped 80 min ahead (2026-11-09); the regular clock
        check every 2 minutes misses wakes this short. Once per wake, keyed on the
        time the feeder reported its state."""
        wake = st.reported_at("deviceState") or 0.0
        if wake == self._battery_clock_wake:
            return
        self._battery_clock_wake = wake
        self._clock_next_check = 0.0                # let _keep_clock run now
        try:
            await self._keep_clock(st)
        except Exception as exc:
            log.info("battery clock check failed: %r", exc)

    async def _battery_rescue(self, st: RikoStatus) -> None:
        """Send a meal the feeder skipped on battery, in the moments it is awake.

        On battery it wakes ~7 min before each slot. For its first meal it then sits
        IDLE for 23-59 s and sleeps again; for a meal it does run it goes straight to
        PREPARING (with an IDLE report the same second). So: when the cloud shows it
        awake and IDLE with a meal owed, wait battery_confirm_s, and if it is still IDLE
        send the meal as a manual feed. It accepts feeds while awake (2026-11-09 15:57
        and 19:57); a manual feed on battery soaks ~6 min. If that wake is missed, a
        button press before the next meal's prep is the second chance (see _owed_meals).
        Never while it prepares or serves; once per meal, one meal at a time, within the
        daily ceiling."""
        if not self.p.battery_rescue or not _on_battery(st):
            self._battery_owed_hint = False
            return
        if st.state in (FeederState.PREPARING, FeederState.SERVING):
            near = [key for due, _, key in self._slot_occurrences(st) if abs(due - time.time()) < 20 * 60]
            if near:
                self._battery_mark(near)            # it's running a meal: that one isn't owed
            return
        if st.state != FeederState.IDLE:
            return                                  # asleep (or faulted): nothing reaches it
        await self._battery_clock(st)
        try:
            ledger = await self._get_ledger() if self.neakasa is not None else None
        except Exception as exc:
            log.info("battery rescue: ledger unreadable: %r", exc)
            ledger = None
        owed = self._owed_meals(st, ledger)
        self._battery_owed_hint = bool(owed)
        if not owed:
            return
        await self._sleep(self.p.battery_confirm_s)
        try:
            st2 = await self.r.status()
        except Exception:
            return
        if st2.state != FeederState.IDLE:
            if st2.state in (FeederState.PREPARING, FeederState.SERVING):
                self._battery_mark([k for due, _, k in owed if abs(due - time.time()) < 20 * 60])
            log.info("battery rescue: feeder went %s, not sending", st2.state.name)
            return
        owed = owed[-self.p.battery_rescue_max_meals:]
        food = sum(sl.food_g for _, sl, _ in owed)
        water = sum(sl.water_g for _, sl, _ in owed)
        labels = " + ".join(sl.hhmm for _, sl, _ in owed)
        midnight = time.time() - _tod()
        fed_today = sum(f.get("feed_weight") or 0 for f in (ledger or {}).get("feed_list", [])
                        if f.get("feed_time", 0) >= midnight and f.get("status") == 1)
        allowed, why = self._remediation_allowed(food, fed_today)
        if not allowed:
            keys = [k for _, _, k in owed]
            if self.store.get_setting("battery_rescue_blocked") != keys[-1]:
                self.store.put_setting("battery_rescue_blocked", keys[-1])
                self.n.action_needed(f"{labels} meal not sent — {why}",
                                     f"The feeder is on battery and awake, and the {labels} meal is owed, "
                                     f"but the monitor won't send it: {why}. Feed it from the app now, while "
                                     f"it is awake.")
            return
        try:
            await self.r.feed(food, water)
        except Exception as exc:
            log.warning("battery rescue: feed failed (asleep again?): %r", exc)
            return                                  # owed still; next time it's awake
        self._battery_mark([k for _, _, k in owed])
        self._battery_owed_hint = False
        self.store.record_remediation(labels, "battery_rescue", f"sent {food:g} g + {water:g} g")
        log.warning("battery rescue: sent the %s meal (%g g + %g g)", labels, food, water)
        self.n.fyi(f"Sent the {labels} meal — feeder on battery",
                   f"The feeder is on battery and was about to skip the {labels} meal. It was awake "
                   f"for a moment, so the monitor sent {food:g} g food + {water:g} g water as a manual "
                   f"feed (it soaks ~6 min on battery).")


    # ---- the SwitchBot on the feed button ----------------------------------------
    def _press_log(self) -> dict:
        raw = self.store.get_setting("switchbot_presses")
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {}

    async def _battery_press(self, st: RikoStatus) -> None:
        """Wake the sleeping feeder with the SwitchBot when a battery meal is still owed.

        The rescue (_battery_rescue) needs the feeder awake. Normally it wakes by itself
        ~7 min before the slot; if that moment was missed (or the feed didn't go through),
        then from switchbot_press_after_min after the slot, while the meal is still owed
        (until the next meal's prep), press the feed button - a press wakes it without
        feeding, and on mains it only beeps (2026-11-11) - wait for it to come online,
        and hand over to _battery_rescue, which syncs the clock and sends the meal.
        Only when the cloud says it is asleep AND it doesn't answer directly, at most
        switchbot_max_presses per meal, switchbot_retry_after_min apart; the kill switch
        and dry run block it. When the presses are used up, alert."""
        p = self.p
        if not (p.switchbot and p.switchbot_mac and p.battery_rescue) or not _on_battery(st):
            return
        if st.state != FeederState.SLEEPING:
            return
        now, done, presses = time.time(), self._battery_seen(), self._press_log()
        since_raw = self.store.get_setting("feeder_battery_since")
        if not since_raw:
            return
        # cheap pre-check before reading the ledger: a meal past its press time, not done
        cand = [(due, sl, key) for due, sl, key in self._slot_occurrences(st)
                if due + p.switchbot_press_after_min * 60 <= now and key not in done
                and float(since_raw) <= due - 10 * 60]
        if not cand:
            return
        try:
            ledger = await self._get_ledger() if self.neakasa is not None else None
        except Exception:
            ledger = None
        owed = [o for o in self._owed_meals(st, ledger) if o[0] + p.switchbot_press_after_min * 60 <= now]
        if not owed:
            return
        due, sl, key = owed[-1]
        tries = presses.get(key, [])
        if len(tries) >= p.switchbot_max_presses:
            if self.store.get_setting("switchbot_gave_up") != key:
                self.store.put_setting("switchbot_gave_up", key)
                self.n.action_needed(f"{sl.hhmm} meal: couldn't wake the feeder",
                                     f"The feeder is on battery and asleep, and the {sl.hhmm} meal hasn't run. "
                                     f"The SwitchBot pressed its button {len(tries)} times without waking it "
                                     f"enough to feed. Press the feed button by hand (the monitor sends the "
                                     f"meal when it wakes), or plug it back in.")
            return
        if tries and now - tries[-1] < p.switchbot_retry_after_min * 60:
            return
        if self.dry_run or p.killswitch.exists():
            log.info("switchbot: would press for the %s meal, but %s", sl.hhmm,
                     "dry-run" if self.dry_run else "the kill switch is set")
            return
        try:                                        # asleep for real? an awake feeder answers
            await asyncio.wait_for(self.r.device_time(), 10)
            log.info("switchbot: the feeder answers - not pressing")
            return
        except Exception:
            pass
        presses[key] = tries + [now]
        self.store.put_setting("switchbot_presses", json.dumps(dict(list(presses.items())[-20:])))
        res = await self._press(p.switchbot_mac)
        self.store.record_remediation(sl.hhmm, "switchbot_press",
                                      f"{'ok' if res.ok else 'FAILED'} in {res.seconds:.0f}s, {res.attempts} tries, "
                                      f"rssi {res.rssi}, battery {res.battery}% {res.error}".strip())
        log.warning("switchbot: press for the %s meal: %s (%d tries, %.0fs, battery %s%%)",
                    sl.hhmm, "ok" if res.ok else "FAILED " + res.error, res.attempts, res.seconds, res.battery)
        if res.battery is not None and res.battery <= p.switchbot_battery_low \
                and self.store.get_setting("switchbot_battery_alerted") != str(res.battery // 10):
            self.store.put_setting("switchbot_battery_alerted", str(res.battery // 10))
            self.n.action_needed("SwitchBot battery low",
                                 f"The SwitchBot on the feed button is at {res.battery}%. Replace its CR2 cell.")
        if not res.ok:
            if len(presses[key]) == 1:
                self.n.fyi("SwitchBot press failed",
                           f"Tried to wake the feeder for the {sl.hhmm} meal but the press didn't go "
                           f"through ({res.error or 'no answer'}). Trying again in "
                           f"{p.switchbot_retry_after_min:.0f} min.")
            return
        end = time.time() + p.switchbot_wake_wait_s
        while time.time() < end:
            await self._sleep(3)
            try:
                st2 = await self.r.status()
            except Exception:
                continue
            if st2.state != FeederState.SLEEPING:
                log.info("switchbot: feeder awake (%s) after the press", st2.state.name)
                self._battery_st = st2
                await self._battery_rescue(st2)
                return
        log.warning("switchbot: pressed, but the feeder didn't come online in %.0fs", p.switchbot_wake_wait_s)
