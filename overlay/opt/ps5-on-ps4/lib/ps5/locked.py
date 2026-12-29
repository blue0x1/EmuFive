# Copyright (C) 2026 Chokri Hammedi (blue0x1) <https://github.com/blue0x1>
"""Runs a game with cheats in a locked box (bubblewrap, bwrap).

A cheat is program code that KytyPS5 runs with the game, so a bad cheat file could do whatever the
ps5 user can: run commands, read passwords and keys, change EmuFive, send files away. No check of a
cheat's bytes can rule that out (code can make other code), so the game itself is shut in. It has:
  - no programs to run (no shell, no sudo), no way to start another process, no rights to gain,
  - none of the user's files but this game (read only) and its own saves and trophies; its shader
    caches are its own too (CACHES), as another game, not locked, would read shared ones,
  - no internet and no local network: its network is an empty one of its own (games may open
    connections, some crash when they can't, but none leads out),
  - no way to other programs: it does not see them, and the system's message buses are not there,
  - of the devices only the graphics and the controllers: no keyboard, no drive.
The screen and the sound are programs outside, so ps5-session turns off what could start a command
there: the window manager's key shortcuts (one opens a terminal), and modules in the sound server
(pipewire-pulse.conf.d/50-emufive.conf). It then leaves READY; without it no game is locked.
Cheats are only used in a locked game. What stays possible: a bad cheat can crash the game, spoil
this game's saves, and use the screen and controllers as the game does."""

import errno
import json
import os
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import time

BWRAP = "/usr/bin/bwrap"
READY = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "ps5-lock-ready")
CACHES = os.path.expanduser("~/.cache/ps5-on-ps4/locked")   # TITLE/pipelines and TITLE/cache.
_TITLE_ID = re.compile(r"\A[A-Z]{4}[0-9]{5}\Z")
# What stays of the environment: how KytyPS5, the graphics driver and SDL are set up.
_ENVIRONMENT = re.compile(r"\A(?:KYTY_.*|RADV_.*|MESA_.*|SDL_.*|AMD_.*|VK_.*|DISPLAY|XAUTHORITY|HOME|USER|LOGNAME|"
                          r"LANG|LC_.*|TZ|XDG_RUNTIME_DIR|PULSE_SERVER|PULSE_LATENCY_MSEC|PIPEWIRE_LATENCY)\Z")
_ETC = ("ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime", "timezone", "fonts", "drirc", "vulkan", "alsa",
        "asound.conf", "pulse", "pipewire", "machine-id", "passwd", "group", "nsswitch.conf", "glvnd")


# System calls ---------------------------------------------------------------------------------

_ALLOW, _KILL, _ERRNO = 0x7fff0000, 0x80000000, 0x00050000
# The screen and the sound; the game's own, empty network; controllers being connected.
_SOCKETS = (1, 2, 10, 16)           # AF_UNIX, AF_INET, AF_INET6, AF_NETLINK
_NEW_NAMESPACES = 0x7e020080        # clone() flags that make namespaces (new "users" with more rights).
_THREAD = 0x00010000                # clone() for a thread, not a new process.
_DENIED = {
    57: "fork", 58: "vfork",
    101: "ptrace", 155: "pivot_root", 161: "chroot", 163: "acct", 165: "mount", 166: "umount2", 167: "swapon",
    168: "swapoff", 169: "reboot", 172: "iopl", 173: "ioperm", 175: "init_module", 176: "delete_module",
    246: "kexec_load", 248: "add_key", 249: "request_key", 250: "keyctl", 272: "unshare", 298: "perf_event_open",
    304: "open_by_handle_at", 308: "setns", 313: "finit_module", 320: "kexec_file_load", 321: "bpf",
    323: "userfaultfd", 425: "io_uring_setup", 426: "io_uring_enter", 427: "io_uring_register", 428: "open_tree",
    429: "move_mount", 430: "fsopen", 431: "fsconfig", 432: "fsmount", 433: "fspick", 442: "mount_setattr",
}


