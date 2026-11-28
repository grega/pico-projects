"""Hardware watchdog, fed from a hard timer IRQ while the main loop heartbeats.

The WDT's max timeout (~8s) is shorter than an e-ink refresh, so the main loop
can't feed it directly. The IRQ feeds it only while heartbeat() was called
within `hang_minutes`, so a hung loop or a wedged chip both end in a reset.

A started WDT can't be stopped, so it's only armed once the timer has been
seen ticking through a real refresh (probe_begin / probe_end).
"""

import machine
import time

_FEED_PERIOD_MS = 1000
_WDT_TIMEOUT_MS = 8000          # RP2040 max is ~8.3s
_PROBE_MIN_BLOCK_MS = 15000
_PROBE_MIN_TICK_RATIO = 0.8

_timer = None
_wdt = None
_hang_ms = 15 * 60 * 1000
_heartbeat_ms = time.ticks_ms()
_ticks = 0
_disarmed = False
_state = "not started"


def _tick(_t):
    # Hard-IRQ context: must not allocate.
    global _ticks
    _ticks += 1
    if _wdt is not None:
        if _disarmed or time.ticks_diff(time.ticks_ms(), _heartbeat_ms) < _hang_ms:
            _wdt.feed()


def start(enabled=True, hang_minutes=15):
    """Start the timer. The WDT itself is armed later by probe_end()."""
    global _timer, _hang_ms, _state
    if not enabled:
        _state = "disabled (WATCHDOG_ENABLED = False)"
        print(f"watchdog: {_state}")
        return
    _hang_ms = hang_minutes * 60 * 1000
    heartbeat()
    try:
        _timer = machine.Timer(mode=machine.Timer.PERIODIC, period=_FEED_PERIOD_MS,
                               callback=_tick, hard=True)
    except Exception as e:
        # A soft timer can't run during a refresh and would starve the WDT.
        _state = f"unavailable ({type(e).__name__}: {e})"
        print(f"watchdog: {_state}")
        return
    _state = "waiting to verify timer across first e-ink refresh"
    print(f"watchdog: timer started, hang threshold {hang_minutes} min; {_state}")


def heartbeat():
    global _heartbeat_ms
    _heartbeat_ms = time.ticks_ms()


def probe_begin():
    return (_ticks, time.ticks_ms())


def probe_end(probe):
    """Arm the WDT if the timer kept ticking through a long enough block."""
    global _timer, _wdt, _state
    if _timer is None or _wdt is not None or _disarmed:
        return
    start_ticks, start_ms = probe
    elapsed_ms = time.ticks_diff(time.ticks_ms(), start_ms)
    if elapsed_ms < _PROBE_MIN_BLOCK_MS:
        return
    ticked = _ticks - start_ticks
    expected = elapsed_ms // _FEED_PERIOD_MS
    if ticked < expected * _PROBE_MIN_TICK_RATIO:
        _state = (f"not armed: timer stalled during e-ink refresh "
                  f"({ticked}/{expected} ticks)")
        print(f"watchdog: {_state}")
        _timer.deinit()
        _timer = None
        return
    heartbeat()
    _wdt = machine.WDT(timeout=_WDT_TIMEOUT_MS)
    _state = "armed"
    print(f"watchdog: armed ({ticked}/{expected} ticks across a "
          f"{elapsed_ms // 1000}s refresh; resets after {_hang_ms // 60000} min without heartbeat)")


def disarm():
    """Feed unconditionally from now on (eg. at the REPL)."""
    global _disarmed, _state
    _disarmed = True
    if _wdt is not None:
        _state = "disarmed (REPL) - still fed until next reset"


def state():
    return _state
