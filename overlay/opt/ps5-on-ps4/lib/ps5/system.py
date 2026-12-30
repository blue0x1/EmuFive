# Copyright (C) 2026 Chokri Hammedi (blue0x1) <https://github.com/blue0x1>
"""The system behind the home screen: games on the drives, Wi-Fi, the PC share, controllers,
sound, storage, saves, logs and the few things that need root (through ps5-admin)."""

import errno
import fcntl
import glob
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time

from . import locked, store, update, zar

USB_MOUNT = "/media/ps5-usb"
USB_GAMES = USB_MOUNT + "/PS5"
PS4_MOUNT = "/media/ps4-drive"
PS4_GAMES = PS4_MOUNT + "/home/PS5"
PS4_GAMES_SHOWN = "/user/home/PS5"     # The same folder, as the PS4 and GoldHEN FTP name it.
# Games copied from a USB drive onto EmuFive's own disk (Copy to the EmuFive disk). The PS4's own
# drive is only ever read (ps5-ps4-drive): its UFS file system is not safe to write from Linux.
LOCAL_GAMES = os.path.expanduser("~/PS5")
COPY_SPARE = 2 * 1000 ** 3              # Left free on EmuFive's disk after a copy.
PC_SETTINGS = os.path.join(store.CONFIG_DIR, "pc-share.json")
PC_MOUNT = os.path.expanduser("~/.pc-share")   # smbnetfs: PC_MOUNT/<address>/<share>
DATA_DIR = os.path.expanduser("~/data")         # The games' /data (saves).
GAME_LOG = os.path.expanduser("~/kytyps5.log")
# Mesa saves a shader it cannot read here (MESA_SPIRV_FAIL_DUMP_PATH), for bug reports.
FAILED_SHADERS = os.path.expanduser("~/kytyps5-failed-shaders")
ADMIN = "/opt/ps5-on-ps4/bin/ps5-admin"
RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
# The newest shaders KytyPS5 gave the graphics driver (patch 0049), in memory, not on the drive.
LAST_SHADERS = os.path.join(RUNTIME, "ps5-last-shaders")
BROWSER_APP = os.path.join(RUNTIME, "ps5-browser-app")   # Media's app for the next browser start.


def run(args, timeout=20, root=False, text_input=None, stdin=None):
    """Runs a command: (exit code, output, errors). root: through sudo -n (allowed commands only)."""
    command = (["sudo", "-n"] if root else []) + list(args)
    try:
        source = {"stdin": stdin} if stdin is not None else {"input": text_input}
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, **source)
        return done.returncode, done.stdout, done.stderr
    except (OSError, subprocess.TimeoutExpired) as error:
        return 1, "", str(error)


def admin(*args, timeout=30, stdin=None):
    """ps5-admin, the root helper (sudoers allows it without a password)."""
    return run([ADMIN, *args], timeout=timeout, root=True, stdin=stdin)


# --------------------------------------------------------------------------------------------
# Games.

class Game:
    """A game folder (with eboot.bin and sce_sys) or a .zar dump. The pictures are loaded by the
    home screen; this is what can be read without pygame. sys_dir is the game's sce_sys folder; for
    a .zar, a cache of the few files read from inside it (zar.extract)."""

    def __init__(self, path, source="USB", source_name="USB drive"):
        self.path = path
        self.source = source            # USB, PS4 or PC: the label on the tile.
        self.source_name = source_name  # Shown under the title.
        self.title = os.path.basename(path.rstrip("/"))
        self.title_id = ""
        self.version = ""
        self.full_hd = False    # It draws for 1080p on its own; the others are told the TV is 4K.
        self.file = image_file(path) or path    # What is copied or deleted: the .exfat file.
        self.zar = os.path.isfile(path) and path.lower().endswith(".zar")
        self.sys_dir = os.path.join(path, "sce_sys")
        try:
            if self.zar:
                self.sys_dir = zar.extract(path, ["param.json"])
            with open(os.path.join(self.sys_dir, "param.json"), encoding="utf-8") as f:
                param = json.load(f)
            names = param.get("localizedParameters", {})
            language = names.get("defaultLanguage", "en-US")
            name = (names.get(language) or names.get("en-US") or {}).get("titleName")
            if name:
                self.title = name.replace("™", "").replace("®", "").strip()
            self.title_id = param.get("titleId", "")
            self.version = param.get("contentVersion", "")
            self.full_hd = bool(int(param.get("attribute3") or 0) & 4)     # As in VideoOutGetOutputStatus.
        except (OSError, ValueError, AttributeError):
            pass
        # A .zar keeps the key it had before its title ID was read (its play time and options).
        self.key = store.game_key(path, "" if self.zar else self.title_id)

    def subtitle(self):
        parts = [p for p in (self.title_id, "version " + self.version if self.version else "") if p]
        return "  ·  ".join(parts)


def find_games(folder):
    games = []
    try:
        entries = sorted(os.listdir(folder), key=str.lower)
    except OSError:
        return games
    for entry in entries:
        path = os.path.join(folder, entry)
        if entry.endswith(".part"):     # A copy that is not finished yet (copy_game).
            continue
        if os.path.isfile(os.path.join(path, "eboot.bin")) or (
                os.path.isfile(path) and entry.lower().endswith(".zar")):
            games.append(path)
        elif entry.lower().endswith(".exfat") and os.path.isfile(path):
            games += IMAGES.games(path)
        elif os.path.isdir(path):    # PS5/PPSA01234/PPSA01234.exfat.
            try:
                inside = sorted(os.listdir(path), key=str.lower)
            except OSError:
                continue
            for name in inside:
                if name.lower().endswith(".exfat") and os.path.isfile(os.path.join(path, name)):
                    games += IMAGES.games(os.path.join(path, name))
    return games


class Images:
    """Games kept as one .exfat file. ps5-image (root) opens such a file as a read-only folder in
    FOLDER; that takes a moment on a slow drive, so it is done in the background and the game is
    in the list at the next look."""
    FOLDER = "/run/ps5-images"
    PLACES = ("/media/ps5-usb/", "/media/ps4-drive/", "/home/ps5/PS5/", PC_MOUNT + "/")

    def __init__(self):
        self.lock = threading.Lock()
        self.opening = set()
        self.failed = {}            # File: (size, time) when it could not be opened.
        self.hold_until = 0.0       # No opening while the USB drive is ejected.

    def folder(self, path):
        return os.path.join(self.FOLDER, hashlib.sha1(os.fsencode(os.path.realpath(path))).hexdigest()[:16])

    def games(self, path):
        """The game folders in an image; none (and it is opened in the background) at first."""
        folder = self.folder(path)
        if mounted(folder):
            if os.path.isfile(os.path.join(folder, "eboot.bin")):
                return [folder]
            try:
                names = sorted(os.listdir(folder), key=str.lower)
            except OSError:
                return []
            return [os.path.join(folder, n) for n in names
                    if os.path.isfile(os.path.join(folder, n, "eboot.bin"))]
        if not os.path.realpath(path).startswith(self.PLACES):
            return []
        try:
            info = os.stat(path)
        except OSError:
            return []
        stamp = (info.st_size, info.st_mtime)
        with self.lock:
            if (path in self.opening or self.failed.get(path) == stamp or
                    time.monotonic() < self.hold_until):
                return []
            self.opening.add(path)
        threading.Thread(target=self._open, args=(path, stamp), daemon=True).start()
        return []

    def _open(self, path, stamp):
        if os.path.realpath(path).startswith(PC_MOUNT + "/"):
            # Root cannot read the share: the file is opened here and handed over.
            try:
                with open(path, "rb") as f:
                    code, _, err = admin("image", "pc", timeout=60, stdin=f)
            except OSError as error:
                code, err = 1, str(error)
        else:
            code, _, err = admin("image", "mount", path, timeout=60)
        with self.lock:
            self.opening.discard(path)
            if code == 0:
                self.failed.pop(path, None)
            else:
                self.failed[path] = stamp
        if code != 0:
            print(f"EmuFive: {os.path.basename(path)}: {err.strip()}", flush=True)

    def hold(self, seconds):
        with self.lock:
            self.hold_until = time.monotonic() + seconds


IMAGES = Images()


