<?php
// FlightMatrix setup page.
//
// Settings live in FPP's plugin settings file (config/plugin.fpp-FlightMatrix) and
// are read back by the Python daemon through settings.py.  Nothing here restarts
// fppd - the daemon rereads its settings on the Restart button below.

$overlayModels = Array();
$modelJson = @file_get_contents('http://127.0.0.1/api/overlays/models');
if ($modelJson !== false) {
    $models = json_decode($modelJson, true);
    foreach (is_array($models) ? $models : Array() as $m) {
        if (!isset($m['Name']))
            continue;
        $label = $m['Name'];
        if (isset($m['width']) && isset($m['height']))
            $label .= ' (' . $m['width'] . 'x' . $m['height'] . ')';
        // PrintSettingSelect saves the array VALUE and shows the KEY, so the
        // label is the key and the real model name is the value. Getting this
        // backwards saves "LED Panels (64x32)" as the model name, which then
        // does not exist.
        $overlayModels[$label] = $m['Name'];
    }
}
// fppd may be restarting. Offer the usual model rather than an empty list.
if (empty($overlayModels))
    $overlayModels["LED Panels"] = "LED Panels";

$idleModes = Array(
    "Blank the panel"          => "blank",
    "Show a clock"             => "clock",
    "Release back to sequences" => "release"
);

$clockFormats = Array("12-hour (7:40 PM)" => "12", "24-hour (19:40)" => "24");

$unitOptions = Array("Miles" => "mi", "Kilometers" => "km");

// Brightness presets (percent). Label shown, value saved.
$brightnessOptions = Array();
foreach (Array(100, 90, 80, 70, 60, 50, 40, 30, 20, 10, 5) as $b)
    $brightnessOptions["$b%"] = "$b";

// AeroAPI daily lookup cap presets. The value is saved, the label is shown.
$rateOptions = Array("Effectively unlimited (5000)" => "5000");
foreach (Array(1000, 500, 250, 100, 50) as $n)
    $rateOptions = Array("$n / day" => "$n") + $rateOptions;

// Active-hours dropdowns: 12h labels, 24h "HH:MM" values on the hour.
// "Always on" ("") disables the schedule.
$timeOptions = Array("Always on" => "");
for ($h = 0; $h < 24; $h++) {
    $ampm = $h < 12 ? "AM" : "PM";
    $h12 = $h % 12; if ($h12 == 0) $h12 = 12;
    $timeOptions[sprintf("%d:00 %s", $h12, $ampm)] = sprintf("%02d:00", $h);
}
// The "until" list is the same but does not need the "Always on" entry.
$endTimeOptions = $timeOptions;

// A handful of the countries zippopotam.us covers, US first since that is the
// common case. Full list: https://api.zippopotam.us
$countryOptions = Array(
    "United States" => "us", "Canada" => "ca", "United Kingdom" => "gb",
    "Australia" => "au", "Germany" => "de", "France" => "fr",
    "Netherlands" => "nl", "Spain" => "es", "Italy" => "it", "Mexico" => "mx",
);

$currentUnits = ReadSettingFromFile("Units", "fpp-FlightMatrix");
if ($currentUnits === false || $currentUnits === "")
    $currentUnits = "mi";
$unitLabel = $currentUnits === "km" ? "kilometers" : "miles";

// API keys do not use FPP's setting fields: those save to a file FPP serves to
// anyone on the network. api.php stores these, and never sends them back.
function flightmatrixCredentialField($name, $label) {
    echo "<p><label for='$name'>$label:</label>
   <input type='password' id='$name' class='fwCredential' size='40' maxlength='256' autocomplete='new-password' style='max-width: 100%;'>
   <input type='button' class='buttons' value='Save' onclick=\"flightmatrixSaveCredential('$name');\">
   <input type='button' class='buttons' value='Remove' onclick=\"flightmatrixSaveCredential('$name', true);\">
   <span id='{$name}State' role='status'></span></p>\n";
}
?>

<div id="flightmatrixLocation" class="settings">
<fieldset>
<legend>Location</legend>

<p>Set your location from a postal code, or enter the coordinates directly if you prefer.
   Nothing is shown until this is set. The postal code goes to zippopotam.us to be looked up.
   The lookup runs once, here; the display never geocodes anything while it is running.</p>

<p>Country: <?php PrintSettingSelect("Country", "Country", 0, 0, "us", $countryOptions, "fpp-FlightMatrix"); ?>
   Postal code: <input type="text" id="fwZip" size="10" maxlength="12"
       value="<?php $z = ReadSettingFromFile('ZipCode', 'fpp-FlightMatrix'); echo htmlspecialchars($z === false ? '' : $z); ?>">
   <input type="button" class="buttons" value="Look Up" onclick="flightmatrixGeocode();">
   <span id="fwGeoResult"></span></p>

