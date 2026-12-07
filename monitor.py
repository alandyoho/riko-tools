#!/usr/bin/env python3
"""
monitor.py — watch the Riko, catch problems, fix the safe ones, and notify.

Built entirely on the Aliyun channel (riko.py), which is self-sufficient. It does
NOT depend on the Neakasa app backend, so it can't see the cat's actual intake
(that lives behind the encrypted ledger); it tracks PLANNED grams instead and is
honest about the difference.

WHAT IT DOES
  * Follows the live event stream and logs a structured feed ledger to SQLite.
  * Detects: missed feeds, pump stalls (code 70), other ModuleErr codes, clock
    drift, config drift, device offline, low food/water.
  * Remediates the safe cases only, under hard caps:
      - pump stall  -> unclog (prime + resume), max 1/slot, max N/day
      - clock drift -> re-apply the configured tz offset
    Everything else is notify-only.
  * Sends push notifications (ntfy), separating "I fixed it" from "you must act".

SAFETY (learned the hard way)
  * A hard daily gram ceiling. Remediation that would feed past it is refused and
    escalated to a human instead.
  * Never remediates from an unknown/!idle state.
  * One retry per slot, a daily remediation cap, and a kill-switch file.
  * Grinder faults (10/11/13) are NEVER auto-retried — a jam could worsen.
  * Shares the cached session with the CLI so it doesn't fight manual runs.

USAGE
  python3 monitor.py --once      # single pass (for cron/testing)
  python3 monitor.py             # run forever (systemd)
  python3 monitor.py --dry-run   # detect + notify, but never remediate

Kill switch: create the file named by [monitor].killswitch (default
riko_state/DISABLE_REMEDIATION) and all remediation stops; detection continues.

LAYOUT
  monitor.py          the Monitor class: the check loop, the Pi's power, offline
                      handling, shared helpers (bowl weight, schedule write), main()
  monitor_base.py     Store (monitor.db), Policy (every threshold and switch),
                      error-code tables, time/schedule helpers
  Each group of checks is a mixin class Monitor inherits; the methods share its
  state through self:
  monitor_meals.py    failed and missed meals, duplicates, water top-up, over-dispense
  monitor_faults.py   state changes during a meal: jams, bowl missing, paused
  monitor_topup.py    shrink a meal by the leftover; stale-food alert
  monitor_nudge.py    double ping when a meal sits untouched
  monitor_clock.py    keep the feeder's clock right
  monitor_battery.py  the feeder on battery: alerts, fast poll, rescue, SwitchBot
  monitor_settings.py setting-change alerts, bowl tare
"""


from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from pathlib import Path

from config import ConfigError, load as load_config
from notify import Notifier, NotifyConfig
from riko import FeederState, FoodLevel, Riko, RikoStatus, Schedule, WaterLevel
from neakasa import Feeder as NeakasaFeeder
import power
import switchbot_press
from monitor_topup import TopupChecks
from monitor_faults import FaultChecks
from monitor_settings import SettingChecks
from monitor_meals import MealChecks
from monitor_nudge import NudgeChecks
from monitor_deterrent import DeterrentChecks
from monitor_clock import ClockChecks
from monitor_battery import BatteryChecks
from monitor_base import FAILOVER_INTERVAL_S, Policy, Store, _fmt, _tod
# tests reach these through monitor (M._on_battery, M._same_setting, ...)
from monitor_base import _near_a_feed_slot, _on_battery, _same_setting  # noqa: F401

log = logging.getLogger("riko.monitor")


