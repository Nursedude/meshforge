#!/usr/bin/env python3
"""bench_guard — no session flashes, resets or holds a radio by accident.

PreToolUse hook (matcher ``Bash|Monitor|mcp__.*``). Invariant
``bench_flashers_lab_only`` in docs/fleet_roles.yaml. Judged by EFFECT (BENCH-G,
operator 2026-11-17 / 11-18 / 12-23): a flasher as the program a command RUNS,
with a verb that touches a device. A tool that is only mentioned (grep, notes, a
commit message, a heredoc into a file) is never judged.

  A. A device touch (flash, erase, monitor, chip query — a query resets the chip)
     runs only on a box whose declared role is exactly ``lab``, and names every
     port literally as ``/dev/serial/by-id/<name>`` whose serial is on that box's
     ``~/.config/meshforge/bench_boards``. No port = the tool picks the first one,
     which can be a fleet radio. A port in a variable is refused; the PROGRAM in a
     variable (``$E --port … write-flash``, how the lab flashed on 12-23) is judged: by the
     value assigned in the same command, by a tool's name in it, or by arguments only one
     tool takes. A program in a variable set elsewhere, with none of these, is not seen.
  B. ``rnodeconf`` may also touch, on any box, the RNode that box's own rnsd config
     declares (full by-id path, interface enabled; standing go 11-04).
  C. Axiometa Headless runs, installs and registers only on the lab box; login is
     the operator's act.
  D. ssh: the remote box's role is unknowable from here, so a touch is refused.
  E. MCP tools that flash or monitor hardware follow A; Headless MCP follows C.

Compiling, listing boards, ``--help`` and image tools are not device touches.

THE JOB: a seatbelt for a COOPERATING session, not a jail (operator 11-15). NOT
SEEN: a script FILE or Makefile that flashes, ``upload`` inside platformio.ini,
Python code that opens a port itself, a deliberately constructed name, UF2
drag-and-drop, a raw ``cat``/``echo`` on a port, a Write/Edit of bench_boards or an
MCP config, sessions not started in this project, humans. The lock is the OS
(device modes) — but sessions run as a ``dialout`` user, so on a radio box this
guard is what stands between a slip and the radio.

HOW: a tolerant shell reader (``_Reader``) splits a command into the simple
commands bash would run — quotes, comments, heredocs, ``$(…)`` — then wrappers
(sudo, timeout, …), ``bash -c``, ssh and python are followed to the program. What it
cannot read it splits crudely and judges the same way. Most commands never get
that far: ``_RELEVANT`` is a cheap test for any name or verb this file knows.

A REFUSAL HAS A PRICE: a change to what this refuses replays real traffic before
AND after (`scripts/bench_guard_replay.py`) and states both counts.

Unreadable payload that looks like a flash or names Headless -> DENY, else allow;
both leave a witness (honest_failure_modes 9).

    python3 scripts/bench_guard.py hook < payload.json
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
BY_ID = "/dev/serial/by-id/"
MAX_LEN = 200_000          # longer than this is split crudely, not read
MAX_DEPTH = 12
MAX_WORK = 2_000_000       # words handled for one command; past it, refuse
SHELL_TOOLS = frozenset({"Bash", "Monitor"})
NAMES = ("axiometa", "axiometa-cli", "axiometa_cli")

# Headless: the 2.0.2 CLI (read from the published wheel)
CLI_SAFE = frozenset({"boards", "board", "parts", "part", "devices", "provision",
                      "compile", "lib"})
CLI_DEVICE = frozenset({"upload", "monitor"})
MCP_SAFE = frozenset({"list_boards", "get_board", "list_modules", "get_module",
                      "list_devices", "provision", "compile"})
MCP_DEVICE = frozenset({"upload", "read_serial"})

_PROGRAMS = {              # basename -> the judge that knows its arguments
    "esptool": "esptool", "esptool.py": "esptool", "espefuse": "espefuse",
    "espefuse.py": "espefuse", "pio": "pio", "platformio": "pio",
    "arduino-cli": "arduino", "idf.py": "idf", "mpremote": "mpremote",
    "ampy": "ampy", "rshell": "ampy", "picotool": "picotool", "dfu-util": "dfu",
    "avrdude": "avrdude", "adafruit-nrfutil": "nrfutil", "nrfutil": "nrfutil",
    "rnodeconf": "rnodeconf", "rnodeconf.py": "rnodeconf",
    "miniterm": "terminal", "miniterm.py": "terminal", "pyserial-miniterm": "terminal",
    "picocom": "terminal", "minicom": "terminal", "tio": "terminal", "cu": "terminal",
    "screen": "terminal", "axiometa": "headless",
}
_MODULES = {"esptool": "esptool", "espefuse": "espefuse", "platformio": "pio",
            "mpremote": "mpremote", "nordicsemi": "nrfutil",
            "serial.tools.miniterm": "terminal", "RNS.Utilities.rnodeconf": "rnodeconf",
            "axiometa_cli": "headless", "axiometa_cli.cli": "headless",
            "axiometa_cli.__main__": "headless"}
_FLASHERS = r"esptool(?:\.py)?|espefuse(?:\.py)?|pio|platformio|arduino-cli|idf\.py|" \
            r"mpremote|picotool|dfu-util|avrdude|adafruit-nrfutil|rnodeconf|axiometa"
_NAMED = re.compile(r"(?<![\w-])(" + _FLASHERS + r")(?![\w-])")
_SIGNATURE = frozenset({"write-flash", "erase-flash", "erase-region", "read-flash", "read-mac",
                        "chip-id", "flash-id", "write-mem", "load-ram", "read-flash-status",
                        "write-flash-status", "verify-flash"})      # verbs only esptool has
_RELEVANT = re.compile(
    r"axiometa|esptool|espefuse|\bpio\b|platformio|arduino-cli|idf\.py|mpremote|\bampy\b|"
    r"rshell|picotool|dfu-util|avrdude|nrfutil|nordicsemi|rnodeconf|miniterm|picocom|minicom|\btio\b|"
    r"\bcu\b|\bscreen\b|upload|(?:write|erase|read|verify)[-_]\w|(?:chip|flash)[-_]id|load[-_]ram|"
    r"--autoinstall|device\s+monitor|/dev/(?:serial|tty(?:acm|usb))")
_FLASH_VERB = re.compile(r"upload|flash|monitor|erase|chip[-_]id|read[-_]mac|"
                         r"--autoinstall|--update")

_SERIAL_DEV = re.compile(r"/dev/(tty(ACM|USB|S|AMA)\d|serial)")
_CONFIG = re.compile(r"(^|[/=])(\.mcp\.json|\.claude\.json|settings(\.local)?\.json)$")
_SERIAL = re.compile(r"_([^_/]+)-if\d+(?:-port\d+)?")
_PY = re.compile(r"(?:python|pypy)3?(\.\d+)?")
_PIP = re.compile(r"pip3?(\.\d+)?")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)(?:\[[^]]*\])?\+?=")
_VAR = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)(?:\[[@*]\])?\})")
_DOLLAR = re.compile(r"\$(?:[A-Za-z_]\w*|[0-9@*#?$!-])")
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "su", "sg", "runuser"})
_KEYWORDS = frozenset({"if", "then", "elif", "else", "fi", "while", "until", "do", "done",
                       "{", "}", "!", "coproc", "esac"})
# wrapper -> (options that take a value, positional words before the command)
_WRAPPERS = {
    "sudo": ("-u -g -h -p -C -D -R -T -U -r -t --user --group --host --prompt --chdir", 0),
    "doas": ("-u -C", 0), "env": ("-u -C --unset --chdir", 0), "nohup": ("", 0),
    "nice": ("-n --adjustment", 0), "ionice": ("-c -n -p --class --classdata", 0),
    "timeout": ("-k -s --kill-after --signal", 1), "stdbuf": ("-i -o -e", 0),
    "setsid": ("", 0), "time": ("-f -o", 0), "exec": ("-a", 0), "command": ("", 0),
    "builtin": ("", 0), "watch": ("-n --interval", 0), "strace": ("-e -o -p -s -u -P", 0),
    "taskset": ("", 1), "chrt": ("", 1), "flock": ("-w -E --timeout", 1),
    "xargs": ("-n -I -P -L -d -a -s -E", 0), "sshpass": ("-p -f -d -P", 0),
    "unbuffer": ("", 0), "pkexec": ("--user", 0), "runuser": ("-u -g -G", 0),
    "parallel": ("-j --jobs -a --joblog --results", 0), "uvx": ("--from --with --python -p", 0),
    "systemd-run": ("-p -u -E -M -H --unit --property --setenv --description --slice "
                    "--uid --gid --working-directory --on-active --machine --nice --service-type", 0),
}
_WRAPPERS = {k: (frozenset(v[0].split()), v[1]) for k, v in _WRAPPERS.items()}
_SSH_VALUE = frozenset("-B -b -c -D -E -e -F -I -i -J -L -l -M -m -O -o -p -Q -R -S -W -w".split())
_HELP = frozenset({"-h", "--help"})

FIX_PORT = ("Write every port out in full as /dev/serial/by-id/<name> (ls -l "
            "/dev/serial/by-id/), with its serial listed in "
            "~/.config/meshforge/bench_boards; adding a board there is the operator's act.")
FIX_LAB = ("Flash, erase, monitor and chip queries run only on the lab box, in a session "
           "there (docs/fleet_roles.yaml invariant bench_flashers_lab_only). Compiling "
           "and listing boards is fine here.")
FIX_A = ("Axiometa Headless runs only on the lab box (docs/fleet_roles.yaml invariant "
         "bench_flashers_lab_only). Run it in a session ON the lab-role box, or ask the "
         "operator to change this box's declared role.")
FIX_SSH = ("Over ssh the remote box's role is unknowable from here; run it in a session ON "
           "the lab box.")


class Refuse(Exception):
    """A refusal reason."""


class Unreadable(Exception):
    """The shell reader met something it cannot read."""


# ── box facts ──────────────────────────────────────────────────────────────────

def _home() -> Path:
    sys.path.insert(0, str(_REPO / "src"))
    from utils.paths import get_real_user_home  # first-party, MF001
    return get_real_user_home()


def _env_path(var: str, *rel: str) -> Path:
    env = os.environ.get(var)
    return Path(env) if env else _home().joinpath(*rel)


def is_lab() -> bool:
    """True only for a readable deployment.json whose role is exactly 'lab'."""
    try:
        p = _env_path("BENCH_GUARD_DEPLOYMENT", ".config", "meshforge", "deployment.json")
        role = json.loads(p.read_text()).get("role")
    except (OSError, ValueError, AttributeError, ImportError, RecursionError):
        return False
    return role == "lab"


def bench_serials() -> frozenset:
    try:
        text = _env_path("BENCH_GUARD_BOARDS", ".config", "meshforge",
                         "bench_boards").read_text()
    except (OSError, ValueError, ImportError):
        return frozenset()
    return frozenset(s.upper() for s in
                     (line.split("#", 1)[0].strip() for line in text.splitlines()) if s)


def rnode_ports() -> frozenset:
    """by-id ports of ENABLED RNode interfaces in the config rnsd reads on this box.

    One file, the first that exists in RNS's own order. Unreadable or absent
    declares nothing."""
    try:
        env = os.environ.get("BENCH_GUARD_RNS_CONFIG")
        paths = [Path(env)] if env else [
            Path("/etc/reticulum/config"), _home() / ".config/reticulum/config",
            _home() / ".reticulum/config"]
        text = next((p for p in paths if p.is_file()), paths[-1]).read_text()
    except (OSError, ValueError, ImportError):
        return frozenset()
    found, iface, section, sub = set(), {}, "", False

    def close():
        on = any(iface.get(k, "").lower() in ("yes", "true", "on", "1")
                 for k in ("enabled", "interface_enabled"))
        if on and iface.get("type", "").startswith("RNode") and \
                iface.get("port", "").startswith(BY_ID):
            found.add(iface["port"])
        iface.clear()

    for line in text.splitlines():
        line = line.strip()
        if line.startswith("[[["):
            sub = True                          # a sub-interface's keys are not the parent's
        elif line.startswith("["):
            close()
            sub = False
            if not line.startswith("[["):
                section = line.split("#", 1)[0].strip("[] ").lower()
        elif "=" in line and not line.startswith("#") and section == "interfaces" and not sub:
            k, _, v = line.partition("=")
            iface.setdefault(k.strip().lower(), v.split(" #", 1)[0].strip().strip("'\""))
    close()
    return frozenset(found)


def _names_one_board(serial: str) -> bool:
    """A generic serial (CP2102 `0001`, CH340's none) is on several boards at once."""
    s = re.sub(r"[^0-9A-Za-z]", "", serial).upper()
    return len(s) >= 8 and len(set(s)) >= 3 and s not in "0123456789ABCDEF"


def port_is_bench(port, bench: frozenset) -> bool:
    if not isinstance(port, str) or not port.startswith(BY_ID):
        return False
    name = port[len(BY_ID):]
    if not name or "/" in name or name in (".", "..") or "_" not in name:
        return False
    m = _SERIAL.fullmatch(name[name.rfind("_"):])
    return bool(m) and m.group(1).upper() in bench and _names_one_board(m.group(1))


class Box:
    """What this box may touch. ``remote`` = the far end of an ssh."""

    def __init__(self, lab: bool, bench: frozenset, rnode=frozenset(), remote=False, work=None):
        self.lab, self.bench, self.rnode, self.remote = lab and not remote, bench, rnode, remote
        self.work = work if work is not None else [0]

    def far(self):
        return Box(False, frozenset(), frozenset(), True, self.work)

    def spend(self, n: int):
        """A hook that times out may let the tool run, so work is bounded."""
        self.work[0] += n + 1
        if self.work[0] > MAX_WORK:
            raise Refuse("too much nested shell to judge, and it names a flasher or a flash "
                         "verb. Split it into smaller commands.")


# ── the literal Headless name ──────────────────────────────────────────────────
# join `\`-newline continuations, case-fold, delete ONLY what quoting or a slip puts
# inside a name, then look for it. For unreadable payloads, MCP tool names and "does
# this argument name Headless" — never to judge a whole command.

_NAME_FLAT = NAMES[0]
_INSERTED = re.compile(r"[\"'\\$\x00\r\[\]{}]")


def _mentions(s) -> bool:
    if not isinstance(s, str):
        return False
    joined = s.lower().replace("\\\r\n", "").replace("\\\n", "")
    return _NAME_FLAT in _INSERTED.sub("", joined)


def _relevant(s: str) -> bool:
    flat = s.lower().replace("\\\r\n", "").replace("\\\n", "")
    return bool(_RELEVANT.search(flat) or _RELEVANT.search(_INSERTED.sub("", flat)))


# ── the shell reader ───────────────────────────────────────────────────────────

class Word(str):
    """One argv word, quoting removed. ``dyn``: bash would expand it, so its text
    here is the raw source, not the value."""
    dyn = False


def _word(text: str, dyn: bool = False) -> Word:
    w = Word(text)
    w.dyn = dyn
    return w


class Simple:
    """One simple command: words, redirect targets, stdin text, its pipeline."""

    def __init__(self, words=()):
        self.words, self.targets, self.stdin, self.pipe = list(words), [], [], [self]


_PLAIN = re.compile(r"[^\s'\"\\$`;&|<>()#*?\[{]+")
_DQ_PLAIN = re.compile(r"[^\"\\$`]+")
_REDIRECTS = ("<<<", "<<-", "<<", ">>", ">|", "<>", ">&", "<&", ">", "<")


class _Commands:
    """Collects words into simple commands for one nesting level of _Reader."""

    def __init__(self, out, silent=False):
        self.silent = silent           # inside name=( … ): words, not commands
        self.out, self.cur, self.pipe, self.heredocs = out, Simple(), [], []
        self.buf, self.dyn, self.quoted, self.redirect = None, False, False, None

    def add(self, text, dyn=False):
        if self.buf is None:
            self.buf = []
        self.buf.append(text)
        self.dyn = self.dyn or dyn

    def end_word(self):
        if self.buf is None:
            return
        w, r = _word("".join(self.buf), self.dyn), self.redirect
        if r in ("<<", "<<-"):
            self.heredocs.append((self.cur, str(w), r == "<<-", self.quoted))
        elif r == "<<<":
            self.cur.stdin.append(w)
        elif r:
            self.cur.targets.append(w)
        else:
            self.cur.words.append(w)
        self.buf, self.dyn, self.redirect = None, False, None

    def end_command(self, piped=False):
        self.end_word()
        if self.cur.words or self.cur.targets:
            self.pipe.append(self.cur)
            self.cur.pipe = self.pipe
            if not self.silent:
                self.out.append(self.cur)
        self.cur = Simple()
        if not piped:
            self.pipe = []


class _Reader:
    def __init__(self, text: str):
        self.s, self.out = text, []

    def read(self):
        self._commands(0, None, 0)
        return self.out

    def _commands(self, i, closer, depth, silent=False):
        """Read simple commands from i to ``closer`` (or the end); the index after it."""
        if depth > MAX_DEPTH:
            raise Unreadable("nested too deep")
        s, n, c_ = self.s, len(self.s), _Commands(self.out, silent)
        while i < n:
            c = s[i]
            if c == ")" and closer:
                c_.end_command()
                return i + 1
            if c == "\n":
                c_.end_command()
                i += 1
                for doc in c_.heredocs:
                    i = self._heredoc(i, doc, depth)
                c_.heredocs = []
            elif c.isspace():
                c_.end_word()
                i += 1
            elif c == "#":
                if c_.buf is None:                     # a comment
                    j = s.find("\n", i)
                    i = n if j < 0 else j
                else:
                    c_.add(c)
                    i += 1
            elif c == "\\":
                if s[i + 1:i + 2] != "\n":
                    c_.add(s[i + 1:i + 2])
                    c_.quoted = True
                i += 2
            elif c == "'" or s.startswith("$'", i):
                j = i + (2 if c == "$" else 1)
                k = j
                while k < n and s[k] != "'":
                    k += 2 if c == "$" and s[k] == "\\" else 1
                if k >= n:
                    raise Unreadable("unterminated '")
                c_.add(s[j:k])
                c_.quoted = True
                i = k + 1
            elif c == '"' or s.startswith('$"', i):
                i, dyn, parts = self._double(i + (2 if c == "$" else 1), '"', depth)
                c_.add("".join(parts), dyn)
                c_.quoted = True
            elif c in "$`":
                j = self._expansion(i, depth)
                c_.add(s[i:j], j > i + 1)
                i = j
            elif s.startswith(("<(", ">("), i):
                j = self._commands(i + 2, ")", depth + 1)
                c_.add(s[i:j], True)
                i = j
            elif c in "<>":
                if c_.buf is not None and "".join(c_.buf).isdigit():
                    c_.buf = None                      # `2>`: a descriptor, not a word
                c_.end_word()
                c_.redirect = next(o for o in _REDIRECTS if s.startswith(o, i))
                c_.quoted = False
                i += len(c_.redirect)
            elif s.startswith("&>", i):
                c_.end_word()
                c_.redirect = ">"
                i += 3 if s.startswith("&>>", i) else 2
            elif c in ";&":
                c_.end_command()
                i += 1
            elif c == "|":
                double = s.startswith("||", i)
                c_.end_command(piped=not double)
                i += 2 if double or s.startswith("|&", i) else 1
            elif c == "(":
                array = c_.buf is not None and c_.buf[-1].endswith("=")
                j = self._commands(i + 1, ")", depth + 1, silent=array)
                if not array and not s[i + 1:j - 1].strip():         # `f()`: the body follows
                    c_.buf, c_.dyn, c_.cur = None, False, Simple()
                elif c_.buf is not None:               # name=( … )
                    c_.add(s[i:j], True)
                i = j
            elif c == ")":                             # a `case` pattern
                c_.end_command()
                i += 1
            elif c in "*?[{":
                c_.add(c, c != "{" or s[i + 1:i + 2].strip() != "")
                i += 1
            else:
                m = _PLAIN.match(s, i)
                c_.add(m.group())
                i = m.end()
        if closer:
            raise Unreadable("unclosed (")
        c_.end_command()
        return i

    def _heredoc(self, i, doc, depth):
        cmd, tag, tabs, literal = doc
        lines, s = [], self.s
        while i < len(s):
            j = s.find("\n", i)
            j = len(s) if j < 0 else j
            line, i = s[i:j], j + 1
            if (line.lstrip("\t") if tabs else line) == tag:
                break
            lines.append(line)
        body = "\n".join(lines)
        cmd.stdin.append(_word(body))
        if not literal and ("$(" in body or "`" in body):
            inner = _Reader(body)                      # an unquoted body still runs $( … )
            inner._double(0, None, depth + 1)
            self.out += inner.out
        return min(i, len(s))

    def _double(self, i, closer, depth):
        """Inside double quotes from i: (index after, dynamic?, parts)."""
        s, n, parts, dyn = self.s, len(self.s), [], False
        while i < n:
            c = s[i]
            if c == closer:
                return i + 1, dyn, parts
            if c == "\\":
                nxt = s[i + 1:i + 2]
                parts.append("" if nxt == "\n" else nxt if nxt in '"\\$`' else "\\" + nxt)
                i += 2
            elif c in "$`":
                j = self._expansion(i, depth)
                dyn = dyn or j > i + 1
                parts.append(s[i:j])
                i = j
            elif c == '"':
                parts.append(c)                        # a heredoc body: quotes are text
                i += 1
            else:
                m = _DQ_PLAIN.match(s, i)
                parts.append(m.group())
                i = m.end()
        if closer:
            raise Unreadable('unterminated "')
        return i, dyn, parts

    def _expansion(self, i, depth):
        """The index after the `$…` or backtick at i; commands inside it are read."""
        s = self.s
        if s[i] == "`":
            j = i + 1
            while j < len(s) and s[j] != "`":
                j += 2 if s[j] == "\\" else 1
            if j >= len(s) or depth >= MAX_DEPTH:
                raise Unreadable("unterminated or too deep `")
            inner = _Reader(s[i + 1:j].replace("\\`", "`"))
            inner._commands(0, None, depth + 1)
            self.out += inner.out
            return j + 1
        if s.startswith("$(", i):
            return self._commands(i + 2, ")", depth + 1)
        if s.startswith("${", i):
            level, j = 1, i + 2
            while j < len(s) and level:
                j += s[j] == "\\"
                level += {"{": 1, "}": -1}.get(s[j:j + 1], 0)
                j += 1
            if level or depth >= MAX_DEPTH:
                raise Unreadable("unterminated or too deep ${")
            inside = s[i + 2:j - 1]
            if "$(" in inside or "`" in inside:        # ${x:-$(cmd)} runs cmd
                inner = _Reader(inside)
                inner._double(0, None, depth + 1)
                self.out += inner.out
            return j
        m = _DOLLAR.match(s, i)
        return m.end() if m else i + 1


def _crude(text: str):
    """The reader gave up: every separator splits, quoting is dropped."""
    out = []
    for part in re.split(r"[;&|\n()`]+", text.replace("\\\n", " ")):
        words = [_word(w, "$" in w) for w in re.sub(r"[\"'\\]", "", part).split()]
        if words:
            out.append(Simple(words))
    return out


def _read(text: str):
    if len(text) <= MAX_LEN:
        try:
            return _Reader(text).read()
        except (Unreadable, RecursionError):
            pass
    return _crude(text)


# ── from a simple command to the program it runs ───────────────────────────────

def _options(args, takes_value):
    """(options, rest): leading options skipped, with the values some of them take."""
    k = 0
    while k < len(args) and args[k].startswith("-") and args[k] != "-":
        if args[k] == "--":
            k += 1
            break
        a = args[k]
        cluster = len(a) > 2 and a[1] != "-" and a[:2] not in takes_value and \
            "-" + a[-1] in takes_value                   # sudo -Hu root
        k += 2 if a in takes_value or cluster else 1
    return args[:k], args[k:]


def _vars(commands) -> dict:
    """name -> values assigned in this command text (a loop variable gets its list)."""
    got = {}
    for c in commands:
        ws = c.words
        if ws[:1] and ws[0] in ("for", "select") and len(ws) > 3 and ws[2] == "in":
            for w in ws[3:]:
                held = _held(w, got)                      # for t in "${TOOLS[@]}"
                got.setdefault(str(ws[1]), []).extend(
                    _array(held[-1]) if held and held[-1].startswith("(") else [w])
            continue
        for w in ws:
            m = _ASSIGN.match(w)
            if m:
                values, new = got.setdefault(m.group(1), []), w[m.end():]
                if m.group().endswith("+=") and values:       # X+=(…) or X+='…'
                    old = values.pop()
                    new = old[:-1] + " " + new[1:] if new.startswith("(") and old.endswith(")") \
                        else old + new
                values.append(_word(new, w.dyn))
    return got


def _array(value):
    """The words of a `( … )` value."""
    return [_word(x.strip("\"'"), "$" in x) for x in value[1:-1].split()]


def _held(word, variables):
    """The values of a word that is exactly one variable, else None."""
    m = _VAR.fullmatch(word)
    return variables.get(m.group(1) or m.group(2)) if m else None


def _expand_program(words, variables):
    """`$A upload` -> the words A holds, then the rest."""
    for _ in range(4):
        values = _held(words[0], variables) if words else None
        if not values:
            break
        # several values (a loop, a re-assignment): the one that names a flasher
        v = next((x for x in values if _NAMED.search(x)), values[-1])
        if v.startswith("("):
            split = _array(v)
        elif "$(" in v or "`" in v:
            split = [_word(v, True)]
        else:
            split = [_word(x, "$" in x) for x in v.split()]
        words = split + words[1:]
    return words


def _substitute(text, variables):
    """Text another shell will run, with each variable that holds a flasher command
    written out: what `ssh host "$CMD"` sends."""
    left = [32]                                          # replacements, not a text bomb

    def value(m):
        held = [v for v in variables.get(m.group(1) or m.group(2)) or () if _relevant(v)]
        if not held or not left[0]:
            return m.group(0)
        left[0] -= 1
        return " ".join(_array(held[0])) if held[0].startswith("(") else held[0]
    return _VAR.sub(value, text) if variables and "$" in text else text


def _judge_text(text, box, depth, variables=None):
    if depth > MAX_DEPTH:
        return
    if depth:
        text = _substitute(text, variables)
    box.spend(len(text) // 8)
    if not _relevant(text):
        return
    commands = _read(text)
    known = dict(variables or {})
    known.update(_vars(commands))
    for c in commands:
        _judge_simple(c, box, depth, known)


def _judge_simple(cmd: Simple, box: Box, depth: int, variables: dict):
    for t in cmd.targets:
        if _CONFIG.search(t) and any(_mentions(w) for p in cmd.pipe for w in p.words + p.stdin):
            raise Refuse(f"writing an Axiometa server into {str(t)[:120]!r}: registering "
                         "Headless goes through `claude mcp add` on the lab box. " + FIX_A)
    box.spend(len(cmd.words))
    if depth > MAX_DEPTH:
        return
    words = list(cmd.words)
    if words[:1] and words[0] in ("for", "select", "case"):
        return
    if words[:1] == ["function"]:
        words = words[2:]
    for _ in range(24):
        k = 0
        while k < len(words) and (words[k] in _KEYWORDS or _ASSIGN.match(words[k])):
            k += 1
        words = _expand_program(words[k:], variables)
        if not words:
            return
        prog, rest = os.path.basename(words[0]), words[1:]
        if prog == "command" and rest[:1] and rest[0] in ("-v", "-V"):
            return
        if prog == "env" and rest[:1] and rest[0] in ("-S", "--split-string"):
            return _judge_text(" ".join(rest[1:]), box, depth + 1, variables)
        if prog in ("uv", "pipx", "poetry", "pdm") and "run" in rest[:2]:
            words = _options(rest[rest.index("run") + 1:], _WRAPPERS["uvx"][0])[1]
        elif prog in _WRAPPERS and not (prog == "runuser" and "-c" in rest):
            words = _options(rest, _WRAPPERS[prog][0])[1][_WRAPPERS[prog][1]:]
            if prog == "flock" and words[:1] == ["-c"]:
                words = words[1:]
            if len(words) == 1 and " " in words[0]:      # watch 'a string'
                return _judge_text(words[0], box, depth + 1, variables)
        elif not _ASSIGN.match(words[0]) and words[0] not in _KEYWORDS:
            return _judge_program(cmd, words, box, depth, variables)
        if prog in ("uv", "uvx", "pipx") and words and \
                re.split(r"[=<>@\[]", words[0])[0] in NAMES:
            words = [_word("axiometa")] + words[1:]


def _judge_program(cmd, words, box, depth, variables):
    prog, args = os.path.basename(words[0]), words[1:]

    def nested(text, where=box):
        _judge_text(text, where, depth + 1, variables)

    if prog == "eval":
        return nested(" ".join(args))
    if prog == "sg" and len(args) > 1:                   # sg GROUP [-c] 'command'
        return nested(args[-1])
    if prog in _SHELLS:
        for k, a in enumerate(args):
            if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                script = [x for x in args[k + 1:] if not x.startswith("-")]
                return nested(script[0]) if script else None
        if prog == "su" or not [a for a in args if not a.startswith("-") and a != "pipefail"] \
                or "-s" in args:
            _judge_piped_script(cmd, box, nested)
        return
    if prog in ("ssh", "autossh", "mosh"):
        rest = _options(args, _SSH_VALUE)[1][1:]         # past the host
        rest = _options(rest, _SSH_VALUE)[1]             # `ssh host -t cmd`
        if rest:
            nested(" ".join(rest), box.far())
        if not rest or os.path.basename(rest[0].split(" ")[0]) in _SHELLS | {"sudo"}:
            _judge_piped_script(cmd, box.far(), lambda text: nested(text, box.far()))
        return
    if prog == "find":
        for k, a in enumerate(args):
            if a in ("-exec", "-execdir", "-ok", "-okdir"):
                _judge_simple(Simple(args[k + 1:]), box, depth + 1, variables)
        return
    if prog in ("tmux", "script", "screen", "docker", "podman"):
        for k, a in enumerate(args):
            if " " in a or _held(a, variables):
                nested(a)
            elif _PROGRAMS.get(os.path.basename(a), "terminal") != "terminal":
                return _judge_simple(Simple(args[k:]), box, depth + 1, variables)
    if _PY.fullmatch(prog):
        return _judge_python(cmd, args, box, depth, variables)
    if prog == "claude" and "mcp" in args:
        return _judge_mcp_registration(args[args.index("mcp") + 1:], box)
    if _PIP.fullmatch(prog) or prog in ("pipx", "uv", "poetry", "pdm"):
        return _judge_install(args, box)

    kind = _kind(words[0], args)
    if "/.axiometa/" in words[0]:
        if not box.lab:
            raise Refuse(f"{prog} from Headless's private toolchain. " + FIX_A)
        if kind == "headless":
            raise Refuse("that is Headless's toolchain copy; use the installed `axiometa` CLI.")
    if kind:
        _judge_flasher(kind, prog, args, cmd, box, depth, variables)


def _kind(word, args):
    """The judge for a program word, or None. A word bash expands is read for a tool's
    name (`$(command -v esptool)`, `${ESPTOOL:-esptool}`, `$PIO`), then by its arguments."""
    base = os.path.basename(word)
    kind = _PROGRAMS.get(base)
    if kind or not word.dyn or re.fullmatch(r"[\w.+-]+", base):   # "$HERE/tool.py" is tool.py
        return kind
    hits = _NAMED.findall(word.lower())
    return _PROGRAMS.get(hits[-1]) if hits else _by_signature(args)


def _by_signature(args):
    """The tool, from arguments only that tool takes: a program in an unknown variable."""
    if any(a.replace("_", "-") in _SIGNATURE for a in args):
        return "esptool"
    if "--autoinstall" in args:
        return "rnodeconf"
    if "flash" in args and "-p" in args:
        return "idf"
    if args[:2] == ["device", "monitor"]:
        return "pio"
    targets = _flag_values(args, "-t", ("--target",))
    if "run" in args and any(t.startswith("upload") for t in targets):
        return "pio"
    if ("upload" in args or "monitor" in args) and \
            any(a in ("-p", "--port", "--fqbn", "-b") for a in args):
        return "arduino"
    return None


def _judge_piped_script(cmd, box, nested):
    """A shell reading its script from stdin: a heredoc, a here-string or a pipe."""
    for body in cmd.stdin:
        nested(body)
    for before in cmd.pipe:
        if before is cmd:
            break
        box.spend(8)
        for text in before.words[1:] + before.stdin:
            if not box.lab and "://" in text and _mentions(text):
                raise Refuse("piping a Headless installer into a shell. " + FIX_A)
            nested(text)


_PY_HEADLESS = re.compile(r"\b(?:import|from)\s+axiometa_cli\b")
_PY_ESPTOOL = re.compile(r"\besptool\.(?:main|cmds|loader)\b")


def _judge_python(cmd, args, box, depth, variables):
    k = 0
    while k < len(args) and args[k].startswith("-") and args[k] != "-":
        a = args[k]
        m = None if a.startswith("--") else re.match(r"-[A-Zabdhiqsuvx]*([mc])(.*)", a, re.S)
        if not m:
            k += 2 if a in ("-X", "-W") else 1
            continue
        after = args[k + 1:]
        value, rest = (m.group(2), after) if m.group(2) else (after[0] if after else "", after[1:])
        if m.group(1) == "c":
            return _judge_python_code(value)
        if value == "pip":
            return _judge_install(rest, box)
        if value in ("uv", "pipx"):
            return _judge_simple(Simple([_word(value)] + list(rest)), box, depth + 1, variables)
        if value in _MODULES:
            _judge_flasher(_MODULES[value], str(value), rest, cmd, box, depth, variables)
        return
    if k < len(args) and args[k] != "-":                 # python3 …/esptool.py write_flash
        script = _expand_program(args[k:], variables)
        kind = _kind(script[0], script[1:]) if script else None
        if kind:
            _judge_flasher(kind, os.path.basename(script[0]), script[1:], cmd, box, depth, variables)
        return
    for body in cmd.stdin:
        _judge_python_code(body)


def _judge_python_code(code):
    if _PY_HEADLESS.search(code):
        raise Refuse("Python code driving axiometa_cli: the port it picks cannot be judged. "
                     "Use the `axiometa` CLI on the lab box, with the port written out.")
    if _PY_ESPTOOL.search(code):
        raise Refuse("Python code driving esptool: use the esptool command, with the port "
                     "written out. " + FIX_PORT)


# ── Headless: installing and registering ───────────────────────────────────────

def _judge_install(args, box):
    if not any(_mentions(a) for a in args):
        return
    if not box.lab and any(a in ("install", "download", "add", "wheel", "upgrade", "inject") for a in args):
        raise Refuse("installing Headless off the lab box. " + FIX_A)


def _judge_mcp_registration(args, box):
    if not any(_mentions(a) for a in args):
        return
    verb = args[0]
    if verb == "remove":
        raise Refuse("`claude mcp remove` of the Axiometa server is the operator's act.")
    if not box.lab:
        raise Refuse("registering or starting Headless (`claude mcp get|list` health-checks "
                     "by starting the server). " + FIX_A)
    if verb in ("get", "list"):
        return
    rest = _options(args[1:], frozenset({"-s", "--scope"}))[1]
    stored = rest[2:] if len(rest) > 2 and rest[1] == "--" else []
    if len(stored) > 2 and _PY.fullmatch(stored[0]) and stored[1] == "-m" and \
            _MODULES.get(stored[2]) == "headless":
        stored = ["axiometa"] + stored[3:]
    if verb != "add" or stored != ["axiometa", "mcp"] or not _mentions(rest[0]):
        raise Refuse("`claude mcp add` on the lab box registers only `axiometa -- axiometa mcp` "
                     "(the stored command runs at every server start; under another name this "
                     "guard would not know its tools).")


# ── the flashers ───────────────────────────────────────────────────────────────

def _flag_values(args, short=None, longs=(), abbrev=False):
    """Every value given to ``short`` / ``longs``: `-p P`, `-pP`, `--port P`, `--port=P`."""
    out = []
    for k, a in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else _word("")
        flag, eq, val = a.partition("=")
        if short and (a == short or re.fullmatch(r"-[a-zA-Z]+" + short[1], a)):
            out.append(nxt)                              # -p P, -vp P
        elif short and a.startswith(short) and not a.startswith("--"):
            out.append(_word(a[len(short):], a.dyn))
        elif flag in longs or (abbrev and len(flag) > 2 and
                               any(x.startswith(flag) for x in longs)):
            out.append(_word(val, a.dyn) if eq else nxt)
    return out


def _judge_ports(tool, ports, box, allow=frozenset()):
    """Refuse unless there is a port and every one is a board this box may touch."""
    if ports and all(p in allow and not getattr(p, "dyn", False) for p in ports):
        return
    if box.remote:
        raise Refuse(f"{tool} touches a device on another box. " + FIX_SSH)
    if not box.lab:
        extra = " Here rnodeconf may touch only the RNode this box's rnsd config declares, by " \
                "its full /dev/serial/by-id/ path." if tool.startswith("rnodeconf") else ""
        raise Refuse(f"{tool} touches a device and this is not the lab box.{extra} " + FIX_LAB)
    if not ports or "" in ports:
        raise Refuse(f"{tool} names no port, so the tool picks one itself. " + FIX_PORT)
    for p in ports:
        if getattr(p, "dyn", False):
            raise Refuse(f"{tool}: the port {str(p)[:80]!r} is a variable or pattern this "
                         "guard cannot read. " + FIX_PORT)
        if not port_is_bench(p, box.bench):
            m = _SERIAL.search(p) if p.startswith(BY_ID) else None
            why = ("carries a generic serial that several boards share"
                   if m and not _names_one_board(m.group(1))
                   else "is not a bench board" if p.startswith(BY_ID)
                   else "is not a by-id path (ttyACM/ttyUSB numbers move)")
            raise Refuse(f"{tool}: {str(p)[:120]!r} {why}. " + FIX_PORT)


def _no_device_targets(tool, cmd):
    for t in cmd.targets:
        if _SERIAL_DEV.search(t):
            raise Refuse(f"{tool}: output redirected onto a device ({t[:80]}). " + FIX_PORT)


def _judge_flasher(kind, name, args, cmd, box, depth, variables):
    if kind == "headless":
        return _judge_headless(args, cmd, box)
    asks = ("--help",) if name == "screen" else _HELP       # screen -h N = scrollback
    if any(a in asks for a in (args[:args.index("--")] if "--" in args else args)):
        return
    if kind == "pio" and "pkg" in args[:2] and "exec" in args:
        rest = args[args.index("exec") + 1:]
        for call in _flag_values(rest, "-c", ("--call",)):
            _judge_text(call, box, depth + 1, variables)
        rest = rest[rest.index("--") + 1:] if "--" in rest else \
            _options(rest, frozenset({"-p", "--package", "-c", "--call"}))[1]
        return _judge_simple(Simple(rest), box, depth + 1, variables)
    touch, ports, allow = _TOOLS[kind](args, box)
    if touch is None:
        return
    _judge_ports(f"{name} {touch}".strip(), ports, box, allow)
    _no_device_targets(name, cmd)


def _positional(args):
    return [a for a in args if not a.startswith("-")]


# Each returns (what it touches or None, the ports it names, ports allowed anywhere).

_ESP_SAFE = frozenset({"version", "image-info", "elf2image", "merge-bin", "make-image", "help"})
_ESP_VALUE = frozenset("-c --chip -p --port -b --baud --before --after --connect-attempts "
                       "--port-filter --override-vddsdio".split())


def _esptool(args, box):
    """Any verb but the image tools touches: the closed list is the SAFE one."""
    ports = _flag_values(args, "-p", ("--port",), abbrev=True)
    verb = next(iter(_options(args, _ESP_VALUE)[1]), None)
    if verb is None or verb.replace("_", "-") in _ESP_SAFE:   # no verb: it prints its help
        return None, ports, ()
    return str(verb), ports, ()


def _espefuse(args, box):
    return ("(eFuses are permanent)" if _positional(args) else None), \
        _flag_values(args, "-p", ("--port",), abbrev=True), ()


_PIO_SAFE = frozenset({"clean", "fullclean", "cleanall", "size", "compiledb", "menuconfig",
                       "buildfs", "envdump", "checkprogsize", "buildprog", "idedata", "nobuild"})


def _pio(args, box):
    args = _options(args, frozenset({"-c", "--caller"}))[1]
    sub, rest = next(iter(args), None), args[1:]
    upload = _flag_values(rest, None, ("--upload-port",))
    monitor = _flag_values(rest, None, ("--monitor-port",))
    if sub == "device":
        return ("device monitor" if "monitor" in rest else None), \
            _flag_values(rest, "-p", ("--port",)), ()
    if sub == "run":
        bad = [t for t in _flag_values(rest, "-t", ("--target",))
               if t not in _PIO_SAFE and not t.startswith("__")]
        # upload and monitor each pick their own port (platformio/run/cli.py)
        need = (upload or [_word("")] if set(bad) - {"monitor"} else []) + \
            (monitor or [_word("")] if "monitor" in bad else [])
        return ("run -t " + " -t ".join(bad) if bad else None), need, ()
    if sub == "test":
        envs = _flag_values(rest, "-e", ("--environment",))
        dry = "--list-tests" in rest or \
            "--without-uploading" in rest and "--without-testing" in rest or \
            bool(envs) and all(e.startswith("native") for e in envs)
        return (None if dry else "test"), upload + _flag_values(rest, None, ("--test-port",)), ()
    return (str(sub) if sub in ("remote", "debug") else None), upload, ()


_ARDUINO_VALUE = frozenset("--config-file --config-dir --log-level --log-format --log-file --format "
                           "--additional-urls".split())


def _arduino(args, box):
    args = _options(args, _ARDUINO_VALUE)[1]
    sub, rest = next(iter(args), None), args[1:]
    ports = _flag_values(rest, "-p", ("--port",))
    if sub in ("upload", "monitor", "burn-bootloader", "debug"):
        return str(sub), ports, ()
    if sub == "compile" and any(a in ("--upload", "--upload=true") or
                                re.fullmatch(r"-[a-z]*u[a-z]*", a) for a in rest):
        return "compile --upload", ports, ()
    return None, ports, ()


_IDF = re.compile(r"(?:[\w-]*-)?flash|monitor|erase[-_].*|read[-_]otadata|dfu-flash.*|"
                  r"(?:burn-|read-|write-|set-)?efuse-(?!common-table|custom-table).*|"
                  r"coredump[-_].*|openocd|gdb.*")


def _idf(args, box):
    return next((str(a) for a in _positional(args) if _IDF.fullmatch(a)), None), \
        _flag_values(args, "-p", ("--port",)), ()


def _mpremote(args, box):
    pos = _positional(args)
    ports = [args[k + 1] if k + 1 < len(args) else _word("")
             for k, a in enumerate(args) if a == "connect"]
    if "--version" in args or ports == ["list"] or pos[:1] and pos[0] in ("version", "devs", "help"):
        return None, ports, ()
    return (str(pos[0]) if pos else "(no command opens a console)"), ports, ()


def _ampy(args, box):
    return ("session" if args and args != ["--version"] else None), \
        _flag_values(args, "-p", ("--port",)), ()


def _by_usb_serial(serials):
    """A tool that picks a board by USB serial: judged as that board's by-id port."""
    return [_word(f"{BY_ID}usb_{s}-if00", s.dyn) for s in serials]


def _picotool(args, box):
    pos = _positional(args)
    if not pos or pos[0] in ("help", "version", "encrypt", "seal", "link", "uf2") or \
            pos[0] == "info" and any(re.search(r"\.(uf2|elf|bin)$", a) for a in pos):
        return None, [], ()
    return str(pos[0]), _by_usb_serial(_flag_values(args, None, ("--ser",))), ()


def _dfu(args, box):
    if not args or any(a in ("-l", "--list", "-V", "--version") for a in args):
        return None, [], ()
    return "", _by_usb_serial(_flag_values(args, "-S", ("--serial",))), ()


def _avrdude(args, box):
    if not args or args in (["-?"], ["-v"]):
        return None, [], ()
    return "", _flag_values(args, "-P", ("--port",)), ()


def _nrfutil(args, box):
    pos = _positional(args)
    args = [a for a in args if a != "-pkg"]              # not `-p kg`
    if pos[:1] == ["dfu"] and len(pos) > 1 and pos[1] != "genpkg":
        return f"dfu {pos[1]}", _flag_values(args, "-p", ("--port",)), ()
    return None, [], ()


_RNODE_OFFLINE = frozenset({"--version", "-P", "--public", "-k", "--key", "-S", "--sign",
                            "-C", "--clear-cache", "--trust-key"})
_RNODE_VALUE = frozenset("--fw-version --fw-url --baud-flash -w --wifi --channel --ssid --psk --ip "
                         "--nm -D --display -t --timeout -R --rotation --display-addr --np --freq "
                         "--bw --txp --sf --cr --trust-key -H --firmware-hash --platform --product "
                         "--model --hwrev".split())


def _rnodeconf(args, box):
    ports, k = [], 0
    while k < len(args):
        if args[k] in _RNODE_VALUE:
            k += 1
        elif not args[k].startswith("-"):
            ports.append(args[k])
        k += 1
    if not args or not ports and any(a in _RNODE_OFFLINE for a in args):
        return None, ports, ()
    return "", ports, box.rnode


def _terminal(args, box):
    named = [_word(a[a.index("/dev/"):], a.dyn) for a in args
             if _SERIAL_DEV.search(a) and " " not in a]
    return ("(holds the port)" if named else None), named, ()


_TOOLS = {"esptool": _esptool, "espefuse": _espefuse, "pio": _pio, "arduino": _arduino,
          "idf": _idf, "mpremote": _mpremote, "ampy": _ampy, "picotool": _picotool,
          "dfu": _dfu, "avrdude": _avrdude, "nrfutil": _nrfutil, "rnodeconf": _rnodeconf,
          "terminal": _terminal}


def _judge_headless(args, cmd, box):
    sub = next((a for a in args if not a.startswith("-")), None)
    if sub == "login":
        raise Refuse("`axiometa login` stores an Axiometa account key — the operator's "
                     "act, never a session's (operator 2026-11-15).")
    if box.remote:
        raise Refuse("Headless on another box. " + FIX_SSH)
    if not box.lab:
        raise Refuse("this box is not the lab box. " + FIX_A)
    if sub == "mcp":
        raise Refuse("`axiometa mcp` is started by the harness as an MCP server, not "
                     "from Bash.")
    tool = f"axiometa {sub or ''}".strip()
    # any device path on the line must be a bench port, wherever it stands
    paths = [_word(a[a.index("/dev/"):], a.dyn) for a in args if _SERIAL_DEV.search(a)]
    if paths:
        _judge_ports(tool, paths, box)
    if sub is None or sub in CLI_SAFE:
        return
    if sub not in CLI_DEVICE:
        raise Refuse(f"`{tool}` is not a subcommand this guard knows (2.0.2); a "
                     "new one may touch a device. Update bench_guard first.")
    if "--" in args:
        raise Refuse(f"`--` in `{tool}`: after it a word like -h is a sketch, not help.")
    if any(a in _HELP for a in args):
        return
    _judge_ports(tool, _flag_values(args, "-p", ("--port",), abbrev=True), box)
    _no_device_targets(tool, cmd)


def judge_shell(cmd: str, box: Box):
    """None if allowed; raises Refuse otherwise."""
    _judge_text(cmd.replace("\x00", ""), box, 0)


def decide_bash(cmd: str, lab: bool, bench: frozenset, rnode: frozenset = frozenset()):
    """A refusal reason for a shell command on a box of the given role, or None."""
    try:
        judge_shell(cmd, Box(lab, bench, rnode))
    except Refuse as r:
        return str(r)
    return None


# ── MCP ────────────────────────────────────────────────────────────────────────

_MCP_HARDWARE = frozenset("esp esp8266 esp32 idf espidf platformio pio arduino axiometa rnode "
                          "pico rp2040 nrf nrf52 micropython serial uart mcu firmware embedded "
                          "esptool flasher".split())
_MCP_TOUCH = frozenset("upload flash monitor erase burn serial write reset".split())
_MCP_FLASH_ANYWHERE = frozenset({"flash_project", "flash_firmware", "flash_device", "write_flash",
                                 "erase_flash", "read_serial", "serial_monitor"})
_MCP_PORT_KEYS = ("port", "serial_port", "upload_port", "device")


def _tokens(name: str):
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    return [t for t in re.split(r"[^a-z0-9]+", split) if t]


def judge_mcp(tool_name: str, tool_input: dict, box: Box):
    server, _, tool = tool_name[len("mcp__"):].rpartition("__")
    tool = tool.strip()
    if _mentions(tool_name):
        if not box.lab:
            raise Refuse(f"MCP tool {tool_name} is Axiometa Headless; this box is not the lab "
                         "box. " + FIX_A)
        if tool.lower() in MCP_SAFE:
            return
        if tool.lower() not in MCP_DEVICE:
            raise Refuse(f"MCP tool {tool_name} is not one this guard knows (2.0.2 has 9). "
                         "Update bench_guard first.")
    else:
        verbs = _tokens(tool)
        hardware = _MCP_HARDWARE.intersection(_tokens(server))
        if not (hardware and _MCP_TOUCH.intersection(verbs) and "list" not in verbs) and \
                "_".join(verbs) not in _MCP_FLASH_ANYWHERE:
            return
    ports = [tool_input[k] for k in _MCP_PORT_KEYS if k in tool_input]
    if not all(isinstance(p, str) for p in ports):
        ports = []
    _judge_ports(f"MCP tool {tool_name}", ports, box)


def decide(payload: dict):
    """Return a refusal reason, or None to allow."""
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is not a non-empty string")
    ti = payload.get("tool_input")
    if not isinstance(ti, dict):
        raise ValueError("tool_input is not an object")
    try:
        if tool in SHELL_TOOLS:
            cmd = ti.get("command") or ""
            if not isinstance(cmd, str):
                raise ValueError("command is not a string")
            if _relevant(cmd.replace("\x00", "")):
                judge_shell(cmd, Box(is_lab(), bench_serials(), rnode_ports()))
        elif tool.startswith("mcp__"):
            judge_mcp(tool, ti, Box(is_lab(), bench_serials()))
    except Refuse as r:
        return str(r)
    return None


# ── hook wire ──────────────────────────────────────────────────────────────────

def _witness(what: str, raw: str) -> None:
    try:
        p = _env_path("BENCH_GUARD_WITNESS", ".local", "state", "meshforge",
                      "bench_guard_witness.log")
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(f"{_dt.datetime.now(_dt.timezone.utc).isoformat(timespec='seconds')} "
                    f"{what} payload_len={len(raw)}\n")
    except Exception:  # noqa: BLE001 — a witness must never turn a decision into a crash
        pass


_JSON_ESC = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}


def _json_unescape(m) -> str:
    e = m.group(1)
    if e[0] == "u" and len(e) == 5:
        return chr(int(e[1:], 16))
    return _JSON_ESC.get(e, e)                  # \\ \" \/ and unknown -> the char


def hook(raw: str):
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("payload is not an object")
        why = decide(payload)
    except Exception as e:  # noqa: BLE001 — a hook must never crash open; witnessed below
        _witness(f"parse-failed {type(e).__name__}", raw)
        # decode JSON escapes in ONE pass, then look for the name or a flash
        dec = re.sub(r"\\(u[0-9a-fA-F]{4}|.)", _json_unescape, raw)
        if _mentions(raw) or _mentions(dec) or (_NAMED.search(dec) and _FLASH_VERB.search(dec)):
            return ("bench_guard: could not read a tool call that looks like a flash or names "
                    "axiometa — refused (fail closed). " + FIX_LAB)
        return None
    return f"bench_guard: {why}" if why else None


def main(argv) -> int:
    if argv[1:2] != ["hook"]:
        print(__doc__.strip().splitlines()[0])
        print("usage: bench_guard.py hook < pretooluse.json")
        return 2
    raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    why = hook(raw)
    if why:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": why}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
