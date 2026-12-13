#!/usr/bin/env python3
"""
wifi_failover.py — keep the feeder online when the home router disappears.

The feeder only knows one Wi-Fi network. When that network vanishes, this turns
the Pi's Wi-Fi into an access point with the SAME name and password, so the
feeder reconnects on its own, and routes it out over the cellular modem. When
the real router is back, it hands the feeder back and turns cellular off.

The access point is hostapd with a MAC allowlist (/etc/riko-failover/accept):
every other device that knows the password is refused at the Wi-Fi level. While
it runs, wlan0 is taken away from NetworkManager; a private dnsmasq hands out
addresses and nftables does the NAT to the modem.

  normal    Pi is a Wi-Fi client; cellular is down (uses no data).
  takeover  home SSID gone for DOWN_BEFORE_TAKEOVER_S, or still on the air but the Pi
            has been unable to join it for UNJOINABLE_S -> cellular up, AP up.
  return    real router seen again, with security we can join, in RETURN_CONFIRMATIONS
            scans -> AP down, rejoin home Wi-Fi, cellular down. If the Pi then can't
            join (say the password changed), it takes over again and waits longer before
            each new try (RETRY_FIRST_S, doubling to RETRY_MAX_S).

The "can't join" case is 2026-12-12: the router started sending LFYTT-iot with no
password. The Pi and the feeder rightly refused it, but the name was still there, so
nothing took over and both were offline for 9.5 hours.

The SIM has a small lifetime data allowance, so during a takeover:
  * only allowlisted devices can join, and only the feeder's MAC is forwarded;
  * the Pi's own traffic over cellular is limited to the monitor, DNS/NTP and
    this daemon's alerts (nftables table riko_failover);
  * riko-watch is stopped and the monitor slows down (riko_state/FAILOVER flag);
  * an outage that uses more than EPISODE_CAP_MB cuts cellular and alerts. Failed
    attempts to go back don't restart the count; only rejoining the home Wi-Fi does.

Does NOT cover the router being up with no internet: the feeder then stays on the
router's Wi-Fi, so a hotspot can't help. A "relay" mode that redirected the feeder
through the Pi (ARP redirection) was built for that and removed after it failed its
live test on 2026-10-04 — the Pi forwarded nothing, the feeder kept using the router.
It is in the git history (0fc8baa) and in TESTS.md. In a power cut the Pi needs its
own battery (see power_guard.py).

Runs as root (nmcli/nft). Set up with failover-setup.sh.
  python3 wifi_failover.py            # run forever (systemd)
  python3 wifi_failover.py --check    # verify prerequisites, change nothing
  python3 wifi_failover.py --cleanup  # undo a takeover (AP/cellular/nft/flag)

Kill switch: create riko_state/DISABLE_FAILOVER and it will never take over
(and backs out of a takeover in progress).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pwd
import subprocess
import sys
import time
from pathlib import Path

from config import load as load_config
from notify import Notifier, NotifyConfig

log = logging.getLogger("riko.failover")

HOME_CON = os.environ.get("RIKO_HOME_WIFI_CON", "netplan-wlan0-LFYTT-iot")
AP_DIR = Path("/etc/riko-failover")      # hostapd.conf, dnsmasq.conf, accept (failover-setup.sh)
AP_ADDR = "10.42.0.1/24"
CELL_CON = os.environ.get("RIKO_CELL_CON", "cellular-1nce")
WLAN = "wlan0"
WWAN = "wwan0"
FEEDER_MAC = os.environ.get("RIKO_FEEDER_MAC", "").lower()
MONITOR_USER = os.environ.get("RIKO_MONITOR_USER", "yoho")

CHECK_S = 15                  # main loop tick
DOWN_BEFORE_TAKEOVER_S = 90   # home SSID must be gone this long before taking over
UNJOINABLE_S = 120            # ...or still there, but not joined for this long. Must fit between
                              # net_watchdog's radio reset (3 min) and its reboot (8 min).
RETURN_SCAN_S = 60            # how often to look for the real router during a takeover
RETURN_CONFIRMATIONS = 2      # consecutive scans that must see it before handing back
PEEK_S = 300                  # if scanning in AP mode doesn't work: drop the AP this often to look
RETRY_FIRST_S = 600           # after a hand-back that couldn't join: wait this long to try again,
RETRY_MAX_S = 3600            # doubling up to this
EPISODE_CAP_MB = 50           # cut cellular if one outage uses more than this
USAGE_ALERT_MB = (100, 250, 400)   # lifetime-usage alerts (SIM allowance is 500 MB)
NFT_TABLE = "riko_failover"


def run(*cmd: str, timeout: int = 60, stdin: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=stdin)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timed out")
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not installed")


# ---- observing ---------------------------------------------------------------
def home_ssid() -> str:
    return run("nmcli", "-g", "802-11-wireless.ssid", "connection", "show", HOME_CON).stdout.strip()


def wlan_connection() -> str | None:
    """Name of the active connection on wlan0, or None if not connected."""
    out = run("nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION", "device", "show", WLAN).stdout
    fields = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
    if not fields.get("GENERAL.STATE", "").startswith("100"):
        return None
    return fields.get("GENERAL.CONNECTION") or None


# What a scan says about the home network. Our profile and the feeder's both need a
# WPA/WPA2 password (PSK), so the name alone doesn't mean we can get back on.
GONE, MISMATCH, JOINABLE = "gone", "mismatch", "joinable"


def _verdict(psk: list[bool]) -> str:
    """One entry per access point with the home name: does it take a WPA/WPA2 password?"""
    return JOINABLE if any(psk) else MISMATCH if psk else GONE


def parse_nmcli_scan(text: str) -> list[tuple[str, bool]]:
    """[(ssid, takes a WPA/WPA2 password)] from `nmcli -t -f SECURITY,SSID device wifi list`."""
    found = []
    for line in text.splitlines():
        security, sep, ssid = line.partition(":")     # SECURITY first: it never has a colon
        if sep:
            kinds = security.split()                  # "", "WPA2", "WPA1 WPA2", "WPA3", "WPA2 802.1X"
            found.append((ssid.replace("\\:", ":").replace("\\\\", "\\"),
                          "802.1X" not in kinds and ("WPA1" in kinds or "WPA2" in kinds)))
    return found


def home_network_as_client(ssid: str) -> str:
    out = run("nmcli", "-t", "-f", "SECURITY,SSID", "device", "wifi", "list", "ifname", WLAN,
              "--rescan", "yes", timeout=45).stdout
    return _verdict([psk for name, psk in parse_nmcli_scan(out) if name == ssid])


def parse_iw_scan(text: str) -> list[tuple[str, str, bool]]:
    """[(bssid, ssid, takes a WPA/WPA2 password)] from `iw dev X scan` output."""
    found: list[tuple[str, str, bool]] = []
    bssid, ssid, psk = None, None, False
    for line in text.splitlines() + ["BSS "]:         # the extra one flushes the last entry
        if line.startswith("BSS "):
            if bssid and ssid is not None:
                found.append((bssid, ssid, psk))
            bssid, ssid, psk = line[4:21].lower(), None, False
        elif line.startswith("\tSSID:"):
            ssid = line.split("SSID:", 1)[1].strip()
        elif "Authentication suites:" in line and "PSK" in line.split("suites:", 1)[1]:
            psk = True
    return found


def home_network_as_ap(ssid: str) -> str | None:
    """Scan while we are the AP. None = this chip/driver won't scan in AP mode."""
    res = run("iw", "dev", WLAN, "scan", "ap-force", timeout=45)
    if res.returncode != 0:
        log.info("AP-mode scan failed (%s)", res.stderr.strip()[:80])
        return None
    own = Path(f"/sys/class/net/{WLAN}/address").read_text().strip().lower()
    return _verdict([psk for b, name, psk in parse_iw_scan(res.stdout) if name == ssid and b != own])


