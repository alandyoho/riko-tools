"""monitor_clock.py — Keep the feeder's clock right without skipping or repeating a meal.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import logging
import time

from riko import FeederState, RikoStatus, Schedule
from monitor_base import _today, _tod, _dst_active_now

log = logging.getLogger("riko.monitor")


class ClockChecks:
    async def _check_clock(self, st: RikoStatus) -> None:
        """Verify the device's clock against real wall-clock time, using the device's
        OWN timezone data (base offset + DST flag). FW 1.0.0-0023 fixed DST handling,
        so the correct configuration is the honest one -- base offset with dst=1 and
        the real DST boundary dates -- and the device applies the +1 itself in summer.
        We flag drift only when the device's effective time is actually wrong, not when
        its stored offset differs from some hardcoded number.

        `tz_offset` in config is now just the FALLBACK we'd write if we ever needed to
        force-correct a device whose own DST handling is broken (older firmware). On
        -0023+ this check should essentially never fire.
        """
        tz = st._p("timeZoneMsg", {}) or {}
        zone = tz.get("zone")
        if zone is None:
            return

        # What time does the DEVICE think it is, from its own config?
        dev_offset = zone + (1 if tz.get("dst") and _dst_active_now(tz) else 0)
        # What offset does the device's own timezone actually require right now?
        # We can't run a full tz database here, but we can sanity-check against the
        # host's real UTC offset, since the Pi is NTP-synced and in the same zone.
        real_offset = -round((time.timezone if not time.localtime().tm_isdst
                              else time.altzone) / 3600)

        drift_h = dev_offset - real_offset
        if drift_h == 0:
            return  # device clock is correct -- nothing to do

        msg = (f"Device effective offset is UTC{dev_offset:+d} "
               f"(zone {zone}, dst={tz.get('dst')}), but real offset is "
               f"UTC{real_offset:+d} -- off by {drift_h:+d}h.")
        if self.dry_run or self.p.killswitch.exists():
            self.n.action_needed("Clock drifted", msg + " (not auto-fixing)")
            return
        await self._fix_clock(msg, real_offset)

    async def _fix_clock(self, msg: str, real_offset: int) -> None:
        """Correct a genuinely-wrong device clock. Prefer letting the device do DST:
        write the base (standard-time) offset with dst=1 and let the firmware apply
        the +1 when active. Only fall back to a flat offset if that doesn't hold."""
        # base offset = standard-time offset for this zone (real minus DST if active)
        base = real_offset - (1 if time.localtime().tm_isdst else 0)
        try:
            await self.r.set_timezone(base, dst=True)
            self.n.fyi("Clock re-synced",
                       msg + f" Wrote base offset {base:+d} with dst=1 (device applies DST).")
        except Exception as exc:
            self.n.action_needed("Clock fix failed", f"{msg} set_timezone error: {exc}")


    # ---- keeping the feeder's clock right ------------------------------------------
    def _sync_would_cost_a_meal(self, device_tod: float, drift: float, lead: float,
                                slots: list[int]) -> str | None:
        """Would correcting the clock right now skip or repeat a meal? Returns that
        meal's HH:MM if so.

        A sync moves the feeder's clock by `drift` seconds in one jump. The feeder
        starts a meal at (slot - lead) by its own clock. If its clock jumps from before
        that moment to more than a few minutes past the slot, it marks the meal Expired
        instead of serving it (2026-10-12: a 22.7-minute jump that landed 6 minutes
        after the 03:55 slot; on 2026-09-28 a jump that landed 5 minutes after did
        serve). A backward jump from after a meal's start to before its expiry could
        serve it twice.
        """
        landing = device_tod + drift
        for slot in slots:
            for day in (-86400, 0, 86400):
                start, expires = slot + day - lead, slot + day + self.p.clock_late_ok_s
                skips = drift > 0 and device_tod < start and landing > expires
                repeats = drift < 0 and device_tod >= start and landing < expires
                if skips or repeats:
                    return time.strftime("%H:%M", time.gmtime(slot))
        return None

    async def _keep_clock(self, st: RikoStatus) -> None:
        """Read the feeder's own clock and correct it as soon as it is wrong.

        The feeder's clock falls 20-30 minutes behind after even a short power
        interruption (5 min unplugged on 2026-09-27 -> 28.2 min slow; 3 min on
        2026-10-11 -> 22.7 min slow) and never corrects itself; every meal then runs
        that late. The feeder reports its clock on request (Riko.device_time), so
        every couple of minutes compare it with ours and sync when they differ.

        The one time not to sync is when the jump itself would cost a meal (see
        _sync_would_cost_a_meal). Then the feeder is left to run that meal on its own
        clock, and the sync happens right after.
        """
        now = time.time()
        if now < self._clock_next_check or st.state != FeederState.IDLE:
            return                              # never mid-meal; asleep on battery it can't answer
        self._clock_next_check = now + self.p.clock_check_every_s
        try:
            device = await self.r.device_time()
        except Exception as exc:
            log.info("clock: couldn't read the feeder's clock: %r", exc)
            return
        drift = now - device                    # + = the feeder is slow
        if abs(drift) < self.p.clock_tolerance_s:
            if self._clock_syncs:
                log.info("clock: the feeder is back in step")
            self._clock_syncs, self._clock_stuck_alerted, self._clock_held_for = 0, False, None
            return
        mins = abs(drift) / 60
        how = f"{mins:.1f} min {'slow' if drift > 0 else 'fast'}"
        if abs(drift) > 2 * 3600:
            # hours out is a timezone or DST setting, which _check_clock owns - not drift
            if self.store.get_setting("clock_tz_alerted") != _today():
                self.store.put_setting("clock_tz_alerted", _today())
                self.n.action_needed(
                    "Feeder clock is hours off",
                    f"The feeder's clock is {mins / 60:.1f} hours {'behind' if drift > 0 else 'ahead'}. That "
                    f"looks like a timezone setting, not drift, so it was left alone. Check it in the app.")
            return
        sched = Schedule.from_status(st)
        slots = [sl.seconds_from_midnight for _, sl in sched.active_today()] if sched else []
        lead = max(0, st.default_feed.soak_min) * 60
        meal = self._sync_would_cost_a_meal(_tod(device), drift, lead, slots)
        if meal and drift < 0 and not await self._meal_ran(meal):
            # A fast clock "repeats" a meal only if that meal ran. On battery the feeder
            # can skip it outright (2026-11-09 15:55: woke 80 min fast, no record) - then
            # holding just keeps the clock wrong, and syncing back may even let it run.
            log.info("clock: %s; the %s meal has no record, so syncing anyway", how, meal)
            meal = None
        if meal:
            if self._clock_held_for != meal:
                self._clock_held_for = meal
                self.n.fyi(
                    f"Feeder clock is {how} — fixing it after the {meal} meal",
                    f"Correcting it right now would make the feeder skip or repeat the {meal} meal. "
                    f"So that meal will run about {mins:.0f} min {'late' if drift > 0 else 'early'}, "
                    f"and the clock will be synced straight after.")
            return
        allowed, why = self._remediation_allowed(0.0, 0.0)
        if not allowed:
            log.info("clock: the feeder is %s; would sync but %s", how, why)
            return
        if self._clock_syncs >= 2:              # two syncs didn't take: say so, then try every 30 min
            if not self._clock_stuck_alerted:
                self._clock_stuck_alerted = True
                self.n.action_needed(
                    "Feeder clock won't sync",
                    f"The feeder's clock is {how} and two syncs haven't fixed it. Meals will run that "
                    f"far off schedule. Trying again every 30 minutes.")
            self._clock_next_check = now + 1800
            await self.r.sync_time()
            return
        self._clock_syncs += 1
        await self.r.sync_time()
        self._clock_next_check = now + 30       # confirm it took
        if self._clock_syncs == 1:
            self.n.fyi(f"Feeder clock was {how} — synced",
                       f"The feeder's clock was {how}. It falls behind after a power interruption. "
                       f"It has been synced, so meals stay on schedule.")
