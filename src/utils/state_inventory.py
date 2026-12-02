"""State inventory — every persistent path on a box -> the layer that backs it up.

Why (operator 2026-12-02, "housekeeping ... this is a bit of a failure"): we
built backup WRITERS with no reader that asked "what is NOT in any of them?".
Measured that day by hand: the RNode signing keys and /etc/mosquitto sat in no
layer; MeshChatX identities had sat in none until that morning; a session
(me) twice called a gap from the wrong evidence. Sibling of utils.db_inventory
(MF013): adding persistent state without an entry here fails a check.

Two consumers, one source:
  * tests/test_state_inventory.py — a spec may only CLAIM a layer whose writer
    script really captures that path (parsed from the script, comments
    stripped), so the inventory cannot assert coverage it does not have.
  * scripts/state_audit.py — scans the LIVE roots on a box: every top-level
    config/share/state entry and every domain /etc dir needs a spec, and every
    identity-shaped file must be captured by a layer. Exit 0 clean, 1
    findings, 2 UNKNOWN (a root could not be read — never read as clean).

What this does NOT prove: that a layer's archive actually CONTAINS the path
tonight, or that it restores. That is the restore drill's job (next slice).
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

_REPO = Path(__file__).resolve().parent.parent.parent

KINDS = (
    "identity",  # a key that IS a node/destination; lose it = a different node
    "secret",    # a credential/capability; usually re-issuable
    "config",    # hand-made settings, units, crontabs
    "state",     # runtime state that regenerates (caches, health json, leases)
    "history",   # accumulated data; valuable, bulky, regrows
    "assets",    # installed/static content; reinstall restores it
    "desktop",   # desktop/browser/IDE state, not the domain's
    "fixture",   # lab/test trees whose keys are disposable by design
)

# A key file under a spec of one of these kinds is DECIDED (written down as
# operator-managed or disposable). Under any other kind it must be captured by
# a layer's own rule — a stray key cannot hide in a cache/history dir.
KEY_DECIDING_KINDS = ("secret", "fixture")

# layer id -> its WRITER (repo-relative). Restorer of record per layer:
#   fleet_backup       -> scripts/fleet_restore.sh (nightly tar, pushed to peers)
#   identity_backup    -> gpg -d identities.tar.gz.gpg | sudo tar xz -C /
#   box_config_capture -> age-decrypt the fleet-vault bundle (monthly, manual)
LAYERS: Dict[str, str] = {
    "fleet_backup": "scripts/fleet_backup.sh",
    "identity_backup": "scripts/identity_backup.sh",
    "box_config_capture": "scripts/box_config_capture.sh",
}

# How each writer spells the user's home (the claim check substitutes it).
_HOME_SPELLING = {
    "fleet_backup": ("${REAL_HOME}",),
    "identity_backup": ("$HOME",),
    "box_config_capture": ("$HOME",),
}

# identity_backup.sh discovers keys with `find ROOTS -maxdepth 4 -type f
# -name '*identity*' -size 64c`. Mirrored here; the claim test pins ROOTS.
IDENTITY_FIND_MAXDEPTH = 4
IDENTITY_SIZE = 64

_OPERATOR_OFFBOX = (
    "decryption/access secret — operator-managed OFF-BOX in their password "
    "manager by decision (2026-12-02 08:30); never in a box backup layer"
)
_REISSUE = "re-issuable by logging in again (operator-managed credential)"
_DESKTOP = "desktop/browser/IDE state — not domain state; rebuilt by reinstall"


@dataclass(frozen=True)
class StateSpec:
    name: str
    path: str                       # "~/..." = the real user's home, or "/..."
    kind: str
    layers: Tuple[str, ...] = ()
    reason: str = ""                # REQUIRED when layers is empty
    pruner: str = ""                # who bounds its growth, "" = static size
    notes: str = field(default="", compare=False)


def _s(name, path, kind, layers=(), reason="", pruner="", notes=""):
    return StateSpec(name, path, kind, tuple(layers), reason, pruner, notes)


FB, IB, BC = "fleet_backup", "identity_backup", "box_config_capture"

INVENTORY: List[StateSpec] = [
    # --- RNS / LXMF identities and their configs ---
    _s("etc_reticulum", "/etc/reticulum", "identity", (FB, IB, BC),
       notes="rnsd service config + transport identity (shared instance)"),
    _s("user_reticulum", "~/.reticulum", "identity", (FB, IB),
       notes="the USER's RNS identity — a SECOND key"),
    _s("meshchatx_reticulum", "~/.reticulum-meshchatx", "config",
       reason="empty config dir of MeshChatX's isolated stack; its identities "
              "live in ~/.local/share/meshchatx-rns (identity_backup)"),
    _s("nomadnetwork", "~/.nomadnetwork", "identity", (IB,),
       notes="identity via identity_backup; pages/cache regrow"),
    _s("meshchatx", "~/.local/share/meshchatx", "identity", (IB,)),
    _s("meshchatx_rns", "~/.local/share/meshchatx-rns", "identity", (IB,)),
    _s("meshchatx_public", "~/.local/share/meshchatx-public", "assets",
       reason="static web assets MeshChatX installs (no identity files, "
              "measured 2026-12-02)"),
    # --- the apps' own config + data ---
    _s("meshforge_config", "~/.config/meshforge", "config", (FB, IB, BC)),
    _s("meshanchor_config", "~/.config/meshanchor", "config", (IB, BC),
       notes="NOT in fleet_backup (claim check caught it 2026-12-02): nightly "
             "coverage is identities only; full config is the monthly vault"),
    _s("meshforge_data", "~/.local/share/meshforge", "history",
       reason="5+ GB map/telemetry history; regrows (fleet_backup header)",
       pruner="utils.db_inventory retention"),
    _s("meshanchor_data", "~/.local/share/meshanchor", "history",
       reason="MeshAnchor history; regrows"),
    _s("virtual_fleet", "~/.local/state/meshforge/virtual_fleet", "fixture",
       reason="lab.virtual_fleet sandbox (since 2026-08-27): its RNS identities "
              "are disposable — a rebuilt sandbox mints new ones"),
    _s("mf7_review_tools", "~/.local/share/meshforge/mf7-review-tools",
       "fixture",
       reason="stale 65 MB review build tree (2026-10-12) holding test-fixture "
              "identities; candidate for the stale-data pruner, not a backup"),
    _s("meshforge_state", "~/.local/state/meshforge", "state",
       reason="cron verdicts, spools, logs — regenerate within a cycle"),
    _s("meshanchor_state", "~/.local/state/meshanchor", "state",
       reason="MeshAnchor runtime state — regenerates"),
    _s("mqtt_edit_lease", "~/.config/.meshforge.mqtt-edit.lease", "state",
       reason="transient edit lock; must NOT survive a restore"),
    _s("rns_gateway", "~/.config/rns-gateway", "state",
       reason="nodes.json/health.json runtime snapshots — regenerate"),
    _s("meshing_around_clients", "~/.config/meshing-around-clients", "state",
       reason="network_state.json runtime snapshot — regenerates"),
    _s("user_meshtasticd", "~/.config/meshtasticd", "state",
       reason="empty root-owned dir; the radio config is /etc/meshtasticd"),
    _s("user_systemd_units", "~/.config/systemd", "config", (FB, BC)),
    _s("user_systemd_timers_state", "~/.local/share/systemd", "state",
       reason="persistent-timer stamps; systemd recreates"),
    # --- RNode provisioning keys (measured in NO layer 2026-12-02) ---
    _s("rnodeconf", "~/.config/rnodeconf", "assets",
       reason="firmware download cache + trusted_keys; rnodeconf re-fetches. "
              "The two signing keys below are specced separately"),
    _s("rnode_signing_key", "~/.config/rnodeconf/firmware/signing.key",
       "identity", (IB,)),
    _s("rnode_device_key", "~/.config/rnodeconf/firmware/device.key",
       "identity", (IB,)),
    # --- /etc domain dirs ---
    _s("etc_meshtasticd", "/etc/meshtasticd", "config", (FB, BC)),
    _s("etc_meshtasticd_ssl", "/etc/meshtasticd/ssl", "secret",
       reason="meshtasticd web TLS cert+key, root-only (opaque to a user "
              "audit); captured monthly by box_config_capture's sudo find of "
              "/etc/meshtasticd, NOT by fleet_backup. re-issuable: self-signed"),
    _s("etc_meshforge", "/etc/meshforge", "config", (FB, BC)),
    _s("etc_meshanchor", "/etc/meshanchor", "config", (BC,)),
    _s("etc_mosquitto", "/etc/mosquitto", "config", (FB,)),
    # --- credentials ---
    _s("age_keys", "~/.config/age", "secret", reason=_OPERATOR_OFFBOX),
    _s("fleet_email_creds", "~/.config/fleet_email_creds", "secret",
       reason=_REISSUE + " (SMTP app password); OPEN: operator may want it "
              "in the encrypted identity layer"),
    _s("fleet_push_topic", "~/.config/fleet_push_topic", "secret",
       reason=_REISSUE + " (ntfy topic); OPEN: same class as the topic "
              "already in identity_backup — operator call"),
    _s("fleet_push_topic_test", "~/.config/fleet_push_topic_test", "secret",
       reason=_REISSUE + " (test ntfy topic)"),
    _s("gh_cli", "~/.config/gh", "secret", reason=_REISSUE + " (gh auth login)"),
    _s("anthropic_cli", "~/.config/anthropic", "secret", reason=_REISSUE),
    _s("rpi_connect", "~/.config/com.raspberrypi.connect", "secret",
       reason=_REISSUE + " (Raspberry Pi Connect sign-in)"),
    _s("rpcc", "~/.config/rpcc", "config",
       reason="single config.ini of a desktop tool; not domain state"),
    _s("git_config", "~/.config/git", "config",
       reason="git ignore/attributes; trivially re-created"),
    _s("claude_share", "~/.local/share/claude", "assets",
       reason="Claude Code install; reinstall restores it (memory has its "
              "own layers: memory git + moc1 rsync)"),
    _s("claude_state", "~/.local/state/claude", "state",
       reason="Claude Code runtime state"),
    _s("pipx", "~/.local/share/pipx", "assets", reason="pipx venvs; reinstall"),
    _s("pipx_state", "~/.local/state/pipx", "state", reason="pipx install logs; regenerate"),
    _s("boot_survival_log", "~/.local/state/boot_survival.log", "state",
       reason="audit log appended daily; regrows"),
]

# Desktop/browser/IDE entries: one shared reason, listed BY NAME (an allowlist —
# an unknown new name still fails). Present only on desktop boxes.
DESKTOP_NAMES = frozenset({
    # ~/.config
    "BraveSoftware", "chromium", "chromium-headless", "Code", "dconf",
    "geany", "google-chrome", "gtk-3.0", "gtk-4.0", "htop", "kanshi", "labwc",
    "libfm", "lxterminal", "mate", "menus", "microsoft-edge", "mimeapps.list",
    "Mousepad", "mozilla", "opera", "pcmanfm", "procps", "pulse", "Thonny",
    "user-dirs.dirs", "user-dirs.locale", "vivaldi", "wf-panel-pi",
    "xarchiver", "xsettingsd",
    # ~/.local/share
    "applications", "desktop-directories", "flatpak", "gvfs-metadata",
    "icons", "keyrings", "man", "nano", "recently-used.xbel", "Trash",
    "xyzservices",
    # ~/.local/state
    "lesshst", "wireplumber",
})

# Top-level roots whose every immediate child needs a spec (or DESKTOP_NAMES).
_DIR_ROOTS = (".config", ".local/share", ".local/state")
# /etc children that are domain state when present (dirs only).
ETC_DOMAIN_PATTERNS = ("mesh*", "*reticulum*", "rns*", "lxm*", "nomad*",
                       "mosquitto*", "ntfy*")
# Home dot-dirs scanned for identity-shaped files besides the _DIR_ROOTS.
_HOME_IDENTITY_GLOBS = (".reticulum*", ".nomadnetwork", ".lxm*")
_SCAN_MAXDEPTH = 7


# ---------------------------------------------------------------- lookups

def _expand(path: str, home: Path, etc: Path) -> Path:
    if path.startswith("~/"):
        return home / path[2:]
    if path.startswith("/etc/") or path == "/etc":
        return etc / path[len("/etc/"):] if path != "/etc" else etc
    return Path(path)


def _covering_spec(display: str) -> Optional[StateSpec]:
    """Deepest spec whose path equals or contains ``display``."""
    best = None
    for s in INVENTORY:
        if display == s.path or display.startswith(s.path.rstrip("/") + "/"):
            if best is None or len(s.path) > len(best.path):
                best = s
    return best


def find_spec(path: str) -> Optional[StateSpec]:
    return _covering_spec(path)


# ---------------------------------------------------------- layer claims

def _code_text(layer: str) -> str:
    """Writer script text with comment lines dropped (a comment is no capture)."""
    text = (_REPO / LAYERS[layer]).read_text()
    return "\n".join(ln for ln in text.splitlines()
                     if not ln.lstrip().startswith("#"))


def _bash_array(text: str, var: str) -> List[str]:
    m = re.search(rf"^{var}=\((.*?)\)", text, re.S | re.M)
    return re.findall(r'"([^"]+)"', m.group(1)) if m else []


def _to_display(p: str) -> str:
    for h in ("${REAL_HOME}", "$HOME", "${HOME}"):
        if p.startswith(h + "/"):
            return "~/" + p[len(h) + 1:]
    return p


def identity_backup_roots() -> List[str]:
    return [_to_display(p) for p in _bash_array(_code_text(IB), "ROOTS")]


def identity_backup_extra_files() -> List[str]:
    return [_to_display(p) for p in _bash_array(_code_text(IB), "EXTRA_FILES")]


def layer_captures(layer: str, path: str) -> bool:
    """Does ``layer``'s writer capture ``path``? Static, comments stripped."""
    try:
        code = _code_text(layer)
    except OSError:
        return False
    if layer == IB:
        return (path in identity_backup_extra_files()
                or any(path == r or path.startswith(r + "/")
                       for r in identity_backup_roots()))
    spellings = [path]
    if path.startswith("~/"):
        spellings = [h + "/" + path[2:] for h in _HOME_SPELLING[layer]]
    return any(sp in code for sp in spellings)