# --------------------------------------------------------------------------- monitor
class Monitor(TopupChecks, FaultChecks, SettingChecks, MealChecks, NudgeChecks, DeterrentChecks,
              ClockChecks, BatteryChecks):
    def __init__(self, riko: Riko, store: Store, notifier: Notifier,
                 policy: Policy, tz_offset: int, dry_run: bool,
                 neakasa: NeakasaFeeder | None = None,
                 feeder_owner_id: int | None = None,
                 device_name: str | None = None,
                 bowl_grams_target: int = 68,
                 status_path: Path | None = None) -> None:
        self.r = riko
        self.status_path = status_path        # optional: snapshot for oled_status.py
        self.store = store
        self.n = notifier
        self.p = policy
        self.tz_offset = tz_offset
        self.dry_run = dry_run
        self.neakasa = neakasa                # optional: enables check_ledger_failures
        self.feeder_owner_id = feeder_owner_id
        self.device_name = device_name
        self.bowl_grams_target = bowl_grams_target
        self._last_state: FeederState | None = None
        self._offline_since: float | None = None
        self._status_failures = 0    # consecutive failed status() calls
        self._on_battery_since: float | None = None
        self._power_alerted = False  # "power is out" has gone out for this outage
        self._battery_low_alerted = False
        self._scale_at_prep: float | None = None   # the scale's last report time, as of the latest prep
        self._clock_next_check = 0.0
        self._clock_syncs = 0              # syncs sent since the clock was last seen in step
        self._clock_stuck_alerted = False
        self._clock_held_for: str | None = None
        self._jam: dict | None = None      # the grinder fault in progress, if any
        self._sleep = asyncio.sleep        # replaced in tests
        self._served_at: float | None = None   # when the feeder last went to SERVING
        self._battery_st: RikoStatus | None = None   # last status, for the fast battery poll
        self._battery_owed_hint = False    # a battery meal is owed: keep polling fast
        self._paused_since: float | None = None   # a meal paused on purpose, since when
        self._paused_reminded = False
        self._battery_clock_wake: float | None = None   # the wake whose clock we last checked
        self._press = switchbot_press.press   # replaced in tests
        self._in_pass = False              # inside check(): the ledger is fetched at most once
        self._pass_ledger: dict | None = None
        self._pass_ledger_failed = False
        self._warned_food = False
        self._warned_water = False
        self._bowl_back_count = 0    # consecutive polls with bowl detected, while suspended-for-bowl

    # ---- helpers
    def _remediation_allowed(self, need_grams: float, planned_today: float) -> tuple[bool, str]:
        if self.dry_run:
            return False, "dry-run"
        if self.p.killswitch.exists():
            return False, "kill switch set"
        if planned_today + need_grams > self.p.daily_gram_ceiling:
            return False, f"would exceed daily gram ceiling ({self.p.daily_gram_ceiling}g)"
        return True, ""

    # ---- the pass
    def _check_power(self) -> None:
        """Alert when the Pi itself is on its backup battery, when that battery gets
        low, and when wall power is back. Runs before anything that needs the network:
        in a power cut the router is usually down too, so a failed send is retried on
        every pass until it gets out (over cellular once wifi_failover.py has taken over)."""
        ups = power.read_ups()
        if ups is None:
            return                              # no UPS fitted
        now = time.time()
        if not ups.on_battery:
            if self._power_alerted:
                mins = (now - self._on_battery_since) / 60 if self._on_battery_since else 0
                if not self.n.fyi("Power is back — Pi on wall power again",
                                  f"The Pi ran on its battery for about {mins:.0f} min. The battery "
                                  f"is at {ups.volts:.2f} V (~{ups.percent}%) and recharging."):
                    return                      # couldn't send; say so next pass
            self._on_battery_since, self._power_alerted, self._battery_low_alerted = None, False, False
            return
        self._on_battery_since = self._on_battery_since or now
        if not self._power_alerted and now - self._on_battery_since >= self.p.power_alert_after_s:
            left = f" Roughly {ups.minutes_left} min of battery at the present draw." if ups.minutes_left else ""
            self._power_alerted = self.n.action_needed(
                "Power is out — Pi running on battery",
                f"The Pi lost wall power and is on its backup battery ({ups.volts:.2f} V, "
                f"~{ups.percent}%).{left} The feeder has its own battery, but it sleeps on "
                f"battery and may miss scheduled meals.")
        if self._power_alerted and not self._battery_low_alerted and ups.volts <= self.p.battery_low_v:
            self._battery_low_alerted = self.n.action_needed(
                "Pi battery low",
                f"The backup battery is down to {ups.volts:.2f} V (~{ups.percent}%). The Pi will "
                f"stop monitoring and protect its disk soon; it restarts when power returns.")

    async def check(self) -> None:
        self._in_pass, self._pass_ledger, self._pass_ledger_failed = True, None, False
        try:
            await self._run_checks()
        finally:
            self._in_pass = False

    async def _get_ledger(self) -> dict:
        """The intake ledger for the last two days. Within one check() pass it is fetched
        once and shared by every check that needs it; a failure is remembered for the
        rest of the pass too. Raises if it can't be read."""
        if self._in_pass and self._pass_ledger is not None:
            return self._pass_ledger
        if self._in_pass and self._pass_ledger_failed:
            raise RuntimeError("the ledger could not be read this pass")
        try:
            device = self.device_name or await self.neakasa.find_device()
            try:
                ledger = await self.neakasa.ledger(device, days=2, owner_user_id=self.feeder_owner_id)
            except RuntimeError as exc:
                # 1007 TokenInvalid = the shared session's REST token is stale
                # (e.g. resumed from an old session file): fresh login, one retry
                if "code=1007" not in str(exc):
                    raise
                log.info("ledger token rejected (1007); re-logging in")
                await self.r.relogin()
                ledger = await self.neakasa.ledger(device, days=2, owner_user_id=self.feeder_owner_id)
        except Exception:
            self._pass_ledger_failed = True
            raise
        if self._in_pass:
            self._pass_ledger = ledger
        return ledger

    async def _run_checks(self) -> None:
        try:
            self._check_power()
        except Exception as exc:
            log.warning("power check failed: %r", exc)
        try:
            st = await self.r.status()
        except Exception as exc:
            self._write_status_snapshot(error=repr(exc))
            await self._handle_unreachable(exc)
            return
        self._write_status_snapshot(raw=st.raw)
        self._offline_since = None
        self._status_failures = 0
        if st.state == FeederState.PREPARING:
            self._scale_at_prep = st.reported_at("bowlStatus") or 0.0

        self._check_levels(st)
        await self._check_state(st)
        self._battery_st = st
        try:
            self._check_feeder_power(st)
            await self._battery_rescue(st)
            await self._battery_press(st)
        except Exception as exc:
            log.warning("feeder battery check failed: %r", exc)
        await self._check_clock(st)
        try:
            await self._keep_clock(st)
        except Exception as exc:
            log.warning("clock upkeep failed: %r", exc)
        await self._check_missed_meal(st)
        await self._check_config_drift(st, self.bowl_grams_target)
        if self.neakasa is not None:
            await self.check_ledger_failures(st)
            await self._check_topup(st)
        try:
            await self._check_nudge(st)
        except Exception as exc:
            log.warning("nudge check failed: %r", exc)

    async def _write_schedule(self, sched: Schedule) -> None:
        """Write the schedule and move the config-drift baseline with it, so our own
        change doesn't raise a "Setting changed: schedule" alert."""
        await self.r.set_schedule_raw(sched.raw)
        self.store.put_setting("schedule", _fmt([(s.hhmm, s.food_g, s.water_g, s.enabled) for s in sched.slots]))

    async def _bowl_now(self) -> float | None:
        """Grams of food in the bowl right now, from the live scale. None if the bowl is
        off the tray or the scale didn't answer — then the meal is left alone."""
        try:
            gram, bowl = await self.r.live_scale()
        except Exception as exc:
            log.info("top-up: couldn't read the scale: %r", exc)
            return None
        if gram < bowl / 2:
            return None                               # the bowl is off the tray
        return max(0.0, gram - bowl)

    def _write_status_snapshot(self, raw: dict | None = None, error: str | None = None) -> None:
        """Publish the latest status for oled_status.py, so the display doesn't
        need its own login (a second login on the account knocks ours out)."""
        if self.status_path is None:
            return
        snap = {"ts": time.time(), "raw": raw, "error": error}
        tmp = self.status_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(snap))
            tmp.replace(self.status_path)
        except OSError as exc:
            log.warning("status snapshot write failed: %r", exc)

    async def _handle_unreachable(self, exc: Exception) -> None:
        now = time.time()
        self._status_failures += 1
        # %r, not %s: some SDK errors have an empty message (e.g. a timeout)
        log.warning("status failed (%d in a row): %r", self._status_failures, exc)
        # Riko._with_relogin only recovers from errors it recognizes. If failures
        # keep coming, assume the session is broken and force a fresh login: on the
        # 2nd failure in a row, then every 10th (~5 min at the default interval).
        n = self._status_failures
        if n == 2 or (n > 2 and n % 10 == 0):
            try:
                await self.r.relogin()
                log.info("forced re-login after %d status failures", n)
            except Exception as relogin_exc:
                log.warning("forced re-login failed: %r", relogin_exc)
        if self._offline_since is None:
            self._offline_since = now
            return
        down_min = (now - self._offline_since) / 60
        if down_min >= self.p.offline_after_min:
            self.n.action_needed(
                "Feeder unreachable",
                f"No response for {down_min:.0f} min. Check power, wifi, and the "
                f"Neakasa cloud. Scheduled feeds may run on the device regardless.")
            self._offline_since = now  # re-arm so it re-alerts each interval, not spam

    def _check_levels(self, st: RikoStatus) -> None:
        if st.food_level == FoodLevel.EMPTY or st.food_level == FoodLevel.INSUFFICIENT:
            if not self._warned_food:
                self.n.action_needed("Food low", f"Food sensor reads {st.food_level.name}. Refill the hopper.")
                self._warned_food = True
        else:
            self._warned_food = False
        if st.water_level in (WaterLevel.EMPTY, WaterLevel.INSUFFICIENT):
            if not self._warned_water:
                self.n.action_needed("Water low", f"Water sensor reads {st.water_level.name}. Refill the tank.")
                self._warned_water = True
        else:
            self._warned_water = False

    def _slot_occurrences(self, st: RikoStatus) -> list[tuple[float, FeedSlot, str]]:
        """Each active slot's most recent-or-next occurrence as (due unix time, slot,
        key), for today and yesterday's late slots."""
        sched = Schedule.from_status(st)
        if sched is None:
            return []
        now = time.time()
        midnight = now - _tod(now)
        out = []
        for _, sl in sched.active_today():
            for day in (0, -86400):
                due = midnight + day + sl.seconds_from_midnight
                out.append((due, sl, f"{time.strftime('%Y-%m-%d', time.localtime(due))} {sl.hhmm}"))
        return out

    def _meal_seen_at(self, due: float, ledger: dict | None) -> bool:
        """Did this meal run? A ledger record near it (stamped by the feeder's own clock,
        which drifts a few minutes on battery) or a serve we saw ourselves."""
        win = 20 * 60
        if self._served_at is not None and abs(self._served_at - due) < win:
            return True
        return any(abs(f.get("feed_time", 0) - due) < win and (f.get("feed_weight") or 0) > 0
                   for f in (ledger or {}).get("feed_list", []))

    async def _meal_ran(self, hhmm: str) -> bool:
        """For the clock hold: has the most recent `hhmm` meal run? If the ledger can't
        be read, assume it did (holding is the cautious choice)."""
        if self.neakasa is None:
            return True
        try:
            ledger = await self._get_ledger()
        except Exception:
            return True
        h, m = (int(x) for x in hhmm.split(":"))
        now = time.time()
        due = now - _tod(now) + h * 3600 + m * 60
        if due > now + 12 * 3600:
            due -= 86400
        return self._meal_seen_at(due, ledger)


