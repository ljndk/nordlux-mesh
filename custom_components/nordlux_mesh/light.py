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

import asyncio
import logging
import time
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS, ATTR_COLOR_TEMP_KELVIN, ATTR_EFFECT, ATTR_RGB_COLOR, ATTR_TRANSITION, ATTR_WHITE, EFFECT_OFF,
    ColorMode, LightEntity, LightEntityFeature,
)
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import NordluxConfigEntry
from .const import CONF_DEVICES
from .effects import EFFECTS
from .entity import light_device_info, light_meta
from .hub import NordluxMeshHub, entry_value, parse_devices, status_lightness
from .mesh import OP_CTL_GET
from .nxadd import HOUSE_GROUP, model_info

_LOGGER = logging.getLogger(__name__)

DEFAULT_TRANSITION_MS = 400  # valeur utilisée par l'app
# An off bulb asked to fade: "on" first (it lights up as it was switched off, e.g. dimmed), then the fade
# this long after. Sent right after "on", even with the bulb's own delay field set, a group fade was
# ignored and the bulbs stayed at the "on" level (log of 14/12/2026); 0.8 s after it, it worked.
ON_THEN_FADE_GAP_S = 0.7
# The group entity's read-back of every bulb waits this long after a command.
READ_BACK_AFTER_S = 4.0
# Fades at least this long, on an off bulb, are sent as "on" then the fade.
ON_THEN_FADE_MIN_MS = 1000

# White colour temperature of the colour models (catalogue range 2200–6500 K). It travels in the same Light CTL
# Set as the brightness (temperature field = 800 + shade, shade 1–100 %, 1 = warmest), so the bulb fades both
# together. Shade 0 (temperature 800) is ignored by the bulbs. As found upstream by listening to the app
# (ludovicalchi/ha-nordlux-mesh, 14/12/2026). The white mode keeps the shade the integration always sent (100 %).
MIN_KELVIN, MAX_KELVIN = 2200, 6500
WHITE_SHADE_PCT = 100


def _shade_pct(kelvin: int) -> int:
    """Shade (1–100 %, 1 = warmest) of the Light CTL temperature field for a colour temperature in kelvin."""
    k = max(MIN_KELVIN, min(MAX_KELVIN, int(kelvin)))
    return max(1, min(100, round(1 + (k - MIN_KELVIN) * 99 / (MAX_KELVIN - MIN_KELVIN))))


def is_colour_model(entry: NordluxConfigEntry, unicast: int) -> bool:
    """RGB models (A60 / Globe 95 / GU10 / DON Downlight « Colour ») accept the vendor colour command."""
    model = model_info(light_meta(entry, unicast).get("beacon"))
    return bool(model and "Colour" in model[0])


