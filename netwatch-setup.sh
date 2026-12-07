#!/bin/bash
# netwatch-setup.sh — install the network watchdog (net_watchdog.py), which gets the
# Pi back online when its built-in Wi-Fi chip hangs: radio off/on after 3 minutes
# without the router, a reboot after 8 (at most once an hour). Safe to re-run.
#
#   sudo ./netwatch-setup.sh
#
# Kill switch: touch riko_state/DISABLE_NETWATCH. Remove: sudo systemctl disable --now riko-netwatch
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
RIKO_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "[1/2] Wi-Fi power saving off (NetworkManager)"
cat > /etc/NetworkManager/conf.d/wifi-powersave-off.conf <<EOF
[connection]
wifi.powersave = 2
EOF

echo "[2/2] riko-netwatch service"
cat > /etc/systemd/system/riko-netwatch.service <<EOF
[Unit]
Description=Riko network watchdog (recovers a hung Wi-Fi chip)
After=NetworkManager.service

[Service]
User=root
WorkingDirectory=$RIKO_DIR
EnvironmentFile=$RIKO_DIR/.env
ExecStart=$RIKO_DIR/.venv/bin/python3 net_watchdog.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now riko-netwatch
sleep 2
systemctl --no-pager --lines=3 status riko-netwatch | sed -n 1,3p
"$RIKO_DIR/.venv/bin/python3" "$RIKO_DIR/net_watchdog.py" --check
