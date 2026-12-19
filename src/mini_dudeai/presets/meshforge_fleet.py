"""Fleet preset — reproduces today's ~/mini_dudeai.py wiring exactly.

What this preset configures:
  - WatchdogJsonSource → /var/lib/meshforge/watchdog.json → kind="signal_class"
  - FederationStatusSource → http://localhost:5000/api/status → 2 kinds:
      kind="federation_peer_unhealthy" (per peer in_backoff or unreachable)
      kind="source_error" (when the URL is unreachable — local map down)
    NOTE the URL is the box's OWN map, so this is a PER-VANTAGE reading: since
    2026-07-19 every MAP-RUNNING box wires it, not just the federator (see
    enable_federation below).
  - DigestStaleSource → ~/situation_digest.md → kind="digest_stale" if > 30m old
  - BootHealthSource → ~/mini_dudeai_clean_exit (+ state/assessment/power log)
      → kind="unexpected_reboot" on an unclean boot; planned reboots stay
      silent because the engine stamps the clean-exit marker on graceful stop
  - NtfyAction (fleet topic from env), FileAnnotateAction (digest annotations),
    ProposeEscalationAction, NoopAction.

The fleet ntfy topic is NOT hard-coded in source (MF014). Operator must set
MINI_DUDEAI_NTFY_TOPIC (or pass ntfy_topic= when calling build_engine).
"""
from __future__ import annotations

import os
import time
from typing import Iterable

from ..actions import (
    FileAnnotateAction, NoopAction, NtfyAction, ProposeEscalationAction,
)
from ..engine import RuleEngine
from ..sources import (
    BootHealthSource, FileMtimeSource, HttpJsonSource, JsonFileSource,
)
# Imported from its module rather than re-exported through ``..sources``:
# sources/__init__.py is BYTE-LOCKED with MeshAnchor (scripts/parity_check.py,
# byte-identical tier), and the WAN ladder is a MeshForge-only organ. Adding an
# export there would either break that lock or drag the whole organ into the
# sister repo. The source file itself is generic and ports cleanly if MeshAnchor
# ever grows a ladder.
from ..sources.wan_path import WanPathSource
from ..sources.base import Condition, Source

DEFAULT_FEDERATOR_URL = "http://localhost:5000/api/status"
DEFAULT_WATCHDOG_PATH = "/var/lib/meshforge/watchdog.json"
DEFAULT_DIGEST_STALE_THRESHOLD_S = 1800


def _state_root() -> str:
    """Where the cron-side organs (ladder, trace) leave artifacts for mini.

    Resolved through the WRITER's own ``state_dir()`` rather than recomputed
    here, so reader and writer cannot drift apart — the 2026-08-11 defect this
    module already carries a comment about, where the twin's readers pointed at
    paths its preset never wrote (honest_failure_modes #5: two consumers of one
    artifact share ONE constant). Falls back to the documented default only if
    that import is unavailable, and never raises into engine construction.
    """
    try:
        from utils.wan_path import state_dir
        return str(state_dir())
    except Exception:  # noqa: BLE001 - a missing organ must not break the engine
        base = os.environ.get("XDG_STATE_HOME")
        if base:
            return os.path.join(base, "meshforge")
        from .._util import resolve_home
        return os.path.join(resolve_home(), ".local", "state", "meshforge")


#: Signal classes whose rules split by LOUDNESS band (extra["verdict_band"]).
#: Kept narrow on purpose: every other class matches on class + subject alone,
#: and a band key on a condition no rule bands would be dead weight.
_BANDED_CLASSES = frozenset({"cron_verdict_stale"})
_BAND_FAIL = "fail"