def seccomp_filter():
    """The system calls a locked game may make, as a program for the kernel (classic BPF)."""
    code = []

    def add(op, k, jt=0, jf=0):
        code.append(struct.pack("<HBBI", op, jt, jf, k))

    load, equal, at_least, any_bit, answer = 0x20, 0x15, 0x35, 0x45, 0x06
    no = _ERRNO | errno.EPERM
    add(load, 4)                                    # The architecture: 64-bit only, no int 0x80.
    add(equal, 0xc000003e, 1, 0)
    add(answer, _KILL)
    add(load, 0)                                    # The number of the call.
    add(at_least, 0x40000000, 0, 1)                 # The other ("x32") numbers.
    add(answer, no)
    for number in sorted(_DENIED):
        add(equal, number, 0, 1)
        add(answer, no)
    add(equal, 435, 0, 1)                           # clone3: its flags can't be seen here; libc then uses clone.
    add(answer, _ERRNO | errno.ENOSYS)
    add(equal, 56, 0, 5)                            # clone: threads only.
    add(load, 16)
    add(any_bit, _NEW_NAMESPACES, 1, 0)
    add(any_bit, _THREAD, 1, 0)
    add(answer, no)
    add(answer, _ALLOW)
    for number in (41, 53):                         # socket, socketpair
        add(equal, number, 0, len(_SOCKETS) + 3)
        add(load, 16)
        for i, family in enumerate(_SOCKETS):
            add(equal, family, len(_SOCKETS) - i, 0)
        add(answer, _ERRNO | errno.EAFNOSUPPORT)
        add(answer, _ALLOW)
    add(equal, 16, 0, 5)                            # ioctl: nothing typed into a terminal.
    add(load, 24)
    add(equal, 0x5412, 1, 0)                        # TIOCSTI
    add(equal, 0x541c, 0, 1)                        # TIOCLINUX
    add(answer, no)
    add(answer, _ALLOW)
    add(answer, _ALLOW)
    return b"".join(code)


# The box --------------------------------------------------------------------------------------

def possible(game):
    """None when this game can be locked, else why not."""
    if not os.access(BWRAP, os.X_OK):
        return "bwrap is missing"
    if not _TITLE_ID.match(game.title_id or ""):
        return "the game has no title ID"
    if not os.path.exists(READY):
        return "the PS4 was not restarted since the update"
    return None


def _is_controller(folder):
    """Whether an input device (its folder in /sys) belongs to a controller, as udev found."""
    try:
        with open(os.path.join(folder, "dev")) as f:
            number = f.read().strip()
        with open(f"/run/udev/data/c{number}") as f:
            text = f.read()
    except OSError:
        return False
    return "ID_INPUT_JOYSTICK=1" in text or "ID_INPUT_ACCELEROMETER=1" in text


def _game_device(path):
    """Whether a device of /dev is one a game needs."""
    name = os.path.basename(path)
    if path in ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom", "/dev/tty", "/dev/ntsync"):
        return True
    # Both halves of the graphics chip. Without cardN the driver takes the screen for another chip's
    # and the TV shows a scrambled picture. X holds the screen: a game can't change it through cardN.
    if path.startswith(("/dev/dri/renderD", "/dev/dri/card")):
        return True
    if path.startswith("/dev/input/"):
        return _is_controller("/sys/class/input/" + name)
    if name.startswith("hidraw"):
        inputs = f"/sys/class/hidraw/{name}/device/input"
        try:
            return any(_is_controller(os.path.join(inputs, i, e)) for i in os.listdir(inputs)
                       for e in os.listdir(os.path.join(inputs, i)) if e.startswith("event"))
        except OSError:
            return False
    return False


def _other_devices():
    """The devices the ps5 user could open but a game does not need. (All of /dev stays bound, so
    a controller that is connected again during the game still shows up.)"""
    found = []
    for folder, folders, names in os.walk("/dev"):
        folders[:] = [n for n in folders if os.path.join(folder, n) not in ("/dev/pts", "/dev/shm", "/dev/mqueue")]
        for name in names:
            path = os.path.join(folder, name)
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                continue
            if (stat.S_ISCHR(mode) or stat.S_ISBLK(mode)) and not _game_device(path) \
                    and (os.access(path, os.R_OK) or os.access(path, os.W_OK)):
                found.append(path)
    return found