def wwan_bytes() -> int:
    total = 0
    for name in ("rx_bytes", "tx_bytes"):
        try:
            total += int(Path(f"/sys/class/net/{WWAN}/statistics/{name}").read_text())
        except (OSError, ValueError):
            pass
    return total


# ---- acting ------------------------------------------------------------------
def nft_ruleset() -> str:
    uid = pwd.getpwnam(MONITOR_USER).pw_uid
    return f"""
table inet {NFT_TABLE} {{
    chain forward {{
        type filter hook forward priority -5; policy accept;
        iifname "{WLAN}" ether saddr != {FEEDER_MAC} drop
    }}
    chain postrouting {{
        type nat hook postrouting priority srcnat; policy accept;
        oifname "{WWAN}" masquerade
    }}
    chain output {{
        type filter hook output priority 0; policy accept;
        oifname "{WWAN}" ct state established,related accept
        oifname "{WWAN}" meta skuid {uid} accept
        oifname "{WWAN}" meta skuid 0 tcp dport 443 accept
        oifname "{WWAN}" meta l4proto icmp accept
        oifname "{WWAN}" udp dport {{ 53, 123 }} accept
        oifname "{WWAN}" tcp dport 53 accept
        oifname "{WWAN}" drop
    }}
}}
"""


def nft_apply() -> bool:
    nft_clear()
    res = run("nft", "-f", "-", stdin=nft_ruleset())
    if res.returncode != 0:
        log.error("nft rules failed: %s", res.stderr.strip())
    return res.returncode == 0


