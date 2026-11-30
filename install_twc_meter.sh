#!/bin/bash
# Runs twc_meter.py as two macOS launchd daemons: the logger ("run") and the
# dashboard ("serve"). They start at boot (no login needed), restart if they
# ever stop, and aren't subject to macOS Local Network privacy blocks the way
# login-time background apps can be.
#
#   bash install_twc_meter.sh             install or reinstall (asks for your Mac password)
#   bash install_twc_meter.sh uninstall   stop and remove both services (keeps your data)
set -euo pipefail

PREFIX="${TWC_LAUNCHD_PREFIX:-local.twc-meter}"
DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_AS="$(id -un)"

uninstall() {
  for label in "$PREFIX" "$PREFIX-dashboard"; do
    sudo launchctl bootout "system/$label" 2>/dev/null || true
    sudo rm -f "/Library/LaunchDaemons/$label.plist"
  done
}

if [[ "${1:-}" == "uninstall" ]]; then
  uninstall
  echo "Removed $PREFIX and $PREFIX-dashboard. Your data in $DIR is untouched."
  exit 0
fi

[[ -f "$DIR/twc_meter.py" ]] || { echo "twc_meter.py not found in $DIR."; exit 1; }
[[ -f "$DIR/settings.json" ]] || { echo "Create $DIR/settings.json first (copy settings.example.json)."; exit 1; }
command -v python3 >/dev/null || { echo "python3 not found."; exit 1; }
# Use the real interpreter path, not the /usr/bin shim, so it works outside Terminal.
PY="$(python3 -c 'import sys, zoneinfo; print(sys.executable)' 2>/dev/null)" \
  || { echo "python3 must be version 3.9 or newer."; exit 1; }

install_daemon() {  # label, command, log file
  local label="$1" cmd="$2" log="$3" tmp
  tmp="$(mktemp)"
  cat > "$tmp" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>UserName</key><string>$RUN_AS</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$DIR/twc_meter.py</string>
    <string>$cmd</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>$HOME</string>
    <key>TWC_DATA_DIR</key><string>$DIR</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$log</string>
  <key>StandardErrorPath</key><string>$log</string>
</dict>
</plist>
EOF
  plutil -lint "$tmp" >/dev/null
  touch "$log"
  sudo launchctl bootout "system/$label" 2>/dev/null || true
  sudo install -o root -g wheel -m 644 "$tmp" "/Library/LaunchDaemons/$label.plist"
  rm -f "$tmp"
  sudo launchctl bootstrap system "/Library/LaunchDaemons/$label.plist"
}

echo "Installing $PREFIX and $PREFIX-dashboard (your Mac password is needed once)..."
install_daemon "$PREFIX" run "$DIR/twc-meter.log"
install_daemon "$PREFIX-dashboard" serve "$DIR/twc-dashboard.log"

echo "Started. First readings in ~30 seconds:"
sleep 30
tail -n 15 "$DIR/twc-meter.log"
cat <<EOF

Dashboard:      http://localhost:4080/
Watch live:     tail -f $DIR/twc-meter.log
Monthly report: python3 $DIR/twc_meter.py report
Restart:        sudo launchctl kickstart -k system/$PREFIX
                sudo launchctl kickstart -k system/$PREFIX-dashboard
Remove:         bash $DIR/install_twc_meter.sh uninstall
EOF
