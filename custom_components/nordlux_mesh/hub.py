"""Hub : connexion au proxy mesh via le Bluetooth de Home Assistant, SEQ persistant, sérialisation."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store

from .const import (
    CONF_APPKEY, CONF_DEVICES, CONF_IV_INDEX, CONF_META, CONF_NETKEY, CONF_PROXIES, CONF_SRC, DOMAIN,
    BATCH_WINDOW_S, EFFECT_DEAD_S, EFFECT_PROBE_S, IDLE_DISCONNECT_S, KEEPALIVE_S, SEQ_BLOCK, STORAGE_VERSION,
    USE_HOUSE_GROUP,
)
from .effects import effect_frames
from .mesh import (
    NX_COLOUR_OP, NX_TEMP_OFF, NX_TEMP_ON, OP_CTL_GET, OP_CTL_SET, OP_CTL_STATUS, PROXY_SERVICE, STALE_AFTER_S,
    REPLY_SPACING_S, MeshNetwork, NoReplyError, ProxyLink, nx_ctl_access, transition_byte,
)
from .nxadd import HOUSE_GROUP, NX_COMPANY, parse_nx_mfr

_LOGGER = logging.getLogger(__name__)


def parse_devices(text: str) -> list[tuple[str, int]]:
    """« Nom = 0x2005 » par ligne -> [(nom, adresse unicast)]. Lève ValueError si invalide."""
    out: list[tuple[str, int]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"ligne sans « = » : {line}")
        name, addr = (p.strip() for p in line.rsplit("=", 1))
        unicast = int(addr, 0)
        if not name or not 0x0001 <= unicast <= 0x7FFF:
            raise ValueError(f"adresse unicast invalide : {line}")
        out.append((name, unicast))
    if len({u for _, u in out}) != len(out):
        raise ValueError("adresse unicast en double")
    return out


def entry_value(entry: ConfigEntry, key: str, default: Any = None) -> Any:
    """Les options (modifiables après coup) priment sur les données initiales."""
    return entry.options.get(key, entry.data.get(key, default))


def adv_info(hass: HomeAssistant) -> dict[int, dict[str, Any]]:
    """Ampoules configurées visibles, d'après leurs annonces (données 0x6E78), indexées par adresse unicast :
    mac, rssi, source (adaptateur ou proxy qui la reçoit), code du modèle, version du firmware."""
    out: dict[int, dict[str, Any]] = {}
    for si in bluetooth.async_discovered_service_info(hass, connectable=False):
        info = parse_nx_mfr(si.manufacturer_data.get(NX_COMPANY))
        if not info or not info["configured"]:
            continue
        prev = out.get(info["addr"])
        if prev is None or si.rssi > prev["rssi"]:
            out[info["addr"]] = {"mac": si.address.upper(), "rssi": si.rssi, "source": si.source,
                                 "code": info["beacon"], "version": info["version"]}
    return out


def mac_of_unicast(hass: HomeAssistant, unicast: int) -> str | None:
    """Adresse BLE de l'ampoule qui annonce (données 0x6E78) cette adresse unicast, si elle est visible."""
    found = adv_info(hass).get(unicast)
    return found["mac"] if found else None


async def async_remove_light(hass: HomeAssistant, entry: ConfigEntry, unicast: int,
                             reset: bool) -> tuple[dict[str, Any], str | None]:
    """Réinitialise l'ampoule (si demandé, au mieux) et renvoie (nouvelles options sans elle, erreur de réinitialisation).

    La suppression n'est jamais bloquée : si aucun proxy n'est joignable, l'erreur est renvoyée à l'appelant."""
    mac = mac_of_unicast(hass, unicast)
    reset_error: str | None = None
    if reset:
        try:
            await entry.runtime_data.run(lambda link: link.nx_reset(unicast))
        except Exception as err:  # noqa: BLE001
            reset_error = str(err)
    devices = parse_devices(entry_value(entry, CONF_DEVICES, ""))
    proxies = [m.strip() for m in entry_value(entry, CONF_PROXIES, "").split(",") if m.strip()]
    # Une ampoule réinitialisée reste un proxy, mais d'un autre réseau : on la retire des proxys.
    if mac and mac in proxies and len(proxies) > 1:
        proxies.remove(mac)
    meta = dict(entry_value(entry, CONF_META, {}) or {})
    meta.pop(f"0x{unicast:04X}", None)
    return {
        CONF_IV_INDEX: entry_value(entry, CONF_IV_INDEX, 0),
        CONF_PROXIES: ", ".join(proxies),
        CONF_DEVICES: "\n".join(f"{n} = 0x{u:04X}" for n, u in devices if u != unicast),
        CONF_META: meta,
    }, reset_error


