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

identity_backup coverage is read from that layer's OWN manifest on this box
(review r1, 2026-12-02): the script text says what it WOULD capture, the
manifest says what the encrypted blob DOES hold. No manifest = the layer is
not live here, so it vouches for nothing. A manifest newer than the blob (the
gpg step failed after the manifest was written) = UNKNOWN.

What this does NOT prove: that a layer's archive restores (the restore
drill's job), or that fleet_backup / box_config_capture actually run on this
box (their liveness is not checked; only identity_backup's is).
Blind spot: key files are recognised by NAME (``*.key``, or ``*identity*`` of
64 bytes). Hash-named RNS identities (``storage/identities/<hash>``) are not
examined.
"""

from __future__ import annotations

import fnmatch
import functools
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

# identity_backup.sh's OUT dir (home-relative); the claim test pins it to the
# script's own MEM/OUT assignments.
IDENTITY_BACKUP_OUT = ".claude/projects/-opt-meshforge/memory/identity_backup"
IDENTITY_BACKUP_MANIFEST = "MANIFEST.txt"
IDENTITY_BACKUP_BLOB = "identities.tar.gz.gpg"

# Secret-shaped names fleet_backup.sh must NOT copy into its plaintext tar
# (it is scp'd to every peer). ONE list with scripts/lib/backup_secrets.sh
# SECRET_EXCLUDES (pinned equal by test); both match case-insensitively. The
# audit treats EVERY name these match as a key (review r2: it used to check
# only *.key / *identity*, so a pwfile the tar dropped was flagged by nothing).
PLAINTEXT_TAR_EXCLUDES = ("*.key", "*.pem", "*.p12", "*.pfx", "*passw*",
                          "*pwfile*", "*psk*", "*secret*", "*token*",
                          "*credential*", "*identity*")
SECRETS_LIB = "scripts/lib/backup_secrets.sh"
# Source/doc/example files are never keys, whatever their name says (measured
# 12-02: psk_leak_guard.sh, *password*.patch, pskfile.example in review trees
# and /etc/mosquitto). The TAR still excludes them — harmless there.
_NOT_A_KEY_SUFFIXES = (".py", ".pyc", ".md", ".rst", ".patch", ".diff",
                       ".sh", ".html", ".htm", ".js", ".css", ".example",
                       ".sample")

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
    # False = a WRITTEN decision that this tree holds no domain keys (an
    # installed venv/app); the audit does not walk it. Needs a reason.
    scan_keys: bool = True


def _s(name, path, kind, layers=(), reason="", pruner="", notes="",
       scan_keys=True):
    return StateSpec(name, path, kind, tuple(layers), reason, pruner, notes,
                     scan_keys)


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
    _s("meshchatx_session_secret", "~/.local/share/meshchatx/session_secret",
       "secret",
       reason=_REISSUE + " — MeshChatX web-session signing secret; a lost "
              "one regenerates and browsers log in again (not an RNS "
              "identity; measured in no layer 2026-12-02)"),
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
    _s("review_exports", "~/.local/share/meshforge/reviews", "fixture",
       reason="review export trees (whole repo copies for non-author review "
              "rounds); their key-shaped files are repo templates/fixtures, "
              "not this box's secrets; candidate for the stale-data pruner"),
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
              "own layers: memory git + moc1 rsync)", scan_keys=False),
    _s("claude_state", "~/.local/state/claude", "state",
       reason="Claude Code runtime state"),
    _s("pipx", "~/.local/share/pipx", "assets",
       reason="pipx venvs; reinstall (site-packages, no domain keys — 208 "
              "dirs past the scan depth, 2026-12-02)", scan_keys=False),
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

_TRAILING_COMMENT = re.compile(r"\s+#(?![{#]).*$")
_MESSAGE_LINE = re.compile(r"^\s*(log_\w+|echo|printf)\b")


@functools.lru_cache(maxsize=None)
def _code_text(layer: str) -> str:
    """Writer script text minus what cannot capture anything: whole-line and
    trailing comments, and message lines (log_*/echo/printf) — a path named
    in a warning is not a path copied (review r1 nit)."""
    text = (_REPO / LAYERS[layer]).read_text()
    out = []
    for ln in text.splitlines():
        if ln.lstrip().startswith("#") or _MESSAGE_LINE.match(ln):
            continue
        out.append(_TRAILING_COMMENT.sub("", ln))
    return "\n".join(out)


def _bash_array(text: str, var: str) -> List[str]:
    m = re.search(rf"^[ \t]*(?:local[ \t]+)?{var}=\((.*?)\)", text, re.S | re.M)
    return re.findall(r'"([^"]+)"', m.group(1)) if m else []


def _to_display(p: str) -> str:
    for h in ("${REAL_HOME}", "$HOME", "${HOME}"):
        if p.startswith(h + "/"):
            return "~/" + p[len(h) + 1:]
    return p


@functools.lru_cache(maxsize=None)
def identity_backup_roots() -> Tuple[str, ...]:
    return tuple(_to_display(p) for p in _bash_array(_code_text(IB), "ROOTS"))


@functools.lru_cache(maxsize=None)
def identity_backup_extra_files() -> Tuple[str, ...]:
    return tuple(_to_display(p)
                 for p in _bash_array(_code_text(IB), "EXTRA_FILES"))


def fleet_backup_tar_excludes() -> Tuple[str, ...]:
    """The SECRET_EXCLUDES array fleet_backup.sh hands to tar --exclude."""
    return tuple(_bash_array((_REPO / SECRETS_LIB).read_text(), "SECRET_EXCLUDES"))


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
    # whole-token match: "/etc/mesh" must not ride "/etc/meshforge"
    return any(re.search(re.escape(sp) + r"(?![\w.-])", code)
               for sp in spellings)


# ------------------------------------------------------------------ audit

@dataclass
class AuditResult:
    findings: List[Tuple[str, str]] = field(default_factory=list)
    unreadable: List[str] = field(default_factory=list)
    truncated: List[str] = field(default_factory=list)  # below _SCAN_MAXDEPTH
    scanned_files: int = 0
    # identity_backup on THIS box: "live" | "absent" | "stale" | "unread"
    identity_layer: str = "unread"
    _seen: set = field(default_factory=set, repr=False)  # realpaths walked

    @property
    def exit_code(self) -> int:
        if self.findings:
            return 1
        return 2 if (self.unreadable or self.truncated) else 0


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


@dataclass(frozen=True)
class Manifest:
    paths: frozenset = frozenset()
    blob_mtime: float = 0.0


def read_identity_manifest(home: Path) -> Tuple[str, Manifest]:
    """identity_backup's live state on this box + the paths its blob holds.

    ("live", m)   — manifest present, blob non-empty, manifest not newer
    ("absent", ∅) — no manifest or no blob: the layer does not run here
    ("stale", ∅)  — manifest newer than the blob (gpg failed after the
                    manifest was written) or an EMPTY blob: the list is not
                    what the blob holds (UNKNOWN, never vouched)
    """
    out = home / IDENTITY_BACKUP_OUT
    man, blob = out / IDENTITY_BACKUP_MANIFEST, out / IDENTITY_BACKUP_BLOB
    try:
        m_st, b_st = man.stat(), blob.stat()
    except FileNotFoundError:
        return "absent", Manifest()
    if m_st.st_mtime > b_st.st_mtime + 1 or b_st.st_size == 0:
        return "stale", Manifest()
    prefix = str(home).rstrip("/") + "/"
    paths = set()
    for ln in man.read_text().splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        paths.add("~/" + ln[len(prefix):] if ln.startswith(prefix) else ln)
    return "live", Manifest(frozenset(paths), b_st.st_mtime)


def _name_is_candidate(name: str) -> bool:
    low = name.lower()
    if low.endswith(_NOT_A_KEY_SUFFIXES):
        return False
    return any(fnmatch.fnmatchcase(low, pat) for pat in PLAINTEXT_TAR_EXCLUDES)


def _is_key_name(name: str, size: int) -> bool:
    """A secret-shaped name. ``*identity*`` additionally needs the 64-byte RNS
    size (an identity_notes.txt is not a key); every other pattern is a key
    at any size — the plaintext tar drops it, so some other layer must hold it."""
    if not _name_is_candidate(name):
        return False
    low = name.lower()
    for pat in PLAINTEXT_TAR_EXCLUDES:
        if fnmatch.fnmatchcase(low, pat):
            if pat == "*identity*" and size != IDENTITY_SIZE:
                continue
            return True
    return False


def _identity_covered(display: str, manifest: Manifest) -> bool:
    """Is this key held by a layer on THIS box, or decided by its spec?"""
    if display in manifest.paths:
        return True
    spec = _covering_spec(display)
    if spec is None:
        return False
    if spec.kind in KEY_DECIDING_KINDS:
        return True
    # Otherwise only an EXACT file spec vouches, and only through a layer
    # other than identity_backup (whose word is its manifest, above). A
    # directory spec's layers do not prove a key inside it is captured —
    # fleet_backup deliberately EXCLUDES secret-shaped names from its tar.
    return spec.path == display and any(l != IB for l in spec.layers)


def _check_key(p: Path, res: AuditResult, home: Path, etc: Path,
               manifest: Manifest) -> None:
    # name first: only candidate key names cost a stat (SD-card wear)
    if not _name_is_candidate(p.name):
        return
    try:
        st = p.stat()
    except OSError:
        res.unreadable.append(_display(p, home, etc))
        return
    if _is_key_name(p.name, st.st_size):
        d = _display(p, home, etc)
        if not _identity_covered(d, manifest):
            res.findings.append(("identity_uncovered", d))
        elif d in manifest.paths and st.st_mtime > manifest.blob_mtime + 1:
            # review r2: listed, but rewritten AFTER the blob was sealed —
            # the backup holds a DIFFERENT key than the box now uses
            res.findings.append(("identity_newer_than_backup", d))


def _is_dir(p: Path) -> Optional[bool]:
    """is_dir FOLLOWING links (a key behind a symlinked dir is still on this
    box — review r2); None = could not stat (EACCES on 3.13)."""
    try:
        return p.is_dir()
    except OSError:
        return None


def _walk_decided(display: str) -> bool:
    """A tree whose keys are DECIDED by its own spec is not walked at all."""
    spec = _covering_spec(display)
    return (spec is not None and spec.path == display
            and (spec.kind in KEY_DECIDING_KINDS or not spec.scan_keys))


def _walk(root: Path, res: AuditResult, home: Path, etc: Path,
          manifest: Manifest, depth=0):
    if _walk_decided(_display(root, home, etc)):
        return
    try:
        real = os.path.realpath(root)
    except OSError:
        res.unreadable.append(_display(root, home, etc))
        return
    if real in res._seen:  # a symlink loop or a second path to one tree
        return
    res._seen.add(real)
    if depth > _SCAN_MAXDEPTH:
        res.truncated.append(_display(root, home, etc))  # a witness, never silent
        return
    try:
        names = _listdir(root)
    except FileNotFoundError:
        return
    except OSError:
        # Unreadable = UNKNOWN, specced or not (review r2: an "opaque by
        # spec" pass read an unreadable identity dir as CLEAN). Trees whose
        # keys are DECIDED never reach here — _walk_decided skips them.
        res.unreadable.append(_display(root, home, etc))
        return
    for n in sorted(names):
        p = root / n
        try:
            is_dir, is_file = p.is_dir(), p.is_file()  # links FOLLOWED
        except OSError:
            res.unreadable.append(_display(p, home, etc))
            continue
        if is_dir:
            _walk(p, res, home, etc, manifest, depth + 1)
        elif is_file:
            res.scanned_files += 1
            _check_key(p, res, home, etc, manifest)


def audit(home: Path, etc: Path = Path("/etc")) -> AuditResult:
    res = AuditResult()
    try:
        res.identity_layer, manifest = read_identity_manifest(home)
    except OSError:
        res.identity_layer, manifest = "unread", Manifest()
    if res.identity_layer in ("stale", "unread"):
        res.unreadable.append(f"~/{IDENTITY_BACKUP_OUT}/{IDENTITY_BACKUP_MANIFEST}")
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
        isd = _is_dir(etc / n)
        if isd is None:
            res.unreadable.append(f"/etc/{n}")
            continue
        if not isd:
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
        isd = _is_dir(r)
        if isd is None:
            res.unreadable.append(_display(r, home, etc))
        elif isd:
            _walk(r, res, home, etc, manifest)
        elif r.is_file():
            _check_key(r, res, home, etc, manifest)
    return res