# ------------------------------------------------------------------ audit

@dataclass
class AuditResult:
    findings: List[Tuple[str, str]] = field(default_factory=list)
    unreadable: List[str] = field(default_factory=list)
    opaque: List[str] = field(default_factory=list)  # specced, unreadable
    scanned_files: int = 0

    @property
    def exit_code(self) -> int:
        if self.findings:
            return 1
        return 2 if self.unreadable else 0


def _listdir(p: Path) -> List[str]:
    return os.listdir(p)


def _display(p: Path, home: Path, etc: Path) -> str:
    try:
        return "~/" + str(p.relative_to(home))
    except ValueError:
        pass
    try:
        rel = p.relative_to(etc)
        return "/etc/" + str(rel) if str(rel) != "." else "/etc"
    except ValueError:
        return str(p)


def _identity_covered(display: str, size: int) -> bool:
    """Would a layer capture this key file? Mirrors the writers' own rules."""
    if display in identity_backup_extra_files():
        return True
    name = display.rsplit("/", 1)[-1]
    if "identity" in name and size == IDENTITY_SIZE:
        for root in identity_backup_roots():
            if display.startswith(root + "/"):
                depth = display[len(root) + 1:].count("/") + 1
                if depth <= IDENTITY_FIND_MAXDEPTH:
                    return True
    spec = _covering_spec(display)
    if spec is None:
        return False
    if spec.kind in KEY_DECIDING_KINDS:
        return True
    # Otherwise only an EXACT file spec with a layer vouches; a directory
    # spec's layers do not prove a key inside it is captured.
    return spec.path == display and bool(spec.layers)


