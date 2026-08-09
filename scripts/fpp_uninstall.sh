#!/bin/bash

# fpp-FlightMatrix uninstall script. Safe to run more than once.

. ${FPPDIR}/scripts/common

PLUGIN_DIR="${PLUGINDIR}/fpp-FlightMatrix"

[ -x "${PLUGIN_DIR}/scripts/flightmatrixctl.sh" ] && "${PLUGIN_DIR}/scripts/flightmatrixctl.sh" stop

rm -f "${MEDIADIR}/plugindata/fpp-FlightMatrix.pid"
rm -f "${MEDIADIR}/plugindata/fpp-FlightMatrix-state.json"

# Leave the AeroAPI cache alone. It costs real money to rebuild and the plugin
# may well be reinstalled; delete it by hand if you actually want it gone.
echo "fpp-FlightMatrix removed. AeroAPI cache left at ${MEDIADIR}/plugindata/fpp-FlightMatrix-cache"

setSetting restartFlag 1
