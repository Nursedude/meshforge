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

identity_backup coverage is read from that layer's OWN seal on this box
(MANIFEST.sha256 — review r1/r2/r3, one seam): the writer records host +
sha256 per file only after gpg succeeded. A key is covered iff its CURRENT
content hash is sealed for THIS host. No seal = the layer is not live here;
a seal for another host (the memory dir is mirrored fleet-wide) vouches for
nothing; a sealed path whose content changed = identity_differs_from_backup.
Key files are HASHED to compare, never printed.

What this does NOT prove: that a layer's archive restores (the restore
drill's job), or that fleet_backup / box_config_capture actually run on this
box (their liveness is not checked; only identity_backup's is).
Blind spot: key files are recognised by NAME — PLAINTEXT_TAR_EXCLUDES on the
file or any directory above it, any size (the writer seals only 64-byte
``*identity*`` files; any other one reads uncovered until specced).
Case-folding of exotic Unicode names (e.g. U+0130) may differ between
``find -iname`` and Python ``.lower()``.
Hash-named RNS identities (``storage/identities/<hash>``) are not examined.
"""

from __future__ import annotations

import fnmatch
import functools
import hashlib
import os
import re
import socket
import stat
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
IDENTITY_BACKUP_MANIFEST = "MANIFEST.txt"   # human-readable listing
IDENTITY_BACKUP_SEAL = "MANIFEST.sha256"    # host + sha256 per file: the audit's ONLY source
# The writer's RUN WITNESS (reviews r8/r9): FAILED is present iff its last run
# did not succeed (any rc but 0/75; a refusal lists its paths); OK is touched on
# every success and aged here. Home-relative; pinned to the script by test.
IDENTITY_BACKUP_REFUSED = ".local/state/meshforge/ib-writer.failed"
IDENTITY_BACKUP_OK = ".local/state/meshforge/ib-writer.ok"
# D1 (operator 12-02): a changed key reseals WITHOUT asking but is never silent
# and never loses the old key — the writer keeps the previous blob on disk as
# identity_backup/prev-<id>.gpg and lists the change here; the audit SAYS the
# key-shaped ones for a week (and checks the kept copy's content).
IDENTITY_BACKUP_CHANGED = ".local/state/meshforge/ib-writer.changed"
IDENTITY_BACKUP_NOTICE_S = 7 * 24 * 3600
# The writer runs every 6 h; a live layer whose last success is older than
# this is a writer that stopped (hung on its lock, cron gone, failing early).
IDENTITY_BACKUP_STALE_S = 24 * 3600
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
# Source/doc/example FILES are never keys, whatever their name says (measured
# 12-02: psk_leak_guard.sh, *password*.patch, pskfile.example in review trees
# and /etc/mosquitto) — and the tar COPIES them (one rule, review r6; pinned
# to lib/backup_secrets.sh NOT_A_KEY_SUFFIXES by test). Under a secret-NAMED
# dir there is no exemption: the tar drops that whole subtree.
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
    _s("meshforge_archive", "~/.local/share/meshforge-archive", "history",
       reason="operator-ordered archive (GO 2026-12-20) of dormant "
              "node_history DBs moved out of the db_integrity scan roots; "
              "each subdir's README says origin + restore. In NO backup "
              "layer by decision: the data stopped growing in May/July and "
              "is not reproducible, so keep-or-delete is the OPERATOR's "
              "ruling — never a pruner, never a hand rm",
       notes="1.9 GB on the manager box, 0.9 GB on one gateway (12-20)"),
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
    _s("honest_verdict_history", "~/.local/state/meshforge/honest_verdicts.jsonl",
       "history",
       reason="per-SHA honest_status verdict records (Fix 2, 12-21) — the REL-1 "
              "soak gate's evidence beside the ledger rows; NOT regenerable, but "
              "a lost file only makes the gate fall back to rows and FAIL loud, "
              "never pass falsely",
       pruner="history.append_jsonl rotation (VERDICT_HISTORY_MAX_BYTES)"),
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
    """The SECRET_EXCLUDES array the plaintext tar leaves out."""
    return tuple(_bash_array((_REPO / SECRETS_LIB).read_text(), "SECRET_EXCLUDES"))


def fleet_backup_tar_exempt_suffixes() -> Tuple[str, ...]:
    """The NOT_A_KEY_SUFFIXES array: matching FILES the tar still copies."""
    return tuple(_bash_array((_REPO / SECRETS_LIB).read_text(), "NOT_A_KEY_SUFFIXES"))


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
    truncated: List[str] = field(default_factory=list)  # depth / off-box links
    scanned_files: int = 0
    # identity_backup on THIS box: "live" | "absent" | "foreign" | "stale" | "unread"
    identity_layer: str = "unread"
    # informational: (kind, detail). Never a finding — but an UNREADABLE or
    # malformed notice is (in `unreadable`, exit 2): unobservable != quiet.
    notices: List[Tuple[str, str]] = field(default_factory=list)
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


def local_host() -> str:
    """Short hostname, the same string identity_backup.sh's `hostname -s` seals."""
    return socket.gethostname().split(".")[0]


@dataclass(frozen=True)
class Seal:
    """What identities.tar.gz.gpg holds: display path -> sha256 of content."""
    sha: Dict[str, str] = field(default_factory=dict)


def read_identity_seal(home: Path, host: Optional[str] = None) -> Tuple[str, Seal]:
    """identity_backup's state on THIS box, from the writer's own seal.

    The seal (MANIFEST.sha256) is written only after gpg succeeded, and set
    aside (.seal.prev, never read here) while a reseal is in flight — so its
    presence IS the evidence.
    ("live", s)     — seal for this host whose `blob` line is the sha256 of
                      the ciphertext on disk (review r4: the seal is BOUND
                      to the blob — a swapped blob no longer reads live)
    ("absent", ∅)   — no seal or no blob: the layer does not run here
    ("foreign", ∅)  — a seal for ANOTHER host: the memory dir is rsync'd to
                      every peer (review r3); it vouches for nothing here
    ("stale", ∅)    — seal present but the blob is empty or not the one it
                      names (UNKNOWN)
    ("unread", ∅)   — the seal could not be read/decoded/parsed (UNKNOWN)
    """
    out = home / IDENTITY_BACKUP_OUT
    seal_p, blob = out / IDENTITY_BACKUP_SEAL, out / IDENTITY_BACKUP_BLOB
    try:
        blob_size = blob.stat().st_size
        raw = seal_p.read_bytes()
    except FileNotFoundError:
        return "absent", Seal()
    except OSError:
        return "unread", Seal()
    if b"\0" in raw:
        return "unread", Seal()  # the writer's gate (cmp) reseals such a file
    # surrogateescape: a non-UTF-8 FILE NAME maps back to the same bytes on
    # disk (review r5: strict decoding blinded the whole layer)
    text = raw.decode("utf-8", "surrogateescape")
    prefix = str(home).rstrip("/") + "/"
    hosts, sealed_blob, sha = [], None, {}
    # split on \n ONLY: str.splitlines() also splits \r, \x0c, U+2028 — the
    # writer's line format is sha256sum's, which only escapes via a leading \
    for ln in text.split("\n"):
        if not ln.strip() or ln.startswith("#"):
            continue
        if ln.startswith("host "):
            hosts.append(ln[5:])  # EXACT, like the writer's sed (review r7)
            continue
        if ln.startswith("blob "):
            sealed_blob = ln[5:].strip()
            continue
        digest, sep, path = ln.partition("  ")
        if not sep or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return "unread", Seal()  # incl. sha256sum's \-escaped lines
        sha["~/" + path[len(prefix):] if path.startswith(prefix) else path] = digest
    if len(hosts) != 1:
        return "unread", Seal()  # the writer refuses (exit 6) on the same seal
    if hosts[0] != (host if host is not None else local_host()):
        return "foreign", Seal()
    if blob_size == 0 or sealed_blob is None:
        return "stale", Seal()
    try:
        if _sha256(blob) != sealed_blob:
            return "stale", Seal()
    except OSError:
        return "unread", Seal()  # can't hash the blob -> UNKNOWN, never live
    return "live", Seal(sha)


def _name_matches(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pat) for pat in PLAINTEXT_TAR_EXCLUDES)


