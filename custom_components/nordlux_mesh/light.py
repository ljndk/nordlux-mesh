"""Entités light pour les ampoules Nordlux Smart (commandes de l'app : Light CTL Set détourné).

État :
  - après une commande, l'état affiché est mis à jour tout de suite (optimiste) ;
  - toutes les STATE_POLL_S secondes (et peu après le démarrage), l'état réel est relu : « present lightness »
    de Light CTL Status = luminosité en % (0 = éteinte). Les statuts Generic OnOff / Light Lightness, eux,
    ne reflètent pas la lumière. Sans réponse isolée, le dernier état connu est conservé ; après
    UNRESPONSIVE_AFTER lectures sans réponse, l'entité devient indisponible (comme une entité Zigbee) ;
  - l'état est aussi restauré au redémarrage.
`assumed_state` n'est pas utilisé, pour que Home Assistant affiche un interrupteur standard.
"""
from __future__ import annotations

import time
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS, ATTR_TRANSITION, ColorMode, LightEntity, LightEntityFeature,
)
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import NordluxConfigEntry
from .const import CONF_DEVICES
from .entity import light_device_info
from .hub import NordluxMeshHub, entry_value, parse_devices
from .nxadd import HOUSE_GROUP

DEFAULT_TRANSITION_MS = 400  # valeur utilisée par l'app


async def async_setup_entry(hass: HomeAssistant, entry: NordluxConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    hub = entry.runtime_data
    devices = parse_devices(entry_value(entry, CONF_DEVICES, ""))
    entities: list[LightEntity] = [NordluxLight(hub, entry, name, unicast) for name, unicast in devices]
    if devices:
        entities.append(NordluxHouseLight(hub, entry, [u for _, u in devices]))
    async_add_entities(entities)


async def _send_on(hub: NordluxMeshHub, dst: int, brightness: int | None, transition_ms: int,
                   was_on: bool, reply_from: set[int]) -> None:
    """Turn on (and set brightness); batched with other lights' commands by the hub."""
    steps = []
    if brightness is None or not was_on:
        steps.append((dst, lambda link: link.nx_on_access()))
    if brightness is not None:
        pct = max(1, round(brightness * 100 / 255))
        steps.append((dst, lambda link: link.nx_brightness_access(pct, transition_ms=transition_ms)))
    await hub.async_command(steps, reply_from)


class NordluxLight(CoordinatorEntity, RestoreEntity, LightEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_supported_features = LightEntityFeature.TRANSITION

    def __init__(self, hub: NordluxMeshHub, entry: NordluxConfigEntry, name: str, unicast: int) -> None:
        super().__init__(hub.coordinator)
        self._hub = hub
        self._unicast = unicast
        self._attr_unique_id = f"{entry.entry_id}_{unicast:04x}"
        self._attr_is_on = None
        self._attr_brightness = 255
        self._last_command = 0.0  # time.monotonic() de la dernière commande envoyée
        self._attr_extra_state_attributes = {"mesh_address": f"0x{unicast:04X}"}
        self._attr_device_info = light_device_info(entry, name, unicast)

    @property
    def available(self) -> bool:
        # Indisponible après plusieurs lectures sans réponse (comme une entité Zigbee) ; une lecture manquée
        # isolée ne change rien.
        return self._unicast not in ((self.coordinator.data or {}).get("unresponsive") or set())

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._attr_is_on = last.state == STATE_ON
            if last.attributes.get(ATTR_BRIGHTNESS) is not None:
                self._attr_brightness = int(last.attributes[ATTR_BRIGHTNESS])

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        # Lecture échouée (anciennes données) ou commencée avant notre dernière commande : on l'ignore.
        if not self.coordinator.last_update_success or data.get("read_at", 0) < self._last_command:
            self.async_write_ha_state()  # la disponibilité peut quand même avoir changé
            return
        pct = data.get("lightness", {}).get(self._unicast)
        if pct is not None:
            self._attr_is_on = pct > 0
            if pct > 0:
                self._attr_brightness = max(1, min(255, round(min(pct, 100) * 255 / 100)))
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._last_command = time.monotonic()
        dst = self._unicast
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        transition_ms = int(kwargs[ATTR_TRANSITION] * 1000) if ATTR_TRANSITION in kwargs else DEFAULT_TRANSITION_MS
        await _send_on(self._hub, dst, brightness, transition_ms, was_on=bool(self._attr_is_on), reply_from={dst})
        if brightness is not None:
            self._attr_brightness = brightness
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._last_command = time.monotonic()
        dst = self._unicast
        await self._hub.async_command([(dst, lambda link: link.nx_off_access())], {dst})
        self._attr_is_on = False
        self.async_write_ha_state()


class NordluxHouseLight(CoordinatorEntity, LightEntity):
    """All lights of the house, switched with ONE message to the house group address (0xC000).

    The Nordlux app configures every bulb with the house group, so the bulbs react at the same time
    instead of one after another. The state is derived from the polled state of the individual bulbs."""

    _attr_has_entity_name = False
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_supported_features = LightEntityFeature.TRANSITION
    _attr_icon = "mdi:lightbulb-group"

    def __init__(self, hub: NordluxMeshHub, entry: NordluxConfigEntry, unicasts: list[int]) -> None:
        super().__init__(hub.coordinator)
        self._hub = hub
        self._unicasts = unicasts
        self._attr_unique_id = f"{entry.entry_id}_group_{HOUSE_GROUP:04x}"
        self._attr_name = "Nordlux alle lamper"
        self._attr_is_on = None
        self._attr_brightness = 255
        self._last_command = 0.0
        self._attr_extra_state_attributes = {"mesh_address": f"0x{HOUSE_GROUP:04X}"}

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        if self.coordinator.last_update_success and data.get("read_at", 0) >= self._last_command:
            values = [v for u, v in (data.get("lightness") or {}).items() if u in self._unicasts and v is not None]
            if values:
                on = [v for v in values if v > 0]
                self._attr_is_on = bool(on)
                if on:
                    self._attr_brightness = max(1, min(255, round(min(max(on), 100) * 255 / 100)))
        self.async_write_ha_state()

    async def _after_command(self) -> None:
        self.async_write_ha_state()
        # The individual bulbs only learn the new state from a read-back.
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._last_command = time.monotonic()
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        transition_ms = int(kwargs[ATTR_TRANSITION] * 1000) if ATTR_TRANSITION in kwargs else DEFAULT_TRANSITION_MS
        await _send_on(self._hub, HOUSE_GROUP, brightness, transition_ms, was_on=bool(self._attr_is_on),
                       reply_from=set(self._unicasts))
        self._attr_is_on = True
        if brightness is not None:
            self._attr_brightness = brightness
        await self._after_command()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._last_command = time.monotonic()
        await self._hub.async_command([(HOUSE_GROUP, lambda link: link.nx_off_access())], set(self._unicasts))
        self._attr_is_on = False
        await self._after_command()
