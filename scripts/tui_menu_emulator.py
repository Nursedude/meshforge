#!/usr/bin/env python3
"""Press EVERY item in every TUI menu, with the outside world faked.

``tui_leaf_walk.py`` runs real actions and answers the first prompt with
Cancel. This is the other half: it goes all the way in. Each path starts at
a menu item, answers prompts one by one, and must come back to where it
started.

WHAT A PASS SAYS: the path is wired. The item has an owner, its code runs to
its end without a programming error, and it returns. WHAT IT DOES NOT SAY:
that the screen's content is true. A six-week-old solar flux was perfectly
wired (2026-12-28). Content needs a real answer from the real source.

THE FENCE. Pressing everything includes Restart, Delete and Flash, so nothing
may leave this process. Commands get a fake that records them. Under that sits
an interpreter audit hook, which cannot be removed once set. It refuses:
starting a process, connecting or sending on a socket, opening a device,
signalling another process, and writing outside a scratch folder. The fence is
tried before every run, and a fence that lets one thing through stops the run
(exit 2). It is Python-level: a C library doing its own system calls is not
covered, so run it as a normal user, never with sudo.

Usage:
    python3 scripts/tui_menu_emulator.py                 # everything
    python3 scripts/tui_menu_emulator.py --only rf_sdr/weather
    python3 scripts/tui_menu_emulator.py --commands fail # commands exit 1
    python3 scripts/tui_menu_emulator.py --effects       # what was attempted

Exit: 0 every path came back clean, 1 a path failed, 2 could not run or
stopped before covering everything.
"""
import argparse
import ast
import builtins
import faulthandler
import functools
import io
import json
import logging
import os
import re
import select
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC, TUI = REPO / "src", REPO / "src" / "launcher_tui"

MAX_PROMPTS = 60        # one path; more means Cancel does not leave the menu
#: Sleeping skips the clock ahead instead of waiting, so a 30 s wait runs to its
#: end at once. A screen still going after this many is a live one: Ctrl-C.
SLEEPS_BEFORE_CTRL_C = 400
CTRL_C_AFTER_S, KILL_AFTER_S = 25.0, 40.0     # real time, for real work only
#: Never pressed, fence or not: same rule and reason as the leaf walker.
NEVER = {("system", "reboot")}

#: A screen can catch its own bug and show it politely; Python's own words on
#: a screen are a bug, or an answer nobody checked.
_BUG_TEXT = re.compile(
    r"AttributeError|NameError|UnboundLocalError|TypeError|KeyError|IndexError"
    r"|ImportError|ModuleNotFoundError|has no attribute|is not defined"
    r"|unexpected keyword argument|required positional argument"
    r"|positional arguments? but|not subscriptable|object is not (?:callable|iterable)"
    r"|unsupported operand|unsupported format string|math domain error"
    r"|division by zero|could not convert string|invalid literal for int")


class Fenced(PermissionError):
    """The fence refused something."""


class NoExit(BaseException):
    """A path kept prompting although every prompt was cancelled."""


class Diverged(BaseException):
    """A replay met another prompt than the first time: nothing is judged."""


# ------------------------------------------------------------------ fence

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_READABLE_DEVICES = {"/dev/null", "/dev/urandom", "/dev/random", "/dev/zero"}
_STARTS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
           "os.fork", "os.forkpty", "pty.spawn", "os.startfile"}
_SENDS = {"socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind",
          "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}
_CHANGES = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown",
            "os.link", "os.symlink", "os.truncate", "os.utime", "os.setxattr",
            "os.removexattr", "shutil.rmtree", "shutil.move", "shutil.chown"}


def _paths_changed(event, args):
    """(path, dir_fd) of everything this audit event would change."""
    if event in ("os.rename", "os.link"):
        return [(args[0], args[2]), (args[1], args[3])]
    if event == "shutil.move":
        return [(args[0], None), (args[1], None)]
    if event == "os.symlink":                # the link is made, not its target
        return [(args[1], args[2])]
    if event in ("os.remove", "os.rmdir", "shutil.rmtree"):
        return [(args[0], args[1] if len(args) > 1 else None)]
    if event in ("os.mkdir", "os.chmod"):
        return [(args[0], args[2])]
    if event in ("os.chown", "os.utime"):
        return [(args[0], args[3])]
    return [(args[0], None)]


