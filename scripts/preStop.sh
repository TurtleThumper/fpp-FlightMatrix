#!/bin/sh

# fppd is going down. Tell the daemon to release the panel; this does not wait.

"$(cd "$(dirname "$0")/.." && pwd)/scripts/flightmatrixctl.sh" stop
exit 0