def image_file(path):
    """The .exfat file a game folder comes from, or None for any other game."""
    if not path.startswith(Images.FOLDER + "/"):
        return None
    try:
        with open(os.path.join(Images.FOLDER, path.split("/")[3] + ".path"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


# --------------------------------------------------------------------------------------------
# Wi-Fi through NetworkManager (nmcli). Changes go through sudo -n (sudoers allows nmcli), since
# the system has no polkit. Connected networks are remembered by NetworkManager.

def split_terse(line):
    fields, current, escaped = [], "", False
    for ch in line:
        if escaped:
            current += ch
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append(current)
            current = ""
        else:
            current += ch
    fields.append(current)
    return fields


class Network:
    def __init__(self, dry_run):
        self.dry_run = dry_run
        self.lock = threading.Lock()
        self.ssid = ""          # Connected network.
        self.state = "unknown"  # connected, connecting, disconnected, unavailable.
        self.ethernet = "unavailable"
        self.networks = []      # [(ssid, signal, secured, in_use)]
        self.saved_names = set()
        self.scanning = False
        self.results = queue.Queue()
        self.manual = False         # A connection the user started is under way.
        self.disconnected_since = None
        self.last_auto = 0.0
        threading.Thread(target=self._watch, daemon=True).start()

    def _nmcli(self, args, timeout=45, root=False):
        return run(["nmcli"] + args, timeout=timeout, root=root and not self.dry_run)

    def _watch(self):
        while True:
            code, out, _ = self._nmcli(["-t", "-f", "TYPE,STATE,CONNECTION", "device"], timeout=10)
            state, ssid, ethernet = "unavailable", "", "unavailable"
            if code == 0:
                for line in out.splitlines():
                    kind, device_state, connection = (split_terse(line) + ["", "", ""])[:3]
                    if kind == "wifi":
                        if device_state.startswith("connected"):
                            state, ssid = "connected", connection
                        elif device_state.startswith("connecting"):
                            state, ssid = "connecting", connection
                        elif state == "unavailable":
                            state = "disconnected" if device_state != "unavailable" else "unavailable"
                    elif kind == "ethernet":
                        if device_state.startswith("connected"):
                            ethernet = "connected"
                        elif ethernet != "connected":
                            ethernet = "disconnected" if device_state != "unavailable" else "unavailable"
            saved = self.saved()
            with self.lock:
                self.state, self.ssid, self.ethernet = state, ssid, ethernet
                self.saved_names = saved
            self._auto_connect(state, ethernet, saved)
            time.sleep(4)

    def _auto_connect(self, state, ethernet, saved):
        """NetworkManager joins saved networks by itself; this is the backup. When Wi-Fi stays
        disconnected for 10 seconds and a saved network is in range, join the strongest one
        (again every 20 seconds while it does not work)."""
        now = time.monotonic()
        if state != "disconnected" or ethernet == "connected" or not saved or self.manual or self.dry_run:
            self.disconnected_since = None
            return
        if self.disconnected_since is None:
            self.disconnected_since = now
        if now - self.disconnected_since < 10 or now - self.last_auto < 20:
            return
        self.last_auto = now
        code, out, _ = self._nmcli(["-t", "-f", "SSID,SIGNAL", "device", "wifi", "list", "--rescan", "auto"],
                                   timeout=20)
        if code != 0:
            return
        best = None
        for line in out.splitlines():
            name, signal = (split_terse(line) + ["", ""])[:2]
            try:
                strength = int(signal)
            except ValueError:
                strength = 0
            if name in saved and (best is None or strength > best[1]):
                best = (name, strength)
        if best is not None:
            self._nmcli(["--wait", "30", "connection", "up", "id", best[0]], timeout=40, root=True)

    def online(self):
        with self.lock:
            return self.state == "connected" or self.ethernet == "connected"

    def scan(self):
        if self.scanning:
            return
        self.scanning = True

        def work():
            if not self.dry_run:
                self._nmcli(["device", "wifi", "rescan"], timeout=15, root=True)
                time.sleep(2.5)
            code, out, _ = self._nmcli(
                ["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "no"],
                timeout=20)
            best = {}
            if code == 0:
                for line in out.splitlines():
                    in_use, ssid, signal, security = (split_terse(line) + ["", "", "", ""])[:4]
                    if not ssid:
                        continue
                    try:
                        strength = int(signal)
                    except ValueError:
                        strength = 0
                    secured = security not in ("", "--")
                    entry = (ssid, strength, secured, in_use.strip() == "*")
                    if ssid not in best or entry[3] or strength > best[ssid][1]:
                        best[ssid] = entry
            with self.lock:
                self.networks = sorted(best.values(), key=lambda n: (not n[3], -n[1]))
            self.scanning = False

        threading.Thread(target=work, daemon=True).start()

    def saved(self):
        code, out, _ = self._nmcli(["-t", "-f", "NAME,TYPE", "connection", "show"], timeout=10)
        names = set()
        if code == 0:
            for line in out.splitlines():
                name, kind = (split_terse(line) + ["", ""])[:2]
                if "wireless" in kind:
                    names.add(name)
        return names

    def is_saved(self, ssid):
        with self.lock:
            return ssid in self.saved_names

    def forget(self, ssid):
        code, _, err = self._nmcli(["connection", "delete", "id", ssid], timeout=15, root=True)
        with self.lock:
            self.saved_names.discard(ssid)
        return code == 0, err.strip()

    def connect(self, ssid, password):
        """Connects in the background; the result arrives in self.results as (ok, message)."""

        def work():
            self.manual = True
            try:
                connect()
            finally:
                self.manual = False

        def connect():
            if self.dry_run:
                time.sleep(2)
                ok = not password or not password.startswith("wrong")
                self.results.put((ok, f"Connected to {ssid}" if ok else "Wrong password. Try again."))
                return
            known = ssid in self.saved()
            if known and password is None:
                code, _, err = self._nmcli(["--wait", "40", "connection", "up", "id", ssid], root=True)
            else:
                args = ["--wait", "40", "device", "wifi", "connect", ssid]
                if password:
                    args += ["password", password]
                code, _, err = self._nmcli(args, timeout=60, root=True)
            if code == 0:
                self.results.put((True, f"Connected to {ssid}"))
                return
            if not known:
                # Do not keep a profile with a wrong password.
                self._nmcli(["connection", "delete", "id", ssid], timeout=15, root=True)
            text = err.strip().splitlines()[-1] if err.strip() else "Could not connect."
            if "Secrets were required" in text or "psk" in text.lower() or "password" in text.lower():
                text = "Wrong password. Try again."
            elif "No network with SSID" in text:
                text = f"{ssid} is out of range."
            else:
                text = text.replace("Error: ", "")
            self.results.put((False, text))

        threading.Thread(target=work, daemon=True).start()


def ip_addresses():
    """[(interface, address)] for the network interfaces that have an IPv4 address."""
    code, out, _ = run(["ip", "-4", "-o", "addr", "show"], timeout=5)
    found = []
    if code == 0:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1].startswith(("mlan", "wl", "eth", "en")):
                found.append((parts[1], parts[3].split("/")[0]))
    return found


# --------------------------------------------------------------------------------------------
# Games from a PC: a shared folder on Windows or Linux (Samba), opened with smbnetfs (FUSE, since
# the PS4 kernel has no SMB client). A blank username means a guest share.

def clean_address(text):
    text = text.strip()
    for prefix in ("smb://", "\\\\", "//"):
        if text.lower().startswith(prefix):
            text = text[len(prefix):]
    return text.strip("\\/ ")


def clean_share(text):
    return "/".join(part for part in text.replace("\\", "/").split("/") if part.strip())


def smb_quote(text):
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class PcShare:
    def __init__(self, test_dir=None):
        self.test_dir = test_dir      # For testing: a folder that stands for the mounted share.
        self.mount = test_dir or PC_MOUNT
        self.lock = threading.Lock()
        self.settings = {"enabled": False, "address": "", "share": "", "user": "", "password": ""}
        saved = store.read_json(PC_SETTINGS)
        for key in self.settings:
            if isinstance(saved.get(key), type(self.settings[key])):
                self.settings[key] = saved[key]
        self.state = "off"      # off, connecting, connected, error
        self.message = ""
        self.games = []         # Game objects, made here (reading param.json over the network).
        self.restart = False
        self.wake = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def get(self):
        with self.lock:
            return dict(self.settings)

    def status(self):
        with self.lock:
            return self.state, self.message, len(self.games)

    def save(self, **changes):
        with self.lock:
            self.settings.update(changes)
            settings = dict(self.settings)
        try:
            store.write_private(PC_SETTINGS, json.dumps(settings, indent=2) + "\n")
        except OSError:
            pass

    def connect(self):
        """Uses the saved settings now: connects, or disconnects when turned off."""
        with self.lock:
            self.restart = True
            if self.settings["enabled"]:
                self.state, self.message = "connecting", ""
        self.wake.set()

    def label(self):
        s = self.get()
        share = clean_share(s["share"]).replace("/", "\\")
        return f"PC  {clean_address(s['address'])}\\{share}"

    def _set(self, state, message="", games=None):
        with self.lock:
            self.state, self.message = state, message
            if games is not None:
                self.games = games

    def _mounted(self):
        return self.test_dir is not None or os.path.ismount(self.mount)

    def _close_images(self):
        """Closes the .exfat games of the share, so they are opened again on the new connection. One
        that is being played stays open."""
        if self.test_dir is None and glob.glob(os.path.join(Images.FOLDER, "*.path")):
            admin("image", "drop", self.mount)

    def _unmount(self):
        self._close_images()
        if self.test_dir is None and os.path.ismount(self.mount):
            run(["fusermount", "-u", "-z", self.mount], timeout=20)

    def _mount(self, s):
        if self.test_dir is not None:
            return None
        self._unmount()
        user = s["user"].strip().replace("\\", "/")
        auth = f"auth {smb_quote(clean_address(s['address']))} {smb_quote(user)} {smb_quote(s['password'])}" \
            if user else 'auth "guest" ""'
        smb_dir = os.path.expanduser("~/.smb")
        store.write_private(os.path.join(smb_dir, "smbnetfs.conf"),
                            'smb_query_browsers "false"\nsmb_timeout 10000\n' + auth + "\n")
        if not os.path.exists(os.path.join(smb_dir, "smb.conf")):
            store.write_private(os.path.join(smb_dir, "smb.conf"), "")
        os.makedirs(self.mount, exist_ok=True)
        try:
            done = subprocess.run(["smbnetfs", self.mount, "-o", "ro"], capture_output=True, text=True,
                                  timeout=30, start_new_session=True)
        except (OSError, subprocess.TimeoutExpired) as error:
            return f"Could not start smbnetfs: {error}"
        if done.returncode != 0 or not os.path.ismount(self.mount):
            return "Could not open network shares: " + (done.stderr.strip().splitlines() or ["smbnetfs failed"])[-1]
        return None

    def _list(self, s):
        address, share = clean_address(s["address"]), clean_share(s["share"])
        folder = os.path.join(self.mount, address, *share.split("/"))
        label = self.label()
        try:
            os.listdir(folder)
        except OSError as error:
            if error.errno == errno.EACCES:
                return ("This share needs a username and password." if not s["user"].strip()
                        else "Wrong username or password."), []
            if error.errno == errno.ENOENT:
                return f"{address} has no shared folder named {share}.", []
            return f"Cannot reach {address}. Check the address, and that the PC is on and sharing.", []
        paths = find_games(folder) + find_games(os.path.join(folder, "PS5"))
        if os.path.isfile(os.path.join(folder, "eboot.bin")):
            paths.insert(0, folder)     # The share itself is a game folder.
        with self.lock:
            known = {g.path: g for g in self.games}
        return None, [known.get(p) or Game(p, "PC", label) for p in paths]

    def _loop(self):
        lost = False
        while True:
            with self.lock:
                restart, self.restart = self.restart, False
                s = dict(self.settings)
            if not s["enabled"]:
                if restart:
                    self._unmount()
                self._set("off", "", [])
            elif not clean_address(s["address"]) or not clean_share(s["share"]):
                self._set("error", "Type the PC address and the shared folder name.", [])
            else:
                error = None
                if restart or not self._mounted():
                    self._set("connecting", "")
                    error = self._mount(s)
                if error is None:
                    error, games = self._list(s)
                    if error is None:
                        if lost:            # The PC is back: files opened before give only errors.
                            lost = False
                            self._close_images()
                        self._set("connected", "", games)
                    else:
                        lost = True
                        self._set("error", error, [])
                else:
                    self._set("error", error, [])
            self.wake.wait(6)
            self.wake.clear()


# --------------------------------------------------------------------------------------------
# Controllers: connected ones with their battery (the kernel's power supply entries), and the
# Bluetooth ones that are paired.

def controllers():
    """[{name, connection, battery, charging, mac}] for the PlayStation controllers connected now."""
    found = []
    for supply in sorted(glob.glob("/sys/class/power_supply/ps-controller-battery-*")):
        mac = supply.rsplit("-", 1)[-1].upper()
        try:
            device = os.path.realpath(os.path.join(supply, "device"))
        except OSError:
            device = ""
        # The HID device is named BUS:VENDOR:PRODUCT.N; bus 0005 is Bluetooth, 0003 USB.
        bus = os.path.basename(device).split(":")[0].upper()
        connection = "Bluetooth" if bus == "0005" or "bluetooth" in device else "USB cable"

        def read(name):
            try:
                with open(os.path.join(supply, name)) as f:
                    return f.read().strip()
            except OSError:
                return ""

        try:
            battery = int(read("capacity"))
        except ValueError:
            battery = None
        status = read("status")
        name = "DualSense" if os.path.exists(os.path.join(device, "..", "..", "dualsense")) else "DualShock 4"
        try:
            with open(os.path.join(device, "uevent")) as f:
                uevent = f.read()
            if "0CE6" in uevent.upper() or "0DF2" in uevent.upper():
                name = "DualSense"
        except OSError:
            pass
        found.append({"name": name, "connection": connection, "battery": battery,
                      "charging": status in ("Charging", "Full"), "mac": mac})
    return found


def paired_controllers():
    """[(mac, name, connected)] for paired Bluetooth controllers. Connected means its input works
    now (Bluetooth can keep calling a dead link "connected")."""
    code, out, _ = run(["bluetoothctl", "devices", "Paired"], timeout=8)
    result = []
    if code != 0:
        return result
    working = {pad["mac"].upper() for pad in controllers() if pad["connection"] == "Bluetooth"}
    for line in out.splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and parts[0] == "Device" and "Controller" in parts[2]:
            result.append((parts[1], parts[2], parts[1].upper() in working))
    return result


# --------------------------------------------------------------------------------------------
# Sound through PipeWire (wpctl).

def _wpctl(args, timeout=8):
    env_args = ["env", f"XDG_RUNTIME_DIR={RUNTIME}", "wpctl"] + args
    return run(env_args, timeout=timeout)


def _sinks(names=False):
    """{id: (text, is_default)} from wpctl status (node names with names=True)."""
    code, out, _ = _wpctl(["status", "-n"] if names else ["status"])
    sinks = {}
    if code != 0:
        return sinks
    section = False
    for line in out.splitlines():
        if "Sinks:" in line:
            section = True
            continue
        if section and ("Sources:" in line or "Filters:" in line or "Streams:" in line):
            break
        if section:
            m = re.search(r"(\*)?\s*(\d+)\.\s+(.*?)(\s+\[vol:.*\])?$", line)
            if m:
                sinks[int(m.group(2))] = (m.group(3).strip(), bool(m.group(1)))
    return sinks


def controller_microphones():
    """PipeWire IDs of the controllers' microphones (a DualShock 4 or DualSense on a USB cable;
    Linux has no controller sound over Bluetooth)."""
    code, out, _ = _wpctl(["status", "-n"])
    found, section = [], False
    for line in out.splitlines() if code == 0 else []:
        if "Sources:" in line:
            section = True
            continue
        if section and ("Filters:" in line or "Streams:" in line or "Sinks:" in line or "Video" in line):
            section = False
            continue
        if section:
            m = re.search(r"(\d+)\.\s+(\S+)", line)
            if m and re.search(r"sony|054c|wireless.controller|dualsense|dualshock", m.group(2), re.I):
                found.append(int(m.group(1)))
    return found


def touchpad_pressed():
    """Whether a controller's touchpad is pressed: Linux has the touchpad as a device of its own."""
    for name_file in glob.glob("/sys/class/input/event*/device/name"):
        try:
            with open(name_file) as f:
                if not f.read().strip().endswith("Touchpad"):
                    continue
            device = os.open("/dev/input/" + name_file.split("/")[4], os.O_RDONLY | os.O_NONBLOCK)
            try:
                keys = fcntl.ioctl(device, 0x80604518, bytes(96))       # EVIOCGKEY: the pressed keys.
            finally:
                os.close(device)
            if keys[0x110 // 8] >> (0x110 % 8) & 1:         # BTN_LEFT
                return True
        except OSError:
            continue
    return False


def set_controller_mic(on):
    """Mutes or unmutes the controllers' microphones. Returns how many there are."""
    ids = controller_microphones()
    for node in ids:
        _wpctl(["set-mute", str(node), "0" if on else "1"])
    return len(ids)


def sound_outputs():
    """[(id, name, is_default)] for the sound outputs (sinks)."""
    described = _sinks()
    names = _sinks(names=True)
    outputs = []
    for node, (text, default) in described.items():
        node_name = names.get(node, ("", False))[0]
        if node_name.startswith("bluez_output") or "bluez" in node_name:
            text = "Headphones: " + text
        elif "HDMI" in text or "hdmi" in node_name:
            text = "TV (HDMI)"
        elif "DualShock" in text or "Wireless Controller" in text or "DualSense" in text:
            text = "Controller headphones"
        outputs.append((node, text, default))
    return outputs


def bluetooth_sink():
    """The id of a Bluetooth headphones output, or None."""
    for node, (name, _) in _sinks(names=True).items():
        if name.startswith("bluez_output"):
            return node
    return None


def set_sound_output(node_id):
    _wpctl(["set-default", str(node_id)])
    _wpctl(["set-mute", str(node_id), "0"])


def sound_volume():
    code, out, _ = _wpctl(["get-volume", "@DEFAULT_AUDIO_SINK@"])
    m = re.search(r"Volume:\s*([\d.]+)", out) if code == 0 else None
    return int(round(float(m.group(1)) * 100)) if m else None


def set_sound_volume(percent):
    percent = max(0, min(100, percent))
    _wpctl(["set-volume", "@DEFAULT_AUDIO_SINK@", f"{percent / 100:.2f}"])
    _wpctl(["set-mute", "@DEFAULT_AUDIO_SINK@", "0"])


# --------------------------------------------------------------------------------------------
# Bluetooth headphones (BlueZ through bluetoothctl; PipeWire's Bluetooth plugin plays to them).
# Pairing questions are answered by the agent that ps5-pad-pair keeps registered.

def _bt(args, timeout=15):
    return run(["bluetoothctl"] + args, timeout=timeout)


def _bt_info(mac):
    code, out, _ = _bt(["info", mac], timeout=8)
    info = {"mac": mac, "name": mac, "paired": False, "connected": False, "audio": False}
    if code != 0:
        return info
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Name:"):
            info["name"] = line.split(":", 1)[1].strip()
        elif line.startswith("Paired:"):
            info["paired"] = line.endswith("yes")
        elif line.startswith("Connected:"):
            info["connected"] = line.endswith("yes")
        elif line.startswith("Icon:") and "audio" in line:
            info["audio"] = True
        elif line.startswith("UUID:") and ("Audio Sink" in line or "Headset" in line or "Handsfree" in line):
            info["audio"] = True
    return info


def headphones(paired_only=True):
    """[{mac, name, paired, connected}] for Bluetooth audio devices (paired ones, or all known)."""
    code, out, _ = _bt(["devices"] + (["Paired"] if paired_only else []), timeout=8)
    found = []
    if code != 0:
        return found
    for line in out.splitlines():
        parts = line.split(" ", 2)
        if len(parts) >= 2 and parts[0] == "Device":
            info = _bt_info(parts[1])
            if info["audio"] and "Controller" not in info["name"]:
                found.append(info)
    return found


def find_headphones(seconds=12):
    """Looks for headphones in pairing mode; returns the ones not paired yet."""
    _bt(["power", "on"], timeout=8)
    _bt(["--timeout", str(seconds), "scan", "on"], timeout=seconds + 10)
    return [d for d in headphones(paired_only=False) if not d["paired"]]


def _use_headphones():
    """Sound goes to the headphones once their output shows up (a few seconds after connecting)."""
    for _ in range(20):
        node = bluetooth_sink()
        if node is not None:
            set_sound_output(node)
            return True
        time.sleep(0.5)
    return False


def pair_headphones(mac):
    _bt(["trust", mac])
    code, out, err = _bt(["pair", mac], timeout=40)
    if code != 0 and "AlreadyExists" not in out + err:
        return False, "Could not pair. Put the headphones in pairing mode and try again."
    return connect_headphones(mac)


def connect_headphones(mac):
    code, out, err = _bt(["connect", mac], timeout=30)
    if code != 0 or "Failed" in out:
        return False, "Could not connect. Turn the headphones on and try again."
    if _use_headphones():
        return True, "Headphones connected. The sound plays there now."
    return True, "Headphones connected, but no sound output came up for them yet."


def disconnect_headphones(mac):
    code, _, _ = _bt(["disconnect", mac], timeout=20)
    return code == 0, "Headphones disconnected. The sound plays on the TV again." if code == 0 else \
        "Could not disconnect them."


def forget_headphones(mac):
    code, _, _ = _bt(["remove", mac], timeout=20)
    return code == 0, "Headphones forgotten." if code == 0 else "Could not forget them."


# --------------------------------------------------------------------------------------------
# Storage.

def space(path):
    """(free bytes, total bytes) or None."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


class CopyCancelled(Exception):
    pass


def copy_game(source, progress=None, cancel=None):
    """Copies a game (a folder, or a .zar or .exfat file) into LOCAL_GAMES, through a .part name so a stopped
    copy never looks like a game. progress(done, total) is called as it goes; cancel() returning
    True stops it (the part is removed). Returns the new path; raises OSError, or CopyCancelled."""
    name = os.path.basename(source.rstrip("/"))
    target = os.path.join(LOCAL_GAMES, name)
    if os.path.exists(target):
        raise OSError(f"{name} is already on the EmuFive disk.")
    total = os.path.getsize(source) if os.path.isfile(source) else (folder_size(source) or 0)
    os.makedirs(LOCAL_GAMES, exist_ok=True)
    free = space(LOCAL_GAMES)
    if free is not None and total + COPY_SPARE > free[0]:
        raise OSError(f"Not enough space: the game needs {size_text(total)}, and "
                      f"{size_text(max(0, free[0] - COPY_SPARE))} can be used on the EmuFive disk.")
    part = target + ".part"
    shutil.rmtree(part, ignore_errors=True)
    if os.path.isfile(part):
        os.remove(part)
    done = [0]

    def copy_file(src, dst):
        with open(src, "rb") as fin, open(dst, "wb") as fout:
            while True:
                if cancel is not None and cancel():
                    raise CopyCancelled()
                chunk = fin.read(4 * 1024 * 1024)
                if not chunk:
                    break
                fout.write(chunk)
                done[0] += len(chunk)
                if progress is not None:
                    progress(done[0], total)
        shutil.copystat(src, dst)

    try:
        if os.path.isfile(source):
            copy_file(source, part)
        else:
            for root, dirs, files in os.walk(source):
                dirs.sort()
                out = os.path.join(part, os.path.relpath(root, source))
                os.makedirs(out, exist_ok=True)
                for f in sorted(files):
                    copy_file(os.path.join(root, f), os.path.join(out, f))
        os.replace(part, target)
    except BaseException:
        if os.path.isdir(part):
            shutil.rmtree(part, ignore_errors=True)
        elif os.path.exists(part):
            os.remove(part)
        raise
    return target


def delete_local_game(path):
    """Deletes a game copied to the EmuFive disk (only from LOCAL_GAMES)."""
    real = os.path.realpath(path)
    if os.path.dirname(real) != os.path.realpath(LOCAL_GAMES):
        raise OSError("Only games copied to the EmuFive disk can be deleted here.")
    if real.lower().endswith(".exfat"):
        IMAGES.hold(5)
        admin("image", "drop", real)
    if os.path.isdir(real):
        shutil.rmtree(real)
    else:
        os.remove(real)


def mounted(path):
    try:
        with open("/proc/mounts") as f:
            return any(line.split()[1] == path for line in f if len(line.split()) > 1)
    except OSError:
        return False


def usb_label():
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 1 and parts[1] == USB_MOUNT:
                    code, out, _ = run(["lsblk", "-no", "LABEL", parts[0]], timeout=5)
                    return out.strip() or os.path.basename(parts[0])
    except OSError:
        pass
    return ""


def size_text(n):
    for unit, scale in (("TB", 1000 ** 4), ("GB", 1000 ** 3), ("MB", 1000 ** 2)):
        if n >= scale:
            value = n / scale
            return f"{value:.1f} {unit}" if value < 10 else f"{value:.0f} {unit}"
    return f"{n // 1000} KB"


# --------------------------------------------------------------------------------------------
# Saves: the games' saves copied to the USB drive (PS5-saves/<date>) and back. KytyPS5 keeps them
# in _SaveData (and trophies in _Trophies) in each profile's folder; ~/data is the games' /data.
# A backup has data/ and kytyps5/<the same folders>; older backups were only a copy of ~/data.

SAVES_DIR = USB_MOUNT + "/PS5-saves"
SAVE_FOLDERS = ("_SaveData", "_Trophies")
BACKUP_MARK = "emufive-saves.txt"


def save_parts():
    """(name in a backup, folder on the PS4) for every folder with saves, all profiles."""
    parts = [("data", DATA_DIR)]
    profiles = [""] + sorted(os.path.join("users", n) for n in _listdir(os.path.join(store.KYTY_WORK, "users")))
    for profile in profiles:
        for folder in SAVE_FOLDERS:
            relative = os.path.join(profile, folder)
            parts.append((os.path.join("kytyps5", relative), os.path.join(store.KYTY_WORK, relative)))
    return parts


def _listdir(path):
    try:
        return [n for n in os.listdir(path) if os.path.isdir(os.path.join(path, n))]
    except OSError:
        return []


def save_backups():
    return sorted(_listdir(SAVES_DIR), reverse=True)


AUTO_BACKUPS_KEPT = 5


def backup_saves(auto=False):
    """auto: the backup made when a game closes (Settings > Saves); only the newest few are kept."""
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first."
    name = time.strftime("%Y-%m-%d %H.%M.%S") + (" auto" if auto else "")
    if auto:
        for old in [n for n in save_backups() if n.endswith(" auto")][AUTO_BACKUPS_KEPT - 1:]:
            shutil.rmtree(os.path.join(SAVES_DIR, old), ignore_errors=True)
    target = os.path.join(SAVES_DIR, name)
    try:
        os.makedirs(target)
        for part, folder in save_parts():
            if os.path.isdir(folder):
                shutil.copytree(folder, os.path.join(target, part))
        with open(os.path.join(target, BACKUP_MARK), "w", encoding="utf-8") as f:
            f.write("EmuFive saves backup: data is ~/data, kytyps5 is ~/.kytyps5 (saves and trophies).\n")
    except (OSError, shutil.Error) as error:
        shutil.rmtree(target, ignore_errors=True)
        return False, f"Backup failed: {error}"
    return True, f"Saves backed up to PS5-saves/{name} on the USB drive."


# Compiled shaders shared between PS4s: a game's KytyPS5 shader store (TITLE.shaders, with "Keep
# compiled shaders") and Vulkan driver cache (TITLE.bin) copied to the USB drive (PS5-shaders/TITLE)
# and back. KytyPS5 checks both when it loads them (its version, the GPU and driver) and builds them
# again when they do not match, so a copy from another model or EmuFive version only costs the time.

SHADERS_SHARE_DIR = USB_MOUNT + "/PS5-shaders"
SHADER_FILES = (".shaders", ".bin")
_TITLE_ID = re.compile(r"\A[A-Z]{4}[0-9]{5}\Z")


def _shader_files(folder, title_id):
    return [title_id + ext for ext in SHADER_FILES if os.path.isfile(os.path.join(folder, title_id + ext))]


def _own_shaders(title_id):
    """{file name: path} of this game's compiled shaders on the PS4. A game that ran locked in
    (locked.py) has its own ones; the newest counts."""
    found = {}
    for folder in (os.path.join(store.KYTY_WORK, "_PipelineCache"), os.path.join(locked.CACHES, title_id, "pipelines")):
        for name in _shader_files(folder, title_id):
            path = os.path.join(folder, name)
            if name not in found or os.path.getmtime(path) > os.path.getmtime(found[name]):
                found[name] = path
    return found


def shader_status(title_id):
    """(size of this game's compiled shaders on the PS4, the same on the USB drive), in bytes."""
    share = os.path.join(SHADERS_SHARE_DIR, title_id)
    return (sum(map(os.path.getsize, _own_shaders(title_id).values())) if title_id else 0,
            sum(os.path.getsize(os.path.join(share, n)) for n in _shader_files(share, title_id))
            if title_id and mounted(USB_MOUNT) else 0)


def _saved_shaders(title_id):
    """Every file delete_shaders() removes: also the copy from before an import, and what the
    graphics driver kept for a locked game."""
    folder = os.path.join(store.KYTY_WORK, "_PipelineCache")
    paths = [os.path.join(folder, title_id + ext + end) for ext in SHADER_FILES for end in ("", ".before-import")]
    for top, _, names in os.walk(os.path.join(locked.CACHES, title_id)):
        paths += [os.path.join(top, name) for name in names]
    return [path for path in paths if os.path.isfile(path) and not os.path.islink(path)]


def saved_shaders_size(title_id):
    return sum(map(os.path.getsize, _saved_shaders(title_id))) if _TITLE_ID.match(title_id or "") else 0


def delete_shaders(title_id):
    """Deletes what is kept of a game's shaders on the PS4; the game makes them again."""
    if not _TITLE_ID.match(title_id or ""):
        return False, "This game has no compiled shaders yet. Play it first."
    try:
        for path in _saved_shaders(title_id):
            os.remove(path)
    except OSError as error:
        return False, f"The shaders could not be deleted: {error}"
    return True, "Compiled shaders deleted."


def export_shaders(title_id, title=""):
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first."
    files = _own_shaders(title_id)
    if not files:
        return False, "This game has no compiled shaders yet. Play it first."
    target = os.path.join(SHADERS_SHARE_DIR, title_id)
    try:
        os.makedirs(target, exist_ok=True)
        for name, path in files.items():
            shutil.copyfile(path, os.path.join(target, name + ".new"))
            os.replace(os.path.join(target, name + ".new"), os.path.join(target, name))
        with open(os.path.join(target, "info.txt"), "w", encoding="utf-8") as f:
            f.write(f"{title or title_id} ({title_id})\nCompiled shaders from EmuFive, "
                    f"{time.strftime('%Y-%m-%d')}. Import them on another PS4 from the game's OPTIONS.\n")
    except OSError as error:
        return False, f"Export failed: {error}"
    return True, f"Shaders exported to PS5-shaders/{title_id} on the USB drive."


def import_shaders(title_id):
    source = os.path.join(SHADERS_SHARE_DIR, title_id)
    names = _shader_files(source, title_id)
    if not names:
        return False, "This game's shaders are not on the USB drive."
    target = os.path.join(store.KYTY_WORK, "_PipelineCache")
    try:
        os.makedirs(target, exist_ok=True)
        for name in names:
            path = os.path.join(target, name)
            if os.path.isfile(path):
                os.replace(path, path + ".before-import")
            shutil.copyfile(os.path.join(source, name), path + ".new")
            os.replace(path + ".new", path)
    except OSError as error:
        return False, f"Import failed: {error}"
    return True, "Shaders imported. They are used the next time the game starts."


def shader_titles(folder):
    """Title IDs with compiled shaders: in _PipelineCache (files TITLE.ext) or PS5-shaders (folders)."""
    titles = set()
    if folder == SHADERS_SHARE_DIR:
        titles = {n for n in _listdir(folder) if _shader_files(os.path.join(folder, n), n)}
    else:
        try:
            for name in os.listdir(folder):
                title, ext = os.path.splitext(name)
                if ext in SHADER_FILES:
                    titles.add(title)
        except OSError:
            pass
    return sorted(titles)


def export_all_shaders():
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first."
    titles = sorted({*shader_titles(os.path.join(store.KYTY_WORK, "_PipelineCache")),
                     *(t for t in _listdir(locked.CACHES) if _own_shaders(t))})
    if not titles:
        return False, "No game has compiled shaders yet. Play a game first."
    for title in titles:
        ok, message = export_shaders(title)
        if not ok:
            return False, message
    return True, f"Shaders of {len(titles)} games exported to PS5-shaders on the USB drive."


def import_all_shaders():
    """Returns (ok, message, the title IDs imported)."""
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first.", []
    titles = shader_titles(SHADERS_SHARE_DIR)
    if not titles:
        return False, "There are no shaders in PS5-shaders on the USB drive.", []
    for title in titles:
        ok, message = import_shaders(title)
        if not ok:
            return False, message, []
    return True, f"Shaders of {len(titles)} games imported. They are used the next time each game starts.", titles


# What ps5-launch tells the player when a game has closed; the home screen shows it once.
AFTER_GAME_NOTE = os.path.join(RUNTIME, "ps5-after-game.txt")


def take_after_game_note():
    try:
        with open(AFTER_GAME_NOTE, encoding="utf-8") as f:
            text = f.read().strip()
        os.remove(AFTER_GAME_NOTE)
        return text
    except OSError:
        return ""


def failed_shader_count():
    """Shaders Mesa could not read in the last game (MESA_SPIRV_FAIL_DUMP_PATH)."""
    try:
        return sum(1 for n in os.listdir(FAILED_SHADERS) if n.endswith(".spv"))
    except OSError:
        return 0


# Pictures for games: PS5-covers/TITLE.png (or .jpg) on the USB drive, copied to COVERS_DIR. A cover
# there is shown in place of the game's own icon (and for games that have none).
COVERS_USB_DIR = USB_MOUNT + "/PS5-covers"
COVERS_DIR = os.path.join(store.CONFIG_DIR, "covers")
COVER_TYPES = (".png", ".jpg", ".jpeg")


def cover_file(title_id):
    for ext in COVER_TYPES:
        path = os.path.join(COVERS_DIR, title_id + ext)
        if title_id and os.path.isfile(path):
            return path
    return None


def import_covers():
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first."
    try:
        names = [n for n in os.listdir(COVERS_USB_DIR) if os.path.splitext(n)[1].lower() in COVER_TYPES]
    except OSError:
        names = []
    if not names:
        return False, "There are no pictures in PS5-covers on the USB drive. Name them by title ID, like PPSA09076.png."
    try:
        os.makedirs(COVERS_DIR, exist_ok=True)
        for name in names:
            title, ext = os.path.splitext(name)
            title = title.upper()
            for old in COVER_TYPES:   # One picture per game: the new one replaces any other type.
                if os.path.isfile(os.path.join(COVERS_DIR, title + old)):
                    os.remove(os.path.join(COVERS_DIR, title + old))
            shutil.copyfile(os.path.join(COVERS_USB_DIR, name), os.path.join(COVERS_DIR, title + ext.lower()))
    except OSError as error:
        return False, f"Import failed: {error}"
    return True, f"{len(names)} covers imported."


def remove_covers():
    shutil.rmtree(COVERS_DIR, ignore_errors=True)
    return True, "Your own covers were removed. Games show their own pictures again."


def restore_saves(name):
    source = os.path.join(SAVES_DIR, name)
    if not os.path.isdir(source):
        return False, "That backup is not on the USB drive any more."
    if os.path.isfile(os.path.join(source, BACKUP_MARK)):
        parts = [(os.path.join(source, part), folder) for part, folder in save_parts()
                 if os.path.isdir(os.path.join(source, part))]
        # Profiles in the backup that this PS4 does not have yet.
        for path in glob.glob(os.path.join(source, "kytyps5", "users", "*", "_*")):
            if os.path.basename(path) not in SAVE_FOLDERS:
                continue
            folder = os.path.join(store.KYTY_WORK, os.path.relpath(path, os.path.join(source, "kytyps5")))
            if (path, folder) not in parts:
                parts.append((path, folder))
    else:
        parts = [(source, DATA_DIR)]   # An older backup: a copy of ~/data.
    done = []
    try:
        for path, folder in parts:
            before = folder + ".before-restore"
            if os.path.isdir(before):
                shutil.rmtree(before)
            os.makedirs(os.path.dirname(folder), exist_ok=True)
            if os.path.isdir(folder):
                os.rename(folder, before)
            done.append((folder, before))
            shutil.copytree(path, folder)
    except (OSError, shutil.Error) as error:
        for folder, before in done:
            if os.path.isdir(before):
                shutil.rmtree(folder, ignore_errors=True)
                os.rename(before, folder)
        return False, f"Restore failed: {error}"
    return True, f"Saves restored from {name}. The ones before are kept as .before-restore folders."


# --------------------------------------------------------------------------------------------
# Logs.

def read_log(lines=400):
    try:
        with open(GAME_LOG, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()[-lines:]
    except OSError:
        return []


def clear_logs():
    """Empties the game log and removes the one from the run before."""
    try:
        if os.path.isfile(GAME_LOG):
            open(GAME_LOG, "w").close()
        if os.path.isfile(GAME_LOG + ".1"):
            os.remove(GAME_LOG + ".1")
        return True
    except OSError:
        return False


def copy_last_shaders(folder):
    """When the last game stopped inside the graphics driver, copies the shaders it was working on
    to folder/last-shaders. Returns how many files."""
    try:
        with open(os.path.join(LAST_SHADERS, "pipeline.txt"), encoding="utf-8") as f:
            if not f.read().startswith("building"):
                return 0
        target = os.path.join(folder, "last-shaders")
        shutil.copytree(LAST_SHADERS, target, dirs_exist_ok=True)
        return len(os.listdir(target))
    except OSError:
        return 0


def copy_logs_to_usb():
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first."
    target = os.path.join(USB_MOUNT, "PS5-logs", time.strftime("%Y-%m-%d %H.%M.%S"))
    copied = 0
    try:
        os.makedirs(target, exist_ok=True)
        for path in (GAME_LOG, GAME_LOG + ".1", os.path.expanduser("~/.ps5-session.log")):
            if os.path.isfile(path):
                shutil.copy(path, target)
                copied += 1
        if os.path.isdir(FAILED_SHADERS):
            for name in os.listdir(FAILED_SHADERS):
                shutil.copy(os.path.join(FAILED_SHADERS, name), target)
                copied += 1
        copied += copy_last_shaders(target)
    except OSError as error:
        return False, f"Copy failed: {error}"
    return True, f"{copied} log files copied to PS5-logs on the USB drive."


# --------------------------------------------------------------------------------------------
# System information.

def read_first(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.readline().strip()
    except OSError:
        return ""


def gpu_id():
    """The GPU's PCI device ID: 0x9924 on a PS4 Pro, 0x9923 on a Slim, 0x9920 on the original PS4."""
    # card0, not card0-HDMI-A-1 (a connector: its device is not the GPU).
    for path in sorted(glob.glob("/sys/class/drm/card[0-9]*/device/device")):
        if "-" not in os.path.basename(os.path.dirname(os.path.dirname(path))):
            return read_first(path).lower()
    return ""


def system_info():
    info = []
    model = "PS4"
    try:
        with open("/proc/cpuinfo") as f:
            cpu = f.read()
        cores = cpu.count("processor\t:")
    except OSError:
        cores = 0
    gpu = gpu_id()
    # Gladius is the Pro's GPU; Liverpool is in the original PS4 (0x9920) and the Slim (0x9923).
    model = {"0x9924": "PS4 Pro", "0x9923": "PS4 Slim", "0x9920": "PS4"}.get(gpu, "PS4")
    info.append(("Console", model + (f", {cores} CPU cores" if cores else "")))
    info.append(("KytyPS5", read_first("/opt/kytyps5/VERSION").replace("KytyPS5 ", "") or "unknown"))
    info.append(("EmuFive", update.installed()))
    info.append(("Linux", os.uname().release))
    addresses = ip_addresses()
    info.append(("IP address", ", ".join(a for _, a in addresses) or "not connected"))
    try:
        with open("/proc/uptime") as f:
            seconds = int(float(f.read().split()[0]))
        info.append(("Running for", f"{seconds // 3600} h {seconds % 3600 // 60} min"))
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/meminfo") as f:
            mem = {line.split(":")[0]: int(line.split()[1]) for line in f if line.split()}
        info.append(("Memory", f"{mem.get('MemAvailable', 0) // 1024} MB free of {mem.get('MemTotal', 0) // 1024} MB"))
    except (OSError, ValueError, IndexError):
        pass
    info.append(("Host name", socket.gethostname()))
    return info


# --------------------------------------------------------------------------------------------
# Temperature, fan and CPU load.

_cpu_sample = [None]


def set_fan_target(degrees):
    """The temperature above which the fan speeds up; 0: the console's own."""
    code, _, err = admin("fan", str(degrees) if degrees else "default")
    return code == 0, err.strip()


def _read_int(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def sensors():
    """{"console": °C, "cpu": °C, "fan": rpm, "load": percent} (each may be missing)."""
    found = {}
    for hwmon in glob.glob("/sys/class/hwmon/hwmon*"):
        name = read_first(os.path.join(hwmon, "name"))
        temp = _read_int(os.path.join(hwmon, "temp1_input"))
        if name == "ps4_fan":
            if temp is not None:
                found["console"] = temp / 1000
            fan = _read_int(os.path.join(hwmon, "fan1_input"))
            if fan is not None:
                found["fan"] = fan
        elif name == "k10temp" and temp is not None:
            found["cpu"] = temp / 1000
    try:
        with open("/proc/stat") as f:
            values = [int(v) for v in f.readline().split()[1:]]
        idle, total = values[3] + values[4], sum(values)
        before = _cpu_sample[0]
        _cpu_sample[0] = (idle, total)
        if before is not None and total > before[1]:
            found["load"] = int(round(100 * (1 - (idle - before[0]) / (total - before[1]))))
    except (OSError, ValueError, IndexError):
        pass
    return found


# --------------------------------------------------------------------------------------------
# Screenshots: PS5-screenshots on the USB drive, or ~/Screenshots without one.

LOCAL_SHOTS = os.path.expanduser("~/Screenshots")
USB_SHOTS = USB_MOUNT + "/PS5-screenshots"


def screenshot_dir():
    return USB_SHOTS if mounted(USB_MOUNT) else LOCAL_SHOTS


def screenshots():
    """Newest first: [path]."""
    found = []
    for folder in (USB_SHOTS, LOCAL_SHOTS):
        found += glob.glob(os.path.join(folder, "**", "*.png"), recursive=True)
    return sorted(found, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)


def delete_screenshot(path):
    try:
        os.remove(path)
    except OSError:
        return False
    if is_video(path):
        try:
            os.remove(video_thumb(path))
        except OSError:
            pass
    return True


# Video clips (PS + Triangle, ps5-record): ~/Videos, or PS5-videos on the USB drive when Settings >
# Storage says so (and one is plugged in). Each clip has a hidden thumbnail beside it.

LOCAL_VIDEOS = os.path.expanduser("~/Videos")
USB_VIDEOS = USB_MOUNT + "/PS5-videos"
VIDEO_EXTENSIONS = (".mp4",)


def is_video(path):
    return path.lower().endswith(VIDEO_EXTENSIONS)


def video_thumb(path):
    folder, name = os.path.split(path)
    return os.path.join(folder, "." + os.path.splitext(name)[0] + ".jpg")


def video_dir(location):
    """Where new clips go: (folder, on the USB drive). `location` is "internal" or "usb"; without a
    USB drive they go to the PS4 anyway."""
    if location == "usb" and mounted(USB_MOUNT):
        return USB_VIDEOS, True
    return LOCAL_VIDEOS, False


def videos():
    found = []
    for folder in (USB_VIDEOS, LOCAL_VIDEOS):
        for ext in VIDEO_EXTENSIONS:
            found += glob.glob(os.path.join(folder, "**", "*" + ext), recursive=True)
    return found


def media_files():
    """Screenshots and clips, newest first: [path]."""
    found = screenshots() + videos()
    return sorted(found, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)


def video_seconds(path):
    """A clip's length in seconds (ffprobe), or None."""
    code, out, _ = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                        "default=nw=1:nk=1", path], timeout=10)
    try:
        return float(out.strip()) if code == 0 else None
    except ValueError:
        return None


# --------------------------------------------------------------------------------------------
# A game's details for its menu, from sce_sys/param.json.

REGIONS = {"UP": "Americas", "EP": "Europe", "JP": "Japan", "HP": "Asia", "KP": "Korea", "IP": "Internal"}


def system_version(value):
    """0x1360000000000000 -> 13.60."""
    try:
        number = int(str(value), 16) if str(value).lower().startswith("0x") else int(value)
    except (TypeError, ValueError):
        return ""
    text = f"{number:016x}"
    return f"{int(text[0:2])}.{text[2:4]}" if number else ""


def game_details(game):
    """[(label, value)] that the game's param.json has."""
    try:
        with open(os.path.join(game.sys_dir, "param.json"), encoding="utf-8") as f:
            param = json.load(f)
    except (OSError, ValueError):
        param = {}
    rows = [("Title", game.title), ("Title ID", game.title_id)]
    content = str(param.get("contentId", ""))
    rows.append(("Content ID", content))
    if content[:2] in REGIONS:
        rows.append(("Region", REGIONS[content[:2]]))
    if content[2:6].isdigit():
        rows.append(("Publisher code", content[:6]))
    rows.append(("Version", str(param.get("contentVersion", ""))))
    rows.append(("Master version", str(param.get("masterVersion", ""))))
    age = param.get("ageLevel", {})
    if isinstance(age, dict) and age:
        level = age.get("US", age.get("default"))
        if level is not None:
            rows.append(("Age rating", f"{level}+"))
    rows.append(("Needs system software", system_version(param.get("requiredSystemSoftwareVersion"))))
    rows.append(("Made with SDK", system_version(param.get("sdkVersion"))))
    created = (param.get("pubtools") or {}).get("creationDate", "") if isinstance(param.get("pubtools"), dict) else ""
    rows.append(("Package made", str(created)[:10]))
    rows.append(("DRM", str(param.get("applicationDrmType", "")).capitalize()))
    trophies = os.path.join(game.path, "sce_sys", "trophy2")
    rows.append(("Trophies", "Yes" if os.path.isdir(trophies) else "No"))
    rows.append(("Location", game.source_name))
    rows.append(("Folder", game.path))
    return [(label, value) for label, value in rows if value]


def folder_size(path):
    """Bytes in a folder (du), or None. Slow for a big game: call it off the main thread."""
    code, out, _ = run(["du", "-sb", path], timeout=120)
    try:
        return int(out.split()[0]) if code == 0 else None
    except (ValueError, IndexError):
        return None


# --------------------------------------------------------------------------------------------
# Trophies: the names, details and icons are in the game's sce_sys/trophy2/trophyNN.ucp, and what
# was earned in KytyPS5's ~/.kytyps5/_Trophies/<title ID>/trophies_<user>_<NN>.json.

LOCALES = ["ja-JP", "en-US", "fr-FR", "es-ES", "de-DE", "it-IT", "nl-NL", "pt-PT", "ru-RU", "ko-KR",
           "zh-Hant", "zh-Hans", "fi-FI", "sv-SE", "da-DK", "no-NO", "pl-PL", "pt-BR", "en-GB", "tr-TR",
           "es-419", "ar-AE", "fr-CA", "cs-CZ", "hu-HU", "el-GR", "ro-RO", "th-TH", "vi-VN", "id-ID"]
TROPHY_GRADES = {"P": "platinum", "G": "gold", "S": "silver", "B": "bronze"}


def _ucp_files(path):
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 0x40 or int.from_bytes(data[:4], "big") != 0xb228c60a:
        return {}
    count, toc = int.from_bytes(data[0x10:0x14], "big"), int.from_bytes(data[0x14:0x18], "big")
    files = {}
    for i in range(min(count, 4096)):
        entry = toc + 0x20 + i * 0x40
        name = data[entry:entry + 0x20].split(b"\0")[0].decode(errors="replace")
        offset = int.from_bytes(data[entry + 0x20:entry + 0x28], "big")
        length = int.from_bytes(data[entry + 0x28:entry + 0x30], "big")
        files[name] = data[offset:offset + length]
    return files


def trophies(game_path, title_id, language=1, profile_id=store.FIRST_PROFILE):
    """(title, [trophy]) for a game, or (None, []) when it has none. A trophy is a dict: id, name,
    detail, grade, hidden, earned, when (a datetime or None) and icon (PNG bytes or None). Earned
    means earned by this profile."""
    import datetime
    folder = os.path.join(game_path, "sce_sys", "trophy2")
    packages = sorted(glob.glob(os.path.join(folder, "trophy*.ucp")))
    if not packages:
        return None, []
    earned = {}
    unlocks = os.path.join(store.work_dir(profile_id), "_Trophies", title_id)
    for unlock_file in glob.glob(os.path.join(unlocks, f"trophies_{profile_id}_*.json")):
        data = store.read_json(unlock_file)
        when = data.get("unlockedAt") if isinstance(data.get("unlockedAt"), dict) else {}
        for tid in data.get("unlockedTrophies", []):
            try:
                tick = int(when.get(str(tid), 0))
                stamp = datetime.datetime(1, 1, 1) + datetime.timedelta(microseconds=tick) if tick else None
            except (ValueError, OverflowError, TypeError):
                stamp = None
            earned[int(tid)] = stamp
    try:
        files = _ucp_files(packages[0])
        conf = json.loads(files["tropconf.json"])
    except (OSError, KeyError, ValueError):
        return None, []
    locale = LOCALES[language] if 0 <= language < len(LOCALES) else "en-US"
    meta_raw = files.get(f"tropmeta_{locale}.json") or files.get(f"tropmeta_{conf.get('defaultLanguage', 'en-US')}.json")
    try:
        meta = json.loads(meta_raw)["metadata"] if meta_raw else {}
    except (ValueError, KeyError):
        meta = {}
    texts = {}
    for item in meta.get("trophyMetadata", []):
        try:
            texts[int(item["id"])] = item
        except (KeyError, ValueError, TypeError):
            pass
    title = (meta.get("titleMetadata") or {}).get("name")
    result = []
    for item in conf.get("trophies", []):
        try:
            tid = int(item["id"])
        except (KeyError, ValueError, TypeError):
            continue
        text = texts.get(tid, {})
        result.append({"id": tid, "name": text.get("name", f"Trophy {tid}"), "detail": text.get("detail", ""),
                       "grade": TROPHY_GRADES.get(item.get("grade", "B"), "bronze"),
                       "hidden": bool(item.get("hidden")), "earned": tid in earned, "when": earned.get(tid),
                       "icon": files.get(f"trop{tid:04d}.png")})
    return title, result


def play_time_text(seconds):
    seconds = int(seconds or 0)
    if seconds < 60:
        return "less than a minute" if seconds else "not played yet"
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


# --------------------------------------------------------------------------------------------
# Settings: back up to the USB drive, or reset.

def backup_settings():
    if not mounted(USB_MOUNT):
        return False, "Plug in a USB drive first."
    target = os.path.join(USB_MOUNT, "PS5-settings", time.strftime("%Y-%m-%d %H.%M.%S"))
    try:
        shutil.copytree(store.CONFIG_DIR, target)
    except (OSError, shutil.Error) as error:
        return False, f"Backup failed: {error}"
    return True, f"Settings backed up to PS5-settings/{os.path.basename(target)} on the USB drive."


def reset_settings():
    """Settings and the PC share back to their defaults. Game saves, play time, favorites and
    Wi-Fi networks are kept."""
    for path in (store.SETTINGS_FILE, PC_SETTINGS, store.AVATAR_FILE, store.BACKGROUND_FILE):
        try:
            os.remove(path)
        except OSError:
            pass
    return True, "All settings are back to their defaults."


# --------------------------------------------------------------------------------------------
# Root things, through ps5-admin.

def ssh_enabled():
    code, out, _ = run(["systemctl", "is-enabled", "ssh"], timeout=8)
    return out.strip() == "enabled"


def set_ssh(on):
    code, out, err = admin("ssh", "on" if on else "off")
    return code == 0, (err or out).strip()


def timezones():
    code, out, _ = run(["timedatectl", "list-timezones"], timeout=10)
    zones = [z for z in out.splitlines() if z.strip()] if code == 0 else []
    return zones or ["UTC"]


def current_timezone():
    try:
        link = os.readlink("/etc/localtime")
        return link.split("zoneinfo/", 1)[1]
    except (OSError, IndexError):
        return "UTC"


def time_automatic():
    """True when the time comes from the internet (systemd-timesyncd)."""
    code, out, _ = run(["timedatectl", "show", "-p", "NTP", "--value"], timeout=5)
    return code != 0 or out.strip() == "yes"


def set_time_automatic(on):
    code, out, err = admin("ntp", "on" if on else "off")
    return code == 0, (err or out).strip()


def set_time(when):
    """Sets the date and time by hand: `when` is a datetime (local time)."""
    code, out, err = admin("settime", when.strftime("%Y-%m-%d %H:%M"))
    return code == 0, (err or out).strip()


def set_timezone(zone):
    code, out, err = admin("timezone", zone)
    if code == 0:
        os.environ["TZ"] = ":/usr/share/zoneinfo/" + zone
        time.tzset()
    return code == 0, (err or out).strip()


def eject_usb():
    IMAGES.hold(15)
    code, out, err = admin("eject")
    return code == 0, (err or out).strip() or ("You can unplug the USB drive." if code == 0 else "")


def reboot():
    return admin("reboot")


def update_admin(action):
    """Starts an EmuFive update or roll back (ps5-update in the background); "watch" starts
    nothing (one is running already). Returns (ok, message)."""
    if action == "watch":
        return True, ""
    code, out, err = admin(action)
    return code == 0, (err or out).strip()


def set_lightbar(rgb):
    """The light bar of the connected controllers (on the home screen; games get --controller-color)."""
    code, out, err = admin("lightbar", *[str(v) for v in rgb])
    return code == 0


def pair_mode():
    code, out, err = admin("pair")
    return code == 0


def disconnect_controller(mac):
    code, out, err = admin("disconnect", mac)
    return code == 0


def forget_controller(mac):
    code, out, err = admin("forget", mac)
    return code == 0


def change_password(current, new):
    """Changes the ps5 user's password with passwd (it checks the current one). (ok, message)"""
    import pty
    import select
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["LC_ALL"] = "C"
        try:
            os.execvp("passwd", ["passwd"])
        finally:
            os._exit(127)
    answers = [current, new, new]
    output = ""
    # Only what passwd printed after the last answer can be a new prompt. Looking at all
    # of the output answered the line break after "Current password:" as if it were the
    # next prompt: the new password went out early, passwd showed it, and "Retype new
    # password" got no answer, so the password was never changed.
    since_answer = ""
    deadline = time.time() + 20
    try:
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if fd in ready:
                try:
                    chunk = os.read(fd, 1024).decode(errors="replace")
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
                since_answer += chunk
                if since_answer.rstrip().lower().endswith("password:") and answers:
                    os.write(fd, (answers.pop(0) + "\n").encode())
                    output += "\n"
                    since_answer = ""
            elif not answers:
                pid_done, _ = os.waitpid(pid, os.WNOHANG)
                if pid_done:
                    pid = 0
                    break
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    status = 1
    if pid:
        try:
            _, raw = os.waitpid(pid, 0)
            status = os.waitstatus_to_exitcode(raw)
        except ChildProcessError:
            pass
    else:
        status = 0 if "successfully" in output.lower() else 1
    if status == 0 or "successfully" in output.lower():
        return True, "Password changed. Use it for SSH and sudo."
    lower = output.lower()
    if "authentication token manipulation" in lower or "authentication failure" in lower:
        return False, "The current password is wrong."
    for hint in ("too short", "longer password", "too simple", "palindrome", "same as", "too similar", "dictionary"):
        if hint in lower:
            return False, "The new password is too simple or too short. Try a longer one."
    # Never show a line that holds one of the passwords (passwd echoes what it did not ask for).
    lines = [l.strip() for l in output.splitlines() if l.strip() and "password" not in l.lower()
             and not (current and current in l) and not (new and new in l)]
    return False, lines[-1] if lines else "The password was not changed."


def password_is_default():
    """True while the ps5 user's password is still the published one (checked by ps5-admin)."""
    code, out, _ = admin("default-password", timeout=10)
    return code == 0 and out.strip() == "yes"


# --------------------------------------------------------------------------------------------
# Sharing a screenshot with a phone: a small web server for one picture, only while the Share
# screen is open. Its address has a random part, so nobody on the network can guess it.

SHARE_PORTS = (8642, 8643, 8644)


class ShareServer:
    def __init__(self, path, page_title="Screenshot", download="Download", accent=(124, 110, 255), palette=None):
        import secrets
        self.path = path
        # A clip: the page plays it; its thumbnail stands for the picture.
        self.video = is_video(path)
        self.picture = video_thumb(path) if self.video else path
        self.accent = accent
        # Two colors of the screenshot itself (vivid, deep) for the card's glow and border.
        self.palette = palette or ((124, 110, 255), (20, 18, 46))
        self.token = secrets.token_urlsafe(9)
        self.page_title = page_title
        self.download = download
        self.server = None
        self.url = None

    def start(self):
        """The address to open, or None when the PS4 has no network address or no free port."""
        import http.server
        addresses = ip_addresses()
        if not addresses:
            return None
        share = self
        name = os.path.basename(self.path)

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, code, body, kind):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path in (f"/{share.token}", f"/{share.token}/"):
                    self.send(200, share.page(name).encode("utf-8"), "text/html; charset=utf-8")
                elif self.path == f"/{share.token}/picture.png":
                    try:
                        with open(share.picture, "rb") as f:
                            data = f.read()
                    except OSError:
                        self.send(404, b"Gone", "text/plain")
                        return
                    self.send(200, data, "image/jpeg" if share.video else "image/png")
                elif share.video and self.path == f"/{share.token}/video.mp4":
                    self.send_video()
                else:
                    self.send(404, b"Not found", "text/plain")

            def send_video(self):
                """The clip, with byte ranges (phones' players ask for them)."""
                try:
                    f = open(share.path, "rb")
                except OSError:
                    self.send(404, b"Gone", "text/plain")
                    return
                with f:
                    size = os.fstat(f.fileno()).st_size
                    start, end = 0, size - 1
                    wanted = self.headers.get("Range", "")
                    if wanted.startswith("bytes="):
                        first, _, last = wanted[6:].split(",")[0].partition("-")
                        try:
                            if first:
                                start = int(first)
                                end = min(int(last), size - 1) if last else size - 1
                            elif last:
                                start = max(0, size - int(last))
                        except ValueError:
                            start, end = 0, size - 1
                        if start > end or start >= size:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.end_headers()
                            return
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    else:
                        self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.end_headers()
                    f.seek(start)
                    left = end - start + 1
                    try:
                        while left > 0:
                            chunk = f.read(min(left, 1 << 20))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            left -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

        for port in SHARE_PORTS:
            try:
                self.server = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
                break
            except OSError:
                self.server = None
        if self.server is None:
            return None
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://{addresses[0][1]}:{self.server.server_address[1]}/{self.token}/"
        return self.url

    def page(self, name):
        """The phone's page: the picture in a card lit by its own colors (a blurred copy glows
        behind it, the border and shadow use its two main colors), and a Download button with a
        slowly breathing glow."""
        import html
        title, download, file = html.escape(self.page_title), html.escape(self.download), html.escape(name)
        if self.video:
            media = ('<video src="video.mp4" poster="picture.png" controls playsinline preload="metadata">'
                     '</video>')
            target = "video.mp4"
        else:
            media, target = f'<img src="picture.png" alt="{title}">', "picture.png"
        (vr, vg, vb), (dr, dg, db) = self.palette
        # The button takes the picture's vivid color too; dark text when that color is light.
        r, g, b = vr, vg, vb
        light = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 > 0.6
        ink = "#14122a" if light else "#fff"
        return f"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="rgb({dr},{dg},{db})"><title>{title}</title>
<style>
:root {{
  --accent: rgb({r},{g},{b}); --glow: rgba({r},{g},{b},.55);
  --vivid: rgb({vr},{vg},{vb}); --vivid-soft: rgba({vr},{vg},{vb},.45); --deep: rgb({dr},{dg},{db});
}}
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; min-height: 100%; overflow-x: hidden; }}
body {{
  background:
    radial-gradient(90% 60% at 50% 0%, rgba({vr},{vg},{vb},.35), transparent 70%),
    radial-gradient(80% 60% at 50% 100%, rgba({dr},{dg},{db},.9), transparent 70%),
    linear-gradient(180deg, #0d0b1c, rgb({dr // 2},{dg // 2},{db // 2}));
  color: #fff; font-family: -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
  display: flex; justify-content: center;
  padding: max(22px, env(safe-area-inset-top)) max(18px, env(safe-area-inset-right))
           max(30px, env(safe-area-inset-bottom)) max(18px, env(safe-area-inset-left));
}}
main {{ width: 100%; max-width: 720px; display: flex; flex-direction: column; gap: 22px; }}
h1 {{ font-size: 1.15rem; font-weight: 600; margin: 4px 2px 0; opacity: .9; letter-spacing: .01em; }}
.stage {{ position: relative; }}
.stage::before {{
  content: ""; position: absolute; inset: -6% -4%; border-radius: 40px; z-index: 0;
  background: url("picture.png") center / cover; filter: blur(38px) saturate(1.7); opacity: .7;
}}
.card {{
  position: relative; z-index: 1; border-radius: 22px; padding: 2px;
  background: linear-gradient(135deg, rgba(255,255,255,.55), var(--vivid) 30%, var(--deep) 70%,
                              rgba(255,255,255,.25));
  box-shadow: 0 24px 60px -12px var(--vivid-soft), 0 10px 30px rgba(0,0,0,.55);
}}
.card .frame {{ position: relative; border-radius: 20px; overflow: hidden; background: #000; }}
.card img, .card video {{ display: block; width: 100%; height: auto; }}
.card .frame::after {{
  content: ""; position: absolute; inset: 0; pointer-events: none;
  background: linear-gradient(125deg, rgba(255,255,255,.22) 0%, rgba(255,255,255,.06) 22%,
                              transparent 40%);
}}
.download {{
  display: flex; align-items: center; justify-content: center; gap: 10px;
  width: 100%; min-height: 56px; padding: 16px 24px; border-radius: 999px;
  background: linear-gradient(135deg, rgba(255,255,255,.18), transparent 55%), var(--accent);
  color: {ink}; font-size: 1.1rem; font-weight: 700;
  text-decoration: none; letter-spacing: .02em; -webkit-tap-highlight-color: transparent;
  animation: breathe 2.6s ease-in-out infinite;
  transition: transform .15s ease;
}}
.download:active {{ transform: scale(.97); }}
.download svg {{ width: 22px; height: 22px; }}
@keyframes breathe {{
  0%, 100% {{ box-shadow: 0 0 0 0 var(--glow), 0 6px 18px rgba(0,0,0,.35); filter: brightness(1); }}
  50% {{ box-shadow: 0 0 0 10px rgba({r},{g},{b},0), 0 0 28px 6px var(--glow); filter: brightness(1.12); }}
}}
@media (prefers-reduced-motion: reduce) {{ .download {{ animation: none; }} }}
.name {{ text-align: center; font-size: .85rem; opacity: .55; word-break: break-all; margin: 0; }}
@media (min-width: 700px) {{ .download {{ width: auto; align-self: center; padding: 16px 56px; }} }}
</style></head>
<body><main>
<h1>{title}</h1>
<div class="stage"><div class="card"><div class="frame">{media}</div></div></div>
<a class="download" href="{target}" download="{file}">
<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"
stroke-linejoin="round" aria-hidden="true"><path d="M12 4v11"/><path d="m6.5 10.5 5.5 5.5 5.5-5.5"/>
<path d="M5 20h14"/></svg>{download}</a>
<p class="name">{file}</p>
</main></body></html>"""

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
