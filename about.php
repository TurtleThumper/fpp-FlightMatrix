<div id="flightmatrixAbout" class="settings">
<fieldset>
<legend>FlightMatrix</legend>

<p>FlightMatrix shows live information about aircraft flying over your location on an FPP
matrix. It polls the OpenSky Network for ADS-B state vectors, picks the most interesting
aircraft in range, optionally enriches it with airline and route data from FlightAware
AeroAPI, and renders the result into a Pixel Overlay Model.</p>

<h3>Setup</h3>
<p>Everything is on <b>FlightMatrix - Setup</b>. Fields save when you leave them,
except the API keys: each of those has its own <b>Save</b> button.</p>
<ol>
<li>Pick the <b>Pixel Overlay Model</b> for your panel. On a PocketScroller this is the
    auto-created <code>LED Panels</code> model (the default). Verify the geometry:
    <code>curl -X PUT -d '{"RGB":[255,0,0]}' "http://localhost/api/overlays/model/LED%20Panels/fill"</code>
    should turn the whole panel red.</li>
<li>Check your location. It is FPP's own, under <a href="settings.php?tab=Localization">FPP Settings
    &gt; Localization</a>. A new FPP says it is in Falcon, Colorado until you change it.</li>
<li>Choose <b>units</b> (miles/km) and a <b>search radius</b>.</li>
<li>Set the <b>altitude floor</b>. Low shows nearby general-aviation traffic (usually no
    route); ~10000 ft favors airliners, which carry airline, route and aircraft type.</li>
<li>Register an API client on your OpenSky account page, then save the client id and secret.
    Keep the poll interval at 30s or higher so you do not exhaust OpenSky's daily budget.</li>
<li>Optionally set <b>active hours</b> so it only polls during waking hours (no API calls
    overnight; the panel shows OFF HOURS outside the window).</li>
<li>Optionally tune the display: <b>brightness</b> (1-100%) and what to do when nothing is overhead:
    release the matrix to sequences (the default), blank it, or show a clock.</li>
<li>Optionally add a FlightAware AeroAPI key for airline, route and aircraft type.</li>
<li>Press <b>Restart</b>. Tick <b>Start automatically when FPP starts</b> to survive reboots.</li>
</ol>

<h3>Bigger walls</h3>
<p>Works on anything from one panel up to 5 wide by 6 tall, in P5 (64x32) or P10 (32x16). Set the
panel size and layout under <b>Input/Output Setup &gt; Channel Outputs &gt; LED Panels</b> and restart
FPPD; FlightMatrix picks up the new size by itself. On a PocketScroller, wire one output per row
with up to 5 panels chained on it. P10 panels come in several scan rates, so match FPP's setting to
yours.</p>
<p>The text grows as far as the wall allows, then any space left lists the next closest flights.
With AeroAPI on, listed flights are looked up as well, within the same cache and daily cap.</p>

<h3>Airline logos</h3>
<p>Walls with spare width, such as 3 wide by 3 tall, show the main flight's airline logo.
Logos are the trademarks of their airlines and are used only to identify flights.</p>

<h3>Santa Tracker</h3>
<p>Tick <b>Show Santa instead of flights</b> on Setup to follow Santa on Christmas Eve using NORAD
Tracks Santa data. Flights show as usual the rest of the year, and
NORAD is not contacted then. <b>Play the Santa demo</b>
shows a recording of his 2026 flight on any day. Not affiliated with NORAD.</p>

<h3>Panel preview</h3>
<p><b>FlightMatrix - Status</b> shows the panel as FPP is driving it, refreshed every 10 seconds.</p>

<h3>Sharing the matrix with a show</h3>
<p><b>Flights cover a running show.</b> While FlightMatrix is running it takes over the matrix whenever an
aircraft is in range, even during a sequence. Use FPP's Scheduler to run <b>FlightMatrix Stop</b> before
the show and <b>FlightMatrix Start</b> after it.</p>

<h3>Triggering from playlists</h3>
<p>The plugin adds four FPP commands, <b>FlightMatrix Start</b>, <b>Stop</b>, <b>Restart</b> and
<b>Test Pattern</b>, so playlists, schedules and events can control the display. They return right
away; starting takes a few more seconds.</p>

<h3>How it draws</h3>
<p>FlightMatrix sends each frame to FPP's own overlay API
(<code>PUT /api/overlays/model/&lt;model&gt;/data</code>) and FPP draws it. It does not touch channel data directly and does
not restart <code>fppd</code>. When the model state is set back to Disabled, sequences take the
panel back. The daemon runs as the <code>fpp</code> user, not root. FPP starts it through the
plugin's commands.</p>

<h3>What each line shows</h3>
<p>The headline is the airline callsign as flight trackers show it (<code>SKW 3291</code>,
<code>DAL 887</code>), taken from the ADS-B callsign itself. The route, aircraft type and
airline detail come from AeroAPI. General-aviation aircraft usually have no filed route, so
their line falls back to the origin airport or country even with AeroAPI enabled. A triangle after the
altitude means the aircraft is climbing (&#9650;) or descending (&#9660;).</p>

<h3>Your keys and data</h3>
<p>API keys are kept in <code>plugindata/fpp-FlightMatrix/</code> on this FPP, not with the other
settings, and the Setup page never shows them again. Flight numbers and routes from AeroAPI are kept
there too, for as many days as you choose; <b>Clear Flight Cache</b> deletes them. Uninstalling the
plugin removes all of it.</p>

<h3>Data sources and limits</h3>
<p>OpenSky requires OAuth2 client credentials as of 2026-03-18; anonymous access still works
but is capped around 400 requests a day, which is not enough for a continuous display. The
authenticated budget is about 4000/day, so the poll interval is floored at 30s and the daemon
backs off on a 429 (the panel shows OPENSKY LIMIT while throttled). Active hours cut the use
further by not polling overnight.</p>
<p>AeroAPI needs your own FlightAware account, which may charge you for lookups. Answers are saved
per callsign, and there is a daily cap. Once the cap is reached, lookups stop until midnight and cached callsigns
keep working.</p>

<h3>Credits</h3>
<p>Inspired by <a href="https://github.com/AxisNimble/TheFlightWall_OSS" target="_blank">TheFlightWall</a>
by AxisNimble, an ESP32-driven LED wall with the same idea. This plugin shares none of that
firmware, only the concept. Both are Apache-2.0.</p>

<h3>Links</h3>
<ul>
<li><a href="https://github.com/TurtleThumper/fpp-FlightMatrix" target="_blank">Source and issues</a></li>
<li><a href="https://github.com/TurtleThumper/fpp-FlightMatrix/blob/main/HELP.md" target="_blank">Known problems and fixes</a></li>
<li><a href="https://openskynetwork.github.io/opensky-api/rest.html" target="_blank">OpenSky REST API</a></li>
<li><a href="https://www.flightaware.com/aeroapi/portal/documentation" target="_blank">FlightAware AeroAPI</a></li>
</ul>

</fieldset>
</div>