async def async_setup_entry(hass: HomeAssistant, entry: NordluxConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    hub = entry.runtime_data
    devices = parse_devices(entry_value(entry, CONF_DEVICES, ""))
    entities: list[LightEntity] = [NordluxLight(hub, entry, name, unicast, is_colour_model(entry, unicast))
                                   for name, unicast in devices]
    if devices:
        colour = {u for _, u in devices if is_colour_model(entry, u)}
        entities.append(NordluxHouseLight(hub, entry, [u for _, u in devices], bool(colour), colour))
    async_add_entities(entities)


def _pct(brightness: int) -> int:
    return max(1, min(100, round(brightness * 100 / 255)))


def _ordered(targets: list[int], builders: list) -> list:
    """One message per bulb and step, ordered step by step: every bulb gets step 1, then every bulb gets
    step 2, ... Ordered bulb by bulb, bulb 1 got all its messages before bulb 2 got any, so the bulbs
    changed one after another."""
    return [(dst, build) for build in builders for dst in targets]


class _NordluxCommands(LightEntity):
    """Shared command logic. White = Light CTL Set (as the app); colour = vendor message 0xD2/0x1111.

    Subclasses set `_targets` (unicast addresses the commands go to) and `_reply_from` (bulbs expected to
    answer). Commands always go to each bulb's own address: since 05/12/2026 the bulbs no longer answer
    messages sent to the house group 0xC000 (unicast keeps working), so the group address is not used."""

    _targets: list[int]
    _reply_from: set[int]
    _hub: NordluxMeshHub
    _last_command: float
    _attr_supported_features = LightEntityFeature.TRANSITION

    def _setup_modes(self, colour: bool) -> None:
        self._colour = colour
        if colour:
            self._attr_supported_color_modes = {ColorMode.COLOR_TEMP, ColorMode.RGB, ColorMode.WHITE}
            self._attr_color_mode = ColorMode.WHITE
            self._attr_rgb_color = (255, 255, 255)
            self._attr_min_color_temp_kelvin = MIN_KELVIN
            self._attr_max_color_temp_kelvin = MAX_KELVIN
            self._attr_color_temp_kelvin = MAX_KELVIN
        else:
            self._attr_supported_color_modes = {ColorMode.BRIGHTNESS}
            self._attr_color_mode = ColorMode.BRIGHTNESS

    def _restore_colour(self, attributes: dict) -> None:
        if not self._colour:
            return
        if attributes.get("color_mode") == ColorMode.RGB and attributes.get(ATTR_RGB_COLOR):
            self._attr_color_mode = ColorMode.RGB
            self._attr_rgb_color = tuple(attributes[ATTR_RGB_COLOR])
        elif attributes.get("color_mode") == ColorMode.COLOR_TEMP and attributes.get(ATTR_COLOR_TEMP_KELVIN):
            self._attr_color_mode = ColorMode.COLOR_TEMP
            self._attr_color_temp_kelvin = int(attributes[ATTR_COLOR_TEMP_KELVIN])

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._last_command = time.monotonic()
        transition_ms = int(kwargs[ATTR_TRANSITION] * 1000) if ATTR_TRANSITION in kwargs else DEFAULT_TRANSITION_MS
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        rgb = kwargs.get(ATTR_RGB_COLOR)
        kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN) if self._colour else None
        if ATTR_WHITE in kwargs:  # "white" button: back to white light at the given brightness
            brightness = kwargs[ATTR_WHITE]
            mode = ColorMode.WHITE
        elif kelvin is not None:
            mode = ColorMode.COLOR_TEMP
        elif rgb is not None or (self._attr_color_mode == ColorMode.RGB and brightness is not None):
            mode = ColorMode.RGB
        else:
            mode = self._attr_color_mode
        if mode == ColorMode.COLOR_TEMP and kelvin is None:
            kelvin = self._attr_color_temp_kelvin or MAX_KELVIN

        # `level`: the messages that set the colour or brightness. A separate "on" message before them made
        # an off bulb light up in its previous colour for a moment (the "on" has no transition), so "on" is
        # only sent first when the bulbs are known to need it (hub.level_switches_on, learned below).
        level: list = []
        if mode == ColorMode.RGB:
            kind = "rgb"
            rgb = tuple(rgb or self._attr_rgb_color or (255, 255, 255))
            pct = _pct(brightness if brightness is not None else (self._attr_brightness or 255))
            level.append(lambda link: link.nx_rgb_access(*rgb, pct))
            # The colour message has no reply: a CTL Get keeps the link waiting for the bulbs' status.
            level.append(lambda link: OP_CTL_GET)
        else:
            kind = "white"
            force_white = (ATTR_WHITE in kwargs or ATTR_COLOR_TEMP_KELVIN in kwargs
                           or self._attr_color_mode == ColorMode.RGB and brightness is not None)
            shade = _shade_pct(kelvin) if mode == ColorMode.COLOR_TEMP else WHITE_SHADE_PCT
            if brightness is not None or force_white:
                pct = _pct(brightness if brightness is not None else (self._attr_brightness or 255))
                level.append(lambda link: link.nx_brightness_access(pct, shade, transition_ms=transition_ms))

        def on(link):
            return link.nx_on_access()

        started = self._last_command
        fade_after_on = False
        if not level:  # plain "turn on": the bulbs come back as they were
            builders, trying_without_on = [on], False
        elif self._attr_is_on:
            builders, trying_without_on = level, False
        elif kind == "white" and transition_ms >= ON_THEN_FADE_MIN_MS:
            # Fade up from the level the bulb was switched off at (e.g. dimmed first): "on" brings it back
            # there with no flash, and the fade follows ON_THEN_FADE_GAP_S later (below).
            builders, trying_without_on, fade_after_on = [on], False, True
        elif self._hub.level_switches_on[kind] is False:
            builders, trying_without_on = [on, *level], False
        else:
            builders, trying_without_on = level, True
        steps = _ordered(self._targets, builders)
        # Show the new state right away (optimistic); the bulbs' replies are awaited afterwards.
        previous = self._snapshot()
        if mode == ColorMode.RGB:
            self._attr_rgb_color = rgb
        if mode == ColorMode.COLOR_TEMP:
            self._attr_color_temp_kelvin = kelvin
        if self._colour:
            self._attr_color_mode = mode
        if brightness is not None:
            self._attr_brightness = brightness
        self._attr_is_on = True
        self.async_write_ha_state()
        got = await self._run_or_revert(steps, previous, after=not (trying_without_on or fade_after_on),
                                        wait=trying_without_on)
        if fade_after_on:
            await asyncio.sleep(ON_THEN_FADE_GAP_S)
            if self._last_command == started:  # no newer command meanwhile
                await self._run_or_revert(_ordered(self._targets, level), previous)
            return
        if trying_without_on:
            await self._check_switched_on(kind, level, got, previous)

    async def _check_switched_on(self, kind: str, level: list, got: dict[int, bytes],
                                 previous: dict[str, Any]) -> None:
        """The bulbs were off and got only the colour / brightness message. Bulbs that answer that they are
        still off get "on" plus the same message again at once, and from then on "on" is sent first
        (remembered until Home Assistant restarts). If they came on, "on" is never sent before a level."""
        lightness = {u: status_lightness(p) for u, p in got.items()}
        still_off = [u for u in self._targets if lightness.get(u) == 0]
        if still_off:
            if self._hub.level_switches_on[kind] is not False:
                _LOGGER.info("A %s message alone does not switch Nordlux bulbs on: sending \"on\" first from now on",
                             kind)
            self._hub.level_switches_on[kind] = False
            await self._run_or_revert(_ordered(still_off, [lambda link: link.nx_on_access(), *level]), previous)
            return
        if any(v for v in lightness.values()) and self._hub.level_switches_on[kind] is None:
            _LOGGER.info("A %s message alone switches Nordlux bulbs on: no separate \"on\" message is sent", kind)
            self._hub.level_switches_on[kind] = True
        await self._after_command()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._last_command = time.monotonic()
        previous = self._snapshot()
        self._attr_is_on = False
        self.async_write_ha_state()
        await self._run_or_revert(_ordered(self._targets, [lambda link: link.nx_off_access()]), previous)

    def _snapshot(self) -> dict[str, Any]:
        return {"is_on": self._attr_is_on, "brightness": self._attr_brightness,
                "color_mode": self._attr_color_mode, "rgb": getattr(self, "_attr_rgb_color", None)}

    async def _run_or_revert(self, steps: list, previous: dict[str, Any], after: bool = True,
                             wait: bool = False) -> dict[int, bytes]:
        """`wait`: wait for the bulbs' replies (only needed to learn from them); otherwise this returns as soon
        as the commands are written and the hub checks them in the background."""
        try:
            got = await self._hub.async_command(steps, self._reply_from, wait=wait)
        except Exception:
            self._attr_is_on = previous["is_on"]
            self._attr_brightness = previous["brightness"]
            self._attr_color_mode = previous["color_mode"]
            if previous["rgb"] is not None:
                self._attr_rgb_color = previous["rgb"]
            self.async_write_ha_state()
            raise
        if after:
            await self._after_command()
        return got

    async def _after_command(self) -> None:
        """Hook after a successful command (the house light requests a read-back)."""


