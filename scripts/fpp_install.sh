#!/bin/bash
set -e

# fpp-FlightMatrix install script. Also runs on every update and reinstall.
# FPP has already installed python3-requests from pluginInfo.json by now.

. ${FPPDIR}/scripts/common
export MEDIADIR LOGDIR

PLUGIN_DIR="${PLUGINDIR}/fpp-FlightMatrix"
CTL="${PLUGIN_DIR}/scripts/flightmatrixctl.sh"
DATA_DIR="${MEDIADIR}/plugindata/fpp-FlightMatrix"

chmod +x "${PLUGIN_DIR}/scripts/"*.sh "${PLUGIN_DIR}/commands/"*.sh "${PLUGIN_DIR}/callbacks.sh"

# An update leaves the old code running. Stop it, then start the new code below.
# Versions before 1.4.0 kept their pid file directly in plugindata.
WAS_RUNNING=""
for PIDFILE in "${DATA_DIR}/daemon.pid" "${MEDIADIR}/plugindata/fpp-FlightMatrix.pid" "${DATA_DIR}/test.pid"; do
    PID="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [ -n "$PID" ] && grep -q flightmatrix "/proc/$PID/cmdline" 2>/dev/null; then
        [ "$PIDFILE" = "${DATA_DIR}/test.pid" ] || WAS_RUNNING=1
        kill "$PID" 2>/dev/null || true
        for _ in $(seq 1 20); do
            [ -d "/proc/$PID" ] || break
            sleep 0.5
        done
    fi
done

# The first half of a Reinstall stopped it, and left this to say so.
if [ -e "${DATA_DIR}/start-after-reinstall" ]; then
    rm -f "${DATA_DIR}/start-after-reinstall"
    WAS_RUNNING=1
fi

# Creates the data folder and brings over anything an older version left behind.
( cd "$PLUGIN_DIR" && python3 -m flightmatrix.migrate )

if [ -n "$WAS_RUNNING" ]; then
    "$CTL" start
fi

echo "fpp-FlightMatrix installed. Set it up under Content Setup > FlightMatrix - Setup."
