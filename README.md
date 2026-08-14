---
type: xlights
project: FlightMatrix
kind: plugin
role: Developer
status: "Active"
location: Syracuse, UT
---

# fpp-FlightMatrix

Live ADS-B flight display for an FPP matrix. Polls OpenSky for aircraft overhead, optionally
enriches with FlightAware AeroAPI, and renders to a Pixel Overlay Model.

**Deployed and running** on a PocketBeagle (Kulp PocketScroller 2.0 cape, one P5 64x32 HUB75
panel) on FPP 9.5.3. The auto-created `LED Panels` overlay model is the panel.

## Why this is not a port of TheFlightWall

[TheFlightWall_OSS](https://github.com/AxisNimble/TheFlightWall_OSS) is ESP32 firmware:
C++/PlatformIO/FastLED, driving 20 chained WS2812 16x16 panels on a single data line at
160x32. The repo is `firmware/`, `brackets/`, `images/` and nothing else. None of the output
path, the pixel geometry, or the render loop transfers to a PocketBeagle driving HUB75
through the PRUs, and FPP already owns the panel.

So this shares the idea and nothing else. Both projects are Apache-2.0; see NOTICE.

## How it draws

FPP exposes each Pixel Overlay Model's frame buffer as POSIX shared memory specifically so
external programs can draw into it. The layout is `PixelOverlayModel::OverlayBufferData` in
FPP's `src/overlays/PixelOverlayModel.h`:

```
offset 0   uint32  width
offset 4   uint32  height
offset 8   uint32  flags   bit 0 = dirty, bits 8-15 = bytes per pixel (0 means 3)
offset 12  uint8[] data    width * height * bpp, row-major RGB(W)
```

The write path is: `PUT /api/overlays/model/<name>/mmap` to make fppd create the object,
mmap `/dev/shm/FPP-Model-Overlay-Buffer-<name>`, write pixels, set the dirty bit last. fppd
flushes it on the next output pass. The per-pixel REST endpoint would be 2048 HTTP calls a
frame; this is one memcpy.

Nothing here restarts `fppd` or touches channel data directly. Set the model state back to
Disabled and sequences take the panel straight back.

> The daemon runs as **root** (the control script launches it under `sudo`). fppd creates
> the shared-memory buffer as root, so an external writer has to be root too or `os.open()`
> gets EACCES. The web UI launches the control script as the non-root `fpp` user, which is
> why the sudo hop is there. FPP images give `fpp` passwordless sudo.

## Layout at 64x32

```
y 0-6     headline, 5x7, accent    DAL 887          ICAO callsign prefix + flight number
y 9-13    route, 4x5               JFK > SLC         needs AeroAPI
y 15-19   type and altitude, 4x5   A21N 10900FT      type needs AeroAPI
y 21-25   distance and speed, 4x5  21MI 300KT        plus a bearing arrow at the right
y 30-31   proximity bar            full overhead, empty at the search radius
```

Lines longer than their window scroll individually, with a pause at the start of each cycle
so the first characters are readable. Other panel sizes work; the bar drops off anything too
short and the rows simply have more or less room.

The headline is derived from the ADS-B callsign, not AeroAPI: an airline callsign is the
3-letter ICAO operator code plus the flight number (`SKW3291` -> `SKW 3291`), which is what
FlightAware and FR24 show. AeroAPI's `operator_iata` would give `OO 3291` instead. GA tail
numbers (`N355TH`) do not match the airline pattern and are shown whole.

On a panel at least 14x14, a small mark for the airline claims the top-right 14x14 pixels -
any row that shares y-space with it (the headline, and now the route row too at this size)
has its scroll window narrowed to keep long text from scrolling underneath it; rows further
down are unaffected. See "About the
airline logos" below.

### Wider panels

A panel at least 64+32=96px wide (any height, so long as it is at least 32px) keeps the exact
64px-wide layout above, and gains a dedicated 32x32 column to the right of it for a bigger
version of the airline mark - instead of the small 14x14 corner one - vertically centered in
the panel's height. Text still uses the full 64px it always has; the extra width is the mark's
alone, not shared with any row, so nothing needs to narrow around it the way the small corner
mark does. A panel wide enough for the small mark but not the extra 32px (under 96px) keeps the
classic top-right corner mark instead.

### About the fonts

Hand-drawn bitmaps in `flightmatrix/font.py`, not TrueType. At this size TrueType gives grey
antialiased mush that a P5 panel cannot reproduce.

The detail font started at 3x5 and had to be widened. At three pixels M, N and W are the
same blob (so a word like WALL came out as MALL). It is now variable-width 4x5:
M and W get a fifth column because four pixels cannot hold both an inner peak and two outer
strokes, and punctuation is narrowed to buy the space back. The compass bearing is drawn as
a 5x5 arrow rather than N/NE/SW letters, which is where a misread letter would have mattered
most.

### About the airline logos

The **Show airline logos** setting (on by default) can turn this whole feature off - no
lookup, no download, no reserved column, every text row gets the panel's full width back,
same as a GA tail number that never matches an airline callsign in the first place.

This project doesn't ship any airline's logo art itself - it's public, and airline logos are
trademarked. Instead, the first time a given ICAO operator code is seen (the same code the
headline already splits a callsign into, e.g. `DAL` from `DAL1234`), your own device
downloads that logo from the
[sexym0nk3y/airline-logos](https://github.com/sexym0nk3y/airline-logos) GitHub project and
caches the raw file under this plugin's data directory
(`plugindata/fpp-FlightMatrix-cache/airline_logos/`), so it isn't re-downloaded on every
restart. That source repo carries no explicit license, so there's no clear grant to
redistribute these - this is meant for personal, non-commercial use on your own panel, not a
claim that this is clear for commercial redistribution.

Decoding needs Pillow (see Install below) - a genuinely optional dependency, unlike
`requests`. `flightmatrix/render.py` and the rest of the render hot path stay Pillow-free on
purpose (it is only ever imported inside `flightmatrix/logos.py`, and only when actually
processing a download): the cached result there is a flat, pre-cropped, pre-sized RGB byte
buffer a frame just blits, no imaging library involved at render time. Without Pillow
installed, offline, or for an operator with no logo in that repo, the flight shows a bundled
default mark (a plain plane silhouette, `flightmatrix/assets/default_logo_*.rgb`) instead of
no mark at all - shipped as the same kind of pre-rendered flat RGB buffer a real logo decodes
to, so showing it needs no Pillow either, even when Pillow is what's missing. An operator code
confirmed to have no logo (a 404) is remembered so it isn't retried every time that airline is
seen again; a merely transient failure (a network hiccup) is not, so it is retried on a later
sighting instead of being stuck on the default because of one bad poll. GA tail numbers, which
don't match the airline callsign pattern at all, never reserve a logo box or attempt a lookup
in the first place.

The downloaded art is a padded square with a lot of transparency around the actual mark, so
it is cropped to its alpha channel's real bounding box before being downsized - filling as
much of the tiny 14x14 (or 32x32, see "Wider panels" above) box as the mark's own aspect ratio
allows, composited onto black so a transparent source pixel matches the panel's own background
rather than showing as a box. The downsize itself uses Pillow's LANCZOS resampling (real
antialiasing, not a blocky nearest scale) since it happens once per operator code, not on the
render hot path, so the extra quality is free. The bundled default was put through this exact
same pipeline once, offline, so it looks and sits identically to a real downloaded mark.

## Install

### Locally

```bash
cd /home/fpp/media/plugins
git clone https://github.com/TurtleThumper/fpp-FlightMatrix.git
./fpp-FlightMatrix/scripts/fpp_install.sh
```

Then restart `fppd` once, so it picks up `commands/descriptions.json` and the
FlightMatrix Start / FlightMatrix Stop commands become available to playlists.

Only hard dependency is `python3-requests`. The renderer is stdlib-only on purpose.
Optionally, `apt-get install -y python3-pil` (or `pip install Pillow`) enables real
downloaded airline logos (see "About the airline logos" above) - skip it and every flight
just shows no mark in the top-right corner instead.

### FPP Plugin

Search for this json file in the top of the FPP Plugin Page. 
https://github.com/TurtleThumper/fpp-FlightMatrix/blob/main/pluginInfo.json

## Setup

All configuration is on **Content Setup > FlightMatrix - Setup**. There is no Save button; FPP
fields auto-save when they lose focus.

1. **Overlay model.** Pick it from the dropdown. On a PocketScroller the panel is the
   auto-created `LED Panels` model, which is the default. Check the geometry first:
   ```bash
   curl -X PUT -d '{"RGB":[255,0,0]}' "http://localhost/api/overlays/model/LED%20Panels/fill"
   curl -X PUT -d '{"X":0,"Y":0,"RGB":[0,255,0]}' "http://localhost/api/overlays/model/LED%20Panels/pixel"
   ```
   Whole panel red, then one green pixel in the corner you expect. If it lands elsewhere the
   model's orientation or start corner is wrong. (Model names with spaces must be URL-encoded.)
2. **Location.** Defaults to **Use FPP's system location** - the Latitude/Longitude already
   set under FPP's own System Settings, since that is usually already where the display lives.
   Uncheck it to enter a postal code and press **Look Up** (uses zippopotam.us, free, no key),
   or type latitude/longitude directly instead. Look Up writes the coordinates into the
   settings; the daemon never geocodes at runtime. The manual fields stay saved either way, so
   toggling the checkbox back and forth never loses what was entered there.
3. **Units and radius.** Miles or kilometers, and how far out to look. Changing the unit does
   not convert the number, so re-enter it.
4. **Altitude floor.** This is the dial that decides what you see. Low (500 ft) shows
   everything including nearby general-aviation traffic, which usually has no filed route so
   the route line falls back to the origin airport or country. Raising it (~10000 ft) makes
   the wall favor airliners, which carry the airline, route and aircraft type. Tune to taste.
5. **Prefer commercial airlines over personal aircraft.** A gentler alternative (or companion)
   to raising the altitude floor: instead of excluding GA traffic outright, an in-range airline
   flight always takes over the display from GA - even a closer one - while a lone GA aircraft
   still shows normally whenever nothing commercial happens to be around. Off by default.
6. **OpenSky.** Since 2026-03-18 basic auth is gone; it is OAuth2 client credentials now.
   Create an API client on your OpenSky account page and paste the client id and secret.
   Blank falls back to anonymous access (~400 credits/day), which will not sustain a
   continuous display.
7. **AeroAPI (optional).** A FlightAware AeroAPI key adds airline name, origin/destination
   and aircraft type. Without it you still get callsign, altitude, speed, distance and
   bearing. GA aircraft have no filed route even with AeroAPI on.
8. Press **Restart**. Tick **Start automatically when FPP starts** if you want it to survive
   a reboot.

**Content Setup > FlightMatrix - Status** shows a live preview of exactly what the daemon is
about to push to the panel - the same in-memory frame, not a separate render or a read-back
from the overlay model itself - so you can confirm it's drawing what you expect without
needing to be standing in front of the actual hardware. Its **Refresh** button forces an
immediate OpenSky poll and drops whatever aircraft is currently showing, so a different one
(whatever is nearest right now) takes over immediately rather than waiting on the poll
interval and the selector's own sticky hold (`flightmatrix/selector.py`: a challenger has to
be meaningfully closer to displace the current pick, and the current pick survives briefly
going unreported, so the display does not flap between two similar-distance aircraft) -
handy for checking the display without waiting around for it to naturally move on. It sends
the running daemon `SIGUSR1`; unlike **Restart**, the daemon process itself is never torn
down.

