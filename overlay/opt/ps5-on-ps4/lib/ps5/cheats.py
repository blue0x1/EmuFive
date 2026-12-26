# Copyright (C) 2026 Chokri Hammedi (blue0x1) <https://github.com/blue0x1>
"""Cheats for PS5 games (the cheat manager on the home screen, Settings > Games).

The cheats come from the HEN Cheats Collection (github.com/TeeKay87/HEN-Cheats-Collection), the
files etaHEN and GoldHEN players use, in three formats: json (etaHEN), shn (a GoldHEN trainer in
XML) and mc4 (the same XML, encrypted). Each file is for one game version (title ID and version
in its name). shn and mc4 are turned into the json form, which is what KytyPS5 reads
(--game-patch, src/loader/gamePatch.cpp): it checks the game and version, finds the module by each
cheat's original bytes ("off") and writes the cheat's bytes ("on") before the game runs them.

    ~/.config/ps5-on-ps4/cheats/index.json      the PS5 files in the collection (Update)
    ~/.config/ps5-on-ps4/cheats/files/NAME.json each file, downloaded when its game is opened
    ~/.config/ps5-on-ps4/cheats/selection.json  the cheats turned on, per title ID and version

    ~/.config/ps5-on-ps4/cheats/own/NAME.json   files the user added from a USB drive (PS5-cheats/)

A cheat is program code, and anybody can write a file. So files are read strictly and only their
known parts are kept (clean()), and cheats are only used in a game that runs locked in (locked.py).

ps5-launch writes the chosen cheats of the game that starts to $XDG_RUNTIME_DIR/ps5-cheats.json.

During a game (paused by the PS button) cheats are turned on and off at once: the home screen
writes each cheat's bytes into the game's memory (/proc/PID/mem of KytyPS5, the same user). For that
the launch file also has the other cheats' code caves, as zeros, so KytyPS5 sets their memory aside
(when at least one cheat is on at the start; otherwise cheats with code caves need a restart)."""

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

from . import store, system, unreal

REPO = "https://raw.githubusercontent.com/TeeKay87/HEN-Cheats-Collection/master/cheats/"
SOURCE = "HEN Cheats Collection (TeeKay87)"
FORMATS = ("json", "shn", "mc4")      # The order used when one version has files in several.
DIR = os.path.join(store.CONFIG_DIR, "cheats")
INDEX_FILE = os.path.join(DIR, "index.json")
FILES_DIR = os.path.join(DIR, "files")
SELECTION_FILE = os.path.join(DIR, "selection.json")
OWN_DIR = os.path.join(DIR, "own")
USB_DIR = os.path.join(system.USB_MOUNT, "PS5-cheats")
USER_AGENT = "EmuFive"
INDEX_LIMIT = 4 * 1024 * 1024
FILE_LIMIT = 8 * 1024 * 1024
# The most a file may have; real ones have far less.
OWN_LIMIT, MAX_FILES, MAX_CHEATS, MAX_WRITES, MAX_BYTES = 2 * 1024 * 1024, 300, 300, 4000, 64 * 1024
SURE_BYTES = 12         # Fewer original bytes than this fit in many places of a game.
MAX_SPAN = 4 * 1024 ** 3        # How far apart a file's writes may be.
# MC4 is base64 of AES-256-CBC with a fixed key and IV (as in KytyPS5's launcher, cheatFile.cpp).
MC4_KEY = b"304c6528f659c766110239a51cl5dd9c"
MC4_IV = b"u@}kzW2u[u(8DWar"

_NAME = re.compile(r"\A(PPSA[0-9]{5})_([0-9]+(?:\.[0-9]+)+)_[A-Za-z0-9_.-]+\.(json|mc4|shn)\Z")
_OWN = re.compile(r"\A(PPSA[0-9]{5})_([0-9]+(?:\.[0-9]+)+)_own-[0-9a-f]{12}\.json\Z")
_ID = re.compile(r"\APPSA[0-9]{5}\Z")
_VERSION = re.compile(r"\A[0-9]{1,4}(?:\.[0-9]{1,6}){1,3}\Z")
_HEX = re.compile(r"\A(?:[0-9a-fA-F]{2})+\Z")
_OFFSET = re.compile(r"\A(?:0[xX])?[0-9a-fA-F]{1,16}\Z")
_SECTION_KEYS = ("section", "sectionName", "sectionProtection", "logicalOffset", "sectionOffset")