def _watchdog_extractor(data):
    """Project watchdog.json signals[] to Condition-ready dicts.

    The on-disk shape (utils.watchdog_probes.signal_to_dict) serializes the
    Signal dataclass field `cls` to the JSON key **"class"** — NOT "cls". Read
    "class" (with a "cls" fallback for any legacy file). The condition kind
    becomes 'signal_class' so seed rules' match.kind: signal_class work directly;
    the class filter lives in cond.extras["class"] and is matched by rule.match.class.
    """
    out = []
    for sig in data.get("signals") or []:
        cls = sig.get("class") or sig.get("cls") or "unknown"
        item = {
            "subject": sig.get("subject", "unknown"),
            "detail": sig.get("detail", ""),
            "class": cls,
            "severity": sig.get("severity", "info"),
            "issue_ref": sig.get("issue_ref"),
        }
        extra = sig.get("extra") or {}
        if isinstance(extra, dict) and extra.get("unobserved_hold"):
            # A HELD signal (the tracker could not observe its class this
            # tick, so it re-emits the last-known one). Operator, 2026-10-06:
            # keep paging it — silence would be the false recovery the hold
            # exists to prevent — but the page must SAY the detail is
            # last-known. 13:24 that day mini paged "1 failing:
            # router_scout(FAIL(1))" 17 min after the cron had passed, and
            # nothing in the message distinguished it from a live reading.
            item["unobserved_hold"] = True
            since = extra.get("unobserved_since")
            stamp = None
            if isinstance(since, (int, float)) and not isinstance(since, bool):
                try:
                    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(since))
                except (ValueError, OverflowError, OSError):
                    # An absurd stamp must not crash the extractor — that
                    # blinds mini's ENTIRE watchdog source for the box
                    # (non-author review 2026-10-07).
                    stamp = None
            if stamp is not None:
                item["detail"] = (f"HELD since {stamp} (currently "
                                  f"unobservable): {item['detail']}")
            else:
                # Watchdog older than the stamp (half-rolled fleet).
                item["detail"] = ("HELD (currently unobservable; hold start "
                                  f"unknown): {item['detail']}")
        if cls in _BANDED_CLASSES:
            # The loudness band the split rules match on (2026-09-14). Projected
            # EXPLICITLY, not by splatting `extra` — extras are the rules' open
            # matching vocabulary, and dumping a probe's whole payload in there
            # would let any future extra key silently start filtering rules.
            #
            # ⚠️ Absent band => the LOUD one. The watchdog that writes this file
            # and the rules that read it are a producer/consumer pair, and they
            # roll per box: between the rule landing and the watchdog landing,
            # an equality filter on a key nobody writes matches NO rule and the
            # class goes silent. Defaulting loud makes a half-rolled box page
            # exactly as it does today (honest_failure_modes #4).
            item["verdict_band"] = (
                (sig.get("extra") or {}).get("verdict_band")
                or _BAND_FAIL)
        out.append(item)
    return out


#: Coverage dispositions that mean the class was NOT observed this tick.
#: `clean` and `inert` are positive observations; `active` means it fired.
#: Scoring `inert` would be wrong — a legitimately-absent organ is not a blind
#: one, and conflating them is how a coverage score would start lying.
_BLIND_DISPOSITIONS = frozenset({"indeterminate", "unknown"})


