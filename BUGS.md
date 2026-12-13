# Riko — known bugs

What we know is broken, most serious first within each group. Evidence and test details
live in TESTS.md and riko-findings.md. When something is fixed or worked around, say how
and when rather than deleting it.

---

## Feeder firmware (1.0.1-0014) — we can only work around these

Seen on 1.0.1-0007 or earlier. 1.0.1-0014 (installed 2026-12-03) is not known to fix any
of them; see riko-findings.md for what it added.

1. **It skips the first scheduled meal after switching to battery.** Left alone, it has
   skipped 7 of 8 first meals since September (09-09, 09-10, 09-16, 09-26, 11-09 15:55 and
   19:55, 11-12 21:55). Each time it wakes 7-8 minutes before the slot, reports IDLE for
   ~25-60 s and sleeps again, with no ledger record at all, not even a failure. Later
   meals on battery do run on their own (11-09 17:55 and 21:55).
   *Cause still unknown.* Ruled out: a wrong clock alone (11-09 19:47 woke 50 s off and
   skipped) and a clock sync at the wake (11-12 21:55: synced at once, still skipped).
   The two first meals it did attempt itself both followed something bigger: a reboot
   35 min earlier (11-12 19:55, ran on time) and a real 15-minute clock correction at the
   wake (11-11 13:55, tried 36 s later). Current hypothesis: it re-reads its schedule only
   after a reboot or a real clock jump. Untested: a cut that starts during the 10-minute
   prep, or within a few minutes of the slot.
   *Worked around (monitor):* the rescue feed at the wake (proven live 11-11 13:55), and
   the SwitchBot press at slot + 1 min when the meal is still owed and the feeder is asleep
   (wake proven live 11-12; on since then, RIKO_SWITCHBOT=on). A meal is never doubled up:
   the feeder's own late attempt is refused "busy" and logged as a duplicate (#13).
   Details: TESTS.md, Answered, "Does the feeder work on battery?".