<p>Latitude: <?php PrintSettingTextSaved("Latitude", 0, 0, 12, 12, "fpp-FlightMatrix", ""); ?>
   Longitude: <?php PrintSettingTextSaved("Longitude", 0, 0, 12, 12, "fpp-FlightMatrix", ""); ?><br />
   Decimal degrees. Negative longitude for the western hemisphere. Look Up overwrites both.</p>

<p>Units: <?php PrintSettingSelect("Units", "Units", 0, 0, "mi", $unitOptions, "fpp-FlightMatrix", "", "flightmatrixUnitsChanged"); ?>
   Search radius: <?php PrintSettingTextSaved("Radius", 0, 0, 6, 6, "fpp-FlightMatrix", "25"); ?>
   <span id="fwUnitLabel"><?php echo $unitLabel; ?></span><br />
   Aircraft further out than this are ignored. 25 miles is a good starting point; go wider
   and you will mostly track high-altitude traffic passing over rather than anything you can
   see out the window. Changing the units does not convert the number, so re-enter it.</p>

<p>Altitude floor (ft): <?php PrintSettingTextSaved("AltFloorFt", 0, 0, 8, 8, "fpp-FlightMatrix", "500"); ?>
   Altitude ceiling (ft): <?php PrintSettingTextSaved("AltCeilingFt", 0, 0, 8, 8, "fpp-FlightMatrix", "45000"); ?><br />
   The ceiling filters out high-altitude overflights that are not worth showing.</p>

<p><?php PrintSettingCheckbox("Prefer commercial airlines over personal aircraft", "PreferAirlines", 0, 0, "1", "0", "fpp-FlightMatrix", "", "0"); ?> <label for="PreferAirlines">Prefer commercial airlines over personal aircraft</label><br />
   Airlines and cargo flights come first, even when a small plane is closer. Small planes, private
   jets and flight schools still show when there is no airline in range. Takes effect on Restart.</p>
</fieldset>
</div>

<br />

<div id="flightmatrixDisplay" class="settings">
<fieldset>
<legend>Display</legend>
<p>Pixel Overlay Model: <?php PrintSettingSelect("OverlayModel", "OverlayModel", 0, 0, "LED Panels", $overlayModels, "fpp-FlightMatrix"); ?><br />
   Create the model first under Input/Output Setup &gt; Pixel Overlay Models. FlightMatrix writes
   into the model's shared-memory overlay buffer, so the model geometry must match the panel.</p>
<p>Detected wall: <strong id="fwWall">checking...</strong><br />
   Set the panel type (P5, P10) and how many wide and tall under Input/Output Setup &gt; Channel
   Outputs &gt; LED Panels, then restart FPPD. FlightMatrix picks up the size from there and scales
   to fit, up to 5 panels wide by 6 tall.</p>
<p>Brightness: <?php PrintSettingSelect("Brightness", "Brightness", 0, 0, "100", $brightnessOptions, "fpp-FlightMatrix"); ?><br />
   Dims everything FlightMatrix draws, independent of FPP's global brightness. Takes effect on
   Restart. Handy paired with active hours - run a dim clock late, full brightness by day.</p>
<p>Render frame rate (fps): <?php PrintSettingTextSaved("Fps", 0, 0, 4, 4, "fpp-FlightMatrix", "20"); ?><br />
   Only affects scroll smoothness. The panel refresh itself is handled by FPP.</p>
<p>Accent color (hex): <?php PrintSettingTextSaved("AccentColor", 0, 0, 7, 7, "fpp-FlightMatrix", "#FFAA00"); ?>
   Text color (hex): <?php PrintSettingTextSaved("TextColor", 0, 0, 7, 7, "fpp-FlightMatrix", "#FFFFFF"); ?></p>
<p><?php PrintSettingCheckbox("Show airline logos", "ShowLogos", 0, 0, "1", "0", "fpp-FlightMatrix", "", "1"); ?> <label for="ShowLogos">Show airline logos</label><br />
   Shown beside the main flight on walls with room for one, such as 3 wide x 3 tall.
   Takes effect on Restart.</p>
<p>When no aircraft is in range: <?php PrintSettingSelect("IdleMode", "IdleMode", 0, 0, "blank", $idleModes, "fpp-FlightMatrix"); ?></p>
<p>Clock format: <?php PrintSettingSelect("ClockFormat", "ClockFormat", 0, 0, "12", $clockFormats, "fpp-FlightMatrix"); ?><br />
   Used by the clock idle mode. Takes effect on Restart.</p>
