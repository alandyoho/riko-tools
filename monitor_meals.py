"""monitor_meals.py — After a meal: failed and missed meals from the ledger, a duplicate turned away,
meals short on water (topped up), food the feeder didn't count.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import json
import logging
import time

from riko import FeederState, RikoStatus, Schedule
import topup
from monitor_base import _today, decode_fail_reason, _tod, _on_battery, _near_a_feed_slot

log = logging.getLogger("riko.monitor")


class MealChecks:
    async def check_ledger_failures(self, st: RikoStatus) -> None:
        """Poll the intake ledger, but only within ~20 min of a scheduled feed slot
        (see _near_a_feed_slot). Alerts once per newly-seen failed feed, decoded to
        plain English via decode_fail_reason. Remembers the high-water mark of
        feed_time we've already processed in the settings table, so restarts don't
        cause duplicate alerts.

        This is what added detection for `reason=4` ("device busy" / internal
        work-state stuck) after we found a scheduled feed silently rejected with no
        error anywhere else in the telemetry — see reason4-finding.md.
        """
        just_served = self._served_at is not None and time.time() - self._served_at < 20 * 60
        if not _near_a_feed_slot(st) and not just_served:
            log.debug("ledger check: not near a feed slot, skipping")
            return
        try:
            ledger = await self._get_ledger()
        except Exception as exc:
            log.warning("ledger check failed: %r", exc)
            return

        last_seen_raw = self.store.get_setting("ledger_last_feed_time")
        last_seen = int(last_seen_raw) if last_seen_raw else 0
        newest = last_seen
        new_failures = 0

        for f in ledger.get("feed_list", []):
            ft = f.get("feed_time", 0)
            if ft <= last_seen:
                continue
            newest = max(newest, ft)
            self._check_overdispense(ledger, f)   # failed meals too: a jam can dump uncounted food
            try:
                await self._check_water_short(st, f)
            except Exception as exc:
                log.warning("water top-up check failed: %r", exc)
            self._nudge_arm(f)
            if f.get("status") == 1:
                continue  # succeeded
            reason_str = decode_fail_reason(f.get("fail_reason", ""))
            when = time.strftime("%H:%M", time.localtime(ft))
            if reason_str == "stopped manually" and (f.get("feed_weight") or 0) > 0:
                # a paused-then-resumed meal is logged as failed though it was served
                self.n.fyi(f"{when} meal logged as stopped manually",
                           f"It was paused and resumed, so the feeder logged it as failed, but it "
                           f"served {f.get('feed_weight')} g food + {f.get('water_weight')} g water.")
                continue
            other = self._busy_with_another_meal(f, ledger, st)
            if other:
                # a meal was already under way (the rescue's feed, a manual one): the
                # feeder turned away its own try at the same meal - one meal, not a failure
                self.n.fyi(f"{when} meal: duplicate turned away",
                           f"The feeder's own try at the {when} meal was refused because {other} "
                           f"was already running. He got one meal, as intended.")
                log.info("ledger: %s %s feed refused as busy while %s - not a failure",
                         when, f.get("way", "?"), other)
                continue
            if self._served_in_full(f):
                # 2026-12-14 07:56: flagged failed for code 12, but all of it was in the bowl
                self.n.fyi(f"{when} meal served in full, but flagged",
                           f"The feeder logged it as failed ({reason_str}), but it served all of it: "
                           f"{f.get('feed_weight')} g food + {f.get('water_weight')} g water (planned "
                           f"{f.get('plan_feed_weight')} + {f.get('plan_water_weight')}). No make-up "
                           f"meal needed.")
                log.info("ledger: %s feed flagged (%s) but served in full - not a failure", when, reason_str)
                continue
            new_failures += 1
            way = f.get("way", "?")
            plan = f"{f.get('plan_feed_weight')}g food / {f.get('plan_water_weight')}g water"
            got = f"{f.get('feed_weight')}g / {f.get('water_weight')}g"
            self.n.action_needed(
                f"Feed failed at {when}",
                f"{way} feed at {when} failed: {reason_str}\n"
                f"Planned {plan}, delivered {got}.\n"
                f"Check on the cat / consider a manual feed if this was scheduled."
            )
            log.warning("ledger: feed failure at %s way=%s %s", when, way, reason_str)

        if new_failures:
            log.info("ledger check: %d new failure(s) found and reported", new_failures)
        else:
            log.info("ledger check: ran near feed slot, no new failures")

        if newest > last_seen:
            self.store.put_setting("ledger_last_feed_time", str(newest))

    @staticmethod
    def _served_in_full(f: dict) -> bool:
        """A feed logged as failed whose whole portion was still served. Water may be 1 g
        under, as on normal meals. Not when the bowl itself was the fault (20-22): the food
        may be weighed out but out of his reach. Not when the record is a likely misweigh."""
        food, water = f.get("feed_weight") or 0, f.get("water_weight") or 0
        plan_food, plan_water = f.get("plan_feed_weight") or 0, f.get("plan_water_weight") or 0
        if plan_food <= 0 or food < plan_food or water < plan_water - 1 or topup.implausible_record(f):
            return False
        try:
            d = json.loads(f.get("fail_reason") or "{}")
        except (ValueError, TypeError):
            return False
        return not (d.get("reason") == 2 and d.get("resParam") in (20, 21, 22))

    @staticmethod
    def _busy_with_another_meal(f: dict, ledger: dict, st: RikoStatus) -> str:
        """For a feed refused as "device busy" while preparing or serving (reason 4,
        resParam 1/2): the other meal that kept it busy, or "" if there is no sign of one.

        On 2026-11-11 the battery rescue sent the 13:55 meal at 13:47:31; at 13:48:00 the
        feeder tried its own 13:55 meal, was refused "busy (FoodPreparing)" and that went
        into the ledger as a failed auto feed - a false urgent "Feed failed". Evidence of
        the other meal: another ledger feed that delivered food within 15 minutes, or the
        feeder preparing/serving right now (the ledger record of a feed only appears once
        it is served). With neither, the refusal stays a real failure (a stuck state)."""
        try:
            d = json.loads(f.get("fail_reason") or "{}")
        except (ValueError, TypeError):
            return ""
        if d.get("reason") != 4 or d.get("resParam") not in (1, 2):
            return ""
        ft = f.get("feed_time", 0)
        for g in ledger.get("feed_list", []):
            if g is f or (g.get("feed_weight") or 0) <= 0:
                continue
            if abs((g.get("feed_time") or 0) - ft) <= 15 * 60:
                when = time.strftime("%H:%M", time.localtime(g["feed_time"]))
                return f"a {g.get('way', '?')} feed (served {when})"
        if st.state in (FeederState.PREPARING, FeederState.SERVING) and time.time() - ft < 15 * 60:
            return "another feed"
        return ""

    async def _check_water_short(self, st: RikoStatus, feed: dict) -> None:
        """Add the water a meal was served without, as a water-only manual feed.

        The feeder serves when the soak timer runs out, wherever it is in the meal. On
        2026-11-05 a jam held the 09:55 meal for 35 minutes; once it was cleared it put
        in the last food and three of five water doses and served at once: 5 g + 21 g
        instead of 5 + 35, food barely soaked. Water-only feeds don't soak (two 5 g
        ones on 10-22 finished 41 s apart), so a top-up takes the bowl away for well
        under a minute.

        The water owed is what the food that arrived should have had at the meal's
        own ratio, so a partial meal (food cut short too) owes nothing. Once per meal,
        only within water_topup_window_min of serving, never in the 20 minutes before
        a scheduled meal, only with the feeder idle and the bowl on, and only while
        the live scale shows the meal untouched: the feed retracts the tray for about
        40 s, so if he has started eating it just sends a note."""
        food, water = feed.get("feed_weight") or 0, feed.get("water_weight") or 0
        plan_food, plan_water = feed.get("plan_feed_weight") or 0, feed.get("plan_water_weight") or 0
        if food <= 0 or plan_food <= 0 or plan_water <= 0:
            return                                    # water-only feeds (including ours)
        when = time.strftime("%H:%M", time.localtime(feed["feed_time"]))
        bad = topup.implausible_record(feed)
        if bad:                                       # a misweigh: the water owed would be nonsense
            key = f"water {feed['feed_time']}"
            if self.store.get_setting("water_topup_last") != key:
                self.store.put_setting("water_topup_last", key)
                log.warning("meal %s: %s - not trusting it; no water top-up", when, bad)
                self.n.fyi(f"{when} meal: the feeder's record looks wrong",
                           f"{bad[0].upper()}{bad[1:]}, more than it can serve - most likely a misweigh "
                           f"(something pressing on the bowl while it dispensed). No water was added. "
                           f"Check the bowl if you can.")
            return
        owed = round(food * plan_water / plan_food - water)
        if owed < self.p.water_topup_min_g:
            return
        owed = min(owed, int(self.p.water_topup_max_g))
        served = f"{food:g} g food + {water:g} g water (planned {plan_food:g} + {plan_water:g})"
        key = f"water {feed['feed_time']}"
        if self.store.get_setting("water_topup_last") == key:
            return
        self.store.put_setting("water_topup_last", key)
        why = None
        sched = Schedule.from_status(st)
        soon = [sl.hhmm for _, sl in (sched.active_today() if sched else [])
                if 0 <= (sl.seconds_from_midnight - _tod()) % 86400 < 20 * 60]
        if not self.p.water_topup or self.dry_run or self.p.killswitch.exists():
            why = "automatic water top-up is off (kill switch, dry run or policy)"
        elif time.time() - feed["feed_time"] > self.p.water_topup_window_min * 60:
            why = "it was served too long ago"
        elif soon:
            why = f"the {soon[0]} meal is about to start"
        elif st.state != FeederState.IDLE or not st.bowl_in:
            why = "the feeder is busy or the bowl is off"
        else:
            # A water-only feed pulls the tray in for ~40 s: never from under him.
            bowl = await self._bowl_now()
            if bowl is None:
                why = "the bowl couldn't be weighed"
            elif bowl < food + water - self.p.water_topup_eaten_g:
                why = (f"he's already eating it (the bowl has {bowl:.0f} g of the "
                       f"{food + water:g} g served), and adding water pulls the bowl in")
        if why:
            log.info("meal %s: %d g of water short; not topping up: %s", when, owed, why)
            self.n.fyi(f"{when} meal came out {owed} g short on water",
                       f"Served {served}. Not adding it automatically because {why}. "
                       f"A water-only feed of {owed} g would make it up.")
            return
        await self.r.feed(0, owed)
        self.store.record_remediation(when, "water_topup", f"{owed} g after {served}")
        log.warning("meal %s: %s; added %d g of water", when, served, owed)
        self.n.fyi(f"Added {owed} g of water to the {when} meal",
                   f"It was served {served}, so its food didn't get all its water. "
                   f"A water-only feed of {owed} g is on its way (no soak, under a minute).")

    def _check_overdispense(self, ledger: dict, feed: dict) -> None:
        """Alert when a meal leaves more in the bowl than the leftover plus what the
        feeder says it served (topup.unexplained_extra). Seen 2026-10-11: ~12 g of dry
        food on top of a meal the feeder recorded as a normal 8 g + 56 g."""
        res = topup.unexplained_extra(ledger, feed)
        if res is None:
            return
        extra, before, prev_feed_at = res
        when = time.strftime("%H:%M", time.localtime(feed["feed_time"]))
        served = f"{feed.get('feed_weight', 0)} g food + {feed.get('water_weight', 0)} g water"
        log.info("meal %s: bowl %d g after serving; %.0f g already there + %s -> %+.0f g unexplained",
                 when, feed["left_weight"], before, served, extra)
        if extra < self.p.overdispense_alert_g:
            return
        if self._scale_at_prep is None or self._scale_at_prep > prev_feed_at + topup.HANDLED_GRACE_S:
            # the bowl was taken off or put back before this meal (or we weren't watching),
            # so "already there" can't be trusted — see topup.handled_since_meal
            log.info("meal %s: not alerting on the extra %.0f g; the bowl was handled before it", when, extra)
            return
        self.n.action_needed(
            f"{when} meal: about {extra:.0f} g too much in the bowl",
            f"The bowl reads {feed['left_weight']} g after serving. It should be about "
            f"{feed['left_weight'] - extra:.0f} g: {before:.0f} g already there plus {served}, which is "
            f"what the feeder recorded. When this happened before, the extra was dry food on top "
            f"of the meal. Check the bowl.")

    async def _check_missed_meal(self, st: RikoStatus) -> None:
        """Alert, once, when a meal is overdue with no record of it.

        A meal that fails normally leaves a failed ledger entry or a suspended state,
        and other checks own those. This is for the meal that never started at all:
        a slow clock (the feeder may still serve it late), or the feeder asleep on
        battery. A meal skipped for today in the app is expected to have no record.

        It only alerts. It used to sync the clock here, and on 2026-10-12 that sync,
        6 minutes after the 03:55 slot, jumped the feeder's clock past the meal and
        made it "Expired". _keep_clock now corrects the clock ahead of time.
        """
        if self.neakasa is None:
            return                              # needs the ledger to know a meal has no record
        sched = Schedule.from_status(st)
        if sched is None:
            return
        now_sec, grace = _tod(), self.p.missed_feed_grace_min * 60
        # earlier today only: just after midnight the skip flags have reset, so a meal
        # skipped late yesterday would look missed
        overdue = next((sl for _, sl in sched.active_today()
                        if grace < now_sec - sl.seconds_from_midnight < grace + 3600), None)
        if overdue is None:
            return
        try:
            ledger = await self._get_ledger()
        except Exception as exc:
            log.warning("missed-meal check: ledger fetch failed: %r", exc)
            return
        due_at = time.time() - (now_sec - overdue.seconds_from_midnight)
        near = [f for f in ledger.get("feed_list", []) if abs(f.get("feed_time", 0) - due_at) < grace + 300]
        # Only the meal's own (auto) record counts, failed or not; other checks own failures.
        # A manual feed near the slot is not the meal (BUGS.md #14: the 11-09 15:55 miss went
        # unalerted behind a 16:03 manual feed); it only softens the alert to a note.
        if any(f.get("way") == "auto" for f in near):
            return
        # A meal we saw preparing or serving (or sent on battery) ran even if its record
        # isn't in yet: on battery the feeder may upload it only at its next wake.
        if self._meal_seen_at(due_at, None) or \
                f"{time.strftime('%Y-%m-%d', time.localtime(due_at))} {overdue.hhmm}" in self._battery_seen():
            return
        notified_key = f"meal_overdue_notified_{_today()}"
        if self.store.get_setting(notified_key) == overdue.hhmm:
            return
        self.store.put_setting(notified_key, overdue.hhmm)
        fed = [f for f in near if f.get("way") != "auto" and (f.get("feed_weight") or 0) > 0]
        if fed:
            f = fed[0]
            when = time.strftime("%H:%M", time.localtime(f["feed_time"]))
            self.n.fyi(f"{overdue.hhmm} meal didn't run; a manual feed covered it",
                       f"The feeder never ran its {overdue.hhmm} meal, but a manual feed at {when} "
                       f"served {f.get('feed_weight')} g food + {f.get('water_weight')} g water. "
                       f"Nothing to do unless that feed wasn't meant as this meal.")
            log.info("missed-meal check: %s never ran; manual feed at %s covered it", overdue.hhmm, when)
            return
        if _on_battery(st):
            self.n.action_needed(
                f"{overdue.hhmm} meal hasn't run — feeder on battery",
                f"The feeder is on battery and skipped the {overdue.hhmm} meal (it has skipped the "
                f"first meal on battery every time). It is asleep and can't be reached. Press its "
                f"feed button ONCE to wake it: the monitor sends the meal within a few seconds "
                f"(a press doesn't feed by itself). Only until the next meal starts preparing; "
                f"after that it is skipped rather than doubled up. Or plug it back in.")
            return
        self.n.action_needed(
            f"{overdue.hhmm} meal hasn't run",
            f"The {overdue.hhmm} meal is more than {self.p.missed_feed_grace_min:.0f} minutes overdue "
            f"with no record of it. If the feeder's clock is behind it may still serve late by "
            f"itself; if the app shows it as Expired, feed manually.")