class NordluxLight(CoordinatorEntity, RestoreEntity, _NordluxCommands):
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, hub: NordluxMeshHub, entry: NordluxConfigEntry, name: str, unicast: int,
                 colour: bool = False) -> None:
        super().__init__(hub.coordinator)
        self._hub = hub
        self._unicast = unicast
        self._targets = [unicast]
        self._reply_from = {unicast}
        self._setup_modes(colour)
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
            self._restore_colour(last.attributes)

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


class NordluxHouseLight(CoordinatorEntity, RestoreEntity, _NordluxCommands):
    """All lights of the house. Each bulb gets its own message, all written back to back in one batch so
    they react at practically the same time (the house group 0xC000 stopped answering on 05/12/2026).
    The state is derived from the polled state of the individual bulbs."""

    _attr_has_entity_name = False
    _attr_icon = "mdi:lightbulb-group"

    _attr_supported_features = LightEntityFeature.TRANSITION | LightEntityFeature.EFFECT
    _attr_effect_list = EFFECTS

    def __init__(self, hub: NordluxMeshHub, entry: NordluxConfigEntry, unicasts: list[int],
                 colour: bool = False, colour_unicasts: set[int] | None = None) -> None:
        super().__init__(hub.coordinator)
        self._hub = hub
        self._unicasts = unicasts
        self._colour_unicasts = set(colour_unicasts or ())
        self._targets = list(unicasts)
        self._reply_from = set(unicasts)
        self._setup_modes(colour)
        self._attr_unique_id = f"{entry.entry_id}_group_{HOUSE_GROUP:04x}"
        self._attr_name = "Nordlux alle lamper"
        self._attr_is_on = None
        self._attr_brightness = 255
        self._last_command = 0.0
        self._attr_extra_state_attributes = {"mesh_address": f"0x{HOUSE_GROUP:04X}"}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._restore_colour(last.attributes)
        self.async_on_remove(self._hub.add_effect_listener(self.async_write_ha_state))

    @property
    def effect(self) -> str | None:
        return self._hub.effect

    async def async_turn_on(self, **kwargs: Any) -> None:
        effect = kwargs.get(ATTR_EFFECT)
        if effect in EFFECTS:
            self._last_command = time.monotonic()
            self._attr_is_on = True
            await self._hub.async_start_effect(effect, self._unicasts, self._colour_unicasts)
            return
        if effect == EFFECT_OFF and len(kwargs) == 1:
            await self._hub.async_stop_effect()
            return
        await super().async_turn_on(**kwargs)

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

    @property
    def available(self) -> bool:
        # Not tied to the success of the last state read (CoordinatorEntity's default): a read that failed
        # or was cancelled made this entity unavailable until the next read, and Home Assistant silently
        # skips unavailable entities, so light modes did nothing for up to STATE_POLL_S (05/12/2026).
        unresponsive = (self.coordinator.data or {}).get("unresponsive") or set()
        return not set(self._unicasts) <= unresponsive

    async def _after_command(self) -> None:
        # The individual bulbs only learn the new state from a read-back. It runs in the background:
        # awaited here, it was cancelled together with the service call when an automation in
        # « restart » mode switched again, and a cancelled read counts as a failed one.
        async def _later() -> None:
            # Not at once: the command's own check is asking the bulbs then, and two rounds of questions
            # plus their answers crowded the mesh enough to lose the next command (14/12/2026).
            await asyncio.sleep(READ_BACK_AFTER_S)
            await self.coordinator.async_request_refresh()
        self.hass.async_create_background_task(_later(), f"{self.entity_id} read-back")