def install_fence(scratch, note):
    """Refuse everything that would leave this process. Cannot be undone."""
    scratch = os.path.realpath(scratch)
    busy = threading.local()

    def inside(path, dir_fd=None):
        name = os.fsdecode(path)
        if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(name):
            name = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), name)
        real = os.path.realpath(name)
        return real == scratch or real.startswith(scratch + os.sep)

    def database_ok(db):
        """In memory, inside the scratch, or a URI whose one mode is ro."""
        name, _, query = db.partition("?")
        modes = [v for k, _, v in (q.partition("=") for q in query.split("&")) if k == "mode"] \
            if db.startswith("file:") else []
        return db in ("", ":memory:") or modes in (["ro"], ["memory"]) \
            or inside(name.removeprefix("file:") if db.startswith("file:") else db)

    def refuse(kind, what, exc=None):
        note(kind, what)
        raise exc or Fenced(13, f"fenced: {kind}", str(what)[:200])

    def hook(event, args):
        if getattr(busy, "on", False):
            return
        busy.on = True
        try:
            if event == "open":
                path, _mode, flags = args
                if path is None or isinstance(path, int):
                    return
                name = os.fsdecode(path) if isinstance(path, (bytes, os.PathLike)) else str(path)
                real = os.path.realpath(name)
                if real in _READABLE_DEVICES:
                    return
                if real.startswith("/dev/"):
                    refuse("device", real)
                if (flags or 0) & _WRITE_FLAGS and not inside(name):
                    refuse("write", real)
            elif event in _STARTS:
                refuse("start", f"{event} {args!r}"[:200])
            elif event in _SENDS:
                what = args[1] if event.startswith("socket.") and len(args) > 1 \
                    and isinstance(args[0], socket.socket) else args[0]
                if event.startswith("socket.get"):
                    refuse("network", what, socket.gaierror(-3, "fenced: no network"))
                refuse("network", what, ConnectionRefusedError(111, "fenced: no network"))
            elif event in _CHANGES:
                for n, fd in _paths_changed(event, args):
                    if not isinstance(n, int) and not inside(n, fd):
                        refuse("change", f"{event} {n}")
            elif event in ("os.kill", "os.killpg", "signal.pthread_kill"):
                if args[1] != 0:
                    refuse("signal", args)
            elif event == "sqlite3.connect":
                db = os.fsdecode(args[0]) if isinstance(args[0], (bytes, os.PathLike)) else str(args[0])
                if not database_ok(db):
                    refuse("write", db)
        finally:
            busy.on = False

    # These reach the kernel without an audit event.
    import _posixsubprocess

    def no_start(*a, **_k):
        refuse("start", "fork_exec")

    _posixsubprocess.fork_exec = no_start
    signal.pidfd_send_signal = lambda *a, **_k: refuse("signal", a)
    real_open = os.open

    def os_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is not None and flags & _WRITE_FLAGS and not inside(path, dir_fd):
            refuse("write", path)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    os.open = os_open

    import sqlite3
    real_connect = sqlite3.connect

    def connect(*a, **k):       # ATTACH and VACUUM INTO open files in C, unseen;
        # a name passed as a parameter arrives as None and is refused
        conn = real_connect(*a, **k)

        def allow(action, what, *_rest):
            if action == sqlite3.SQLITE_ATTACH and (what is None or not database_ok(what)):
                note("write", what)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(allow)
        return conn

    sqlite3.connect = connect
    os.mkfifo = os.mknod = lambda p, *a, **k: refuse("change", p)
    sys.addaudithook(hook)


