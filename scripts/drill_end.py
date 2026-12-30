#!/usr/bin/env python3
"""Does the END work on this box, not just "service active"? (DRILL-END)

For the install drills, and for anyone after an install. Read-only.

    sudo python3 scripts/drill_end.py map     the map page opens, and shows this
                                              box's own mesh or says it is blind
    sudo python3 scripts/drill_end.py logs    every running SYSTEM service of ours
                                              has a log to read, no Traceback
                                              (not looked at: user services)

map:  0 it has nodes from THIS box's radio or broker / 3 it has none and SAYS it
      is blind / 4 it is connected and has heard nobody yet (a new box) / 1 it does
      not answer, its picture is old, or it does not say why / 2 UNKNOWN
logs: 0 all good / 1 a service left no log, or a Traceback / 2 UNKNOWN

Public map sources never count: with internet they alone bring thousands of
nodes, so "the map has a node" would pass on a box whose radio is dead.
Standard library only.
"""
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = "http://127.0.0.1:5000"
OK, BAD, UNKNOWN, BLIND, QUIET = 0, 1, 2, 3, 4
# The two legs that can only bring what THIS box hears.
OWN_LEGS = ("meshtasticd", "mqtt")
# What a leg can say: it works, or it cannot see. A word in neither list never
# passes. A test holds both against utils.map_source_reasons.
SAYS_FINE = {"ok", "no_data", "no_positions"}
SAYS_BLIND = {"stale_cached", "unreachable", "collect_timeout", "lock_contended",
              "slow_sysinfo", "sysinfo_error", "neighbors_unread",
              "deferred_to_gateway", "not_configured", "source_disabled"}
UNITS = ("meshforge*", "rnsd*", "mosquitto*", "meshtasticd*")
# These two write to a file of their own, not to the journal.
LOG_FILES = {"rnsd.service": ("/etc/reticulum/logfile",),
             "mosquitto.service": ("/var/log/mosquitto/mosquitto.log",)}


def judge_map(page: str, props, age_s=0.0, stale_after_s=900.0) -> tuple:
    """(code, words) from the page and the properties of /api/nodes/geojson.

    The broker leg also reads a file another program of ours keeps, for up to
    5 minutes: the words then say "cached", with its age."""
    if "<title>" not in page or "MeshForge" not in page:
        return BAD, "the map page is not ours"
    legs = props.get("source_diagnostics") if isinstance(props, dict) else None
    if not isinstance(legs, dict) or not any(x in legs for x in OWN_LEGS):
        return BAD, "the map does not say what it heard from this box's own mesh"
    if age_s > stale_after_s:
        return BAD, f"the map shows a picture that is {age_s:.0f} s old"
    said, reasons = [], []
    for name in OWN_LEGS:
        d = legs.get(name) or {}
        reason, n = d.get("reason_if_zero"), d.get("attempted")
        # "stale_cached" also carries a count: held from before, not heard now
        if reason in SAYS_FINE and isinstance(n, int) and n > 0:
            return OK, f"{name} brought {n} node(s), {d.get('notes') or 'no note'}"
        said.append(f"{name}: {reason}")
        reasons.append(reason)
    words = " (" + ", ".join(said) + ")"
    if not set(reasons) <= SAYS_FINE | SAYS_BLIND:
        return BAD, "no node, and it does not say why" + words
    if set(reasons) <= SAYS_BLIND:
        return BLIND, "no node, and it says it cannot see" + words
    return QUIET, "connected, and nobody heard yet" + words


