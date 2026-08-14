#!/bin/bash
#
# FlightMatrix daemon control. Everything that starts, stops or pokes the daemon
# goes through here so the PHP API, the FPP commands and the lifecycle hooks all
# behave the same way.
#
# Usage: flightmatrixctl.sh {start|stop|restart|refresh|status|test}

. ${FPPDIR:-/opt/fpp}/scripts/common

PLUGIN_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PIDFILE="${MEDIADIR}/plugindata/fpp-FlightMatrix.pid"
LOGFILE="${LOGDIR}/plugin-fpp-FlightMatrix.log"
PYTHON="$(command -v python3 || echo /usr/bin/python3)"

# The daemon writes into fppd's shared-memory overlay buffer, which fppd creates
# as root. An external writer therefore has to be root too, or os.open() on
# /dev/shm/FPP-Model-Overlay-Buffer-* gets EACCES. The web UI launches this
# script as the (non-root) web user, so re-run privileged bits under sudo when
# we are not already root. FPP images give the fpp user passwordless sudo.
SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo -n"
fi

mkdir -p "${MEDIADIR}/plugindata"

is_running() {
    [ -f "$PIDFILE" ] || return 1
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    [ -d "/proc/$pid" ] || return 1
    # Guard against a recycled pid belonging to something else entirely.
    grep -q flightmatrix "/proc/$pid/cmdline" 2>/dev/null
}

do_start() {
    if is_running; then
        echo "FlightMatrix already running (pid $(cat "$PIDFILE"))"
        return 0
    fi
    cd "$PLUGIN_DIR" || exit 1
    # Launch under sudo so the daemon runs as root (it writes fppd's shared
    # memory). The daemon writes its OWN pid file once running - do not try to
    # capture the pid from here, because $! of a backgrounded compound is the
    # subshell, not python. Clear any stale pid file first, then wait for the
    # daemon to publish its real pid.
    $SUDO rm -f "$PIDFILE"
    $SUDO bash -c "cd '$PLUGIN_DIR' && nohup '$PYTHON' -m flightmatrix.daemon >> '$LOGFILE' 2>&1 &"
    for _ in $(seq 1 10); do
        is_running && break
        sleep 0.5
    done
    if is_running; then
        echo "FlightMatrix started (pid $(cat "$PIDFILE"))"
    else
        echo "FlightMatrix failed to start, see $LOGFILE"
        tail -n 20 "$LOGFILE"
        return 1
    fi
}

do_stop() {
    if ! is_running; then
        rm -f "$PIDFILE"
        echo "FlightMatrix not running"
        return 0
    fi
    local pid
    pid="$(cat "$PIDFILE")"
    # The daemon runs as root, so signalling it needs sudo from the web user.
    $SUDO kill "$pid" 2>/dev/null
    # The daemon traps SIGTERM so it can release the overlay model before exiting.
    for _ in $(seq 1 20); do
        [ -d "/proc/$pid" ] || break
        sleep 0.25
    done
    [ -d "/proc/$pid" ] && $SUDO kill -9 "$pid" 2>/dev/null
    $SUDO rm -f "$PIDFILE"
    echo "FlightMatrix stopped"
}

do_refresh() {
    if ! is_running; then
        echo "FlightMatrix not running"
        return 1
    fi
    local pid
    pid="$(cat "$PIDFILE")"
    # The daemon traps SIGUSR1 to force an immediate poll and drop whatever
    # it is currently showing, rather than waiting on the normal poll
    # interval and the selector's sticky hold (see selector.py).
    $SUDO kill -USR1 "$pid" 2>/dev/null
    echo "Refresh requested"
}

case "$1" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_stop; do_start ;;
    refresh) do_refresh ;;
    status)
        if is_running; then
            echo "running (pid $(cat "$PIDFILE"))"
        else
            echo "stopped"
        fi
        ;;
    test)
        # Also writes the overlay buffer, so it needs root like the daemon.
        cd "$PLUGIN_DIR" || exit 1
        $SUDO "$PYTHON" -m flightmatrix.render --test-pattern 2>&1
        ;;
    geocode)
        # Prints JSON on stdout; the plugin API endpoint parses it.
        cd "$PLUGIN_DIR" || exit 1
        "$PYTHON" -m flightmatrix.geocode "$2" "${3:-us}"
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|refresh|status|test|geocode <postal-code> [country]}"
        exit 1
        ;;
esac
