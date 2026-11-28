import gc
import json
import machine
import network
import ntptime
import os
import sdcard
import time

import ascii
import config
import dashboard
import logger
import screen
import watchdog
import webserver
from config import LOCATION_NAME, LATITUDE, LONGITUDE, UTC_OFFSET_HOURS, SLEEP_INTERVAL_MINUTES
from weather_utils import connect_wifi, reconnect_wifi, fetch_weather, weather_url, parse_weather

# Optional keys - config.py is pushed separately and may predate them.
MAX_STALE_MINUTES = getattr(config, "MAX_STALE_MINUTES", 360)
WATCHDOG_ENABLED = getattr(config, "WATCHDOG_ENABLED", True)
REBOOT_EVERY_HOURS = getattr(config, "REBOOT_EVERY_HOURS", 6)

# Install log capture as the very first thing we do so every subsequent print()
# is recorded - both in the RAM ring and (once SD is attached) on disk.
logger.install()

# ---------------------------------------------------------------------------
# State exposed to /status
# ---------------------------------------------------------------------------

_boot_ticks_ms = time.ticks_ms()
_last_fetch_ticks_ms = None       # last fetch *attempt* (ok or not)
_last_fetch_ok = None
_last_fetch_error = None
_last_render_ticks_ms = None
_last_weather = None              # most recent parsed weather dict, served by /ascii
_last_good_ticks_ms = None        # last *successful* fetch - drives staleness
_consecutive_failures = 0         # resets to 0 on any success; drives retry backoff
_screen_mode = None               # None | "weather" | "error" - what's on the panel
_error_sig = None                 # (title, subtitle) last painted, so we don't repaint it
_reboot_requested = False
_heap_after_gc = None             # (free, alloc, largest_block) measured after each cycle

try:
    _FIRMWARE = os.uname().version
except Exception:
    _FIRMWARE = None

REFRESH_INTERVAL_MS = SLEEP_INTERVAL_MINUTES * 60 * 1000
POLL_INTERVAL_MS = 100

# On a failed fetch we retry sooner than the normal cadence, backing off
# exponentially from RETRY_BASE_MS (5, 10, 20... min) up to REFRESH_INTERVAL_MS.
RETRY_BASE_MS = 5 * 60 * 1000
# Keep the last good reading on screen until it is older than this, then fall
# back to the error screen. Floored at the refresh cadence so it can never be
# stricter than a single normal cycle.
MAX_STALE_MS = max(MAX_STALE_MINUTES * 60 * 1000, REFRESH_INTERVAL_MS)

# Capped at 144h: ticks_diff() is only valid up to ~6.2 days. 0 disables.
REBOOT_EVERY_MS = min(REBOOT_EVERY_HOURS, 144) * 3600 * 1000

# Must exceed the longest legitimate block (~10 min worst-case fetch cycle).
WATCHDOG_HANG_MINUTES = 15


# ---------------------------------------------------------------------------
# Status snapshot (shared by /status JSON and dashboard HTML)
# ---------------------------------------------------------------------------

def _local_time_string():
    try:
        lt = time.localtime(time.time() + UTC_OFFSET_HOURS * 3600)
        return "{:04d}-{:02d}-{:02d} {:02d}:{:02d}:{:02d}".format(
            lt[0], lt[1], lt[2], lt[3], lt[4], lt[5]
        )
    except Exception:
        return None