def remove_links(folders):
    """After the game: links (or pipes) it left in its folders. Saves and logs are copied later,
    outside the box, and must not lead to other files."""
    for top in folders:
        for folder, inside, names in os.walk(top):
            for name in inside + names:
                path = os.path.join(folder, name)
                try:
                    mode = os.lstat(path).st_mode
                    if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
                        os.remove(path)
                        print("locked: removed the link " + repr(path), flush=True)
                except OSError:
                    pass


def _own_folders(game, work):
    """{folder: where a locked game sees it} for the folders it writes to."""
    folders = {path: path for path in (os.path.join(work, folder, game.title_id) for folder in
                                       ("_SaveData", "_TempData", "_DownloadData", "_Trophies"))}
    folders[os.path.join(CACHES, game.title_id, "pipelines")] = os.path.join(work, "_PipelineCache")
    folders[os.path.join(CACHES, game.title_id, "cache")] = os.path.expanduser("~/.cache")
    return folders


def _copy_pipelines(game, work):
    """The game's compiled shaders from when it ran without the box, or newer ones from USB."""
    own = os.path.join(CACHES, game.title_id, "pipelines")
    for ending in (".bin", ".shaders"):
        source = os.path.join(work, "_PipelineCache", game.title_id + ending)
        target = os.path.join(own, game.title_id + ending)
        try:
            if not os.path.exists(target) or os.path.getmtime(source) > os.path.getmtime(target):
                shutil.copyfile(source, target + ".new")
                os.replace(target + ".new", target)
        except OSError:
            pass        # None yet: the game makes them.


def box(game, work, read=(), write=(), environment=None):
    """bwrap's arguments. `work`: KytyPS5's folder of the profile; `read`, `write`: more files and
    folders the game needs."""
    environment = os.environ if environment is None else environment
    home = os.path.expanduser("~")
    runtime = environment.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    args = ["--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-net", "--unshare-uts", "--unshare-cgroup-try",
            "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv"]
    for name, value in environment.items():
        if _ENVIRONMENT.match(name):
            args += ["--setenv", name, value]
    # The system: libraries and their data, no programs (/usr/bin, /usr/sbin).
    for path in ("/usr/lib", "/usr/lib64", "/usr/share", "/opt/kytyps5", "/opt/ps4-mesa", "/sys", "/run/udev"):
        args += ["--ro-bind-try", path, path]
    for name in ("lib", "lib64"):
        if os.path.islink("/" + name):
            args += ["--symlink", os.readlink("/" + name), "/" + name]
        else:
            args += ["--ro-bind-try", "/" + name, "/" + name]
    for name in _ETC:
        args += ["--ro-bind-try", "/etc/" + name, "/etc/" + name]
    args += ["--proc", "/proc", "--dev-bind", "/dev", "/dev"]
    for path in ("/dev/shm", "/dev/pts", "/dev/mqueue"):
        if os.path.isdir(path):
            args += ["--tmpfs", path]
    for path in _other_devices():
        args += ["--ro-bind", "/dev/null", path]    # Bound like this, not even /dev/null opens.
    args += ["--tmpfs", "/tmp", "--tmpfs", home, "--tmpfs", runtime]
    # The screen and the sound.
    args += ["--ro-bind-try", "/tmp/.X11-unix", "/tmp/.X11-unix"]
    if environment.get("XAUTHORITY"):
        args += ["--ro-bind-try", environment["XAUTHORITY"], environment["XAUTHORITY"]]
    # Not PipeWire's own socket: its clients can make devices in the sound server.
    sound = os.path.join(runtime, "pulse", "native")
    args += ["--ro-bind-try", sound, sound]
    # Only this game's part of the profile. _Override (changed game files) can't be written: another
    # game would run it.
    for folder, inside in _own_folders(game, work).items():
        os.makedirs(folder, exist_ok=True)
        args += ["--bind", folder, inside]
    _copy_pipelines(game, work)
    args += ["--setenv", "MESA_SHADER_CACHE_MAX_SIZE", "256M"]
    # SDL then looks for controllers in /dev itself: udev's messages are not trusted in here.
    args += ["--ro-bind", "/dev/null", "/run/host/container-manager"]
    override = os.path.join(work, "_Override", game.title_id)
    args += ["--ro-bind-try", override, override]
    for path in (game.path, *read):
        args += ["--ro-bind-try", path, path]
    for path in write:
        os.makedirs(path, exist_ok=True)
        args += ["--bind", path, path]
    return args + ["--chdir", work]


