#!/usr/bin/env python3
"""
net_watchdog.py — get the Pi back online when its own Wi-Fi dies.

The Pi's built-in Wi-Fi chip (BCM43430, on the SDIO bus) sometimes hangs: the
kernel logs "mmc1: Controller never released inhibit bit(s)" and brcmfmac
"read ... control bytes failed: -5", and wlan0 stops passing traffic. Twice so far:

  2026-12-05 00:04  the hang took the system with it; the hardware watchdog rebooted.
  2026-12-06 22:49  the rest of the Pi kept running, so nothing rebooted it. Offline
                    (no monitor, no SSH, no Tailscale) for ~11 hours until a power cycle.

A reboot brings the chip back. This watches the home router and, when it can't be
reached:

  after RADIO_RESET_MIN   turn the Wi-Fi radio off and on (cheap; may be enough)
  after REBOOT_MIN        reboot, at most once per REBOOT_GAP_MIN

and after a reboot it sends an FYI once the network is back, saying how long it was
down. It stands aside while wifi_failover.py has taken over (riko_state/FAILOVER: the
Pi is then the feeder's hotspot and has no home router to reach), and never acts if
riko_state/DISABLE_NETWATCH exists.

Runs as root (nmcli, reboot). Installed by netwatch-setup.sh as riko-netwatch.service.
  python3 net_watchdog.py           # run forever (systemd)
  python3 net_watchdog.py --check   # one look, change nothing
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

log = logging.getLogger("riko.netwatch")

CHECK_S = 30
RADIO_RESET_MIN = 3
REBOOT_MIN = 8
REBOOT_GAP_MIN = 60          # never reboot more often than this (a long router outage)
REBOOT_STAMP = Path("/var/lib/riko-netwatch/last_reboot")


@dataclass
class Decision:
    action: str = ""          # "", "radio_reset" or "reboot"
    reason: str = ""


class Watch:
    """The decision logic, kept free of side effects so it can be tested."""

    def __init__(self) -> None:
        self.down_since: float | None = None
        self.radio_reset_done = False

    def observe(self, now: float, up: bool, stand_aside: bool, last_reboot: float | None) -> Decision:
        if up or stand_aside:
            self.down_since = None
            self.radio_reset_done = False
            return Decision()
        if self.down_since is None:
            self.down_since = now
        down_min = (now - self.down_since) / 60
        if down_min >= REBOOT_MIN:
            if last_reboot is not None and (now - last_reboot) / 60 < REBOOT_GAP_MIN:
                return Decision()
            return Decision("reboot", f"router unreachable for {down_min:.0f} min")
        if down_min >= RADIO_RESET_MIN and not self.radio_reset_done:
            self.radio_reset_done = True
            return Decision("radio_reset", f"router unreachable for {down_min:.0f} min")
        return Decision()


def _run(*cmd: str, timeout: float = 20) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        log.warning("%s: %r", " ".join(cmd), exc)
        return None


def gateway() -> str | None:
    r = _run("ip", "-4", "route", "show", "default", "dev", "wlan0", timeout=5)
    if not r or r.returncode != 0:
        return None
    parts = r.stdout.split()
    return parts[parts.index("via") + 1] if "via" in parts else None


def router_up() -> bool:
    gw = gateway()
    if not gw:
        return False
    for _ in range(3):           # one lost ping is not an outage
        r = _run("ping", "-c", "1", "-W", "3", "-I", "wlan0", gw, timeout=6)
        if r and r.returncode == 0:
            return True
    return False


def last_reboot() -> float | None:
    try:
        return float(REBOOT_STAMP.read_text().strip())
    except (OSError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="one look, change nothing")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    from config import load as load_config
    cfg = load_config()
    state = Path(cfg.state_dir)
    failover, disable = state / "FAILOVER", state / "DISABLE_NETWATCH"
    note = state / "NETWATCH_REBOOTED"      # left for the next boot: send an FYI when back up

    if args.check:
        print(f"gateway {gateway()}, router {'up' if router_up() else 'DOWN'}, "
              f"failover {'on' if failover.exists() else 'off'}, "
              f"disabled {disable.exists()}, last watchdog reboot {last_reboot()}")
        return 0

    from notify import Notifier, NotifyConfig
    n = Notifier(NotifyConfig.from_sources(cfg))
    w = Watch()
    log.info("watching the home router; radio reset after %d min down, reboot after %d min",
             RADIO_RESET_MIN, REBOOT_MIN)
    while True:
        try:
            now = time.time()
            up = router_up()
            if up and note.exists():
                try:
                    info = json.loads(note.read_text())
                    mins = (info["rebooted_at"] - info["down_since"]) / 60
                    if n.fyi("Pi rebooted itself: Wi-Fi was down",
                             f"The Pi lost its Wi-Fi at {time.strftime('%H:%M', time.localtime(info['down_since']))} "
                             f"and couldn't reach the router for {mins:.0f} min, so it rebooted. "
                             "It's back online. The feeder kept to its schedule on its own."):
                        note.unlink()
                except (OSError, ValueError, KeyError):
                    note.unlink(missing_ok=True)
            d = w.observe(now, up, failover.exists() or disable.exists(), last_reboot())
            if d.action == "radio_reset":
                log.warning("%s: turning the Wi-Fi radio off and on", d.reason)
                _run("nmcli", "radio", "wifi", "off", timeout=30)
                time.sleep(3)
                _run("nmcli", "radio", "wifi", "on", timeout=30)
            elif d.action == "reboot":
                log.warning("%s: rebooting", d.reason)
                REBOOT_STAMP.parent.mkdir(parents=True, exist_ok=True)
                REBOOT_STAMP.write_text(str(now))
                note.write_text(json.dumps({"down_since": w.down_since, "rebooted_at": now}))
                _run("systemctl", "reboot", timeout=30)
                time.sleep(120)   # the reboot is under way; don't act again meanwhile
        except Exception:
            log.exception("check failed")
        time.sleep(CHECK_S)


if __name__ == "__main__":
    sys.exit(main())
