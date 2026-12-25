#!/bin/sh

# FPP only loads a plugin's commands without an fppd restart when it has a
# callbacks script that asks for something. This asks for lifecycle events and
# does nothing with them.

[ "$1" = "--list" ] && echo "lifecycle"
exit 0