def _name_is_candidate(name: str, in_secret_dir: bool = False) -> bool:
    """Exactly the set lib/backup_secrets.sh leaves OUT of the plaintext tar:
    everything under a secret-named dir; elsewhere a matching name that is
    not source/doc/example. Size plays no part (review r6: a non-64-byte
    *identity* file was dropped by the tar and ignored by the audit)."""
    if in_secret_dir:
        return True
    low = name.lower()
    if low.endswith(_NOT_A_KEY_SUFFIXES):
        return False
    return _name_matches(name)


def _is_key_name(name: str, size: int, in_secret_dir: bool = False) -> bool:
    return _name_is_candidate(name, in_secret_dir)


def _decided(display: str) -> bool:
    """A written decision: under a key-deciding spec kind, or an exact file
    spec held by a layer other than identity_backup (whose word is its seal)."""
    spec = _covering_spec(display)
    if spec is None:
        return False
    if spec.kind in KEY_DECIDING_KINDS:
        return True
    # A directory spec's layers do not prove a key inside it is captured —
    # fleet_backup deliberately EXCLUDES secret-shaped names from its tar.
    return spec.path == display and any(l != IB for l in spec.layers)


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_key(p: Path, res: AuditResult, home: Path, etc: Path,
               seal: Seal, in_secret_dir: bool = False) -> None:
    # name first: only candidate key names cost a stat (SD-card wear)
    if not _name_is_candidate(p.name, in_secret_dir):
        return
    d = _display(p, home, etc)
    try:
        st = p.stat()
    except FileNotFoundError:
        if p.is_symlink():  # a dangling link named like a key — say so
            res.unreadable.append(d)
        return
    except OSError:
        res.unreadable.append(d)
        return
    if not stat.S_ISREG(st.st_mode) or not _is_key_name(p.name, st.st_size, in_secret_dir):
        return
    if _decided(d):
        return
    try:
        real_d = _display(Path(os.path.realpath(p)), home, etc)
    except OSError:
        real_d = d
    if d in seal.sha or real_d in seal.sha:
        return  # sealed paths are verified by _verify_sealed, name/size-blind
    res.findings.append(("identity_uncovered", d))


