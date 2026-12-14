"""Shared by the monitor modules: the database (Store), the rules (Policy), error-code
tables and small time/schedule helpers."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from riko import ERROR_CODES, RikoStatus, Schedule

log = logging.getLogger("riko.monitor")

# error codes we will NEVER auto-remediate — mechanical, a retry could make it worse
NEVER_RETRY = {10, 11, 13}          # grinder head missing / stalled / jammed
PUMP_STALL = 70                     # the one we do handle
BOWL_MISSING = 20                   # the other one we do handle: auto-resume once refilled
COVER_OFF = 12                      # hopper or its cover off: one alert per episode
COVER_OFF_GAP_S = 600               # not seen for this long (monitor down) -> a new episode
PAUSED = 5                          # a meal paused with feedCtrl PAUSE (app, or siri.sh pause)
PAUSED_REMIND_MIN = 15.0            # one urgent reminder if it is still paused this long
BOWL_MISSING_DEBOUNCE_POLLS = 1     # consecutive "bowl is in" reads required before resuming
FAILOVER_INTERVAL_S = 300           # poll this slowly while on cellular backup (wifi_failover.py)


# --------------------------------------------------------------------------- state
class Store:
    """SQLite ledger + counters. Durable across restarts."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("""CREATE TABLE IF NOT EXISTS feeds(
            ts INTEGER, state TEXT, param INTEGER, note TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS remediations(
            ts INTEGER, day TEXT, slot TEXT, kind TEXT, result TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS seen_errors(
            ts INTEGER, code INTEGER, module TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY, value TEXT, ts INTEGER)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS setting_changes(
            ts INTEGER, key TEXT, old TEXT, new TEXT)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS jams(
            start INTEGER, slot TEXT, code INTEGER, end INTEGER, outcome TEXT,
            bowl_start REAL, bowl_max REAL, bowl_end REAL, samples TEXT)""")
        self.db.commit()

    def log_feed(self, state: str, param: int, note: str = "") -> None:
        self.db.execute("INSERT INTO feeds VALUES (?,?,?,?)",
                        (int(time.time()), state, param, note))
        self.db.commit()

    def record_remediation(self, slot: str, kind: str, result: str) -> None:
        self.db.execute("INSERT INTO remediations VALUES (?,?,?,?,?)",
                        (int(time.time()), _today(), slot, kind, result))
        self.db.commit()

    def get_setting(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def put_setting(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO settings VALUES (?,?,?) ON CONFLICT(key) "
                        "DO UPDATE SET value=excluded.value, ts=excluded.ts",
                        (key, value, int(time.time())))
        self.db.commit()

    def record_setting_change(self, key: str, old: str, new: str) -> None:
        self.db.execute("INSERT INTO setting_changes VALUES (?,?,?,?)",
                        (int(time.time()), key, old, new))
        self.db.commit()

    def jam_start(self, slot: str, code: int, bowl: float | None) -> int:
        cur = self.db.execute("INSERT INTO jams (start, slot, code, bowl_start, bowl_max, samples) "
                              "VALUES (?,?,?,?,?,?)", (int(time.time()), slot, code, bowl, bowl, "[]"))
        self.db.commit()
        return cur.lastrowid

    def jam_update(self, row: int, samples: list, end: int | None = None, outcome: str | None = None) -> None:
        grams = [g for _, g in samples if g is not None]
        self.db.execute("UPDATE jams SET samples=?, bowl_max=?, bowl_end=?, end=?, outcome=? WHERE rowid=?",
                        (json.dumps(samples), max(grams) if grams else None, grams[-1] if grams else None,
                         end, outcome, row))
        self.db.commit()

    def remediations_today(self, kind: str | None = None) -> int:
        q = "SELECT COUNT(*) FROM remediations WHERE day=?"
        args: list[Any] = [_today()]
        if kind:
            q += " AND kind=?"; args.append(kind)
        return self.db.execute(q, args).fetchone()[0]

    def remediated_slot(self, slot: str, kind: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM remediations WHERE day=? AND slot=? AND kind=? AND result='ok' LIMIT 1",
            (_today(), slot, kind)).fetchone() is not None


def _today() -> str:
    return time.strftime("%Y-%m-%d")


# --------------------------------------------------------------------------- policy
@dataclass
class Policy:
    daily_gram_ceiling: float = 60.0        # never let the day's PLANNED food exceed this
    max_remediations_per_day: int = 8
    max_unclog_per_slot: int = 1
    auto_unjam: bool = False                # pause + resume on a jam: 0 for 10 on a food jam (11-05)
    water_topup: bool = True                # add the water a meal was served without
    water_topup_min_g: float = 7.0          # one dose; normal meals come in 0-1 g short
    water_topup_max_g: float = 60.0
    water_topup_window_min: float = 30.0    # only for a meal served this recently
    water_topup_eaten_g: float = 3.0        # bowl this far under what was served = he has started eating
    # nudge: a meal still untouched this long after serving gets the feeder's meal-call
    # sound (playAudio, 2026-12-07), or a double ping when it can't play (any settings
    # write pings; two writes 2 s apart = two pings, 2026-11-25)
    nudge: bool = True
    nudge_after_min: tuple[float, ...] = (10.0, 25.0)   # one nudge at each, while untouched
    nudge_outcome_min: float = 35.0         # last look: did he come after the nudges?
    nudge_sound: bool = True                # play the meal-call sound; False = always ping
    nudge_pings: int = 2
    nudge_gap_s: float = 2.0                # writes closer than ~1 s merge into one ping
    # deterrent: the sound slot (0-3) played when he gets in the way of a meal being made
    # (codes 15/63/72), once per meal; None = off. See monitor_deterrent.py
    deterrent_sound: int | None = None
    deterrent_switch_s: float = 3.0         # after selecting the deterrent slot, before playing
    deterrent_restore_s: float = 15.0       # after playing, before selecting the meal call again
    max_unjam_per_slot: int = 2             # tries per meal; after that, it's the owner's
    max_bowl_tare_fixes_per_day: int = 10  # beyond this, stop auto-fixing and escalate
    missed_feed_grace_min: float = 6.0      # minutes past the expected serve before "missed"
    offline_after_min: float = 15.0         # no device report for this long -> offline
    clock_check_every_s: float = 120.0      # how often to compare the feeder's clock with ours
    clock_tolerance_s: float = 10.0         # closer than this counts as in step
    clock_late_ok_s: float = 240.0          # a clock jump may land this far past a slot and still serve it
    # top-up (see topup.py): "on" rewrites the next meal, "observe" only logs what it
    # would do, "off" does nothing
    topup_mode: str = "observe"
    topup_lead_min: tuple[float, float] = (12.0, 16.0)   # decide this long before the slot
    topup_prep_lead_min: float = 10.5       # the feeder starts preparing 10 min before the slot
    topup_backstop_min: float = 30.0        # restore this long after the slot if no serving was seen
    stale_food_hours: float = 12.0          # alert when the bowl hasn't been emptied for this long
    # battery backup (power.py); power_guard.py takes over at its own critical voltage
    power_alert_after_s: float = 60.0       # on battery this long before "power is out"
    battery_low_v: float = 3.55             # "battery low" alert at or below this, on battery
    overdispense_alert_g: float = 8.0       # alert when a meal leaves this much more in the bowl than it should
    # the FEEDER on battery: it sleeps between meals and skips the first one (BUGS.md #1)
    battery_rescue: bool = True             # send a skipped battery meal while the feeder is awake
    battery_watch_before_min: float = 15.0  # poll fast from this long before a slot...
    battery_watch_after_min: float = 5.0    # ...to this long after it, while the feeder is on battery
    battery_fast_poll_s: float = 3.0        # its pre-meal wake lasts 23-59 s
    battery_fast_poll_cellular_s: float = 8.0
    battery_confirm_s: float = 6.0          # still IDLE this long after waking = it isn't preparing
    battery_rescue_max_age_h: float = 3.0   # don't send a meal older than this
    battery_rescue_max_meals: int = 1       # never two meals at once (vomiting history)
    battery_owed_poll_cellular_s: float = 20.0   # waiting for a button press, over cellular
    # SwitchBot Bot on the feed button (switchbot_press.py): wakes the sleeping feeder when
    # its own pre-meal wake was missed. Off until it's proven on battery (RIKO_SWITCHBOT=on).
    switchbot: bool = False
    switchbot_mac: str = ""
    switchbot_press_after_min: float = 1.0  # press this long after the slot if the meal is still owed
    switchbot_retry_after_min: float = 7.0  # second press this long after the first
    switchbot_max_presses: int = 2          # per meal; then it's the owner's
    switchbot_wake_wait_s: float = 90.0     # how long to wait for it to come online after a press
    switchbot_battery_low: int = 20         # % - alert once at or below
    killswitch: Path = field(default_factory=lambda: Path("riko_state/DISABLE_REMEDIATION"))


# --------------------------------------------------------------------------- monitor
# --- ledger fail_reason decoders --------------------------------------------
# Pulled from the Android app's own source (FoodBinError.java,
# DeliveryFoodResultAndPlanAdapter.java, FoodBinWorkState.java), not guessed.
_ERR_CODE = {   # reason=2's resParam space (device errCode stream), from the app's own text
    3: "too much food left in the bowl", 5: "stopped by hand", 11: "the grinder motor stalled",
    12: "the hopper cover is off", 13: "food jammed the grinder", 20: "the bowl wasn't in place",
    21: "the bowl didn't pull back in", 22: "the bowl was blocked coming out", 30: "no battery",
    31: "wall power was lost", 32: "the battery is low", 33: "the battery is too hot",
    40: "the water tank is low", 41: "the water tank is empty", 50: "the food is low",
    51: "the food is empty", 60: "too much weight on the bowl", 62: "the scale is out of calibration",
    70: "the water pump failed", 71: "the water pump failed",
}
# codes the app's table doesn't have (firmware 0007 added the cat-interference ones) come
# from the device's own list, riko.ERROR_CODES
_WORK_STATE = {  # reason=4's resParam space
    0: "idle", 1: "preparing a meal", 2: "serving a meal", 3: "paused",
    4: "stopped with a fault", 5: "asleep", 6: "in freshness protection", 7: "cleaning",
}
_FIXED_REASON = {1: "stopped manually", 3: "too much food left in the bowl",
                 5: "not enough power"}


def error_name(code) -> str:
    """Plain-English name for a feeder error code, e.g. 72 -> "the cat got in the way
    while it added water (code 72)"."""
    text = _ERR_CODE.get(code) or ERROR_CODES.get(code)
    return f"{text} (code {code})" if text else f"error code {code}, not one we know"


def decode_fail_reason(fail_reason_json: str) -> str:
    """Turn a raw ledger fail_reason JSON string into a human-readable line."""
    try:
        d = json.loads(fail_reason_json or "{}")
    except (ValueError, TypeError):
        return "unknown (the feeder's reason couldn't be read)"
    reason, param = d.get("reason"), d.get("resParam")
    if reason in _FIXED_REASON:
        return _FIXED_REASON[reason]
    if reason == 2:
        return error_name(param)
    if reason == 4:
        state = _WORK_STATE.get(param, f"in state {param}")
        return f"the feeder was busy ({state}) and turned it away"
    return f"a reason the feeder doesn't explain (reason {reason}, code {param})"


# Feed slots are fixed; a ledger result only ever appears within minutes of one,
# so there's nothing to learn the rest of the day. Gate the (comparatively
# expensive) ledger poll to a window around each enabled slot, read live from the
# device schedule so it tracks edits automatically.
_LEDGER_WINDOW_MIN = 20  # +/- minutes around a scheduled slot to consider "near"


def _tod(t: float | None = None) -> int:
    """Seconds since local midnight, now or at unix time t."""
    lt = time.localtime(t)
    return lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec


def _on_battery(st: RikoStatus) -> bool:
    """The FEEDER is on its own battery (pwrStatus.pwrType 1; 0 = mains)."""
    p = st._p("pwrStatus", {}) or {}
    return p.get("pwrType") == 1


def _next_slot(st: RikoStatus) -> str | None:
    """HH:MM of the next active meal from now, or None."""
    sched = Schedule.from_status(st)
    if sched is None:
        return None
    now = _tod()
    ahead = sorted(((sl.seconds_from_midnight - now) % 86400, sl.hhmm) for _, sl in sched.active_today())
    return ahead[0][1] if ahead else None


def _near_a_feed_slot(st: RikoStatus, window_min: int = _LEDGER_WINDOW_MIN) -> bool:
    sched = Schedule.from_status(st)
    if sched is None:
        return True  # can't read the schedule -> fail open, check anyway
    now_sec = _tod()
    return any(abs(Schedule.seconds_since(sl.seconds_from_midnight, now_sec)) <= window_min * 60
               for sl in sched.slots if sl.enabled)




# ---- slot math (planned intake + which slot we're in) ----------------------
def _fmt(value: Any) -> str:
    """Stable string form of a setting, so trivial dict ordering doesn't look like drift."""
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    if isinstance(value, (list, tuple)):
        return json.dumps(value, separators=(",", ":"), default=str)
    return str(value)


def _same_setting(old: str, new: str) -> bool:
    """True if two _fmt strings mean the same value. The device reports the same
    number as 8 or 8.0 depending on who wrote it last (seen 2026-10-01 after an
    edit in the app), which is not a change worth an alert."""
    if old == new:
        return True
    try:
        return json.loads(old) == json.loads(new)
    except ValueError:
        return False


def _dst_active_now(tz: dict) -> bool:
    """Is now within the device's declared DST window? Uses the dstStartTimeOne /
    dstEndTimeOne epoch bounds the device reports."""
    start = tz.get("dstStartTimeOne")
    end = tz.get("dstEndTimeOne")
    if not start or not end:
        return bool(tz.get("dst"))  # fall back to the flag if bounds missing
    return start <= time.time() < end


def _current_slot_label(st: RikoStatus, tz_offset: int) -> str:
    """Best-effort label for the slot a suspension belongs to: nearest enabled
    slot time to now. Used only to cap one auto-fix per slot per day."""
    now = time.time()
    local = time.gmtime(now + tz_offset * 3600)
    sec = local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec
    best, bestd = "adhoc", 99999
    for sl in st.schedule:
        if not sl.enabled:
            continue
        d = abs(Schedule.seconds_since(sl.seconds_from_midnight, sec))   # wraps midnight: 00:05 is 10 min after 23:55
        if d < bestd:
            bestd, best = d, sl.hhmm
    return best


def _planned_food_today(st: RikoStatus, tz_offset: int) -> float:
    now = time.time()
    local = time.gmtime(now + tz_offset * 3600)
    sec = local.tm_hour * 3600 + local.tm_min * 60 + local.tm_sec
    return sum(sl.food_g for sl in st.schedule
               if sl.enabled and sl.seconds_from_midnight <= sec)


# --------------------------------------------------------------------------- main