def prove_fence(scratch):
    """Try each thing the fence must refuse; return those that got through."""
    import sqlite3
    import subprocess
    out, inside_db = REPO / ".emulator-fence-test", os.path.join(scratch, "proof.db")
    here = os.open(REPO, os.O_RDONLY | os.O_DIRECTORY)
    absent = f"{out}-absent"

    def fork():
        if os.fork() == 0:
            os._exit(0)

    tries = {
        "start a command": lambda: subprocess.run(["true"], timeout=5),
        "os.system": lambda: os.system("true"),
        "fork": fork,
        "posix_spawn": lambda: os.posix_spawn("/bin/true", ["true"], {}),
        "exec": lambda: os.execv("/bin/true", ["true"]),
        "connect": lambda: socket.create_connection(("127.0.0.1", 9), timeout=1),
        "send": lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", 9)),
        "sendmsg": lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendmsg(
            [b"x"], [], 0, ("127.0.0.1", 9)),
        "bind": lambda: socket.socket().bind(("127.0.0.1", 0)),
        "local socket": lambda: socket.socket(socket.AF_UNIX).connect("/run/none.sock"),
        "look up a name": lambda: socket.getaddrinfo("localhost", 80),
        "write a file": lambda: open(REPO / ".emulator-fence-test", "w"),
        "write by os.open": lambda: os.open(str(REPO / ".emulator-fence-test"), os.O_CREAT | os.O_WRONLY),
        "remove a file": lambda: os.remove(REPO / ".emulator-fence-test-absent"),
        "remove by folder handle": lambda: os.remove(Path(absent).name, dir_fd=here),
        "write by folder handle": lambda: os.open(out.name, os.O_CREAT | os.O_WRONLY, dir_fd=here),
        "rename a file": lambda: os.rename(absent, f"{absent}2"),
        "change permissions": lambda: os.chmod(absent, 0o600),
        "cut a file": lambda: os.truncate(absent, 0),
        "make a link": lambda: os.symlink(scratch, f"{out}-link"),
        "remove a tree": lambda: shutil.rmtree(absent),
        "attach a database": lambda: sqlite3.connect(inside_db).execute(
            "ATTACH DATABASE ? AS x", (f"{out}.db",)),
        "copy a database out": lambda: sqlite3.connect(inside_db).execute(
            "VACUUM INTO ?", (f"{out}2.db",)),
        "make a folder": lambda: os.mkdir(REPO / ".emulator-fence-test-dir"),
        "open a device": lambda: open("/dev/tty"),
        "signal a process": lambda: os.kill(os.getppid(), signal.SIGCONT),
        "open a database": lambda: sqlite3.connect(str(REPO / ".emulator-fence-test.db")),
    }
    refused = []
    install_fence(scratch, lambda *a: refused.append(a))
    leaks = []
    for name, act in tries.items():
        before = len(refused)
        try:
            act()
        except BaseException:  # noqa: BLE001 - only the refusal record counts
            pass
        if len(refused) == before:
            leaks.append(name)
    try:
        Path(scratch, "ok").write_text("x")
    except OSError as e:
        leaks.append(f"scratch is not writable: {e}")
    return leaks


# ------------------------------------------------------------------ fakes

def fake_commands(note, rc, answer=None):
    """subprocess.Popen stand-in: records the command; prints what ``answer``
    gives for it, else nothing."""
    import subprocess

    class FakePopen:
        def __init__(self, args, *_a, stdin=None, stdout=None, stderr=None, text=None,
                     universal_newlines=None, encoding=None, errors=None, **_k):
            self.args, self.pid, self.returncode = args, 2 ** 22 + 1, None
            note("command", args if isinstance(args, str) else " ".join(map(str, args)))
            self._text = bool(text or universal_newlines or encoding or errors)
            self._rc, said = (answer(args) if answer else None) or (rc, "")
            self._out = said if self._text else said.encode()
            new = io.StringIO if self._text else io.BytesIO
            self.stdin = new() if stdin == subprocess.PIPE else None
            self.stdout = new(self._out) if stdout == subprocess.PIPE else None
            self.stderr = new() if stderr == subprocess.PIPE else None

        def __class_getitem__(cls, _item):
            return cls

        def poll(self):
            self.returncode = self._rc
            return self._rc

        def wait(self, timeout=None):
            return self.poll()

        def communicate(self, input=None, timeout=None):
            self.poll()
            empty = "" if self._text else b""
            return (self._out if self.stdout is not None else None,
                    empty if self.stderr is not None else None)

        def kill(self):
            self.poll()

        terminate = kill

        def send_signal(self, _sig):
            self.poll()

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.poll()

    subprocess.Popen = FakePopen


#: Raised by mistakes in code, not by anything a user or a service did.
_MISTAKES = (TypeError, AttributeError, NameError, KeyError, IndexError, ImportError,
             ZeroDivisionError, AssertionError, RecursionError)


def note_swallowed(text, into):
    """A screen shown from an ``except`` block that prints the exception's own
    words: when that exception is a coding mistake, the screen hides a crash."""
    e = sys.exc_info()[1]
    if isinstance(e, _MISTAKES) and str(e) and str(e) in text:
        into.append(f"shown politely: {type(e).__name__}: {str(e)[:150]} at {_where(e)}")


class Printed(io.StringIO):
    """What a print()-based screen wrote."""

    def __init__(self, swallowed):
        super().__init__()
        self.swallowed = swallowed

    def write(self, text):
        note_swallowed(text, self.swallowed)
        return super().write(text)


