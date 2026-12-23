"""Runtime client for the tianqi integration."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_DOMAIN,
    PERCENTAGE,
    UnitOfLength,
    UnitOfPressure,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import StationInfo, TianqiApi
from .const import (
    DOMAIN,
    FEED_STALE_SECONDS,
    INTERVAL_ALARMS,
    INTERVAL_DAILIES,
    INTERVAL_HOURLIES,
    INTERVAL_MINUTELY,
    INTERVAL_OBSERVE,
    INTERVAL_SUMMARY,
    MAX_CONSECUTIVE_FAILURES,
)
from .converters.base import (
    MICROGRAMS_PER_CUBIC_METER,
    AlarmsBinarySensorConv,
    Converter,
    ForecastMinutelySensorConv,
    NumberSensorConv,
    SensorConv,
    WindSpeedSensorConv,
)

if TYPE_CHECKING:
    from .entity import XEntity

_LOGGER = logging.getLogger(__name__)

RE_DATA_SK = re.compile(r"dataSK\s*=\s*({.*?})\s*;", re.DOTALL)
RE_DATA_ZS = re.compile(r"dataZS\s*=\s*({.*?})\s*;", re.DOTALL)
RE_ALARMS = re.compile(r"var alarmDZ\w*\s*=\s*({.*})", re.DOTALL)
RE_DAILIES = re.compile(r"fc\s*=\s*({.*})", re.DOTALL)
RE_HOURLIES = re.compile(r"fc180\s*=\s*({.*})", re.DOTALL)
RE_OBSERVE = re.compile(r"observe24h_data\s*=\s*({.*?})\s*;", re.DOTALL)
OBSERVE_TIME_FORMAT = "%Y%m%d%H%M"
OBSERVE_TIME_FORMATS = (OBSERVE_TIME_FORMAT, "%Y%m%d%H%M%S")

_ATTR_FEEDS = {
    "forecast_minutely": "minutely",
    "warning": "alarms",
}


def _parse_datetime(value: Any, formats: tuple[str, ...]) -> datetime | None:
    text = f"{value}".strip()
    for time_format in formats:
        try:
            return datetime.strptime(text, time_format)
        except ValueError:
            continue
    return None


def _parse_observe_time(value: Any) -> datetime | None:
    text = f"{value}".strip()
    parsed = _parse_datetime(text, OBSERVE_TIME_FORMATS)
    if parsed is None:
        parsed = _parse_datetime(text[:12], (OBSERVE_TIME_FORMAT,))
    return parsed


class TianqiClient:
    """Keep the shared state for a single config entry (or YAML config)."""

    def __init__(self, hass: HomeAssistant, config: Mapping[str, Any]) -> None:
        self.hass = hass
        self.config = dict(config)
        self.entry_id = self.config.get("entry_id") or "yaml"
        self.entry = hass.config_entries.async_get_entry(self.entry_id)
        self.api = TianqiApi(hass, self.config.get(CONF_DOMAIN))
        self.data: dict[str, Any] = {}
        self.station: StationInfo | None = None
        self.setups: dict[str, Callable[..., Any]] = {}
        self.entities: dict[str, XEntity] = {}
        self.converters: dict[str, Converter] = {}
        self._feed_last_ok: dict[str, float] = {}
        self._feed_failures: dict[str, int] = {}
        self._latest_payload: dict[str, Any] = {}
        self.coordinators = [
            DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=self.entry,
                name="alarms",
                update_method=self.async_update_alarms,
                update_interval=timedelta(minutes=INTERVAL_ALARMS),
            ),
            DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=self.entry,
                name="summary",
                update_method=self.async_update_summary_and_entities,
                update_interval=timedelta(seconds=INTERVAL_SUMMARY),
            ),
            DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=self.entry,
                name="dailies",
                update_method=self.async_update_dailies,
                update_interval=timedelta(minutes=INTERVAL_DAILIES),
            ),
            DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=self.entry,
                name="observe",
                update_method=self.async_update_observe,
                update_interval=timedelta(minutes=INTERVAL_OBSERVE),
            ),
            DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=self.entry,
                name="hourlies",
                update_method=self.async_update_hourlies,
                update_interval=timedelta(minutes=INTERVAL_HOURLIES),
            ),
            DataUpdateCoordinator(
                hass,
                _LOGGER,
                config_entry=self.entry,
                name="minutely",
                update_method=self.async_update_minutely,
                update_interval=timedelta(minutes=INTERVAL_MINUTELY),
            ),
        ]
        self._remove_listeners: list[Callable[[], None]] = []

        self.add_converters(
            NumberSensorConv("precipitation", prop="rain").with_option(
                {
                    "device_class": SensorDeviceClass.PRECIPITATION,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": UnitOfLength.MILLIMETERS,
                }
            ),
            NumberSensorConv("precipitation_24h", prop="rain24h").with_option(
                {
                    "device_class": SensorDeviceClass.PRECIPITATION,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": UnitOfLength.MILLIMETERS,
                }
            ),
            NumberSensorConv("temperature", prop="temp").with_option(
                {
                    "device_class": SensorDeviceClass.TEMPERATURE,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": UnitOfTemperature.CELSIUS,
                }
            ),
            NumberSensorConv("humidity", prop="sd", unit="%").with_option(
                {
                    "device_class": SensorDeviceClass.HUMIDITY,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": PERCENTAGE,
                }
            ),
            NumberSensorConv("pm25", prop="aqi_pm25").with_option(
                {
                    "device_class": SensorDeviceClass.PM25,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": MICROGRAMS_PER_CUBIC_METER,
                }
            ),
            NumberSensorConv("atmospheric_pressure", prop="qy").with_option(
                {
                    "device_class": SensorDeviceClass.ATMOSPHERIC_PRESSURE,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": UnitOfPressure.HPA,
                }
            ),
            NumberSensorConv("visibility", prop="njd", unit="km").with_option(
                {
                    "device_class": SensorDeviceClass.DISTANCE,
                    "state_class": SensorStateClass.MEASUREMENT,
                    "unit_of_measurement": UnitOfLength.KILOMETERS,
                }
            ),
            WindSpeedSensorConv(),
            AlarmsBinarySensorConv(),
            ForecastMinutelySensorConv(),
            SensorConv("limit_number", prop="limitnumber", enabled=False).with_option(
                {
                    "icon": "mdi:counter",
                }
            ),
        )

    @staticmethod
    def feed_for_attr(attr: str) -> str:
        return _ATTR_FEEDS.get(attr, "summary")

    def is_feed_available(self, feed: str) -> bool:
        """Return True if the feed has succeeded recently without repeated failures."""
        last_ok = self._feed_last_ok.get(feed)
        if last_ok is None:
            return False
        if self._feed_failures.get(feed, 0) >= MAX_CONSECUTIVE_FAILURES:
            return False
        stale_after = FEED_STALE_SECONDS.get(feed)
        if stale_after is not None and (time.monotonic() - last_ok) > stale_after:
            return False
        return True

    def _notify_feed_entities(self, feed: str) -> None:
        for entity in self.entities.values():
            if not getattr(entity, "added", False):
                continue
            if getattr(entity, "feed", None) == feed:
                entity.async_write_ha_state()

    def _mark_feed_ok(self, feed: str) -> bool:
        was_unavailable = not self.is_feed_available(feed)
        self._feed_last_ok[feed] = time.monotonic()
        self._feed_failures[feed] = 0
        return was_unavailable

    def _mark_feed_failed(self, feed: str, reason: str) -> UpdateFailed:
        failures = self._feed_failures.get(feed, 0) + 1
        self._feed_failures[feed] = failures
        _LOGGER.warning(
            "Tianqi feed '%s' update failed (consecutive=%d, available=%s): %s",
            feed,
            failures,
            self.is_feed_available(feed),
            reason,
        )
        self._notify_feed_entities(feed)
        return UpdateFailed(f"tianqi {feed} failed: {reason}")

    @classmethod
    async def async_get(
        cls, hass: HomeAssistant, entry: ConfigEntry | Mapping[str, Any]
    ) -> TianqiClient:
        hass.data.setdefault(DOMAIN, {})
        clients: dict[str, TianqiClient] = hass.data[DOMAIN].setdefault("clients", {})
        if isinstance(entry, ConfigEntry):
            config: dict[str, Any] = {
                "entry_id": entry.entry_id,
                **entry.data,
                **entry.options,
            }
        else:
            config = dict(entry)

        entry_id = config.get("entry_id") or "yaml"
        client = clients.get(entry_id)
        if client is None:
            client = cls(hass, config)
            clients[entry_id] = client
            _LOGGER.info("New client: %s", config)

        if not client.station:
            client.station = await client.api.async_get_station(
                area_id=config.get("area_id")
            )
            _LOGGER.info("New station: %s", [entry_id, client.station.data])
        return client

    async def async_init(self) -> None:
        """Fetch initial data concurrently and tolerate transient failures."""
        if not self.station:
            self.station = await self.api.async_get_station()

        for coordinator in self.coordinators:

            @callback
            def _handle_coordinator_update(name: str = coordinator.name) -> None:
                _LOGGER.debug("Coordinator %s done", name)

            self._remove_listeners.append(
                coordinator.async_add_listener(_handle_coordinator_update)
            )

        await asyncio.gather(
            *(
                self._async_first_refresh(coordinator)
                for coordinator in self.coordinators
            ),
            return_exceptions=True,
        )

    async def _async_first_refresh(self, coordinator: DataUpdateCoordinator) -> None:
        try:
            if self.entry is not None:
                await coordinator.async_config_entry_first_refresh()
            else:
                await coordinator.async_refresh()
        except Exception as exc:  # noqa: BLE001 - one failed endpoint must not block setup
            _LOGGER.warning(
                "Initial refresh of %s failed; entities stay unavailable until next retry: %s",
                coordinator.name,
                exc,
            )

    async def async_unload(self, *args: Any) -> None:
        while self._remove_listeners:
            self._remove_listeners.pop()()
        self._remove_listeners = []

    def add_converter(self, converter: Converter) -> None:
        self.converters[converter.attr] = converter

    def add_converters(self, *converters: Converter) -> None:
        for converter in converters:
            self.add_converter(converter)

    def subscribe_attrs(self, converter: Converter) -> set[str]:
        attrs = {converter.attr}
        if converter.childs:
            attrs |= set(converter.childs)
        attrs.update(
            item.attr
            for item in self.converters.values()
            if item.parent == converter.attr
        )
        return attrs

    def decode(self, data: Mapping[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for converter in self.converters.values():
            prop = converter.prop or converter.attr
            if converter.ignore_prop:
                value = data
            elif prop in data:
                value = data[prop]
            else:
                continue
            converter.decode(self, payload, value)
        return payload

    def push_state(self, value: dict[str, Any]) -> None:
        if not value:
            return
        self._latest_payload.update(value)
        attrs = value.keys()
        for entity in self.entities.values():
            if not hasattr(entity, "subscribed_attrs"):
                continue
            if not entity.subscribed_attrs & attrs:
                continue
            entity.async_set_state(value)
            if entity.added:
                entity.async_write_ha_state()

    async def setup_entities(self, only_domain: str | None = None) -> None:
        if not self.converters:
            _LOGGER.warning("Has none converters: %s", [type(self), self.config])
        for converter in self.converters.values():
            if only_domain and only_domain != converter.domain:
                continue
            if converter.domain is None or converter.attr in self.entities:
                continue
            await self.setup_entity(converter)

    async def setup_entity(self, converter: Converter) -> None:
        handler = self.setups.get(converter.domain)
        if handler:
            handler(self, converter)
        else:
            _LOGGER.warning(
                "Setup %s not ready for %s", converter.domain, [self, converter]
            )

    async def async_update_entities(self) -> None:
        for entity in self.entities.values():
            if not hasattr(entity, "async_update_from_client"):
                continue
            await entity.async_update_from_client()

    async def async_update_summary_and_entities(self) -> dict[str, Any]:
        await self.async_update_summary()
        await self.async_update_entities()
        return self.data

    async def async_fetch(self, path: str, node: str = "d1") -> tuple[int, str]:
        return await self.api.async_fetch(path, node)

    async def async_get_station(
        self,
        area_id: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
    ) -> StationInfo:
        station = await self.api.async_get_station(area_id=area_id, lat=lat, lng=lng)
        return station.data

    def web_url(self, path: str, node: str = "m") -> str:
        return self.api.web_url(path, node)

    async def async_update_summary(self, **kwargs: Any) -> dict[str, Any]:
        area_id = kwargs.get("area_id") or self.area_id
        try:
            status, text = await self.async_fetch(f"weather_index/{area_id}.html")
        except Exception as exc:
            raise self._mark_feed_failed("summary", str(exc)) from exc

        if status != 200:
            self.data["summary_text"] = text
            raise self._mark_feed_failed("summary", f"HTTP {status}")
        self.data.pop("summary_text", None)

        if not (match := RE_DATA_SK.search(text)):
            raise self._mark_feed_failed(
                "summary", "missing dataSK in response (possible WAF or block page)"
            )
        try:
            data_sk = json.loads(match.group(1)) or {}
        except ValueError as exc:
            raise self._mark_feed_failed("summary", f"invalid dataSK JSON: {exc}") from exc
        if not data_sk:
            raise self._mark_feed_failed("summary", "empty dataSK payload")

        self.data["dataSK"] = data_sk
        if match_zs := RE_DATA_ZS.search(text):
            try:
                self.data["dataZS"] = (json.loads(match_zs.group(1)) or {}).get("zs") or {}
            except ValueError as exc:
                _LOGGER.warning("Invalid dataZS JSON for %s: %s", area_id, exc)

        recovered = self._mark_feed_ok("summary")
        self.push_state(self.decode(data_sk))
        if recovered:
            self._notify_feed_entities("summary")
        return self.data

    async def async_update_alarms(self, **kwargs: Any) -> dict[str, Any]:
        area_id = kwargs.get("area_id") or self.area_id
        try:
            status, text = await self.async_fetch(f"dingzhi/{area_id}.html")
        except Exception as exc:
            raise self._mark_feed_failed("alarms", str(exc)) from exc

        if status != 200:
            self.data["alarms_text"] = text
            raise self._mark_feed_failed("alarms", f"HTTP {status}")
        self.data.pop("alarms_text", None)

        if not (match := RE_ALARMS.search(text)):
            raise self._mark_feed_failed(
                "alarms", "missing alarmDZ in response (possible WAF or block page)"
            )
        try:
            self.data["alarms"] = (json.loads(match.group(1)) or {}).get("w") or []
        except ValueError as exc:
            raise self._mark_feed_failed("alarms", f"invalid alarmDZ JSON: {exc}") from exc

        recovered = self._mark_feed_ok("alarms")
        self.push_state(self.decode(self.data))
        if recovered:
            self._notify_feed_entities("alarms")
        return self.data

    async def async_update_dailies(self, **kwargs: Any) -> dict[str, Any]:
        area_id = kwargs.get("area_id") or self.area_id
        try:
            status, text = await self.async_fetch(f"weixinfc/{area_id}.html")
        except Exception as exc:
            raise self._mark_feed_failed("dailies", str(exc)) from exc

        if status != 200:
            self.data["dailies_text"] = text
            raise self._mark_feed_failed("dailies", f"HTTP {status}")
        self.data.pop("dailies_text", None)

        if not (match := RE_DAILIES.search(text)):
            raise self._mark_feed_failed("dailies", "missing fc in response")
        try:
            self.data["dailies"] = (json.loads(match.group(1)) or {}).get("f") or []
        except ValueError as exc:
            raise self._mark_feed_failed("dailies", f"invalid fc JSON: {exc}") from exc

        self._mark_feed_ok("dailies")
        return self.data

    async def async_update_hourlies(self, **kwargs: Any) -> dict[str, Any]:
        area_id = kwargs.get("area_id") or self.area_id
        try:
            status, text = await self.async_fetch(f"wap_180h/{area_id}.html")
        except Exception as exc:
            raise self._mark_feed_failed("hourlies", str(exc)) from exc

        if status != 200:
            self.data["hourlies_text"] = text
            raise self._mark_feed_failed("hourlies", f"HTTP {status}")
        self.data.pop("hourlies_text", None)

        if not (match := RE_HOURLIES.search(text)):
            raise self._mark_feed_failed("hourlies", "missing fc180 in response")
        try:
            self.data["hourlies"] = (json.loads(match.group(1)) or {}).get("jh") or []
        except ValueError as exc:
            raise self._mark_feed_failed("hourlies", f"invalid fc180 JSON: {exc}") from exc

        self._mark_feed_ok("hourlies")
        return self.data

    async def async_update_minutely(self, **kwargs: Any) -> dict[str, Any]:
        try:
            status, text = await self.api.async_fetch(
                "mpf_v3/webgis/minute",
                "mpf",
                params={
                    "lat": self.station.latitude,
                    "lon": self.station.longitude,
                },
            )
        except Exception as exc:
            raise self._mark_feed_failed("minutely", str(exc)) from exc

        if status != 200 or not text:
            raise self._mark_feed_failed("minutely", f"HTTP {status} or empty body")
        try:
            minutely = json.loads(text) or {}
        except ValueError as exc:
            raise self._mark_feed_failed(
                "minutely", f"invalid JSON: {text[:120]}"
            ) from exc
        if not minutely:
            raise self._mark_feed_failed("minutely", "empty minutely payload")

        self.data["minutely"] = minutely
        recovered = self._mark_feed_ok("minutely")
        self.push_state(self.decode(minutely))
        if recovered:
            self._notify_feed_entities("minutely")
        await self.async_update_entities()
        return self.data

    async def async_update_observe(self, **kwargs: Any) -> dict[str, Any]:
        area_id = kwargs.get("area_id") or self.area_id
        try:
            status, text = await self.async_fetch(f"weather/{area_id}.shtml", "www")
        except Exception as exc:
            raise self._mark_feed_failed("observe", str(exc)) from exc

        if status != 200:
            raise self._mark_feed_failed("observe", f"HTTP {status}")

        data: dict[str, Any] = {}
        if not (match := RE_OBSERVE.search(text)):
            raise self._mark_feed_failed("observe", "missing observe24h_data in response")

        try:
            observed = (json.loads(match.group(1)) or {}).get("od") or {}
        except ValueError as exc:
            raise self._mark_feed_failed("observe", f"invalid observe JSON: {exc}") from exc

        rows = observed.get("od2") or []
        rows.reverse()
        start = _parse_observe_time(observed.get("od0"))
        if start is None:
            raise self._mark_feed_failed(
                "observe", f"unable to parse observation time {observed.get('od0')}"
            )

        for row in rows:
            moment = start.replace(hour=int(row.get("od21", 0)))
            if moment < start:
                moment += timedelta(days=1)
            start = moment
            try:
                data[moment.strftime(OBSERVE_TIME_FORMAT)] = {
                    **row,
                    "aqi": row.get("od28"),
                    "temp": float(row.get("od22")),
                    "humi": float(row.get("od27")),
                    "rain": float(row.get("od26") or 0),
                    "wind": row.get("od24"),
                    "wind_level": float(row.get("od25") or 0),
                    "wind_angel": float(row.get("od23") or 0),
                }
            except (TypeError, ValueError):
                continue

        if data:
            self.data["observe"] = data
            self._mark_feed_ok("observe")
        return data

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.area_id)},
            name=f"{self.station_name}天气",
            model=f"{self.station_code}({self.area_id})",
            configuration_url=self.web_url(f"mweather/{self.area_id}.shtml"),
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def domain(self) -> str | None:
        return self.config.get(CONF_DOMAIN)

    @property
    def area_id(self) -> str | None:
        return self.station.area_id if self.station else None

    @property
    def station_code(self) -> str:
        if not self.station:
            return self.hass.config.location_name
        return (
            self.station.area_code
            or self.station.area_name
            or self.hass.config.location_name
        )

    @property
    def station_name(self) -> str:
        return (self.station.area_name if self.station else None) or self.station_code
