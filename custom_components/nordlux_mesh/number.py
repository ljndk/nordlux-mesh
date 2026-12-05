"""« Nordlux effekthastighed »: speed of the light effects of « Nordlux alle lamper » (100 % = normal)."""
from __future__ import annotations

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NordluxConfigEntry


async def async_setup_entry(hass: HomeAssistant, entry: NordluxConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([NordluxEffectSpeed(entry)])


class NordluxEffectSpeed(RestoreNumber):
    _attr_has_entity_name = False
    _attr_name = "Nordlux effekthastighed"
    _attr_icon = "mdi:speedometer"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 25
    _attr_native_max_value = 400
    _attr_native_step = 25
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry: NordluxConfigEntry) -> None:
        self._hub = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_effect_speed"
        self._attr_native_value = 100

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_number_data()) is not None and last.native_value is not None:
            self._attr_native_value = last.native_value
        self._hub.effect_speed = self._attr_native_value / 100

    async def async_set_native_value(self, value: float) -> None:
        self._attr_native_value = value
        self._hub.effect_speed = value / 100
        self.async_write_ha_state()
