# FlightMatrix help

Known problems and how to fix them. If yours is not here, please
[open an issue](https://github.com/TurtleThumper/fpp-FlightMatrix/issues) with your FPP version,
your cape or hat, your panel type and layout, and the log.

**Start here:** open **Status > FlightMatrix - Status** and compare the Panel Preview with the
real panel. The preview shows the pixels FPP is sending.

- Preview wrong too: the problem is in FlightMatrix or its settings.
- Preview fine, panel wrong: the problem is in FPP's panel setup, its panel driver, or the wiring.

The log is `plugin-fpp-FlightMatrix.log`, in FPP's File Manager under Logs.

| What you see | Go to |
|---|---|
| Small text garbled, large text fine | [Garbled small text](#garbled-small-text-on-fpp-100-beaglebone-and-pocketbeagle) |
| Panel black, Status says running | [Black after changing the panel layout](#panel-goes-black-after-changing-the-panel-layout) |
| Error mentions `-- none --` | [Overlay model not available](#overlay-model----none----not-available) |
| Panels in the wrong order or upside down | [Panels in the wrong place](#panels-in-the-wrong-place) |
| `CHECK CLOCK`, `NO NETWORK`, `OPENSKY LIMIT`, `OFF HOURS`, `NO TRAFFIC` | [Messages on the panel](#messages-on-the-panel) |
| Flights without a route | [Missing routes](#missing-routes) |
| `SET LOCATION`, or flights from Colorado | [Set your location](#set-your-location) |
| A button says FPP could not run the command | [Buttons do nothing](#buttons-do-nothing) |
| Santa is not showing | [Santa Tracker](#santa-tracker) |
| No airline logo | [Missing logos](#missing-logos) |
| "FPPOS upgraded, plugins must be reinstalled" | [After an FPP OS upgrade](#after-an-fpp-os-upgrade) |

## Panel problems

### Garbled small text on FPP 10.0 (BeagleBone and PocketBeagle)

**You see:** single-pixel text with missing or shifted pixels and blue or yellow edges. Text drawn
at 2x or larger looks fine, and so does the Panel Preview.

**Affects:** FPP 10.0, 10.1 and 10.2, on BeagleBone and PocketBeagle capes whose
panel clock is on a GPIO pin. Confirmed on a PocketBeagle with a PocketScroller 2.0. FPP 9.x is
not affected.

**Cause:** an FPP bug, not FlightMatrix or your panels. FPP 10.0 began splitting panel output
across both of the board's PRUs. With a GPIO clock, the next pixel can arrive before the current
one has been clocked in, so a pixel bleeds into its neighbour. At 2x every pixel is doubled, which
mostly hides it.

**Fix:** upgrade to FPP 10.3 or later. To stay on the version you have, turn the split off. Run
this with your FPP's address, then restart FPPD:

```bash
curl -X PUT -H 'Content-Type: text/plain' -d '1' http://YOUR-FPP/api/settings/BBBMatrixNoSplitOutput
```

It is safe to leave on after upgrading. To undo it, send `0` instead and restart FPPD.

FPP's own fix: [e866c8a8c](https://github.com/FalconChristmas/fpp/commit/e866c8a8c).

### Panel goes black after changing the panel layout

**You see:** a black panel after saving FPP's LED Panels page or restarting FPPD, while Status
still says the daemon is running.

**Cause:** FPPD restarted and replaced the buffer FlightMatrix draws into. Versions before
2026-12-24 did not notice.

**Fix:** update the plugin. It now reconnects by itself, usually within 10 to 15 seconds. On an
older version, press **Restart** on the FlightMatrix Setup page.

### Overlay model '-- none --' not available

**Cause:** the Setup page used to offer a "none" entry that saved that text as the model name.

**Fix:** update the plugin, which then uses `LED Panels`. Or pick your model again on the Setup
page and press **Restart**.

If the error names a real model, check that it exists under Input/Output Setup > Pixel Overlay
Models. FPP creates `LED Panels` itself once a panel output is set up and enabled.

### Panels in the wrong place

Press **Test Pattern** on the Setup page. The corners should be red top left, green top right,
blue bottom left and white bottom right. If they are not, correct the panel order or orientation
on FPP's LED Panels page. The pattern clears itself after a minute. It stops flights; press
**Restart** to bring them back.

### Text is tiny, or does not fill the wall

Check **Detected wall** on the Setup page. If it does not match your wall, correct the panel size
and layout on FPP's LED Panels page and restart FPPD. If it does, update the plugin: versions
before 2026-12-24 drew everything at single-panel size.

## Messages on the panel

These appear when the idle mode is set to show a clock.

| Message | Meaning | What to do |
|---|---|---|
| `NO TRAFFIC` | Nothing in range | Widen the radius or altitude band if you expected something |
| `OFF HOURS` | Outside your active hours | Change the active hours on Setup |
| `OPENSKY LIMIT` | OpenSky's daily budget is used up | Wait for it to reset, keep the poll interval at 30 or more, and set active hours |
| `NO NETWORK` | The FPP cannot reach the internet | Check its cable or Wi-Fi, and your router. Flights come back by themselves, within about 5 minutes |
| `CHECK CLOCK` | The FPP's date is wrong, so secure connections fail | In FPP Settings > Time, set the NTP server to a plain hostname such as `pool.ntp.org`, without `https://` |

`CHECK CLOCK` can also show briefly after power-up, until the clock syncs.

## Setup

### Set your location

FlightMatrix uses FPP's own location. Set the latitude and longitude in **FPP Settings > Localization**,
which has a lookup button. The display follows within about a minute. A new FPP says it is in Falcon,
Colorado until you change that, so you would see aircraft from there.

Versions before 1.6.0 had their own location on the Setup page. It is no longer used, so check that
FPP's is right after updating.

### Flights cover my show

While FlightMatrix is running it takes over the matrix whenever an aircraft is in range, even during a
sequence. Schedule the **FlightMatrix Stop** command before the show and **FlightMatrix Start** after it.
Between aircraft, sequences only show if the Setup page's idle setting is **Release back to sequences**.

### Buttons do nothing

The buttons run FPP commands, so FPPD has to be running. If the plugin was only just installed and
FPP does not know the commands yet, restart FPPD once.

### Your keys are blank on the Setup page

That is on purpose. **Saved** beside a key means it is stored; it is never shown again. To change one,
paste the new value, press **Save**, then **Restart**.

Versions before 1.4.0 kept keys in a settings file that anyone on your network could read, and that
FPP backups include. Updating moves them. If other people use your network, or you have shared a
backup, make new keys with OpenSky and FlightAware.

## Flight data

### Missing routes

- Routes come from FlightAware AeroAPI. Without a key and **Enable AeroAPI lookups** ticked, you
  get callsign, altitude, speed and distance only.
- If **Last error** on the Status page names FlightAware, start there. HTTP 401 means the API key is wrong.
- Private aircraft usually have no filed route.
- Once the daily lookup cap is reached, new flights show no route until midnight.
- On walls that list nearby flights, routes fill in one per second. A narrow list has no room for
  them.

### Wrong routes

Versions before 1.2.1 often showed the wrong route for flight numbers used on more than one leg,
such as there and back, or a trip still two days away. Update the plugin; routes saved by older
versions are ignored, so each flight is looked up once more the next time it appears.

If a route is still wrong, please open an issue with the flight number, the date and time, and what
it showed. A long **Cache TTL** can keep an old schedule alive, so 30 days is a good setting.

### Missing logos

- Only walls with spare width show a logo. 3x3 P5 does; a single panel, 2x2, 3x4 and 5x6 P5 do not.
- Private aircraft have no airline, and some airlines are not in the collection.
- The first time an airline appears, its logo can take a second to show.
- Check that **Show airline logos** is ticked on the Setup page, then press **Restart**.

### Santa Tracker

- Tick **Show Santa instead of flights** on the Setup page and allow about 10 seconds.
- He only shows while NORAD has him flying. In 2026 that was 4:00 AM on December 24 to 3:14 AM on
  December 25, US Mountain time.
- To see it on any other day, tick **Play the Santa demo**. If flights never come back, check that
  the demo is unticked.
- NORAD's data is not a published API and may change. If the log says "Could not update Santa's
  route" year after year, please open an issue.

### No flights at all

Check **Last error** on the Status page, then the location FPP has, and the search radius and altitude band on
Setup. Without OpenSky credentials you only get about 400 requests a day, which runs out quickly.

## After an FPP OS upgrade

FPP may warn "FPPOS upgraded, plugins must be reinstalled". Use **Reinstall All** on FPP's Plugins
page.