def _without_tid(access: bytes) -> bytes:
    """Payload without its transaction id, so identical commands compare equal."""
    if access[:2] == OP_CTL_SET and len(access) > 8:
        return access[:8] + access[9:]
    return access


def status_lightness(payload: bytes) -> int | None:
    """Lightness (%) from a Light CTL Status payload. 0 = the bulb is off.

    Nordlux bulbs always put the lightness they are heading for, in %, in the first two bytes. During a
    transition, bytes 4-8 hold other (raw) values, not the target the Mesh specification puts there: read
    as the target, they made every faded command look missed and sent again (log of 14/12/2026)."""
    if len(payload) >= 2:
        return int.from_bytes(payload[0:2], "little")
    return None


def access_delay_s(access: bytes) -> float:
    """How long the bulb waits before carrying out a Light CTL Set (its delay field, 5 ms steps)."""
    if access[:2] == OP_CTL_SET and len(access) >= 11:
        return access[10] * 0.005
    return 0.0


# Status questions are spread out: six asked back to back (and their six answers, relayed through the
# mesh) kept it busy for seconds, and a light command sent meanwhile was lost by most bulbs (14/12/2026).
# The proxy bulb broadcasts only about six messages a second, and every question costs two (the question
# and the answer), so questions closer than this pile up in its queue.
ASK_SPACING_S = 0.3
# Status questions wait until no light command has been written for this long. The proxy bulb carries
# out a command at once but queues its broadcast to the other bulbs behind whatever it is already
# relaying: a command sent while the answers to the previous command's check were still coming in
# reached the other bulbs about 2 s late, or not at all (log of 18/12/2026, 5 of 6 bulbs missed it).
QUIET_BEFORE_ASKING_S = 2.0


def reply_timeout(count: int) -> float:
    """How long to wait for `count` bulbs to answer: they answer one after another, about 0.3-0.4 s apart."""
    return max(1.5, 0.6 + REPLY_SPACING_S * count)


def expected_lightness(access: bytes) -> Callable[[int], bool] | None:
    """What a bulb's status should say once it has carried out `access` (None: nothing to check)."""
    if access[:2] == OP_CTL_SET and len(access) >= 6:
        lightness = int.from_bytes(access[2:4], "little")
        temperature = int.from_bytes(access[4:6], "little")
        if temperature == NX_TEMP_OFF:
            return lambda v: v == 0
        if temperature == NX_TEMP_ON:
            return lambda v: v > 0
        return lambda v: v == lightness
    if access[:3] == NX_COLOUR_OP:
        return lambda v: v > 0
    return None


def coalesce_to_group(items: list[tuple[int, bytes]], house: set[int]) -> list[tuple[int, bytes]] | None:
    """If every bulb of the house gets exactly the same command(s), send them once to the house group
    instead: one mesh message makes all bulbs react at the same instant, like the Nordlux app. Sent one by
    one, the proxy relays them about 0.3 s apart, so the last bulb changed seconds after the first.

    The bulbs carry out group messages but do not answer them (05/12/2026 and 10/12/2026), so each bulb
    is then asked for its status by its own address. Returns None when the batch cannot be grouped."""
    per_dst: dict[int, list[bytes]] = {}
    for dst, access in items:
        if access != OP_CTL_GET:
            per_dst.setdefault(dst, []).append(access)
    if len(house) < 2 or set(per_dst) != house or {d for d, _ in items} != house:
        return None
    first = next(iter(per_dst.values()))
    pattern = [_without_tid(a) for a in first]
    if any([_without_tid(a) for a in accesses] != pattern for accesses in per_dst.values()):
        return None
    return [(HOUSE_GROUP, a) for a in first] + [(u, OP_CTL_GET) for u in sorted(house)]


