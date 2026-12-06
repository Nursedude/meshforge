"""SEC-3/B r13 N3 — a mid-line ``#`` is NOT a comment to mosquitto.

READ from the pinned source, mosquitto 2.0.21 ``src/conf.c`` (fetched
2026-12-05 via ``gh api …/contents/src/conf.c?ref=v2.0.21``; never run here):

- :752 a line is a comment only when its FIRST byte is ``#``;
- :1398-1401 ``listener`` drops its host token only when that token STARTS
  with ``#`` — ``listener 1883 127.0.0.1#x`` binds host ``127.0.0.1#x``;
- :925 ``bind_address`` → ``conf__parse_string`` (:2386) = the whole rest of
  the line, blank-trimmed — ``bind_address 127.0.0.1 # lo`` is host
  ``127.0.0.1 # lo``, not loopback;
- :1651 / ``conf__parse_int`` (:2360) read ONE space token through atoi —
  ``max_qos 2#x`` is 2 (the default), ``port 1884#x`` is 1884.

The scan cut every line at its first ``#`` and read ``127.0.0.1#x`` as
loopback (an under-report of LAN exposure). Verdicts follow the module's
own host rule: a host that is not loopback reads ``lan`` (as
``example.com`` does), whatever mosquitto then does with it.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import utils.mosquitto_conf_scan as sc  # noqa: E402


def _installed(tmp_path, text):
    f = tmp_path / "meshforge.conf"
    f.write_text(text)
    return sc.installed_listener(f)[0]


def _claim(tmp_path, text, port):
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text(text)
    return sc.port_claim(port, etc / "conf.d")[0]


@pytest.mark.parametrize("text, want", [
    # the N3 row: the host token mosquitto binds is "127.0.0.1#x"
    ("listener 1883 127.0.0.1#x\n", "lan"),
    ("listener 1883 localhost#x\n", "lan"),
    # a host token STARTING with '#' is dropped (:1399) → every interface
    ("listener 1883 #127.0.0.1\n", "lan"),
    # …and a separate trailing comment token is never read (controls)
    ("listener 1883 127.0.0.1 # loopback only\n", "loopback"),
    ("listener 1883 127.0.0.1 #\n", "loopback"),
    # bind_address = the WHOLE rest of the line (:925, :2386)
    ("bind_address 127.0.0.1 # lo\nlistener 1884 127.0.0.1\n", "lan"),
    ("bind_address 127.0.0.1#x\nlistener 1884 127.0.0.1\n", "lan"),
    ("bind_address 127.0.0.1\nlistener 1884 127.0.0.1\n", "loopback"),   # control
    # column 0 '#' is a comment (:752) — control
    ("#listener 1883\nlistener 1884 127.0.0.1\n", "loopback"),
])
def test_installed_listener_reads_the_host_mosquitto_reads(tmp_path, text, want):
    assert _installed(tmp_path, text) == want


@pytest.mark.parametrize("line", [
    "max_qos 2#x", "maximum_qos 2 # default", "max_connections -1 # unlimited",
    "max_connections -1#x", "max_qos 02", "protocol mqtt # default",
    "max_connections -5",                       # :1652 clamps every negative to -1
])
def test_an_int_or_token_opener_at_its_default_opens_nothing(tmp_path, line):
    """conf__parse_int / atoi and the one-token readers: these values ARE the
    default, so the default listener stays closed (:446 compares the int)."""
    assert _installed(tmp_path, f"{line}\nlistener 1884 127.0.0.1\n") == "loopback"
    assert _claim(tmp_path, line + "\n", 1883) == "clear"


@pytest.mark.parametrize("line", ["max_qos 1#x", "max_connections 5 # cap"])
def test_an_int_opener_off_its_default_still_opens(tmp_path, line):
    assert _installed(tmp_path, f"{line}\nlistener 1884 127.0.0.1\n") == "lan"
    assert _claim(tmp_path, line + "\n", 1883) == "clash"


@pytest.mark.parametrize("line", [
    "max_connections -4294967295",      # glibc atoi = (int)strtol → 1: opens
    "max_connections 4294967295",       # → -1 only by wrap: never guessed
    "max_qos 4294967298",               # → 2 only by wrap
])
def test_an_out_of_int_range_opener_value_is_never_folded_to_the_default(tmp_path, line):
    """r13 N3 review r1 I2: the module never guesses atoi past C int range
    (_OUT_OF_RANGE, r6 N3) — such a value opens (the safe side)."""
    assert _installed(tmp_path, f"{line}\nlistener 1884 127.0.0.1\n") == "lan"
    assert _claim(tmp_path, line + "\n", 1883) == "clash"


@pytest.mark.parametrize("text, port, want", [
    # odd whitespace AFTER a separate '#…' token is in text no one-token
    # reader reads (review r1 I1): the line stays measured
    ("listener 1883 127.0.0.1 # broker\t(MA)\n", 1884, "clear"),
    ("listener 1883 127.0.0.1 # broker\t(MA)\n", 1883, "clash"),
    ("listener 1883 127.0.0.1 #\x00x\n", 1884, "clear"),
    # …but before it, or glued to the token, the line is still torn
    ("listener 1883\t127.0.0.1 # c\n", 1884, "unknown"),
    ("listener 1883 127.0.0.1\t#x\n", 1884, "unknown"),
])
def test_odd_whitespace_in_a_trailing_comment_does_not_tear_the_line(tmp_path, text, port, want):
    assert _claim(tmp_path, text, port) == want


@pytest.mark.parametrize("text, want", [
    ("listener 1883 127.0.0.1 # lo\tonly\n", "loopback"),
    ("max_qos 2 # x\ty\nlistener 1884 127.0.0.1\n", "loopback"),
    ("bind_address 127.0.0.1 # a\tb\nlistener 1884 127.0.0.1\n", "lan"),
])
def test_installed_listener_with_odd_whitespace_in_a_comment(tmp_path, text, want):
    assert _installed(tmp_path, text) == want


@pytest.mark.parametrize("text, port", [
    ("listener 1884#x 127.0.0.1\n", 1884),      # atoi("1884#x") = 1884
    ("listener 1883 127.0.0.1#x\n", 1883),
    ("port 1884#x\nmax_qos 1\n", 1884),
    ("port 1884 # moved\nmax_qos 1\n", 1884),
])
def test_the_port_mosquitto_reads_is_claimed(tmp_path, text, port):
    assert _claim(tmp_path, text, port) == "clash"


# --- r2 nits slice (Fable r2 on 07bfa018) ------------------------------------

def test_r2n1_odd_whitespace_after_a_glued_hash_still_tears(tmp_path):
    """N1: only a SPACE-led '#' token ends what is judged torn — `1883#<TAB>…`
    is ONE token to strtok_r(" "): port 1883 (atoi), no host = every
    interface (:1387, :1398). Kills the cut-at-any-'#' mutant."""
    assert _installed(tmp_path, "listener 1883#\t127.0.0.1\n") == "unknown"
    assert _claim(tmp_path, "listener 1883#\t127.0.0.1\n", 1884) == "unknown"


@pytest.mark.parametrize("text, want", [
    ("listener 1883 ::1%#x\n", "lan"),
    ("bind_address ::1%#x\nlistener 1884 127.0.0.1\n", "lan"),
    ("bind_address ::1%lo # lo\nlistener 1884 127.0.0.1\n", "lan"),
    ("listener 1883 ::1\n", "loopback"),
    ("bind_address ::1\nlistener 1884 127.0.0.1\n", "loopback"),
])
def test_r2n2_a_host_holding_hash_or_space_is_never_loopback(tmp_path, text, want):
    """N2: ipaddress takes ANY scope id — is_loopback_host('::1%#x') is True,
    so the r1 comment 'a host holding # is never loopback' was false. A
    bound host carrying '#' or a space is not loopback at either site."""
    assert _installed(tmp_path, text) == want


@pytest.mark.parametrize("line", ["maximum_qos 2#x", "maximum_qos 02"])
def test_r2n3_maximum_qos_is_read_through_atoi(tmp_path, line):
    assert _installed(tmp_path, f"{line}\nlistener 1884 127.0.0.1\n") == "loopback"
    assert _claim(tmp_path, line + "\n", 1883) == "clear"


@pytest.mark.parametrize("line", ["listener #", "listener #x", "listener 0"])
def test_r2n4_a_listener_with_no_port_is_unknown(tmp_path, line):
    """N4: atoi('#') = 0; listener port 0 with no host token is refused
    (:1401-1404 "must provide a Unix socket path"). Was UNKNOWN before the
    r13 N3 cut changed `listener #`."""
    assert _installed(tmp_path, line + "\n") == "unknown"
    assert _claim(tmp_path, line + "\n", 1883) == "unknown"


def test_r2n4_a_port_line_with_no_port(tmp_path):
    """`port #` = atoi 0 < 1: refused (:1833) — it opens NO default listener,
    so UNKNOWN at both readers. Was the named residual `clash` (refused-port
    seam, Fable r1 nits on 67d628b1)."""
    assert _installed(tmp_path, "port #\n") == "unknown"
    assert _claim(tmp_path, "port #\n", 1883) == "unknown"


def test_r2n4_port_zero_with_a_token_is_a_unix_socket_not_tcp(tmp_path):
    """`listener # 1883` = port 0 + socket path '1883' (:1416-1418) — no TCP
    listener, so never `lan` and never a 1883 clash."""
    assert _installed(tmp_path, "listener # 1883\n") == "loopback"
    assert _claim(tmp_path, "listener # 1883\n", 1883) == "clear"


# --- refused-port seam (Fable r1 nits on 67d628b1 + pre-existing) ------------
# mosquitto 2.0.21 conf.c (pinned, fetched 2026-12-05 from tag v2.0.21; never
# run here): `listener` atoi < 0 or > UINT16_MAX → "Invalid port value",
# MOSQ_ERR_INVAL (:1389, WITH_UNIX_SOCKETS); port 0 with no socket path →
# refused (:1403); `port` atoi < 1 or > UINT16_MAX → refused (:1833). A refused
# config starts NO listener: UNKNOWN, never loopback / lan / clear / a clash
# measured from that line.

@pytest.mark.parametrize("text", [
    "listener #\t1883\n",                       # N3: ONE strtok token → port 0, no path
    "listener -1 127.0.0.1\n",
    "listener 65536 127.0.0.1\n",
    "listener 99999999999 127.0.0.1\n",         # atoi undefined: never guessed
    "listener 0 #x\n",                          # N2: '#' host token dropped (:1399)
    "port 0\n", "port -5\n", "port 65536\n",
    "listener 1884 127.0.0.1\nport 70000\n",
])
def test_refused_port_value_reads_unknown_installed(tmp_path, text):
    assert _installed(tmp_path, text) == "unknown"


@pytest.mark.parametrize("text, port", [
    ("listener #\t1883\n", 1883),
    ("listener -1 0.0.0.0\n", 1883),
    ("listener 65536 0.0.0.0\n", 1883),
    ("listener 0 #x\n", 1883),
    ("port #\n", 1883),                         # was a named-residual `clash`
    ("port 70000\n", 1883),
    ("port 70000\nbind_address 0.0.0.0\n", 1883),
])
def test_refused_port_value_reads_unknown_claim(tmp_path, text, port):
    assert _claim(tmp_path, text, port) == "unknown"


def test_refused_port_value_names_mosquittos_reason(tmp_path):
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text("listener 65536 0.0.0.0\n")
    state, hits = sc.port_claim(1883, etc / "conf.d")
    assert state == "unknown"
    assert any("invalid port value" in line for _, line in hits)


def test_a_measured_clash_still_wins_over_a_refused_line(tmp_path):
    assert _claim(tmp_path, "listener 1883\nport 70000\n", 1883) == "clash"


@pytest.mark.parametrize("text, want", [
    ("listener 65535 127.0.0.1\n", "loopback"),  # controls: the range edges open
    ("listener 1 127.0.0.1\n", "loopback"),
    ("port 65535\nbind_address 127.0.0.1\n", "loopback"),
    ("listener 0 0.0.0.0\n", "loopback"),        # N2: port 0 + token = socket path
    ("listener 0 /run/m.sock\n", "loopback"),
    ("bind_address ::1%lo x\nlistener 1884 127.0.0.1\n", "lan"),   # N1
])
def test_valid_edges_and_socket_paths_are_unchanged(tmp_path, text, want):
    assert _installed(tmp_path, text) == want


@pytest.mark.parametrize("text, port, want", [
    ("listener 65535\n", 65535, "clash"),
    ("port 65535\n", 65535, "clash"),
    ("listener 0 0.0.0.0\n", 1883, "clear"),
])
def test_valid_edges_claim(tmp_path, text, port, want):
    assert _claim(tmp_path, text, port) == want


# --- refused-port seam r1 fold (code-review medium, non-author) --------------

def test_r1_refusal_message_is_clipped_before_it_is_escaped(tmp_path, monkeypatch):
    """r1 important: the refusal text escaped the WHOLE line before clipping
    (O(line) — the r13 N2 r3 F1/F2 class, 24.8 s / 256 MB). `port` + ~3 MB of
    \\x01 is refused (atoi none = 0 < 1) and not torn (\\x01 is not
    whitespace). No escape may see more than a screenful."""
    real = sc._printable

    def guarded(s):
        assert len(s) < 10 * sc._CLIP, f"_printable over {len(s)} chars"
        return real(s)
    monkeypatch.setattr(sc, "_printable", guarded)
    state, detail = sc.installed_listener(_write(tmp_path, "port " + "\x01" * 3_000_000 + "\n"))
    assert state == "unknown" and len(detail) < sc._CLIP + 100
    assert "invalid port value" in detail


def _write(tmp_path, text):
    f = tmp_path / "meshforge.conf"
    f.write_text(text)
    return f


def test_r1_a_refused_port_line_is_named_not_blamed_on_an_unread_file(tmp_path):
    """r1 nit: every file was read — the UNKNOWN names the refused `port`
    line, never 'a file the scan could not read'."""
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text("bind_address 0.0.0.0\nport 70000\n")
    state, hits = sc.port_claim(1883, etc / "conf.d")
    assert state == "unknown"
    text = " | ".join(line for _, line in hits)
    assert "could not read" not in text and "'port 70000'" in text and "refuses" in text


@pytest.mark.parametrize("text, want", [
    ("bind_address #\t::1\nlistener 1884 127.0.0.1\n", "lan"),   # host '#\t::1'
    ("max_qos #\t2\nlistener 1884 127.0.0.1\n", "lan"),          # atoi('#\t2') = 0: opens
])
def test_r1_tokens_past_the_cut_keep_their_odd_whitespace(tmp_path, text, want):
    """r1 nit: past a space-led '#' a token may hold a TAB (strtok_r " ");
    pinned at the readers that take such a token as a value."""
    assert _installed(tmp_path, text) == want


@pytest.mark.parametrize("line, why", [("port 70000", "invalid port value"),
                                       ("port", "no port")])
def test_r1_the_refused_port_hit_carries_the_rules_own_reason(tmp_path, line, why):
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text(f"bind_address 0.0.0.0\n{line}\n")
    state, hits = sc.port_claim(1883, etc / "conf.d")
    assert state == "unknown" and any(f"({why})" in h for _, h in hits)


# --- refused-port seam r2 fold (Fable r2 BY RUNNING) --------------------------

def test_r2f1_the_past_cut_split_is_not_python_level_per_space():
    """F1 important: `[t for t in tail.split(" ") if t]` built ~4M empty
    strings for a space-padded 4 MiB line (0.02 → 0.15 s, 4 → 43 MB). Peak
    memory is the deterministic witness; the line is ~4 MiB of spaces."""
    import tracemalloc
    text = "listener #" + " " * (4 * 1024 * 1024 - 64) + "x\n"
    tracemalloc.start()
    try:
        toks = sc._conf_lines(text)[0][0]
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert toks == ["listener", "#", "x"]
    assert peak < 16 * 1024 * 1024, f"peak {peak} bytes"


@pytest.mark.parametrize("text", [
    "port 4294969179\n",                         # glibc atoi = 1883 (measured r2)
    "listener 4294969179\n",
    "listener 1883 0.0.0.0\nlistener 99999999999999999999 127.0.0.1\n",
])
def test_r2f2_outside_c_int_does_not_hide_a_measured_lan(tmp_path, text):
    """F2: outside C int atoi is UNDEFINED, not a refusal — it may open a real
    port, so a measured lan (or the default listener it opens) still wins."""
    assert _installed(tmp_path, text) == "lan"


def test_r2f2_outside_c_int_says_undefined_never_refused(tmp_path):
    f = tmp_path / "meshforge.conf"
    f.write_text("listener 4294969179 127.0.0.1\n")
    state, detail = sc.installed_listener(f)
    assert state == "unknown" and "undefined" in detail and "refuses" not in detail
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text("port 4294969179\n")
    state, hits = sc.port_claim(1883, etc / "conf.d")
    text = " | ".join(h for _, h in hits)
    assert state == "unknown" and "undefined" in text and "refuses" not in text


@pytest.mark.parametrize("line", ["listener 0", "listener 0 #x", "listener abc"])
def test_r2f4_port_zero_names_mosquittos_reason(tmp_path, line):
    """F4: :1403 'A listener with port 0 must provide a Unix socket path'."""
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text(line + "\n")
    state, hits = sc.port_claim(1883, etc / "conf.d")
    assert state == "unknown" and "Unix socket path" in hits[0][1]


# --- refused-port seam r3 fold (Fable r3 BY RUNNING) — the tokenizer SEAM ----
# The same defect KIND twice (r2 F1, r3 R3-1: the past-cut split's cost moved
# rather than went) → ONE function, pinned on EVERY dense shape the reviews
# found, not on the one that last failed.

_M = 4 * 1024 * 1024
_DENSE = {                                  # built per test, never at collection
    "spaces": lambda: "#" + " " * _M + "x",
    "spaces_one_tab": lambda: "#\t" + " " * _M + "x",
    "tab_token": lambda: "#" + "\ta " * (_M // 3),
    "hash_tab_then_tokens": lambda: "#\t" + " a" * (_M // 2),
    "tabs": lambda: "#" + "\t" * _M,
    "mixed": lambda: "#" + " \t  a b\t\tc   " * (_M // 14),
}


@pytest.mark.parametrize("tail", [
    "#", "#x", "#\t1883", "# \t 127.0.0.1", "#  a   b\t\tc  ", "#\x0b a\x0c",
    "#" + " \t  a b\t\tc   " * 50,
])
def test_r3_strtok_spaces_is_strtok(tail):
    """strtok_r(" "): runs of non-space; a TAB stays inside its token."""
    import re
    assert sc._strtok_spaces(tail) == re.findall("[^ ]+", tail)


_FLOOR_X = 5          # measured worst new/floor 2.42 idle, 2.70 at 4-core load
_JITTER_S = 0.02      # timer/GC slack for the ~4 ms shapes (`tabs`)


@pytest.mark.parametrize("shape", sorted(_DENSE))
def test_r3_strtok_spaces_is_bounded_on_every_dense_shape(shape):
    """R3-1 important: one TAB sent every token through findall (0.32-0.39 s).
    r4 N2: the old pin was ABSOLUTE (< half the 1.0 s deadline, ~3.5x headroom
    on the Pi 5) — a slower box or loaded CI could fail it, and it could NOT
    catch findall again. Now RELATIVE to the C floor on the SAME machine and
    tail: `tail.split(" ")`, which the tokenizer cannot beat by much and
    findall does not approach (findall/floor 15x on hash_tab_then_tokens).
    Machine speed cancels; measured 2026-12-06 Pi 5: new/floor <= 2.42 idle,
    <= 2.70 with 4 cores busy. Interleaved best-of-5 so both sides see the
    same load. The scan's own 1 s deadline stays the runtime net: past it the
    scan reads UNKNOWN — slowness loses a verdict, never gains one."""
    import time
    tail = _DENSE[shape]()
    new, floor = [], []
    for _ in range(5):
        new.append(_timed(sc._strtok_spaces, tail, time))
        floor.append(_timed(lambda s: s.split(" "), tail, time))
    bound = _FLOOR_X * min(floor) + _JITTER_S
    assert min(new) < bound, (
        f"{shape}: {min(new):.3f} s vs bound {bound:.3f} s "
        f"(floor {min(floor):.3f} s)")


def _timed(f, arg, time):
    t = time.perf_counter()
    f(arg)
    return time.perf_counter() - t


def test_r3_undefined_detail_keeps_its_reason_past_a_long_token(tmp_path):
    """R3-2: the reason rides BEFORE the token, so the clip cuts digits, not why."""
    f = tmp_path / "meshforge.conf"
    f.write_text("port " + "9" * 3_000_000 + "\nbind_address 127.0.0.1\n")
    state, detail = sc.installed_listener(f)
    assert state == "unknown" and sc.PORT_UNDEFINED in detail
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "conf.d" / "other.conf").write_text("bind_address 0.0.0.0\nport " + "9" * 3_000_000 + "\n")
    state, hits = sc.port_claim(1883, etc / "conf.d")
    assert state == "unknown" and all(sc.PORT_UNDEFINED in h for _, h in hits), hits