</fieldset>
</div>

<br />

<div id="flightmatrixSanta" class="settings">
<fieldset>
<legend>Santa Tracker</legend>
<p><?php PrintSettingCheckbox("Show Santa instead of flights", "SantaTracker", 0, 0, "1", "0", "fpp-FlightMatrix", "", "0"); ?> <label for="SantaTracker">Show Santa instead of flights</label><br />
   On Christmas Eve, follow Santa with NORAD Tracks Santa data: where he is, his next stop, how far
   away he is and gifts delivered. The rest of the time, flights show as usual, so this can be left
   on. Takes effect within about 10 seconds, no Restart needed. Ignores active hours.</p>
<p><?php PrintSettingCheckbox("Play the Santa demo", "SantaDemo", 0, 0, "1", "0", "fpp-FlightMatrix", "", "0"); ?> <label for="SantaDemo">Play the Santa demo</label><br />
   Repeats about 8 minutes recorded from his 2026 flight, on any day of the year. Flights stay hidden
   until this is unticked. On Christmas Eve the real Santa takes over if the box above is ticked.</p>
</fieldset>
</div>

<br />

<div id="flightmatrixData" class="settings">
<fieldset>
<legend>OpenSky (positions)</legend>
<p>OpenSky is the ADS-B position source. Since 2026-03-18 it requires OAuth2 client
   credentials. Create an API client on your OpenSky account page and save both values below. They are
   kept on this FPP and never shown again: dots in a box mean a value is saved.
   Leaving them blank falls back to anonymous access, which is capped at roughly 400 requests
   per day and will not sustain a continuous display.</p>
<?php flightmatrixCredentialField("OpenSkyClientId", "Client ID"); ?>
<?php flightmatrixCredentialField("OpenSkyClientSecret", "Client secret"); ?>
<p>Poll interval (seconds): <?php PrintSettingTextSaved("PollIntervalSec", 0, 0, 5, 5, "fpp-FlightMatrix", "30"); ?><br />
   Do not go below 30 for a display that runs all day. OpenSky's authenticated budget is
   about 4000 requests/day, so polling faster than every ~22s exhausts it and the API starts
   returning 429 (the panel then shows OPENSKY LIMIT until the budget resets). 30s is the
   floor; the daemon enforces it and backs off automatically if it ever gets rate-limited.</p>
<p>Active hours:
   <?php PrintSettingSelect("ActiveStart", "ActiveStart", 0, 0, "", $timeOptions, "fpp-FlightMatrix"); ?>
   to
   <?php PrintSettingSelect("ActiveEnd", "ActiveEnd", 0, 0, "", $endTimeOptions, "fpp-FlightMatrix"); ?><br />
   Only poll OpenSky between these local times, so credits are not wasted overnight. Leave the
   first as "Always on" to poll around the clock. Outside the window the panel shows OFF HOURS
   (or goes blank/releases, per your idle setting) and makes no API calls. A window like
   7:00 AM to 11:00 PM is typical; you can also wrap past midnight (e.g. 6:00 AM to 2:00 AM).</p>
</fieldset>
</div>

<br />

<div id="flightmatrixAero" class="settings">
<fieldset>
<legend>FlightAware AeroAPI (airline, route, aircraft type)</legend>
<p>Optional. Without it the display shows callsign, altitude, speed and distance only.
   With it you also get the airline name, origin and destination airports, and the aircraft
   type. It needs your own FlightAware account, which may charge you for lookups, so answers are
   saved and there is a daily cap.</p>
<p><?php PrintSettingCheckbox("Enable AeroAPI lookups", "AeroApiEnabled", 0, 0, "1", "0", "fpp-FlightMatrix", "", "0"); ?> <label for="AeroApiEnabled">Enable AeroAPI lookups</label></p>
<?php flightmatrixCredentialField("AeroApiKey", "API key"); ?>
<p>Daily lookup rate: <?php PrintSettingSelect("AeroApiDailyCap", "AeroApiDailyCap", 0, 0, "100", $rateOptions, "fpp-FlightMatrix"); ?><br />
   How many new flights per day may be looked up. Once hit, lookups stop until midnight local
   time and cached callsigns keep working. On walls
   big enough to list nearby flights, those are looked up too.</p>
<p>Cache TTL (days): <?php PrintSettingTextSaved("AeroApiCacheDays", 0, 0, 4, 4, "fpp-FlightMatrix", "30"); ?><br />
   Flight numbers keep much the same schedule, so saved answers are reused. 30 is a good
   setting; much longer risks showing routes from an old schedule.
   This is the real lever for hitting the API less - a longer TTL means cached flights are
   reused instead of re-looked-up.</p>
