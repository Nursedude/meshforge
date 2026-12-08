"""The test RADIO-EXEC FENCE — no test may exec the ``meshtastic`` CLI program.

2026-12-07 22:11 HST: a reviewer's probe test reached the REAL
``core.meshtastic_cli.get_cli()`` through the TUI's "Re-apply saved settings?"
path and ran ``meshtastic --host localhost:4403 --set mqtt.*`` against the
manager box's live radio (MQTT server became ``m``; ~8 h of no uplink).

Why a fence at exec, not at the 83 call sites or the socket:
* ``utils.tx_guard.assert_cli_args_allowed`` refuses only TRANSMITTING flags —
  by design: production config writes (``--set``) must keep working.
* conftest's ``_block_radio_egress`` patches sockets IN this process; the CLI
  opens its socket in a CHILD this process never sees.
* CI has no meshtastic CLI installed (``cli_path`` None → early return), so
  only a dev / fleet box, where the radio is live, ever reaches the exec.

Every Popen-family exec (``subprocess.run`` / ``check_output`` / ``Popen`` /
asyncio subprocesses) funnels through ``subprocess.Popen._execute_child``;
the fence wraps that ONE seam. It is UNCONDITIONAL under pytest: a test whose
transport is mocked never reaches it, so an allowlist (``allow_local_radio_tx``)
cannot open it — reaching it at all means the transport was NOT mocked.

Refusal raises ``utils.tx_guard.TransmitBlocked`` (a BaseException, so the
``except Exception`` around every CLI call cannot absorb it into "failed,
try the fallback") and is RECORDED here — ``refused()`` — for the terminal
summary (honest_failure_modes #9: every refusal leaves a witness).

Installed at ``pytest_configure`` (r1: a session fixture left COLLECTION
unfenced), removed at ``pytest_unconfigure``.

Residual (stated, not fenced): ``os.exec*`` / ``os.posix_spawn`` / ``pty``
spawns; a serial-attached radio opened in-process; a renamed copy of the CLI;
``python -c`` inline code; a BARE ``meshtastic`` behind a wrapper option this
file does not list (an absolute path is caught anywhere by the path scan).
"""

import os
import re
import shlex
import subprocess
import threading

PROGRAM = "meshtastic"

# Programs that exec their argument: walk past them to the real program.
# Value-taking options per wrapper (closed lists). An unknown option is skipped
# as a flag; if it really took a value we land ON that value — the reason for
# the executable-path scan in ``_runs_meshtastic`` (any token that IS an
# executable file named meshtastic refuses, wherever it sits).
_WRAPPERS = {
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "env": {"-u", "--unset", "-C", "--chdir"},          # -S handled: a command line
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "setsid": set(),
    "nohup": set(),
    "exec": {"-a"},
    "command": set(),
    "sudo": {"-u", "--user", "-g", "--group", "-C", "--close-from",
             "-D", "--chdir", "-h", "--host", "-p", "--prompt", "-r", "--role",
             "-t", "--type", "-U", "--other-user", "-R", "--chroot", "-T",
             "--command-timeout"},
    "systemd-run": {"-u", "--unit", "-p", "--property", "-E", "--setenv",
                    "--slice", "-M", "--machine", "--description", "-H",
                    "--host", "--uid", "--gid", "--working-directory",
                    "--nice", "--service-type", "--on-active", "--on-boot",
                    "--on-startup", "--on-unit-active", "--on-unit-inactive",
                    "--on-calendar", "--timer-property", "--path-property",
                    "--socket-property", "--expand-environment"},
}
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
# Interpreter options that take a SEPARATE value (r1: `-W ignore -m x`).
_PY_VALUE_OPTS = {"-W", "-X", "--check-hash-based-pycs"}
_PYTHON_RE = re.compile(r"python(\d+(\.\d+)?)?$")
_DURATION_RE = re.compile(r"\d+(\.\d+)?[smhd]?$")
_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_PUNCT = set(";&|()<>\n")
_SHELL_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until",
                   "!", "{", "}", "time"}
_MAX_DEPTH = 6

_lock = threading.Lock()
_refused = []
_CAP = 500


def _base(token):
    return os.path.basename(str(token))


def _split(cmd):
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


def _segments(cmd):
    """Each simple command in a shell string, leading ``VAR=val`` / keywords
    stripped (r1: `cd /x && meshtastic`, `FOO=1 meshtastic`, `a | meshtastic`)."""
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        toks = cmd.split()
    seg, out = [], []
    for t in toks:
        if t and set(t) <= _SHELL_PUNCT:
            out.append(seg)
            seg = []
        else:
            seg.append(t)
    out.append(seg)
    cleaned = []
    for s in out:
        i = 0
        while i < len(s) and (_ENV_ASSIGN_RE.match(s[i]) or s[i] in _SHELL_KEYWORDS):
            i += 1
        if s[i:]:
            cleaned.append(s[i:])
    return cleaned


