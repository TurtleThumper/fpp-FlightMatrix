# fpp-FlightMatrix

Live ADS-B flight display for an FPP matrix. Polls OpenSky for aircraft overhead, optionally
enriches with FlightAware AeroAPI, and renders to a Pixel Overlay Model.

**Deployed and running** on a PocketBeagle (Kulp PocketScroller 2.0 cape, a 3x3 wall of
P5 64x32 HUB75 panels, 192x96) on FPP 10.6. Needs FPP 10.0 or later. The auto-created `LED Panels` overlay model is the
wall.

Something not working? See **[HELP.md](HELP.md)** for known problems and fixes.

## Why this is not a port of TheFlightWall

[TheFlightWall_OSS](https://github.com/AxisNimble/TheFlightWall_OSS) is ESP32 firmware:
C++/PlatformIO/FastLED, driving 20 chained WS2812 16x16 panels on a single data line at
160x32. The repo is `firmware/`, `brackets/`, `images/` and nothing else. None of the output
path, the pixel geometry, or the render loop transfers to a PocketBeagle driving HUB75
through the PRUs, and FPP already owns the panel.

So this shares the idea and nothing else. Both projects are Apache-2.0; see NOTICE.

## How it draws

Each frame is one request to FPP's overlay API, which has taken whole frames since 10.0:

```
PUT /api/overlays/model/<name>/data?target=overlay     body: width * height * 3 bytes of RGB
```

FPP does the drawing. Frames go through FPP's API on one connection that stays open. Measured on a
PocketBeagle with a 192x96 wall: about 15 ms a frame, so 30 frames a second fits. A frame that has not
changed is only sent once a second.

Web lookups run on a background thread, so scrolling carries on while one is in progress.

Nothing here restarts `fppd` or touches channel data directly. Set the model state back to
Disabled and sequences take the panel straight back.

> The daemon runs as the **fpp** user. fppd runs the plugin's commands as root, so
> `scripts/flightmatrixctl.sh` drops to `fpp` before starting anything, with `no_new_privs` set so
> it cannot use sudo to get back. Up to 1.4.0 the daemon was root, because it wrote to fppd's
> shared memory directly.

## Layout at 64x32

```
y 0-6     headline, 5x7, accent    DAL 887          ICAO callsign prefix + flight number
y 9-13    route, 4x5               JFK > SLC         needs AeroAPI
y 15-19   type and altitude, 4x5   A21N 10900FT ▲    type needs AeroAPI; ▲ climbing, ▼ descending
y 21-25   distance and speed, 4x5  21MI 300KT        plus a bearing arrow at the right
y 30-31   proximity bar            full overhead, empty at the search radius
```

Lines longer than their window scroll individually, with a pause at the start of each cycle
so the first characters are readable.

## Bigger walls

Anything from one panel up to 5 wide x 6 tall, in P5 (64x32) or P10 (32x16). The text is
enlarged in whole steps as far as the wall allows, then whatever space is left lists the next
closest flights: callsign, route, altitude, distance and bearing. From 3x up, the main flight
gives up one step of size when that is what it takes to fit the list. Narrow lists drop the
altitude first, then the route.

| Wall | Pixels | Main flight | Other flights |
|---|---|---|---|
| 1x1 P5 or 2x2 P10 | 64x32 | 1x, the layout above | none |
| 2x2 P5 | 128x64 | 2x | none |
| 3x3 P5 | 192x96 | 2x | 4 below, on the bottom panel row |
| 3x4 P5 | 192x128 | 3x | 4 below |
| 5x2 P5 | 320x64 | 2x | 9 to the right |
| 5x6 P5 | 320x192 | 5x | 2 below |
| 5x6 P10 | 160x96 | 2x | 4 below |
| 1x1 P10 | 32x16 | headline plus one scrolling line | none |

With AeroAPI on, listed flights are looked up too, one a second after the main flight. Each new
one is a query, so a wall with a list uses more than a single panel. They share the same
cache and daily cap; once the cap is hit, only flights already cached show a route.

### Airline logos

The main flight's airline logo appears at the top right when the wall is wider than the text
needs, for example 3x3, 4x4 and 5x5 P5 or 5x6 P10. Walls with no width to spare, like 2x2, 3x4
and 5x6 P5, do not show one. Turn logos off with **Show airline logos** on the Setup page.

Logos are matched on the airline code in the callsign, so they need no AeroAPI key and cost no
lookups. About 1,400 airlines are included in `logos/`. **They are the trademarks of their airlines
and are not covered by this repo's license**; see `logos/README.md`. Logos too dark to see on a black panel are brightened.
Logos that are mostly a name (SkyWest, jetBlue) get a wider space than symbols, so they stay
readable.

## Santa Tracker

Tick **Show Santa instead of flights** on the Setup page and, on Christmas Eve, the wall follows
Santa: where he was last seen, his next stop and countdown, how far away he is and in which
direction, his speed, and the gifts delivered. It takes effect within about 10 seconds.

He only takes over while NORAD has him in the air. The rest of the year flights show as usual, so
the box can stay ticked: NORAD's server is only contacted on December 24 and 25 (UTC). While he is
showing, no OpenSky or AeroAPI calls are made, and active hours are ignored.

**Demo:** tick **Play the Santa demo** to see it on any other day. It repeats 7 minutes 45 seconds
of his real 2026 flight, from Ottawa to Toronto, with distances worked out from your location. Untick
it to go back to flights. The bottom row says `DEMO` while it plays.

The data comes from the route behind the [NORAD Tracks Santa](https://www.noradsanta.org) map. That
is not a published API, so NORAD may change it from one year to the next; if it cannot be read, the
wall simply keeps showing flights. This plugin is not affiliated with NORAD.

## Setting up the wall

**The wall is set up in FPP, not here.** Under Input/Output Setup > Channel Outputs > LED
Panels, choose the panel size and how many wide and tall, then restart FPPD. The Setup page
shows what was detected. On a PocketScroller, wire one output per row with up to 5 panels
chained on it; its 6 outputs are what sets the 6-row limit. P10 panels come in several scan
rates, so match FPP's panel size setting to the ones you have.

The daemon notices when fppd restarts or the wall is resized and reattaches within about 10
seconds, so FlightMatrix itself does not need a restart.

The headline is derived from the ADS-B callsign, not AeroAPI: an airline callsign is the
3-letter ICAO operator code plus the flight number (`SKW3291` -> `SKW 3291`), which is what
FlightAware and FR24 show. AeroAPI's `operator_iata` would give `OO 3291` instead. GA tail
numbers (`N355TH`) do not match the airline pattern and are shown whole.

### About the fonts

Hand-drawn bitmaps in `flightmatrix/font.py`, not TrueType. At this size TrueType gives grey
antialiased mush that a P5 panel cannot reproduce.

The detail font started at 3x5 and had to be widened. At three pixels M, N and W are the
same blob (so a word like WALL came out as MALL). It is now variable-width 4x5:
M and W get a fifth column because four pixels cannot hold both an inner peak and two outer
strokes, and punctuation is narrowed to buy the space back. The compass bearing is drawn as
a 5x5 arrow rather than N/NE/SW letters, which is where a misread letter would have mattered
most.

## Install

In FPP, open **Content Setup > Plugin Manager**, find FlightMatrix and press **Install**.

FPP installs the only dependency, `python3-requests`. The renderer is stdlib-only on purpose.

Uninstalling removes the settings, API keys and saved flights as well, so looking flights up again
uses new AeroAPI queries. On FPP 10.4 and later, **Reinstall** keeps them, and starts the display again
if it was running.

## Setup

All configuration is on **Content Setup > FlightMatrix - Setup**. Fields save when
you leave them, except the API keys: each of those has its own **Save** button.

1. **Overlay model.** Pick it from the dropdown. On a PocketScroller the panel is the
   auto-created `LED Panels` model, which is the default. Check the geometry first:
   ```bash
   curl -X PUT -d '{"RGB":[255,0,0]}' "http://localhost/api/overlays/model/LED%20Panels/fill"
   curl -X PUT -d '{"X":0,"Y":0,"RGB":[0,255,0]}' "http://localhost/api/overlays/model/LED%20Panels/pixel"
   ```
   Whole panel red, then one green pixel in the corner you expect. If it lands elsewhere the
   model's orientation or start corner is wrong. (Model names with spaces must be URL-encoded.)
2. **Location.** FlightMatrix uses the latitude and longitude in **FPP Settings > Localization**, which
   has its own lookup button. A new FPP says it is in Falcon, Colorado until you change that, and the
   Setup page warns you when it still does. Changes are picked up within about a minute.
3. **Units and radius.** Miles or kilometers, and how far out to look, up to 150 miles (241 km). Changing the unit does
   not convert the number, so re-enter it.
4. **Altitude floor.** This is the dial that decides what you see. Low (500 ft) shows
   everything including nearby general-aviation traffic, which usually has no filed route so
   the route line falls back to the origin airport or country. Raising it (~10000 ft) makes
   the wall favor airliners, which carry the airline, route and aircraft type. Tune to taste.
   Or tick **Prefer commercial airlines over personal aircraft**, a gentler way to the same end:
   an airline or cargo flight in range always takes the display, even from something closer, and
   small planes, private jets and flight schools still show when there is no airline around.
   Off by default.
5. **OpenSky.** Since 2026-03-18 basic auth is gone; it is OAuth2 client credentials now.
   Create an API client on your OpenSky account page and save the client id and secret.
   Blank falls back to anonymous access (~400 credits/day), which will not sustain a
   continuous display. Leave the poll interval at 30s or higher (see Lookup limits).
6. **Active hours (optional).** Pick a local start and end time to only poll during waking
   hours. Outside the window it makes no API calls and the panel shows OFF HOURS. Leave the
   start on "Always on" to poll around the clock. Overnight windows (e.g. 6 AM to 2 AM) work.
7. **Display (optional).** Set brightness (1-100%) and what to do when nothing is overhead: release
   the matrix to sequences (the default), blank it, or show a clock. The clock follows the time format
   in FPP's settings.
8. **AeroAPI (optional).** A FlightAware AeroAPI key adds airline name, origin/destination
   and aircraft type. Without it you still get callsign, altitude, speed, distance and
   bearing. GA aircraft have no filed route even with AeroAPI on.
9. Press **Restart**. Tick **Start automatically when FPP starts** if you want it to survive
   a reboot.

### Sharing the matrix with a show

**Flights cover a running show.** While FlightMatrix is running it takes over the matrix whenever an
aircraft is in range, even during a sequence. With the idle setting on release, sequences show between
aircraft; blank and clock cover them all the time. For a show, use FPP's Scheduler to run the
**FlightMatrix Stop** command before it and **FlightMatrix Start** after it.

## Verify

```bash
# geometry, with labelled corner markers and fake flight data (stops flights, clears after a minute)
scripts/flightmatrixctl.sh test

# OpenSky credentials and a live bounding-box query
python3 -m flightmatrix.auth

# renderer with no panel involved: writes a PNG, 64x32 unless told otherwise
python3 -m flightmatrix.render --dump /tmp/frame.png
python3 -m flightmatrix.render --dump /tmp/scrolled.png --seconds 3
python3 -m flightmatrix.render --dump /tmp/wall.png --width 320 --height 192

# offline test suite, no network and no FPP
python3 -m unittest discover -s tests -t .
```

Then Start it from the setup page and watch a real aircraft. Cross-check the readout against
FlightRadar24 for the same plane. **Status > FlightMatrix - Status** has a panel preview that
refreshes every 10 seconds; it shows the pixels FPP is really sending, so sequences and the test
pattern appear there too. You can also read back exactly what is on the panel with
`GET /api/overlays/model/LED%20Panels/data`.

## Lookup limits

AeroAPI needs your own FlightAware account, which may charge you for lookups, so the module is built
around not calling it:

- results cached on disk per callsign, default 30 day TTL, because a flight number keeps
  much the same schedule from one day to the next
- one query returns about two weeks of legs for a flight number, and all of them are kept. Airlines
  use one number for several legs (there and back, or different routes on different days), so
  `legs.py` picks the right one for each sighting from the time and from what the aircraft is doing:
  one descending beside an airport is arriving there. A flight is asked about again only when none
  of its saved legs explains what is overhead, and then at most every 12 hours
- misses cached for 24 hours so an unroutable callsign is not retried all afternoon
- a hard daily cap. Once hit, lookups stop until midnight and cached callsigns keep working.
  The cap being hit is deliberately never cached as an answer.
- saved flights are deleted once they pass the TTL, or all at once with **Clear Flight Cache**
- the cache is bounded by `AeroApiMaxEntries` (default 10000), dropping the oldest past that.
  10000 flights is a few MB and more than a single airport sees, so it rarely evicts anything;
  it is just a backstop against unbounded growth.

**The TTL is the real lever.** A longer `AeroApiCacheDays` means a given flight number is reused for
that long instead of looked up again, so recurring traffic, which is most of it near an airport, takes
one query and then nothing for the TTL window.

Watch **Status > FlightMatrix - Status** for queries used today.

### OpenSky (not AeroAPI) has its own budget

OpenSky's authenticated budget is about 4000 requests/day, so polling faster than every ~22s
exhausts it and the API returns 429. The poll interval is therefore floored at 30s (the daemon
enforces it even if the setting is lower), and on a 429 it backs off for the window OpenSky
asks for instead of hammering. When OpenSky cannot be reached at all, retries slow down to one every
5 minutes. When it is being throttled the panel shows OPENSKY LIMIT rather
than pretending the sky is empty. **Active hours** stretch this further: a 7 AM to 11 PM window
is 16h of polling instead of 24h, and overnight it spends nothing.

### Idle display states

When there is no aircraft to show, the clock idle mode labels *why*: `NO TRAFFIC` (nothing in
range), `OFF HOURS` (outside the active-hours window), `OPENSKY LIMIT` (rate-limited), or
`NO NETWORK` (the FPP cannot reach the internet), `CHECK CLOCK` (the FPP's date is wrong, so OpenSky's certificate is rejected as "not yet
valid"). For `CHECK CLOCK`, check the NTP server in FPP Settings > Time: it must be a plain
hostname such as `pool.ntp.org`, without `https://`. It can also show briefly after a power-up
until the clock syncs.

## Settings

Stored in `/home/fpp/media/config/plugin.fpp-FlightMatrix`:

| Key | Meaning |
|---|---|
| `OverlayModel` | Pixel Overlay Model name (default `LED Panels`) |
| `Units` | `mi` or `km` |
| `Radius` | search radius, in `Units`, at most 150 miles (legacy `RadiusKm` still honoured) |
| `AltFloorFt`, `AltCeilingFt` | altitude band to show |
| `PreferAirlines` | `1` puts airlines ahead of small planes, however close; default `0` |
| `Fps` | render frame rate, 1 to 30 (scroll smoothness only) |
| `Brightness` | output brightness 1-100% (default 100); dims everything FlightMatrix draws |
| `AccentColor`, `TextColor` | hex colors |
| `ShowLogos` | `1` shows airline logos on walls with room (default), `0` turns them off |
| `SantaTracker` | `1` shows Santa instead of flights while NORAD tracks him on Christmas Eve; default `0` |
| `SantaDemo` | `1` repeats a recorded piece of his flight on any day; default `0` |
| `IdleMode` | `release` (default), `blank` or `clock` when nothing is in range |
| `PollIntervalSec` | OpenSky poll cadence, 30 to 3600 (see Lookup limits) |
| `ActiveStart`, `ActiveEnd` | local `HH:MM` window to poll within; empty = always on |
| `AeroApiEnabled`, `AeroApiDailyCap`, `AeroApiCacheDays`, `AeroApiMaxEntries` | AeroAPI (see Lookup limits) |
| `AutoStart` | start the daemon when fppd starts |

The location and the 12 or 24 hour clock are FPP's own settings (`Latitude`, `Longitude`, `TimeFormat`),
read through its API.

FPP lets anyone on the network read that file, so the API keys are not in it. They are in
`/home/fpp/media/plugindata/fpp-FlightMatrix/credentials.json`, readable only by FPP itself, along with
the flight cache. What the Status page shows is in `/dev/shm/fpp-FlightMatrix/`, in RAM, to spare the SD
card. The Setup page can replace or remove a key but never shows
one. Keys saved by versions before 1.4.0 are moved there on update.

## Layout of the repo

```
pluginInfo.json           FPP plugin manifest
menu.inc                  status / content / help menu entries
content.php               settings page (auto-saving fields + controls)
status.php                runtime status from the daemon's state file, plus the panel preview
location.php              shows which location is in use, on both pages
api.php                   /api/plugin/fpp-FlightMatrix/{status,credentials,clearcache}
about.php                 help page
HELP.md                   known problems and fixes
commands/                 FlightMatrix Start / Stop / Restart / Test Pattern, also used by the Setup page
callbacks.sh              lets FPP load the commands without an fppd restart
scripts/flightmatrixctl.sh  the one place that starts, stops and tests the daemon
scripts/fpp_install.sh    moves files from older versions, restarts a running daemon
scripts/postStart.sh      autostart with fppd, if enabled in settings
scripts/fpp_uninstall.sh  removes everything, unless FPP says it is a reinstall
scripts/preStop.sh        release the overlay model before fppd goes down
flightmatrix/settings.py    reads the plugin's settings file and FPP's location; limits and units
flightmatrix/migrate.py     moves keys and files left by versions before 1.4.0
flightmatrix/turn.py        lets one thing draw on the panel at a time
flightmatrix/auth.py        OpenSky OAuth2 tokens
flightmatrix/opensky.py     state vectors; swap this module for a dump1090 feed later
flightmatrix/selector.py    which aircraft to show, with hysteresis
flightmatrix/aeroapi.py     AeroAPI with disk cache and daily cap
flightmatrix/logos.py       airline logos: stdlib PNG reader, shrink, cache
logos/                      the logo files, by ICAO airline code; not under this license
flightmatrix/santa.py       Santa's position from the NORAD Tracks Santa route
flightmatrix/santa_demo.json  the recording the Santa demo plays
flightmatrix/legs.py        which leg of a flight number is the one overhead
flightmatrix/airports.csv   airport positions, from OurAirports (public domain)
flightmatrix/font.py        the bitmap fonts and bearing arrows
flightmatrix/render.py      frame composition, stdlib only
flightmatrix/output.py      sends frames to FPP
flightmatrix/worker.py      runs web lookups beside the display
flightmatrix/problems.py    what is wrong now, logged once
flightmatrix/daemon.py      the loop
tests/                    offline tests
```

## FPP compatibility notes

Learned on 9.5.3 and 10.x. The plugin now supports FPP 10.0 and later:

- **Saving the LED Panels page restarts fppd by exec-ing itself.** The pid does not change and
  `preStop.sh` / `postStart.sh` do not run, but the overlay comes back disabled and frames
  sent to it go nowhere. `OverlayOutput.stale()` watches fppd's uptime for this.
- **`clear` is a GET, not a PUT**, on 9.5.x (`PUT .../clear` 404s). `output.py` tries GET
  first and falls back to PUT.
- **A raw frame starting with `{` (0x7B) is taken for JSON** and refused with a 400, even sent as
  `application/octet-stream`. `output.py` changes that byte by one.
- **The model endpoint can briefly return JSON `null`** right after startup. `model_info()`
  retries rather than crashing on `None`.
- **fppd waits for a plugin's commands and hooks to finish.** So the control script only hands work
  over and returns; a lock keeps an outgoing and an incoming daemon from drawing at once.
- **Plugin `api.php` files are all `require_once`d into one process.** Two files declaring the
  same function name is a fatal that takes down the *entire* FPP API, not just the plugin.
  If you back up the plugin folder by hand, keep the copy **outside** the plugins directory, never as
  a `.bak` sibling inside it.
- **`PrintSettingText` does not save**; only `PrintSettingTextSaved` wires the auto-save.
  Every text field here uses the saving variant.
- **`PrintSettingSelect` saves the array value and displays the key**, so the model dropdown
  is built as `[label => name]`, not `[name => label]`.

## Known limits

- The 4x5 font is uppercase only. Anything else renders as a blank.
- OpenSky positions lag several seconds and coverage has gaps; the selector holds an
  aircraft for two and a half poll intervals (75 seconds at the default) to ride that out.
- GA aircraft usually have no filed route, so their route line shows origin airport or
  registration country even with AeroAPI on. Raise the altitude floor to favor airliners.

## Later

An RTL-SDR feeding dump1090 removes the API limits, the auth, and the lag entirely.
`opensky.py` is deliberately behind a two-symbol interface (`Aircraft`, `fetch()`) so a
`dump1090.py` sibling drops in without the renderer or selector changing.
