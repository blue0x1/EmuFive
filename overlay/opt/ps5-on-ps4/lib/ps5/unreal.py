# Copyright (C) 2026 Chokri Hammedi (blue0x1) <https://github.com/blue0x1>
"""Picture sharpness for Unreal Engine games: how large the game draws its 3D picture.

An Unreal game keeps its graphics settings (r.ScreenPercentage and others) as objects in its
memory, and PS5 games have no menu for them. ps5-launch writes them into the running game
(/proc/PID/mem of KytyPS5, the same user), from the start and again when the choice changes in the
game's menu. The objects are at fixed places in one version of a game: find() reads them from the
code in eboot.bin that makes them, and GAMES has more settings for games that were measured.
Nothing is written where the memory does not look like such an object.

An object is {vtable, target, ref}; ref (target + 0x50) has the value twice, for the game thread
and for the render thread."""

import hashlib
import json
import mmap
import os
import re
import struct
import threading
import time

from . import zar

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
# What find() looks for in any other Unreal game. Only the size of the picture: the game's own
# anti-aliasing, textures and output size stay.
FOUND = {
    "r.ScreenPercentage": ("f", SHARPNESS, 0, 400),
    "r.DynamicRes.MinScreenPercentage": ("f", SHARPNESS, 1, 400),
    "r.DynamicRes.MaxScreenPercentage": ("f", SHARPNESS, 1, 400),
    "sg.ResolutionQuality": ("f", SHARPNESS, 0, 400),
    "r.DynamicRes.OperationMode": ("i", 0, 0, 2),
}
CACHE = os.path.expanduser("~/.cache/ps5-on-ps4/unreal")
CACHE_VERSION = 2       # A new number when find() changes.
# 0: the game's own settings (nothing is written). A game in GAMES draws for 1080p; the others may
# draw for 4K, so they have smaller sizes too.
CHOICES = [(0, "The game's own"), (60, "60%  ·  Fastest"), (80, "80%  ·  Sharper"), (100, "100%  ·  Sharpest")]
FOUND_CHOICES = [(0, "The game's own"), (40, "40%  ·  Fastest"), (50, "50%"), (60, "60%"), (80, "80%  ·  Sharper"),
                 (100, "100%  ·  Sharpest")]
VALUES = sorted({value for value, _ in CHOICES + FOUND_CHOICES})


def choices(title_id, version):
    return CHOICES if (title_id, version) in GAMES else FOUND_CHOICES


def _segments(data):
    """[(place in the file, address, size, size in memory, flags)] of an ELF or decrypted SELF."""
    elf = data.find(b"\x7fELF", 0, 0x10000)
    if elf < 0:
        return []
    table, = struct.unpack_from("<Q", data, elf + 32)
    count, = struct.unpack_from("<H", data, elf + 56)
    headers = [struct.unpack_from("<IIQQQQQQ", data, elf + table + i * 56) for i in range(count)]
    if elf == 0:
        return [(h[2], h[3], h[5], h[6], h[1]) for h in headers if h[0] in (1, 0x61000010)]
    found = []
    entries, = struct.unpack_from("<H", data, 24)
    for i in range(entries):
        flags, place, size, _ = struct.unpack_from("<4Q", data, 32 + i * 32)
        number = (flags >> 20) & 0xfff
        if flags & 0x800 and number < count:
            h = headers[number]
            found.append((place, h[3], min(size, h[5]), h[6], h[1]))
    return found


_NAME = re.compile(rb"\x48\x8d\x35")                                        # lea rsi, name
_CALL = re.compile(rb"\xff(?:\x50[\x00-\x7f]|\x90)")                         # call [rax + n]
_DIRECT_CALL = re.compile(rb"\xe8[\s\S]{3}[\x00\xff]")                      # call maker
_OBJECT = re.compile(rb"(?:\x48\x8d[\x1d\x3d]|\x4c\x8d[\x25\x2d\x35\x3d])")  # lea reg, object
_FLOAT = re.compile(rb"\xc5[\xf8\xfa](?:\x10|\x28|\x57)")                   # xmm0 = the first value


def find(data):
    """{setting: place} for the settings of FOUND in an Unreal game's eboot.bin ({} for others).

    A setting is made by "lea rsi, name; ...; call [rax + n]; lea rbx, object": the console
    manager registers it, and the object keeps the result."""
    segments = _segments(data)
    names = {}
    for name in FOUND:
        text, at = b"\0\0" + name.encode("utf-16le") + b"\0\0", -1
        while (at := data.find(text, at + 1)) >= 0:
            for place, address, size, _, _ in segments:
                if place <= at < place + size:
                    names[address + at + 2 - place] = name
        if name == "r.ScreenPercentage" and not names:
            return {}
    found, direct = {}, {}
    for place, address, size, _, flags in segments:
        if not flags & 1:
            continue
        for match in _NAME.finditer(data, place, place + size):
            at = match.start()
            name = names.get(address + at - place + 7 + int.from_bytes(data[at + 3:at + 7], "little", signed=True))
            if name is None:
                continue
            code = data[at + 7:at + 80]
            target = _made_directly(data, at, code, address - place)
            if target is not None:
                if any(start <= target <= start + memory - 24 for _, start, _, memory, bits in segments if bits & 2):
                    direct.setdefault(name, set()).add(target)
            call = _CALL.search(code)
            if not call or call.group() == b"\xff\x90":
                continue        # Looks the setting up, does not make it.
            load = _OBJECT.match(code, call.end())
            if not load or load.end() + 4 > len(code):
                continue
            if bool(_FLOAT.search(data[at - 16:at] + code[:call.start()])) != (FOUND[name][0] == "f"):
                continue
            target = (address + at - place + 7 + load.end() + 4
                      + int.from_bytes(code[load.end():load.end() + 4], "little", signed=True))
            if any(start <= target <= start + memory - 24 for _, start, _, memory, bits in segments if bits & 2):
                found.setdefault(name, set()).add(target)
    return {name: places.pop() for name, places in (found or direct).items() if len(places) == 1}


