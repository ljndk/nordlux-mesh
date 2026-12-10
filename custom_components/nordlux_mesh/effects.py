"""Light effects (Party, DJ, Strobe, Chase, Regnbue, Skiftevis, Puls) for « Nordlux alle lamper ».

Each effect is a generator of frames. A frame lists only the bulbs that change: (unicast, rgb, brightness %).
The hub writes a frame without waiting for replies (the bulbs answer one at a time, about 0.33 s apart, which
is far too slow for an animation), so the speed is limited only by how fast the mesh relays the messages.
Colour bulbs get the vendor colour message; bulbs without colour get Light CTL Set (white, brightness only).
"""
from __future__ import annotations

import colorsys
import random
from collections.abc import Iterator

PARTY = "Party"
STROBE = "Strobe"
CHASE = "Chase"
RAINBOW = "Regnbue"
ALTERNATE = "Skiftevis"
PULSE = "Puls"
DJ = "DJ"
EFFECTS = [PARTY, DJ, STROBE, CHASE, RAINBOW, ALTERNATE, PULSE]

# DJ: beats per minute at 100 % speed.
DJ_BPM = 128

# Seconds between frames at 100 % speed (the speed setting divides these).
INTERVAL_S = {STROBE: 0.25, CHASE: 0.35, RAINBOW: 0.3, ALTERNATE: 0.6, PULSE: 0.2}
# Party switches to another effect after this many seconds.
PARTY_SWITCH_S = 15.0
# Lowest brightness used as « dark » in an animation (0 would switch the bulb off, and switching it back
# on would cost an extra message).
DARK_PCT = 1

Change = tuple[int, tuple[int, int, int], int]
Frame = list[Change]


def hue(h: float) -> tuple[int, int, int]:
    r, g, b = colorsys.hsv_to_rgb((h % 360) / 360, 1.0, 1.0)
    return round(r * 255), round(g * 255), round(b * 255)


PALETTE = [hue(h) for h in (0, 30, 55, 120, 165, 195, 225, 270, 300, 330)]


def _colours(rng: random.Random) -> Iterator[tuple[int, int, int]]:
    """Endless random colours, never the same twice in a row."""
    last = None
    while True:
        c = rng.choice([p for p in PALETTE if p != last])
        last = c
        yield c


def strobe(lamps: list[int], rng: random.Random) -> Iterator[Frame]:
    colours = _colours(rng)
    while True:
        c = next(colours)
        for _ in range(4):
            yield [(u, c, 100) for u in lamps]
            yield [(u, c, DARK_PCT) for u in lamps]


def chase(lamps: list[int], rng: random.Random) -> Iterator[Frame]:
    colours = _colours(rng)
    c = next(colours)
    yield [(u, c, DARK_PCT) for u in lamps]
    prev = None
    while True:
        for i, u in enumerate(lamps):
            frame = [(u, c, 100)]
            if prev is not None:
                frame.append((prev, c, DARK_PCT))
            prev = u
            yield frame
        c = next(colours)


def rainbow(lamps: list[int], rng: random.Random) -> Iterator[Frame]:
    base = rng.uniform(0, 360)
    step = 360 / max(1, len(lamps))
    while True:
        yield [(u, hue(base + i * step), 100) for i, u in enumerate(lamps)]
        base += 25


def alternate(lamps: list[int], rng: random.Random) -> Iterator[Frame]:
    colours = _colours(rng)
    while True:
        a, b = next(colours), next(colours)
        for flip in range(4):
            first, second = (a, b) if flip % 2 == 0 else (b, a)
            yield [(u, first if i % 2 == 0 else second, 100) for i, u in enumerate(lamps)]


def pulse(lamps: list[int], rng: random.Random) -> Iterator[Frame]:
    colours = _colours(rng)
    levels = [100, 80, 50, 25, 10, 25, 50, 80]
    while True:
        c = next(colours)
        for pct in levels:
            yield [(u, c, pct) for u in lamps]


def dj(lamps: list[int], rng: random.Random) -> Iterator[tuple[Frame, float]]:
    """A light show in time with a 4/4 beat: random sections of 2 bars (8 beats), each frame paired with how
    many beats to wait after it. Most frames give every bulb the same colour, so the hub sends them once to
    the house group and all bulbs flash at the same instant.

    drop: a new colour on every beat, dark in between. strobe: eighth-note flashes. split: two colours across
    the bulbs, swapped on every beat. chase: one bulb lit per eighth note, back and forth. build: flashes on
    beats, then eighth notes, then sixteenth notes, always followed by a drop."""
    colours = _colours(rng)

    def every(c, pct=100):
        return [(u, c, pct) for u in lamps]

    def drop():
        for _ in range(8):
            c = next(colours)
            yield every(c), 0.5
            yield every(c, DARK_PCT), 0.5

    def strobe_section():
        c = next(colours)
        for beat in range(8):
            if beat == 4:
                c = next(colours)
            for _ in range(2):
                yield every(c), 0.25
                yield every(c, DARK_PCT), 0.25

    def split():
        a, b = next(colours), next(colours)
        for beat in range(8):
            if beat == 4:
                a, b = next(colours), next(colours)
            first, second = (a, b) if beat % 2 == 0 else (b, a)
            yield [(u, first if i % 2 == 0 else second, 100) for i, u in enumerate(lamps)], 1.0

    def chase_section():
        c = next(colours)
        order = lamps + lamps[-2:0:-1] if len(lamps) > 2 else lamps
        yield every(c, DARK_PCT), 0.0
        prev = None
        for step in range(16):
            u = order[step % len(order)]
            if step == 8:
                c = next(colours)
            frame = [(u, c, 100)]
            if prev is not None and prev != u:
                frame.append((prev, c, DARK_PCT))
            prev = u
            yield frame, 0.5

    def build():
        c = next(colours)
        for beats, count in ((1.0, 4), (0.5, 4), (0.25, 8)):
            for _ in range(count):
                yield every(c), beats / 2
                yield every(c, DARK_PCT), beats / 2
            c = next(colours)

    sections = {"drop": drop, "strobe": strobe_section, "split": split, "chase": chase_section, "build": build}
    last = None
    while True:
        name = rng.choice([k for k in sections if k != last])
        last = name
        yield from sections[name]()
        if name == "build":
            yield from drop()


GENERATORS = {STROBE: strobe, CHASE: chase, RAINBOW: rainbow, ALTERNATE: alternate, PULSE: pulse}


def effect_frames(name: str, lamps: list[int], rng: random.Random | None = None,
                  clock=None) -> Iterator[tuple[Frame, float]]:
    """Frames of an effect with the base interval to wait after each one. Party plays the other effects in
    turn (random order, PARTY_SWITCH_S each); `clock` (a function returning seconds) is only used by Party."""
    rng = rng or random.Random()
    if name == DJ:
        beat_s = 60 / DJ_BPM
        for frame, beats in dj(lamps, rng):
            yield frame, beats * beat_s
    if name != PARTY:
        gen = GENERATORS[name](lamps, rng)
        while True:
            yield next(gen), INTERVAL_S[name]
    import time
    clock = clock or time.monotonic
    last = None
    while True:
        name = rng.choice([n for n in GENERATORS if n != last])
        last = name
        gen = GENERATORS[name](lamps, rng)
        until = clock() + PARTY_SWITCH_S
        while clock() < until:
            yield next(gen), INTERVAL_S[name]
