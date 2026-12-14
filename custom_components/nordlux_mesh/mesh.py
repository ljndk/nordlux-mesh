"""Cœur Bluetooth Mesh pour les ampoules Nordlux Smart (PHY6222), sans dépendance à Home Assistant.

Repris de tools/mesh_onoff.py (validé sur une Candle DIM le 21/11/2026) :
  - dérivation de clés k1..k4, chiffrement AES-CCM réseau / application, obfuscation ;
  - Proxy PDU (0x2ADD écriture, 0x2ADE notification), filtre en liste d'autorisation ;
  - commandes Nordlux : Light CTL Set détourné (ON = temp 10000, OFF = 15000,
    luminosité = lightness en % et température = 800 + teinte en %).
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.hazmat.primitives.cmac import CMAC

_LOGGER = logging.getLogger(__name__)

PROXY_SERVICE = "00001828-0000-1000-8000-00805f9b34fb"
PROXY_IN = "00002add-0000-1000-8000-00805f9b34fb"
PROXY_OUT = "00002ade-0000-1000-8000-00805f9b34fb"

OP_CTL_GET = b"\x82\x5d"
OP_CTL_SET = b"\x82\x5e"
OP_CTL_STATUS = b"\x82\x60"
OP_HSL_GET = b"\x82\x6d"
OP_HSL_STATUS = b"\x82\x78"

NX_TEMP_ON = 10000
NX_TEMP_OFF = 15000
# Opcode vendeur 0xE1, société 0x1111 (modèle 0x3333), données 0A 00 = réinitialisation
NX_RESET_ACCESS = bytes([0xE1, 0x11, 0x11, 0x0A, 0x00])
# Colour, captured from the Nordlux app on 02/12/2026 (DON Downlight Colour): vendor opcode 0xD2, company
# 0x1111, then R G B, 00 00, 02 01, and a last byte that is 0x64 (100) in every capture, assumed brightness %.
NX_COLOUR_OP = bytes([0xD2, 0x11, 0x11])
# If not a single bulb has answered after this many seconds, the proxy link is considered dead.
# Bulbs normally answer within about 0.5 s.
STALE_AFTER_S = 1.2
# Bulbs answer one after another, about this many seconds apart.
REPLY_SPACING_S = 0.4


class NoReplyError(Exception):
    """No bulb answered at all: the proxy link looks open but no longer relays messages."""


# ------------------------------------------------------------------ crypto
def _cmac(key: bytes, msg: bytes) -> bytes:
    c = CMAC(algorithms.AES(key))
    c.update(msg)
    return c.finalize()


def aes_ecb(key: bytes, block: bytes) -> bytes:
    e = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return e.update(block) + e.finalize()


def s1(m: bytes) -> bytes:
    return _cmac(bytes(16), m)


def k1(n: bytes, salt: bytes, p: bytes) -> bytes:
    return _cmac(_cmac(salt, n), p)


def k2(n: bytes, p: bytes = b"\x00") -> tuple[int, bytes, bytes]:
    t = _cmac(s1(b"smk2"), n)
    t1 = _cmac(t, p + b"\x01")
    t2 = _cmac(t, t1 + p + b"\x02")
    t3 = _cmac(t, t2 + p + b"\x03")
    return t1[15] & 0x7F, t2, t3


def k3(n: bytes) -> bytes:
    return k1(n, s1(b"smk3"), b"id64\x01")[-8:]


def k4(n: bytes) -> int:
    return _cmac(_cmac(s1(b"smk4"), n), b"id6\x01")[-1] & 0x3F


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def selftest() -> bool:
    """Vecteurs de la spécification Mesh Profile (§8.1)."""
    n = bytes.fromhex("f7a2a44f8e8a8029064f173ddc1e2b00")
    nid, ek, pk = k2(n)
    return (nid == 0x7F and ek.hex() == "9f589181a0f50de73c8070c7a6d27f46"
            and pk.hex() == "4c715bd4a64b938f99b453351653124f"
            and k3(n).hex() == "ff046958233db014"
            and k4(bytes.fromhex("3216d1509884b533248541792b877f98")) == 0x38)


def transition_byte(ms: int) -> int:
    """Encodage Generic Default Transition Time (pas de 100 ms, 1 s, 10 s ou 10 min)."""
    for res, step in ((0, 100), (1, 1000), (2, 10000), (3, 600000)):
        n = round(ms / step)
        if n <= 0x3E:
            return (res << 6) | n
    return 0xFE


# ------------------------------------------------------------------ réseau
class MeshNetwork:
    """Construction / décodage des PDU pour un couple NetKey/AppKey."""

    def __init__(self, netkey: bytes, appkey: bytes, iv_index: int, src: int,
                 seq_alloc: Callable[[], int]) -> None:
        self.nid, self.ek, self.pk = k2(netkey)
        self.network_id = k3(netkey)
        self.appkey = appkey
        self.aid = k4(appkey)
        self.iv = iv_index
        self.src = src
        self._seq_alloc = seq_alloc

    def _net(self, ctl: int, ttl: int, dst: int, transport: bytes, seq: int, proxy: bool = False) -> bytes:
        ctl_ttl = (ctl << 7) | ttl
        iv4, seq3, src2 = self.iv.to_bytes(4, "big"), seq.to_bytes(3, "big"), self.src.to_bytes(2, "big")
        nonce = bytes([0x03 if proxy else 0x00, 0x00 if proxy else ctl_ttl]) + seq3 + src2 + b"\x00\x00" + iv4
        enc = AESCCM(self.ek, tag_length=8 if ctl else 4).encrypt(nonce, dst.to_bytes(2, "big") + transport, None)
        pecb = aes_ecb(self.pk, b"\x00" * 5 + iv4 + enc[:7])
        return bytes([((self.iv & 1) << 7) | self.nid]) + _xor(bytes([ctl_ttl]) + seq3 + src2, pecb[:6]) + enc

    def access_pdu(self, dst: int, access: bytes, ttl: int = 5) -> bytes:
        seq = self._seq_alloc()
        nonce = (b"\x01\x00" + seq.to_bytes(3, "big") + self.src.to_bytes(2, "big")
                 + dst.to_bytes(2, "big") + self.iv.to_bytes(4, "big"))
        upper = AESCCM(self.appkey, tag_length=4).encrypt(nonce, access, None)
        if len(upper) > 15:
            raise ValueError("message trop long pour un PDU non segmenté")
        return b"\x00" + self._net(0, ttl, dst, bytes([0x40 | self.aid]) + upper, seq)

    def proxy_cfg_pdu(self, payload: bytes) -> bytes:
        return b"\x02" + self._net(1, 0, 0x0000, payload, self._seq_alloc(), proxy=True)

    def decode(self, pdu: bytes) -> tuple[str, int | None, int | None, bytes] | None:
        """Renvoie (type, src, dst, données) : type parmi beacon, proxycfg, control, access, …"""
        if not pdu:
            return None
        kind, body = pdu[0] & 0x3F, pdu[1:]
        if kind == 0x01:
            return ("beacon", None, None, body)
        if kind not in (0x00, 0x02) or len(body) < 14 or (body[0] & 0x7F) != self.nid:
            return None
        iv = self.iv if (body[0] >> 7) == (self.iv & 1) else self.iv - 1
        iv4 = iv.to_bytes(4, "big")
        hdr = _xor(body[1:7], aes_ecb(self.pk, b"\x00" * 5 + iv4 + body[7:14])[:6])
        ctl, seq3, src = hdr[0] >> 7, hdr[1:4], int.from_bytes(hdr[4:6], "big")
        proxy = kind == 0x02
        nonce = bytes([0x03 if proxy else 0x00, 0x00 if proxy else hdr[0]]) + seq3 + hdr[4:6] + b"\x00\x00" + iv4
        try:
            plain = AESCCM(self.ek, tag_length=8 if ctl else 4).decrypt(nonce, body[7:], None)
        except Exception:  # noqa: BLE001 - autre réseau / PDU corrompu
            return None
        dst, tr = int.from_bytes(plain[:2], "big"), plain[2:]
        if proxy:
            return ("proxycfg", src, dst, tr)
        if ctl:
            return ("control", src, dst, tr)
        if tr[0] & 0x80:
            return ("segmented", src, dst, tr)
        if not (tr[0] & 0x40) or (tr[0] & 0x3F) != self.aid:
            return ("other-key", src, dst, tr)
        anonce = b"\x01\x00" + seq3 + hdr[4:6] + plain[:2] + iv4
        try:
            return ("access", src, dst, AESCCM(self.appkey, tag_length=4).decrypt(anonce, tr[1:], None))
        except Exception:  # noqa: BLE001
            return None


def nx_ctl_access(lightness_pct: int, temperature: int, transition: int, tid: int, delay_steps: int = 1) -> bytes:
    """Light CTL Set au format de l'app Nordlux (lightness = %, temp = code ou 800 + teinte %)."""
    return (OP_CTL_SET + lightness_pct.to_bytes(2, "little") + temperature.to_bytes(2, "little")
            + (0).to_bytes(2, "little") + bytes([tid & 0xFF, transition, delay_steps]))


