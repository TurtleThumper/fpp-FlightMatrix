<?php
// FlightMatrix status page. Reads the state file the daemon writes on every poll
// so the page stays cheap and never touches OpenSky or AeroAPI itself.
?>
<div id="flightmatrixStatus" class="settings">
<fieldset>
<legend>FlightMatrix Status</legend>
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
});
</script>
