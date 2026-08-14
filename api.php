<?php
/*
 * FlightMatrix plugin API endpoints.
 *
 * All endpoints are served under /api/plugin/fpp-FlightMatrix/. PHP function names
 * cannot contain hyphens, so the plugin name is squashed to fppFlightMatrix in the
 * callback names below.
 */

function fppFlightMatrixPluginDir() {
    global $settings;
    return $settings['pluginDirectory'] . '/fpp-FlightMatrix';
}

function fppFlightMatrixStateFile() {
    global $settings;
    return $settings['mediaDirectory'] . '/plugindata/fpp-FlightMatrix-state.json';
}

function fppFlightMatrixPreviewFile() {
    global $settings;
    return $settings['mediaDirectory'] . '/plugindata/fpp-FlightMatrix-preview.png';
}

function fppFlightMatrixLocationLabel() {
    $useFpp = ReadSettingFromFile('UseFppLocation', 'fpp-FlightMatrix');
    if ($useFpp === false || $useFpp === '1' || $useFpp === 1) {
        // Mirrors daemon.py's resolve_location(): FPP's own System Settings
        // location, not the plugin's manual Latitude/Longitude, so the
        // status page shows what is actually in use rather than the
        // (untouched, still-saved) manual values.
        global $settings;
        if (isset($settings['Latitude']) && isset($settings['Longitude']))
            return $settings['Latitude'] . ', ' . $settings['Longitude'] . ' (FPP location)';
        // Fall through to the manual values below if FPP's own location
        // somehow is not set - same fallback resolve_location() uses.
    }

    $zip = ReadSettingFromFile('ZipCode', 'fpp-FlightMatrix');
    $lat = ReadSettingFromFile('Latitude', 'fpp-FlightMatrix');
    $lon = ReadSettingFromFile('Longitude', 'fpp-FlightMatrix');
    $place = ReadSettingFromFile('PlaceLabel', 'fpp-FlightMatrix');

    $label = '';
    if ($place !== false && $place !== '')
        $label = $place;
    if ($zip !== false && $zip !== '')
        $label = $label === '' ? $zip : $label . ' (' . $zip . ')';
    if ($label === '' && $lat !== false && $lon !== false)
        $label = $lat . ', ' . $lon;

    return $label;
}

function getEndpointsfppFlightMatrix() {
    $result = array();

    foreach (array('status', 'start', 'stop', 'restart', 'refresh', 'test', 'preview') as $ep) {
        array_push($result, array(
            'method' => 'GET',
            'endpoint' => $ep,
            'callback' => 'fppFlightMatrix' . ucfirst($ep)));
    }

    array_push($result, array(
        'method' => 'GET',
        'endpoint' => 'geocode/:code',
        'callback' => 'fppFlightMatrixGeocode'));

    return $result;
}

/**
 * GET /api/plugin/fpp-FlightMatrix/geocode/:code
 *
 * Resolves a postal code to a latitude and longitude and stores the result in
 * the plugin settings. The lookup itself lives in flightmatrix/geocode.py so there
 * is one implementation rather than one here and one in Python.
 */
function fppFlightMatrixGeocode() {
    $code = params('code');
    $country = ReadSettingFromFile('Country', 'fpp-FlightMatrix');
    if ($country === false || $country === '')
        $country = 'us';

    $script = fppFlightMatrixPluginDir() . '/scripts/flightmatrixctl.sh';
    $output = array();
    $rc = 0;
    exec(escapeshellarg($script) . ' geocode ' . escapeshellarg($code) . ' '
         . escapeshellarg($country) . ' 2>&1', $output, $rc);

    $decoded = json_decode(implode("\n", $output), true);
    if (!is_array($decoded) || !isset($decoded['status'])) {
        return json(array('status' => 'error',
                          'message' => 'Lookup failed: ' . implode(' ', $output)));
    }

    if ($decoded['status'] === 'OK') {
        // Persist so the daemon never has to geocode at runtime.
        WriteSettingToFile('Latitude', $decoded['latitude'], 'fpp-FlightMatrix');
        WriteSettingToFile('Longitude', $decoded['longitude'], 'fpp-FlightMatrix');
        WriteSettingToFile('ZipCode', $decoded['postal_code'], 'fpp-FlightMatrix');
        WriteSettingToFile('PlaceLabel', $decoded['label'], 'fpp-FlightMatrix');
    }

    return json($decoded);
}

