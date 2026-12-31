#!/bin/bash

# fpp-FlightMatrix uninstall script. Safe to run more than once.

. ${FPPDIR}/scripts/common

DATA_DIR="${MEDIADIR}/plugindata/fpp-FlightMatrix"

# Stop one program and wait for it: its files are about to go, so let it release the
# panel first. Fails if it was not running.
stop_and_wait() {
    local pid
    pid="$(cat "$1" 2>/dev/null)"
    rm -f "$1"
    [ -n "$pid" ] && grep -q flightmatrix "/proc/$pid/cmdline" 2>/dev/null || return 1
    kill "$pid" 2>/dev/null
    for _ in $(seq 1 20); do
        [ -d "/proc/$pid" ] || return 0
        sleep 0.5
    done
    grep -q flightmatrix "/proc/$pid/cmdline" 2>/dev/null && kill -9 "$pid" 2>/dev/null
    return 0
}

WAS_RUNNING=""
stop_and_wait "${DATA_DIR}/daemon.pid" && WAS_RUNNING=1
stop_and_wait "${DATA_DIR}/test.pid"
rm -rf /dev/shm/fpp-FlightMatrix

# FPP 10.4 and later say when this is half of a Reinstall. Keep the settings, keys
# and saved flights then; any other time, leave nothing behind.
if [ "${FPP_PLUGIN_REINSTALL:-0}" = "1" ]; then
    # The install script starts it again if it finds this.
    [ -n "$WAS_RUNNING" ] && touch "${DATA_DIR}/start-after-reinstall"
else
    rm -rf "$DATA_DIR"
    rm -f "${MEDIADIR}/config/plugin.fpp-FlightMatrix"
    rm -f "${LOGDIR}/plugin-fpp-FlightMatrix.log"*
    echo "fpp-FlightMatrix removed, with its settings, keys and saved flights."
fi

exit 0