def _coverage_blind_extractor(data):
    """Project watchdog.json `coverage` → one Condition per BLIND detector.

    The companion to `_watchdog_extractor`, over the same file: that one asks
    *what is wrong*, this one asks *what could we not see*. They are disjoint
    questions and the second had no consumer at all — the watchdog has been
    emitting a complete per-class disposition map every tick and nothing has
    ever read it for blindness.

    Why this matters (2026-07-26, taxonomy T1): a probe that cannot observe
    returns nothing, and nothing is exactly what a healthy probe returns. Its
    silence is therefore indistinguishable from health at every consumer. The
    Pri-2 hold covers a blind probe that WAS signalling; this covers the
    disjoint case — blind and QUIET — e.g. `kernel_reboot_pending`, which has
    never fired and currently cannot read the modules dir.

    Since 2026-08-13 this also surfaces PARTIAL blindness: a `clean` entry
    whose structured coverage field says `judged < enrolled` seeds the same
    `detector_blind` kind, because a probe that could see only half its
    subjects is half a detector, however honest its label. The disposition
    stays `clean` (the judged subset's true negative is kept); the CONDITION
    is what changes, so mini can tell a half-blind box from a fully-observed
    healthy one.

    A missing/!dict `coverage` block yields NOTHING rather than a fabricated
    all-blind sweep: a legacy or torn writer is itself unobservable, and
    inventing 57 blind conditions from it would be the same defect one layer up
    (honest_failure_modes #1 — a degraded input must not become a confident
    claim). The block's own absence is already the watchdog's own problem to
    report.
    """
    coverage = (data or {}).get("coverage")
    if not isinstance(coverage, dict):
        return []
    out = []
    for cls, entry in sorted(coverage.items()):
        if not isinstance(entry, dict):
            continue
        disp = entry.get("disp")
        reason = entry.get("reason") or "no reason reported"
        if disp in _BLIND_DISPOSITIONS:
            out.append({
                "subject": cls,
                "detail": f"detector cannot observe ({disp}): {reason}",
                "class": cls,
                "disp": disp,
            })
            continue
        # PARTIAL blindness (2026-08-13 Pri-1): a probe that judged only n of
        # its m enrolled subjects notes `clean` about the judged subset and
        # records the shortfall in the structured coverage field. Before this
        # leg the shortfall survived only as prose inside the reason string,
        # so a box permanently 50% blind escalated identically to a fully
        # observed healthy one. Keyed on the counts, not a ratio threshold —
        # ANY shortfall is a condition; persistence/paging damping belongs to
        # the detector_blind_any rule (annotate-only, 24h grace), not here.
        # `clean` only: an inert organ is absent by design, and full blindness
        # took the branch above.
        cov = entry.get("coverage")
        if (disp == "clean" and isinstance(cov, dict)
                and isinstance(cov.get("judged"), int)
                and isinstance(cov.get("enrolled"), int)
                # bool is an int subclass; True/False here is a writer bug and
                # must not fabricate a "judged False of True" condition.
                and not isinstance(cov["judged"], bool)
                and not isinstance(cov["enrolled"], bool)
                and 0 <= cov["judged"] < cov["enrolled"]):
            out.append({
                "subject": cls,
                # Short prefix: renderers cap the detail at 100-120 chars and
                # the reason carries the WHICH (2026-10-12).
                "detail": (f"partially blind, judged {cov['judged']} of "
                           f"{cov['enrolled']}: {reason}"),
                "class": cls,
                "disp": disp,
            })
    return out


def _coverage_finding_extractor(data):
    """Project watchdog.json `coverage` → one Condition per FINDING.

    The third projection of the same file (2026-12-19, operator decision (d)):
    an OBSERVE-ONLY class (``OBSERVE_ONLY_CLASSES`` — never a Signal) that SAW
    its fault notes ``finding``. It is neither "what is wrong" (no Signal, so
    no page) nor "what could we not see" (it saw): filed under
    ``detector_blind`` it read as furniture — moc2+moc3 sat 7 days frozen under
    an authenticated NTP-gate TIMEOUT rendered as a blind detector. Its own
    kind lets the seed rule annotate it without ever paging (paging waits for
    decision (b): an unforgeable nodedb source + a soak).

    Same torn-input contract as the blind extractor: a missing/!dict block or
    a non-dict entry yields NOTHING, never an invented finding.
    """
    coverage = (data or {}).get("coverage")
    if not isinstance(coverage, dict):
        return []
    out = []
    for cls, entry in sorted(coverage.items()):
        if not isinstance(entry, dict) or entry.get("disp") != "finding":
            continue
        reason = entry.get("reason") or "no reason reported"
        out.append({
            "subject": cls,
            "detail": f"observe-only finding (not paged): {reason}",
            "class": cls,
            "disp": "finding",
        })
    return out


