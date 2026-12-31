#!/bin/bash
#
# FlightMatrix daemon control. The FPP commands and the lifecycle hooks all come
# through here so they behave the same way.
#
# fppd waits for its commands and hooks to finish, so nothing here waits for the
# daemon: start, stop, restart and test hand the work over and return. The daemon
# and the test pattern take turns through a lock (flightmatrix/turn.py), so a
# restart is safe while the old daemon is still letting go of the panel.
#
# fppd runs commands and hooks as root, but nothing here needs it. The daemon and
# the test pattern run as the fpp user, with no way back to root through sudo.
#
# Usage: flightmatrixctl.sh {start|stop|restart|status|test}

. ${FPPDIR:-/opt/fpp}/scripts/common
export MEDIADIR LOGDIR

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DATA_DIR="${MEDIADIR}/plugindata/fpp-FlightMatrix"
PIDFILE="${DATA_DIR}/daemon.pid"
TESTPIDFILE="${DATA_DIR}/test.pid"
LOGFILE="${LOGDIR}/plugin-fpp-FlightMatrix.log"
PYTHON="$(command -v python3 || echo /usr/bin/python3)"

# How long a stopping daemon gets to release the panel before it is killed.
STOP_GRACE_SEC=15

is_flightmatrix() {
    # Guard against a recycled pid belonging to something else entirely.
    [ -n "$1" ] && grep -q flightmatrix "/proc/$1/cmdline" 2>/dev/null
}

is_running() {
    is_flightmatrix "$(cat "$PIDFILE" 2>/dev/null)"
}

# Run something as the fpp user, whoever is asking.
as_fpp() {
    if [ "$(id -u)" -eq 0 ]; then
        HOME="$(getent passwd "$FPPUSER" | cut -d: -f6)" setpriv --reuid "$FPPUSER" \
            --regid "$FPPGROUP" --init-groups --no-new-privs "$@"
    else
        "$@"
    fi
}

# The daemon was root up to 1.4.0, and could not now write the files it left.
hand_over_files() {
    as_fpp mkdir -p "$DATA_DIR"
    if [ "$(id -u)" -eq 0 ]; then
        chown -Rh "$FPPUSER:$FPPGROUP" "$DATA_DIR"
        for file in "$LOGFILE"*; do
            [ -e "$file" ] && chown -h "$FPPUSER:$FPPGROUP" "$file"
        done
    fi
}

do_start() {
    if is_running; then
        echo "FlightMatrix already running (pid $(cat "$PIDFILE"))"
        return 0
    fi
    stop_one "$TESTPIDFILE" || true
    cd "$PLUGIN_DIR" || exit 1
    hand_over_files
    # exec keeps the pid, so the one written here is the daemon's. The daemon
    # opens its own log; this redirect only catches a crash before it does.
    export PIDFILE PYTHON LOGFILE
    as_fpp setsid bash -c \
        'exec >> "$LOGFILE" 2>&1; echo $$ > "$PIDFILE"; exec "$PYTHON" -m flightmatrix.daemon' \
        < /dev/null > /dev/null 2>&1 &
    echo "FlightMatrix starting"
}

# Tell the program in a pid file to finish. Fails if it was not running.
stop_one() {
    local pid
    pid="$(cat "$1" 2>/dev/null)"
    rm -f "$1"
    is_flightmatrix "$pid" || return 1
    # The program catches this and releases the overlay model before exiting.
    kill "$pid" 2>/dev/null
    (
        for _ in $(seq 1 "$STOP_GRACE_SEC"); do
            sleep 1
            is_flightmatrix "$pid" || exit 0
        done
        kill -9 "$pid" 2>/dev/null
    ) < /dev/null > /dev/null 2>&1 &
}

do_stop() {
    local stopped=""
    stop_one "$PIDFILE" && stopped=1
    stop_one "$TESTPIDFILE" && stopped=1
    if [ -n "$stopped" ]; then
        echo "FlightMatrix stopping"
    else
        echo "FlightMatrix not running"
    fi
}

do_test() {
    # One thing draws at a time, so flights have to stop. The pattern clears itself
    # after a minute, or when anything here stops it.
    do_stop
    cd "$PLUGIN_DIR" || exit 1
    hand_over_files
    export TESTPIDFILE PYTHON LOGFILE
    as_fpp setsid bash -c \
        'exec >> "$LOGFILE" 2>&1; echo $$ > "$TESTPIDFILE"; exec "$PYTHON" -m flightmatrix.render --test-pattern' \
        < /dev/null > /dev/null 2>&1 &
    echo "Test pattern on its way"
}

case "$1" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_stop; do_start ;;
    test)    do_test ;;
    status)
        if is_running; then
            echo "running (pid $(cat "$PIDFILE"))"
        else
            echo "stopped"
        fi
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|test}"
        exit 1
        ;;
esac