def _verify_sealed(seal: Seal, res: AuditResult, home: Path, etc: Path) -> None:
    """Every path the seal holds must still be a regular file with the sealed
    content — whatever its name or size now (review r5: a truncated 64-byte
    identity stopped LOOKING like a key, read CLEAN, and the next writer run
    dropped it from the blob). Gone/not-a-file -> sealed_key_missing; other
    bytes -> identity_differs_from_backup; can't look -> UNKNOWN."""
    for d in sorted(seal.sha):
        actual = (home / d[2:] if d.startswith("~/") else
                  etc / d[len("/etc/"):] if d.startswith("/etc/") else Path(d))
        try:
            st = os.stat(actual)  # follows links, like the writer's sha256sum
        except FileNotFoundError:
            res.findings.append(("sealed_key_missing", d))
            continue
        except OSError:
            res.unreadable.append(d)  # e.g. an unreadable parent: not "missing"
            continue
        if not stat.S_ISREG(st.st_mode):
            res.findings.append(("sealed_key_missing", d))
            continue
        try:
            digest = _sha256(actual)  # hashed, never printed
        except OSError:
            res.unreadable.append(d)
            continue
        if digest != seal.sha[d] and _name_is_candidate(d.rsplit("/", 1)[-1]):
            # the blob holds a DIFFERENT key than the box now uses. A sealed
            # CONFIG file (mini_dudeai.env) that was edited is not a loss —
            # the next run reseals it (review r6 N1); gone still counts.
            res.findings.append(("identity_differs_from_backup", d))