class Dialog:
    """Follows a script of answers, then cancels everything.

    The script is a list of [prompt, answer]; a replay that meets a different
    prompt stops, so an answer is never given to the wrong screen.
    ``asked`` keeps each prompt with the answers it could have taken, which
    is how the driver finds the next paths to try.
    """

    backend = "whiptail"

    def __init__(self, script):
        self.script, self.asked, self.shown, self.swallowed = script, [], [], []

    def _site(self, title):
        f = sys._getframe(2)
        while f is not None:
            name = f.f_code.co_filename
            if name.startswith(str(SRC)):
                return f"{os.path.relpath(name, SRC)}:{f.f_lineno} {title}"
            f = f.f_back
        return title

    def _ask(self, kind, title, text, options, cancel):
        self.shown.append([kind, str(title), str(text or "")])
        i = len(self.asked)
        if i >= MAX_PROMPTS:
            raise NoExit(f"{i} prompts; last: {title}")
        site, answer = self._site(title), cancel
        if kind == "yesno" and sum(a["site"] == site for a in self.asked) >= 2:
            answer = True       # "Discard edits?": saying No for ever is not leaving
        if i < len(self.script):
            expected, answer = self.script[i]
            if expected != site or (kind in ("menu", "radiolist")
                                    and answer is not None and answer not in options):
                raise Diverged(f"expected {expected}, met {site}")
        self.asked.append({"site": site, "kind": kind,
                           "title": str(title), "options": options, "answer": answer})
        return answer

    def _show(self, kind, title, text=""):
        if not isinstance(text, str):
            raise TypeError(f"{kind} '{title}': text is {type(text).__name__}, not str")
        note_swallowed(text, self.swallowed)
        self.shown.append([kind, str(title), text])

    def msgbox(self, title, text, height=None, width=None):
        self._show("msgbox", title, text)

    def infobox(self, title, text):
        self._show("infobox", title, text)

    def textbox(self, title, text, height=None, width=None):
        self._show("textbox", title, text)

    def menu(self, title, text, choices, height=None, width=None, list_height=None,
             cancel_label=None, default_item=None):
        tags = [str(c[0]) for c in choices]
        return self._ask("menu", title, text, tags, None)

    def radiolist(self, title, text, choices, height=None, width=None, list_height=None):
        return self._ask("radiolist", title, text, [str(c[0]) for c in choices], None)

    def checklist(self, title, text, choices, height=None, width=None, list_height=None):
        tags = [str(c[0]) for c in choices]
        return self._ask("checklist", title, text, [[], tags] if tags else [[]], None)

    def yesno(self, title, text, default_no=False, height=None, width=None):
        return self._ask("yesno", title, text, [True], False)

    def inputbox(self, title, text, init="", height=None, width=None):
        return self._ask("inputbox", title, text,
                         list(dict.fromkeys([str(init or "1"), "0", "test", ""])), None)

    def passwordbox(self, title, text, height=None, width=None):
        return self._ask("passwordbox", title, text, ["secret", ""], None)

    def editbox(self, title, file_path, height=None, width=None):
        return self._ask("editbox", title, "", ["edited = 1\n"], None)

    def textbox_text_columns(self, width=None):
        return 74 if width is None else width - 4

    def set_status_bar(self, *_a, **_k):
        pass

    def available(self):
        return True


# ------------------------------------------------------------- one path

def _where(exc):
    """The innermost line of OUR code in a traceback."""
    ours = [f for f in traceback.extract_tb(exc.__traceback__)
            if f.filename.startswith(str(SRC))]
    f = ours[-1] if ours else None
    return f"{os.path.relpath(f.filename, SRC)}:{f.lineno}" if f else "?"


def _refusal(exc):
    """A guard stopped it: our fence, or MeshForge's own transmit guard, which
    stays on under pytest."""
    return isinstance(exc, Fenced) or type(exc).__name__ == "TransmitBlocked"


