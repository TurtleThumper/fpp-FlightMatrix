#!/bin/sh

# fppd is up. Start the daemon only if the user asked for it to autostart, so a
# reboot does not silently take the panel away from whatever else is scheduled.

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
AUTOSTART="$(grep -s '^AutoStart *=' "${MEDIADIR:-/home/fpp/media}/config/plugin.fpp-FlightMatrix" | cut -d= -f2- | tr -d ' "')"

if [ "$AUTOSTART" = "1" ]; then
    # Background it: postStart must return quickly, and the daemon waits on the
    # overlay model existing which can take a moment right after fppd starts.
    ( sleep 5; "${PLUGIN_DIR}/scripts/flightmatrixctl.sh" start ) >/dev/null 2>&1 &
fi

exit 0