def _collect_status():
    wlan = network.WLAN(network.STA_IF)
    try:
        connected = wlan.isconnected()
    except Exception:
        connected = False

    now = time.ticks_ms()
    uptime_s = time.ticks_diff(now, _boot_ticks_ms) // 1000

    last_fetch_age_s = None
    if _last_fetch_ticks_ms is not None:
        last_fetch_age_s = time.ticks_diff(now, _last_fetch_ticks_ms) // 1000

    data_age_s = None
    if _last_good_ticks_ms is not None:
        data_age_s = time.ticks_diff(now, _last_good_ticks_ms) // 1000

    next_refresh_in_s = None
    if _last_render_ticks_ms is not None:
        remaining_ms = _next_interval_ms() - time.ticks_diff(now, _last_render_ticks_ms)
        next_refresh_in_s = max(0, remaining_ms // 1000)

    rssi = None
    ip = None
    if connected:
        try:
            ip = wlan.ifconfig()[0]
        except Exception:
            pass
        try:
            rssi = wlan.status("rssi")
        except Exception:
            pass

    return {
        "uptime_s": uptime_s,
        "free_heap_bytes": gc.mem_free(),
        "alloc_heap_bytes": gc.mem_alloc(),
        "wifi_connected": connected,
        "ip": ip,
        "rssi_dbm": rssi,
        "local_time": _local_time_string(),
        "location_name": LOCATION_NAME,
        "weather_url": weather_url(LATITUDE, LONGITUDE),
        "refresh_interval_minutes": SLEEP_INTERVAL_MINUTES,
        "last_fetch_age_s": last_fetch_age_s,
        "last_fetch_ok": _last_fetch_ok,
        "last_fetch_error": _last_fetch_error,
        "data_age_s": data_age_s,
        "consecutive_failures": _consecutive_failures,
        "showing_stale": _last_fetch_ok is False and _screen_mode == "weather",
        "next_refresh_in_s": next_refresh_in_s,
        "watchdog": watchdog.state(),
        "sd_logging": logger.sd_state(),
        "reboot_every_hours": REBOOT_EVERY_MS // 3600000,
        "heap_after_gc": None if _heap_after_gc is None else {
            "free_bytes": _heap_after_gc[0],
            "alloc_bytes": _heap_after_gc[1],
            "largest_block_bytes": _heap_after_gc[2],
        },
        "firmware": _FIRMWARE,
    }


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------

def _is_safe_upload_target(name):
    if not name or not name.endswith(".py"):
        return False
    stem = name[:-3]
    if not stem:
        return False
    for ch in stem:
        if not (("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch == "_"):
            return False
    return True


def _handle_index(body, query):
    return (200, "text/html; charset=utf-8", dashboard.render_status_html(_collect_status()))


def _handle_status(body, query):
    return (200, "application/json", json.dumps(_collect_status()))


def _handle_logs(body, query):
    extra_headers = None
    if "download=1" in query:
        # Trigger "Save as..." in the browser instead of inline display.
        extra_headers = {"Content-Disposition": "attachment; filename=device.log"}
    return (200, "text/plain; charset=utf-8", logger.stream_logs, extra_headers)


def _handle_ascii(body, query):
    return (200, "text/plain; charset=utf-8",
            ascii.render_ascii(_last_weather, LOCATION_NAME, UTC_OFFSET_HOURS))


def _handle_get_config(body, query):
    try:
        with open("config.py", "rb") as f:
            return (200, "text/x-python", f.read())
    except OSError as e:
        return (500, "text/plain", f"Cannot read config.py: {e}")


def _handle_upload(body, query):
    target = None
    for pair in query.split("&"):
        if pair.startswith("path="):
            target = pair[len("path="):]
            break
    if not _is_safe_upload_target(target):
        return (400, "text/plain",
                f"path must be a simple .py filename (eg. main.py, config.py, dashboard.py), got {target!r}")
    try:
        with open(target, "wb") as f:
            f.write(body)
    except OSError as e:
        return (500, "text/plain", f"Write failed: {e}")
    return (200, "text/plain", f"Wrote {len(body)} bytes to {target}")


def _handle_reboot(body, query):
    global _reboot_requested
    _reboot_requested = True
    return (200, "text/plain", "Rebooting")


def _register_routes():
    webserver.route("GET",  "/",       _handle_index)
    webserver.route("GET",  "/status", _handle_status)
    webserver.route("GET",  "/logs",   _handle_logs)
    webserver.route("GET",  "/ascii",  _handle_ascii)
    webserver.route("GET",  "/config", _handle_get_config)
    webserver.route("POST", "/upload", _handle_upload)
    webserver.route("POST", "/reboot", _handle_reboot)


def _reboot(reason):
    """machine.reset() also shows as WDT_RESET on the next boot, so a WDT_RESET
    without a preceding 'Rebooting:' line means the watchdog fired."""
    print(f"Rebooting: {reason}")
    # Give the FIN packet time to reach the client. 200ms was too short on
    # slower WiFi networks - the chip would reset before the close had
    # propagated, and push.py would see an RST instead of a clean FIN.
    time.sleep_ms(500)
    machine.reset()


def _poll_webserver():
    webserver.poll()
    if _reboot_requested:
        _reboot("requested via /reboot")


# ---------------------------------------------------------------------------
# Weather fetch + render
# ---------------------------------------------------------------------------

def _mount_sd():
    try:
        spi = machine.SPI(0, baudrate=40000000,
                          sck=machine.Pin(18), mosi=machine.Pin(19), miso=machine.Pin(16))
        cs = machine.Pin(22)
        sd = sdcard.SDCard(spi, cs)
        os.mount(sd, "/sd")
        print("SD card mounted successfully at /sd")
        # Attach the on-disk log file now that /sd is writeable. Any pre-mount
        # log lines captured in the RAM ring will be flushed to the file.
        logger.attach_sd("/sd/logs")
    except Exception as e:
        print(f"Failed to mount SD card: {e}")


def _next_interval_ms():
    """How long to wait before the next fetch: the normal cadence, or a shorter
    exponential backoff (RETRY_BASE_MS, doubling, capped at the normal cadence)
    while fetches are failing, so we recover quickly from a transient outage."""
    if _consecutive_failures > 0:
        shift = min(_consecutive_failures - 1, 8)  # cap the shift; min() caps the result
        return min(RETRY_BASE_MS << shift, REFRESH_INTERVAL_MS)
    return REFRESH_INTERVAL_MS


def _render_error_once(title, subtitle):
    """Paint the error screen, but skip the ~30s e-ink refresh if that exact
    error is already showing - repeated failures shouldn't repaint it."""
    global _screen_mode, _error_sig
    sig = (title, subtitle)
    if _screen_mode == "error" and _error_sig == sig:
        return
    screen.render_error(title, subtitle)
    _screen_mode = "error"
    _error_sig = sig


def _data_stale_ms():
    """Age of the reading currently on the panel, or None if we've never had a
    good fetch (nothing to be stale)."""
    if _last_good_ticks_ms is None:
        return None
    return time.ticks_diff(time.ticks_ms(), _last_good_ticks_ms)


def _error_if_data_stale():
    """Backstop for the WiFi-reconnect loop. While blocked reconnecting we keep
    the last good weather on screen, but a *sustained* outage must not leave the
    panel showing day-old data (Monday's weather on Wednesday). Once it crosses
    MAX_STALE_MS, replace it with the error screen even though we're offline."""
    stale_ms = _data_stale_ms()
    if stale_ms is not None and stale_ms >= MAX_STALE_MS:
        _render_error_once("Weather unavailable",
                           f"Offline >{MAX_STALE_MS // 3600000}h - check /sd/logs/")


def _fetch_failed(status_error, err_title, err_subtitle):
    """Shared failure path. Record the failure, then either keep the last good
    reading on the panel (while it's still fresh enough) or fall back to the
    error screen. The caller has already logged the specifics."""
    global _last_fetch_ok, _last_fetch_error, _consecutive_failures

    _last_fetch_ok = False
    _last_fetch_error = status_error
    _consecutive_failures += 1

    stale_ms = _data_stale_ms()
    if _last_weather is not None and stale_ms is not None and stale_ms < MAX_STALE_MS:
        # Leave the display untouched - showing slightly stale weather beats
        # burning an e-ink refresh on an error screen we'll replace shortly.
        print(f"Fetch failed ({_consecutive_failures}x); keeping last good data "
              f"({stale_ms // 60000} min old), retrying in ~{_next_interval_ms() // 60000} min")
        return

    if _last_weather is not None:
        print(f"Last good data older than {MAX_STALE_MS // 60000} min - showing error screen")
    _render_error_once(err_title, err_subtitle)


def _render_weather():
    """Fetch + draw the weather screen. Updates _last_fetch_* globals.

    On a failed fetch/parse we keep the previous reading on screen (see
    _fetch_failed) rather than blanking a wall-mounted panel on every blip."""
    global _last_fetch_ticks_ms, _last_fetch_ok, _last_fetch_error
    global _last_weather, _last_good_ticks_ms, _consecutive_failures
    global _screen_mode, _error_sig

    _last_fetch_ticks_ms = time.ticks_ms()

    raw = fetch_weather(LATITUDE, LONGITUDE)
    if raw is None:
        # A None here is usually a DNS failure on an "associated", but dead, link (OSError -2)
        # isconnected() still reports True, so _check_wifi_still_up() never fires
        # Force a full reconnect to refresh the DHCP/DNS lease and make one more attempt before falling back
        print("Weather fetch failed - forcing WiFi reconnect and retrying once")
        if reconnect_wifi():
            raw = fetch_weather(LATITUDE, LONGITUDE)

    if raw is None:
        _fetch_failed("API fetch failed (see /logs)",
                      "Weather fetch failed", "API unreachable - check /logs")
        return

    weather = parse_weather(raw, UTC_OFFSET_HOURS)
    if not weather:
        _fetch_failed("API returned unexpected data (see /logs)",
                      "Weather parse failed", "Unexpected API response - check /logs")
        return

    _last_fetch_ok = True
    _last_fetch_error = None
    _last_weather = weather
    _last_good_ticks_ms = _last_fetch_ticks_ms
    _consecutive_failures = 0

    print("Updating display...")
    probe = watchdog.probe_begin()
    screen.render_weather(weather, LOCATION_NAME, UTC_OFFSET_HOURS)
    watchdog.probe_end(probe)
    _screen_mode = "weather"
    _error_sig = None
    print("Done")


def _safe_render():
    """Wrap _render_weather() so a failure marks status but never escapes."""
    try:
        _render_weather()
    except Exception as e:
        logger.log_exception(e, label="Render failed")
        _fetch_failed(f"{type(e).__name__}: {e}",
                      "Weather render failed", "Unexpected error - check /logs")


# ---------------------------------------------------------------------------
# Boot + main loop
# ---------------------------------------------------------------------------

def _reset_cause_name():
    """Translate machine.reset_cause() into a human-readable string. Available
    constants vary across MicroPython builds; we probe defensively."""
    try:
        cause = machine.reset_cause()
    except Exception:
        return "unknown"
    names = {}
    for attr in ("PWRON_RESET", "HARD_RESET", "WDT_RESET",
                 "DEEPSLEEP_RESET", "SOFT_RESET", "BROWNOUT_RESET"):
        if hasattr(machine, attr):
            names[getattr(machine, attr)] = attr
    return names.get(cause, "unknown ({})".format(cause))


def _ensure_wifi(show_error_screen=True):
    """Block until WiFi is connected, retrying forever with exponential backoff.

    Used at boot (where we want the error screen so a wall-mounted device
    shows *something* useful) and for mid-run drop recovery (where we keep the
    weather on screen - a transient drop shouldn't burn a 30 s e-ink refresh on
    an error that'll be replaced moments later - until the reading goes stale
    past MAX_STALE_MS, at which point we do fall back to the error screen so a
    sustained outage never leaves day-old weather on the panel).
    """
    backoff_s = 10
    attempts = 0
    while True:
        watchdog.heartbeat()
        if connect_wifi():
            if attempts > 0:
                print(f"WiFi recovered after {attempts + 1} attempts")
            return
        attempts += 1
        if attempts == 1 and show_error_screen:
            print("WiFi connect failed - entering retry loop")
            _render_error_once("WiFi Connection Failed",
                               "Retrying - logs on SD: /sd/logs/")
        else:
            # Mid-run drop: keep the last weather up rather than clobbering it on
            # a transient blip, but don't let a sustained outage strand stale data.
            _error_if_data_stale()
        print(f"WiFi attempt {attempts} failed; next retry in {backoff_s}s")
        time.sleep(backoff_s)
        backoff_s = min(backoff_s * 2, 300)  # cap at 5 min between attempts


def _check_wifi_still_up():
    """Cheap mid-loop probe; if WiFi dropped, block on a fresh connect-retry
    loop. The webserver is unreachable anyway while we're disconnected, so
    pausing the main loop here doesn't make anything worse."""
    wlan = network.WLAN(network.STA_IF)
    if not wlan.isconnected():
        print("WiFi disconnected mid-run - reconnecting")
        _ensure_wifi(show_error_screen=False)


def _largest_free_block():
    """Largest single allocation possible right now (free heap alone hides
    fragmentation)."""
    gc.collect()
    lo, hi = 0, gc.mem_free()
    while hi - lo > 1024:
        mid = (lo + hi) // 2
        try:
            bytearray(mid)
            lo = mid
        except MemoryError:
            hi = mid
        gc.collect()
    return lo


def _log_heap():
    global _heap_after_gc
    try:
        largest = _largest_free_block()
        free, alloc = gc.mem_free(), gc.mem_alloc()
        _heap_after_gc = (free, alloc, largest)
        print(f"heap after gc: {free // 1024} KB free, {alloc // 1024} KB used, "
              f"largest block {largest // 1024} KB")
    except Exception as e:
        print(f"heap stats failed: {e}")


def _scheduled_reboot_due():
    """Not while fetches are failing - a reboot would drop the last good reading."""
    if REBOOT_EVERY_MS <= 0 or _consecutive_failures:
        return False
    return time.ticks_diff(time.ticks_ms(), _boot_ticks_ms) >= REBOOT_EVERY_MS


def main():
    global _last_render_ticks_ms

    print(f"Booting Inky Frame Weather... (reset cause: {_reset_cause_name()})")
    _mount_sd()
    watchdog.start(enabled=WATCHDOG_ENABLED, hang_minutes=WATCHDOG_HANG_MINUTES)

    # See _ensure_wifi docstring for why we retry forever rather than reset.
    # Without WiFi the webserver can't bind a socket, so /logs is unreachable in this state
    # SD logs (pulled from the card, or downloaded via the browser once we recover) can be used to diagnose the failure
    _ensure_wifi(show_error_screen=True)

    # Start the webserver before NTP / weather fetch so push.py can always reach us even if a later step throws
    _register_routes()
    webserver.start()

    try:
        print("Syncing time via NTP...")
        ntptime.settime()
        print("Time updated successfully.")
        logger.mark_ntp_synced()
    except Exception as e:
        print(f"Failed to sync NTP time: {e}")

    while True:
        watchdog.heartbeat()
        _check_wifi_still_up()

        now = time.ticks_ms()
        if _last_render_ticks_ms is None or \
                time.ticks_diff(now, _last_render_ticks_ms) >= _next_interval_ms():
            if _scheduled_reboot_due():
                # Replaces this refresh: boot fetches and renders immediately.
                _reboot(f"scheduled, uptime {time.ticks_diff(now, _boot_ticks_ms) // 3600000}h "
                        f"(REBOOT_EVERY_HOURS = {REBOOT_EVERY_MS // 3600000})")
            _safe_render()
            _last_render_ticks_ms = time.ticks_ms()
            _log_heap()

        _poll_webserver()
        time.sleep_ms(POLL_INTERVAL_MS)


def _run():
    """Never return: on MicroPython that leaves the device idle at the REPL."""
    try:
        main()
    except KeyboardInterrupt:
        # Ctrl-C over USB: stop the watchdog resetting the device, so the REPL stays usable.
        watchdog.disarm()
        print("Interrupted - watchdog disarmed, dropping to REPL")
        raise
    except Exception as e:
        try:
            logger.log_exception(e, label="Fatal: main loop crashed")
        except Exception:
            pass
        time.sleep(5)
        _reboot("main loop crashed")


_run()