// GET /api/plugin/fpp-FlightMatrix/status
function fppFlightMatrixStatus() {
    // ReadSettingFromFile returns false for an unset key or a missing settings
    // file, which would surface in the UI as the literal string "false".
    $model = ReadSettingFromFile('OverlayModel', 'fpp-FlightMatrix');
    $cap = ReadSettingFromFile('AeroApiDailyCap', 'fpp-FlightMatrix');

    $result = array(
        'running' => false,
        'pid' => 0,
        'overlay_model' => $model === false ? '' : $model,
        'flight' => '',
        'distance' => '',
        'location' => fppFlightMatrixLocationLabel(),
        'last_poll' => '',
        'token_expires' => '',
        'aero_queries_today' => 0,
        'aero_daily_cap' => $cap === false ? 0 : intval($cap),
        'last_error' => ''
    );

    $stateFile = fppFlightMatrixStateFile();
    if (file_exists($stateFile)) {
        $state = json_decode(file_get_contents($stateFile), true);
        if (is_array($state))
            $result = array_merge($result, $state);
    }

    // The state file records what the daemon last wrote; confirm the process is
    // actually alive rather than trusting a stale file.
    $result['running'] = false;
    if (!empty($result['pid']) && file_exists('/proc/' . intval($result['pid'])))
        $result['running'] = true;

    return json($result);
}

function fppFlightMatrixRunControl($action) {
    $script = fppFlightMatrixPluginDir() . '/scripts/flightmatrixctl.sh';
    $output = array();
    $rc = 0;
    exec(escapeshellarg($script) . ' ' . escapeshellarg($action) . ' 2>&1', $output, $rc);

    return json(array(
        'status' => $rc === 0 ? 'OK' : 'ERROR',
        'action' => $action,
        'message' => implode("\n", $output)
    ));
}

// GET /api/plugin/fpp-FlightMatrix/start
function fppFlightMatrixStart() { return fppFlightMatrixRunControl('start'); }

// GET /api/plugin/fpp-FlightMatrix/stop
function fppFlightMatrixStop() { return fppFlightMatrixRunControl('stop'); }

// GET /api/plugin/fpp-FlightMatrix/restart
function fppFlightMatrixRestart() { return fppFlightMatrixRunControl('restart'); }

/**
 * GET /api/plugin/fpp-FlightMatrix/refresh
 *
 * Forces an immediate OpenSky poll and drops whatever aircraft is currently
 * being shown, so the panel picks up whatever is nearest right now instead of
 * waiting on the normal poll interval and the selector's sticky hold (see
 * selector.py's SWITCH_MARGIN_KM) - a lightweight "show me something else"
 * for the status page, unlike Restart, which tears down and relaunches the
 * whole daemon process. Sends SIGUSR1 to the running daemon; does nothing
 * (not an error) if it is not running at all.
 */
function fppFlightMatrixRefresh() { return fppFlightMatrixRunControl('refresh'); }

// GET /api/plugin/fpp-FlightMatrix/test
function fppFlightMatrixTest() { return fppFlightMatrixRunControl('test'); }

/**
 * GET /api/plugin/fpp-FlightMatrix/preview
 *
 * A live PNG snapshot of the daemon's in-memory frame buffer - exactly what it
 * just rendered and is about to (or just did) push to the real overlay model,
 * written to disk by FlightMatrix::_write_preview() every render tick (throttled -
 * see PREVIEW_INTERVAL_SEC in daemon.py). Not a read-back from the overlay model
 * itself, so this keeps working even for an idle-mode "release" panel handed back
 * to something else.
 *
 * 404s via render_file() if the daemon has never rendered a frame yet (or was
 * stopped, which deletes this file on the way out) - status.php's JS treats
 * that the same as "no preview available" rather than a broken image.
 */
function fppFlightMatrixPreview() {
    return render_file(fppFlightMatrixPreviewFile());
}

?>