def _read_refusal(res: AuditResult, home: Path) -> None:
    w = home / IDENTITY_BACKUP_REFUSED
    try:
        raw = w.read_bytes()
    except FileNotFoundError:
        return
    except OSError:
        res.unreadable.append("~/" + IDENTITY_BACKUP_REFUSED)
        return
    prefix = str(home).rstrip("/") + "/"
    paths = [ln for ln in raw.decode("utf-8", "surrogateescape").split("\n")
             if ln and not ln.startswith("#")]
    for ln in paths:
        res.findings.append(("backup_writer_refuses",
                             "~/" + ln[len(prefix):] if ln.startswith(prefix) else ln))
    if not paths:
        res.findings.append(("backup_writer_failed", "~/" + IDENTITY_BACKUP_REFUSED))


def _prev_blob_ok(p: Path, kept: str) -> bool:
    """The kept previous blob is there AND is the blob its name claims (r2: a
    truncated or swapped file read 'previous key kept')."""
    try:
        return p.is_file() and _sha256(p)[:12] == kept
    except OSError:
        return False


def _read_key_changes(res: AuditResult, home: Path) -> None:
    """The writer's key-change notice (D1): one ``<epoch> <id|-> <path>`` line
    per change. Shown while younger than IDENTITY_BACKUP_NOTICE_S, key-shaped
    paths only (an edited config file is not news). The kept previous blob
    (``prev-<id>.gpg``) is checked ON DISK, never assumed (review r1)."""
    import time
    w = home / IDENTITY_BACKUP_CHANGED
    try:
        raw = w.read_bytes()
    except FileNotFoundError:
        return
    except OSError:
        res.unreadable.append("~/" + IDENTITY_BACKUP_CHANGED)
        return
    now = time.time()
    prefix = str(home).rstrip("/") + "/"
    out = home / IDENTITY_BACKUP_OUT
    for ln in raw.decode("utf-8", "surrogateescape").split("\n"):
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split(" ", 2)
        # [0-9], not isdigit(): "²" and a 5000-digit token passed isdigit and
        # then raised in int() (r2) — malformed must read UNKNOWN, not crash
        if (len(parts) != 3 or not re.fullmatch(r"[0-9]{1,12}", parts[0])
                or not re.fullmatch(r"-|[0-9a-f]{12}", parts[1])):
            res.unreadable.append(f"~/{IDENTITY_BACKUP_CHANGED} (malformed line)")
            continue
        epoch, kept, path = int(parts[0]), parts[1], parts[2]
        age = now - epoch
        if age > IDENTITY_BACKUP_NOTICE_S:
            continue
        if not _name_is_candidate(path.rsplit("/", 1)[-1]):
            continue
        shown = "~/" + path[len(prefix):] if path.startswith(prefix) else path
        when = " (stamped in the future: clock?)" if age < -3600 else ""
        if kept != "-" and _prev_blob_ok(out / f"prev-{kept}.gpg", kept):
            res.notices.append(("key_changed", f"{shown} · previous key kept: prev-{kept}.gpg{when}"))
        else:
            # the old key's only copy went with the reseal: a FINDING, not news
            res.findings.append(("key_changed_old_lost", f"{shown} · previous key NOT kept{when}"))