<p>Max cached flights: <?php PrintSettingTextSaved("AeroApiMaxEntries", 0, 0, 6, 6, "fpp-FlightMatrix", "10000"); ?><br />
   Upper bound on the local cache; the oldest are dropped past this. 10000 flights is a few MB
   and more than a single airport sees, so it rarely evicts anything.</p>
<p><input type="button" class="buttons" value="Clear Flight Cache" onclick="flightmatrixClearCache();">
   <span id="fwCacheResult"></span><br />
   Deletes the saved flight numbers and routes. Each flight is then looked up again when it next
   appears.</p>
</fieldset>
</div>

<br />

<div id="flightmatrixControl" class="settings">
<fieldset>
<legend>Control</legend>
<p><?php PrintSettingCheckbox("Start automatically when FPP starts", "AutoStart", 0, 0, "1", "0", "fpp-FlightMatrix", "", "0"); ?> <label for="AutoStart">Start automatically when FPP starts</label></p>
<p>
<input type="button" class="buttons" value="Start" onclick="flightmatrixControl('Start');">
<input type="button" class="buttons" value="Stop" onclick="flightmatrixControl('Stop');">
<input type="button" class="buttons" value="Restart" onclick="flightmatrixControl('Restart');">
<input type="button" class="buttons" value="Test Pattern" onclick="flightmatrixControl('Test Pattern');">
</p>
<p>Settings above take effect on Restart. Test Pattern draws a labelled frame with fake
   flight data so you can check the overlay model geometry without waiting for an aircraft.
   It stops flights; press Restart to bring them back.</p>
<div id="flightmatrixControlResult"></div>
</fieldset>
</div>

<script type="text/javascript">
// Describe the wall behind the selected overlay model. FPP knows the panel
// resolution but not the pitch, so P5/P10 is inferred from the usual sizes.
function flightmatrixDescribeWall(model, outputs) {
    var size = model.width + 'x' + model.height, pitch = { '64x32': 'P5', '32x16': 'P10' };
    var wall = $.grep(outputs, function (o) {
        return o.type === 'LEDPanelMatrix' && o.enabled
            && o.LEDPanelCols * o.panelWidth === model.width
            && o.LEDPanelRows * o.panelHeight === model.height;
    })[0];
    if (!wall) {
        return size + ' pixels' + (model.width > 320 || model.height > 192
            ? ' - larger than the supported 5 wide x 6 tall' : '');
    }
    var panel = wall.panelWidth + 'x' + wall.panelHeight;
    return wall.LEDPanelCols + ' wide x ' + wall.LEDPanelRows + ' tall, ' + panel + ' panels'
        + (pitch[panel] ? ' (' + pitch[panel] + ')' : '') + ', ' + size + ' pixels'
        + (wall.LEDPanelCols > 5 || wall.LEDPanelRows > 6
            ? ' - larger than the supported 5 wide x 6 tall' : '');
}

function flightmatrixDetectWall() {
    var name = $('#OverlayModel').val();
    if (!name) {
        $('#fwWall').text('no overlay model selected');
        return;
    }
    $.when($.getJSON('api/overlays/model/' + encodeURIComponent(name)),
           // A missing panel config still leaves the model size worth showing.
           $.getJSON('api/channel/output/channelOutputsJSON').then(
               function (d) { return d; }, function () { return $.Deferred().resolve({}); }))
        .done(function (model, config) {
            var m = model[0];
            $('#fwWall').text(m && m.width
                ? flightmatrixDescribeWall(m, (config && config.channelOutputs) || [])
                : 'overlay model not found');
        })
        .fail(function () { $('#fwWall').text('could not read the overlay model from FPP'); });
}
$(document).ready(function () {
    flightmatrixDetectWall();
    $('#OverlayModel').on('change', flightmatrixDetectWall);
    $.getJSON('api/plugin/fpp-FlightMatrix/credentials').done(function (saved) {
        $('.fwCredential').each(function () {
            flightmatrixShowCredential(this.id, saved[this.id]);
        });
    });
    $('.fwCredential').on('keydown', function (e) {
        if (e.key === 'Enter') {
            e.preventDefault();
            flightmatrixSaveCredential(this.id);
        }
    });
});

function flightmatrixUnitsChanged() {
    $('#fwUnitLabel').text($('#Units').val() === 'km' ? 'kilometers' : 'miles');
}

