#!/bin/bash
set -e

# fpp-FlightMatrix install script

. ${FPPDIR}/scripts/common

PLUGIN_DIR="${PLUGINDIR}/fpp-FlightMatrix"

# FPP 10+ installs pluginInfo.json "dependencies" for us. On FPP 9 that block is
# ignored, so install requests here. The renderer is stdlib-only on purpose, so
# this is the plugin's single dependency, and apt avoids pip fighting the system
# Python on a BeagleBone.
if ! python3 -c "import requests" >/dev/null 2>&1; then
    apt-get update
    apt-get install -y python3-requests
fi

mkdir -p "${MEDIADIR}/plugindata"
mkdir -p "${MEDIADIR}/plugindata/fpp-FlightMatrix-cache"
mkdir -p "${MEDIADIR}/plugindata/fpp-FlightMatrix-cache/airline_logos"

chmod +x "${PLUGIN_DIR}/scripts/"*.sh
chmod +x "${PLUGIN_DIR}/commands/"*.sh

# commands/descriptions.json is only read by fppd at its own startup
# (PluginManager::loadUserPlugins), so the FlightMatrix Start/Stop commands stay
# invisible to playlists and schedules until fppd restarts.
setSetting restartFlag 1

echo "fpp-FlightMatrix installed. Create a Pixel Overlay Model for your panel, then"
echo "configure the plugin under Content Setup > FlightMatrix - Setup."
if ! python3 -c "import PIL" >/dev/null 2>&1; then
    echo "Optional: apt-get install -y python3-pil (or pip install Pillow) enables"
    echo "real downloaded airline logos - skip it and every flight just shows no mark."
fi
