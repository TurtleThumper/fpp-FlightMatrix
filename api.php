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

function fppFlightMatrixLocationLabel() {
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

    foreach (array('status', 'start', 'stop', 'restart', 'test') as $ep) {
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
        'overlay_model' => in_array($model, array(false, '', '-- none --'), true) ? 'LED Panels' : $model,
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

// GET /api/plugin/fpp-FlightMatrix/test
function fppFlightMatrixTest() { return fppFlightMatrixRunControl('test'); }

?>
