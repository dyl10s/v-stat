"""V-Stat sensor entities."""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util import dt as dt_util

from .const import CONF_WEBHOOK_ID, DATA_RUNTIME, DOMAIN

_LOGGER = logging.getLogger(__name__)


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def friendly_node_name(node_name: str) -> str:
    words = re.sub(r"[-_]+", " ", node_name).strip().title()
    if words.lower().startswith("vstat "):
        return "V-Stat " + words[6:]
    if words.lower() == "vstat":
        return "V-Stat"
    return f"V-Stat {words}" if words else "V-Stat Node"


def _parse_device_class(value: str | None) -> SensorDeviceClass | None:
    if not value:
        return None
    try:
        return SensorDeviceClass(value)
    except ValueError:
        return None


def _parse_state_class(value: str | None) -> SensorStateClass | None:
    if not value:
        return None
    try:
        return SensorStateClass(value)
    except ValueError:
        return None


async def async_setup_entry(hass, entry, async_add_entities) -> bool:
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime["add_entities"] = async_add_entities

    heartbeat = VStatGatewayHeartbeatSensor()
    runtime["gateway_entity"] = heartbeat
    async_add_entities([heartbeat])
    return True


class VStatGatewayHeartbeatSensor(SensorEntity):
    """Last update time reported by the V-Stat gateway."""

    _attr_has_entity_name = True
    _attr_name = "Last Update"
    _attr_unique_id = "vstat_gateway_last_update"
    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-outline"
    _attr_device_info = DeviceInfo(
        identifiers={(DOMAIN, "gateway")},
        manufacturer="V-Stat",
        name="V-Stat Gateway",
        model="ESP-NOW Gateway",
    )

    def set_timestamp(self, timestamp: str) -> None:
        parsed = dt_util.parse_datetime(timestamp)
        if parsed is None:
            return
        self._attr_native_value = parsed
        if self.hass is not None:
            self.async_write_ha_state()


class VStatSensor(SensorEntity):
    """A sensor reported by a V-Stat node."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        node_slug: str,
        node_name: str,
        friendly_node: str,
        node_mac: str,
        sensor_id: str,
        meta: dict,
    ) -> None:
        self._sensor_id = sensor_id
        self._attr_unique_id = f"vstat_{node_slug}_{sensor_id}"
        self._attr_name = meta.get("name") or sensor_id.replace("_", " ").title()
        self._attr_native_unit_of_measurement = meta.get("unit_of_measurement")
        self._attr_device_class = _parse_device_class(meta.get("device_class"))
        self._attr_state_class = _parse_state_class(meta.get("state_class"))
        self._attr_icon = meta.get("icon")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, node_slug)},
            manufacturer="V-Stat",
            name=friendly_node,
            model="Floating Hydrometer",
            via_device=(DOMAIN, "gateway"),
        )
        self._attr_extra_state_attributes = {
            "node": node_name,
            "node_mac": node_mac,
        }

    def set_value(self, state: str) -> None:
        if self._attr_device_class == SensorDeviceClass.TIMESTAMP:
            value: datetime | None = dt_util.parse_datetime(str(state))
        else:
            try:
                numeric = float(state)
                value = numeric if math.isfinite(numeric) else None
            except (TypeError, ValueError):
                value = None
        self._attr_native_value = value
        if self.hass is not None:
            self.async_write_ha_state()