2. **Its clock is unreliable across power changes.** On battery it gains ~1 min per hour
   asleep (+101 s and +107 s after ~1 h 40 m on 11-09) and once jumped 80 min ahead
   (11-09 15:47); another wake read 15 min slow (11-11 13:47). Short unplugs in Sept/Oct
   left it 20-30 min slow, and it never corrected itself. Back on wall power it holds
   time well. A wrong clock shifts every meal, and a jump past a slot loses that meal.
   Not the cause of the first-meal skip on its own (#1).
   *Worked around (monitor):* the clock keeper syncs it when it drifts on wall power
   without repeating a meal (#11), and on battery the clock is checked at the switch and
   at every wake (`_battery_clock`), synced only when it is actually off - a sync with
   nothing to fix does nothing (11-12 21:55).
3. **Grinder jams (code 13) never clear by themselves.** After 10 minutes it gives up and
   serves a partial meal. Pause + resume does not clear one (0 of 10, 11-05), and each
   resume restarts the 10-minute timer. Mostly the duck food (~2.7 a day; chicken none).
4. **A jam-delayed meal can come out short on water.** When the soak timer runs out it
   serves wherever it is in the meal (5 g + 21 g instead of 5 + 35 on 11-05).
5. **The ledger under-reports what is served.** Meals land 2-5 g over the record, mostly
   water dripping after each dose. Ledger times are the feeder's own clock.
6. **On battery it cannot be reached between meals.** Remote feeds and schedule edits fail
   while it sleeps (error 20056); the app says remote manual feeding is unavailable.
7. **A feed with no bowl hangs in "preparing"** until feedCtrl END. Seen on the old
   firmware, not rechecked on 0007.
8. **Lifting the bowl cancels that meal's eat record.**
9. **The app resets an edited meal to a 1:5 food:water ratio.** Write schedules through
   the API (riko.Schedule) instead.
10. **A security issue in Neakasa's cloud API.** Details are kept out of this public repo.

## Monitor / Pi

11. **The clock keeper can hold off a needed sync,** thinking it would repeat a meal that in
    fact already passed with no record (11-09 15:55). In an outage that leaves the clock
    wrong for up to an hour.
    *Fixed 2026-11-11: a fast clock is synced anyway when the meal has no record.*
12. **No alert when the feeder goes on battery.** Only the Pi's own UPS is watched, so a
    knocked-out feeder plug goes unnoticed until a meal is missed.
    *Fixed 2026-11-11: "Feeder is on battery" / "back on wall power" alerts.*
13. **No rescue for a skipped battery meal.** The missed-meal check only alerts, and the
    30 s pass is too slow to catch the 23-59 s wake.
    *Built 2026-11-11, not yet proven live: fast cloud-status poll near meals on battery,
    feed sent when it wakes idle; a button press before the next meal's prep is the second
    chance, then the meal is dropped (never doubled up); clock checked at the switch and
    every wake. Next: a hands-off unplug test, then a SwitchBot press as the fallback.*
    *Proven live 2026-11-11 13:55: woke 13:47:23, clock synced, meal sent 13:47:31, served
    13:52:46, no help. Side effect, still open: the feeder's own attempt at that meal
    (13:48:00) was rejected "device busy" and raised a false urgent "Feed failed" alert.*
    *SwitchBot fallback built 2026-11-11 (off until tested on battery): presses the feed
    button at slot + 1 min when the meal is still owed and the feeder is asleep.*
    *2026-11-12: the SwitchBot wake proven live on battery (awake 20 s after the command,
    ~37 s up); turned on in the monitor (RIKO_SWITCHBOT=on). The false "device busy"
    alert fixed: a refusal "busy (FoodPreparing/FoodDelivering)" with another feed served
    within 15 min, or the feeder preparing/serving right now, is a "duplicate turned away"
    note; with no other meal in sight it is still a "Feed failed" alert (tests/test_busy.py).*
14. **A manual feed can hide a missed meal.** The missed-meal check counts any feed within
    ~11 minutes of the slot as that meal's record (how the 11-09 15:55 miss went unalerted).
    The reverse is fixed (2026-11-11): a meal the monitor saw preparing or serving isn't
    reported missed while its ledger record is late (battery meals may upload late).
    *Fixed 2026-11-12: only the meal's own (auto) record counts; a manual feed near the
    slot turns the alert into a note ("a manual feed covered it"), and a water-only one
    doesn't count at all.*
15. **The water top-up can only add water after serving,** and not once he is eating. By
    design, but a jam-delayed meal can still end up under-soaked.
16. **The monitor doesn't know firmware 0007's error code 63** ("cat interference –
    weighing"); it would report it as unknown.
    *Fixed 2026-11-12: codes 15, 63 and 72 (cat interference) are now named.*
17. **Deploy drift on the Pi.** ~/riko is an old git checkout updated by copying files, so
    stale files linger (an outdated tests/test_topup.py failed on 11-05).
    *Fixed 2026-11-12: ~/riko is now a clean checkout of origin/main, updated only by
    deploy.sh (fetch, run the tests in a scratch worktree, fast-forward if they pass,
    say whether to restart). ~/riko-stage is retired.*
18. **The Pi's UPS lasts ~2 hours** and its low-battery safe-idle path has never run on the
    real Pi. The feeder's battery outlasts the Pi.
19. **The Pi keeps only about a day of system logs** (on 11-11 the oldest monitor entry was
    11-10 21:47), so incidents have to be read within a day; riko_capture/pushes.jsonl and
    monitor.db are the long-term record.
    *Fixed 2026-11-12: the journal is on disk now (Pi OS keeps it in RAM by default),
    capped at 250 MB with 1 GB kept free: /etc/systemd/journald.conf.d/50-riko-persistent.conf.
    About a month at ~8 MB/day; it survives reboots.*
20. **Cellular "relay" mode (router up, internet down) failed its live test** and is off,
    so that case isn't covered.
23. **The Pi's built-in Wi-Fi chip hangs** ("mmc1: Controller never released inhibit
    bit(s)", brcmfmac "-5"). 12-05 00:04 the hardware watchdog rebooted it; 12-06 22:49
    the rest of the Pi kept running and it sat offline ~11 hours until a power cycle.
    *Mitigated 2026-12-07: net_watchdog.py (netwatch-setup.sh) resets the radio after
    3 min without the router and reboots after 8. Still open: why the chip hangs; a USB
    Wi-Fi adapter would sidestep it.*
24. **Home Wi-Fi on the air but not joinable: no takeover.** On 12-12 about 14:03 the router
    started sending `LFYTT-iot` with no password. The Pi and the feeder refused it, but the
    failover only looked for the name, so both sat offline for 9.5 hours while
    net_watchdog.py rebooted the Pi every hour. Why the router dropped the password is
    unknown.
    *Fix written 2026-12-12, not deployed or proven live: wifi_failover.py takes over after
    2 min off the home Wi-Fi even if the name is there, says why in the alert, and goes back
    only to a network with a WPA/WPA2 password (tests/test_failover.py 10-16). Unknown:
    whether the feeder picks the Pi's hotspot while the router's open or wrong-password
    network with the same name is also on the air.*

## Housekeeping

21. **Rename the ntfy topic to something unguessable.** Anyone who knows a topic can read
    its alerts or send fake ones.
22. **Change the Neakasa account password.** It was exposed during setup.
