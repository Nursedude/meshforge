"""SECURITY.md must say what the code does (ledger sec-doc-security-md-truth-2026-11-11).

The 03-02 version claimed 0.5.x supported and a localhost bind for 8 months
after both stopped being true. These pins fail when the version moves or a
LAN-exposed listener the installer opens is missing from **Known gaps**.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SECURITY_MD = REPO / "SECURITY.md"


def _version() -> str:
    text = (REPO / "src" / "__version__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert m, "src/__version__.py has no __version__ line"
    return m.group(1)


def _known_gaps() -> str:
    text = SECURITY_MD.read_text(encoding="utf-8")
    m = re.search(r"### Known gaps.*?(?=\n### )", text, re.DOTALL)
    assert m, "SECURITY.md lost its Known gaps section"
    return m.group(0)


def test_supported_row_matches_current_minor():
    major, minor = _version().split(".")[:2]
    text = SECURITY_MD.read_text(encoding="utf-8")
    assert f"| {major}.{minor}.x (current `main`) | :white_check_mark: |" in text
    assert f"| < {major}.{minor}   | :x:" in text


def test_known_gaps_dated_to_current_version():
    assert f"(as of {_version()}," in _known_gaps()


def test_known_gaps_names_every_installed_lan_listener():
    gaps = _known_gaps()
    # Measured 2026-11-19 on a fleet unit (ss -ltnp): the map process holds
    # 0.0.0.0:5000 (HTTP) AND 0.0.0.0:5001 (WebSocket, bind follows the map).
    for needle in ("--port 5000", "5001", "meshforge.conf", "MODE=\"0666\"",
                   "TCP Server"):
        assert needle in gaps, f"Known gaps no longer names {needle!r}"


def test_udev_gap_names_the_fix_and_the_upgraded_box_residual():
    """SEC-3/A (2026-12-04): new installs write MODE="0660"; the installer
    writes 99-meshtastic.rules only when ABSENT, so an upgraded box keeps its
    0666 file. The row must say both, plus the operator's check and fix —
    never read as "fixed" on a box that still carries the old rule."""
    row = next(l for l in _known_gaps().splitlines() if "99-meshtastic.rules" in l)
    for needle in ('MODE="0660"', "never rewrites an existing file",
                   "grep 0666 /etc/udev/rules.d/99-meshtastic.rules",
                   "udevadm control --reload-rules"):
        assert needle in row, f"udev known-gap row no longer says {needle!r}"


def test_broker_gap_names_the_loopback_default_and_the_upgraded_box_residual():
    """SEC-3/B (2026-12-04): generated broker configs listen on loopback;
    LAN is a per-profile choice refused without auth. Install never rewrote
    an old file on its own, so the row must say how an operator finds and
    fixes a pre-0.8.0 config — never read as "fixed" on a box that has one."""
    row = next(l for l in _known_gaps().splitlines() if "meshforge.conf" in l)
    for needle in ("listener 1883 localhost", "refused without a username and password",
                   "grep -n '^listener' /etc/mosquitto/conf.d/meshforge.conf",
                   "re-running Install Mosquitto Config", "unencrypted"):
        assert needle in row, f"broker known-gap row no longer says {needle!r}"


def test_map_gap_names_the_three_tiers_and_the_code_still_draws_them():
    """SEC-3/C (operator 2026-12-04: "name it, keep 0.0.0.0"): the row said
    writes were "an IP check, not a login" after the operator login landed —
    a known-gap row that drifts from the gates misleads both ways. Pin the
    row's tiers AND the code constants that make them true (hfm #5)."""
    row = next(l for l in _known_gaps().splitlines()
               if "map service listens" in l)
    for needle in ("--host 0.0.0.0 --port 5000", "operator login",
                   "an IP check, not a login", "any interface",
                   "/api/network/topology", "public DNS name",
                   "change `--host` to `127.0.0.1`",
                   # Fable r2 #1: the trusted /24s are EVERY interface's
                   "every IPv4 address the box has",
                   "a VPN or AREDN interface included"):
        assert needle in row, f"map known-gap row no longer says {needle!r}"
    from utils._map_auth_endpoints import AuthEndpointsMixin as M
    # every write but the session pair needs the login the row promises
    assert M.SESSIONLESS_WRITES == frozenset({"/login", "/logout"})
    assert {"/fleet/logs", "/api/v1/fromradio"} <= M.OPERATOR_GETS

    # ... because the unit builds the trusted list from `hostname -I`
    unit = (Path(__file__).resolve().parent.parent / "scripts"
            / "meshforge-map.service").read_text(encoding="utf-8")
    assert "hostname -I" in unit and "--host 0.0.0.0" in unit