def _made_directly(data, at, code, shift):
    """The object of "lea rdi, object" next to "lea rsi, name" at `at`, when a call of a function
    in eboot.bin itself follows: how Unreal Engine 4 can make a setting (the maker not inlined)."""
    call = _DIRECT_CALL.search(code)
    if not call:
        return None
    before = data[max(0, at - 32):at]
    place = before.rfind(b"\x48\x8d\x3d")
    if 0 <= place <= len(before) - 7:
        end, value = at - len(before) + place + 7, before[place + 3:place + 7]
    else:
        place = code.find(b"\x48\x8d\x3d", 0, call.start())
        if place < 0 or place + 7 > call.start():
            return None
        end, value = at + 7 + place + 7, code[place + 3:place + 7]
    return shift + end + int.from_bytes(value, "little", signed=True)


def _is_unreal(names, inside):
    """From the files at the top of the game: Unreal's own folder or file, or <game>/content/paks."""
    lower = {n.lower() for n in names}
    return "engine" in lower or "uecommandline.txt" in lower or any(map(inside, names))


def _free_memory():
    with open("/proc/meminfo", encoding="ascii") as f:
        return next((int(line.split()[1]) * 1024 for line in f if line.startswith("MemAvailable:")), 0)


def _look(path):
    if os.path.isfile(path):        # A .zar.
        with zar.Archive(path) as archive:
            top = archive.game_folder() or ""
            names = [name for name, _, _ in archive.children(archive.lookup(top))]
            eboot = archive.lookup(top + "eboot.bin")
            if eboot is None or not _is_unreal(names, lambda n: archive.lookup(f"{top}{n}/content/paks") is not None):
                return {}
            _, _, _, low, high = archive._entry(eboot)
            if _free_memory() < 3 * (low | (high >> 16) << 32):
                raise OSError("not enough free memory now")     # A game is running: next time.
            return find(archive.read(eboot, 512 * 1024 * 1024))

    def inside(name):
        return any(os.path.isdir(os.path.join(path, name, *p)) for p in (("content", "paks"), ("Content", "Paks")))

    if not _is_unreal(os.listdir(path), inside):
        return {}
    with open(os.path.join(path, "eboot.bin"), "rb") as f, \
            mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return find(data)


def table(game):
    """The settings of a game (system.Game) as in GAMES; {} for a game that is not Unreal's. Reads
    the whole eboot.bin once, some seconds on a PS4; the answer is kept until the game changes."""
    known = GAMES.get((game.title_id, game.version))
    if known:
        return known
    try:
        st = os.stat(game.path if game.zar else os.path.join(game.path, "eboot.bin"))
        tag = f"{CACHE_VERSION}|{game.title_id}|{game.version}|{st.st_size}|{int(st.st_mtime)}"
        file = os.path.join(CACHE, hashlib.sha1(tag.encode()).hexdigest()[:16] + ".json")
        try:
            with open(file, encoding="utf-8") as f:
                places = json.load(f)
        except (OSError, ValueError):
            places = _look(game.path)
            os.makedirs(CACHE, exist_ok=True)
            part = f"{file}.{os.getpid()}.part"
            with open(part, "w", encoding="utf-8") as f:
                json.dump(places, f)
            os.replace(part, file)
        if "r.ScreenPercentage" not in places:
            return {}
        return {name: (place, *FOUND[name]) for name, place in places.items() if name in FOUND}
    except (OSError, ValueError, IndexError, TypeError, AttributeError, struct.error):
        return {}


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
            distance = ref - target
            if not target or not 0x18 <= distance <= 0x100 or distance % 8:
                continue        # Not there yet: the game is still starting.
            mem.seek(ref)
            old = struct.unpack("<2" + kind, mem.read(8))
            if distance != 0x50 and old[0] != old[1]:
                continue        # Another engine version: only what clearly is a setting.
            if kind == "f" and any(0 < abs(v) < 0.5 for v in old):
                continue        # A whole number, not a percentage.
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


def keep(pid, table, choice, stop):
    """Keeps the settings of the running game `pid` as choice() says, until the event `stop`.
    Ten times a second until all are set (a large picture must not be made first: KytyPS5 keeps
    its memory), then once a second."""
    started, right, logged, told = time.monotonic(), 0, set(), None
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
            # (None right after some were: the game is closing.)
            if right != told and (right or told is None) and (right == len(table) or time.monotonic() - started > 60):
                told = right
                print(f"ps5-launch: picture sharpness {sharpness}%: {right} of {len(table)} settings are set", flush=True)
        busy = sharpness and right < len(table) and time.monotonic() - started < 300
        stop.wait(0.1 if busy else 1.0)


def start(pid, table, choice):
    """keep() in the background; returns the event that ends it, or None for other games."""
    if not table:
        return None
    stop = threading.Event()
    threading.Thread(target=keep, args=(pid, table, choice, stop), daemon=True).start()
    return stop
