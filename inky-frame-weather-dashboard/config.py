# config.py - Per-device runtime configuration
#
# Edit on the device, then round-trip via:
#     ./push.py config fetch   # downloads into _device/config.py
#     ./push.py config push    # uploads _device/config.py and reboots
#
# WiFi credentials live in secrets.py and are never pushed over the network

# Location configuration
LOCATION_NAME = "Bradford-on-Avon"
LATITUDE  = 51.3469  # max 4 decimal places
LONGITUDE = -2.2558  # max 4 decimal places

# Time configuration
UTC_OFFSET_HOURS = 0  # eg. for BST use 1, for CEST use 2

# Display refresh cadence (minutes between fetch + render cycles)
SLEEP_INTERVAL_MINUTES = 60

# When a fetch fails we keep the last good reading on screen and retry sooner
# (with backoff) rather than blanking the display with an error. Once the
# displayed data is older than this, whether the API is failing or WiFi is
# down, we give up and show the error screen.
MAX_STALE_MINUTES = 360

# Preventive reboot after this much uptime
REBOOT_EVERY_HOURS = 6

# Resets the device if the main loop hangs
WATCHDOG_ENABLED = True
