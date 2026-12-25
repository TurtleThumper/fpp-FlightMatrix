#!/bin/bash

# fpp-FlightMatrix uninstall script. Safe to run more than once.

. ${FPPDIR}/scripts/common

DATA_DIR="${MEDIADIR}/plugindata/fpp-FlightMatrix"
PID="$(cat "${DATA_DIR}/daemon.pid" 2>/dev/null)"

if [ -n "$PID" ] && grep -q flightmatrix "/proc/$PID/cmdline" 2>/dev/null; then
    kill "$PID" 2>/dev/null
    # Its files are about to go, so let it release the panel first.
    for _ in $(seq 1 20); do
        [ -d "/proc/$PID" ] || break
        sleep 0.5
    done
    grep -q flightmatrix "/proc/$PID/cmdline" 2>/dev/null && kill -9 "$PID" 2>/dev/null
fi
rm -f "${DATA_DIR}/daemon.pid" "${DATA_DIR}/state.json"

# FPP 10.4 and later say when this is half of a Reinstall. Keep the settings, keys
# and saved flights then; any other time, leave nothing behind.
if [ "${FPP_PLUGIN_REINSTALL:-0}" != "1" ]; then
    rm -rf "$DATA_DIR"
    rm -f "${MEDIADIR}/config/plugin.fpp-FlightMatrix"
    rm -f "${LOGDIR}/plugin-fpp-FlightMatrix.log"*
    echo "fpp-FlightMatrix removed, with its settings, keys and saved flights."
fi

exit 0