def _check_key(p: Path, res: AuditResult, home: Path, etc: Path) -> None:
    try:
        size = p.stat().st_size
    except OSError:
        res.unreadable.append(_display(p, home, etc))
        return
    if p.name.endswith(".key") or ("identity" in p.name and size == IDENTITY_SIZE):
        d = _display(p, home, etc)
        try:
            covered = _identity_covered(d, size)
        except OSError:  # the writer script itself is missing/unreadable
            if LAYERS[IB] not in res.unreadable:
                res.unreadable.append(LAYERS[IB])
            return
        if not covered:
            res.findings.append(("identity_uncovered", d))


def _walk(root: Path, res: AuditResult, home: Path, etc: Path, depth=0):
    if depth > _SCAN_MAXDEPTH:
        return
    try:
        names = _listdir(root)
    except FileNotFoundError:
        return
    except OSError:
        d = _display(root, home, etc)
        spec = _covering_spec(d)
        # An exactly-specced dir is a WRITTEN decision about an opaque path
        # (e.g. root-only TLS keys) — not an unknown. Anything else is.
        if spec is not None and spec.path == d:
            res.opaque.append(d)
        else:
            res.unreadable.append(d)
        return
    for n in sorted(names):
        p = root / n
        if p.is_symlink():
            continue
        if p.is_dir():
            _walk(p, res, home, etc, depth + 1)
        elif p.is_file():
            res.scanned_files += 1
            _check_key(p, res, home, etc)


