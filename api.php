<?php
/*
 * FlightMatrix plugin API endpoints, under /api/plugin/fpp-FlightMatrix/.
 *
 * FPP loads this file on every API request, so it only declares functions, all
 * prefixed. Starting and stopping is not here: the pages use FPP's Command API,
 * which runs the plugin's commands as root. Nothing here returns a credential.
 */

function getEndpointsfppFlightMatrix() {
    return array(
        array('method' => 'GET',  'endpoint' => 'status',      'callback' => 'fppFlightMatrixStatus'),
        array('method' => 'POST', 'endpoint' => 'geocode',     'callback' => 'fppFlightMatrixGeocode'),
        array('method' => 'GET',  'endpoint' => 'credentials', 'callback' => 'fppFlightMatrixGetCredentials'),
        array('method' => 'POST', 'endpoint' => 'credentials', 'callback' => 'fppFlightMatrixSetCredentials'),
        array('method' => 'POST', 'endpoint' => 'clearcache',  'callback' => 'fppFlightMatrixClearCache'),
    );
}

function fppFlightMatrixDataDir() {
    global $settings;
    return $settings['mediaDirectory'] . '/plugindata/fpp-FlightMatrix';
}

function fppFlightMatrixError($code, $message) {
    http_response_code($code);
    return json(array('status' => 'error', 'message' => $message));
}

function fppFlightMatrixBody() {
    $body = json_decode(file_get_contents('php://input'), true);
    return is_array($body) ? $body : array();
}

function fppFlightMatrixLocationLabel() {
    $zip = ReadSettingFromFile('ZipCode', 'fpp-FlightMatrix');
    $lat = ReadSettingFromFile('Latitude', 'fpp-FlightMatrix');
    $lon = ReadSettingFromFile('Longitude', 'fpp-FlightMatrix');
    $place = ReadSettingFromFile('PlaceLabel', 'fpp-FlightMatrix');

    if ($lat === false || $lat === '' || $lon === false || $lon === '')
        return 'not set';

    $label = '';
    if ($place !== false && $place !== '')
        $label = $place;
    if ($zip !== false && $zip !== '')
        $label = $label === '' ? $zip : $label . ' (' . $zip . ')';
    return $label === '' ? $lat . ', ' . $lon : $label;
}

// GET status
function fppFlightMatrixStatus() {
    // ReadSettingFromFile returns false for an unset key or a missing settings
    // file, which would surface in the UI as the literal string "false".
    $model = ReadSettingFromFile('OverlayModel', 'fpp-FlightMatrix');
    $cap = ReadSettingFromFile('AeroApiDailyCap', 'fpp-FlightMatrix');

    $result = array(
        'overlay_model' => in_array($model, array(false, '', '-- none --'), true) ? 'LED Panels' : $model,
        'flight' => '',
        'distance' => '',
        'location' => fppFlightMatrixLocationLabel(),
        'last_poll' => '',
        'token_expires' => '',
        'aero_queries_today' => 0,
        'aero_daily_cap' => $cap === false ? 100 : intval($cap),
        'last_error' => ''
    );

    $state = json_decode((string)@file_get_contents(fppFlightMatrixDataDir() . '/state.json'), true);
    if (is_array($state))
        $result = array_merge($result, $state);

    // The state file says what a daemon last wrote. Whether one is running now
    // comes from the process itself.
    $pid = intval(@file_get_contents(fppFlightMatrixDataDir() . '/daemon.pid'));
    $running = $pid > 0
        && strpos((string)@file_get_contents('/proc/' . $pid . '/cmdline'), 'flightmatrix') !== false;
    $result['running'] = $running;
    // False while a new daemon is still starting and the state is the last one's.
    $result['reporting'] = $running && isset($state['pid']) && intval($state['pid']) === $pid;
    $result['pid'] = $running ? $pid : 0;

    return json($result);
}

/**
 * POST geocode  {"code": "84075", "country": "us"}
 *
 * Resolves a postal code to a position and stores it in the plugin settings. The
 * lookup itself is in flightmatrix/geocode.py, which also checks both values.
 */