## Verify

```bash
# geometry, with labelled corner markers and fake flight data (writes the panel; needs root)
sudo scripts/flightmatrixctl.sh test

# OpenSky credentials and a live bounding-box query
python3 -m flightmatrix.auth

# postal-code lookup
python3 -m flightmatrix.geocode 84075 us

# renderer with no panel involved: writes a 64x32 PNG
python3 -m flightmatrix.render --dump /tmp/frame.png
python3 -m flightmatrix.render --dump /tmp/scrolled.png --seconds 3

# offline test suite, no network and no FPP
python3 -m unittest discover -s tests -t .
```

Then Start it from the setup page and watch a real aircraft. Cross-check the readout against
FlightRadar24 for the same plane. You can read back exactly what is on the panel with
`GET /api/overlays/model/LED%20Panels/data`.

## Cost control

AeroAPI bills per query, so the module is built around not calling it:

- results cached on disk per callsign, default 30 day TTL, because a flight number flies the
  same route almost every day
- misses cached for 24 hours so an unroutable callsign is not retried all afternoon
- a hard daily cap. Once hit, lookups stop until midnight and cached callsigns keep working.
  The cap being hit is deliberately never cached as an answer.
- the cache is bounded by `AeroApiMaxEntries` (default 10000), dropping the oldest past that.
  10000 flights is a few MB and more than a single airport sees, so it rarely evicts anything;
  it is just a backstop against unbounded growth.

