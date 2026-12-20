"""V-Stat number entities."""

from __future__ import annotations

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .sensor import friendly_node_name


class VStatStartingGravity(RestoreNumber):
    """User-entered original gravity for a V-Stat node."""

    _attr_has_entity_name = True
    _attr_name = "Starting Gravity"
    _attr_icon = "mdi:flask"
    _attr_native_min_value = 0.980
    _attr_native_max_value = 1.200
    _attr_native_step = 0.001
    _attr_mode = NumberMode.BOX
    _attr_should_poll = False

    def __init__(self, node_slug: str, node_name: str) -> None:
        self._attr_unique_id = f"vstat_{node_slug}_starting_gravity"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, node_slug)},
            manufacturer="V-Stat",
            name=friendly_node_name(node_name),
            model="Floating Hydrometer",
            via_device=(DOMAIN, "gateway"),
        )
        self._attr_extra_state_attributes = {"node": node_name}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._attr_native_value = last.native_value

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()


async def async_setup_entry(hass, entry, async_add_entities) -> bool:
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime["add_numbers"] = async_add_entities
    return True
