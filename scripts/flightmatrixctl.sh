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
# Must run as root, which is how fppd runs commands and hooks: the panel's
# shared-memory buffer belongs to root.
#
# Usage: flightmatrixctl.sh {start|stop|restart|status|test}

. ${FPPDIR:-/opt/fpp}/scripts/common
export MEDIADIR LOGDIR

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DATA_DIR="${MEDIADIR}/plugindata/fpp-FlightMatrix"
PIDFILE="${DATA_DIR}/daemon.pid"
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

need_root() {
    if [ "$(id -u)" -ne 0 ]; then
        echo "This has to run as root. Use the FlightMatrix commands in FPP instead."
        exit 1
    fi
}

do_start() {
    if is_running; then
        echo "FlightMatrix already running (pid $(cat "$PIDFILE"))"
        return 0
    fi
    cd "$PLUGIN_DIR" || exit 1
    mkdir -p "$DATA_DIR"
    # exec keeps the pid, so the one written here is the daemon's. The daemon
    # opens its own log; this redirect only catches a crash before it does.
    PIDFILE="$PIDFILE" PYTHON="$PYTHON" setsid bash -c \
        'echo $$ > "$PIDFILE"; exec "$PYTHON" -m flightmatrix.daemon' \
        < /dev/null >> "$LOGFILE" 2>&1 &
    echo "FlightMatrix starting"
}

do_stop() {
    if ! is_running; then
        rm -f "$PIDFILE"
        echo "FlightMatrix not running"
        return 0
    fi
    local pid
    pid="$(cat "$PIDFILE")"
    rm -f "$PIDFILE"
    # The daemon catches this and releases the overlay model before exiting.
    kill "$pid" 2>/dev/null
    (
        for _ in $(seq 1 "$STOP_GRACE_SEC"); do
            sleep 1
            is_flightmatrix "$pid" || exit 0
        done
        kill -9 "$pid" 2>/dev/null
    ) < /dev/null > /dev/null 2>&1 &
    echo "FlightMatrix stopping"
}

do_test() {
    # The pattern stays up until something else draws, so flights have to stop.
    do_stop
    cd "$PLUGIN_DIR" || exit 1
    setsid "$PYTHON" -m flightmatrix.render --test-pattern \
        < /dev/null >> "$LOGFILE" 2>&1 &
    echo "Test pattern on its way"
}

case "$1" in
    start)   need_root; do_start ;;
    stop)    need_root; do_stop ;;
    restart) need_root; do_stop; do_start ;;
    test)    need_root; do_test ;;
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