**The TTL is the real lever for spend.** A longer `AeroApiCacheDays` means a given flight
number is reused for that long instead of re-looked-up, so recurring traffic (which is most
of it near an airport) costs one query and then nothing for the TTL window. The deployed
PocketBeagle runs TTL 365 days, cap 250/day. Real cost has been ~$0.005 per unique flight.

Watch **Status > FlightMatrix - Status** for queries used today.

## Settings

Stored in `/home/fpp/media/config/plugin.fpp-FlightMatrix`:

| Key | Meaning |
|---|---|
| `OverlayModel` | Pixel Overlay Model name (default `LED Panels`) |
| `UseFppLocation` | `1` (default) uses FPP's own System Settings location instead of the two below |
| `ZipCode`, `Country`, `PlaceLabel` | last postal-code lookup (Country is a zippopotam.us code) |
| `Latitude`, `Longitude` | manual home position, decimal degrees - only used when `UseFppLocation` is off |
| `Units` | `mi` or `km` |
| `Radius` | search radius, in `Units` (legacy `RadiusKm` still honoured) |
| `AltFloorFt`, `AltCeilingFt` | altitude band to show |
| `PreferAirlines` | `1` lets an in-range airline flight take over the display from GA, even a closer one |
| `ShowLogo` | `1` (default) draws the airline mark; `0` skips the lookup and gives text rows the full width back |
| `Fps` | render frame rate (scroll smoothness only) |
| `AccentColor`, `TextColor` | hex colors |
| `IdleMode` | `blank`, `clock`, or `release` when nothing is in range |
| `PollIntervalSec` | OpenSky poll cadence |
| `OpenSkyClientId`, `OpenSkyClientSecret` | OAuth2 client credentials |
| `AeroApiEnabled`, `AeroApiKey`, `AeroApiDailyCap`, `AeroApiCacheDays`, `AeroApiMaxEntries` | AeroAPI (see cost control) |
| `AutoStart` | start the daemon when fppd starts |

