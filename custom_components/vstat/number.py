"""V-Stat number entities."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .sensor import friendly_node_name


class VStatNumber(RestoreNumber):
    """A persistent number entity for a V-Stat node."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        node_slug: str,
        node_name: str,
        key: str,
        name: str,
        icon: str,
        min_value: float,
        max_value: float,
        step: float,
        default: float | None = None,
        on_change: Callable[[float], None] | None = None,
    ) -> None:
        self._attr_unique_id = f"vstat_{node_slug}_{key}"
        self._attr_name = name
        self._attr_icon = icon
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step
        self._attr_native_value = default
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, node_slug)},
            manufacturer="V-Stat",
            name=friendly_node_name(node_name),
            model="Floating Hydrometer",
            via_device=(DOMAIN, "gateway"),
        )
        self._attr_extra_state_attributes = {"node": node_name}
        self._on_change = on_change

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._attr_native_value = last.native_value
        if self._on_change is not None and self._attr_native_value is not None:
            self._on_change(self._attr_native_value)

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self.async_write_ha_state()
        if self._on_change is not None:
            self._on_change(value)


async def async_setup_entry(hass, entry, async_add_entities) -> bool:
    runtime = hass.data[DOMAIN][entry.entry_id]
    runtime["add_numbers"] = async_add_entities
    return True