def nft_clear() -> None:
    run("nft", "delete", "table", "inet", NFT_TABLE)


def ap_up() -> bool:
    """Take wlan0 from NetworkManager and host the cloned network on it."""
    run("nmcli", "device", "set", WLAN, "managed", "no")
    time.sleep(2)
    run("ip", "addr", "flush", "dev", WLAN)
    run("ip", "link", "set", WLAN, "up")
    run("ip", "addr", "add", AP_ADDR, "dev", WLAN)
    res = run("hostapd", "-B", str(AP_DIR / "hostapd.conf"), timeout=30)
    if res.returncode != 0:
        log.error("hostapd did not start: %s", (res.stdout + res.stderr).strip()[-300:])
        ap_down()
        return False
    run("sysctl", "-qw", "net.ipv4.ip_forward=1")
    res = run("dnsmasq", f"--conf-file={AP_DIR / 'dnsmasq.conf'}")
    if res.returncode != 0:
        log.error("dnsmasq did not start: %s", res.stderr.strip()[-300:])
        ap_down()
        return False
    return True


def ap_down() -> None:
    """Stop hosting and give wlan0 back to NetworkManager. Safe to call any time."""
    run("pkill", "-f", str(AP_DIR / "hostapd.conf"))
    run("pkill", "-f", str(AP_DIR / "dnsmasq.conf"))
    if run("nmcli", "-g", "GENERAL.STATE", "device", "show", WLAN).stdout.startswith("10 "):  # unmanaged
        run("ip", "addr", "flush", "dev", WLAN)
        run("nmcli", "device", "set", WLAN, "managed", "yes")


def rejoin_home(wait_s: int = 90) -> bool:
    """After ap_down(): wait for NetworkManager to get back on the home network."""
    start = time.time()
    nudged = False
    while time.time() - start < wait_s:
        if wlan_connection() == HOME_CON:
            return True
        time.sleep(5)
        if not nudged and time.time() - start > 20:   # autoconnect hasn't done it; ask
            run("nmcli", "connection", "up", HOME_CON, timeout=45)
            nudged = True
    return wlan_connection() == HOME_CON


def cleanup(flag: Path) -> None:
    """Back to normal: AP off, cellular off, rules gone. Safe to call any time."""
    ap_down()
    run("nmcli", "connection", "down", CELL_CON)
    nft_clear()
    flag.unlink(missing_ok=True)
    run("systemctl", "start", "riko-watch")