## Layout of the repo

```
pluginInfo.json           FPP plugin manifest
menu.inc                  status / content / help menu entries
content.php               settings page (auto-saving fields + zip lookup + controls)
status.php                runtime status, reads the daemon's state file
api.php                   /api/plugin/fpp-FlightMatrix/{status,start,stop,restart,test,geocode/:code}
about.php                 help page
commands/                 FlightMatrix Start / Stop, for playlists and schedules
scripts/flightmatrixctl.sh  the one place that starts, stops and pokes the daemon (sudo-launches it)
scripts/fpp_install.sh    dependencies, directories, restart flag
scripts/postStart.sh      autostart with fppd, if enabled in settings
scripts/preStop.sh        release the overlay model before fppd goes down
flightmatrix/settings.py    reads FPP's plugin settings file; unit + radius conversion
flightmatrix/geocode.py     postal code -> lat/lon (zippopotam.us)
flightmatrix/auth.py        OpenSky OAuth2 tokens
flightmatrix/opensky.py     state vectors; swap this module for a dump1090 feed later
flightmatrix/selector.py    which aircraft to show, with hysteresis
flightmatrix/aeroapi.py     AeroAPI with disk cache and daily cap
flightmatrix/font.py        the bitmap fonts and bearing arrows
flightmatrix/render.py      frame composition, stdlib only
flightmatrix/output.py      the shared-memory writer
flightmatrix/daemon.py      the loop; writes its own pid file
tests/                    offline tests (56)
```

## FPP 9.5.x compatibility notes

Learned deploying against 9.5.3, coded defensively for both old and new builds:

- **`clear` is a GET, not a PUT**, on 9.5.x (`PUT .../clear` 404s). `output.py` tries GET
  first and falls back to PUT.
- **The model endpoint can briefly return JSON `null`** right after startup. `model_info()`
  retries rather than crashing on `None`.
- **Plugin `api.php` files are all `require_once`d into one process.** Two files declaring the
  same function name is a fatal that takes down the *entire* FPP API, not just the plugin.
  The install script therefore keeps backups **outside** the plugins directory
  (`/home/fpp/media/plugin-backups`), never as a `.bak` sibling inside it.
- **`PrintSettingText` does not save**; only `PrintSettingTextSaved` wires the auto-save.
  Every text field here uses the saving variant.
- **`PrintSettingSelect` saves the array value and displays the key**, so the model dropdown
  is built as `[label => name]`, not `[name => label]`.

## Known limits

- The 4x5 font is uppercase only. Anything else renders as a blank.
- OpenSky positions lag several seconds and coverage has gaps; the selector holds an
  aircraft for 30 seconds without a report to ride that out.
- GA aircraft usually have no filed route, so their route line shows origin airport or
  registration country even with AeroAPI on. Raise the altitude floor to favor airliners.
- The daemon needs root (for the shm buffer) and passwordless sudo for the web user. Both
  hold on stock FPP images; a hardened image that removes fpp's sudo would need the daemon
  run some other way.

## Later

An RTL-SDR feeding dump1090 removes the API limits, the auth, and the lag entirely.
`opensky.py` is deliberately behind a two-symbol interface (`Aircraft`, `fetch()`) so a
`dump1090.py` sibling drops in without the renderer or selector changing.

## Upcoming Features

- More panel layout sizes of 2x2 and 2x4 and 3x4
- Add Airline logos for the flights to the larger layouts (done for wider panels - see
  "Wider panels" above; taller/multi-row layouts still to do)
