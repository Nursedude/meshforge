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
