"""Wi-Fi -> cellular failover (wifi_failover.py): the takeover / hand-back state machine.

Every network command is faked; nothing touches nmcli, hostapd, nftables or the modem.
"""
import os, subprocess, sys, tempfile, types, json
from pathlib import Path
os.environ["RIKO_FEEDER_MAC"] = "98:3d:ae:7a:56:cc"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wifi_failover as W

# 1. parsing Wi-Fi scans: which names are on the air, and do they take a WPA/WPA2 password
RSN = "\tRSN:\t * Version: 1\n\t\t * Group cipher: CCMP\n\t\t * Authentication suites: %s\n"
sample = ("BSS 82:f8:53:cb:74:4c(on wlan0) -- associated\n\tTSF: 0 usec\n"
          "\tcapability: ESS Privacy SpectrumMgmt RadioMeasure (0x1111)\n\tSSID: LFYTT-iot\n" + RSN % "PSK" +
          "BSS aa:bb:cc:dd:ee:ff(on wlan0)\n\tSSID: Open Net\n\tcapability: ESS (0x0001)\n"
          "BSS aa:bb:cc:dd:ee:01(on wlan0)\n\tSSID: Three\n" + RSN % "SAE" +
          "BSS aa:bb:cc:dd:ee:02(on wlan0)\n\tSSID: Mixed\n" + RSN % "PSK SAE" +
          "BSS aa:bb:cc:dd:ee:03(on wlan0)\n\tSSID: Work\n" + RSN % "IEEE 802.1X")
assert W.parse_iw_scan(sample) == [
    ("82:f8:53:cb:74:4c", "LFYTT-iot", True), ("aa:bb:cc:dd:ee:ff", "Open Net", False),
    ("aa:bb:cc:dd:ee:01", "Three", False), ("aa:bb:cc:dd:ee:02", "Mixed", True),
    ("aa:bb:cc:dd:ee:03", "Work", False)], W.parse_iw_scan(sample)
assert W.parse_iw_scan("") == []
listing = "WPA2:LFYTT-iot\n:Open Net\nWPA3:Three\nWPA2 WPA3:Mixed\nWPA2 802.1X:Work\nWPA1 WPA2:a\\:b\n"
assert W.parse_nmcli_scan(listing) == [("LFYTT-iot", True), ("Open Net", False), ("Three", False),
                                       ("Mixed", True), ("Work", False), ("a:b", True)]
assert [W._verdict(x) for x in ([], [False], [False, True])] == ["gone", "mismatch", "joinable"]
print("1 ok: scan parsing, with security")

# 2. firewall rules: only the feeder is forwarded
W.pwd = types.SimpleNamespace(getpwnam=lambda user: types.SimpleNamespace(pw_uid=1000))
rs = W.nft_ruleset()
assert "ether saddr != 98:3d:ae:7a:56:cc drop" in rs and "skuid 1000" in rs and "masquerade" in rs, rs
print("2 ok: nft ruleset")

# ---- the state machine, with the outside world faked -------------------------
calls = []
world = {"wlan": W.HOME_CON, "visible": W.JOINABLE, "ap_scan": W.GONE, "bytes": 0, "now": 1000.0, "rejoin": True}
ap = {"ok": True}
def fake_run(*cmd, timeout=60, stdin=None):
    calls.append(" ".join(cmd)); return subprocess.CompletedProcess(cmd, 0, "", "")
def fake_ap_up(): calls.append("AP UP"); return ap["ok"]
def fake_ap_down(): calls.append("AP DOWN")
W.run, W.ap_up, W.ap_down, W.rejoin_home = fake_run, fake_ap_up, fake_ap_down, lambda wait_s=90: world["rejoin"]
W.home_ssid = lambda: "LFYTT-iot"
W.wlan_connection = lambda: world["wlan"]
W.home_network_as_client = lambda s: world["visible"]
W.home_network_as_ap = lambda s: world["ap_scan"]
W.wwan_bytes = lambda: world["bytes"]
W.nft_apply = lambda: (calls.append("NFT") or True)
W.time = types.SimpleNamespace(time=lambda: world["now"], sleep=lambda s: None)
notes = []
n = types.SimpleNamespace(action_needed=lambda t, b: notes.append(("ACT", t)), fyi=lambda t, b: notes.append(("FYI", t)))
d = Path(tempfile.mkdtemp())
fo = W.Failover(d, n)
def tick(dt=15): world["now"] += dt; fo.tick()