def judge_logs(rows) -> tuple:
    """rows = [(unit, text or None)]; None = the log could not be read."""
    if not rows:
        return UNKNOWN, ["no running service of ours found"]
    code, out = OK, []
    for unit, text in rows:
        if text is None:
            out.append(f"UNKNOWN {unit}: its log could not be read")
            code = code or UNKNOWN
        elif not text.strip():
            out.append(f"BAD     {unit}: running, and it left no log line")
            code = BAD
        else:
            # A browser that leaves before a slow answer makes one too: not a fault.
            # Threads mix their lines, so ANY other error name beside one counts.
            faults = text.count("Traceback (most recent call last)")
            names = re.findall(r"^([A-Za-z_][\w.]*(?:Error|Exception|Expired|Exit|Interrupt))\b", text, re.M)
            left = sum(x in ("BrokenPipeError", "ConnectionResetError") for x in names)
            if faults and (faults > left or any(
                    x not in ("BrokenPipeError", "ConnectionResetError", "Exception") for x in names)):
                out.append(f"BAD     {unit}: Traceback in its log")
                code = BAD
            else:
                out.append(f"ok      {unit}: {len(text.splitlines())} line(s)"
                           + (f", {left} caller(s) hung up" if left else ""))
    return code, out


def get(path: str) -> tuple:
    with urllib.request.urlopen(URL + path, timeout=30) as r:
        return r.read(), r.headers


def ask() -> tuple:
    """One look at the map: (code, words)."""
    try:
        page = get("/")[0].decode("utf-8", "replace")
        body, head = get("/api/nodes/geojson")
        return judge_map(page, json.loads(body).get("properties"),
                         float(head.get("X-Snapshot-Age", 0)),
                         float(head.get("X-Snapshot-Stale-After", 900)))
    except urllib.error.HTTPError as e:
        try:
            said = json.loads(e.read())
        except (OSError, ValueError):
            said = {}
        if isinstance(said, dict) and said.get("state") == "blind":
            return BLIND, f"no picture, and it says why ({said.get('reason')})"
        return BAD, f"the map answers {e.code}: no picture yet"
    except (OSError, ValueError, AttributeError) as e:
        return BAD, f"no usable answer from {URL}: {type(e).__name__}: {e}"


def check_map(wait_s: float) -> int:
    """Asks again until it has nodes or the time is up: a first pass is slow."""
    end, code, words = time.monotonic() + wait_s, UNKNOWN, "never asked"
    while True:
        code, words = ask()
        if code == OK or time.monotonic() >= end:
            break
        time.sleep(5)
    print(f"map: {('OK', 'BAD', 'UNKNOWN', 'BLIND', 'QUIET')[code]}: {words}")
    return code


def run(*cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def since(text: str, start: float) -> str:
    """The part of a log file written after `start` (rnsd's and mosquitto's stamps)."""
    for m in re.finditer(r"^(?:\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]|(\d{10}): )", text, re.M):
        at = time.mktime(time.strptime(m[1], "%Y-%m-%d %H:%M:%S")) if m[1] else int(m[2])
        if at >= int(start):
            return text[m.start():]
    return ""


def read_log(unit: str):
    """What THIS start of the unit wrote; older faults are not its own."""
    start = (run("systemctl", "show", "-p", "InvocationID", "--value", unit) or "").strip()
    if not start:
        return None
    text = run("journalctl", f"_SYSTEMD_INVOCATION_ID={start}", "--no-pager", "-q", "-o", "cat", "-n", "5000")
    for name in LOG_FILES.get(unit, ()):
        if text:
            break
        try:
            whole = Path(name).read_text(errors="replace")
            up = run("systemctl", "show", "-p", "ActiveEnterTimestampMonotonic", "--value", unit)
            began = time.time() - time.monotonic() + int(up) / 1e6
            text = since(whole, began) or (whole and f"(nothing since its start; older lines in {name})")
        except FileNotFoundError:
            continue
        except (OSError, TypeError, ValueError):
            return None
    return text


def check_logs() -> int:
    listed = run("systemctl", "list-units", "--type=service", "--state=active",
                 "--no-legend", "--plain", *UNITS)
    if listed is None:
        print("UNKNOWN systemctl did not answer")
        return UNKNOWN
    code, out = judge_logs([(x.split()[0], read_log(x.split()[0]))
                            for x in listed.splitlines() if x.split()])
    print("\n".join(out))
    return code


def main(argv) -> int:
    if argv[:1] == ["map"] and len(argv) <= 2:
        return check_map(float(argv[1]) if len(argv) == 2 else 120)
    if argv == ["logs"]:
        return check_logs()
    print(__doc__)
    return UNKNOWN


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