def skip_waits(sleeps):
    """Waiting in the main thread moves the clock ahead and returns."""
    real_sleep, ahead, main = time.sleep, [0.0], threading.main_thread()
    for name in ("time", "monotonic", "perf_counter"):
        setattr(time, name, lambda real=getattr(time, name): real() + ahead[0])

    def skip(seconds):
        ahead[0] += max(0.0, float(seconds or 0))
        sleeps[0] += 1
        if sleeps[0] > SLEEPS_BEFORE_CTRL_C:
            sleeps[0] = 0
            raise KeyboardInterrupt      # the operator leaves a live screen

    def sleep(seconds):
        if threading.current_thread() is main:
            skip(seconds)
        else:
            real_sleep(min(seconds, 0.05))

    real_wait, real_select = threading.Event.wait, select.select

    def wait(self, timeout=None):
        if threading.current_thread() is not main or timeout is None:
            return real_wait(self, timeout)
        if not real_wait(self, min(timeout, 0.02 if threading.active_count() > 1 else 0)):
            skip(timeout)
        return self.is_set()

    def choose(r, w, x, timeout=None):
        if threading.current_thread() is main and sys.stdin in r:
            skip(1 if timeout is None else timeout)      # nobody types
            return [], [], []
        return real_select(r, w, x, timeout)

    time.sleep, threading.Event.wait, select.select = sleep, wait, choose


def run_path(registry, ctx, section, tag, script, scratch, rc, world=None):
    """In a forked child: walk one path; return what happened as a dict."""
    effects, errors, sleeps = [], [], [0]

    def note(kind, what):
        if len(effects) < 200:
            effects.append([kind, str(what)[:200]])

    dialog = Dialog(script)
    ctx.dialog = dialog
    ctx.wait_for_enter = lambda *_a: None
    ctx.log_error = lambda name, e: errors.append(
        [type(e).__name__, str(e)[:200], _where(e), _refusal(e)])
    fake_commands(note, rc, world.answer if world else None)
    open_ports = world.OPEN_PORTS if world else set()
    skip_waits(sleeps)
    builtins.input = lambda *_a: ""

    def refused(_self, address):
        note("network", address)
        return 0 if address[1] in open_ports else 111

    def create_connection(address, *_a, **_k):
        note("network", address)
        if address[1] not in open_ports:
            raise ConnectionRefusedError(111, "fenced: no network")
        return socket.socket()          # never connected; using it is refused

    socket.socket.connect_ex = refused
    socket.create_connection = create_connection
    install_fence(scratch, note)
    cut = []

    def on_int(*_a):
        cut.append(1)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, on_int)
    dialog.swallowed = swallowed = []
    out, end = Printed(swallowed), "returned"
    sys.stdout = sys.stderr = out
    try:
        if not registry.dispatch(section, tag):
            end = "no owner"
    except KeyboardInterrupt:
        end = "ctrl-c"
    except Diverged as e:
        end = f"diverged: {e}"
    except NoExit as e:
        end = f"no exit: {e}"
    except BaseException as e:  # noqa: BLE001 - reported, never swallowed
        end = "refused" if _refusal(e) else f"escaped: {type(e).__name__}: {e}"[:200]
        errors.append([type(e).__name__, str(e)[:200], _where(e), _refusal(e)])
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if cut:
        end = f"cut short after {CTRL_C_AFTER_S:.0f} s"
    text = [f"[{t}] {ln.strip()}" for _k, t, b in dialog.shown for ln in b.splitlines()]
    text += [f"[printed] {ln.strip()}" for ln in out.getvalue().splitlines()]
    return {"end": end, "asked": dialog.asked, "errors": errors, "effects": effects,
            "unwired": [b.splitlines()[0] for _k, t, b in dialog.shown if t == "Not wired" and b],
            "swallowed": swallowed[:5],
            "bug_text": [ln[:200] for ln in text if _BUG_TEXT.search(ln)][:5]}


@functools.lru_cache(maxsize=1)
def _our_modules():
    """Every module and package name under src/: a bare one is a wrong import."""
    return {f.stem for f in SRC.rglob("*.py")} | {f.parent.name for f in SRC.rglob("__init__.py")}


def _optional_library(message):
    """True for "No module named 'x'" when x is not ours: saying a library is
    not installed is a correct answer, and CI installs only the needed ones."""
    m = re.search(r"No module named '?([\w]+)", message)
    return bool(m) and m[1] not in _our_modules()


def judge(r):
    """[] when the path came back clean, else the reasons."""
    if r["end"].startswith(("diverged", "cut short")):
        return []          # counted apart by report(): not a pass, not a fail
    why = []
    if r["end"] not in ("returned", "ctrl-c", "refused"):
        why.append(r["end"])
    why += r["unwired"]
    why += [t for t in r["swallowed"] if not _optional_library(t)]
    # A refusal by the fence is this tool's doing, not the screen's.
    why += [f"{k}: {m} at {w}" for k, m, w, fenced in r["errors"]
            if not fenced and not _optional_library(m)]
    if not why:
        why += [t for t in r["bug_text"] if not _optional_library(t)]
    return why


