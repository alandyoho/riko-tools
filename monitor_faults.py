"""monitor_faults.py — What happens while a meal is running: state changes, grinder jams and other
faults, a missing bowl, a meal paused on purpose.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from riko import ERROR_CODES, FeedCtrl, FeederState, RikoStatus
from monitor_base import NEVER_RETRY, PUMP_STALL, BOWL_MISSING, COVER_OFF, COVER_OFF_GAP_S, PAUSED, PAUSED_REMIND_MIN, BOWL_MISSING_DEBOUNCE_POLLS, _today, _current_slot_label, _planned_food_today

log = logging.getLogger("riko.monitor")


class FaultChecks:
    async def _check_state(self, st: RikoStatus) -> None:
        prev, cur = self._last_state, st.state
        if cur != prev:
            self.store.log_feed(cur.name, st.state_param)
            self._last_state = cur
            if cur == FeederState.SERVING or (prev == FeederState.PREPARING and cur == FeederState.IDLE):
                self._served_at = time.time()  # a meal just went out, slot or not

        if st.state != FeederState.SUSPENDED or st.state_param not in NEVER_RETRY:
            if self._jam is not None:      # that grinder fault is over
                self._end_jam(st)
        if not (st.state == FeederState.SUSPENDED and st.state_param == PAUSED):
            self._paused_since = None
        if not (st.state == FeederState.SUSPENDED and st.state_param == COVER_OFF) \
                and self.store.get_setting("cover_off_seen") not in (None, "0"):
            self.store.put_setting("cover_off_seen", "0")      # cover back on: episode over
            log.info("cover-off stop is over")
        if st.state == FeederState.SUSPENDED:
            await self._handle_suspension(st)
        elif st.state == FeederState.FAULT:
            self.n.action_needed("Feeder fault",
                                 f"Device in FAULT (param {st.state_param}). Needs a look.")

    def _unjam_tries_left(self, slot: str) -> int:
        used = self.store.db.execute(
            "SELECT COUNT(*) FROM remediations WHERE day=? AND slot=? AND kind='unjam'",
            (_today(), slot)).fetchone()[0]
        return self.p.max_unjam_per_slot - used

    async def _auto_unjam(self, slot: str) -> str | None:
        """Clear a grinder jam (code 13) with pause, 20 s, resume. OFF by default
        (Policy.auto_unjam): on 2026-11-05 it went 0 for 10 on a real food jam — each
        resume restarts the grinder, nothing gets past the blockage, the feeder calls
        it jammed again after a fixed ~90 s, and every resume restarts the feeder's
        10-minute give-up timer, so the meal is held up longer. The one "success"
        (07:50 the same day) jammed with the food already in; only water was left.

        The feeder never clears a jam by itself (0 of 30, 10-20 to 11-03); without a
        hand-clear it gives up at 10 minutes and serves a partial meal. On 2026-11-05
        07:50 a pause + resume cleared one within a second of the resume, and the meal
        was served in full on time with nothing extra in the bowl. foodProvide does
        nothing while idle (Test A), so it isn't used. A plain resume from the app did
        not clear the 10-12 jam; that one is why this pauses first.

        Up to two tries, at most max_unjam_per_slot per meal per day. Watches state and
        the scale for 60 s after each resume; stops if the hopper is taken out (someone
        is clearing it by hand) or food drops into the bowl. Never sends END: that
        serves whatever is ground. Returns None if it cleared, else why not."""
        jam = self._jam
        steps: list[dict] = []

        async def look(label: str) -> RikoStatus:
            st = await self.r.status()
            food = None
            try:
                gram, bowl = await self.r.live_scale()
                food = round(gram - bowl, 1) if gram > bowl / 2 else None
            except Exception:
                pass
            steps.append({"t": int(time.time()), "step": label, "state": f"{st.state.name}/{st.state_param}",
                          "bowl": food})
            log.warning("unjam: %s -> %s, bowl %s g", label, steps[-1]["state"], food)
            return st

        def stop_reason(st: RikoStatus) -> str | None:
            cover = st.reported_at("bCoverAbsent")
            if cover is not None and cover >= jam["start"] - 5:
                return "the hopper was taken out"
            grams = [x["bowl"] for x in steps if x.get("bowl") is not None]
            if len(grams) >= 2 and grams[-1] - grams[0] >= self.p.overdispense_alert_g:
                return f"{grams[-1] - grams[0]:.0f} g dropped into the bowl"
            return None

        why: str | None = "already tried twice for this meal"
        try:
            st = await look("start")
            for attempt in (1, 2):
                if self._unjam_tries_left(slot) <= 0:
                    break
                why = f"pause + resume tried {attempt} time{'s' if attempt > 1 else ''}, still jammed"
                if stop_reason(st):
                    why = stop_reason(st)
                    break
                self.store.record_remediation(slot, "unjam", f"try {attempt}")
                try:
                    await self.r.feed_control(FeedCtrl.PAUSE)
                except Exception as exc:          # refused while suspended: still try the resume
                    steps.append({"t": int(time.time()), "step": "pause refused", "error": repr(exc)})
                await self._sleep(20)
                await self.r.feed_control(FeedCtrl.RESUME)
                for i in range(6):
                    await self._sleep(10)
                    st = await look(f"try {attempt} +{10 * (i + 1)}s")
                    if st.state in (FeederState.PREPARING, FeederState.SERVING, FeederState.IDLE):
                        jam["auto_cleared"] = True
                        why = None
                        break
                    if stop_reason(st):
                        break
                if why is None:
                    break
                if stop_reason(st):
                    why = stop_reason(st)
                    break
        except Exception as exc:
            why = f"the unjam attempt failed ({exc!r})"
        result = "cleared" if why is None else "not cleared: " + why
        log.warning("unjam %s: %s", slot, result)
        self.store.record_remediation(slot, "unjam_result", result + " | " + json.dumps(steps))
        return why

    def _end_jam(self, st: RikoStatus) -> None:
        """Record how a grinder fault ended, for the jam log (table `jams`).

        The feeder has never cleared a jam by itself: of 30 from 10-20 to 11-03, 18 were
        cleared by hand (hopper out, stuck food removed, hopper back) and 12 timed out at
        10 minutes and served what they had. Taking the hopper out doesn't change the
        state — it stays jammed until the hopper is back — so a hand-clear shows up as
        bCoverAbsent being reported after the jam began."""
        jam, self._jam = self._jam, None
        cover = st.reported_at("bCoverAbsent")
        handled = cover is not None and cover >= jam["start"] - 5
        if st.state == FeederState.PREPARING:
            outcome = ("cleared by hand (hopper out and back)" if handled else
                       "cleared by pause + resume (monitor)" if jam.get("auto_cleared") else
                       "cleared, no hopper removal seen")
        elif st.state == FeederState.SERVING:
            outcome = "gave up, served what it had" + (" (hopper was taken out)" if handled else "")
        elif st.state == FeederState.SUSPENDED:
            outcome = "then " + ERROR_CODES.get(st.state_param, f"code {st.state_param}")
        else:
            outcome = st.state.name.lower()
        log.info("grinder fault ended after %.0f s: %s", time.time() - jam["start"], outcome)
        try:
            self.store.jam_update(jam["row"], jam["samples"], int(time.time()), outcome)
        except Exception as exc:
            log.warning("jam log: %r", exc)

    async def _handle_grinder_fault(self, code: int, name: str, slot: str = "adhoc") -> None:
        """Alert once per grinder fault (then every 10 minutes) and watch the bowl with the
        live scale. A jam (13) first gets pause + resume (_auto_unjam); other grinder
        faults are never retried.

        The feeder grinds until its scale sees the target weight. When food backs up
        behind a jam the scale sees nothing, the grinder keeps going, and everything
        that built up can drop into the bowl at once - uncounted and dry. On
        2026-10-12 a jammed meal recorded as 0 g of food left about 56 g extra in the
        bowl, most likely when the meal was resumed. So: tell the owner to take the
        bowl off first, and say so if the bowl's weight jumps while it is stuck.
        """
        food, bowl_off = None, False
        try:
            gram, bowl = await self.r.live_scale()
            if gram > bowl / 2:                    # otherwise the bowl is off the tray
                food = gram - bowl
            else:
                bowl_off = True
        except Exception as exc:
            log.warning("grinder fault: couldn't read the scale: %r", exc)
        now = time.time()
        if self._jam is not None and self._jam["code"] != code:
            self._end_jam(RikoStatus({"deviceState": {"value": {"state": int(FeederState.SUSPENDED), "param": code}}}))
        if self._jam is None:
            row = self.store.jam_start(slot, code, None if food is None else round(food, 1))
            self._jam = {"code": code, "alerted_at": now, "base": food, "dumped": False,
                         "start": now, "row": row, "samples": [(int(now), None if food is None else round(food, 1))]}
            if code != 13:
                self.n.action_needed(f"Feeder stuck: {name}",
                                     "Mechanical fault — not auto-retrying. Please check the grinder.")
                return
            meal = f"{_today()} {slot}"
            if self.store.get_setting("jam_alerted") == meal:
                log.info("grinder jam again at the %s meal; already alerted for it", slot)
                return                               # one alert per jammed meal
            self.store.put_setting("jam_alerted", meal)
            why = None
            if self.p.auto_unjam and not (food is None and bowl_off) and not self.dry_run \
                    and not self.p.killswitch.exists():
                self.n.fyi(f"Grinder jammed at the {slot} meal",
                           "Trying to clear it with pause + resume. You'll hear back within two minutes.")
                why = await self._auto_unjam(slot)
                if why is None:
                    self.n.fyi(f"Jam cleared at the {slot} meal",
                               "Pause + resume got the meal going again. Nothing to do.")
                    return
            in_bowl = (f" The bowl holds about {max(0, food):.0f} g right now." if food is not None
                       else " The bowl is off the tray right now.")
            tried = f"Couldn't clear it automatically ({why}). " if why else ""
            self.n.action_needed(
                f"Feeder stuck: {name}",
                f"{tried}The meal is on hold; without a hand-clear it gives up at 10 minutes and "
                "serves what it has. Take the bowl off BEFORE you clear it: food that has built "
                f"up behind a jam can drop all at once, dry and uncounted (about 56 g did on Oct 12).{in_bowl}")
            return
        jam = self._jam
        jam["samples"].append((int(now), None if food is None else round(food, 1)))
        try:
            self.store.jam_update(jam["row"], jam["samples"])
        except Exception as exc:
            log.warning("jam log: %r", exc)
        if food is not None and jam["base"] is None:
            jam["base"] = food                     # the bowl is back on; measure from here
        if (food is not None and jam["base"] is not None and not jam["dumped"]
                and food - jam["base"] >= self.p.overdispense_alert_g):
            jam["dumped"] = True
            self.n.action_needed(
                f"About {food - jam['base']:.0f} g just dropped into the bowl",
                f"While the feeder was stuck ({name}) the bowl went from about {max(0, jam['base']):.0f} g "
                f"to {food:.0f} g. That is food from behind the jam, dry and not counted in the "
                f"meal record. Take the bowl off and remove it.")
        if now - jam["alerted_at"] >= 600:
            jam["alerted_at"] = now
            self.n.action_needed(f"Feeder still stuck: {name}",
                                 "It has been stuck for over 10 minutes. Take the bowl off before you "
                                 "resume or clear it.")

    async def _handle_bowl_missing_suspension(self, st: RikoStatus, name: str, slot: str) -> None:
        """Auto-resume a feed that's only paused because the bowl was missing.

        Unlike other suspensions, "bowl is now present" is unambiguous confirmation
        the blocking condition is gone — there's no real fault to diagnose, just a
        forgotten bowl. Debounced: requires BOWL_MISSING_DEBOUNCE_POLLS consecutive
        polls showing bowl_in=True before resuming, so a flickering sensor reading
        during placement doesn't trigger a premature/false resume. Still respects
        dry-run / kill switch / daily cap like every other auto-action.
        """
        if not st.bowl_in:
            if self._bowl_back_count:
                log.info("bowl missing again before debounce completed; resetting")
            self._bowl_back_count = 0
            self.n.action_needed(
                f"Feeder waiting on bowl: {name}",
                f"Slot {slot} is paused with no bowl on the tray. Put one back and "
                f"I'll resume it automatically — or resume it yourself in the app."
            )
            return

        self._bowl_back_count += 1
        if self._bowl_back_count < BOWL_MISSING_DEBOUNCE_POLLS:
            log.info("bowl detected (%d/%d polls), waiting to confirm before resuming",
                     self._bowl_back_count, BOWL_MISSING_DEBOUNCE_POLLS)
            return

        allowed, why = self._remediation_allowed(0.0, 0.0)  # resuming, not dispensing anew
        if not allowed:
            self.n.action_needed(
                "Bowl back, but not auto-resuming",
                f"Slot {slot} still paused ({name}). Bowl detected, but auto-resume is "
                f"held ({why}). Resume it yourself in the app."
            )
            return

        try:
            result = await self.r.feed_control(FeedCtrl.RESUME)
            self.store.record_remediation(slot, "bowl_resume", "ok")
            self.n.fyi("Feed auto-resumed",
                      f"Bowl was back on the tray for slot {slot} — resumed automatically. "
                      f"Device now {result.state.name if hasattr(result,'state') else result}.")
        except Exception as exc:
            self.store.record_remediation(slot, "bowl_resume", "failed")
            self.n.action_needed("Auto-resume failed",
                                 f"Bowl's back for slot {slot} but resuming it didn't take: "
                                 f"{exc}. Resume it yourself in the app.")
        finally:
            self._bowl_back_count = 0

    def _handle_paused(self, slot: str) -> None:
        """A meal paused on purpose (siri.sh pause, or the app): one quiet note, and one
        urgent reminder if it's still paused after PAUSED_REMIND_MIN. It holds its food
        until resumed (2026-09-30: paused 10 min, then served in full). Used to send an
        urgent "Feeder suspended: code 5" every pass."""
        now = time.time()
        if self._paused_since is None:
            self._paused_since, self._paused_reminded = now, False
            log.info("meal paused (slot %s)", slot)
            self.n.fyi("Meal paused",
                       f"The {slot} meal is paused and holding its food. Say \"resume feeder\" (or resume "
                       f"it in the app) to finish it. It will be logged as \"stopped manually\".")
        elif not self._paused_reminded and now - self._paused_since >= PAUSED_REMIND_MIN * 60:
            self._paused_reminded = True
            self.n.action_needed("Meal still paused",
                                 f"The {slot} meal has been paused for {PAUSED_REMIND_MIN:.0f} minutes. "
                                 f"Say \"resume feeder\" to serve it.")

    def _handle_cover_off(self, name: str) -> None:
        """Hopper or cover off (code 12): one alert per episode, retried until it gets out.
        When it was last seen is kept in the settings table, so a restart in the middle
        doesn't alert again. Used to alert every pass: 16 times in 10 min on 2026-12-14,
        across a reboot of the Pi."""
        now = time.time()
        if now - float(self.store.get_setting("cover_off_seen") or 0) > COVER_OFF_GAP_S:
            log.info("suspension code=%s (%s) has no auto-fix path", COVER_OFF, name)
            if not self.n.action_needed(
                    f"Feeder suspended: {name}",
                    f"The hopper or its cover is off or not fully seated (code {COVER_OFF}). Put it back "
                    f"on; the monitor can't fix this one itself."):
                return                          # couldn't send; try again next pass
        self.store.put_setting("cover_off_seen", str(now))

    async def _handle_suspension(self, st: RikoStatus) -> None:
        code = st.state_param
        name = ERROR_CODES.get(code, f"code {code}")
        slot = _current_slot_label(st, self.tz_offset)

        if code in NEVER_RETRY:
            await self._handle_grinder_fault(code, name, slot)
            return
        if code == BOWL_MISSING:
            await self._handle_bowl_missing_suspension(st, name, slot)
            return
        if code == PAUSED:
            self._handle_paused(slot)
            return

        if code == COVER_OFF:
            self._handle_cover_off(name)
            return

        if code != PUMP_STALL:
            await self._deter(st, code, slot)
            log.info("suspension code=%s (%s) has no auto-fix path", code, name)
            self.n.action_needed(f"Feeder suspended: {name}",
                                 f"Error code {code}. The monitor can't fix this one itself.")
            return

        # pump stall
        log.info("pump stall detected: slot=%s state_param=%s", slot, code)

        if self.store.remediated_slot(slot, "unclog"):
            log.warning("slot %s already auto-recovered once today; stalled again, "
                        "not retrying (once-per-slot cap)", slot)
            self.n.action_needed("Pump stalled again",
                                 f"Already auto-recovered slot {slot} once today and it "
                                 f"stalled again. Manual attention: reseat the water tank.")
            return

        planned = _planned_food_today(st, self.tz_offset)
        allowed, why = self._remediation_allowed(8.0, planned)
        if not allowed:
            log.info("auto-unclog for slot %s held off: %s", slot, why)
            self.n.action_needed("Pump stalled - not auto-fixing",
                                 f"{name}. Holding off ({why}). Run `riko unclog` yourself "
                                 f"if the cat needs the meal.")
            return

        log.info("starting auto-unclog for slot %s (planned %.0fg food today so far)",
                 slot, planned)
        t0 = time.monotonic()
        journal: list[dict[str, Any]] = []
        try:
            result = await self.r.unclog(journal=journal)
            elapsed = time.monotonic() - t0

            # riko.py's unclog() already logs each step as it happens (its own `note()`
            # helper). No need to repeat that detail here — what's missing is a single
            # summary line tying the whole sequence together, since per-step lines are
            # easy to lose in the scroll when reviewing after the fact.
            step_names = " -> ".join(s.get("step", "?") for s in journal)
            self.store.record_remediation(slot, "unclog", "ok")
            log.info("auto-unclog for slot %s SUCCEEDED in %.1fs, device now %s "
                     "(%d steps: %s)", slot, elapsed, result.state.name, len(journal), step_names)
            self.n.fyi("Pump stall auto-cleared",
                       f"Primed and resumed slot {slot}. Device now {result.state.name}.")
        except Exception as exc:
            elapsed = time.monotonic() - t0
            self.store.record_remediation(slot, "unclog", "failed")
            got_to = journal[-1].get("step", "?") if journal else "before first step"
            log.error("auto-unclog for slot %s FAILED after %.1fs, got as far as "
                     "'%s' (%d steps completed): %s",
                     slot, elapsed, got_to, len(journal), exc, exc_info=True)
            self.n.action_needed("Auto-recovery failed",
                                 f"unclog on slot {slot} didn't take (got to '{got_to}'): "
                                 f"{exc}. Reseat the tank and feed manually.")
