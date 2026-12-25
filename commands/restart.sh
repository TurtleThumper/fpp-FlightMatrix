#!/bin/sh

exec "$(cd "$(dirname "$0")/.." && pwd)/scripts/flightmatrixctl.sh" restart