def audit(home: Path, etc: Path = Path("/etc")) -> AuditResult:
    res = AuditResult()
    identity_roots: List[Path] = []
    # 1. every top-level entry under the dir roots needs a spec
    for rel in _DIR_ROOTS:
        root = home / rel
        try:
            names = _listdir(root)
        except FileNotFoundError:
            continue
        except OSError:
            res.unreadable.append("~/" + rel)
            continue
        for n in sorted(names):
            d = f"~/{rel}/{n}"
            if n not in DESKTOP_NAMES and _covering_spec(d) is None:
                res.findings.append(("unlisted", d))
            spec = _covering_spec(d)
            if n not in DESKTOP_NAMES and not (spec and spec.kind == "desktop"):
                identity_roots.append(root / n)
    # 2. domain /etc dirs need a spec
    try:
        etc_names = _listdir(etc)
    except OSError:
        etc_names = []
        res.unreadable.append("/etc")
    for n in sorted(etc_names):
        if not (etc / n).is_dir() or (etc / n).is_symlink():
            continue
        if any(fnmatch.fnmatch(n, pat) for pat in ETC_DOMAIN_PATTERNS):
            d = f"/etc/{n}"
            if _covering_spec(d) is None:
                res.findings.append(("unlisted", d))
            identity_roots.append(etc / n)
    # 3. identity-shaped files must be captured
    try:
        for n in sorted(_listdir(home)):
            if any(fnmatch.fnmatch(n, g) for g in _HOME_IDENTITY_GLOBS):
                identity_roots.append(home / n)
    except OSError:
        res.unreadable.append("~")
    for r in identity_roots:
        if r.is_dir() and not r.is_symlink():
            _walk(r, res, home, etc)
        elif r.is_file():
            _check_key(r, res, home, etc)
    return res