def program_of(argv):
    """The program ``argv`` really runs, after wrappers — (basename, rest).

    ``python -m meshtastic`` resolves to ``meshtastic``. ``env -S "<cmd>"``
    splices its command line back into the stream.
    """
    toks = [str(t) for t in argv]
    i = 0
    while i < len(toks):
        name = _base(toks[i])
        if name in _WRAPPERS:
            takes = _WRAPPERS[name]
            i += 1
            while i < len(toks) and toks[i].startswith("-") and toks[i] != "--":
                opt, eq, val = toks[i].partition("=")
                if name == "env" and opt in ("-S", "--split-string"):
                    payload = val if eq else (toks[i + 1] if i + 1 < len(toks) else "")
                    toks[i:i + (1 if eq else 2)] = _split(payload)
                    break
                i += 2 if (opt in takes and not eq) else 1
            if i < len(toks) and toks[i] == "--":
                i += 1
            if name == "timeout" and i < len(toks) and _DURATION_RE.match(toks[i]):
                i += 1
            if name == "env":
                while i < len(toks) and _ENV_ASSIGN_RE.match(toks[i]):
                    i += 1
            continue
        if _PYTHON_RE.match(name):
            rest = toks[i + 1:]
            j = 0
            while j < len(rest):
                t = rest[j]
                if t == "-m" and j + 1 < len(rest):
                    return rest[j + 1].split(".", 1)[0], rest[j + 2:]
                if t.startswith("-m") and len(t) > 2:
                    return t[2:].split(".", 1)[0], rest[j + 1:]
                if t in _PY_VALUE_OPTS:
                    j += 2
                    continue
                if t == "-c" or not t.startswith("-"):
                    break           # inline code / a script path: python runs IT
                j += 1
        return name, toks[i + 1:]
    return "", []


def _shell_payload(rest):
    """The ``-c`` command string a shell would run, or None."""
    for j, t in enumerate(rest):
        if t == "--":
            return None
        if t.startswith("-") and not t.startswith("--") and "c" in t[1:]:
            return rest[j + 1] if j + 1 < len(rest) else None
        if not t.startswith("-"):
            return None         # a script file
    return None


def _runs_meshtastic(argv, depth=0):
    if depth > _MAX_DEPTH or not argv:
        return False
    for t in argv:                  # executable-path scan (any position)
        if "/" in t and _base(t) == PROGRAM and os.path.isfile(t) \
                and os.access(t, os.X_OK):
            return True
    name, rest = program_of(argv)
    if name == PROGRAM:
        return True
    if name in _SHELLS:
        payload = _shell_payload(rest)
        if payload is not None:
            return any(_runs_meshtastic(seg, depth + 1) for seg in _segments(payload))
    return False


def is_meshtastic_exec(args, executable=None, shell=False):
    """True when this exec would run the meshtastic CLI program."""
    if isinstance(args, (str, bytes, os.PathLike)):
        args = os.fsdecode(args)
        if shell:
            return any(_runs_meshtastic(seg) for seg in _segments(args))
        argv = [args]
    else:
        argv = [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a)
                for a in args]
        if shell:               # Popen runs `/bin/sh -c argv[0] argv[1:]`
            return bool(argv) and any(_runs_meshtastic(seg)
                                      for seg in _segments(argv[0]))
    if executable is not None and not shell:
        # Popen runs `executable`; argv[0] is only its displayed name (r1 nit).
        argv = [os.fsdecode(executable)] + argv[1:]
    return _runs_meshtastic(argv)


def refused():
    """Every exec this fence refused, newest last (capped)."""
    with _lock:
        return list(_refused)


def install():
    """Wrap ``Popen._execute_child``; returns the uninstall callable."""
    from utils.tx_guard import TransmitBlocked

    orig = subprocess.Popen._execute_child

    def _execute_child(self, args, executable, *a, **k):
        # POSIX signature (3.9–3.13): preexec_fn, close_fds, pass_fds, cwd,
        # env, startupinfo, creationflags, SHELL, … — shell is a[7].
        shell = bool(k.get("shell", a[7] if len(a) > 7 else False))
        if is_meshtastic_exec(args, executable, shell):
            shown = args if isinstance(args, (str, bytes)) else " ".join(map(str, args))
            record = {
                "kind": "cli_exec_fence",
                "detail": str(shown)[:200],
                "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
            }
            with _lock:
                if len(_refused) < _CAP:
                    _refused.append(record)
            raise TransmitBlocked(
                "tests/radio_exec_fence.py: a test tried to EXEC the meshtastic "
                f"CLI ({record['detail'][:120]}). That talks to the LIVE radio "
                "on this box — mock the transport (subprocess.run / get_cli / "
                "find_meshtastic_cli), never the radio.")
        return orig(self, args, executable, *a, **k)

    _execute_child._mf_radio_exec_fence = True     # a test pins install time
    subprocess.Popen._execute_child = _execute_child

    def uninstall():
        subprocess.Popen._execute_child = orig

    return uninstall
