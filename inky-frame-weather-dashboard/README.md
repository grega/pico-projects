# Inky Frame Weather Dashboard

A weather dashboard for the Pimoroni Inky Frame 7.3" E Ink display that fetches live weather data from the [Yr.no API](https://developer.yr.no/).

![DSCF3305](https://github.com/user-attachments/assets/48a00da3-b11b-46da-b9d3-e65492da8501)

***

This is similar to the "card" view that YR provides, eg. https://www.yr.no/en/content/2-2654991/card.html

(the values shown by the card can be used to verify the data shown on the Inky Frame)

See the YR docs on how to generate a card view URL for your location: https://developer.yr.no/doc/guides/available-widgets/

## Hardware Requirements

- [Pimoroni Inky Frame 7.3"](https://shop.pimoroni.com/products/inky-frame-7-3?variant=40541882056787) (Spectra 6 display)
- MicroSD card
- WiFi connection
- USB power (this version keeps the CPU awake to serve the status webserver; battery operation is not supported)

The snap-on case was sourced from [MakerWorld](https://makerworld.com/en/models/210940-inky-frame-7-3-clean-cover-snap-on-easy-print#profileId-230780) and printed using PLA.

## Setup Instructions

See Pimoroni's installation guide to get the firmware installed: https://github.com/pimoroni/inky-frame

In order to run the code locally, ie. to test the display output using `ascii.py`, (assumes [asdf](https://asdf-vm.com/)):

```
asdf install
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 1. Copy weather icons to SD card

1. Format the SD card as FAT32
2. Copy the `./weather-icons` directory onto the SD card
3. Insert the SD card into the Inky Frame

### 3. Configure

Configuration is split into two files:

- `secrets.py` - WiFi credentials only. Never pushed over the network.
- `config.py` - per-device settings (location, refresh interval). Round-tripped via `push.py`.

Create `secrets.py` on the Inky Frame's Pico:

```python
# secrets.py - WiFi credentials only
WIFI_SSID = "your-wifi-ssid"
WIFI_PASSWORD = "your-wifi-password"
```

And `config.py`:

```python
# config.py - Per-device runtime configuration
LOCATION_NAME = "Location name"
LATITUDE  = 00.0000  # max 4 decimal places
LONGITUDE = 00.0000  # max 4 decimal places
UTC_OFFSET_HOURS = 0  # eg. for BST use 1, for CEST use 2
SLEEP_INTERVAL_MINUTES = 60  # minutes between fetch + render cycles
MAX_STALE_MINUTES = 360  # keep last good reading on screen this long (6h) before showing an error
REBOOT_EVERY_HOURS = 6  # preventive reboot (replaces a scheduled refresh); 0 disables, max 144
WATCHDOG_ENABLED = True  # set False before long USB/REPL sessions (see Reliability)
```

The last three keys are optional - an older `config.py` without them gets these defaults.

On a failed fetch the device keeps the last good reading on screen and retries
sooner, backing off (5 → 10 → 20 → 40 min, capped at `SLEEP_INTERVAL_MINUTES`)
rather than blanking the panel. A transient outage therefore never replaces the
weather with an error. Only once the displayed data is older than
`MAX_STALE_MINUTES` does it fall back to the error screen - and that ceiling
holds even while WiFi is down, so a sustained outage can never strand day-old
weather on the panel.

### 4. Upload to Inky Frame

Bootstrap once over USB (with Thonny or `mpremote`): copy `main.py`, `webserver.py`, `dashboard.py`, `screen.py`, `logger.py`, `watchdog.py`, `ascii.py`, `weather_utils.py`, `config.py`, and `secrets.py` to the device.

`main.py` is the single entry point - it installs the log capture, mounts the SD card, connects to WiFi, starts the status webserver, then enters the fetch/render loop.

After the first boot, all subsequent code/config changes can be pushed over WiFi using [`push.py`](./push.py) (see below) - no need to re-plug USB.

## Pushing updates

[`push.py`](./push.py) is a small dev-side script that POSTs files to the device's webserver and triggers a reboot. The device's IP is printed on boot - write it to `.push_host` so `push.py` finds it automatically (or pass `--host <ip>`, or set the `INKY_HOST` env var).

```bash
echo "192.168.1.42" > .push_host

./push.py code                                # push main.py and reboot
./push.py file dashboard.py                   # push any .py file and reboot
./push.py file webserver.py dashboard.py      # push multiple files, reboot once at the end
./push.py config fetch                        # download device config.py into _device/config.py
./push.py config push                         # upload _device/config.py and reboot
./push.py reboot                              # just reboot
```

`secrets.py` is intentionally not pushable - credentials are bootstrapped once over USB and never traverse the LAN.

## Status dashboard

While the device is running, point a browser at `http://<device-ip>/` for a status page (auto-refreshes every 5s):

- **Device**: IP, local time, uptime, WiFi RSSI, free heap, heap after GC (incl. largest free block), watchdog state, SD logging state, firmware version.
- **Weather fetch**: location, last fetch age + status (with failure count), age of the data currently shown (flagged `stale, retrying` during an outage), next refresh ETA.
- Footer links: `/status` (JSON snapshot), `/logs` (rotating log on SD, 4 KB RAM fallback), `/logs?download=1` (save as `device.log`), `/ascii` (ASCII render of the latest weather), `/config` (current `config.py` source).
- Reboot button (POSTs to `/reboot`).

Useful for `curl`:

```bash
curl http://<device-ip>/status | jq
curl http://<device-ip>/logs
```

> The webserver pauses briefly (~30 s) during each e-ink redraw - refreshes will hang until the render completes, then resume.

### Logs

Every `print()` is mirrored to `/sd/logs/current.log` (rotating to `previous.log` at 64 KB, so SD usage stays bounded at ~128 KB). Logs survive reboots, so if the device fails mid-boot you can either pull the card or hit `/logs?download=1` after recovery to see what happened. Lines before the NTP sync are timestamped with seconds since boot (`[+12.345s]`); wall-clock timestamps thereafter.

`/logs` streams from SD in 1 KB chunks, so it works however fragmented the heap is. If an SD write fails, logging carries on in RAM, retries the card every 60 s, and writes the buffered lines once it's back; the dashboard's *SD logging* row shows when it's offline.

## Reliability

- **Network timeouts** - `requests.get` uses a 20 s socket timeout, so a stalled connection is retried rather than blocking forever.
- **Scheduled reboot** (`REBOOT_EVERY_HOURS`, default 6) - replaces the refresh due after that much uptime (boot fetches and renders immediately). Skipped while fetches are failing.
- **Watchdog** ([`watchdog.py`](./watchdog.py)) - resets the device if the main loop stops checking in for 15 min, or the chip wedges. Only arms after its timer has been seen ticking through an e-ink refresh; state is shown on the dashboard.
- **Crash guard** - an unhandled exception in the main loop is logged, then the device reboots.

Deliberate resets log `Rebooting: <reason>`; a `WDT_RESET` boot without one means the watchdog fired. Heap stats (`heap after gc: ...`) are logged after every cycle.

**USB / REPL:** once armed, the watchdog can't be turned off: it resets the device unless it's signalled every few seconds. After Ctrl-C the timer keeps signalling it, so the REPL stays usable; after a soft reset nothing does, so the device resets a few seconds later. For longer sessions, set `WATCHDOG_ENABLED = False` and run `./push.py config push` first.

## ASCII Output

The code can also be run in a standard Python environment (ie. not on the Inky Frame) to see the weather data printed in ASCII format in the console, this is pretty handy for testing without having to plug in the device / wait for the display to refresh for each change.

`ascii.py` reads `LOCATION_NAME`, `LATITUDE`, `LONGITUDE`, and `UTC_OFFSET_HOURS` from `config.py` (the same file pushed to the device). No `secrets.py` is needed for the ASCII harness.

Then run:

```bash
python ascii.py
```

```text
================================================================================
Weather for Location-Name
Thu 4th Dec
--------------------------------------------------------------------------------
Temperature:         7°C
Icon:                wi-cloudy.jpg

Cloud:               100%
Pressure:            996 hPa
Humidity:            84%
Precipitation:       0.0 mm
Wind:                6 m/s
Direction:           WSW
--------------------------------------------------------------------------------
Time       Temp    Icon                      Precip   Wind
--------------------------------------------------------------------------------
13-18      8°C     wi-cloudy.jpg             0.0 mm   6 m/s
18-00      4°C     wi-night-clear.jpg        0.0 mm   4 m/s
00-06      2°C     wi-night-alt-cloudy.jpg   0.0 mm   3 m/s
06-12      2°C     wi-cloudy.jpg             0.1 mm   3 m/s
================================================================================
```

## License

This project uses data from the Yr.no API. Make sure to comply with their [Terms of Service](https://developer.yr.no/doc/TermsOfService/).

Weather icons are from [Erik Flowers' Weather Icons collection](https://github.com/erikflowers/weather-icons).