def _age_ok_stamp(res: AuditResult, home: Path) -> None:
    """A live layer must have a RECENT writer success (review r9: exits 1/3/75
    left nothing, so a writer that never succeeded sat beside CLEAN)."""
    import time
    d = "~/" + IDENTITY_BACKUP_OK
    try:
        mtime = (home / IDENTITY_BACKUP_OK).stat().st_mtime
    except FileNotFoundError:
        res.findings.append(("backup_writer_stale", d + " (no success recorded)"))
        return
    except OSError:
        res.unreadable.append(d)
        return
    age = time.time() - mtime
    if age < -3600:
        res.unreadable.append(d + " (in the future: clock?)")  # never 'fresh'
    elif age > IDENTITY_BACKUP_STALE_S:
        res.findings.append(("backup_writer_stale", f"{d} ({int(age // 3600)} h old)"))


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


# A symlink into the system tree is not this box's STATE; following it walked
# /usr/share (61k files, 255 false findings — review r3). Witnessed, not walked.
_SYSTEM_PREFIXES = ("/proc", "/sys", "/dev", "/run", "/usr", "/bin", "/sbin",
                    "/lib", "/boot", "/snap")


def _off_box(real: str) -> bool:
    return real == "/" or any(real == p or real.startswith(p + "/")
                              for p in _SYSTEM_PREFIXES)


def _walk(root: Path, res: AuditResult, home: Path, etc: Path,
          seal: Seal, depth=0, in_secret_dir=False):
    d = _display(root, home, etc)
    if _walk_decided(d):
        return
    try:
        real = os.path.realpath(root)
    except OSError:
        res.unreadable.append(d)
        return
    if _off_box(real):
        res.truncated.append(d)  # a witness, never silent
        return
    if real in res._seen:  # a symlink loop or a second path to one tree
        return
    if depth > _SCAN_MAXDEPTH:
        res.truncated.append(d)  # a witness, never silent
        return
    res._seen.add(real)
    try:
        names = _listdir(root)
    except FileNotFoundError:
        return
    except OSError:
        # Unreadable = UNKNOWN, specced or not (review r2). Trees whose keys
        # are DECIDED never reach here — _walk_decided skips them.
        res.unreadable.append(d)
        return
    for n in sorted(names):
        p = root / n
        try:
            is_dir, is_file = p.is_dir(), p.is_file()  # links FOLLOWED
        except OSError:
            res.unreadable.append(_display(p, home, etc))
            continue
        if is_dir:
            _walk(p, res, home, etc, seal, depth + 1,
                  in_secret_dir or _name_matches(n))
        else:
            if is_file:
                res.scanned_files += 1
            _check_key(p, res, home, etc, seal, in_secret_dir)


def audit(home: Path, etc: Path = Path("/etc"),
          host: Optional[str] = None) -> AuditResult:
    res = AuditResult()
    res.identity_layer, seal = read_identity_seal(home, host)
    if res.identity_layer in ("stale", "unread"):
        res.unreadable.append(f"~/{IDENTITY_BACKUP_OUT}/{IDENTITY_BACKUP_SEAL}")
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
        if not any(fnmatch.fnmatch(n, pat) for pat in ETC_DOMAIN_PATTERNS):
            continue
        isd = _is_dir(etc / n)
        if isd is None:
            res.unreadable.append(f"/etc/{n}")
            continue
        if not isd:
            continue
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
    # 4. every sealed key: still on the box, same bytes (reviews r4/r5)
    _verify_sealed(seal, res, home, etc)
    # 5. the writer's own word: while it is not succeeding, never CLEAN (r8/r9)
    _read_refusal(res, home)
    _read_key_changes(res, home)
    if res.identity_layer == "live":
        _age_ok_stamp(res, home)
    for r in identity_roots:
        isd = _is_dir(r)
        if isd is None:
            res.unreadable.append(_display(r, home, etc))
        elif isd:
            _walk(r, res, home, etc, seal, 0, _name_matches(r.name))
        else:
            if r.is_file():
                res.scanned_files += 1
            _check_key(r, res, home, etc, seal, _name_matches(r.name))
    return res