function flightmatrixPost(endpoint, body) {
    return $.ajax({ url: 'api/plugin/fpp-FlightMatrix/' + endpoint, type: 'POST', dataType: 'json',
                    contentType: 'application/json', data: JSON.stringify(body || {}) });
}

function flightmatrixWhy(xhr) {
    return (xhr.responseJSON && xhr.responseJSON.message) || (xhr.status + ' ' + xhr.statusText);
}

// The key itself never comes back from FPP, so dots stand in for a saved one.
function flightmatrixShowCredential(name, saved) {
    $('#' + name).val('').attr('placeholder', saved ? '\u2022'.repeat(24) : 'Not set');
    flightmatrixCredentialState(name, saved ? 'Saved' : 'Not set');
}

function flightmatrixCredentialState(name, text, color) {
    $('#' + name + 'State').text(text).removeClass('text-success text-danger fw-bold')
        .addClass(color ? color + ' fw-bold' : '');
}

function flightmatrixSaveCredential(name, remove) {
    var field = $('#' + name), value = remove ? '' : $.trim(field.val());
    if (!remove && value === '') {
        flightmatrixCredentialState(name, 'Paste the new value first.', 'text-danger');
        return;
    }
    if (remove && !confirm('Remove the saved value?'))
        return;
    flightmatrixCredentialState(name, 'Saving...');
    flightmatrixPost('credentials', { name: name, value: value })
        .done(function (saved) {
            flightmatrixShowCredential(name, saved[name]);
            flightmatrixCredentialState(name, (remove ? 'Removed.' : 'Saved.')
                + ' Press Restart below to use the change.', 'text-success');
        })
        .fail(function (xhr) {
            flightmatrixCredentialState(name, 'Not saved: ' + flightmatrixWhy(xhr), 'text-danger');
        });
}

function flightmatrixClearCache() {
    if (!confirm('Delete all saved flights?'))
        return;
    flightmatrixPost('clearcache')
        .done(function (d) { $('#fwCacheResult').text('Deleted ' + d.removed + ' saved flights.'); })
        .fail(function (xhr) { $('#fwCacheResult').text(flightmatrixWhy(xhr)); });
}

function flightmatrixGeocode() {
    var code = $.trim($('#fwZip').val());
    if (code === '') {
        $('#fwGeoResult').text('Enter a postal code first.');
        return;
    }
    $('#fwGeoResult').text('Looking up...');
    flightmatrixPost('geocode', { code: code, country: $('#Country').val() || 'us' })
        .done(function (d) {
            if (d.status === 'OK') {
                // The endpoint has already saved these; mirror them into the
                // form so the page matches what is on disk without a reload.
                $('#Latitude').val(d.latitude);
                $('#Longitude').val(d.longitude);
                $('#fwGeoResult').text('Found ' + d.label + ' (' + d.latitude + ', ' + d.longitude + ')');
            } else {
                $('#fwGeoResult').text(d.message || 'Lookup failed.');
            }
        })
        .fail(function (xhr) {
            $('#fwGeoResult').text('Lookup failed: ' + flightmatrixWhy(xhr));
        });
}

// The buttons run the same FPP commands playlists use. A command only gets things
// going, so ask the status afterwards how it went.
function flightmatrixControl(action) {
    var result = $('#flightmatrixControlResult').text('Working...');
    $.ajax({ url: 'api/command', type: 'POST', contentType: 'application/json', dataType: 'text',
             data: JSON.stringify({ command: 'FlightMatrix ' + action, args: [] }) })
        .done(function () {
            if (action === 'Test Pattern')
                result.text('The test pattern should appear within a few seconds. Press Restart for flights.');
            else
                flightmatrixAwait(action !== 'Stop', 15);
        })
        .fail(function (xhr) {
            result.text('FPP could not run the command (' + xhr.status + ' ' + xhr.statusText
                + '). Check that FPPD is running, and restart it once if the plugin was just installed.');
        });
}

function flightmatrixAwait(wantRunning, tries) {
    var result = $('#flightmatrixControlResult');
    $.getJSON('api/plugin/fpp-FlightMatrix/status').always(function (d) {
        var known = d && typeof d.running === 'boolean';
        if (known && (wantRunning ? d.reporting : !d.running)) {
            result.text((wantRunning ? 'Running.' : 'Stopped.')
                + (wantRunning && d.last_error ? ' ' + d.last_error : ''));
        } else if (tries > 0) {
            setTimeout(function () { flightmatrixAwait(wantRunning, tries - 1); }, 2000);
        } else {
            result.text((known && d.last_error) || 'No answer yet. See the FlightMatrix log in File Manager > Logs.');
        }
    });
}
</script>