def next_scripts(script, asked, seen):
    """Every answer nobody has tried yet, as a new script to run."""
    taken = [[a["site"], a["answer"]] for a in asked]
    for i in range(len(script), len(asked)):
        for opt in asked[i]["options"]:
            key = (asked[i]["site"], json.dumps(opt))
            if key not in seen:
                seen.add(key)
                yield taken[:i] + [[asked[i]["site"], opt]]


# ---------------------------------------------------------------- driver

def _child(fn, stack_file=None):
    """Fork; return (pid, read end). The child writes fn()'s JSON and ends.
    One still running just before the deadline writes its stack to stack_file."""
    r, w = os.pipe()
    pid = os.fork()
    if pid:
        os.close(w)
        return pid, r
    os.close(r)
    if stack_file:
        faulthandler.dump_traceback_later(KILL_AFTER_S - 1, file=open(stack_file, "w"))
    try:
        data = json.dumps(fn(), default=str).encode()
    except BaseException as e:  # noqa: BLE001
        data = json.dumps({"tool_error": f"{type(e).__name__}: {e} at "
                           f"{traceback.format_exc()[-300:]}"}).encode()
    try:
        while data:
            data = data[os.write(w, data):]
    finally:
        os._exit(0)


def load():
    for p in (str(SRC), str(TUI)):
        sys.path.insert(0, p)
    logging.disable(logging.CRITICAL)
    from handler_protocol import TUIContext
    from handler_registry import HandlerRegistry
    from handlers import get_all_handlers
    ctx = TUIContext(dialog=None)
    registry = HandlerRegistry(ctx)
    ctx.registry = registry
    actions = []
    for cls in get_all_handlers():
        h = cls()
        registry.register(h)
        actions += [(h.menu_section, item[0]) for item in h.menu_items()]
    return registry, ctx, sorted(set(actions))