def takeover_alert(ssid: str, why: str) -> tuple[str, str]:
    tail = ("The Pi is now its hotspot and the feeder is routed over cellular. "
            "It switches back by itself when ")
    if why == MISMATCH:
        return ("Home Wi-Fi security changed — feeder on cellular backup",
                f"{ssid} is on the air but no longer uses a WPA2 password (it may be open), so "
                f"the Pi and the feeder can't join it. Check the router's settings. {tail}"
                f"the router's network has WPA2 again.")
    if why == JOINABLE:
        return ("Can't join home Wi-Fi — feeder on cellular backup",
                f"{ssid} is on the air but the Pi can't join it; its password may have changed. "
                f"Check the router's settings. {tail}it can join again.")
    return ("Home Wi-Fi down — feeder on cellular backup", f"{ssid} disappeared. {tail}the router returns.")


class Failover:
    def __init__(self, state_dir: Path, notifier: Notifier) -> None:
        self.flag = state_dir / "FAILOVER"
        self.disable = state_dir / "DISABLE_FAILOVER"
        self.usage_file = state_dir / "cellular_usage.json"
        self.n = notifier
        self.ssid = home_ssid()
        self.active = False                # hosting the feeder's network over cellular right now
        self.capped = False
        self.gone_since: float | None = None       # home name not on the air
        self.unjoined_since: float | None = None   # not on the home Wi-Fi, whatever the scan says
        self.started = 0.0
        self.start_bytes = 0
        self.last_scan = 0.0
        self.seen = 0                      # scans in a row that found a network we could join
        self.unseen = 0                    # ...and that didn't
        self.can_scan_as_ap = True
        # one outage = from the first takeover until the Pi is on the home Wi-Fi again;
        # it can span several takeovers when handing back fails
        self.outage_started: float | None = None
        self.alerted: str | None = None    # the reason last alerted, so retries stay quiet
        self.retry_s = RETRY_FIRST_S
        self.hold_until = 0.0              # don't try to hand back before this

    def _cellular_up(self) -> bool:
        if run("nmcli", "connection", "up", CELL_CON, timeout=120).returncode != 0:
            log.error("cellular did not come up; staying put")
            return False
        if run("ping", "-I", WWAN, "-c", "2", "-W", "5", "1.1.1.1").returncode != 0:
            log.error("cellular is up but has no internet; staying put")
            run("nmcli", "connection", "down", CELL_CON)
            return False
        return True

    # -- cellular data: lifetime total, and this outage's share (kept on disk so that a
    #    reboot in the middle of an outage doesn't hand out a fresh allowance)
    def _usage(self) -> dict:
        try:
            u = json.loads(self.usage_file.read_text())
            return {"total_bytes": u["total_bytes"], "outage_bytes": u.get("outage_bytes", 0)}
        except (OSError, ValueError, KeyError):
            return {"total_bytes": 0, "outage_bytes": 0}

    def _save_usage(self, u: dict) -> None:
        self.usage_file.write_text(json.dumps({**u, "updated": time.time()}))

    def _record_usage(self) -> float:
        """Add this takeover's bytes; returns the MB used by the outage so far."""
        used = max(0, wwan_bytes() - self.start_bytes)
        u = self._usage()
        total, new_total = u["total_bytes"], u["total_bytes"] + used
        self._save_usage({"total_bytes": new_total, "outage_bytes": u["outage_bytes"] + used})
        for mb in USAGE_ALERT_MB:
            if total < mb * 1e6 <= new_total:
                self.n.action_needed("Cellular data used: over %d MB" % mb,
                                     f"Lifetime failover usage is now {new_total / 1e6:.0f} MB "
                                     f"of the SIM's 500 MB.")
        return (u["outage_bytes"] + used) / 1e6

    def _outage_over(self) -> None:
        self.gone_since = self.unjoined_since = self.outage_started = self.alerted = None
        self.retry_s, self.hold_until = RETRY_FIRST_S, 0.0
        u = self._usage()
        if u["outage_bytes"]:
            self._save_usage({**u, "outage_bytes": 0})

    # -- takeover
    def enter(self, why: str = GONE) -> bool:
        log.warning("%s — taking over", {
            GONE: f"home Wi-Fi {self.ssid!r} gone for {DOWN_BEFORE_TAKEOVER_S}s",
            MISMATCH: f"home Wi-Fi {self.ssid!r} is on the air without a WPA2 password",
            JOINABLE: f"home Wi-Fi {self.ssid!r} is on the air but won't let us join"}[why])
        if not self._cellular_up():
            return False
        if not nft_apply():
            run("nmcli", "connection", "down", CELL_CON)
            return False
        if not ap_up():
            cleanup(self.flag)
            return False
        self.flag.touch()
        run("systemctl", "stop", "riko-watch")
        self.active, self.capped, self.seen, self.unseen = True, False, 0, 0
        self.started, self.start_bytes, self.last_scan = time.time(), wwan_bytes(), time.time()
        self.outage_started = self.outage_started or self.started
        if self.alerted != why:            # once per reason per outage, not on every retry
            self.alerted = why
            self.n.action_needed(*takeover_alert(self.ssid, why))
        return True

    def leave(self, why: str) -> bool:
        """Hotspot and cellular off, back to the home Wi-Fi. False = couldn't rejoin it."""
        used_mb = self._record_usage()
        mins = (time.time() - (self.outage_started or self.started)) / 60
        log.warning("handing back (%s) after %.0f min, %.1f MB", why, mins, used_mb)
        ap_down()
        rejoined = rejoin_home()
        cleanup(self.flag)
        self.active, self.gone_since, self.unjoined_since = False, None, None
        if rejoined:
            self._outage_over()
            self.n.fyi("Home Wi-Fi back — cellular backup off",
                       f"{why}. The backup ran for {mins:.0f} min and used {used_mb:.1f} MB "
                       f"of cellular data.")
        else:
            log.warning("could not rejoin %s yet", HOME_CON)
        return rejoined

    def _hand_back(self) -> None:
        if self.leave("the router is back"):
            return
        # On the air with the right security, but it didn't let us in. Take over again on
        # the next tick, and wait longer before the next try: each one costs the feeder
        # about two minutes offline.
        now = time.time()
        self.unjoined_since = now - UNJOINABLE_S
        self.hold_until = now + self.retry_s
        log.warning("next try to rejoin in %.0f min", self.retry_s / 60)
        self.retry_s = min(self.retry_s * 2, RETRY_MAX_S)

    # -- one tick
    def tick(self) -> None:
        now = time.time()
        if self.disable.exists():
            if self.active:
                self.leave("failover disabled by kill switch")
            self.gone_since = self.unjoined_since = None
            return
        if self.active:
            self._tick_active(now)
        else:
            self._tick_idle(now)

    def _tick_idle(self, now: float) -> None:
        con = wlan_connection()
        if con == HOME_CON:
            self._outage_over()
            return
        network = home_network_as_client(self.ssid)
        if con and network != GONE:        # someone put the Pi on another network on purpose
            self.gone_since = self.unjoined_since = None
            return
        self.unjoined_since = self.unjoined_since or now
        self.gone_since = (self.gone_since or now) if network == GONE else None
        gone = self.gone_since is not None and now - self.gone_since >= DOWN_BEFORE_TAKEOVER_S
        if not gone and now - self.unjoined_since < UNJOINABLE_S:
            return
        if self._usage()["outage_bytes"] > EPISODE_CAP_MB * 1e6:
            return                         # this outage has had its data; keep trying the router
        if network == JOINABLE and now >= self.hold_until:
            run("nmcli", "connection", "up", HOME_CON, timeout=45)   # ask once before giving up on it
            if wlan_connection() == HOME_CON:
                return
        if not self.enter(network):
            self.gone_since = self.unjoined_since = now   # wait a full window, try again

    def _tick_active(self, now: float) -> None:
        used_mb = (self._usage()["outage_bytes"] + max(0, wwan_bytes() - self.start_bytes)) / 1e6
        if used_mb > EPISODE_CAP_MB and not self.capped:
            self.capped = True
            run("nmcli", "connection", "down", CELL_CON)
            self.n.action_needed(
                "Cellular backup cut off — data cap hit",
                f"This outage used {used_mb:.0f} MB (cap {EPISODE_CAP_MB} MB), so cellular is "
                f"off to protect the SIM's allowance. The feeder is offline until the router "
                f"returns; its schedule still runs on the device.")

        interval = RETURN_SCAN_S if self.can_scan_as_ap else PEEK_S
        if now - self.last_scan < interval:
            return
        self.last_scan = now
        if self.can_scan_as_ap:
            network = home_network_as_ap(self.ssid)
            if network is None:
                self.can_scan_as_ap = False
                log.warning("can't scan while hosting; will drop the hotspot every %ds to look", PEEK_S)
                return
            if network == JOINABLE:
                self.seen, self.unseen = self.seen + 1, 0
            else:
                self.seen, self.unseen = 0, self.unseen + 1
                if self.unseen >= RETURN_CONFIRMATIONS:
                    self.hold_until = 0.0  # the router changed: worth a try as soon as it's back
            if self.seen >= RETURN_CONFIRMATIONS and now >= self.hold_until:
                self._hand_back()
        elif now >= self.hold_until:
            ap_down()
            time.sleep(8)
            if home_network_as_client(self.ssid) == JOINABLE:
                self._hand_back()
            elif not ap_up():
                self.leave("the hotspot would not restart")