# 4. hotspot takeover: wait the full window, cellular first, then the access point
tick(); assert not fo.active and not calls
world.update(wlan=None, visible=W.JOINABLE); tick(); assert fo.gone_since is None      # router visible, just reconnecting
world.update(visible=W.GONE)
for _ in range(6): tick()
assert not fo.active, "should wait the full window"
tick(); assert fo.active and (d / "FAILOVER").exists()
up = [c for c in calls if "connection up" in c or c == "AP UP"]
assert up[0].endswith("cellular-1nce") and up[1] == "AP UP", up
assert any("systemctl stop riko-watch" in c for c in calls) and notes[-1][0] == "ACT"
print("4a ok: takeover ->", notes[-1][1])
world["bytes"] = 3_000_000
for _ in range(4): tick()
assert fo.active and fo.seen == 0
world["ap_scan"] = W.JOINABLE
for _ in range(4): tick()
assert fo.active and fo.seen == 1, "one sighting of the router is not enough"
for _ in range(4): tick()
assert not fo.active and not (d / "FAILOVER").exists() and notes[-1][0] == "FYI"
assert json.loads((d / "cellular_usage.json").read_text())["total_bytes"] == 3_000_000
assert "AP DOWN" in calls and any("start riko-watch" in c for c in calls)
print("4b ok: handed back after two sightings; 3.0 MB recorded;", notes[-1][1])

# 5. data cap cuts cellular
world.update(wlan=None, visible=W.GONE, ap_scan=W.GONE, bytes=0); calls.clear()
for _ in range(8): tick()
assert fo.active
world["bytes"] = 60_000_000; tick()
assert fo.capped and "nmcli connection down cellular-1nce" in calls and "cap" in notes[-1][1]
print("5 ok:", notes[-1][1])

# 6. kill switch backs out and blocks a takeover
(d / "DISABLE_FAILOVER").touch(); tick(); assert not fo.active
for _ in range(10): tick()
assert not fo.active
print("6 ok: kill switch backs out and blocks takeover")

# 7. no scanning while hosting -> drop the hotspot briefly to look
(d / "DISABLE_FAILOVER").unlink(); world.update(bytes=0)
for _ in range(8): tick()
assert fo.active
W.home_network_as_ap = lambda s: None
for _ in range(5): tick()
assert fo.can_scan_as_ap is False and fo.active
world["visible"] = W.JOINABLE
for _ in range(21): tick()
assert not fo.active
print("7 ok: falls back to peeking when scanning while hosting is unsupported")

# 8. hotspot fails to start -> back out, cellular off again
W.home_network_as_ap = lambda s: world["ap_scan"]; fo.can_scan_as_ap = True
world.update(wlan=None, visible=W.GONE, bytes=0); calls.clear(); ap["ok"] = False
for _ in range(8): tick()
assert not fo.active and not (d / "FAILOVER").exists() and "nmcli connection down cellular-1nce" in calls
print("8 ok: failed hotspot start backs out cleanly")

# 9. while connected to the home Wi-Fi nothing happens, whatever the internet is doing
ap["ok"] = True; world.update(wlan=W.HOME_CON, visible=W.JOINABLE, bytes=0); calls.clear()
for _ in range(20): tick()
assert not fo.active and not calls, calls
print("9 ok: connected to the home Wi-Fi -> no action")


# ---- on the air, but the Pi can't join it (2026-12-12) -------------------------
def fresh(**w):
    """A new daemon in a new state folder, off the home Wi-Fi unless told otherwise."""
    global fo, d
    d = Path(tempfile.mkdtemp()); fo = W.Failover(d, n)
    world.update({"wlan": None, "visible": W.JOINABLE, "ap_scan": W.GONE, "bytes": 0, "rejoin": True, **w})
    calls.clear(); notes.clear()
def minutes(m):
    for _ in range(int(m * 4)): tick()
def ups(): return sum(c == "AP UP" for c in calls)

# 10. the router loses its password: take over, say why, and stay put while it is still open
fresh(visible=W.MISMATCH)
minutes(1.75); assert not fo.active, "gives the Pi time to join by itself"
minutes(0.5); assert fo.active and "security changed" in notes[-1][1], notes
world["ap_scan"] = W.MISMATCH; minutes(120)
assert fo.active and ups() == 1 and len(notes) == 1, "must not go back to a network it can't join"
world["ap_scan"] = W.JOINABLE; minutes(3)
assert not fo.active and notes[-1][0] == "FYI" and len(notes) == 2
print("10 ok: open network -> takeover, stays until WPA2 is back ->", notes[0][1])