class FederationPeerSource(Source):
    """One Condition per UN-healthy peer pulled from /api/status.federation.peer_status.

    Only emits for peers that are in_backoff OR have last_error and !reachable.
    Healthy peers emit nothing. Federator unreachable → source_error Condition.
    """

    def __init__(self, url: str, timeout: float = 6.0,
                 name: str = "federation") -> None:
        self.url = url
        self.timeout = timeout
        self.name = name

    def collect(self) -> Iterable[Condition]:
        from .._util import fetch_json
        data, err = fetch_json(self.url, timeout=self.timeout)
        if err:
            yield Condition(
                kind="source_error",
                subject="federator",
                detail=f"/api/status unreachable: {err}",
                source=self.name,
            )
            return
        if not isinstance(data, dict):
            return
        peers = (data.get("federation") or {}).get("peer_status") or []
        # The operator's DECLARED posture, read from THIS box's own copy
        # (fleet_posture_sync.sh mirrors the manager's document to every box
        # that stays up). A peer declared dormant/detached is an EXPECTED
        # absence: on 2026-09-10 a five-box UPS shutdown put this very
        # condition on the board for moc1 and moc2 while both were off exactly
        # as intended. Read once per tick, never fatal — an absent, unreadable
        # or invalid declaration silences nothing, which is today's behaviour.
        try:
            from utils import fleet_posture as _fp
            posture = _fp.read_posture()
        except Exception as exc:            # a broken reader must not blind the source
            posture, _fp = None, None
            yield Condition(
                kind="source_error",
                subject="federator",
                detail=f"posture reader unusable ({type(exc).__name__}: {exc}) "
                       f"— every peer judged as active",
                source=self.name,
            )
        for p in peers:
            name = p.get("peer_name") or p.get("hostname") or p.get("name") or "?"
            if p.get("in_backoff") or (p.get("last_error") and not p.get("reachable", True)):
                declared = (_fp.silenced_peer(str(name), posture)
                            if posture is not None else None)
                if declared is not None:
                    # Witnessed as its own condition kind, never dropped: a
                    # source that quietly stops yielding is indistinguishable
                    # from a healthy fleet (hfm #9). `posture_expected_absence`
                    # is informational and pages nothing.
                    #
                    # Footprint check (feedback_my_footprint_is_the_constraint):
                    # this is NOT a new signal class or detector. No rule is
                    # seeded for this kind and none should be —
                    # it exists so the suppression above is VISIBLE rather than
                    # silent. The change it belongs to REMOVES pages by
                    # narrowing a detector that false-fires, which the freeze
                    # exempts by name.
                    yield Condition(
                        kind="posture_expected_absence",
                        subject=str(name),
                        detail=(f"peer unhealthy but DECLARED "
                                f"{declared.declared_state}"
                                + (f" until {_fp.fmt_ts(declared.until)}"
                                   if declared.until else "")
                                + " — expected, not judged"),
                        source=self.name,
                    )
                    continue
                yield Condition(
                    kind="federation_peer_unhealthy",
                    subject=str(name),
                    detail=(f"in_backoff={p.get('in_backoff')} "
                            f"mult={p.get('backoff_multiplier')} "
                            f"last_err={p.get('last_error')!r}"),
                    source=self.name,
                    extras={
                        "backoff_multiplier": p.get("backoff_multiplier"),
                        "consecutive_failures": p.get("consecutive_failures"),
                    },
                )