def _sound_slot(raw: str) -> int | None:
    """RIKO_DETERRENT_SOUND: a feeder sound slot 0-3, or empty/off for no deterrent."""
    raw = raw.strip().lower()
    if raw in ("", "off", "none"):
        return None
    if raw.isdigit() and 0 <= int(raw) <= 3:
        return int(raw)
    log.warning("RIKO_DETERRENT_SOUND=%r isn't a sound slot 0-3; deterrent off", raw)
    return None


async def main() -> int:
    ap = argparse.ArgumentParser(description="Riko monitor")
    ap.add_argument("--once", action="store_true", help="one pass then exit")
    ap.add_argument("--dry-run", action="store_true", help="detect + notify, never remediate")
    ap.add_argument("--interval", type=float, default=30.0, help="seconds between passes")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        cfg = load_config()
        cfg.require_credentials()
    except ConfigError as exc:
        print(f"config error: {exc}"); return 2

    notifier = Notifier(NotifyConfig.from_sources(cfg))
    store = Store(cfg.state_dir / "monitor.db")
    policy = Policy(killswitch=cfg.state_dir / "DISABLE_REMEDIATION",
                    topup_mode=os.environ.get("RIKO_TOPUP", "observe").lower(),
                    switchbot=os.environ.get("RIKO_SWITCHBOT", "off").lower() == "on",
                    nudge=os.environ.get("RIKO_NUDGE", "on").lower() != "off",
                    nudge_sound=os.environ.get("RIKO_NUDGE_SOUND", "on").lower() != "off",
                    deterrent_sound=_sound_slot(os.environ.get("RIKO_DETERRENT_SOUND", "")),
                    switchbot_mac=os.environ.get("RIKO_SWITCHBOT_MAC", ""))

    async with Riko.from_config(cfg) as r:
        neakasa_client = None
        if getattr(cfg, "feeder_owner_id", 0):
            # optional: only enabled when a feeder_owner_id is configured. Shares
            # Riko's client and session — a second login on the same account
            # invalidates the first, and the two clients kicked each other out
            # every poll near feed slots (2026-09-29).
            neakasa_client = NeakasaFeeder(client=r.client)
        mon = Monitor(r, store, notifier, policy, cfg.tz_offset, args.dry_run,
                      neakasa=neakasa_client,
                      feeder_owner_id=getattr(cfg, "feeder_owner_id", None) or None,
                      device_name=r.device.device_name,
                      bowl_grams_target=cfg.bowl_grams,
                      status_path=cfg.state_dir / "status.json")
        if args.dry_run:
            log.info("DRY RUN — detection and notification only, no remediation")
        if args.once:
            await mon.check()
            return 0
        log.info("monitor running, %.0fs interval; top-up %s; switchbot %s", args.interval,
                 policy.topup_mode if neakasa_client else "off (needs the ledger)",
                 "on" if policy.switchbot and policy.switchbot_mac else "off")
        failover_flag = cfg.state_dir / "FAILOVER"   # set by wifi_failover.py during a takeover
        next_full = 0.0
        while True:
            # every poll over cellular spends the SIM's small data allowance
            on_cellular = failover_flag.exists()
            if time.monotonic() >= next_full:
                try:
                    await mon.check()
                except Exception:
                    log.exception("check pass failed")
                next_full = time.monotonic() + (max(args.interval, FAILOVER_INTERVAL_S)
                                                if on_cellular else args.interval)
            # between full passes: a quick status poll while the feeder is on battery
            # near a meal, to catch the short moment it is awake
            fast = mon.fast_poll_s(on_cellular)
            if fast is None:
                await asyncio.sleep(max(0.0, next_full - time.monotonic()))
                continue
            await asyncio.sleep(min(fast, max(0.0, next_full - time.monotonic())))
            if time.monotonic() < next_full:
                try:
                    await mon.battery_tick()
                except Exception:
                    log.exception("battery tick failed")


if __name__ == "__main__":
    import sys
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
