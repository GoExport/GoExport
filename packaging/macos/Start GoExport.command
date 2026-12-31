#!/bin/bash
# Double-click launcher: checks the Mac, clears the download quarantine from
# this folder, asks for the OBS password and opens the GUI.
cd "$(dirname "$0")" || exit 1

major=$(sw_vers -productVersion | cut -d. -f1)
if [ "$major" -lt 13 ]; then
  echo "This Mac runs macOS $(sw_vers -productVersion)."
  echo "GoExport needs macOS 13 (Ventura) or newer to record a movie's sound."
  echo "See if Software Update offers macOS 13. If it doesn't, this Mac can't run GoExport."
  read -r -p "Press Return to close."
  exit 1
fi

xattr -dr com.apple.quarantine . 2>/dev/null

if ! pgrep -xq OBS; then
  echo "OBS Studio isn't running. Open it, then come back here."
  read -r -p "Press Return when OBS is open."
fi

echo "Type the OBS WebSocket password (it stays hidden), then press Return."
read -r -s -p "Password: " GOEXPORT_OBS_PASSWORD
echo
export GOEXPORT_OBS_PASSWORD
echo "Starting GoExport. Keep this window open while you use it."
exec ./GoExport-GUI