def build_engine(
    home: str | None = None,
    rules_path: str | None = None,
    state_path: str | None = None,
    history_path: str | None = None,
    brief_path: str | None = None,
    digest_path: str | None = None,
    annotate_path: str | None = None,
    watchdog_path: str | None = None,
    federator_url: str | None = None,
    ntfy_topic: str | None = None,
    digest_stale_threshold_s: int = DEFAULT_DIGEST_STALE_THRESHOLD_S,
    enable_federation: bool | None = None,
    enable_digest: bool | None = None,
    enable_boot_health: bool | None = None,
    enable_wan_path: bool | None = None,
    enable_watchdog: bool | None = None,
) -> RuleEngine:
    """Wire up the engine the way the fleet's primary node runs it today.

    All paths/URLs/topics are overridable for testing. Operator-runtime defaults
    pull from env / standard locations.

    enable_federation / enable_digest: which optional sources to wire. Both
    default ON (env MINI_DUDEAI_ENABLE_FEDERATION / _ENABLE_DIGEST = "0" to
    disable, or pass explicitly).

    enable_federation is gated on ONE fact: does THIS box run a local :5000 map?
    The source polls the box's OWN /api/status, so on any map-running box it is
    a free PER-VANTAGE reading of federation health — box A seeing peer C
    unhealthy while box B sees it fine is path evidence no single-vantage
    watcher can produce (structural-dark row 6, 2026-07-19; before that only
    the federator wired it). A box with NO local map MUST keep it "0": the
    source would emit a source_error every tick and pin src_errors, which is
    the declared-absent-vs-error confusion honest_failure_modes exists to stop.

    enable_digest is federator-only BY DESIGN and stays "0" everywhere else:
    situation_digest.md is a federator artifact, so watching its staleness on a
    box that never writes one is meaningless, not merely noisy.

    enable_watchdog: the box's own /var/lib/meshforge/watchdog.json feed.
    Defaults ON — it is every MeshForge box's local-health feed, and on those
    boxes turning it off would blind the source_error_watchdog dead-watchdog
    rule. Set "0" (env MINI_DUDEAI_ENABLE_WATCHDOG) ONLY on a box that runs no
    MeshForge watchdog at all (e.g. the MeshAnchor-only box): there the file is
    DECLARED absent, not a failure — leaving the source wired would page
    source_error_watchdog forever and pin src_errors=1 in every rollup
    (honest_failure_modes: declared-absent ≠ unobservable ≠ error).

    enable_wan_path: the path out — the ladder's verdict carrying the trace's
    localization (WanPathSource). Defaults ON everywhere (env
    MINI_DUDEAI_ENABLE_WAN_PATH = "0" to disable) and is INERT by construction:
    with no ladder state file it emits nothing, so a box that runs no ladder
    pays one stat() per tick and says nothing.

    enable_boot_health: unexpected-reboot detection (BootHealthSource). Defaults
    ON for every box — gateways included; a hard reset is fleet-relevant
    everywhere (env MINI_DUDEAI_ENABLE_BOOT_HEALTH = "0" to disable). When on,
    the SAME clean_exit_path is passed to BOTH the source (reader) and the
    engine (writer-on-graceful-stop) — that pairing is the whole mechanism.
    """
    if enable_federation is None:
        enable_federation = os.environ.get("MINI_DUDEAI_ENABLE_FEDERATION", "1") != "0"
    if enable_digest is None:
        enable_digest = os.environ.get("MINI_DUDEAI_ENABLE_DIGEST", "1") != "0"
    if enable_boot_health is None:
        enable_boot_health = os.environ.get("MINI_DUDEAI_ENABLE_BOOT_HEALTH", "1") != "0"
    if enable_wan_path is None:
        enable_wan_path = os.environ.get("MINI_DUDEAI_ENABLE_WAN_PATH", "1") != "0"
    if enable_watchdog is None:
        from .._util import watchdog_feed_enabled
        enable_watchdog = watchdog_feed_enabled(os.environ)
    from .._util import app_artifact_paths, resolve_home
    home = home or resolve_home()
    # brief/state/history come from the _util adapter — the same function the
    # readers (warmstart, rollup) resolve, so writer and reader cannot drift
    # apart again (2026-08-11: the MA twin's readers were aimed at paths its
    # preset never wrote; honest_failure_modes #4).
    _default_brief, _default_state, _default_history = app_artifact_paths(home)
    rules_path = rules_path or os.path.join(home, "mini_dudeai_rules.json")
    state_path = state_path or _default_state
    history_path = history_path or _default_history
    # Every fleet box writes its own brief each tick (continuity: SSH to any box
    # and mini's current posture is there, fresh). Stays in $HOME — NOT the
    # fleet_sync-mirrored memory dir — so it's per-box, not clobbered by --delete.
    brief_path = brief_path or _default_brief
    digest_path = digest_path or os.path.join(home, "situation_digest.md")
    annotate_path = annotate_path or os.path.join(home, "mini_dudeai_digest_annotations.md")
    watchdog_path = watchdog_path or DEFAULT_WATCHDOG_PATH
    federator_url = federator_url or os.environ.get(
        "MINI_DUDEAI_FEDERATOR_URL", DEFAULT_FEDERATOR_URL,
    )
    ntfy_topic = ntfy_topic or os.environ.get("MINI_DUDEAI_NTFY_TOPIC")
    if not ntfy_topic:
        raise ValueError(
            "fleet preset requires MINI_DUDEAI_NTFY_TOPIC env var or ntfy_topic= arg. "
            "Operator-specific topics live in ~/.config/meshforge/mini_dudeai.env, "
            "loaded by the systemd unit via EnvironmentFile= (MF014 keeps them out of repo)."
        )

    # The watchdog source is every MeshForge box's local-health feed — wired by
    # default; "0" only on a box that runs no MF watchdog (declared absent).
    sources: list[Source] = []
    if enable_watchdog:
        sources.append(JsonFileSource(
            path=watchdog_path,
            kind="signal_class",
            extractor=_watchdog_extractor,
            name="watchdog",
        ))
        # Second projection of the SAME file — no new source class, no new
        # daemon, no new probe, no new signal class. The coverage block has
        # been written every tick since fleet-truth Phase 0 and never read for
        # blindness; this is the reader, not new machinery.
        sources.append(JsonFileSource(
            path=watchdog_path,
            kind="detector_blind",
            extractor=_coverage_blind_extractor,
            name="watchdog_coverage",
        ))
        # Third projection: an observe-only class that SAW its fault
        # (decision (d), 12-19) — never blind, never a page.
        sources.append(JsonFileSource(
            path=watchdog_path,
            kind="detector_finding",
            extractor=_coverage_finding_extractor,
            name="watchdog_findings",
        ))
    # Federation reads the box's OWN :5000 — wired on every MAP-RUNNING box for
    # a per-vantage view (row 6, 2026-07-19), "0" only where no local map exists.
    # Digest stays federator-only by design (see the docstring above).
    if enable_federation:
        sources.append(FederationPeerSource(url=federator_url))
    # The path out. Wired unconditionally and INERT by construction: the source
    # emits nothing at all when this box has no ladder state file, so a box that
    # runs no ladder costs one stat() per tick and says nothing. Added because
    # the ladder is a SELF-VERDICTING cron — it writes its own cron_verdict line
    # rather than carrying a `cron_verdict.sh <name>` token in the crontab — so
    # probe_cron_verdict_stale judged it an orphan and skipped it, and mini said
    # nothing through seven hours of FAIL (2026-09-06).
    if enable_wan_path:
        _root = _state_root()
        sources.append(WanPathSource(
            ladder_path=os.path.join(_root, "wan_path.json"),
            trace_path=os.path.join(_root, "wan_trace.json"),
        ))
    if enable_digest:
        sources.append(FileMtimeSource(
            path=digest_path,
            max_age_s=float(digest_stale_threshold_s),
            kind="digest_stale",
            subject="situation_digest.md",
            name="digest",
        ))
    # Unexpected-reboot detection. Per-box files in $HOME (like the brief —
    # NOT the fleet_sync-mirrored memory dir). clean_exit_path is computed
    # once here and fed to BOTH BootHealthSource and RuleEngine below: the
    # engine stamps it on graceful stop, the source reads it on the next
    # fresh boot. power_history.log may be absent on a box — the source
    # treats an unreadable power log as "no evidence", not an error.
    clean_exit_path = os.path.join(home, "mini_dudeai_clean_exit")
    if enable_boot_health:
        sources.append(BootHealthSource(
            state_path=state_path,
            clean_exit_path=clean_exit_path,
            assessment_path=os.path.join(home, "mini_dudeai_boot_assessment.json"),
            power_log_path=os.path.join(home, "power_history.log"),
            name="boot_health",
        ))
    actions = {
        "ntfy": NtfyAction(topic=ntfy_topic),
        "annotate_digest": FileAnnotateAction(path=annotate_path),
        "propose_escalation": ProposeEscalationAction(),
        "none": NoopAction(),
    }
    return RuleEngine(
        sources=sources,
        actions=actions,
        rules_path=rules_path,
        state_path=state_path,
        history_path=history_path,
        candidate_path=rules_path + ".candidate",
        brief_path=brief_path,
        clean_exit_path=clean_exit_path if enable_boot_health else None,
    )
