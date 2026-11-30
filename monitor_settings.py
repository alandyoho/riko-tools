"""monitor_settings.py — Alert when a feeder setting changes; keep the bowl tare right.

A mixin of monitor.Monitor: the methods use its state (self.r, self.store, self.p, ...)."""
from __future__ import annotations

import logging
import time

from riko import RikoStatus
from monitor_base import _fmt, _same_setting

log = logging.getLogger("riko.monitor")


class SettingChecks:
    async def _check_config_drift(self, st: RikoStatus, bowl_grams_target: int) -> None:
        """Notify when a device setting changes; auto-correct the bowl tare specifically.

        Added after the bowl tare silently reverted from 68 g back to the factory 65 g
        on 2026-09-09, coinciding with a Neakasa app update — and nothing told us. The
        correction had been in place for two days. An owner who fixes a setting should
        find out when something puts it back.

        Every OTHER watched setting stays notify-only by design — auto-reverting a
        schedule or freshness change would mean guessing which side "wins" without
        knowing why it changed. The bowl tare is the one exception: its correct value
        is known, stable, and configured (bowl_grams_target), the write is cheap and
        low-risk, and unlike a genuine user-made schedule edit, a self-inflicted revert
        is worth correcting automatically rather than waiting on a human to notice a
        push notification and go run a script. Rate-limited on top of the normal
        remediation policy — reverts are corrected every time, no daily cap.
        something is actively fighting us and we stop auto-fixing and escalate instead.

        Changes you make yourself will also notify (for every setting including bowl
        tare). That's intentional: a confirmation that an edit landed is useful, and it
        means an unexpected change stands out against a familiar pattern.
        """
        watched = {
            "bowl tare": _fmt(st.bowl_tare_g),
            "schedule": _fmt([(s.hhmm, s.food_g, s.water_g, s.enabled) for s in st.schedule]),
            "default feed": _fmt(st._p("defFdCfg", {})),
            "freshness": _fmt(st._p("freshMgrCfg", {})),
            "child lock": _fmt(st._p("childLockOnOff")),
            "food sound": _fmt(st._p("feedAudCfg", {})),
        }
        bowl_drifted = False
        for key, new in watched.items():
            old = self.store.get_setting(key)
            if old is None:
                self.store.put_setting(key, new)   # first run: establish the baseline
                continue
            if _same_setting(old, new):
                continue
            self.store.put_setting(key, new)
            self.store.record_setting_change(key, old, new)
            log.warning("setting changed: %s: %s -> %s", key, old, new)
            if key == "bowl tare":
                bowl_drifted = True
                continue  # handled below, with its own message (auto-fix attempt)
            self.n.action_needed(
                f"Setting changed: {key}",
                f"{key} went from {old} to {new}.\n\n"
                f"If that wasn't you, something else changed it — the app has been seen "
                f"reverting the bowl tare to the factory value after an update.")

        # Fire on the LIVE value being wrong, not just on a detected transition.
        # bowl_drifted (set above) only catches the moment it CHANGES from the last
        # baseline we stored — if the wrong value persists across polls (e.g. after
        # a restart re-baselines while already drifted, or after we declined to fix
        # due to the daily cap), old==new on every subsequent poll and bowl_drifted
        # never gets set again, so the sustained-wrong-value case was silently never
        # retried. Checking the live reading against the target directly, every
        # pass, closes that gap — this is what was actually broken today, not a
        # hang or stale read as it first appeared.
        if int(st.bowl_tare_g) != bowl_grams_target:
            await self._fix_bowl_tare_drift(bowl_grams_target)

    async def _fix_bowl_tare_drift(self, target_g: int) -> None:
        """Auto-correct the bowl tare, or explain once why we're not.

        Called on every pass where the live tare != target (see _check_config_drift).
        That's deliberate — it's what fixes the "stuck at the wrong value across many
        polls" case. But it means this function can be entered every ~30s for as long
        as the value stays wrong, so BOTH the "hit the daily cap" and the "policy says
        no" outcomes need their own re-notify guard, or they'd spam identically to how
        the cap message did before this fix (one real change, then the same escalation
        text every single poll thereafter — that's the bug this fixes).

        Guard: notify once per (reason, day), not once per poll. Re-notifies only if
        the reason changes (e.g. cap -> policy-denied) or a new day starts.
        """
        today = time.strftime("%Y-%m-%d")
        count_key = f"bowl_tare_fixes_{today}"
        done_today = int(self.store.get_setting(count_key) or 0)
        notified_key = f"bowl_tare_notified_{today}"
        already_notified = self.store.get_setting(notified_key)

        allowed, why = self._remediation_allowed(0.0, 0.0)
        if not allowed:
            if already_notified != f"policy:{why}":
                self.n.action_needed(
                    "Bowl tare reverted — not auto-fixing",
                    f"Held off ({why}). Run fix_bowl_weight.sh yourself if you want it "
                    f"corrected now. (Won't repeat this notice while it stays held off "
                    f"for the same reason.)"
                )
                self.store.put_setting(notified_key, f"policy:{why}")
            return

        # about to actually fix it -- clear the notify-guard so a FUTURE cap/policy
        # hit (after this fix, if it reverts yet again) notifies fresh rather than
        # being suppressed by a stale guard from earlier today.
        self.store.put_setting(notified_key, "")

        try:
            # NOTE: deliberately r.set_bowl_weight_property(), NOT r.tare(). tare()
            # calls resetScaleZero, which re-zeros the platform and — confirmed by
            # testing — knocks the device into believing the bowl was removed
            # (bowl_in=False, scale=0, food_in_bowl=None) with NO self-recovery; it
            # needs a physical lift-and-reseat to start reporting again, same as the
            # manual fixer script requires. set_bowl_weight_property() writes
            # bowlGram directly alongside the current bBowlIn/curWeight, matching
            # what the app itself appears to do on its own reverts — bowl stays
            # detected, no disturbance needed. Confirmed via direct A/B test.
            await self.r.set_bowl_weight_property(target_g)
            self.store.put_setting(count_key, str(done_today + 1))
            self.store.record_remediation("n/a", "bowl_tare_fix", "ok")
            self.n.fyi(
                "Bowl tare auto-corrected",
                f"It had reverted; set it back to {target_g} g automatically "
                f"(fix #{done_today + 1} today)."
            )
        except Exception as exc:
            self.store.record_remediation("n/a", "bowl_tare_fix", "failed")
            self.n.action_needed(
                "Bowl tare auto-fix failed",
                f"Tried to correct it back to {target_g} g and it didn't take: {exc}. "
                f"Run fix_bowl_weight.sh yourself."
            )