class NordluxMeshHub:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, int]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.seq")
        self._seq = 1
        self._hwm = 1
        self._lock = asyncio.Lock()
        self._idle_unsub: Callable[[], None] | None = None
        self.proxies: list[str] = [m.strip().upper() for m in entry_value(entry, CONF_PROXIES, "").split(",") if m.strip()]
        self.net: MeshNetwork | None = None
        self.link: ProxyLink | None = None
        self.coordinator: Any = None  # DataUpdateCoordinator de l'état réel, créé dans __init__.py
        self.last_seen: dict[int, Any] = {}  # adresse unicast -> datetime de la dernière réponse
        self.ota_running: set[int] = set()  # ampoules en cours de flashage (pas d'alerte « mode mise à jour »)
        # Light commands issued within BATCH_WINDOW_S are sent together (see async_command).
        self._pending: list[tuple[list, set[int], asyncio.Future, int]] = []
        # Newest command id per bulb: a queued command that a newer one replaces before it is sent is
        # dropped, so clicking quickly through light modes never builds up a backlog (see _flush).
        self._command_id = 0
        self.last_write = 0.0  # time.monotonic() of the last light command written (see _wait_quiet)
        self._latest: dict[int, int] = {}
        # Does a brightness / colour message alone switch an off bulb on? None = not seen yet. Learned from
        # the bulbs' replies (light.py): when it does, no separate "on" message is sent first, so the bulb
        # does not flash its previous colour before the new one.
        self.level_switches_on: dict[str, bool | None] = {"white": None, "rgb": None}
        # Light effects (effects.py), played on « Nordlux alle lamper ». Any other command stops them.
        self.effect: str | None = None
        self.effect_speed = 1.0  # set by the « Effekthastighed » number entity
        self._effect_task: asyncio.Task | None = None
        self._effect_listeners: list[Callable[[], None]] = []
        self._probe_at = 0.0
        self._probe_index = 0
        self._flush_task: asyncio.Task | None = None
        self._closed = False
        try:
            self.house_unicasts: set[int] = {u for _, u in parse_devices(entry_value(entry, CONF_DEVICES, ""))}
        except ValueError:
            self.house_unicasts = set()

    async def async_setup(self) -> None:
        data = await self._store.async_load() or {}
        # On repart de la borne haute enregistrée : les SEQ réservés mais non utilisés sont perdus,
        # jamais réutilisés.
        self._seq = self._hwm = int(data.get("seq_hwm", 1))
        self.net = MeshNetwork(
            bytes.fromhex(entry_value(self.entry, CONF_NETKEY)),
            bytes.fromhex(entry_value(self.entry, CONF_APPKEY)),
            int(entry_value(self.entry, CONF_IV_INDEX, 0)),
            int(entry_value(self.entry, CONF_SRC)),
            self._alloc_seq,
        )
        self.link = ProxyLink(self.net, self._connect)
        _LOGGER.debug("Hub Nordlux prêt : src 0x%04X, SEQ %d, proxys %s", self.net.src, self._seq, self.proxies)

    def _alloc_seq(self) -> int:
        if self._seq >= self._hwm:
            # Ne devrait pas arriver : _reserve_seq() est appelée avant chaque commande.
            raise HomeAssistantError("SEQ mesh non réservé")
        s = self._seq
        self._seq += 1
        return s

    async def _reserve_seq(self, needed: int = 8) -> None:
        if self._seq + needed >= self._hwm:
            self._hwm = self._seq + needed + SEQ_BLOCK
            await self._store.async_save({"seq_hwm": self._hwm})

    async def _connect(self):
        errors = []
        for mac in self.proxies:
            device = bluetooth.async_ble_device_from_address(self.hass, mac, connectable=True)
            if device is None:
                errors.append(f"{mac} : non visible")
                continue
            try:
                # Jamais de table GATT mémorisée : les ampoules Nordlux décalent leurs handles à chaque
                # connexion (+24 : 66, 90, 114… constaté le 28/11/2026), toute table en cache est périmée.
                client = await establish_connection(BleakClientWithServiceCache, device, f"nordlux {mac}",
                                                    max_attempts=3, use_services_cache=False)
            except Exception as err:  # noqa: BLE001
                errors.append(f"{mac} : {err}")
                continue
            if client.services.get_service(PROXY_SERVICE) is None:
                await client.clear_cache()
                await client.disconnect()
                errors.append(f"{mac} : pas de service Mesh Proxy")
                continue
            _LOGGER.debug("Connecté au proxy mesh %s", mac)
            return client
        raise HomeAssistantError("Aucun proxy Nordlux joignable (" + " ; ".join(errors or ["aucun proxy configuré"]) + ")")

    @asynccontextmanager
    async def exclusive(self):
        """Accès exclusif au Bluetooth (mise à jour du firmware) : lien proxy fermé, commandes et lectures
        en attente jusqu'à la fin."""
        await self.async_stop_effect()
        async with self._lock:
            self._cancel_idle()
            if self.link:
                await self.link.close(clear_cache=True)
            yield

    async def async_read_lightness(self, unicasts: list[int]) -> dict[int, int | None]:
        """Luminosité réelle (%) de chaque ampoule ; None si pas de réponse.

        Every bulb is asked at once; the answers are then awaited without holding the link, so a read never
        delays light commands (it used to hold the link for the ~2 s the six answers take)."""
        wanted = set(unicasts)
        got: dict[int, bytes] = {}
        for attempt in (1, 2):
            if attempt == 2:  # nothing heard at all the first time: the link is probably stale
                await self.run(self._close_link)
            # Answers heard since the last command (its check) are current: only shortly after it, so a
            # periodic read still notices changes made elsewhere (wall switch, Nordlux app).
            fresh = self.last_write if time.monotonic() - self.last_write < 30 else None
            asked = await self._ask_status(wanted, fresh_after=fresh if attempt == 1 else None)
            since = min(asked, fresh) if fresh and attempt == 1 else asked
            got = await self.link.wait_statuses(wanted, since, reply_timeout(len(unicasts)) + ASK_SPACING_S * len(unicasts))
            if got:
                break
            _LOGGER.debug("No bulb answered the state read (try %d)", attempt)
        else:
            raise HomeAssistantError("Aucune ampoule Nordlux n'a répondu")
        return {u: (int.from_bytes(got[u][0:2], "little") if u in got and len(got[u]) >= 4 else None)
                for u in unicasts}

    async def run(self, action: Callable[[ProxyLink], Awaitable[Any]], needed: int = 8) -> Any:
        """Exécute une commande sur le lien proxy (une seule à la fois, une nouvelle tentative).

        `needed` : nombre de messages mesh que l'action peut émettre (réservation des SEQ)."""
        assert self.link is not None
        async with self._lock:
            self._cancel_idle()
            try:
                for attempt in (1, 2):
                    await self._reserve_seq(needed)
                    try:
                        return await action(self.link)
                    except HomeAssistantError:
                        raise
                    except Exception as err:  # noqa: BLE001 - lien BLE perdu, on reconnecte une fois
                        _LOGGER.debug("Commande mesh en échec (essai %d) : %s", attempt, err)
                        # Cache GATT vidé : l'essai suivant redécouvre les services (handles modifiés).
                        await self.link.close(clear_cache=True)
                        if attempt == 2:
                            raise HomeAssistantError(f"Échec de la commande Nordlux : {err}") from err
            finally:
                self._idle_unsub = async_call_later(self.hass, IDLE_DISCONNECT_S or KEEPALIVE_S, self._on_idle)

    async def async_command(self, steps: list[tuple[int, Callable[[ProxyLink], bytes]]],
                            reply_from: set[int], wait: bool = False) -> dict[int, bytes]:
        """Queue light commands; commands queued within BATCH_WINDOW_S (e.g. every light of a Home
        Assistant group) are written back to back in one run, so the bulbs react at the same time.

        The link is only held while writing (a few ms). The bulbs' replies are checked in the background
        and the commands sent again to bulbs that missed them, without holding up later commands: like the
        Nordlux app, a new command goes out at once instead of waiting ~2 s for six replies.

        `steps`: (destination, builder of the access payload). `reply_from`: unicasts expected to answer.
        `wait=False` returns as soon as the commands are written (empty result). `wait=True` waits for the
        check and returns the Light CTL Status payload each bulb of `reply_from` answered with (bulbs that
        did not answer are missing)."""
        if self.effect_running:
            await self.async_stop_effect()
        fut: asyncio.Future = self.hass.loop.create_future()
        self._command_id += 1
        for dst, _ in steps:
            self._latest[dst] = self._command_id
        self._pending.append((steps, reply_from, fut, self._command_id, wait))
        if self._flush_task is None:
            self._flush_task = self.hass.async_create_background_task(self._flush(), f"{DOMAIN} flush")
        got = await fut
        return {u: v for u, v in (got or {}).items() if u in reply_from}

    async def _flush(self) -> None:
        queued = time.monotonic()
        await asyncio.sleep(BATCH_WINDOW_S)
        batch, self._pending, self._flush_task = self._pending, [], None
        all_replies: set[int] = set().union(*(b[1] for b in batch))
        # Command id of each step, to know later whether a newer command has replaced it.
        cid_of: dict[int, int] = {}
        for st, _, _, cid, _ in batch:
            for dst, _ in st:
                cid_of[dst] = max(cid_of.get(dst, 0), cid)
        result: dict[int, bytes] = {}
        try:
            # Decided once the link is ours (commands queued meanwhile count): only the newest command
            # for each bulb is sent, older ones are already out of date.
            steps = [(dst, build) for st, _, _, cid, _ in batch for dst, build in st if self._latest.get(dst) == cid]
            skipped = sum(len(b[0]) for b in batch) - len(steps)
            _LOGGER.debug("Sending %d command(s) to %s in one batch%s", len(steps),
                          ", ".join(f"0x{d:04X}" for d, _ in steps),
                          f" ({skipped} replaced by newer commands, not sent)" if skipped else "")
            if steps:
                items, written_at, grouped = await self._write_steps(steps, queued)
                # Commands nobody waits for are done once written: the check below runs on its own.
                for _, _, f, _, wait in batch:
                    if not wait and not f.done():
                        f.set_result({})
                reply_from = {dst for dst, _ in steps} & all_replies
                result = await self._check(steps, items, grouped, reply_from, written_at, cid_of)
        except Exception as err:  # noqa: BLE001
            waiting = [f for _, _, f, _, _ in batch if not f.done()]
            for f in waiting:
                f.set_exception(err)
            if not waiting:  # the commands were written; only the check after them failed
                _LOGGER.debug("Checking light commands failed: %s", err)
            return
        for _, _, f, _, _ in batch:
            if not f.done():
                f.set_result(dict(result))

    async def _write_steps(self, steps: list, queued: float | None = None,
                           group: bool = True) -> tuple[list[tuple[int, bytes]], float, bool]:
        """Write `steps` (house group when every bulb gets the same thing) holding the link only for the
        writing itself. Returns the access messages per bulb, the time they were written and whether they
        went to the house group."""
        async def _write(link: ProxyLink):
            was_connected = link.connected
            started = time.monotonic()
            items = [(dst, build(link)) for dst, build in steps]
            grouped = coalesce_to_group(items, self.house_unicasts) if group and USE_HOUSE_GROUP else None
            if grouped:
                _LOGGER.debug("Same command for every bulb: sent once to the house group 0x%04X", HOUSE_GROUP)
                # The bulbs do not answer group messages: their status is asked for in _check.
                grouped = [(d, a) for d, a in grouped if a != OP_CTL_GET]
            written_at = time.monotonic()
            self.last_write = written_at
            await link.write(grouped or items)
            if queued is not None:
                _LOGGER.debug("Batch written %.0f ms after the command (%s, lock wait %.0f ms)",
                              (time.monotonic() - queued) * 1000,
                              "link already open" if was_connected else "had to connect",
                              (started - queued - BATCH_WINDOW_S) * 1000)
            return items, written_at, bool(grouped)
        return await self.run(_write, needed=6 + 2 * len(steps))

    async def _wait_quiet(self) -> None:
        """Wait until no light command has been written for QUIET_BEFORE_ASKING_S, so status questions and
        their answers never stand in the proxy bulb's queue in front of a command."""
        for _ in range(100):  # bounded: a command every second for 100 s still lets a question through
            left = self.last_write + QUIET_BEFORE_ASKING_S - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(left)

    def _answered_since(self, u: int, t: float) -> bool:
        got = self.link.statuses.get(u) if self.link is not None else None
        return got is not None and got[0] >= t

    async def _ask_status(self, unicasts: set[int], still: Callable[[int], bool] | None = None,
                          fresh_after: float | None = None) -> float:
        """Ask each bulb for its state, ASK_SPACING_S apart and only while no light command is being sent;
        the link is held only for each single write. `still(u)` False skips a bulb that no longer needs
        asking (a newer command replaced the one being checked); a bulb that has already answered after
        `fresh_after` is not asked again (the check of a command and the read-back after it asked every
        bulb twice). Returns when the first question went out; callers count answers from
        min(that, fresh_after)."""
        asked: float | None = None
        for u in sorted(unicasts):
            await self._wait_quiet()
            if still is not None and not still(u):
                continue
            if fresh_after is not None and self._answered_since(u, fresh_after):
                continue
            if asked is not None:
                await asyncio.sleep(ASK_SPACING_S)
                await self._wait_quiet()
            async def _ask(link: ProxyLink, u: int = u) -> None:
                await link.write([(u, OP_CTL_GET)])
            await self.run(_ask, needed=3)
            if asked is None:
                asked = time.monotonic()
        return asked if asked is not None else time.monotonic()

    async def _check(self, steps: list, items: list[tuple[int, bytes]], grouped: bool, reply_from: set[int],
                     written_at: float, cid_of: dict[int, int]) -> dict[int, bytes]:
        """Make sure the bulbs carried out the commands just written, without holding the link while their
        replies come in. A bulb whose status does not match is asked again, and only if it still does not
        match (and no newer command has replaced this one) is the command sent to it once more. If nothing
        at all is heard, the link is stale: it is reopened and everything sent again."""
        if not reply_from:
            return {}
        assert self.link is not None
        final: dict[int, bytes] = {}  # what each bulb should end up doing: its last message
        delay = 0.0
        for dst, access in items:
            if access != OP_CTL_GET:
                final[dst] = access
                delay = max(delay, access_delay_s(access))

        def accept(u: int, payload: bytes) -> bool:
            check = expected_lightness(final[u]) if u in final else None
            value = status_lightness(payload)
            return check is None or (value is not None and check(value))

        def current(u: int) -> bool:
            return self._latest.get(u) == cid_of.get(u)

        since = written_at
        if grouped:
            # The bulbs do not answer group messages: ask them, once the mesh is quiet (see _wait_quiet)
            # and delayed messages have been carried out. Bulbs a newer command has reached are left out.
            await asyncio.sleep(delay)
            since = min(written_at + delay, await self._ask_status(reply_from, current, written_at + delay))
            reply_from = {u for u in reply_from if current(u)}
            if not reply_from:
                return {}
        got = await self.link.wait_statuses(reply_from, since, reply_timeout(len(reply_from)) + delay
                                            + ASK_SPACING_S * len(reply_from), accept)
        if not got:
            _LOGGER.debug("Nothing heard from any bulb after a command: reopening the link and sending again")
            await self.run(self._close_link)
            todo = {u for u in reply_from if current(u)}
            again = [(d, b) for d, b in steps if d in todo]
            if not again:
                return {}
            _, written_at, grouped = await self._write_steps(again)
            since = await self._ask_status(todo) if grouped else written_at
            return await self.link.wait_statuses(todo, since, reply_timeout(len(todo)) + delay, accept)
        unresponsive = (self.coordinator.data or {}).get("unresponsive") or set() if self.coordinator else set()
        todo = {u for u in reply_from - unresponsive if current(u) and not (u in got and accept(u, got[u]))}
        if not todo:
            return got
        # A reply may simply be late, or the bulb may still be waiting out a delayed message: ask first.
        asked = await self._ask_status(todo, current)
        more = await self.link.wait_statuses(todo, asked, reply_timeout(len(todo)), accept)
        got.update(more)
        todo = {u for u in todo if current(u) and not (u in more and accept(u, more[u]))}
        if not todo:
            return got
        _LOGGER.debug("No (matching) status from %s: sending their commands again",
                      ", ".join(f"0x{u:04X} ({got[u].hex() if u in got else 'none'})" for u in sorted(todo)))
        again = [(d, b) for d, b in steps if d in todo]
        _, written_at, _ = await self._write_steps(again, group=False)
        more = await self.link.wait_statuses(todo, written_at, reply_timeout(len(todo)) + delay, accept)
        got.update(more)
        if todo - more.keys():
            _LOGGER.debug("Still no status from %s", ", ".join(f"0x{u:04X}" for u in sorted(todo - more.keys())))
        return got

    @staticmethod
    async def _close_link(link: ProxyLink) -> None:
        await link.close(clear_cache=True)

    # ------------------------------------------------------------------ light effects
    @property
    def effect_running(self) -> bool:
        return self._effect_task is not None and not self._effect_task.done()

    @callback
    def add_effect_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._effect_listeners.append(listener)
        return lambda: self._effect_listeners.remove(listener)

    def _effect_changed(self) -> None:
        for listener in list(self._effect_listeners):
            listener()

    async def async_start_effect(self, name: str, lamps: list[int], colour_lamps: set[int]) -> None:
        await self.async_stop_effect(notify=False)
        self.effect = name
        self._effect_task = self.hass.async_create_background_task(
            self._run_effect(name, list(lamps), set(colour_lamps)), f"{DOMAIN} effect {name}")
        self._effect_changed()

    async def async_stop_effect(self, notify: bool = True) -> None:
        task, self._effect_task = self._effect_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait([task])  # does not raise, even when the task ends cancelled
        if self.effect is not None:
            self.effect = None
            if notify:
                self._effect_changed()

    async def _run_effect(self, name: str, lamps: list[int], colour: set[int]) -> None:
        _LOGGER.debug("Effect %s started (%d bulbs, %d with colour)", name, len(lamps), len(colour))
        try:
            await self._effect_frame([(u, lambda link: link.nx_on_access()) for u in lamps], lamps)
            next_at = time.monotonic()
            for frame, interval in effect_frames(name, lamps):
                steps = []
                for u, rgb, pct in frame:
                    if u in colour:
                        steps.append((u, lambda link, rgb=rgb, pct=pct: link.nx_rgb_access(*rgb, pct)))
                    else:
                        steps.append((u, lambda link, pct=pct: link.nx_brightness_access(pct, transition_ms=0)))
                await self._effect_frame(steps, lamps)
                next_at += interval / max(0.1, self.effect_speed)
                delay = next_at - time.monotonic()
                if delay < 0:  # running late (slow link): carry on from now instead of rushing
                    next_at, delay = time.monotonic(), 0
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            _LOGGER.debug("Effect %s stopped", name)
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Effect %s stopped by an error", name)
            self.effect = None
            self._effect_changed()

    async def _effect_frame(self, steps: list[tuple[int, Callable[[ProxyLink], bytes]]], lamps: list[int]) -> None:
        """Write one frame without waiting for replies. Every EFFECT_PROBE_S a status request goes to one
        of the bulbs (in turn); if nothing has been heard for EFFECT_DEAD_S the link is reopened."""
        assert self.link is not None
        async with self._lock:
            self._cancel_idle()
            try:
                if self._closed:
                    return
                await self._reserve_seq(len(steps) + 6)
                link = self.link
                items = [(dst, build(link)) for dst, build in steps]
                # Every bulb of the house gets the same colour: one group message, so they change at once.
                if (len(items) == len(self.house_unicasts) > 1 and {d for d, _ in items} == self.house_unicasts
                        and len({_without_tid(a) for _, a in items}) == 1):
                    items = [(HOUSE_GROUP, items[0][1])]
                now = time.monotonic()
                if now - self._probe_at >= EFFECT_PROBE_S and lamps:
                    self._probe_at = now
                    self._probe_index = (self._probe_index + 1) % len(lamps)
                    items.append((lamps[self._probe_index], OP_CTL_GET))
                await link.send_nowait(items)
                if time.monotonic() - link.last_rx > EFFECT_DEAD_S:
                    _LOGGER.debug("Nothing heard from the bulbs for %.0f s during an effect: reopening the link",
                                  time.monotonic() - link.last_rx)
                    await link.close(clear_cache=True)
            except Exception as err:  # noqa: BLE001 - the next frame reconnects
                _LOGGER.debug("Effect frame failed: %s", err)
                await self.link.close(clear_cache=True)
            finally:
                self._idle_unsub = async_call_later(self.hass, IDLE_DISCONNECT_S or KEEPALIVE_S, self._on_idle)

    async def async_test_group(self) -> dict[str, Any]:
        """Do the bulbs still carry out messages sent to the house group 0xC000? Sets them to 37 % white via
        the group, reads their brightness back one by one, then restores the brightness they had."""
        await self.async_stop_effect()
        unicasts = sorted(self.house_unicasts)

        def lightness(got: dict[int, bytes]) -> dict[int, int | None]:
            return {u: (int.from_bytes(got[u][0:2], "little") if u in got and len(got[u]) >= 4 else None)
                    for u in unicasts}

        async def _test(link: ProxyLink) -> dict[str, Any]:
            before = lightness(await link.send_many([(u, OP_CTL_GET) for u in unicasts], OP_CTL_STATUS, set(unicasts)))
            await link.send_nowait([(HOUSE_GROUP, nx_ctl_access(37, 900, 0, link.next_tid()))])
            await asyncio.sleep(1.5)
            after = lightness(await link.send_many([(u, OP_CTL_GET) for u in unicasts], OP_CTL_STATUS, set(unicasts)))
            restore = [(u, nx_ctl_access(v, 900, transition_byte(400), link.next_tid()) if v
                        else link.nx_off_access()) for u, v in before.items() if v is not None]
            if restore:
                await link.send_many(restore, OP_CTL_STATUS, {u for u, _ in restore})
            answered = [v for v in after.values() if v is not None]
            return {
                "group_works": bool(answered) and all(v == 37 for v in answered),
                "before": {f"0x{u:04X}": v for u, v in before.items()},
                "after_group_command": {f"0x{u:04X}": v for u, v in after.items()},
            }

        return await self.run(_test, needed=10 + 3 * len(unicasts))

    async def _keepalive(self) -> None:
        """Keep the proxy link open (like the Nordlux app) so commands go out without reconnecting:
        reconnects in the background if the bulb dropped the connection, then checks again later."""
        # An open link is not enough: check that the bulbs answer. One answer proves the link works. Two
        # bulbs (in turn) are asked, and the answer is awaited without holding the link, so the probe never
        # delays a light command.
        probe: set[int] = set()
        asked = 0.0
        async with self._lock:
            if self._closed:
                return
            if self.link and self.link.connected and self.house_unicasts:
                ordered = sorted(self.house_unicasts)
                self._probe_index = (self._probe_index + 1) % len(ordered)
                probe = {ordered[self._probe_index], ordered[(self._probe_index + 1) % len(ordered)]}
                try:
                    await self._reserve_seq(2 + len(probe))
                    asked = time.monotonic()
                    await self.link.write([(u, OP_CTL_GET) for u in sorted(probe)])
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Keep-alive probe failed, reopening the proxy link: %s", err)
                    await self.link.close(clear_cache=True)
                    probe = set()
        if probe and self.link and self.link.last_rx < asked:
            got = await self.link.wait_statuses(probe, asked, STALE_AFTER_S, need_all=False)
            if not got and self.link.last_rx < asked:
                _LOGGER.debug("Keep-alive probe: no answer, reopening the proxy link")
                async with self._lock:
                    await self.link.close(clear_cache=True)
        async with self._lock:
            if self._closed:
                return
            if self.link and not self.link.connected:
                try:
                    await self._reserve_seq(4)
                    await self.link.open()
                    _LOGGER.debug("Proxy link reopened by keep-alive")
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Keep-alive reconnect failed: %s", err)
                    await self.link.close(clear_cache=True)
            self._cancel_idle()
            self._idle_unsub = async_call_later(self.hass, KEEPALIVE_S, self._on_idle)

    @callback
    def _cancel_idle(self) -> None:
        if self._idle_unsub:
            self._idle_unsub()
            self._idle_unsub = None

    async def _on_idle(self, _now) -> None:
        self._idle_unsub = None
        if not IDLE_DISCONNECT_S:
            await self._keepalive()
            return
        async with self._lock:
            if self.link:
                # Cache vidé à chaque déconnexion (Home Assistant et cache flash de l'ESP32) : la prochaine
                # connexion redécouvre les services au lieu d'échouer sur « Invalid handle ».
                await self.link.close(clear_cache=True)

    async def async_close(self) -> None:
        await self.async_stop_effect()
        self._closed = True
        self._cancel_idle()
        if self.link:
            await self.link.close(clear_cache=True)
