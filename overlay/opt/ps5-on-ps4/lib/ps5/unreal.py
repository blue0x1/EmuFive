# Copyright (C) 2026 Chokri Hammedi (blue0x1) <https://github.com/blue0x1>
"""Picture sharpness for Unreal Engine games: how large the game draws its 3D picture.

An Unreal game keeps its graphics settings (r.ScreenPercentage and others) as objects in its
memory, and PS5 games have no menu for them. ps5-launch writes them into the running game
(/proc/PID/mem of KytyPS5, the same user), from the start and again when the choice changes in the
game's menu. The objects are at fixed places in one version of a game, so only the games in GAMES
have the choice. Nothing is written where the memory does not look like such an object.

An object is {vtable, target, ref}; ref (target + 0x50) has the value twice, for the game thread
and for the render thread."""

import struct
import threading
import time

BASE = 0x900000000      # Where KytyPS5 loads a game's eboot.bin.
SHARPNESS = "sharpness"  # The value is the chosen one.
# Per game (title ID, version): (place in eboot.bin, type, value, lowest and highest sensible value).
GAMES = {
    ("PPSA30568", "01.016.000"): {      # Invincible VS
        "r.ScreenPercentage": (0x8c36c28, "f", SHARPNESS, 0, 200),
        "r.DynamicRes.MinScreenPercentage": (0x8c28180, "f", SHARPNESS, 1, 200),
        "r.DynamicRes.MaxScreenPercentage": (0x8c28198, "f", SHARPNESS, 1, 200),
        "sg.ResolutionQuality": (0x8c4de10, "f", SHARPNESS, 0, 200),
        "r.DynamicRes.OperationMode": (0x8c572e0, "i", 0, 0, 2),        # The size stays as chosen.
        "r.SecondaryScreenPercentage.GameViewport": (0x8c2c468, "f", 50.0, 1, 100),    # 1920x1080.
        "r.AntiAliasingMethod": (0x8c4eac0, "i", 2, 0, 4),              # TAA; TSR is slower.
        "r.Streaming.PoolSize": (0x8c56010, "i", 200, -1, 8000),        # MB of textures.
    },
}
# 0: the game's own settings (nothing is written).
CHOICES = [(0, "The game's own"), (60, "60%  ·  Fastest"), (80, "80%  ·  Sharper"), (100, "100%  ·  Sharpest")]
VALUES = [value for value, _ in CHOICES]


def supported(title_id, version):
    return (title_id, version) in GAMES


def apply(mem, table, sharpness):
    """Writes the settings that differ. Returns (settings that are right now, [(name, old, new)])."""
    right, changed = 0, []
    for name, (place, kind, value, low, high) in table.items():
        want = float(sharpness) if value == SHARPNESS else value
        try:
            mem.seek(BASE + place)
            data = mem.read(24)
            if len(data) < 24:
                continue
            _, target, ref = struct.unpack("<3Q", data)
            if not target or ref != target + 0x50:
                continue        # Not there yet: the game is still starting.
            mem.seek(ref)
            old = struct.unpack("<2" + kind, mem.read(8))
            if old != (want, want):
                if not all(low <= v <= high for v in old):
                    continue
                mem.seek(ref)
                mem.write(struct.pack("<2" + kind, want, want))
                changed.append((name, old[0], want))
            right += 1
        except (OSError, ValueError, OverflowError, struct.error):
            pass
    return right, changed


def keep(pid, title_id, version, choice, stop):
    """Keeps the settings of the running game `pid` as choice() says, until the event `stop`.
    Ten times a second until all are set (a large picture must not be made first: KytyPS5 keeps
    its memory), then once a second."""
    table = GAMES[title_id, version]
    started, right, logged = time.monotonic(), 0, set()
    while not stop.is_set():
        sharpness = choice()
        if sharpness:
            try:
                with open(f"/proc/{pid}/mem", "r+b", buffering=0) as mem:
                    right, changed = apply(mem, table, sharpness)
            except OSError:
                right, changed = 0, []
            for change in changed:
                if change not in logged:        # A game that sets it back would fill the log.
                    logged.add(change)
                    print("ps5-launch: %s: %g -> %g" % change, flush=True)
        busy = sharpness and right < len(table) and time.monotonic() - started < 300
        stop.wait(0.1 if busy else 1.0)


def start(pid, title_id, version, choice):
    """keep() in the background; returns the event that ends it, or None for other games."""
    if not supported(title_id, version):
        return None
    stop = threading.Event()
    threading.Thread(target=keep, args=(pid, title_id, version, choice, stop), daemon=True).start()
    return stop