def _fetch(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as reply:
        data = reply.read(limit + 1)
    if len(data) > limit:
        raise ValueError("the download is too large")
    return data


def _write(path, text):
    store.write_private(path, text)


# Index -----------------------------------------------------------------------------------------

def read_index():
    """{"updated": seconds, "games": {title_id: [{"file", "version", "format", "title"}]}}."""
    data = store.read_json(INDEX_FILE)
    if not isinstance(data.get("games"), dict):
        data["games"] = {}
    return data


def update_index():
    """Downloads the list of PS5 cheat files. Returns (ok, message)."""
    games = {}
    for fmt in FORMATS:
        try:
            text = _fetch(REPO + fmt + ".txt", INDEX_LIMIT).decode("utf-8", "replace")
        except (OSError, ValueError) as error:
            return False, f"Could not download the cheat list: {error}"
        for line in text.lstrip("﻿").splitlines():
            name, _, title = line.strip().partition("=")
            match = _NAME.match(name)
            if not match or match.group(3) != fmt:
                continue
            games.setdefault(match.group(1), []).append(
                {"file": name, "version": match.group(2), "format": fmt, "title": title.strip()})
    if not games:
        return False, "The cheat list was empty. Try again later."
    for entries in games.values():
        entries.sort(key=lambda e: (e["version"], FORMATS.index(e["format"]), e["file"]))
    _write(INDEX_FILE, json.dumps({"updated": int(time.time()), "games": games}) + "\n")
    # Files may have changed: download them again when they are needed, and now for the cheats
    # that are turned on (so those games keep them without the internet).
    shutil.rmtree(FILES_DIR, ignore_errors=True)
    for choice in read_selection().values():
        if choice.get("on") and choice.get("file"):
            load(choice["file"])
    return True, f"Cheats for {len(games)} PS5 games."


def entries(index, title_id, version=None):
    """The cheat files for a game (only those for `version` when given); the user's own first."""
    if not title_id:
        return []
    found = [e for e in _own_entries() if e["title_id"] == title_id.upper()] \
        + index["games"].get(title_id.upper(), [])
    return [e for e in found if version is None or e["version"] == version]


# Files -----------------------------------------------------------------------------------------

def _hex(text):
    return re.sub(r"[\s-]", "", text or "")


def trainer_to_plan(data):
    """A GoldHEN trainer (shn, or decrypted mc4) as the json form."""
    text = data.decode("utf-8", "replace").lstrip("﻿")
    end = text.find("</Trainer>")
    if end < 0:
        raise ValueError("not a cheat trainer file")
    if "<!" in text[:end].replace("<!--", ""):      # Own XML words, which can grow without end.
        raise ValueError("not a plain cheat trainer file")
    root = ET.fromstring(text[:end + len("</Trainer>")])
    mods = []
    for cheat in root.iter("Cheat"):
        memory = []
        for line in cheat.iter("Cheatline"):
            write = {"offset": (line.findtext("Offset") or "").strip(),
                     "on": _hex(line.findtext("ValueOn")), "off": _hex(line.findtext("ValueOff"))}
            section = (line.findtext("Section") or "0").strip()
            if section not in ("", "0"):
                write["section"] = section
            if (line.findtext("Absolute") or "").strip().lower() == "true":
                write["absolute"] = True
            memory.append(write)
        mods.append({"name": cheat.get("Text", "").strip(), "description": cheat.get("Description", ""),
                     "memory": memory})
    return {"name": root.get("Game", ""), "id": root.get("Cusa", ""), "version": root.get("Version", ""),
            "process": root.get("Process", ""), "credits": [root.get("Moder", "")] if root.get("Moder") else [],
            "mods": mods}


def mc4_to_plan(data):
    raw = base64.b64decode(data)
    done = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-nopad", "-K", MC4_KEY.hex(),
                           "-iv", MC4_IV.hex()], input=raw[:len(raw) // 16 * 16],
                          capture_output=True, timeout=20)
    if done.returncode != 0:
        raise ValueError("could not decrypt the mc4 file")
    return trainer_to_plan(done.stdout)