def _pids_below(pid):
    """{process: name} of the processes started by `pid`."""
    found = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/stat") as f:
                    text = f.read()
                name, rest = text[text.index("(") + 1:text.rindex(")")], text[text.rindex(")") + 2:].split()
                if int(rest[1]) == pid:
                    found[int(entry)] = name
            except (OSError, ValueError, IndexError):
                pass
    return found


class LockedGame:
    """A locked game's process, used like subprocess.Popen; pid is the game's own, not bwrap's."""

    def __init__(self, command, arguments, folders):
        self.folders = folders
        # The filter goes through a file without a name: bwrap reads it before it starts the game.
        filter_fd = os.memfd_create("filter")
        os.write(filter_fd, seccomp_filter())
        os.lseek(filter_fd, 0, os.SEEK_SET)
        info, info_out = os.pipe()
        try:
            self.outer = subprocess.Popen(
                [BWRAP, *arguments, "--seccomp", str(filter_fd), "--json-status-fd", str(info_out), "--", *command],
                pass_fds=(filter_fd, info_out), process_group=0)   # Stop requests go to the game, not to bwrap.
        finally:
            os.close(filter_fd)
            os.close(info_out)
        try:
            self.pid = self._find(info, os.path.basename(command[0])[:15])
        except OSError:
            self.outer.kill()
            self.outer.wait()
            os.close(info)
            raise
        self._info = info       # Open as long as the game runs: bwrap says there how it ended.

    def _find(self, info, name):
        """The game's process. bwrap says its own child's, whose child is the game; and "exit-code"
        when the game has ended, but not when the box could not be made."""
        text, first, end = b"", None, time.monotonic() + 10
        while time.monotonic() < end:
            ended = self.outer.poll() is not None
            while select.select([info], [], [], 0)[0] and (part := os.read(info, 4096)):
                text += part
            if b"exit-code" in text:
                return self.outer.pid       # Over already.
            if ended:
                break
            if first is None and b"\n" in text:
                try:
                    first = int(json.loads(text.split(b"\n", 1)[0])["child-pid"])
                except (ValueError, KeyError, TypeError):
                    break
            for pid, found in _pids_below(first).items() if first else ():
                if found == name:
                    return pid
            time.sleep(0.02)
        raise OSError("the box could not be made")

    def send_signal(self, number):
        try:
            if self.outer.poll() is None:
                os.kill(self.pid, number)
        except ProcessLookupError:
            pass

    def terminate(self):
        self.send_signal(signal.SIGTERM)

    def kill(self):
        self.send_signal(signal.SIGKILL)

    def wait(self, timeout=None):
        code = self.outer.wait(timeout)
        if self.folders:
            folders, self.folders = self.folders, None
            remove_links(folders)
            # What it set for programs started later (xterm would run commands from there).
            try:
                subprocess.run(["xrdb", "-remove"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        return code

    def poll(self):
        return self.outer.poll()


def start(command, game, work, read=(), write=()):
    """Starts `command` for `game` in the box. OSError when that is not possible."""
    why = possible(game)
    if why:
        raise OSError(why)
    folders = [*_own_folders(game, work), *write]
    remove_links(folders)       # Also here: the PS4 may have lost power in the last game.
    return LockedGame(command, box(game, work, read, write), folders)