# 11. a short drop, or the Pi put on another network by hand, is left alone
fresh(); minutes(1.75); world["wlan"] = W.HOME_CON; tick(); world["wlan"] = None; minutes(1.75)
assert not fo.active and not calls
fresh(wlan="some-other-network"); minutes(30); assert not fo.active and not calls
print("11 ok: short drops and a deliberate other network -> no takeover")

# 12. looks fine but not joined: ask NetworkManager once first, which may be all it takes
fresh(); real_run = W.run
def joins(*cmd, **k):
    if cmd[:3] == ("nmcli", "connection", "up") and cmd[3] == W.HOME_CON: world["wlan"] = W.HOME_CON
    return real_run(*cmd, **k)
W.run = joins; minutes(10); W.run = real_run
assert not fo.active and ups() == 0 and not notes
print("12 ok: one nudge to rejoin before taking over")

# 13. password changed: the scan looks right but joining fails. Back on cellular at once,
#     tries spaced out (10, 20, 40, 60, 60... min), one alert only
fresh(rejoin=False, ap_scan=W.JOINABLE); minutes(3.5)
assert fo.active and "Can't join" in notes[-1][1]
start, tries, idle = world["now"], [], 0
for _ in range(6 * 60 * 4):
    before = fo.active; tick()
    if before and not fo.active: tries.append(round((world["now"] - start) / 60))
    idle = 0 if fo.active else idle + 1
    assert idle <= 1, "the feeder should be back on cellular on the next tick"
gaps = [b - a for a, b in zip(tries, tries[1:])]
assert len(gaps) >= 5 and all(want <= g <= want + 1       # it only looks once a minute
                              for g, want in zip(gaps, [10, 20, 40] + [60] * 99)), gaps
assert [k for k, _ in notes] == ["ACT"], notes
world["rejoin"] = True; minutes(61)
assert not fo.active and notes[-1][0] == "FYI" and fo.retry_s == W.RETRY_FIRST_S
print("13 ok: failed hand-backs retry after", gaps, "min with one alert")

# 14. ...but if the router changes meanwhile, try as soon as it is back
fresh(rejoin=False, ap_scan=W.JOINABLE); minutes(3.5 + 40)
assert fo.active and fo.hold_until > world["now"] + 300, "should be waiting"
world.update(rejoin=True, ap_scan=W.GONE); minutes(2.5); world["ap_scan"] = W.JOINABLE; minutes(2.5)
assert not fo.active and notes[-1][0] == "FYI"
print("14 ok: a router restart cuts the wait short")

# 15. the data cap covers the whole outage, across failed hand-backs and a Pi reboot
fresh(rejoin=False, ap_scan=W.JOINABLE)
for _ in range(24 * 60 * 4):
    if fo.active and not fo.capped: world["bytes"] += 100_000
    tick()
used = json.loads((d / "cellular_usage.json").read_text())
assert 50e6 < used["outage_bytes"] < 51e6, used
assert sum("data cap" in t for _, t in notes) == 1
calls.clear(); fo = W.Failover(d, n); minutes(30)
assert not fo.active and ups() == 0, "a reboot must not hand out another 50 MB"
world["wlan"] = W.HOME_CON; tick()
after = json.loads((d / "cellular_usage.json").read_text())
assert after["outage_bytes"] == 0 and after["total_bytes"] == used["total_bytes"]
(d / "cellular_usage.json").write_text('{"total_bytes": 2327268, "updated": 1.0}')   # file from before this change
assert fo._usage() == {"total_bytes": 2327268, "outage_bytes": 0}
print("15 ok: one 50 MB cap per outage; reset only by rejoining")

# 16. 2026-12-12 replayed with net_watchdog: the router stops answering at 14:03 but the Pi
#     only drops off when the watchdog resets the radio. Takeover must beat the reboot,
#     with 90 s to spare for the slow commands (scan, nudge, cellular) that are instant here
import net_watchdog as N
fresh(wlan=W.HOME_CON, visible=W.MISMATCH); w, t0, acts, took = N.Watch(), world["now"], [], None
for i in range(4 * 60):
    tick(); mins = (world["now"] - t0) / 60
    if fo.active and took is None: took = mins
    if i % 2 == 0:
        act = w.observe(world["now"], False, (d / "FAILOVER").exists(), None).action
        if act: acts.append(act)
        if act == "radio_reset": world["wlan"] = None
assert acts == ["radio_reset"], acts
assert took is not None and took + 1.5 < N.REBOOT_MIN, took
print(f"16 ok: 12-12 replay -> on cellular after {took:.1f} min, no reboots")
