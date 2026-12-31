"""Save radio settings and say what the RADIO has, not what the CLI exited with.

ONE writer for ``meshtastic --set`` / ``--ch-set`` (CFG-VERIFY, 2026-12-30).
The CLI (2.7.11) exits 0 when it refused a key or an enum name, when the
firmware dropped the write, and when it turned the value into another one
(a password ``007`` is stored as ``7``, ``yes`` as ``True``). So: send, read
every key back in a NEW connection, send again only what did not take, once.

Three answers, never two: STORED, NOT_STORED (the radio said it has something
else), UNKNOWN (it could not be asked: the write may or may not have landed).

All keys of one save go in ONE call: the firmware restarts 7 s after a module
save, so a second call would land in a restarting radio.

A ``runner`` is ``run(args) -> (exit code or None, stdout, error text)``; None
= it never finished. FileNotFoundError (no CLI) goes to the caller.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from utils.meshtastic_info import parse_channels
from utils.secret_scrub import is_secret_key, redact_password_lines, scrub_secret

STORED, NOT_STORED, UNKNOWN = "stored", "not_stored", "unknown"

Pairs = Sequence[Tuple[str, str]]
Runner = Callable[[List[str]], Tuple[Optional[int], str, str]]

CLI_TIMEOUT_S = 15
SETTLE_S = 2            # before the first read
READ_TRIES = 6          # a restarting radio refuses connections meanwhile
READ_PAUSE_S = 5
READ_LIMIT_S = 60       # no new read is started after this long

# ``--get`` prints an enum as its number. Pinned to the library by a test; a
# name missing here reads back as UNKNOWN, never as "not stored".
ENUMS: Dict[str, Dict[str, int]] = {
    "lora.region": {n: i for i, n in enumerate(
        "UNSET US EU_433 EU_868 CN JP ANZ KR TW RU IN NZ_865 TH LORA_24 UA_433 "
        "UA_868 MY_433 MY_919 SG_923 PH_433 PH_868 PH_915 ANZ_433 KZ_433 KZ_863 "
        "NP_865 BR_902".split())},
    "lora.modem_preset": {n: i for i, n in enumerate(
        "LONG_FAST LONG_SLOW VERY_LONG_SLOW MEDIUM_SLOW MEDIUM_FAST SHORT_SLOW "
        "SHORT_FAST LONG_MODERATE SHORT_TURBO LONG_TURBO".split())},
    "device.role": {n: i for i, n in enumerate(
        "CLIENT CLIENT_MUTE ROUTER ROUTER_CLIENT REPEATER TRACKER SENSOR TAK "
        "CLIENT_HIDDEN LOST_AND_FOUND TAK_TRACKER ROUTER_LATE CLIENT_BASE".split())},
}

_REFUSED = re.compile(r"(?m)^.*\bdo(?:es)? not have (?:an )?(?:attribute|enum)\b.*$")


@dataclass(frozen=True)
class Row:
    """One setting. ``got`` None = the radio did not say."""
    key: str
    wanted: str = field(repr=False)
    got: Optional[str] = field(repr=False)
    state: str

    def line(self) -> str:
        if is_secret_key(self.key):
            return {STORED: f"{self.key}: stored (not shown)",
                    NOT_STORED: f"{self.key}: the radio has something else than you "
                                f"typed. A value that reads as a number, as yes or no, "
                                f"or starts with 0x is changed on the way: use another",
                    UNKNOWN: f"{self.key}: not read back"}[self.state]
        if self.state == STORED:
            return f"{self.key} = {self.wanted}"
        if self.got is None:
            return f"{self.key}: wanted {self.wanted}, not read back"
        return f"{self.key}: wanted {self.wanted}, the radio has {self.got or '(empty)'}"


@dataclass(frozen=True)
class RadioWrite:
    rows: Tuple[Row, ...]
    error: str = ""         # what the CLI said, secrets already replaced

    @property
    def state(self) -> str:
        states = {r.state for r in self.rows}
        for worst in (NOT_STORED, UNKNOWN):
            if worst in states:
                return worst
        return STORED if self.rows else UNKNOWN

    @property
    def stored(self) -> bool:
        return self.state == STORED

    @property
    def title(self) -> str:
        return {STORED: "Success", NOT_STORED: "Not Stored",
                UNKNOWN: "Unknown"}[self.state]

    def text(self) -> str:
        head = {
            STORED: "The radio has it (read back):",
            NOT_STORED: "The radio did NOT take this:",
            UNKNOWN: "UNKNOWN: the radio could not be read back, so the setting may "
                     "or may not be there. Check that meshtasticd runs (Service "
                     "Control), look at the setting, then set it again if needed.",
        }[self.state]
        rows = [r for r in self.rows if self.stored or r.state != STORED]
        out = head + "\n\n" + "\n".join("  " + r.line() for r in rows)
        if self.error and not self.stored:
            out += f"\n\nThe meshtastic program said: {self.error}"
        return out


# ---- runners ---------------------------------------------------------------
def argv_runner(base: Sequence[str], timeout: int = CLI_TIMEOUT_S) -> Runner:
    """Runs ``base + args``, e.g. base = [cli, '--host', 'localhost']."""
    def run(args: List[str]):
        try:
            r = subprocess.run([*base, *args], capture_output=True, text=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            # never str(e): it carries the whole argv, a password included
            return None, "", f"timed out after {timeout} s"
        return r.returncode, r.stdout or "", r.stderr or ""
    return run


def cli_runner(cli) -> Runner:
    """Through a core.meshtastic_cli.MeshtasticCLI, one attempt a call."""
    def run(args: List[str]):
        r = cli.run(args, retries=1)
        if r.error == "Aborted by user":      # it swallows Ctrl-C: stop the save
            raise KeyboardInterrupt
        return (0 if r.success else 1), r.output or "", r.error or ""
    return run


# ---- the two writers -------------------------------------------------------
def write_prefs(run: Runner, prefs: Pairs, wait_for_radio: bool = False) -> RadioWrite:
    """``--set`` each (key, value), e.g. ("mqtt.enabled", "true").
    ``wait_for_radio``: it may just be starting, so keep trying to send."""
    def send(pairs):
        return [tok for k, v in pairs for tok in ("--set", k, v)]

    def ask(pairs):
        return [tok for k, _ in pairs for tok in ("--get", k)]

    def parse(out, pairs):
        got = {}
        for line in out.splitlines():
            for key, _ in pairs:
                if line.startswith(f"{key}:"):
                    got[key] = line[len(key) + 1:].removeprefix(" ")
        return got
    return _write(run, prefs, send, ask, parse, READ_TRIES if wait_for_radio else 1)


def write_channel(run: Runner, index: int, settings: Pairs) -> RadioWrite:
    """``--ch-set`` each (field, value) on one channel, e.g.
    ("uplink_enabled", "true"). Read back from the channel list of --info."""
    def send(pairs):
        return ["--ch-index", str(index),
                *(tok for k, v in pairs for tok in ("--ch-set", k, v))]

    def parse(out, pairs):
        line = ((parse_channels(out) or {}).get(index) or {}).get("line", "")
        try:
            fields = json.loads(line[line.index("{"):])
        except ValueError:          # no such channel in the list, or not JSON
            return {}
        return {k: str(fields[_camel(k)]) for k, _ in pairs if _camel(k) in fields}
    result = _write(run, settings, send, lambda pairs: ["--info"], parse)
    return RadioWrite(tuple(Row(f"channel {index} {r.key}", r.wanted, r.got, r.state)
                            for r in result.rows), result.error)


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(w.capitalize() for w in rest)


def _write(run: Runner, prefs: Pairs, send, ask, parse, send_tries: int = 1) -> RadioWrite:
    prefs = [(k, str(v)) for k, v in prefs]
    secrets = [v for k, v in prefs if is_secret_key(k)]
    rows: Dict[str, Row] = {}
    pending, error = prefs, ""
    for _ in range(2):
        rc, out, err = _send(run, send(pending), send_tries)
        # exit 0 with a line on stdout is how the CLI refuses a key or a name
        error = _short(_refusal(out) if rc == 0 else (err or out), secrets)
        got, read_error = _read(run, ask(pending), lambda o: parse(o, pending),
                                want=len(pending), tries=READ_TRIES if rc == 0 else 1)
        error = error or _short(read_error, secrets)
        refused = bool(_REFUSED.search(error))
        for key, value in pending:
            state = _judge(key, value, got.get(key))
            if refused and state == UNKNOWN:
                state = NOT_STORED          # the CLI said no: that is an answer
            rows[key] = Row(key, value, got.get(key), state)
        pending = [(k, v) for k, v in pending if rows[k].state == NOT_STORED]
        if not pending or any(r.state == UNKNOWN for r in rows.values()):
            break
    return RadioWrite(tuple(rows[k] for k, _ in prefs), error)


def _send(run: Runner, args: List[str], tries: int):
    started = time.monotonic()
    for n in range(tries):
        if n:
            _pause(READ_PAUSE_S)
        result = run(args)
        if result[0] == 0 or time.monotonic() - started > READ_LIMIT_S:
            break
    return result


def _read(run: Runner, args: List[str], parse, want: int, tries: int):
    """The values the radio reports; what is missing was not answered."""
    got, error = {}, ""
    _pause(SETTLE_S)
    started = time.monotonic()
    for n in range(tries):
        if n:
            if time.monotonic() - started > READ_LIMIT_S:
                break
            _pause(READ_PAUSE_S)
        rc, out, err = run(args)
        if rc == 0:
            got, error = parse(out), _refusal(out)
            if len(got) == want or error:
                break
        else:
            error = err or out
    return got, error


def _judge(key: str, wanted: str, got: Optional[str]) -> str:
    if got is None:
        return UNKNOWN
    if got == wanted:
        return STORED
    if key in ENUMS and got.lstrip("-").isdigit():
        number = ENUMS[key].get(wanted)
        if number is None:
            return UNKNOWN          # a name this table does not know
        return STORED if int(got) == number else NOT_STORED
    # only for a switch: a password typed "false" is stored as "False"
    if key.endswith("enabled") and got.lower() == wanted.lower():
        return STORED
    return NOT_STORED


def _refusal(out: str) -> str:
    """The CLI's own line when it does not know a key or a name, or ""."""
    m = _REFUSED.search(out)
    return m.group(0).strip() if m else ""


def _short(text: str, secrets: Sequence[str]) -> str:
    # the radio's stored password too, not only the one just typed
    return redact_password_lines(scrub_secret((text or "").strip(), *secrets))[:300]


def _pause(seconds: float) -> None:
    time.sleep(seconds)