# ------------------------------------------------------------------ lien proxy
GROUP_MIN = 0xC000
# Copies of each group message, and the time between them (see ProxyLink.write).
GROUP_REPEATS = 3
GROUP_REPEAT_GAP_S = 0.03
# The proxy bulb carries out a group message the moment it gets it over Bluetooth; the other bulbs only once
# it has broadcast it, about 0.2 s later (14/12/2026: lamp 5 always first). So the proxy bulb first gets a
# copy of each group CTL Set with this much more delay, with TTL 0 so it is not passed on; the copy sent to
# all right after has the same TID, so the proxy bulb ignores it and changes together with the others.
PROXY_SYNC_DELAY_MS = 200


class ProxyLink:
    """Connexion GATT à un proxy mesh. `connect` est fourni par l'appelant (bleak ou HA)."""

    def __init__(self, network: MeshNetwork, connect: Callable[[], Awaitable[object]],
                 extra_filter: list[int] | None = None) -> None:
        self.net = network
        self._connect = connect
        self._client = None
        self._queue: asyncio.Queue = asyncio.Queue()  # decoded PDUs (see _on_notify)
        self._extra_filter = extra_filter or []
        # Newest Light CTL Status of each bulb: unicast -> (time.monotonic() received, payload after the
        # opcode). Recorded as the notifications arrive, so replies are never lost between two commands
        # and nobody has to hold the link while waiting for them (wait_statuses).
        self.statuses: dict[int, tuple[float, bytes]] = {}
        self._status_waiters: set[asyncio.Future] = set()
        self._tid = int(time.time()) & 0xFF
        self._beacon_seen = False  # first connection: wait longer for the network beacon (IV index)
        self.last_rx = 0.0  # time.monotonic() of the last notification from the proxy

    @property
    def connected(self) -> bool:
        return self._client is not None and getattr(self._client, "is_connected", False)

    def next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFF
        return self._tid

    async def open(self) -> None:
        if self.connected:
            return
        self._queue = asyncio.Queue()
        client = await self._connect()
        try:
            await client.start_notify(PROXY_OUT, self._on_notify)
            self._client = client
            self.last_rx = time.monotonic()
            # balise réseau éventuelle -> IV index (only worth waiting for on the first connection)
            await self._drain(0.2 if self._beacon_seen else 1.0)
            self._beacon_seen = True
            # Filtre : liste d'autorisation contenant notre adresse (+ adresses demandées)
            await self._write(self.net.proxy_cfg_pdu(b"\x00\x00"))
            addrs = [self.net.src] + self._extra_filter
            await self._write(self.net.proxy_cfg_pdu(b"\x01" + b"".join(a.to_bytes(2, "big") for a in addrs)))
            await self._drain(0.1)
        except Exception:
            # Échec dès l'ouverture : souvent un cache GATT périmé (l'ampoule peut réorganiser ses
            # handles, par ex. Mesh Proxy passé de 0x42 à 0xF1) -> on oublie le cache.
            self._client = None
            await self._release(client, clear_cache=True)
            raise

    async def close(self, clear_cache: bool = False) -> None:
        """Ferme la connexion ; `clear_cache` force une nouvelle découverte des services la prochaine fois."""
        client, self._client = self._client, None
        if client is not None:
            await self._release(client, clear_cache)

    @staticmethod
    async def _release(client, clear_cache: bool) -> None:
        if clear_cache and hasattr(client, "clear_cache"):
            try:
                await client.clear_cache()
            except Exception:  # noqa: BLE001
                pass
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    async def _write(self, pdu: bytes) -> None:
        await self._client.write_gatt_char(PROXY_IN, pdu, response=False)

    def _handle(self, raw: bytes):
        r = self.net.decode(raw)
        if r and r[0] == "beacon":
            b = r[3]
            if len(b) >= 14 and b[0] == 0x01 and b[2:10] == self.net.network_id:
                iv = int.from_bytes(b[10:14], "big")
                if iv != self.net.iv:
                    _LOGGER.info("IV index mis à jour par la balise réseau : %s -> %s", self.net.iv, iv)
                    self.net.iv = iv
        return r

    def _on_notify(self, _handle, data) -> None:
        self.last_rx = time.monotonic()
        try:
            r = self._handle(bytes(data))
        except Exception:  # noqa: BLE001 - a PDU we cannot read
            return
        if r is None:
            return
        if r[0] == "access":
            _LOGGER.debug("RX src 0x%04X dst 0x%04X %s", r[1], r[2], r[3].hex())
        if r[0] == "access" and r[3][: len(OP_CTL_STATUS)] == OP_CTL_STATUS:
            self.statuses[r[1]] = (self.last_rx, r[3][len(OP_CTL_STATUS):])
            for fut in self._status_waiters:
                if not fut.done():
                    fut.set_result(None)
        self._queue.put_nowait(r)

    async def write(self, items: list[tuple[int, bytes]]) -> None:
        """Write access messages back to back and return at once. The replies are recorded in `statuses`
        as they arrive: wait_statuses() waits for them without keeping the link busy for other commands."""
        await self.open()
        for dst, access in items:
            _LOGGER.debug("TX dst 0x%04X access %s", dst, access.hex())
            if dst >= GROUP_MIN and PROXY_SYNC_DELAY_MS and access[:2] == OP_CTL_SET and len(access) == 11:
                steps = min(255, access[10] + round(PROXY_SYNC_DELAY_MS / 5))
                await self._write(self.net.access_pdu(dst, access[:10] + bytes([steps]), ttl=0))
            await self._write(self.net.access_pdu(dst, access))
            if dst >= GROUP_MIN:
                # A group message reaches the bulbs only through the proxy bulb's broadcast and the relays.
                # A bulb that misses it waits for a relay and lags 0.3-0.4 s behind the others. The same
                # message (same TID, so a bulb acts on it once) is sent again under a new sequence number,
                # which the proxy broadcasts again: every bulb gets more chances to hear it at once.
                for _ in range(GROUP_REPEATS - 1):
                    await asyncio.sleep(GROUP_REPEAT_GAP_S)
                    await self._write(self.net.access_pdu(dst, access))

    async def wait_statuses(self, unicasts: set[int], since: float, timeout: float,
                            accept: Callable[[int, bytes], bool] | None = None,
                            need_all: bool = True) -> dict[int, bytes]:
        """Wait until each bulb of `unicasts` has sent a CTL status after `since` (time.monotonic()) that
        `accept(unicast, payload)` agrees with, or `timeout` s have passed. `need_all=False` returns as soon
        as one bulb has answered. Returns the newest status of every bulb of `unicasts` heard since `since`.
        Does not need the link: other commands can be sent meanwhile."""
        end = time.monotonic() + timeout
        while True:
            fut = asyncio.get_running_loop().create_future()
            self._status_waiters.add(fut)
            try:
                got = {u: p for u, (t, p) in self.statuses.items() if u in unicasts and t >= since}
                if need_all:
                    done = all(u in got and (accept is None or accept(u, got[u])) for u in unicasts)
                else:
                    done = bool(got)
                left = end - time.monotonic()
                if done or left <= 0:
                    return got
                try:
                    await asyncio.wait_for(fut, left)
                except asyncio.TimeoutError:
                    pass
            finally:
                self._status_waiters.discard(fut)

    async def send_nowait(self, items: list[tuple[int, bytes]]) -> None:
        """Write access messages back to back without waiting for any reply (light effects). Leftover
        replies are dropped so they don't pile up; `last_rx` tells whether the proxy still answers."""
        await self.open()
        self._discard_pending()
        for dst, access in items:
            await self._write(self.net.access_pdu(dst, access))

    def _discard_pending(self) -> None:
        """Drop replies left over from earlier messages (late answers, the rest of a keep-alive probe) so
        they are not taken as answers to the next one. Beacons are still processed."""
        while not self._queue.empty():
            self._queue.get_nowait()

    async def _drain(self, timeout: float) -> None:
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            try:
                await asyncio.wait_for(self._queue.get(), left)
            except asyncio.TimeoutError:
                return

    async def send_many(self, items: list[tuple[int, bytes]], expect: bytes, reply_from: set[int],
                        timeout: float | None = None, on_written: Callable[[], None] | None = None,
                        need_all: bool = True) -> dict[int, bytes]:
        """Write several access messages back to back, then wait for `expect` replies from `reply_from`.

        Waiting for the replies matters: the bulbs ignore commands when the link is not kept busy
        waiting for their status (observed 02/12/2026), but writing everything first lets all bulbs
        react at the same time instead of one after another.

        The replies come one at a time, about 0.33 s apart (log of 05/12/2026), so the default timeout
        grows with the number of bulbs expected to answer.

        Raises NoReplyError if nothing at all is heard from any bulb within STALE_AFTER_S: the GATT
        connection can look open while the proxy no longer relays anything, so the caller reconnects and
        sends again. Any message from a bulb, even a late answer to an earlier command, proves the link
        works. `need_all=False` returns as soon as one bulb has answered (keep-alive probe)."""
        if timeout is None:
            timeout = max(1.5, 0.6 + REPLY_SPACING_S * len(reply_from))
        await self.open()
        self._discard_pending()
        for dst, access in items:
            _LOGGER.debug("TX dst 0x%04X access %s", dst, access.hex())
            await self._write(self.net.access_pdu(dst, access))
        if on_written:
            on_written()
        got: dict[int, bytes] = {}
        heard = False
        start = time.monotonic()
        end = start + timeout
        while (reply_from - got.keys() if need_all else not got) and (left := end - time.monotonic()) > 0:
            if not heard and reply_from:
                left = min(left, start + STALE_AFTER_S - time.monotonic())
                if left <= 0:
                    break
            try:
                r = await asyncio.wait_for(self._queue.get(), left)
            except asyncio.TimeoutError:
                if heard or not reply_from:
                    break
                continue  # the loop condition ends the wait at STALE_AFTER_S
            if r and r[0] == "access":
                heard = True
                if r[1] in reply_from and r[3][: len(expect)] == expect:
                    got[r[1]] = r[3][len(expect):]
        missing = reply_from - got.keys()
        if reply_from and not heard:
            raise NoReplyError(f"nothing heard from any bulb within {STALE_AFTER_S} s, proxy link probably stale")
        if missing and need_all:
            _LOGGER.debug("No status from %s", ", ".join(f"0x{u:04X}" for u in sorted(missing)))
        return got

    async def send(self, dst: int, access: bytes, expect: bytes | None = None, timeout: float = 3.0) -> bytes | None:
        """Envoie un message d'accès ; si `expect` (opcode de statut) est donné, attend la réponse."""
        await self.open()
        self._discard_pending()
        _LOGGER.debug("TX dst 0x%04X access %s", dst, access.hex())
        await self._write(self.net.access_pdu(dst, access))
        if expect is None:
            return None
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            try:
                r = await asyncio.wait_for(self._queue.get(), left)
            except asyncio.TimeoutError:
                break
            if r and r[0] == "access" and r[1] == dst and r[3][: len(expect)] == expect:
                return r[3][len(expect):]
        return None

    # Commandes Nordlux -------------------------------------------------
    def nx_on_access(self) -> bytes:
        return nx_ctl_access(0, NX_TEMP_ON, 0x00, self.next_tid())

    def nx_off_access(self) -> bytes:
        return nx_ctl_access(0, NX_TEMP_OFF, 0x00, self.next_tid())

    def nx_brightness_access(self, pct: int, cct_pct: int = 100, transition_ms: int = 400,
                             delay_ms: int = 0) -> bytes:
        """`delay_ms`: the bulb waits this long before carrying the message out (5 ms steps, at most 1275 ms)."""
        pct = max(0, min(100, int(pct)))
        temp = 800 + max(0, min(100, int(cct_pct)))
        return nx_ctl_access(pct, temp, transition_byte(transition_ms), self.next_tid(),
                             delay_steps=max(1, min(255, round(delay_ms / 5))))

    def nx_rgb_access(self, r: int, g: int, b: int, pct: int = 100) -> bytes:
        pct = max(1, min(100, int(pct)))
        return NX_COLOUR_OP + bytes([r & 0xFF, g & 0xFF, b & 0xFF, 0x00, 0x00, 0x02, 0x01, pct])

    async def nx_on(self, dst: int) -> bytes | None:
        return await self.send(dst, self.nx_on_access(), OP_CTL_STATUS)

    async def nx_off(self, dst: int) -> bytes | None:
        return await self.send(dst, self.nx_off_access(), OP_CTL_STATUS)

    async def nx_brightness(self, dst: int, pct: int, cct_pct: int = 100, transition_ms: int = 400) -> bytes | None:
        return await self.send(dst, self.nx_brightness_access(pct, cct_pct, transition_ms), OP_CTL_STATUS)

    # Diagnostics (reverse engineering of the colour command) ------------
    async def hsl_get(self, dst: int) -> bytes | None:
        """Standard Light HSL Get: a reply means the bulb has a standard HSL server."""
        return await self.send(dst, OP_HSL_GET, OP_HSL_STATUS)

    async def sniff(self, duration: float) -> list[dict]:
        """Listen to all mesh traffic relayed by the proxy for `duration` seconds.

        The proxy filter is switched to an empty reject list, so every network PDU the proxy hears is
        forwarded to us. Messages encrypted with our keys are decoded (src, dst, opcode, parameters).
        The link is closed afterwards so the next command restores the normal accept list."""
        await self.open()
        await self._write(self.net.proxy_cfg_pdu(b"\x00\x01"))  # Set Filter Type: reject list (empty)
        seen: list[dict] = []
        end = time.monotonic() + duration
        while (left := end - time.monotonic()) > 0:
            try:
                r = await asyncio.wait_for(self._queue.get(), left)
            except asyncio.TimeoutError:
                break
            if not r or r[0] not in ("access", "segmented", "other-key"):
                continue
            kind, src, dst, data = r
            entry = {"t": round(duration - left, 2), "kind": kind, "src": f"0x{src:04X}", "dst": f"0x{dst:04X}"}
            if kind == "access":
                op_len = 1 if data[0] < 0x80 else (2 if data[0] < 0xC0 else 3)
                entry["opcode"] = data[:op_len].hex()
                entry["params"] = data[op_len:].hex()
            else:
                entry["raw"] = data.hex()
            seen.append(entry)
        await self.close(clear_cache=True)
        return seen

    async def nx_reset(self, dst: int, repeat: int = 2) -> None:
        """Réinitialisation à distance (suppression dans l'app, firmware ≥ 18) : message vendeur sans réponse.
        Testé le 26/11/2026 : l'ampoule clignote et revient en « clés non configurées »."""
        for _ in range(repeat):
            await self.send(dst, NX_RESET_ACCESS)
            await asyncio.sleep(0.3)

    async def ctl_get(self, dst: int) -> bytes | None:
        """Lecture (sans effet sur la lumière) : utile pour vérifier la liaison."""
        return await self.send(dst, OP_CTL_GET, OP_CTL_STATUS)

    async def nx_read_lightness(self, dst: int) -> int | None:
        """Luminosité réelle en % (0 = éteinte), d'après la « present lightness » de Light CTL Status.

        Vérifié le 26/11/2026 sur une Candle DIM : 0 éteinte, valeur envoyée une fois allumée, conservée après
        une coupure de courant. Generic OnOff et Light Lightness, eux, ne reflètent pas la lumière."""
        r = await self.ctl_get(dst)
        if r is None or len(r) < 4:
            return None
        return int.from_bytes(r[0:2], "little")
