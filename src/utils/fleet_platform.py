"""Fleet platform posture — the SSOT behind the TUI's update surface.

WHAT THIS IS (2026-09-11)
-------------------------
A READ-ONLY model of two questions the fleet could not previously answer
without a session:

  1. Is this box's OS base what we intend, deliberately different, or drifting?
  2. For each pinned dependency: what do we hold, why, and what would change
     the answer?

Nothing here upgrades, installs, holds, or writes anything. The TUI renders it
as a surface; acting stays in scripts the operator runs knowingly. That split
is deliberate — an update path with fleet-wide blast radius behind a menu item
is the 2026-07-24 shape (a "restart every installed unit" sweep started a
service that was off BY DESIGN).

THE THREE-WAY DISTINCTION IS THE WHOLE POINT
--------------------------------------------
``inert`` and ``drift`` are different claims, and collapsing them is the
failure this fleet spent 08-05 through 09-02 unlearning. A box on bookworm
BY DECISION (the standalone-compat canary) must read ``inert``; a box on
bookworm because nobody looked must read ``drift``. A surface that nags about
a decision already made trains its reader to ignore it.

And ``unknown`` is neither. A box we could not observe is UNKNOWN, never OK —
unobservable is not healthy.

DECLARATIONS AGE, THEY DO NOT EXPIRE
------------------------------------
Unlike fleet_posture's dormancy (time-boxed, MANDATORY ``until``), a platform
deviation is an architectural decision, not a temporary state — forcing an
expiry would manufacture churn. But an indefinite declaration is exactly how a
call becomes policy and the policy becomes its own warrant (the 2026-09-09
freeze-review lesson: `known_benign` 3-for-3 wrong on blindness subjects). So a declaration carries ``reviewed``, and goes STALE after
``REVIEW_TTL_S`` — the deviation stays inert, the DECISION becomes visibly old.

Files:
  catalog      docs/fleet_platform.yaml                       (committed, generic)
  declarations ~/.config/meshforge/fleet_platform_declared.json (instance, MF014)
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DECLARED_BASENAME = "fleet_platform_declared.json"
DECLARED_ENV = "MESHFORGE_FLEET_PLATFORM_DECLARED"
CATALOG_ENV = "MESHFORGE_FLEET_PLATFORM_CATALOG"

# How long a deviation decision stands before the surface says "nobody has
# looked at this in a while". Not an expiry: the box stays inert.
REVIEW_TTL_S = 180 * 86400          # ~6 months

# Support tiers, closed vocabulary — consumers switch on these.
TIER_TARGET = "target"
TIER_SUPPORTED = "supported"
TIER_DEPRECATED = "deprecated"
TIERS = (TIER_TARGET, TIER_SUPPORTED, TIER_DEPRECATED)

# Verdicts, closed vocabulary.
OK = "ok"                  # on the target base
INERT = "inert"            # deviates, and the deviation is DECLARED — not a fault
DRIFT = "drift"            # deviates with no standing declaration, or is deprecated
UNKNOWN = "unknown"        # not observed, or the base is not in the catalog
VERDICTS = (OK, INERT, DRIFT, UNKNOWN)

# recheck predicate kinds, closed vocabulary.
RECHECK_KINDS = ("github_pr_merged", "github_release_stable",
                 "source_contains", "manual")

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------

@dataclass
class DistroBase:
    name: str
    tier: str
    python: Optional[str] = None
    note: str = ""


@dataclass
class Recheck:
    kind: str
    means: str = ""
    raw: Dict = field(default_factory=dict)


@dataclass
class Pin:
    name: str
    mechanism: str
    current: str
    why: str = ""
    verified_at: str = ""
    blast_radius: str = ""
    recheck: List[Recheck] = field(default_factory=list)

    @property
    def self_monitoring(self) -> bool:
        """True when at least one predicate is machine-checkable.

        A pin whose only predicate is ``manual`` is NOT self-monitoring, and
        the surface must say so rather than let its presence in this file
        imply something is watching it.
        """
        return any(r.kind != "manual" for r in self.recheck)


@dataclass
class Catalog:
    bases: Dict[str, DistroBase] = field(default_factory=dict)
    pins: Dict[str, Pin] = field(default_factory=dict)
    support_floor_python: Optional[str] = None

    def target_bases(self) -> List[str]:
        return sorted(n for n, b in self.bases.items() if b.tier == TIER_TARGET)


def catalog_path() -> Path:
    env = os.environ.get(CATALOG_ENV)
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent.parent / "docs" / "fleet_platform.yaml"


def load_catalog(path: Optional[str] = None) -> Tuple[Optional[Catalog], List[str]]:
    """(catalog, []) or (None, errors). Never error -> empty catalog: an empty
    baseline would read "nothing is expected, all fine" for the whole fleet.
    """
    p = Path(path) if path else catalog_path()
    try:
        import yaml
    except ImportError:
        return None, ["PyYAML not installed — cannot read the platform catalog"]
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, [f"platform catalog not found: {p}"]
    except (OSError, ValueError) as e:
        return None, [f"platform catalog unreadable: {p}: {e}"]
    if not isinstance(data, dict):
        return None, [f"{p}: top level must be a mapping"]

    errors: List[str] = []
    plat = data.get("platform")
    if not isinstance(plat, dict):
        return None, [f"{p}: needs a top-level 'platform' mapping"]
    raw_bases = plat.get("distro_bases")
    if not isinstance(raw_bases, dict) or not raw_bases:
        # Zero bases cannot mean "every base is fine" (honest_failure_modes #3).
        return None, [f"{p}: 'platform.distro_bases' must be a non-empty mapping"]

    bases: Dict[str, DistroBase] = {}
    for name, raw in raw_bases.items():
        if not isinstance(raw, dict):
            errors.append(f"distro_bases[{name!r}]: must be a mapping")
            continue
        tier = raw.get("tier")
        if tier not in TIERS:
            errors.append(f"distro_bases[{name!r}]: tier {tier!r} not in {list(TIERS)}")
            continue
        bases[str(name)] = DistroBase(name=str(name), tier=tier,
                                      python=raw.get("python"),
                                      note=str(raw.get("note", "")).strip())
    if not any(b.tier == TIER_TARGET for b in bases.values()):
        errors.append("no distro base is tier 'target' — the fleet has nothing "
                      "to converge on, which cannot be intended")

    pins: Dict[str, Pin] = {}
    for name, raw in (data.get("pins") or {}).items():
        if not isinstance(raw, dict):
            errors.append(f"pins[{name!r}]: must be a mapping")
            continue
        missing = [k for k in ("mechanism", "current", "why") if not raw.get(k)]
        if missing:
            # A pin without a WHY is how a hold outlives its reason.
            errors.append(f"pins[{name!r}]: missing {missing}")
            continue
        rechecks: List[Recheck] = []
        for r in (raw.get("recheck") or []):
            if not isinstance(r, dict) or r.get("kind") not in RECHECK_KINDS:
                errors.append(f"pins[{name!r}]: recheck kind "
                              f"{(r or {}).get('kind')!r} not in {list(RECHECK_KINDS)}")
                continue
            rechecks.append(Recheck(kind=r["kind"],
                                    means=str(r.get("means", "")).strip(), raw=r))
        if not rechecks:
            # Silence here would imply the pin is watched when it is not.
            errors.append(f"pins[{name!r}]: no recheck predicate — declare "
                          f"kind 'manual' explicitly rather than leaving it out")
            continue
        pins[str(name)] = Pin(name=str(name), mechanism=str(raw["mechanism"]),
                              current=str(raw["current"]),
                              why=str(raw.get("why", "")).strip(),
                              verified_at=str(raw.get("verified_at", "")),
                              blast_radius=str(raw.get("blast_radius", "")).strip(),
                              recheck=rechecks)

    if errors:
        return None, errors
    return Catalog(bases=bases, pins=pins,
                   support_floor_python=plat.get("support_floor_python")), []


# ---------------------------------------------------------------------------
# declarations (instance values, never committed)
# ---------------------------------------------------------------------------

@dataclass
class Declaration:
    box: str
    base: str                     # the base this box is deliberately on
    reason: str
    reviewed: Optional[str] = None   # YYYY-MM-DD

    def stale(self, now: Optional[float] = None,
              ttl_s: int = REVIEW_TTL_S) -> bool:
        """True when nobody has re-affirmed this decision inside the TTL.

        An unparseable or absent ``reviewed`` counts as STALE, not as fresh —
        a missing review date is not evidence of a recent review.
        """
        if not self.reviewed or not _ISO_RE.match(self.reviewed):
            return True
        try:
            t = time.mktime(time.strptime(self.reviewed, "%Y-%m-%d"))
        except ValueError:
            return True
        return (now if now is not None else time.time()) - t > ttl_s


def declared_path(home: Optional[str] = None) -> Path:
    env = os.environ.get(DECLARED_ENV)
    if env:
        return Path(env)
    if home:
        return Path(home) / ".config" / "meshforge" / DECLARED_BASENAME
    from utils.paths import get_real_user_home
    return get_real_user_home() / ".config" / "meshforge" / DECLARED_BASENAME


def load_declarations(path: Optional[str] = None
                      ) -> Tuple[Dict[str, Declaration], str]:
    """(declarations, status). status is one of declared/undeclared/unreadable/
    invalid — an unreadable file must NEVER read as "no deviations declared",
    which would turn every deliberate box into drift.
    """
    p = Path(path) if path else declared_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "undeclared"
    except OSError:
        return {}, "unreadable"
    except ValueError:
        return {}, "invalid"
    if not isinstance(data, dict) or not isinstance(data.get("boxes"), dict):
        return {}, "invalid"
    out: Dict[str, Declaration] = {}
    for box, raw in data["boxes"].items():
        if not isinstance(raw, dict) or not raw.get("base") or not raw.get("reason"):
            # A declaration without a reason cannot justify anything.
            continue
        out[str(box)] = Declaration(box=str(box), base=str(raw["base"]),
                                    reason=str(raw["reason"]),
                                    reviewed=raw.get("reviewed"))
    return out, "declared"


# ---------------------------------------------------------------------------
# the pure judgement
# ---------------------------------------------------------------------------

@dataclass
class BoxVerdict:
    box: str
    verdict: str
    actual_base: Optional[str]
    actual_python: Optional[str] = None
    detail: str = ""
    stale_declaration: bool = False


def canonical_box(name: str) -> str:
    """A box name reduced to its comparable form: first DNS label, lowercased.

    Deliberately does NOT strip a fleet prefix. From a name alone we cannot
    know whether ``appname-boxa`` is prefix+alias or a box genuinely called
    that, so the prefix is handled by MATCHING (``same_box``) rather than by
    rewriting — rewriting would have to guess, and a wrong guess here silently
    attaches one box's declaration to another.
    """
    return name.split(".")[0].strip().lower()


def same_box(a: str, b: str) -> bool:
    """Do two names denote the same box across the self-name/fleet-name split?

    A box NAMES itself one way and the fleet ADDRESSES it another: ``uname``
    says ``appname-boxa`` while ``fleet_hosts``, the registry and therefore
    every ``declare`` call use the alias ``moc3``; one box's own uname differs
    from its registry key only by CASE. Until 2026-09-13 this pane compared the
    two namespaces with ``==``, so remote rows were judged under the alias and
    the local row under the kernel hostname, and a box deliberately declared on
    an older base read INERT in one pane and DRIFT in the other — the "surface
    that nags about a settled decision" this machinery exists to prevent.

    The ``-`` boundary is required: a bare ``endswith`` would match ``moc``
    against any name merely ENDING in those letters. Same rule, for the same
    reason, as ``fleet_power.check_not_self``.
    """
    x, y = canonical_box(a), canonical_box(b)
    if not x or not y:
        return False
    return x == y or x.endswith("-" + y) or y.endswith("-" + x)


def match_declaration(box: str, declarations: Dict[str, "Declaration"]
                      ) -> Tuple[Optional[str], Optional["Declaration"], List[str]]:
    """``(key, declaration, ambiguous_keys)`` for ``box``, across that split.

    An exact (case-folded) key wins outright; otherwise a single prefix-aware
    match is used. Two keys that could BOTH be this box are returned as
    ``ambiguous`` and never silently resolved — that is a finding about the
    declarations file, not a coin toss, and picking one would make a real
    ambiguity look like a settled decision.
    """
    b = canonical_box(box)
    if not b:
        return None, None, []
    exact = [k for k in declarations if canonical_box(k) == b]
    if len(exact) > 1:
        return None, None, sorted(exact)
    if len(exact) == 1:
        return exact[0], declarations[exact[0]], []
    loose = [k for k in declarations if same_box(box, k)]
    if len(loose) > 1:
        return None, None, sorted(loose)
    if len(loose) == 1:
        return loose[0], declarations[loose[0]], []
    return None, None, []


def judge_box(box: str, actual_base: Optional[str], catalog: Catalog,
              declarations: Dict[str, Declaration], *,
              actual_python: Optional[str] = None,
              decl_status: str = "declared",
              unobserved_why: Optional[str] = None,
              now: Optional[float] = None) -> BoxVerdict:
    """Pure reduction of one box's observed base to a verdict.

    Order matters: unobserved and uncatalogued both land in UNKNOWN before any
    OK/DRIFT call is made, because both mean "we cannot say", and "we cannot
    say" is not a pass.
    """
    def v(verdict, detail, stale=False):
        return BoxVerdict(box=box, verdict=verdict, actual_base=actual_base,
                          actual_python=actual_python, detail=detail,
                          stale_declaration=stale)

    if not actual_base:
        # Naming the failing leg is not a nicety. An UNKNOWN that cannot say
        # WHY costs its reader a debugging session to distinguish "box is
        # down" from "our probe timed out" — and the second is a bug in the
        # instrument, not news about the box (2026-09-11: moc3 read
        # "not observed" while up and answering, because a 24s apt simulation
        # blew a 25s timeout).
        why = unobserved_why or "no reason recorded — the probe did not say"
        return v(UNKNOWN, f"not observed ({why}) — state unknown, not healthy")
    base = catalog.bases.get(actual_base)
    if base is None:
        return v(UNKNOWN, f"base {actual_base!r} is not in the catalog — "
                          f"unrecognised is not 'fine'; add it with a tier")

    if base.tier == TIER_TARGET:
        return v(OK, f"on the target base ({actual_base})")

    if decl_status in ("unreadable", "invalid"):
        # Cannot read the declarations => cannot know whether this deviation is
        # deliberate. Refusing to guess beats calling a decided box drifted.
        return v(UNKNOWN, f"deviates ({actual_base}, tier={base.tier}) and the "
                          f"declarations file is {decl_status} — cannot tell "
                          f"deliberate from drift")

    decl_key, decl, ambiguous = match_declaration(box, declarations)
    if ambiguous:
        # Refusing to guess beats attaching the wrong decision to a box.
        return v(UNKNOWN, f"{len(ambiguous)} declarations could be this box "
                          f"({', '.join(ambiguous)}) — cannot tell which is "
                          f"meant; give them distinct names")
    if decl is None:
        return v(DRIFT, f"on {actual_base} (tier={base.tier}) with no declaration"
                        + (" — this base is deprecated" if base.tier == TIER_DEPRECATED
                           else ""))
    if decl.base != actual_base:
        # A declaration that names a base the box is not on is itself the
        # finding: one of the two moved and nobody noticed.
        return v(DRIFT, f"declared {decl.base!r} but is actually on "
                        f"{actual_base!r} — the declaration and the box disagree")
    if base.tier == TIER_DEPRECATED:
        # Declaring a deprecated base does not make it fine; it makes it a
        # KNOWN retirement, which is still work outstanding.
        return v(DRIFT, f"declared ({decl.reason}) but {actual_base} is "
                        f"DEPRECATED — a declaration cannot un-deprecate a base; "
                        f"this is retirement work, not a settled decision",
                 stale=decl.stale(now))
    # Name the matched key when it is not the box's own name: the reader is
    # looking at a pane that says 'appname-boxa' and a file that says 'boxa',
    # and an unexplained match is as confusing as a missed one.
    via = "" if decl_key == box else f" [declared as {decl_key!r}]"
    return v(INERT, f"deliberate: {decl.reason}{via}", stale=decl.stale(now))


def summarize(verdicts: List[BoxVerdict]) -> Dict[str, int]:
    out = {k: 0 for k in VERDICTS}
    for v in verdicts:
        out[v.verdict] = out.get(v.verdict, 0) + 1
    return out


# ─────────────────────────────────────────────────────────────────────────
# Reboot-owed reduction (2026-09-19).
#
# Born from a live miss: a session read "kernel_reboot_pending" in mini's
# RECENT-FIRES list and told the operator a reboot was owed on a box that had
# already rebooted 13 minutes after that fire. The fired event was history;
# the box was current. Nothing rendered the standing fact, so the only place
# the answer lived was an event that had already resolved.
#
# The reduction below is pure so it can be tested without a Pi, and it is
# deliberately conservative: it returns None ("cannot tell") rather than a
# reassuring False. Unobservable is not "no reboot owed" — that is the
# honest_failure_modes #2 shape, and it is how a box sits stale looking fine.
# ─────────────────────────────────────────────────────────────────────────

# Flavour discipline: a box installs both ``-2712`` and ``-v8`` packages and
# runs exactly one; comparing across flavours is how "newer kernel
# installed" gets claimed from a package the box can never boot. The one
# comparator is ``parse_kernel_release`` below (kernel_flavour /
# kernel_version_key retired 2026-12-10 — they ignored Ubuntu "-NNNN" builds).

_KERNEL_RELEASE_RE = re.compile(r"^(\d+(?:\.\d+)+)(.*)$")
# Ubuntu/Debian build segment immediately after the dotted core: "-1057-raspi"
# → build 1057, flavor remainder "-raspi". Trailing "(?:[-+.].*)?$" ensures the
# digits form a whole segment ("-1057raspi" does NOT split).
_KERNEL_BUILD_RE = re.compile(r"^-(\d+)((?:[-+.].*)?)$")


def parse_kernel_release(release) -> Optional[Tuple[Tuple[int, ...], str]]:
    """Split a kernel release string into (comparable numeric tuple, flavor).

    THE kernel comparator — the watchdog probe and the TUI's ``reboot_owed``
    both use it (2026-12-10 review r2: the TUI's ``kernel_version_key`` stops
    at the dotted head, so ``6.8.0-1060-raspi`` == ``6.8.0-1061-raspi`` and it
    called a stale Ubuntu kernel "the newest installed" while the probe said
    "Kernel reboot pending").

    The numeric tuple is the dotted core plus any Ubuntu-style ``-NNN`` build
    segments that follow it (``6.8.0-1057-raspi`` → ``(6, 8, 0, 1057)``); the
    flavor is everything left over (``-raspi`` / ``+rpt-rpi-2712``). RPi boxes
    install MULTIPLE flavors side by side (rpi-v8 AND rpi-2712), so ordering is
    only meaningful between identical flavors — callers must never compare
    across flavors. Returns None on anything unparseable (a release that
    fails to parse is SKIPPED by the caller, never treated as newer or older).
    """
    if not isinstance(release, str):
        return None
    m = _KERNEL_RELEASE_RE.match(release.strip())
    if m is None:
        return None
    try:
        nums = [int(x) for x in m.group(1).split(".")]
    except ValueError:
        return None
    rest = m.group(2)
    while True:
        bm = _KERNEL_BUILD_RE.match(rest)
        if bm is None:
            break
        nums.append(int(bm.group(1)))
        rest = bm.group(2)
    return tuple(nums), rest


#: kernel_comparison() states — a CLOSED set; kernel_qualifier() maps each.
KERNEL_COMPARED = "compared"          # a same-flavour entry was compared
KERNEL_UNPARSEABLE = "unparseable"    # running release did not parse
KERNEL_NO_ENTRIES = "no_entries"      # nothing same-flavour to compare against
_KERNEL_BLIND_CAUSE = {
    KERNEL_UNPARSEABLE: "running kernel release unparseable",
    KERNEL_NO_ENTRIES: "no same-flavor kernel entries readable",
}


def kernel_comparison(running: Optional[str], installed: Optional[List[str]]
                      ) -> Tuple[str, Optional[str], Optional[str]]:
    """THE kernel comparison: ``(state, newest_same_flavour, newer)``.

    The watchdog probe (installed = its /lib/modules or /boot names) and the
    TUI's ``reboot_owed`` (installed = dpkg's list) both call THIS (12-10
    review r3: the probe kept its own selection loop beside this one).
    ``newer`` is set only when ``state == KERNEL_COMPARED`` and the newest
    same-flavour entry is strictly newer than ``running``. Unparseable
    entries are skipped, never newer or older.
    """
    run = parse_kernel_release(running)
    if run is None:
        return KERNEL_UNPARSEABLE, None, None
    best: Optional[Tuple[Tuple[int, ...], str]] = None
    for rel in installed or ():
        p = parse_kernel_release(rel)
        if p is None or p[1] != run[1]:
            continue  # unparseable / other flavour — never compared
        if best is None or p[0] > best[0]:
            best = (p[0], rel)
    if best is None:
        return KERNEL_NO_ENTRIES, None, None
    return KERNEL_COMPARED, best[1], (best[1] if best[0] > run[0] else None)


def kernel_compared(running: Optional[str],
                    installed: Optional[List[str]]) -> bool:
    """Could a newer-kernel comparison actually be made? Only then may a
    caller say "running kernel is the newest installed" (hfm #2)."""
    return kernel_comparison(running, installed)[0] == KERNEL_COMPARED


def newer_kernel_installed(running: Optional[str],
                           installed: Optional[List[str]]) -> Optional[str]:
    """The newest installed kernel that is strictly newer than ``running``.

    Returns the release string, or ``None`` when none is newer — OR when no
    comparison was possible; callers that render "nothing newer" must check
    ``kernel_compared()`` first (see ``reboot_owed``), because "nothing newer"
    and "could not look" must not render identically.
    """
    return kernel_comparison(running, installed)[2]


#: Packages whose install means the BOOTED kernel changed — possibly as a
#: same-release rebuild the release-string comparison cannot see (12-10
#: review r2). Headers / tools / debug symbols are never booted (r3).
_KERNEL_PKG_PREFIXES = ("linux-image-", "linux-modules-", "linux-raspi",
                        "raspi-firmware", "raspberrypi-kernel")
_KERNEL_PKG_UNBOOTED = ("-headers", "-tools", "-dbg")


def is_kernel_package(name: str) -> bool:
    return (isinstance(name, str) and name.startswith(_KERNEL_PKG_PREFIXES)
            and not any(t in name for t in _KERNEL_PKG_UNBOOTED))


def kernel_pkgs_listed(names: Optional[List[str]]) -> bool:
    return bool(names) and any(is_kernel_package(n) for n in names)


#: Compared, nothing newer, a kernel package asked: say exactly that — r4:
#: the old "same release string" was never compared against the package.
#: r5: the comparison sees ONLY same-flavour entries (a raw remainder string;
#: "6.1.0-rpi7-rpi-2712" and "6.6.20+rpt-rpi-2712" are different flavours),
#: so every compared sentence is scoped to the flavour, never "installed".
KERNEL_PKG_LISTED = "kernel package listed — no newer same-flavor kernel installed"
#: Compared, nothing newer, and the requester list NAMES no kernel package —
#: "not the kernel" rests on the LIST; the kernel clause on the comparison.
KERNEL_NOT_IT = ("not the kernel (no kernel package listed) — running kernel "
                 "is the newest of its flavor")
_NO_NEWER = "no newer same-flavor kernel installed"
#: Requester list absent/empty (r4) vs unreadable (r5): the kernel cannot be
#: ruled out from a list that names nothing, or that we could not read.
_REQUESTER_UNKNOWN = {
    "absent": f"{_NO_NEWER}; requester not listed",
    "empty": f"{_NO_NEWER}; requester not listed",
    "unreadable": f"{_NO_NEWER}; requester not read",
}


def kernel_blind_cause(kstate: str) -> str:
    """Why the kernel leg did not compare — loud for a state nobody mapped."""
    return _KERNEL_BLIND_CAUSE.get(kstate, f"unknown kernel state {kstate!r}")


def kernel_qualifier(kstate: str, names: Optional[List[str]],
                     pkgs_state: Optional[str]) -> str:
    """THE kernel half of a flag-only reboot story (no newer kernel found),
    for the probe headline AND ``reboot_owed`` (12-10 reviews r1–r5, one
    defect kind five times: a kernel claim from evidence that never saw the
    kernel). Gated on ``kstate`` first, then on whether the requester list
    was READ; each sentence says only what those two observed. Both switches
    are CLOSED: an unmapped state says so (hfm #7)."""
    listed = pkgs_state == "listed" and bool(names)
    kpkg = listed and kernel_pkgs_listed(names)
    if kstate == KERNEL_COMPARED:
        if kpkg:
            return KERNEL_PKG_LISTED
        if listed:
            return KERNEL_NOT_IT
        return _REQUESTER_UNKNOWN.get(
            pkgs_state, f"{_NO_NEWER}; unknown .pkgs state {pkgs_state!r}")
    cause = kernel_blind_cause(kstate)
    if kpkg:
        return f"kernel package listed — kernel not observed ({cause})"
    return f"kernel not observed — {cause}"


REBOOT_REQUIRED_FLAG = "/var/run/reboot-required"
#: Packages named in a reboot REASON before "+N more".
REBOOT_PKGS_DETAIL_MAX = 8
#: Packages named in a reboot HEADLINE — mini's brief cuts a condition line at
#: ~150 chars, so the headline must carry the name, briefly (2026-12-10).
REBOOT_PKGS_HEADLINE_MAX = 3


def read_reboot_required_pkgs(flag_path: str) -> Tuple[Optional[List[str]], str]:
    """The Debian companion ``<flag>.pkgs``: which packages asked for the
    reboot. ``(names, "listed")``, ``(None, "empty")`` (present, names
    nothing), ``(None, "absent")``, ``(None, "unreadable")`` — never an empty
    list standing in for a failed read. Names are deduped + sorted; blank
    lines dropped. ONE reader for the watchdog probe and the TUI (hfm #5);
    2026-12-09 the fleet read "Kernel reboot pending" for days over dbus."""
    try:
        with open(flag_path + ".pkgs", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "unreadable"
    names = sorted({ln.strip() for ln in raw.splitlines() if ln.strip()})
    # Present but naming nothing is its own answer (hfm #3), not "listed"
    # with zero items and not "absent".
    return (names, "listed") if names else (None, "empty")


def join_reboot_pkgs(names: List[str], cap: int) -> str:
    """``a, b, c +N more`` — the one rendering of a package list."""
    shown = ", ".join(names[:cap])
    more = len(names) - cap
    return f"{shown} +{more} more" if more > 0 else shown


def describe_reboot_pkgs(names: Optional[List[str]], state: Optional[str],
                         flag_path: str = REBOOT_REQUIRED_FLAG) -> str:
    """The parenthetical after "<flag> flag present": who asked, or why we
    cannot say. Shared by the probe and ``reboot_owed``."""
    if state == "listed" and names:
        return f"requested by: {join_reboot_pkgs(names, REBOOT_PKGS_DETAIL_MAX)}"
    if state == "unreadable":
        return f"{flag_path}.pkgs unreadable"
    if state == "empty":
        return f"{flag_path}.pkgs present but empty"
    if state == "absent":
        return "packages not listed"
    return f"unknown .pkgs state {state!r}"  # closed switch (r5, hfm #7)


def reboot_owed(*, reboot_required_flag: Optional[bool],
                running_kernel: Optional[str],
                installed_kernels: Optional[List[str]],
                reboot_required_pkgs: Optional[Tuple[Optional[List[str]], str]] = None,
                ) -> Tuple[Optional[bool], str]:
    """Is a reboot owed on this box? -> (verdict, human reason).

    ``True``/``False`` are claims; ``None`` means UNKNOWN and must never be
    rendered as "no reboot needed".

    Two independent witnesses, and the DISTRO's own flag outranks our
    derivation — it is the authority we did not write (calibrated_claims:
    rank evidence by authorial distance). It also catches the cases a kernel
    comparison cannot see at all, such as a libc or systemd upgrade.

    ``reboot_required_pkgs`` is ``read_reboot_required_pkgs()``'s result; when
    given, a flag-set reason names the packages (or why it cannot).
    """
    kstate, _newest, newer = kernel_comparison(running_kernel, installed_kernels)

    flag = REBOOT_REQUIRED_FLAG  # read at call time: one constant (r1, hfm #5)

    if reboot_required_flag is True:
        if reboot_required_pkgs is not None:
            names, state = reboot_required_pkgs
            asked = describe_reboot_pkgs(names, state, flag)
            if newer:
                return True, (f"{flag} is present ({asked}); {newer} installed, "
                              f"running {running_kernel}")
            # The kernel half is THE shared qualifier (r3) — gated on whether
            # a comparison happened, the same words the probe headline uses.
            return True, (f"{flag} is present ({asked}); "
                          f"{kernel_qualifier(kstate, names, state)}")
        if newer:
            return True, f"{flag} is present; {newer} installed, running {running_kernel}"
        return True, f"{flag} is present (set by a package, not necessarily the kernel)"

    if reboot_required_flag is None:
        if newer:
            return True, (f"reboot-required flag unreadable, but a newer kernel is "
                          f"installed: {newer} (running {running_kernel})")
        if running_kernel is None or installed_kernels is None:
            return None, "could not read the reboot flag, the running kernel, or the installed set"
        if kstate != KERNEL_COMPARED:
            return None, (f"could not read {flag}, and the kernel was not "
                          f"compared ({kernel_blind_cause(kstate)})")
        return None, f"could not read {flag}; no newer same-flavor kernel is installed, but that is only half the question"

    # flag says no
    if newer:
        return True, (f"a newer kernel is installed ({newer}) than the one running "
                      f"({running_kernel}), even though the reboot flag is absent")
    if running_kernel is None or installed_kernels is None:
        return None, "reboot flag absent, but the running/installed kernel set could not be read"
    if not kernel_compared(running_kernel, installed_kernels):
        # r2: an unparseable running release, or no same-flavour entry, is
        # "could not compare" — never "the newest installed" (hfm #2).
        return None, (f"reboot flag absent, but running {running_kernel} could "
                      f"not be compared with any installed kernel of its flavour")
    return False, f"running {running_kernel}, which is the newest installed for its flavour"


# ─────────────────────────────────────────────────────────────────────────
# Hold reconciliation (2026-09-19) — the ACTUAL side of the pin ledger.
#
# The pin ledger records what we hold and WHY. It never asked whether the
# box in front of you actually holds it. That asymmetry is a silent failure
# in the strict sense: the meshtasticd apt_hold is the only guard against a
# published build regressing the USB boxes (firmware#10468), several boxes
# carry a third-party repo at priority 500, and a hold that quietly went
# missing would still render as an authoritative pin.
#
# Absent-by-design must read INERT, never "missing" — a box with no
# meshtasticd installed (the MeshAnchor replica) is COMPLIANT, and nagging
# about it teaches the reader to skip the screen. Unreadable reads UNKNOWN,
# never "held".
# ─────────────────────────────────────────────────────────────────────────

HOLD_HELD = "held"                  # declared and actually held
HOLD_NOT_HELD = "not_held"          # declared, package installed, NOT held -> loud
HOLD_INERT = "not_installed"        # declared, package absent by design
HOLD_UNKNOWN = "unknown"            # could not observe
HOLD_UNDECLARED = "undeclared"      # held here, but no pin explains why
HOLD_STATES = (HOLD_HELD, HOLD_NOT_HELD, HOLD_INERT, HOLD_UNKNOWN,
               HOLD_UNDECLARED)


def reconcile_holds(pins: Optional[Dict[str, "Pin"]],
                    actual_holds: Optional[List[str]],
                    installed: Optional[List[str]]
                    ) -> List[Tuple[str, str, str]]:
    """Reconcile DECLARED apt_hold pins against what the box actually holds.

    Returns ``[(package, state, detail), ...]`` sorted by package, covering
    both directions: a declared hold that is not in force, and a hold in
    force that nothing declares.

    ``actual_holds`` or ``installed`` being None means "could not look" and
    yields UNKNOWN rows — never a reassuring 'held'.
    """
    out: List[Tuple[str, str, str]] = []
    declared_holds = {
        name: p for name, p in (pins or {}).items()
        if getattr(p, "mechanism", "") == "apt_hold"
    }

    for name in sorted(declared_holds):
        if actual_holds is None:
            out.append((name, HOLD_UNKNOWN,
                        "could not read apt-mark; a hold cannot be confirmed"))
            continue
        if name in actual_holds:
            out.append((name, HOLD_HELD, "declared and in force"))
            continue
        if installed is None:
            out.append((name, HOLD_UNKNOWN,
                        "not held, and whether it is installed could not be read"))
            continue
        if name not in installed:
            out.append((name, HOLD_INERT,
                        "not installed on this box — nothing to hold, "
                        "so this is compliant, not missing"))
            continue
        out.append((name, HOLD_NOT_HELD,
                    "DECLARED as held, INSTALLED here, and NOT held — the next "
                    "upgrade can move it"))

    if actual_holds:
        for name in sorted(actual_holds):
            if name in declared_holds:
                continue
            out.append((name, HOLD_UNDECLARED,
                        "held on this box with no pin recording why — a hold "
                        "nobody can justify is one somebody will remove"))
    return out


def holds_worst_state(rows: List[Tuple[str, str, str]]) -> Optional[str]:
    """The most serious state in a reconciliation, or None if rows is empty.

    Ordering is by how much it should interrupt the reader, NOT alphabetical.
    """
    for state in (HOLD_NOT_HELD, HOLD_UNKNOWN, HOLD_UNDECLARED, HOLD_INERT,
                  HOLD_HELD):
        for _, st, _ in rows:
            if st == state:
                return state
    return None