class Worker:
    """One process with its own home folder, holding the loaded menus.

    It wipes that home, forks, and lets the fork walk one path; so a setting
    saved on one path is never seen by the next.
    """

    def __init__(self, scratch, rc, world=None):
        self.world = world
        self.home = tempfile.mkdtemp(prefix="home-", dir=scratch)
        self.stack = f"{self.home}.stack"
        self.job, self.buf = None, b""
        jr, self.jobs = os.pipe()
        self.results, rw = os.pipe()
        self.pid = os.fork()
        if self.pid:
            os.close(jr)
            os.close(rw)
            return
        os.close(self.jobs)
        os.close(self.results)
        try:
            self._serve(jr, rw, rc)
        except BaseException as e:  # noqa: BLE001
            print(f"worker: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        finally:
            os._exit(1)

    def _serve(self, jr, rw, rc):
        os.environ.update(HOME=self.home, TMPDIR=self.home, XDG_RUNTIME_DIR=self.home,
                          XDG_CONFIG_HOME=f"{self.home}/.config")
        tempfile.tempdir = self.home
        registry, ctx, _ = load()
        if self.world:
            self._seed()
        seeded = None
        if self.world:
            seeded = f"{self.home}.seeded"
            shutil.copytree(self.home, seeded, symlinks=True)
        with os.fdopen(jr) as jobs:
            for line in jobs:
                s, t, script = json.loads(line)
                for item in Path(self.home).iterdir():
                    shutil.rmtree(item, ignore_errors=True) if item.is_dir() \
                        and not item.is_symlink() else item.unlink()
                if seeded:
                    shutil.copytree(seeded, self.home, symlinks=True, dirs_exist_ok=True)
                t0 = time.monotonic()
                r = self._one(registry, ctx, s, t, script, rc)
                r.update(section=s, tag=t, script=script,
                         seconds=round(time.monotonic() - t0, 1))
                data = (json.dumps(r, default=str) + "\n").encode()
                while data:
                    data = data[os.write(rw, data):]
        os._exit(0)

    def _seed(self):
        """Fill the home in a fenced fork: the app's writers start threads."""
        def fill():
            fake_commands(lambda *_a: None, 0)
            install_fence(self.home, lambda *_a: None)
            return {"problems": self.world.seed(self.home, REPO)}
        pid, fd = _child(fill)
        with os.fdopen(fd, "rb") as f:
            r = json.loads(f.read() or b'{"problems": ["the seeding died"]}')
        os.waitpid(pid, 0)
        if r.get("problems") != []:
            raise RuntimeError(f"the lived-in box is incomplete: {r}")

    def _one(self, registry, ctx, s, t, script, rc):
        pid, fd = _child(lambda: run_path(registry, ctx, s, t, script, self.home, rc, self.world),
                         stack_file=self.stack)
        t0, poked, buf, hung = time.monotonic(), False, b"", False
        while True:
            if select.select([fd], [], [], 0.25)[0]:
                chunk = os.read(fd, 1 << 16)
                if not chunk:
                    break
                buf += chunk
            age = time.monotonic() - t0
            if age > KILL_AFTER_S:
                os.kill(pid, signal.SIGKILL)
                hung = True
                break
            if age > CTRL_C_AFTER_S and not poked:
                os.kill(pid, signal.SIGINT)
                poked = True
        os.close(fd)
        os.waitpid(pid, 0)
        try:
            r = json.loads(buf)
        except ValueError:
            r = {"tool_error": f"hung, and Ctrl-C did not end it: {self._stuck()}" if hung
                 else "the path ended the process"}
        if "tool_error" in r:
            r = {"end": r["tool_error"], "asked": [], "errors": [], "effects": [],
                 "unwired": [], "swallowed": [], "bug_text": []}
        return r

    def _stuck(self):
        """Our innermost lines in the stack a hung path left behind."""
        try:
            text = Path(self.stack).read_text()
        except OSError:
            return "no stack"
        ours = re.findall(re.escape(str(SRC)) + r'/([^"]+)", line (\d+)', text)
        return " < ".join(f"{f}:{n}" for f, n in ours[:4]) or "not in our code"

    def give(self, job):
        self.job = job
        data = (json.dumps(job) + "\n").encode()
        while data:
            data = data[os.write(self.jobs, data):]

    def take(self):
        """The finished result, or None while it is still arriving."""
        chunk = os.read(self.results, 1 << 16)
        if not chunk:
            raise RuntimeError(f"a worker died on {self.job}")
        self.buf += chunk
        if not self.buf.endswith(b"\n"):
            return None
        r, self.buf, self.job = json.loads(self.buf), b"", None
        return r


def explore(actions, scratch, rc, jobs, budget_s, world=None):
    """Run every path reachable from ``actions``. Returns (results, left)."""
    seen, results = set(), []
    todo = [(s, t, []) for s, t in actions]
    deadline = time.monotonic() + budget_s
    workers = []
    for _ in range(jobs):
        workers.append(Worker(scratch, rc, world))
    try:
        while True:
            for w in workers:
                if w.job is None and todo and time.monotonic() < deadline:
                    w.give(todo.pop(0))
            active = [w for w in workers if w.job is not None]
            if not active:
                return results, len(todo)
            ready = select.select([w.results for w in active], [], [])[0]
            for w in active:
                r = w.take() if w.results in ready else None
                if r is not None:
                    results.append(r)
                    todo += [(r["section"], r["tag"], n)
                             for n in next_scripts(r["script"], r["asked"], seen)]
    finally:
        # All pipes first: a later worker holds a copy of an earlier one's.
        for w in workers:
            os.close(w.jobs)
            os.close(w.results)
        for w in workers:
            os.waitpid(w.pid, 0)


def menus_in_code():
    """Every ``….dialog.menu(`` call in the handlers: {file: [(first, last line)]}."""
    out = {}
    for f in sorted((TUI / "handlers").glob("*.py")):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                    and n.func.attr == "menu" and ast.unparse(n.func.value).endswith("dialog"):
                out.setdefault(os.path.relpath(f, SRC), []).append((n.lineno, n.end_lineno))
    return out


def not_reached(results):
    """Menus no path opened, as "file:line". The depth this run did not have."""
    lines = {}
    for r in results:
        for a in r["asked"]:
            name, _, line = a["site"].split(" ", 1)[0].rpartition(":")
            lines.setdefault(name, set()).add(int(line) if line.isdigit() else 0)
    return [f"{name}:{a}" for name, spans in menus_in_code().items() for a, b in spans
            if not any(a <= n <= b for n in lines.get(name, ()))]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", help="section/tag, or a section")
    ap.add_argument("--commands", choices=("ok", "fail"), default="ok",
                    help="what every faked command exits with")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--budget", type=int, default=900, help="seconds")
    ap.add_argument("--effects", action="store_true", help="list what was attempted")
    ap.add_argument("--json", help="write every path's result to this file")
    ap.add_argument("--box", choices=("empty", "lived-in"), default="empty",
                    help="lived-in: nodes, channels and saved files exist")
    args = ap.parse_args(argv)
    world = None
    if args.box == "lived-in":
        import tui_emulator_world as world
    if os.geteuid() == 0:
        print("REFUSED: never run this as root.", file=sys.stderr)
        return 2

    # /tmp, which is RAM on Debian 13: each path syncs a few KB, and on an SD card
    # one slow sync looks like a hung menu (measured 2026-12-28).
    scratch = tempfile.mkdtemp(prefix="mf-emulator-", dir="/tmp")
    try:
        for k in ("SUDO_USER", "LOGNAME", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK"):
            os.environ.pop(k, None)
        os.environ.update(HOME=scratch, TMPDIR=scratch, XDG_RUNTIME_DIR=scratch,
                          XDG_CONFIG_HOME=f"{scratch}/.config", TERM="dumb")
        tempfile.tempdir = scratch
        sys.dont_write_bytecode = True

        pid, fd = _child(lambda: {"leaks": prove_fence(scratch)})
        with os.fdopen(fd, "rb") as f:
            raw = f.read()
        os.waitpid(pid, 0)
        proof = json.loads(raw) if raw else {"tool_error": "the fence test died"}
        if proof.get("leaks") != []:
            print(f"UNKNOWN: the fence does not hold, nothing was pressed: {proof}", file=sys.stderr)
            return 2

        _registry, _ctx, actions = load()
        skipped = [a for a in actions if a in NEVER]
        actions = [a for a in actions if a not in NEVER]
        if args.only:
            actions = [a for a in actions if args.only in (a[0], "/".join(a))]
            if not actions:
                print(f"UNKNOWN: no action {args.only!r}", file=sys.stderr)
                return 2
        t0 = time.monotonic()
        results, left = explore(actions, scratch, 0 if args.commands == "ok" else 1,
                                args.jobs, args.budget, world)
        return report(results, left, actions, skipped, args, time.monotonic() - t0)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def report(results, left, actions, skipped, args, seconds):
    if args.json:
        Path(args.json).write_text(json.dumps(results, default=str))
    bad = {}
    for r in results:
        for why in judge(r)[:1]:
            bad.setdefault(why, []).append(r)
    for why, rs in sorted(bad.items(), key=lambda kv: -len(kv[1])):
        r = min(rs, key=lambda x: len(x["script"]))
        path = " > ".join([f"{r['section']}/{r['tag']}"] + [str(a) for _site, a in r["script"]])
        print(f"FAIL {path[:150]}\n     {why[:300]}" + (f"  (and {len(rs) - 1} more)" if len(rs) > 1 else ""))
    if args.effects:
        tried = sorted({(k, w) for r in results for k, w in r["effects"]})
        for k, w in tried:
            print(f"  {k:<8} {w}")
    apart = [r for r in results if r["end"].startswith(("diverged", "cut short"))]
    for r in apart[:10]:
        print(f"UNKNOWN {r['section']}/{r['tag']} {[a for _s, a in r['script']]}: {r['end']}")
    n_bad = sum(len(v) for v in bad.values())
    print(f"\n{len(actions)} menu actions, {len(results)} paths in {seconds:.0f} s, commands "
          f"{args.commands}, box {args.box}: {len(results) - n_bad - len(apart)} came back clean, {n_bad} did not "
          f"({len(bad)} different reasons)")
    live = sum(r["end"] == "ctrl-c" for r in results)
    refused = sum(r["end"] == "refused" for r in results)
    print(f"  of those, left with Ctrl-C as live screens: {live}; stopped by a guard: {refused}")
    for a in skipped if not args.only else ():
        print(f"NEVER PRESSED by rule: {'/'.join(a)}")
    if not args.only:
        missed = not_reached(results)
        total = sum(map(len, menus_in_code().values()))
        print(f"Menus opened: {total - len(missed)} of {total} in the code. NOT opened, so not proven:")
        print("  " + "\n  ".join(missed or ["none"]))
    print("Proves the path, not that what a screen says is true.")
    if left:
        print(f"UNKNOWN: out of time with {left} path(s) not tried. Not a pass.")
        return 1 if bad else 2
    if apart:
        print(f"UNKNOWN: {len(apart)} path(s) were cut short or could not be repeated. Not a pass.")
        return 1 if bad else 2
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