def problem(plan):
    """Why KytyPS5 can't use this file, or None. The same checks as KytyPS5's launcher
    (cheatFile.cpp ValidateImport), except that the writes may name their module (sectionName, as
    a Unity game's Il2CppUserAssemblies.prx) when all the file's writes are in that one module:
    the emulator finds the module by the original bytes, the same for every write."""
    if not isinstance(plan, dict) or not isinstance(plan.get("mods"), list) or not plan["mods"]:
        return "The cheat file has no cheats."
    if "master" in plan:
        return "This cheat file uses master codes, which are not supported yet."
    if str(plan.get("process", "")).lower() != "eboot.bin":
        return "This cheat file is for another program of the game."
    sections = set()
    for mod in plan["mods"]:
        if not isinstance(mod, dict) or not str(mod.get("name", "")).strip():
            return "The cheat file has a cheat without a name."
        if "module_name" in mod:
            return "This cheat file uses module cheats, which are not supported yet."
        memory = mod.get("memory")
        if not isinstance(memory, list) or not memory:
            return f"The cheat \"{mod.get('name')}\" has nothing to write."
        for write in memory:
            if not isinstance(write, dict):
                return "The cheat file has an invalid entry."
            if write.get("absolute") \
                    or ("expected" in write and str(write["expected"]).lower() != str(write.get("off", "")).lower()):
                return "This cheat file uses memory addressing that is not supported yet."
            # The module a write is in: its sectionName ("executable" is eboot.bin, like writes
            # without one), else a numbered section of a trainer file.
            section = str(write.get("section", 0) or 0)
            sections.add(write.get("sectionName") or ("executable" if section == "0" else "section " + section))
            off, on = str(write.get("off", "")), str(write.get("on", ""))
            if not _OFFSET.match(str(write.get("offset", ""))) or not _HEX.match(off) \
                    or not _HEX.match(on) or len(off) != len(on):
                return f"The cheat \"{mod.get('name')}\" has invalid bytes."
    if len(sections) > 1:
        return "This cheat file writes into several modules of the game, which is not supported yet."
    return None


def _text(value, length):
    """Text from a file, safe to show: one line, no control or direction characters."""
    text = "".join(c if unicodedata.category(c)[0] != "C" else " " for c in str(value))
    return " ".join(text.split())[:length].strip()