def check() -> int:
    """Verify prerequisites without changing anything."""
    ok = True
    def need(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and good
        print(f"  [{'ok' if good else 'MISSING'}] {label}{' — ' + detail if detail else ''}")
    cons = run("nmcli", "-t", "-f", "NAME", "connection", "show").stdout.splitlines()
    for con in (HOME_CON, CELL_CON):
        need(f"connection {con}", con in cons)
    for name in ("hostapd.conf", "dnsmasq.conf", "accept"):
        try:
            need(f"{AP_DIR / name}", (AP_DIR / name).exists())
        except PermissionError:
            need(f"{AP_DIR / name}", False, "only root can read this folder; run the check with sudo")
    need("hostapd", run("hostapd", "-v").returncode in (0, 1))
    need("dnsmasq", run("dnsmasq", "--version").returncode == 0)
    need("home SSID", bool(home_ssid()), home_ssid())
    need("feeder MAC (RIKO_FEEDER_MAC)", len(FEEDER_MAC) == 17, FEEDER_MAC)
    need("iw", run("iw", "--version").returncode == 0)
    if len(FEEDER_MAC) == 17:
        res = run("nft", "-c", "-f", "-", stdin=nft_ruleset())
        need("nftables rules parse", res.returncode == 0, res.stderr.strip()[:120])
    need(f"modem interface {WWAN}", Path(f"/sys/class/net/{WWAN}").exists())
    print("ready" if ok else "not ready")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Riko Wi-Fi → cellular failover")
    ap.add_argument("--check", action="store_true", help="verify prerequisites, change nothing")
    ap.add_argument("--cleanup", action="store_true", help="undo a takeover and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.check:
        return check()
    cfg = load_config()
    flag = cfg.state_dir / "FAILOVER"
    if args.cleanup:
        cleanup(flag)
        return 0
    if len(FEEDER_MAC) != 17:
        log.error("RIKO_FEEDER_MAC is not set"); return 2
    cleanup(flag)   # never start half inside a takeover left by a crash or reboot
    fo = Failover(cfg.state_dir, Notifier(NotifyConfig.from_sources(cfg)))
    log.info("watching %r; feeder %s; takeover after %ds down", fo.ssid, FEEDER_MAC,
             DOWN_BEFORE_TAKEOVER_S)
    while True:
        try:
            fo.tick()
        except Exception:
            log.exception("tick failed")
        time.sleep(CHECK_S)


if __name__ == "__main__":
    sys.exit(main())
