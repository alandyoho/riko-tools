"""monitor_topup.py — Before each meal: shrink it by what is still in the bowl (topup.py does the
arithmetic), and the stale-food alert.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import json
import logging
import time

from riko import FeederState, RikoStatus, Schedule
import topup
from monitor_base import _today, _tod

log = logging.getLogger("riko.monitor")


class TopupChecks:
    # ---- top-up: shrink the next meal by what is still in the bowl ---------------
    def _topup_pending(self) -> dict | None:
        raw = self.store.get_setting("topup_pending")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def _topup_set_pending(self, pending: dict | None) -> None:
        self.store.put_setting("topup_pending", json.dumps(pending) if pending else "")

    async def _check_topup(self, st: RikoStatus) -> None:
        """Before each meal, serve only what the bowl is missing (see topup.py).

        About 15 minutes before a slot — the feeder starts preparing 10 minutes
        before — weigh the bowl with the live scale and rewrite that slot's food and
        water to the difference, or mark it skipped for today if the bowl already holds
        nearly a meal. Until the feeder starts preparing, keep weighing: if the cat eats
        in the meantime, change or undo the decision. Once the meal has been served (or
        30 minutes after the slot) the original amounts go back. The originals are saved
        before anything is written, so a restart mid-way still restores them.

        This used to read the bowl from the intake ledger, which logs eating in
        10-minute windows. On 2026-10-17 the cat ate between 07:35 and 07:45, but at
        07:39 the ledger still said 30 g and the 07:55 meal was skipped: he went two
        hours with nothing. The live scale sees eating as it happens.
        """
        if self.p.topup_mode == "off":
            return
        sched = Schedule.from_status(st)
        if sched is None:
            return
        pending = self._topup_pending()
        try:
            if pending:
                await self._topup_follow_up(st, sched, pending)
            else:
                await self._topup_decide(st, sched)
        except Exception as exc:
            log.warning("top-up check failed: %r", exc)

    @staticmethod
    def _topup_summary(grams: float, food: float, water: float, decision: "topup.Plan") -> str:
        return (f"{grams:.0f} g in the bowl, meal is {food:g}+{water:g} g -> " +
                (f"serve {decision.food_g}+{decision.water_g} g" if decision.action == "topup"
                 else decision.action))

    def _topup_notify(self, label: str, grams: float, food: float, water: float, decision: "topup.Plan") -> None:
        if decision.action == "skip":
            self.n.fyi(f"{label} meal skipped — bowl still full",
                       f"{grams:.0f} g is still in the bowl, nearly a full {food + water:g} g meal, "
                       f"so the {label} meal is skipped for today.")
        else:
            self.n.fyi(f"{label} meal topped up",
                       f"{grams:.0f} g is still in the bowl, so the {label} meal will be "
                       f"{decision.food_g} g food + {decision.water_g} g water instead of "
                       f"{food:g} + {water:g}. The schedule goes back to normal after it is served.")

    async def _topup_decide(self, st: RikoStatus, sched: Schedule) -> None:
        now_sec = _tod()
        lo, hi = (m * 60 for m in self.p.topup_lead_min)
        due = [(i, sl) for i, sl in sched.active_today()
               if lo <= (sl.seconds_from_midnight - now_sec) % 86400 <= hi]
        if not due:
            return
        i, slot = due[0]
        slot_sec, label = slot.seconds_from_midnight, slot.hhmm
        slot_epoch = int(time.time()) + (slot_sec - now_sec) % 86400
        if self.store.get_setting("topup_last_eval") == f"{_today()} {label}":
            return                                    # already decided for this slot
        if st.state != FeederState.IDLE:
            return                                    # asleep on battery, suspended, mid-meal
        grams = await self._bowl_now()
        self.store.put_setting("topup_last_eval", f"{_today()} {label}")
        if grams is None:
            msg = "no live reading (bowl off the tray, or the scale didn't answer); leaving the meal alone"
            self.store.record_remediation(label, "topup_observe", msg)
            log.info("top-up %s: %s", label, msg)
            return
        await self._stale_food_check(grams)
        food, water = sched.amounts(i)
        decision = topup.plan_topup(food, water, grams)
        summary = self._topup_summary(grams, food, water, decision)
        observe = self.p.topup_mode != "on" or self.dry_run or self.p.killswitch.exists()
        self.store.record_remediation(label, "topup_observe" if observe else "topup_decision", summary)
        if decision.action == "full":
            log.info("top-up %s: %s", label, summary)
            return
        if observe:
            log.info("top-up %s (observe only): %s", label, summary)
            return
        changed = (sched.with_skipped(i) if decision.action == "skip"
                   else sched.with_amounts(i, decision.food_g, decision.water_g))
        pending = {"slot_sec": slot_sec, "slot_epoch": slot_epoch, "label": label,
                   "action": decision.action, "orig": [food, water],
                   "new": [decision.food_g, decision.water_g], "leftover": grams,
                   "saw_cycle": False}
        self._topup_set_pending(pending)              # saved first: a crash after the write still restores
        try:
            await self._write_schedule(changed)
        except Exception:
            self._topup_set_pending(None)
            raise
        log.warning("top-up %s: %s", label, summary)
        self._topup_notify(label, grams, food, water, decision)

    async def _topup_revise(self, sched: Schedule, pending: dict, grams: float) -> None:
        """Before prep starts: the cat may have eaten since the decision. Undo it if the
        bowl is now empty enough for a full meal; change it if it is now a different
        top-up. A change needs the bowl to have moved by a few grams, so scale noise
        can't flip a decision back and forth."""
        orig = pending["orig"]
        want = topup.plan_topup(*orig, grams)
        if want.action == "full":
            await self._topup_restore(sched, pending, f"the bowl now has {grams:.0f} g")
            return
        same = want.action == pending["action"] and (want.action == "skip" or [want.food_g, want.water_g] == pending["new"])
        if same or abs(grams - pending["leftover"]) < 4:
            return
        i = sched.index_of(pending["slot_sec"])
        if i is None:
            return
        changed = sched.with_amounts(i, *orig).with_skipped(i, False)
        changed = (changed.with_skipped(i) if want.action == "skip"
                   else changed.with_amounts(i, want.food_g, want.water_g))
        before = self._topup_summary(pending["leftover"], *orig, topup.Plan(pending["action"], *pending["new"]))
        pending.update(action=want.action, new=[want.food_g, want.water_g], leftover=grams)
        self._topup_set_pending(pending)
        await self._write_schedule(changed)
        label = pending["label"]
        log.warning("top-up %s: changed (%s) to (%s)", label, before, self._topup_summary(grams, *orig, want))
        self.store.record_remediation(label, "topup_decision", "revised: " + self._topup_summary(grams, *orig, want))
        self._topup_notify(label, grams, *orig, want)

    async def _topup_follow_up(self, st: RikoStatus, sched: Schedule, pending: dict) -> None:
        now = time.time()
        slot, label = pending["slot_epoch"], pending["label"]
        if st.state in (FeederState.PREPARING, FeederState.SERVING):
            if not pending["saw_cycle"]:
                pending["saw_cycle"] = True
                self._topup_set_pending(pending)
            return                                    # never touch the schedule mid-meal
        if now < slot - self.p.topup_prep_lead_min * 60:
            grams = await self._bowl_now()
            if grams is None:                         # bowl off (likely swapped) or no reading: serve the meal
                await self._topup_restore(sched, pending, "no scale reading (bowl off the tray?)")
                return
            await self._topup_revise(sched, pending, grams)
            return
        served = pending["saw_cycle"] and now >= slot + 60
        if pending["action"] == "skip":
            served = now >= slot + 120                # nothing is served; the flag clears itself at midnight
        if not served and now < slot + self.p.topup_backstop_min * 60:
            return
        if st.state != FeederState.IDLE and now < slot + 2 * 3600:
            return                                    # suspended or faulted: wait for it to settle
        await self._topup_restore(sched, pending, "meal served" if pending["saw_cycle"] else "slot has passed")
        if pending["action"] == "skip":
            grams = await self._bowl_now()
            if grams is not None and grams <= topup.EMPTY_G:
                self.n.action_needed(
                    f"{label} meal was skipped, but the bowl is empty now",
                    f"The bowl held {pending['leftover']:.0f} g when the {label} meal was skipped and "
                    f"has {grams:.0f} g now. Consider a manual feed.")

    async def _topup_restore(self, sched: Schedule, pending: dict, why: str) -> None:
        label = pending["label"]
        i = sched.index_of(pending["slot_sec"])       # None: the slot was moved or deleted in the app
        result = "nothing to restore"
        try:
            if i is not None and pending["action"] == "topup":
                if sched.amounts(i) == pending["new"]:
                    await self._write_schedule(sched.with_amounts(i, *pending["orig"]))
                    result = "restored"
                else:
                    result = "left alone (edited in the app since)"
            elif i is not None and time.time() < pending["slot_epoch"]:
                if not sched.slots[i].day_enabled:    # un-skip: only before the slot, never after
                    await self._write_schedule(sched.with_skipped(i, False))
                    result = "un-skipped"
        except Exception as exc:
            log.warning("top-up %s: restore failed (%r); will retry", label, exc)
            if time.time() > pending["slot_epoch"] + 3 * 3600 and not pending.get("alerted"):
                pending["alerted"] = True
                self._topup_set_pending(pending)
                self.n.action_needed(
                    f"Couldn't restore the {label} meal",
                    f"It was changed to {pending['new'][0]}+{pending['new'][1]} g for a top-up and "
                    f"should be {pending['orig'][0]:g}+{pending['orig'][1]:g} g. Fix it in the app.")
            return
        self._topup_set_pending(None)
        self.store.record_remediation(label, "topup", "ok")
        log.info("top-up %s: %s — %s", label, result, why)

    async def _stale_food_check(self, grams: float) -> None:
        """Alert when food has sat in the bowl for stale_food_hours. "When was the bowl
        last empty" comes from the ledger; today's weight from the live scale."""
        if grams <= topup.EMPTY_G:
            return
        try:
            bowl = topup.bowl_now(await self._get_ledger())
        except Exception as exc:
            log.info("stale-food check: no ledger: %r", exc)
            return
        if bowl is None:
            return
        since = bowl.emptied_at
        hours = None if since is None else (time.time() - since) / 3600
        if hours is not None and hours < self.p.stale_food_hours:
            return
        key = str(since) if since is not None else _today()
        if self.store.get_setting("topup_stale_alerted") == key:
            return
        self.store.put_setting("topup_stale_alerted", key)
        age = "more than 2 days" if hours is None else f"{hours:.0f} hours"
        self.n.action_needed(
            "Food has been sitting in the bowl",
            f"The bowl has not been empty for {age} and holds {grams:.0f} g. "
            f"The feeder can't clear it — dump and rinse the bowl.")
