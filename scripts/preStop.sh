#!/bin/sh

# fppd is going down. Stop the daemon so it releases the overlay model cleanly
# rather than being killed mid-frame with the model still enabled.

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
[ -x "${PLUGIN_DIR}/scripts/flightmatrixctl.sh" ] && "${PLUGIN_DIR}/scripts/flightmatrixctl.sh" stop
exit 0
