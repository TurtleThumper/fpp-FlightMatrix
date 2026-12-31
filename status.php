<?php
// FlightMatrix status page. Reads the state file the daemon writes on every poll
// so the page stays cheap and never touches OpenSky or AeroAPI itself.
require_once __DIR__ . '/location.php';
?>
<div id="flightmatrixStatus" class="settings">
<fieldset>
<legend>FlightMatrix Status</legend>
<table class="table table-sm" id="flightmatrixStatusTable">
<tbody>
<tr><td>Daemon</td><td id="fwDaemon">checking...</td></tr>
<tr><td>Overlay model</td><td id="fwModel">-</td></tr>
<tr><td>Location</td><td><?php flightmatrixLocation(); ?></td></tr>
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

<br />

<div id="flightmatrixPreview" class="settings">
<fieldset>
<legend>Panel Preview</legend>
<p><label><input type="checkbox" id="fwPreviewAuto" checked> Refresh every 10 seconds</label>
   <input type="button" class="buttons" id="fwPreviewNow" value="Refresh Now">
   <span id="fwPreviewInfo">Loading...</span></p>
<canvas id="fwPreviewCanvas" width="0" height="0" class="bg-black" style="max-width: 100%;"
    role="img" aria-label="Live preview of the LED panel"></canvas>
</fieldset>
</div>

<script type="text/javascript">
// Panel preview. Reads the pixels FPP is really sending to the panel, so it also
// shows sequences and the test pattern, not only FlightMatrix. Read-only.
var flightmatrixPreview = { model: '', busy: false };

function flightmatrixDrawPreview(width, height, reply) {
    var canvas = document.getElementById('fwPreviewCanvas');
    var room = $('#flightmatrixPreview fieldset').width() || 640;
    // Whole pixels per LED keeps the dots even. Capped so one panel is not huge.
    var cell = Math.max(2, Math.min(12, Math.floor(room / width), Math.floor(720 / height)));
    canvas.width = width * cell;
    canvas.height = height * cell;
    var ctx = canvas.getContext('2d');
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, canvas.width, canvas.height);

    function dot(i, r, g, b) {
        var x = (i % width) * cell, y = Math.floor(i / width) * cell;
        ctx.fillStyle = (r || g || b) ? 'rgb(' + r + ',' + g + ',' + b + ')' : '#161616';
        if (cell < 4) {
            ctx.fillRect(x, y, cell - 1, cell - 1);
            return;
        }
        ctx.beginPath();
        ctx.arc(x + cell / 2, y + cell / 2, cell * 0.42, 0, 2 * Math.PI);
        ctx.fill();
    }

    // Run-length form is count, r, g, b repeated. Plain form is r, g, b repeated.
    var d = reply.data, total = width * height, led = 0, i, n;
    if (reply.rle) {
        for (i = 0; i + 3 < d.length; i += 4)
            for (n = d[i]; n > 0 && led < total; n--)
                dot(led++, d[i + 1], d[i + 2], d[i + 3]);
    } else {
        for (i = 0; i + 2 < d.length && led < total; i += 3)
            dot(led++, d[i], d[i + 1], d[i + 2]);
    }
}

function flightmatrixRefreshPreview() {
    var p = flightmatrixPreview;
    if (p.busy || !p.model)
        return;
    p.busy = true;
    var url = 'api/overlays/model/' + encodeURIComponent(p.model);
    $.when($.ajax({ url: url, dataType: 'json', timeout: 8000 }),
           $.ajax({ url: url + '/data/rle', dataType: 'json', timeout: 8000 }))
        .done(function (info, pixels) {
            var m = info[0], reply = pixels[0];
            if (!m || !m.width || !m.height || !reply || !reply.data) {
                $('#fwPreviewInfo').text('No pixels available for "' + p.model + '".');
                return;
            }
            flightmatrixDrawPreview(m.width, m.height, reply);
            $('#fwPreviewInfo').text(m.width + 'x' + m.height + ', updated '
                + new Date().toLocaleTimeString());
        })
        .fail(function () {
            $('#fwPreviewInfo').text('Could not read "' + p.model
                + '" from FPP. Check that fppd is running and the overlay model exists.');
        })
        .always(function () { p.busy = false; });
}

function flightmatrixAutoPreview() {
    if (!document.hidden && $('#fwPreviewAuto').is(':checked'))
        flightmatrixRefreshPreview();
}

function flightmatrixRefreshStatus() {
    $.get('api/plugin/fpp-FlightMatrix/status')
        .done(function (d) {
            $('#fwDaemon').text(!d.running ? 'stopped' : d.reporting ? 'running (pid ' + d.pid + ')' : 'starting');
            $('#fwModel').text(d.overlay_model || '-');
            var model = d.overlay_model || 'LED Panels';
            if (model !== flightmatrixPreview.model) {
                flightmatrixPreview.model = model;
                flightmatrixRefreshPreview();
            }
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

    // Remember the checkbox in this browser. Storage can be blocked, which only
    // costs the memory of it.
    try {
        $('#fwPreviewAuto').prop('checked', localStorage.getItem('fwPreviewAuto') !== '0');
    } catch (e) {}
    $('#fwPreviewAuto').on('change', function () {
        try { localStorage.setItem('fwPreviewAuto', this.checked ? '1' : '0'); } catch (e) {}
        flightmatrixAutoPreview();
    });
    $('#fwPreviewNow').on('click', flightmatrixRefreshPreview);
    setInterval(flightmatrixAutoPreview, 10000);
});
</script>