def clean(plan):
    """A new plan with only the parts that are used, each checked. ValueError for a file that is
    too large or not as it should be. problem() must have been asked before."""
    title_id, version = str(plan.get("id", "")).upper(), str(plan.get("version", ""))
    if not _ID.match(title_id) or not _VERSION.match(version):
        raise ValueError("The cheat file does not say which PS5 game and version it is for.")
    mods, writes, offsets = [], 0, []
    for mod in plan["mods"]:
        memory = []
        for write in mod["memory"]:
            offset, on, off = int(str(write["offset"]), 16), str(write["on"]), str(write["off"])
            writes += 1
            if len(on) != len(off) or len(on) > 2 * MAX_BYTES or offset >= 1 << 48:
                raise ValueError("The cheat file is too large.")
            offsets += [offset, offset + len(on) // 2]
            memory.append({"offset": f"{offset:X}", "on": on.upper(), "off": off.upper()})
        name = _text(mod["name"], 80)
        if not name:
            raise ValueError("The cheat file has a cheat without a name.")
        mods.append({"name": name, "memory": memory})
        if len(mods) > MAX_CHEATS or writes > MAX_WRITES or max(offsets) - min(offsets) > MAX_SPAN:
            raise ValueError("The cheat file is too large.")
    made = plan.get("credits") or []
    made = [_text(n, 40) for n in (made if isinstance(made, list) else [made])[:5]]
    return {"name": _text(plan.get("name", ""), 80), "id": title_id, "version": version, "process": "eboot.bin",
            "credits": [n for n in made if n], "mods": mods}


# The user's own files ---------------------------------------------------------------------------

_own_cache = (None, [])


def _own_entries():
    """The files added from USB, like the index's entries. Read again only when the folder changed
    (the cheat page asks for each picture it draws)."""
    global _own_cache
    try:
        changed = os.stat(OWN_DIR).st_mtime_ns
    except OSError:
        return []
    if _own_cache[0] != changed:
        found = []
        for name in sorted(os.listdir(OWN_DIR)):
            match = _OWN.match(name)
            if match:
                plan = store.read_json(os.path.join(OWN_DIR, name))
                found.append({"file": name, "title_id": match.group(1), "version": match.group(2), "format": "USB",
                              "title": _text(plan.get("name", ""), 80), "source": _text(plan.get("source", ""), 60)})
        _own_cache = (changed, found)
    return _own_cache[1]


def is_own(name):
    return bool(name and _OWN.match(name))


def _read_usb(folder, name):
    """A file of the USB folder (an open folder): only a real file, not a link or a device."""
    file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
    with open(file, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("The cheat file is not valid.")
        data = f.read(OWN_LIMIT + 1)
    if len(data) > OWN_LIMIT:
        raise ValueError("The cheat file is too large.")
    return data


def parse(data, fmt):
    """The clean plan in a cheat file's bytes. ValueError says what is wrong."""
    invalid = "The cheat file is not valid."
    try:
        plan = json.loads(data.decode("utf-8-sig")) if fmt == "json" else \
            trainer_to_plan(data) if fmt == "shn" else mc4_to_plan(data)
    except (ValueError, ET.ParseError, RecursionError, OSError, subprocess.SubprocessError):
        raise ValueError(invalid) from None
    try:
        why = problem(plan)
        if why is None:
            return clean(plan)
    except (TypeError, KeyError, AttributeError):
        why = invalid
    raise ValueError(why)


def usb_files(title_id, version):
    """The cheat files in PS5-cheats on the USB drive for this game version:
    ([(file name, plan)], [(file name, why it can't be used)])."""
    good, bad = [], []
    try:
        folder = os.open(USB_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return good, bad
    try:
        names = [n for n in sorted(os.listdir(folder)) if not n.startswith(".")
                 and n.lower().rsplit(".", 1)[-1] in FORMATS][:MAX_FILES]
        for name in names:
            try:
                plan = parse(_read_usb(folder, name), name.lower().rsplit(".", 1)[-1])
            except (OSError, ValueError) as error:
                bad.append((_text(name, 60), str(error) if isinstance(error, ValueError) else "The cheat file is not valid."))
                continue
            if plan["id"] != title_id.upper():
                continue
            if plan["version"] != version:
                bad.append((_text(name, 60), f"It is for version {plan['version']} of this game."))
            else:
                good.append((_text(name, 60), plan))
    finally:
        os.close(folder)
    return good, bad


def add_own(source, plan):
    """Keeps a plan of usb_files(); returns its name for load()."""
    text = json.dumps(dict(plan, source=source), indent=1) + "\n"
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:12]
    name = f"{plan['id']}_{plan['version']}_own-{digest}.json"
    os.makedirs(OWN_DIR, exist_ok=True)
    _write(os.path.join(OWN_DIR, name), text)
    return name


def delete_own(name):
    if is_own(name):
        try:
            os.remove(os.path.join(OWN_DIR, name))
        except OSError:
            pass


def _cached(name):
    return os.path.join(FILES_DIR, os.path.splitext(name)[0] + ".json")


def load(name):
    """(plan, None) for a cheat file: one of the user's own, or one of the index, downloaded the
    first time; (None, message)."""
    if _OWN.match(name):
        plan = store.read_json(os.path.join(OWN_DIR, name))
        return (plan, None) if plan else (None, "The cheats could not be read.")
    path = _cached(name)
    plan = store.read_json(path)
    if not plan:
        match = _NAME.match(name)
        if not match:
            return None, "Unknown cheat file."
        fmt = match.group(3)
        try:
            data = _fetch(REPO + fmt + "/" + name, FILE_LIMIT)
            plan = json.loads(data.decode("utf-8-sig")) if fmt == "json" else \
                trainer_to_plan(data) if fmt == "shn" else mc4_to_plan(data)
        except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError) as error:
            return None, f"Could not download the cheats: {error}"
        if not isinstance(plan, dict):
            return None, "The cheat file is not valid."
        try:
            _write(path, json.dumps(plan, indent=1) + "\n")
        except OSError:
            pass
    return plan, None


def mod_names(plan):
    return [str(m.get("name", "")).strip() for m in plan.get("mods", []) if isinstance(m, dict)]


def credits(plan):
    names = plan.get("credits") or []
    return ", ".join(str(n) for n in names if str(n).strip()) if isinstance(names, list) else str(names)


# Selection -------------------------------------------------------------------------------------

def _key(title_id, version):
    return f"{title_id.upper()}_{version}"


def read_selection():
    return store.read_json(SELECTION_FILE)


def choice(title_id, version):
    """{"file": name, "on": [cheat names]} for a game version ({} when nothing was chosen)."""
    found = read_selection().get(_key(title_id, version))
    return found if isinstance(found, dict) else {}


def set_choice(title_id, version, file, on):
    selection = read_selection()
    key = _key(title_id, version)
    if on or file:
        selection[key] = {"file": file, "on": list(on)}
    else:
        selection.pop(key, None)
    _write(SELECTION_FILE, json.dumps(selection, indent=1) + "\n")


def enabled_count(title_id, version):
    return len(choice(title_id, version).get("on", [])) if title_id and version else 0


def launch_plan(title_id, version, path):
    """Writes the cheats turned on for this game version to `path` (KytyPS5's --game-patch file).
    Returns the names written, [] when there are none (and nothing is written), or a message."""
    chosen = choice(title_id, version)
    names = set(chosen.get("on", []))
    if not names or not chosen.get("file"):
        return []
    plan, error = load(chosen["file"])
    if plan is None:
        return error
    if str(plan.get("id", "")).upper() != title_id.upper() or str(plan.get("version", "")) != version:
        return "the cheat file is for another game version"
    why = problem(plan)
    if why:
        return why
    # Names as in the file: clean() may shorten them.
    chosen_mods = [i for i, m in enumerate(plan["mods"]) if str(m.get("name", "")).strip() in names]
    if not chosen_mods:
        return []
    try:
        plan = clean(plan)
    except (ValueError, KeyError, TypeError) as error:
        return str(error)
    mods = [dict(plan["mods"][i], enabled=True) for i in chosen_mods]
    reserve = _reserve(plan, {m["name"] for m in mods})
    # The other cheats' original bytes: KytyPS5 compares them to find the right place in the game.
    evidence = [{"offset": w["offset"], "off": w["off"]} for i, m in enumerate(plan["mods"]) if i not in chosen_mods
                for w in m.get("memory", []) if any(bytes.fromhex(str(w["off"])))]
    out = dict(plan, mods=mods + ([reserve] if reserve else []), evidence=evidence)
    _write(path, json.dumps(out) + "\n")
    return [m["name"] for m in mods]


def _reserve(plan, names):
    """A cheat that changes nothing: the code caves of the cheats not turned on (their writes over
    zeros), written with zeros. KytyPS5 then sets their memory aside, so those cheats can be turned
    on during the game. None when there are none."""
    def span(w):
        start = int(str(w["offset"]), 16)
        return start, start + len(str(w["off"])) // 2

    used = [span(w) for m in plan["mods"] if str(m.get("name", "")).strip() in names for w in m.get("memory", [])]
    memory = [dict(w, on=w["off"]) for m in plan["mods"] if str(m.get("name", "")).strip() not in names
              for w in m.get("memory", []) if not any(bytes.fromhex(str(w.get("off", ""))))
              and not any(a < span(w)[1] and span(w)[0] < b for a, b in used)]   # Not over a cheat that is on.
    return {"name": "EmuFive: cheats during the game", "memory": memory, "enabled": True} if memory else None


# During the game -------------------------------------------------------------------------------

GAME_STATE = os.path.join(system.RUNTIME, "ps5-game.json")
LIVE_FILE = os.path.join(system.RUNTIME, "ps5-cheats-live.json")


def running_pid(game_path):
    """KytyPS5's process while it runs `game_path`, else None."""
    try:
        with open(GAME_STATE) as f:
            state = json.load(f)
        pid = int(state["pid"])
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if b"kyty_emulator" not in f.read():
                return None
        return pid if os.path.realpath(state["path"]) == os.path.realpath(game_path) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def runs_locked(pid):
    """True when the running game was started locked in (locked.py): only then it may get cheats."""
    state = store.read_json(GAME_STATE)
    return state.get("pid") == pid and state.get("locked") is True


def _writes(plan):
    """[(cheat name, offset, off bytes, on bytes)] of every write in the file."""
    found = []
    for mod in plan["mods"]:
        for w in mod.get("memory", []):
            found.append((str(mod.get("name", "")).strip(), int(str(w["offset"]), 16),
                          bytes.fromhex(str(w["off"])), bytes.fromhex(str(w["on"]))))
    return found


def _regions(pid):
    """The game's code: the executable memory of KytyPS5 that is not a file on disk (anonymous or
    shared memory)."""
    with open(f"/proc/{pid}/maps") as f:
        for line in f:
            parts = line.split(maxsplit=5)
            if len(parts) < 2 or "x" not in parts[1]:
                continue
            name = parts[5].strip() if len(parts) > 5 else ""
            if name.startswith("[") or (name.startswith("/") and not name.endswith("(deleted)")):
                continue
            start, end = (int(v, 16) for v in parts[0].split("-"))
            yield start, end


def _read(mem, address, size):
    try:
        mem.seek(address)
        return mem.read(size)
    except (OSError, ValueError, OverflowError):
        return None


def _fits(mem, writes, anchor_offset, anchor_address):
    """True when every write with original bytes finds them (or the cheat's) where it should be."""
    for _, offset, off, on in writes:
        if not any(off):
            continue
        now = _read(mem, anchor_address + offset - anchor_offset, len(off))
        if now not in (off, on):
            return False
    return True


def _locate(pid, mem, plan, writes):
    """The address of the first write with original bytes (kept in LIVE_FILE for this game run).
    As in KytyPS5: the module starts at a memory page, eboot.bin's own addresses come first, and
    when several places fit it is not known which is right (None)."""
    file_key = f"{plan.get('id')}_{plan.get('version')}_{len(writes)}"
    known = store.read_json(LIVE_FILE)
    anchor = next(w for w in writes if any(w[2]))
    if known.get("pid") == pid and known.get("file") == file_key:
        address = int(known.get("address", 0))
        if _fits(mem, writes, anchor[1], address):
            return address
    def keep(address):
        _write(LIVE_FILE, json.dumps({"pid": pid, "file": file_key, "address": address}) + "\n")
        return address

    if _fits(mem, writes, anchor[1], unreal.BASE + anchor[1]):
        return keep(unreal.BASE + anchor[1])
    found, sure = set(), sum(len(w[2]) for w in writes if any(w[2])) >= SURE_BYTES
    chunk, overlap = 32 * 1024 * 1024, len(anchor[2])
    for start, end in _regions(pid):
        for base in range(start, end, chunk):
            data = _read(mem, base, min(chunk + overlap, end - base))
            if not data:
                continue
            for pattern in {anchor[2], anchor[3]}:
                at = data.find(pattern)
                while at >= 0:
                    if (base + at - anchor[1]) % 0x4000 == 0 and _fits(mem, writes, anchor[1], base + at):
                        found.add(base + at)
                    at = data.find(pattern, at + 1)
    return keep(found.pop()) if sure and len(found) == 1 else None


def apply_live(pid, file, names):
    """Turns the cheats of `file` on (those in `names`) and off (the others) in the running
    (paused) game. Returns (ok, message)."""
    if not file:
        return True, ""
    if not runs_locked(pid):
        return False, "Restart the game to use cheats." if names else ""
    plan, error = load(file)
    if plan is None:
        return False, error
    if problem(plan):
        return False, problem(plan)
    names = set(names)
    writes = _writes(plan)
    try:
        with open(f"/proc/{pid}/mem", "r+b", buffering=0) as mem:
            address = _locate(pid, mem, plan, writes)
            if address is None:
                return False, "The cheats were not found in the game's memory (another version of it?)."
            anchor = next(w for w in writes if any(w[2]))
            missing = []
            # Code caves first (zeros outside the game until a cheat uses them), then the jumps into them.
            for cave in (True, False):
                for name, offset, off, on in writes:
                    if (not any(off)) != cave:
                        continue
                    at = address + offset - anchor[1]
                    want = on if name in names else off
                    if cave and name not in names:
                        continue        # A cave that is not used is left as it is.
                    if _read(mem, at, len(want)) is None:
                        missing.append(name)
                        continue
                    mem.seek(at)
                    mem.write(want)
    except PermissionError:
        return False, "The game's memory could not be changed."
    except OSError as error:
        return False, f"The cheats could not be changed: {error}"
    if missing:
        names_text = ", ".join(sorted(set(missing)))
        return False, f"Restart the game to use: {names_text}."
    return True, "Cheats changed."
