"""Constants for the tianqi integration."""

from __future__ import annotations

from homeassistant.const import Platform

DOMAIN = "tianqi"

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.WEATHER,
]

HTTP_REFERER = "https://www.weather.com.cn/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0)"
    " Gecko/20100101 Firefox/133.0"
)
HTTP_HEADERS = {
    "Referer": HTTP_REFERER,
    "User-Agent": USER_AGENT,
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# Coordinator refresh intervals (lowered to avoid CDN anti-bot / IP bans).
INTERVAL_ALARMS = 15  # minutes
INTERVAL_SUMMARY = 900  # seconds (15 minutes)
INTERVAL_DAILIES = 60  # minutes
INTERVAL_OBSERVE = 60  # minutes
INTERVAL_HOURLIES = 60  # minutes
INTERVAL_MINUTELY = 10  # minutes

# Feed availability thresholds.
MAX_CONSECUTIVE_FAILURES = 2
FEED_STALE_SECONDS = {
    "summary": 45 * 60,
    "alarms": 60 * 60,
    "minutely": 35 * 60,
}
