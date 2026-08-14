<?php
// FlightMatrix status page. Reads the state file the daemon writes on every poll
// so the page stays cheap and never touches OpenSky or AeroAPI itself.
?>
<div id="flightmatrixStatus" class="settings">
<fieldset>
<legend>FlightMatrix Status</legend>
<input type="button" class="buttons" value="Refresh" onclick="flightmatrixRefreshNow();">
<span id="fwRefreshResult"></span>
<br /><br />
<div>Live preview (in-memory frame buffer)</div>
<img id="fwPreview" alt="FlightMatrix live preview"
     style="image-rendering: pixelated; max-width: 256px; width: 100%; height: auto;
            background: #000; border: 1px solid #444; display: none;">
<div id="fwPreviewUnavailable" style="display: none;">No preview available - daemon not running yet.</div>
<br /><br />
<table class="table table-sm" id="flightmatrixStatusTable">
<tbody>
<tr><td>Daemon</td><td id="fwDaemon">checking...</td></tr>
<tr><td>Overlay model</td><td id="fwModel">-</td></tr>
<tr><td>Location</td><td id="fwLocation">-</td></tr>
<tr><td>Tracking</td><td id="fwFlight">-</td></tr>
<tr><td>Distance</td><td id="fwDistance">-</td></tr>
<tr><td>Last OpenSky poll</td><td id="fwPoll">-</td></tr>
<tr><td>OpenSky token expires</td><td id="fwToken">-</td></tr>
<tr><td>AeroAPI queries today</td><td id="fwAero">-</td></tr>
<tr><td>Last error</td><td id="fwError">-</td></tr>
</tbody>
</table>
</fieldset>
</div>

<script type="text/javascript">
// Preloads into a throwaway Image() first rather than pointing #fwPreview
// straight at the URL, so a 404 (daemon not running yet, or between one
// frame's preview being deleted on shutdown and the next daemon publishing
// its own) shows the "unavailable" message instead of a broken-image icon -
// and the visible <img> only ever gets swapped to something that already
// loaded successfully. The cache-busting query param matters here: the URL
// is otherwise identical every poll, and browsers will happily serve a
// stale cached copy of a "live" preview forever without one.
function flightmatrixRefreshPreview() {
    var probe = new Image();
    probe.onload = function () {
        $('#fwPreview').attr('src', probe.src).show();
        $('#fwPreviewUnavailable').hide();
    };
    probe.onerror = function () {
        $('#fwPreview').hide();
        $('#fwPreviewUnavailable').show();
    };
    probe.src = 'api/plugin/fpp-FlightMatrix/preview?t=' + Date.now();
}

// Forces an immediate poll and drops whatever is currently shown, rather
// than waiting on the normal poll interval and the selector's sticky hold
// (see daemon.py's request_refresh() and selector.py's SWITCH_MARGIN_KM).
// The daemon needs a moment to actually poll OpenSky and redraw before the
// table/preview below would show anything new - short enough to still feel
// immediate, but the two periodic timers below will catch the real result
// shortly after regardless if this fires a little early.
function flightmatrixRefreshNow() {
    $('#fwRefreshResult').text('Requesting...');
    $.get('api/plugin/fpp-FlightMatrix/refresh')
        .done(function (data) {
            $('#fwRefreshResult').text(data.message || 'Refreshed.');
            setTimeout(function () {
                flightmatrixRefreshStatus();
                flightmatrixRefreshPreview();
            }, 800);
        })
        .fail(function (xhr) {
            $('#fwRefreshResult').text('Refresh failed: ' + xhr.status + ' ' + xhr.statusText);
        });
}

function flightmatrixRefreshStatus() {
    $.get('api/plugin/fpp-FlightMatrix/status')
        .done(function (d) {
            $('#fwDaemon').text(d.running ? 'running (pid ' + d.pid + ')' : 'stopped');
            $('#fwModel').text(d.overlay_model || '-');
            $('#fwLocation').text(d.location || '-');
            $('#fwFlight').text(d.flight || 'no aircraft in range');
            $('#fwDistance').text(d.distance || '-');
            $('#fwPoll').text(d.last_poll || '-');
            $('#fwToken').text(d.token_expires || '-');
            $('#fwAero').text(d.aero_queries_today + ' / ' + d.aero_daily_cap);
            $('#fwError').text(d.last_error || 'none');
        })
        .fail(function () {
            $('#fwDaemon').text('status unavailable');
        });
}
$(document).ready(function () {
    flightmatrixRefreshStatus();
    setInterval(flightmatrixRefreshStatus, 5000);
    // Faster than the status table above - a "live" preview reads as broken
    // if it only updates every 5s.
    flightmatrixRefreshPreview();
    setInterval(flightmatrixRefreshPreview, 1000);
});
</script>