function fppFlightMatrixGeocode() {
    global $settings;
    $body = fppFlightMatrixBody();
    $code = isset($body['code']) && is_string($body['code']) ? $body['code'] : '';
    $country = isset($body['country']) && is_string($body['country']) ? $body['country'] : 'us';

    $output = array();
    exec('cd ' . escapeshellarg($settings['pluginDirectory'] . '/fpp-FlightMatrix')
         . ' && python3 -m flightmatrix.geocode ' . escapeshellarg($code) . ' '
         . escapeshellarg($country) . ' 2>/dev/null', $output);

    $found = json_decode(implode("\n", $output), true);
    if (!is_array($found) || !isset($found['status']))
        return fppFlightMatrixError(500, 'The lookup did not run. Check that python3-requests is installed.');
    if ($found['status'] !== 'OK')
        return json($found);

    foreach (array('Latitude' => 'latitude', 'Longitude' => 'longitude',
                   'ZipCode' => 'postal_code', 'PlaceLabel' => 'label') as $setting => $key) {
        if (!WriteSettingToFile($setting, (string)$found[$key], 'fpp-FlightMatrix'))
            return fppFlightMatrixError(500, 'Found it, but the settings could not be saved.');
    }
    return json($found);
}

// The same list is in flightmatrix/settings.py.
function fppFlightMatrixCredentialNames() {
    return array('OpenSkyClientId', 'OpenSkyClientSecret', 'AeroApiKey');
}

function fppFlightMatrixReadCredentials() {
    $saved = json_decode((string)@file_get_contents(fppFlightMatrixDataDir() . '/credentials.json'), true);
    return is_array($saved) ? $saved : array();
}

// GET credentials: which are saved, never what they are.
function fppFlightMatrixGetCredentials() {
    $saved = fppFlightMatrixReadCredentials();
    $result = array();
    foreach (fppFlightMatrixCredentialNames() as $name)
        $result[$name] = !empty($saved[$name]);
    return json($result);
}

// POST credentials  {"name": "AeroApiKey", "value": "..."}  An empty value removes it.
function fppFlightMatrixSetCredentials() {
    $body = fppFlightMatrixBody();
    $name = isset($body['name']) ? $body['name'] : '';
    $value = isset($body['value']) && is_string($body['value']) ? trim($body['value']) : null;
    if (!in_array($name, fppFlightMatrixCredentialNames(), true) || $value === null
        || !preg_match('/^[\x21-\x7e]{0,256}$/D', $value))
        return fppFlightMatrixError(400, 'That does not look like a valid key.');

    $file = fppFlightMatrixDataDir() . '/credentials.json';
    if (file_exists($file) && !is_readable($file))
        return fppFlightMatrixError(500, 'The saved keys could not be read. Reinstall the plugin.');
    $saved = fppFlightMatrixReadCredentials();
    if ($value === '')
        unset($saved[$name]);
    else
        $saved[$name] = $value;

    // Private from the moment it exists, then swapped in whole.
    $tmp = $file . '.' . getmypid();
    $mask = umask(0077);
    $ok = @file_put_contents($tmp, json_encode((object)$saved)) !== false && @rename($tmp, $file);
    umask($mask);
    if (!$ok) {
        @unlink($tmp);
        return fppFlightMatrixError(500, 'The key could not be saved. Reinstall the plugin.');
    }
    return fppFlightMatrixGetCredentials();
}

// POST clearcache: forget saved flights. Today's lookup count stays, or clearing
// would get around the daily cap.
function fppFlightMatrixClearCache() {
    $removed = 0;
    $failed = 0;
    foreach (glob(fppFlightMatrixDataDir() . '/cache/*.json') ?: array() as $file) {
        if (basename($file) === 'query-count.json')
            continue;
        @unlink($file) ? $removed++ : $failed++;
    }
    if ($failed)
        return fppFlightMatrixError(500, $failed . ' saved flights could not be deleted.');
    return json(array('status' => 'OK', 'removed' => $removed));
}
?>
