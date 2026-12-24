"""B3 — the "dreams" / synthesis + memory-delta loop.

A low-frequency (nightly) pass that distills mini-dudeai's own state + history
into (a) a narrative "dream log" and (b) candidate *memory-deltas* a cloud
session ratifies. It is the continuity mechanism: the cloud session warms off
the brief (B1), but the dream log is where the local fragment says "here's the
pattern I noticed while you were gone, and here's what I think you should
remember."

Design invariants (per the two-missions plan, non-negotiable):
  * NO LLM in the path — "dreams" here means *deterministic* pattern extraction
    over the history window, not generative text. Stdlib only.
  * Observation-only — no subprocess, no systemctl, no writes to canonical
    memory. Mini PROPOSES memory-deltas; a cloud session RATIFIES them. This
    mirrors the rule candidate-promotion trust model exactly.
  * Decoupled from the hot loop — `build_dreams` is PURE (state + history + now
    -> narrative + deltas), invoked off-loop via `--dream` (a cron/timer), so it
    can never affect the daemon's fire behavior. Soak-safe.

Scalability: detectors are pure functions `(state, history, now_ts) -> [delta]`
registered in `_DETECTORS`. Adding a new pattern is one function + one list
entry — the same registry shape as sources/actions. Each box runs its own dream
pass over its own history, so this federates the way state/history already do.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time

from ._util import atomic_write_text, read_json, resolve_home
from .history import append_jsonl, jsonl_lock

# --- tunables (conservative defaults; override per call for tests/tuning) -----

# Cap for the append-only memory-deltas JSONL. Generous (retains many weeks of
# proposals/resolutions) but bounded — the nightly pass is the only writer, so
# growth is slow, yet an unattended box must never let it grow without limit.
DEFAULT_DELTAS_MAX_BYTES = 1_000_000  # 1 MB

DEFAULT_LOOKBACK_S = 86400.0          # 24h synthesis window
FLAP_MIN_FIRES = 4                    # >= this many fires/24h to consider flapping
FLAP_MAX_MEAN_ACTIVE_S = 120.0        # ...and mean active duration under this = flap
PERSISTENT_MIN_ACTIVE_S = 3600.0      # currently_active >= 1h = a persistent condition
# Once a delta is resolved (ratified/rejected), don't re-propose the same key for
# this long — otherwise the nightly pass resurrects already-handled findings every
# run until the 24h state window ages out the signal. After the window, if the
# condition still detects, it re-surfaces (genuinely persistent → worth another look).
DEFAULT_RESOLVE_SUPPRESS_S = 604800.0  # 7 days
# A proposal no one reviewed is withdrawn after this many LOOKS in a row that did
# not see its condition. Looks are counted, not dated: a week of blindness or a
# clock step is no evidence, and dates alone cannot tell them apart. Only one box
# has a scheduled reviewer; on the others proposals piled up for good
# (2026-12-24: 75 on 8 boxes, none still active).
WITHDRAW_QUIET_LOOKS = 7
# One look a night: passes closer together than this (an hourly cadence) are one.
WITHDRAW_LOOK_SPACING_S = 20 * 3600.0
# Withdrawing needs a mini that can SEE: a tick older than this proves nothing.
WITHDRAW_MAX_TICK_AGE_S = 900.0
# Key kinds shaped ``kind::rule_id::subject``. Any other key waits for a person.
_CONDITION_KINDS = ("chronic_flap", "new_subject", "persistent_active", "escalation")
# new_subject: a rule seen for the first time this recently makes EVERY subject
# it touches look new — the subject is minted by the rule's arrival, not by a
# topology change. Measured: `detector_blind_any` merged 2026-07-25 and minted
# FOUR "first-ever sightings" on its first fire, all four rejected with the
# same note. One day covers a rule's own bring-up without hiding a genuinely
# new peer that shows up later on a settled rule.
RULE_BIRTH_GRACE_S = 86400.0
# One name for the deltas file across every consumer (engine tick counter,
# daemon, brief, cadence_fallback, audit) — independent hardcodes WILL drift.
DELTAS_BASENAME = "mini_dudeai_memory_deltas.jsonl"


# --- small helpers ------------------------------------------------------------

def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).isoformat()


def _hms(seconds: float) -> str:
    """Compact human duration: 31s, 6m, 3h."""
    s = max(0, int(seconds))
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def _delta(kind: str, key: str, summary: str, evidence: dict,
           proposed_action: str, confidence: str, now_ts: float,
           host: str) -> dict:
    """Build one candidate memory-delta. `key` is the dedup identity."""
    return {
        "ts": now_ts,
        "iso": _iso(now_ts),
        "host": host,
        "kind": kind,
        "key": key,
        "summary": summary,
        "evidence": evidence,
        "proposed_action": proposed_action,
        "confidence": confidence,
        "status": "proposed",
    }


def _active_durations(history: list[dict]) -> dict[tuple[str, str], list[float]]:
    """Pair each edge_up with the next edge_down for the same (rule_id, subject),
    returning observed active-period durations (seconds). Unpaired edge_ups
    (still active at window end) are ignored — persistent-active handles those.
    """
    open_up: dict[tuple[str, str], float] = {}
    durations: dict[tuple[str, str], list[float]] = {}
    for h in history:
        k = (h.get("rule_id"), h.get("subject"))
        ts = h.get("ts")
        if not isinstance(ts, (int, float)):
            continue
        t = h.get("transition")
        if t == "edge_up":
            open_up[k] = ts
        elif t == "edge_down" and k in open_up:
            durations.setdefault(k, []).append(max(0.0, ts - open_up.pop(k)))
    return durations


# --- detectors: pure (state, history, now_ts) -> [delta] ----------------------

def detect_chronic_flap(state: dict, history: list[dict], now_ts: float,
                        host: str, *, min_fires: int = FLAP_MIN_FIRES,
                        max_mean_active_s: float = FLAP_MAX_MEAN_ACTIVE_S) -> list[dict]:
    """A rule that fires often but each occurrence clears fast = a flapping
    signal. Exactly the `repeat_signal_counter_watchdog_handoff` pain class:
    chronic-transient that should become a cooldown bump or a known-normal.
    """
    out: list[dict] = []
    durs = _active_durations(history)
    for rs in (state.get("rules") or {}).values():
        if not isinstance(rs, dict):
            continue
        fires = int(rs.get("fire_count_24h", 0) or 0)
        if fires < min_fires:
            continue
        rid, subj = rs.get("rule_id"), rs.get("subject")
        observed = durs.get((rid, subj)) or []
        if not observed:
            continue  # no paired clears in window — can't call it a flap
        mean_active = sum(observed) / len(observed)
        if mean_active >= max_mean_active_s:
            continue  # fires a lot but stays up a while — not a flap, a real condition
        out.append(_delta(
            kind="chronic_flap",
            key=f"chronic_flap::{rid}::{subj}",
            summary=(f"{rid} flapped {fires}× on {subj} in 24h; "
                     f"mean active {_hms(mean_active)} — chronic transient"),
            evidence={
                "rule_id": rid, "subject": subj, "fire_count_24h": fires,
                "mean_active_s": round(mean_active, 1),
                "samples_active_s": [round(d, 1) for d in observed[-8:]],
            },
            proposed_action=("Bump this rule's cooldown_s or add a known-normal "
                             "suppressor — it self-clears every time, so the pages "
                             "are noise, not signal."),
            confidence="high" if fires >= min_fires * 2 else "medium",
            now_ts=now_ts, host=host,
        ))
    return out


def _known_fleet_subjects(hosts_path: str = "/etc/hosts") -> tuple[set, bool]:
    """``(known, readable)`` — the two-value API; see ``_known_fleet_subjects_ex``."""
    known, readable, _blind = _known_fleet_subjects_ex(hosts_path)
    return known, readable


def _known_fleet_subjects_ex(hosts_path: str = "/etc/hosts") -> tuple[set, bool, str | None]:
    """(known subject names, registry_readable, fleet_hosts_blind).

    ``fleet_hosts_blind`` (r7f F8, 2026-11-05) is ``None`` when registry 1
    answered OR is absent (absent BY DESIGN on every member box — silence),
    and the reason string when a fleet_hosts list exists but could not be
    read. Before, that error was swallowed into the same value as "absent":
    still fail-open, but with no witness (honest_failure_modes #9).

    Names as mini writes subjects: the bare host, and the ``meshforge-<host>``
    form the fleet rules use. Self is included — ``fleet_hosts`` excludes the
    local box by convention, and "first-ever sighting of the box I am running
    on" is never a topology discovery.

    **TWO registries, because the first one is not everywhere (2026-09-07).**
    ``fleet_hosts`` resolves only on the manager: it was ABSENT on all nine
    fleet boxes, so this returned ``readable=False`` with just the 2-3
    self-names and the whole membership suppression was inert — moc proposed
    "first-ever sighting" of its own declared, running ``meshtasticd.service``.
    The generated ``/etc/hosts`` fleet block is the registry that IS on every
    box (hourly self-healing since 2026-07-27), so it is now read for NAMES,
    not merely mined for addresses. The old address leg could never rescue
    this: it only added an address whose hostname was ALREADY known, so with
    ``known`` empty its 14 ``mf.internal`` entries contributed nothing.

    ⚠️ **FAILS OPEN.** When NEITHER registry resolves, ``known`` is empty and
    every subject stays proposable: not knowing what is expected must never be
    spoken as "nothing is expected" (the whole point of the second return
    value). ``readable`` is true when EITHER registry answered.

    ``hosts_path`` is injectable so no test's verdict depends on the
    /etc/hosts of whichever box runs the suite
    (feedback_tests_must_pin_ambient_state).
    """
    try:
        import socket
        from utils.fleet_hosts import (parse_hosts_block, resolve_fleet_hosts,
                                       resolve_fleet_hosts_file)
    except Exception as e:
        return set(), False, f"registry code not importable: {type(e).__name__}: {e}"

    known: set = set()
    readable = False
    blind: str | None = None

    def _add(name: str) -> None:
        """A name in every form mini writes subjects: as given, its bare
        label, and the ``meshforge-`` prefix of each.

        ⚠️ The bare-label form is NOT taken from an address-shaped name: the
        first octet of ``10.0.0.1`` is ``10``, and learning ``10`` (and
        ``meshforge-10``) as an expected fleet member would suppress a real
        subject that merely shares that string. Widening what counts as known
        is the one direction this must never fail in.
        """
        n = (name or "").strip().lower().rstrip(".")
        if not n:
            return
        forms = {n}
        head = n.split(".", 1)[0]
        if not head.isdigit():
            forms.add(head)
        for form in forms:
            known.add(form)
            known.add(f"meshforge-{form}")

    # Registry 1 — the fleet_hosts membership SSOT (manager boxes).
    names: list = []
    try:
        if resolve_fleet_hosts_file() is not None:
            names = list(resolve_fleet_hosts() or [])
            readable = True
    except Exception as e:
        # unreadable -> fewer names known -> MORE proposals, not fewer — and
        # SAID (r7f F8): FleetHostsUnreadable names the path; anything else
        # is a registry-1 failure of its own.
        blind = str(e) or type(e).__name__
    try:
        names.append(socket.gethostname())  # self is never a discovery
    except OSError:
        pass  # self unknown -> self stays proposable (fail open, never quiet)
    for n in names:
        _add(n)

    # Registry 2 — the generated /etc/hosts fleet block, present on EVERY box.
    # Fleet subjects also arrive as bare ADDRESSES (federation peers name
    # themselves by IP), and the operator had to resolve those by hand every
    # time — "verified .29 = meshanchor-server.lan, an EXPECTED host". This
    # block already carries that mapping, so read it rather than resolve: no
    # network, no AAAA round trip, and it is the same artifact
    # `gen_fleet_hosts.py` writes. Only the DELIMITED block is parsed, so a
    # hand-added /etc/hosts line can never widen what counts as expected.
    try:
        with open(hosts_path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        text = ""  # no map -> fewer names known -> MORE proposals, not fewer
    block = parse_hosts_block(text)
    if block:
        readable = True
    for addr, hostnames in block:
        for h in hostnames:
            _add(h)
        known.add(addr)

    # Addresses for names known from registry 1 but living OUTSIDE the managed
    # block (a peer the block does not name). Additive only, and still gated on
    # the hostname already being known — it can never introduce a new member.
    for raw in text.splitlines():
        fields = raw.split("#", 1)[0].split()
        if len(fields) < 2:
            continue
        addr, hostnames = fields[0], [h.strip().lower() for h in fields[1:]]
        if any(h in known or h.split(".", 1)[0] in known for h in hostnames):
            known.add(addr.lower())

    return known, readable, blind


# A subject minted per event — ``<host>@<boot_id-prefix>`` from the
# unexpected_reboot source — is new BY CONSTRUCTION and can never be anything
# else. Its "first-ever sighting" carries exactly zero information, and the
# reboot it stands for already has its own signal kind.
_PER_EVENT_SUBJECT_RE = re.compile(r"^(?P<base>.+)@[0-9a-f]{6,}$", re.IGNORECASE)


def detect_new_subject(state: dict, history: list[dict], now_ts: float,
                       host: str, *, lookback_s: float = DEFAULT_LOOKBACK_S,
                       rule_birth_grace_s: float = RULE_BIRTH_GRACE_S,
                       known_fn=None) -> list[dict]:
    """A subject this box has genuinely never seen before — i.e. a topology
    change: a peer, box or node interacting with the fleet for the first time.

    ⚠️ **v2 (2026-08-09): the old inference was invalid.** It read
    ``fire_count == fire_count_24h`` as "every fire ever recorded happened
    today". That is false the moment ``prune_24h`` retires a quiet key: after
    ``STALE_KEY_RETENTION_S`` the entry is deleted and rebuilt at
    ``fire_count = 0``, so a subject known for months returns byte-identical to
    one never seen. Retired read as absent (honest_failure_modes #2), and the
    detector announced "first-ever sighting" of ``ntfy`` — live since
    2026-06-18 — on 2026-08-06. Measured cost: **76 of 186 proposals in this
    box's whole ledger, 74 of them rejected**, the single largest block.

    So "new" now comes from ``state["subjects_seen"]``, a durable stamp the
    prune never touches, and three things that are new-but-uninformative are
    suppressed at the source rather than by the operator, one note at a time:

      - **no durable memory yet** → propose NOTHING. A fresh (or pre-upgrade)
        state cannot honestly claim first-ever about anything; "I have no
        memory" must not be spoken as "everything is new". Self-heals as rules
        fire, and is announced once in the evidence of later deltas.
      - **rule birth** — the rule itself was first seen within
        ``rule_birth_grace_s``: the subject was minted by the rule arriving,
        not by anything joining the fleet.
      - **known fleet member** (registry + self, fail-open) and **per-event
        subject identity** (``host@boot_id``): expected by construction. The
        one such delta ever ratified (2026-06-24) was ratified on
        `unexpected_reboot` evidence, which is its own signal kind — so the
        finding survives this suppression; only the duplicate path goes.
    """
    out: list[dict] = []
    cutoff = now_ts - lookback_s

    # Injectable so a test's verdict cannot depend on the fleet registry of
    # whichever box runs the suite (feedback_tests_must_pin_ambient_state).
    # An injected fn may return the two-value form (no blindness known).
    reg = (known_fn or _known_fleet_subjects_ex)()
    known, registry_readable = reg[0], reg[1]
    blind = reg[2] if len(reg) > 2 else None
    if blind:
        # r7f F8: the witness, independent of whether any subject is new —
        # an existing kind (this detector IS partly blind), no new class.
        out.append(_delta(
            kind="detector_error",
            key="detector_error::detect_new_subject::fleet_hosts_unreadable",
            summary=f"detect_new_subject is blind to the fleet_hosts registry: {blind}",
            evidence={"detector": "detect_new_subject", "error": blind},
            proposed_action=("Fix the fleet_hosts list's permissions/type (or "
                             "remove it) — until then known fleet members can be "
                             "proposed as new subjects (fails open)."),
            confidence="high", now_ts=now_ts, host=host,
        ))

    seen = state.get("subjects_seen")
    if not isinstance(seen, dict) or not seen:
        return out  # no durable memory — abstain rather than call everything new

    # Earliest sighting per rule, from the same durable map — one source for
    # "when did this rule start", never a second bookkeeping copy to drift.
    rule_first: dict = {}
    for k, ts in seen.items():
        if not isinstance(ts, (int, float)):
            continue
        rid = str(k).split("::", 1)[0]
        if rid not in rule_first or ts < rule_first[rid]:
            rule_first[rid] = float(ts)

    for rs in (state.get("rules") or {}).values():
        if not isinstance(rs, dict):
            continue
        if int(rs.get("fire_count", 0) or 0) < 1:
            continue
        rid, subj = rs.get("rule_id"), rs.get("subject")
        first = seen.get(f"{rid}::{subj}")
        if not isinstance(first, (int, float)) or first < cutoff:
            continue  # known from before the window (or unstamped) — not new

        base = subj or ""
        m = _PER_EVENT_SUBJECT_RE.match(base)
        per_event = bool(m)
        if m:
            base = m.group("base")
        if per_event:
            continue  # identity minted per event — "new" is its definition
        if base.strip().lower() in known:
            continue  # expected fleet member — the registry says so

        born = rule_first.get(rid)
        if born is not None and (now_ts - born) < rule_birth_grace_s:
            continue  # rule birth: the rule minted this subject, not the fleet

        out.append(_delta(
            kind="new_subject",
            key=f"new_subject::{rid}::{subj}",
            summary=f"first-ever sighting of {subj} (rule {rid}) — appeared {_hms(now_ts - first)} ago",
            evidence={
                "rule_id": rid, "subject": subj,
                "fire_count": int(rs.get("fire_count", 0) or 0),
                "first_seen_iso": _iso(first),
                # Why this one was NOT suppressed — so a reader can tell a real
                # topology finding from a registry that could not be read.
                "fleet_registry_readable": registry_readable,
                "fleet_hosts_unreadable": blind,
                "known_fleet_subjects": len(known),
                "rule_first_seen_iso": _iso(born) if born else None,
            },
            proposed_action=("Confirm this subject is an expected fleet member. "
                             "If expected, no memory needed; if unexpected, this is "
                             "a topology change worth recording."),
            confidence="medium",
            now_ts=now_ts, host=host,
        ))
    return out


def detect_persistent_active(state: dict, history: list[dict], now_ts: float,
                             host: str, *, min_active_s: float = PERSISTENT_MIN_ACTIVE_S) -> list[dict]:
    """A rule that has been currently_active for hours = a sustained condition
    (long outage, permanent backoff). If expected (cf moc3 gateway-only), it's a
    known-normal candidate; if not, it's a real problem the cloud should chase.
    """
    out: list[dict] = []
    for rs in (state.get("rules") or {}).values():
        if not isinstance(rs, dict) or not rs.get("currently_active"):
            continue
        # Anchor on when the ACTIVATION began, not on the last time an action
        # ran. They diverge for an activation recorded under cooldown
        # suppression (engine edge-up loop): last_fired_ts then dates the
        # PREVIOUS cycle, so "active for" would include the whole quiet gap
        # between them. Fall back to last_fired_ts for state written before
        # 2026-09-02, which has no active_since_ts.
        since = float(rs.get("active_since_ts", 0) or 0) or float(
            rs.get("last_fired_ts", 0) or 0)
        if not since:
            continue
        active_for = now_ts - since
        if active_for < min_active_s:
            continue
        rid, subj = rs.get("rule_id"), rs.get("subject")
        out.append(_delta(
            kind="persistent_active",
            key=f"persistent_active::{rid}::{subj}",
            summary=(f"{rid} active on {subj} for {_hms(active_for)} straight "
                     f"— sustained condition"),
            evidence={
                "rule_id": rid, "subject": subj,
                "active_since_iso": _iso(since),
                "active_for_s": round(active_for, 0),
                "last_detail": str(rs.get("last_detail", ""))[:200],
            },
            proposed_action=("If this is expected (e.g. a gateway-only box's "
                             "permanent backoff), add a known-normal suppressor. "
                             "If not, it's a long outage — investigate the subject."),
            confidence="medium",
            now_ts=now_ts, host=host,
        ))
    return out


def detect_escalation_rollup(state: dict, history: list[dict], now_ts: float,
                             host: str, *, lookback_s: float = DEFAULT_LOOKBACK_S) -> list[dict]:
    """Escalations proposed in the window (via propose_escalation). These are
    already flagged cloud-worthy; the dream log rolls them up per (rule, subject)
    so the warm session sees "here is what I explicitly flagged for you."
    """
    cutoff = now_ts - lookback_s
    grouped: dict[tuple[str, str], dict] = {}
    for h in history:
        ts = h.get("ts")
        if not isinstance(ts, (int, float)) or ts < cutoff:
            continue
        esc = ((h.get("outcome") or {}).get("extras") or {}).get("escalation")
        if not esc:
            continue
        gk = (esc.get("rule"), esc.get("subject"))
        g = grouped.setdefault(gk, {"count": 0, "last_detail": "", "last_iso": "",
                                    "note": esc.get("note", "")})
        g["count"] += 1
        g["last_detail"] = esc.get("detail", "")
        g["last_iso"] = h.get("iso", "")
    out: list[dict] = []
    for (rule, subj), g in grouped.items():
        out.append(_delta(
            kind="escalation",
            key=f"escalation::{rule}::{subj}",
            summary=(f"{rule} escalated {g['count']}× on {subj} in window"
                     + (f" — {g['note']}" if g["note"] else "")),
            evidence={
                "rule": rule, "subject": subj, "count": g["count"],
                "last_iso": g["last_iso"], "last_detail": str(g["last_detail"])[:200],
            },
            proposed_action=("This was explicitly escalated for cloud review. "
                             "Triage the subject; record the resolution if durable."),
            confidence="high",
            now_ts=now_ts, host=host,
        ))
    return out


# Registry: add a detector here and it joins the nightly pass. Same extensibility
# contract as the source/action registries.
_DETECTORS = (
    detect_chronic_flap,
    detect_new_subject,
    detect_persistent_active,
    detect_escalation_rollup,
)


# --- pure builder -------------------------------------------------------------

def build_dreams(state: dict, history: list[dict], now_ts: float,
                 host: str | None = None) -> tuple[str, list[dict]]:
    """Distill state + history into (narrative_md, [memory_delta]). PURE.

    The narrative is first-person but diagnostic — the local fragment's lab
    notebook, not whimsy. The deltas are *proposals*; dedup + persistence happen
    in write_dreams (this function is side-effect free and returns everything it
    found, pre-dedup, so callers/tests see the raw detection).
    """
    state = state if isinstance(state, dict) else {}
    host = host or state.get("host") or os.uname().nodename

    deltas: list[dict] = []
    for detector in _DETECTORS:
        try:
            deltas.extend(detector(state, history, now_ts, host))
        except Exception as e:  # a broken detector must not abort the whole dream
            deltas.append(_delta(
                kind="detector_error",
                key=f"detector_error::{detector.__name__}",
                summary=f"detector {detector.__name__} raised {type(e).__name__}: {e}",
                evidence={"detector": detector.__name__, "error": str(e)},
                proposed_action="A dream detector itself is broken — fix the code.",
                confidence="high", now_ts=now_ts, host=host,
            ))

    narrative = _render_narrative(state, history, deltas, now_ts, host)
    return narrative, deltas


def _render_narrative(state: dict, history: list[dict], deltas: list[dict],
                      now_ts: float, host: str) -> str:
    """First-person, scientific/diagnostic dream log. Evidence-led."""
    stamp = datetime.datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    n_events = len(history)
    ups = sum(1 for h in history if h.get("transition") == "edge_up")
    downs = sum(1 for h in history if h.get("transition") == "edge_down")
    n_rules = state.get("rule_count", len(state.get("rules") or {}))

    lines = [
        f"# mini-dudeai dream log — {host}",
        f"_synthesized {stamp} · window: last 24h · {n_events} history events · "
        f"{n_rules} rules · NO LLM, deterministic distillation_",
        "",
        f"I reviewed the last 24h of my own telemetry: {ups} edge-up and {downs} "
        f"edge-down transitions across {n_rules} rules. My read of the patterns "
        f"that warrant a memory, below. Nothing here is applied automatically — "
        f"these are proposals for the cloud session to ratify.",
    ]

    by_kind: dict[str, list[dict]] = {}
    for d in deltas:
        by_kind.setdefault(d["kind"], []).append(d)

    if not deltas:
        lines.append("\n_No durable pattern crossed a detector threshold this "
                     "window. The fleet behaved within known parameters; I have "
                     "nothing to propose._")
        return "\n".join(lines) + "\n"

    titles = {
        "chronic_flap": "Chronic-transient signals (flapping)",
        "new_subject": "First-time subjects",
        "persistent_active": "Sustained conditions",
        "escalation": "Escalations I flagged for you",
        "detector_error": "⚠️ Detector faults",
    }
    for kind in ("detector_error", "escalation", "chronic_flap",
                 "persistent_active", "new_subject"):
        group = by_kind.get(kind)
        if not group:
            continue
        lines.append(f"\n## {titles.get(kind, kind)}")
        for d in group:
            lines.append(f"- **{d['summary']}**")
            lines.append(f"  - _proposed:_ {d['proposed_action']} "
                         f"(confidence: {d['confidence']})")

    lines.append(f"\n## Proposed memory-deltas ({len(deltas)}, awaiting ratification)")
    lines.append("| kind | confidence | summary |")
    lines.append("|---|---|---|")
    for d in deltas:
        lines.append(f"| {d['kind']} | {d['confidence']} | {d['summary'][:90]} |")
    lines.append("\n_Mini proposes; the cloud session ratifies. To accept/decline "
                 "a delta, see `resolve_delta()` in dreams.py — nothing is written "
                 "to canonical memory by the daemon._")
    return "\n".join(lines) + "\n"


# --- persistence + dedup + ratification ---------------------------------------

def _load_deltas(path: str) -> list[dict]:
    """Read the append-only deltas JSONL. Tolerant — skips malformed lines."""
    try:
        with open(path) as f:
            raw = [l for l in f if l.strip()]
    except OSError:
        return []
    out: list[dict] = []
    for l in raw:
        try:
            out.append(json.loads(l))
        except ValueError:
            continue
    return out


def _unresolved_keys(deltas: list[dict]) -> set[str]:
    """Keys with an outstanding (status == 'proposed') delta — never re-propose."""
    return {d.get("key") for d in deltas
            if d.get("status") == "proposed" and d.get("key")}


def _skip_keys(deltas: list[dict], now_ts: float,
               resolve_suppress_s: float = DEFAULT_RESOLVE_SUPPRESS_S) -> set[str]:
    """Keys a fresh pass must NOT re-propose: still-proposed ones (outstanding),
    plus ones resolved (ratified/rejected) within resolve_suppress_s. Uses the
    most-recent entry per key so a key resolved long ago can re-surface."""
    skip = _unresolved_keys(deltas)
    latest: dict[str, dict] = {}
    for d in deltas:
        k = d.get("key")
        if k:
            latest[k] = d  # last write wins → most-recent entry per key
    cutoff = now_ts - resolve_suppress_s
    for k, d in latest.items():
        if d.get("status") in ("ratified", "rejected") and float(d.get("resolved_ts", 0) or 0) >= cutoff:
            skip.add(k)
    return skip


def _num(v) -> float | None:
    """A real number, or None. ``True`` and text are not timestamps."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return float(v)


def _look(state: dict, history: list[dict], rules_doc, now_ts: float):
    """What mini can say tonight: ``judge(key, since_ts) -> bool | None``. PURE.

    True = looked, not there. False = there, or seen since ``since_ts``.
    None = cannot tell, so nothing may be counted. Returns None instead of a
    judge when mini itself was not seeing: stale tick, source error, no rules.
    """
    state = state if isinstance(state, dict) else {}
    rules = state.get("rules")
    tick = _num(state.get("last_tick_ts"))
    configured = rules_doc.get("rules") if isinstance(rules_doc, dict) else None
    if (not isinstance(rules, dict) or not isinstance(configured, list)
            or tick is None or not 0 <= now_ts - tick <= WITHDRAW_MAX_TICK_AGE_S
            or state.get("error_count") != 0 or not state.get("rule_count")):
        return None

    # Which watchdog class feeds each rule. Asked of the rules file, never of the
    # name: cron_verdict_concern_any is fed by cron_verdict_stale.
    feeds: dict[str, str | None] = {}
    for r in configured:
        if isinstance(r, dict) and isinstance(r.get("id"), str):
            m = r.get("match")
            feeds[r["id"]] = m.get("class") if isinstance(m, dict) else None

    present: set[tuple] = set()
    blind: set[str] = set()
    last_seen: dict[tuple, float] = {}

    def saw(pair: tuple, ts) -> None:
        ts = _num(ts)
        if ts is not None:
            last_seen[pair] = max(ts, last_seen.get(pair, ts))

    for rs in rules.values():
        if not isinstance(rs, dict):
            continue
        pair = (str(rs.get("rule_id")), str(rs.get("subject")))
        # A pending streak counts as there: detector_blind_any waits 24 h.
        if rs.get("currently_active") or rs.get("pending_since_ts"):
            present.add(pair)
            if pair[0] == "detector_blind_any":
                blind.add(pair[1])
        saw(pair, rs.get("last_fired_ts"))
    for h in history:
        saw((str(h.get("rule_id")), str(h.get("subject"))), h.get("ts"))

    def judge(key: str, since_ts: float) -> bool | None:
        kind, _, rest = key.partition("::")
        if kind not in _CONDITION_KINDS:
            return None
        # Matched against the ids that exist, so "::" inside one cannot split it.
        rids = [r for r in feeds if rest.startswith(r + "::")]
        if len(rids) != 1:
            return None  # a retired rule can no longer look
        pair = (rids[0], rest[len(rids[0]) + 2:])
        if pair in present or last_seen.get(pair, since_ts) > since_ts:
            return False
        fed_by = feeds[rids[0]]
        if fed_by in blind or (fed_by is None and blind):
            return None  # its detector, or one that may be its detector, is blind
        return True

    return judge


def _withdraw(deltas_path: str, state: dict, history: list[dict], rules_doc,
              now_ts: float) -> tuple[int, str | None]:
    """Count tonight's look on each outstanding proposal; withdraw at the limit.

    Mini takes back its OWN proposal; it never ratifies or rejects, which stay a
    reviewer's. Every other line is kept byte for byte, a corrupt one included.
    Runs under the file's lock or not at all. Returns (withdrawn, error).
    """
    judge = _look(state, history, rules_doc, now_ts)
    if judge is None or not os.path.exists(deltas_path):
        return 0, None
    try:
        with jsonl_lock(deltas_path) as held:
            if not held:
                return 0, "deltas file is locked; left for the next pass"
            with open(deltas_path) as f:
                lines = f.readlines()
            changed = withdrawn = 0
            for i, line in enumerate(lines):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if (not isinstance(d, dict) or d.get("status") != "proposed"
                        or not isinstance(d.get("key"), str)):
                    continue
                last_look = _num(d.get("quiet_look_ts"))
                since = _num(d.get("ts")) if last_look is None else last_look
                if since is None:
                    continue
                verdict = judge(d["key"], since)
                if verdict is None:
                    continue
                recent = 0 <= now_ts - since < WITHDRAW_LOOK_SPACING_S
                if verdict is False:
                    if recent and d.get("quiet_looks") == 0:
                        continue  # already at zero; spare the SD card a write
                    # The week starts over from here, not from the proposal.
                    d["quiet_look_ts"], d["quiet_looks"] = now_ts, 0
                elif recent:
                    continue
                elif now_ts < since:
                    # The clock went back: start the spacing from here, uncounted.
                    d["quiet_look_ts"] = now_ts
                else:
                    looks = int(_num(d.get("quiet_looks")) or 0) + 1
                    d["quiet_look_ts"], d["quiet_looks"] = now_ts, looks
                    if looks >= WITHDRAW_QUIET_LOOKS:
                        d.update(status="withdrawn", resolved_ts=now_ts,
                                 resolved_iso=_iso(now_ts),
                                 resolved_note="withdrawn by mini, unreviewed: "
                                 f"condition not seen on {looks} nightly looks")
                        withdrawn += 1
                lines[i] = json.dumps(d, default=str) + "\n"
                changed += 1
            if changed:
                atomic_write_text(deltas_path, "".join(lines))
            return withdrawn, None
    except (OSError, UnicodeDecodeError) as e:
        return 0, f"{type(e).__name__}: {e}"


def write_dreams(state_path: str, history_path: str, deltas_path: str,
                 narrative_path: str, history_tail: int = 500,
                 now_ts: float | None = None,
                 rules_path: str | None = None) -> dict:
    """Read state + history-tail, build dreams, dedup-append new deltas, write the
    narrative snapshot. Returns a small summary dict. Never raises on I/O — the
    daemon must survive a bad dream.
    """
    now_ts = time.time() if now_ts is None else now_ts
    state, _ = read_json(state_path)
    history = _read_history_tail(history_path, history_tail)
    narrative, detected = build_dreams(state or {}, history, now_ts)

    withdrawn, withdraw_err = _withdraw(
        deltas_path, state, history,
        read_json(rules_path)[0] if rules_path else None, now_ts)

    existing = _load_deltas(deltas_path)
    skip = _skip_keys(existing, now_ts)
    fresh = [d for d in detected if d.get("key") not in skip]

    # Shared append posture (rotate-if-over-cap + torn-tail repair + swallowed
    # OSError) — one implementation for history/audit/dreams, not three
    # divergent copies.
    appended_err = append_jsonl(deltas_path, fresh, DEFAULT_DELTAS_MAX_BYTES)

    narr_err = None
    try:
        atomic_write_text(narrative_path, narrative)
    except OSError as e:
        narr_err = f"{type(e).__name__}: {e}"

    return {
        "detected": len(detected),
        "appended": 0 if appended_err else len(fresh),
        "deduped": len(detected) - len(fresh),
        "withdrawn": withdrawn,
        "narrative_path": narrative_path,
        "deltas_path": deltas_path,
        "append_error": appended_err,
        "narrative_error": narr_err,
        "withdraw_error": withdraw_err,
    }


# Recommended (OPEN — any short string is accepted, mirroring match.extras) reason
# categories for a REJECTED proposal. The point is to make low ratification
# DIAGNOSABLE: the 2026-07-18 sweep found 0/164 ratified but could not say WHY —
# noisy detector? already handled? by-design? Folding rejections by reason turns
# "the loop is ignored" into "detector X is 90% noise, retune it." Free vocabulary
# so a session is never blocked on an unlisted case; these are the common buckets.
REJECTION_REASONS = (
    "noisy_detector",   # the detector over-fires; retune it (cooldown/threshold)
    "known_benign",     # real signal but expected — wants a known-normal suppressor
    "already_fixed",    # the underlying gap was already closed elsewhere
    "not_actionable",   # true but nothing to remember/do
    "duplicate",        # same finding already captured
)


def resolve_delta(deltas_path: str, key: str, status: str,
                  note: str = "", now_ts: float | None = None,
                  reason: str = "") -> bool:
    """Ratify or reject a proposed delta. The cloud-session side of the trust
    model: mini proposes (status='proposed'); a session marks it 'ratified' or
    'rejected' here. Rewrites the most-recent matching proposed entry in place
    (atomic). Returns True if one was resolved.

    ``reason`` is an OPTIONAL short category (see ``REJECTION_REASONS``) recorded
    on the entry so ``rejection_reason_histogram`` can diagnose WHY proposals get
    rejected — the difference between "the loop is ignored" and "detector X is
    noise." Open vocabulary; most meaningful on a rejection.

    Invoked by the cloud session, never by the daemon. The nightly pass's
    ``_withdraw`` is the other writer that rewrites this file: same lock, and it
    never touches a row already resolved here. Canonical memory is still
    written through the normal memory tooling; this just closes the proposal.
    """
    if status not in ("ratified", "rejected"):
        raise ValueError("status must be 'ratified' or 'rejected'")
    now_ts = time.time() if now_ts is None else now_ts
    if not os.path.exists(deltas_path):
        return False
    with jsonl_lock(deltas_path) as held:
        if not held:
            # Written anyway, the holder's rewrite would put the row back to
            # "proposed" after we had reported it resolved.
            raise BlockingIOError(f"{deltas_path} is locked by another writer; "
                                  "nothing was recorded, run it again")
        deltas = _load_deltas(deltas_path)
        if not deltas:
            return False
        # newest matching proposed entry
        for d in reversed(deltas):
            if d.get("key") == key and d.get("status") == "proposed":
                d["status"] = status
                d["resolved_ts"] = now_ts
                d["resolved_iso"] = _iso(now_ts)
                if note:
                    d["resolved_note"] = note
                if reason:
                    d["resolved_reason"] = reason
                break
        else:
            return False
        atomic_write_text(
            deltas_path,
            "".join(json.dumps(d, default=str) + "\n" for d in deltas))
        return True


# mtime-keyed cache: the brief calls count_pending_deltas EVERY tick, but
# the deltas file changes only when the nightly dream pass appends or a
# human ratifies — a full JSONL parse per tick (up to 1MB) to produce an
# integer that changes ~once a day.
_PENDING_COUNT_CACHE: dict = {}


def count_pending_deltas(deltas_path: str) -> int:
    """How many memory-deltas await ratification. Used by the warm-start brief."""
    try:
        mtime_ns = os.stat(deltas_path).st_mtime_ns
    except OSError:
        return 0
    hit = _PENDING_COUNT_CACHE.get(deltas_path)
    if hit and hit[0] == mtime_ns:
        return hit[1]
    n = len(_unresolved_keys(_load_deltas(deltas_path)))
    _PENDING_COUNT_CACHE[deltas_path] = (mtime_ns, n)
    return n


_TRACK_RECORD_CACHE: dict = {}


def proposal_track_record(deltas_path: str) -> dict:
    """{proposed, ratified, rejected} over the latest status of every key,
    PLUS {rows_ratified, rows_rejected, reproposed_keys} over the raw rows —
    the local tier's own precision mirror. The 2026-07-18 sweep measured
    0/164 proposals ratified over 7 weeks; mini itself had no idea. The
    brief renders this so the proposer sees its own track record, the same
    way the calibration ledger shows the session its broken VERIFIED
    claims. Missing/unreadable file = zeros (no data, and the brief omits
    the line — absence is absence). mtime-cached like count_pending_deltas."""
    zeros = {"proposed": 0, "ratified": 0, "rejected": 0, "withdrawn": 0,
             "rows_ratified": 0, "rows_rejected": 0, "reproposed_keys": 0}
    try:
        mtime_ns = os.stat(deltas_path).st_mtime_ns
    except OSError:
        return dict(zeros)
    hit = _TRACK_RECORD_CACHE.get(deltas_path)
    if hit and hit[0] == mtime_ns:
        return dict(hit[1])
    latest: dict = {}
    seen_count: dict = {}
    rec = dict(zeros)
    for d in _load_deltas(deltas_path):
        k = d.get("key")
        if not k:
            continue
        latest[k] = d.get("status")
        seen_count[k] = seen_count.get(k, 0) + 1
        # ROW counts, alongside the key-collapsed ones. Both are true and they
        # answer different questions: keys = "how many distinct FINDINGS did I
        # get right", rows = "how many PROPOSALS did the operator have to
        # judge". Reporting only the first made the brief's ratio disagree
        # with its own source file by roughly half (17/97 vs 37/186), which
        # read as a bug in a number quoted at every session start; it was two
        # correct measurements wearing one label (2026-08-09).
        if d.get("status") in ("ratified", "rejected"):
            rec[f"rows_{d['status']}"] += 1
    for status in latest.values():
        if status in ("proposed", "ratified", "rejected", "withdrawn"):
            rec[status] += 1
    # The gap between the two is not noise — it is re-proposal churn: a key
    # resurfaces once DEFAULT_RESOLVE_SUPPRESS_S expires and the condition
    # still detects. Counting it makes the churn itself legible.
    rec["reproposed_keys"] = sum(1 for n in seen_count.values() if n > 1)
    _TRACK_RECORD_CACHE[deltas_path] = (mtime_ns, rec)
    return dict(rec)


_REJECTION_HIST_CACHE: dict = {}


def rejection_reason_histogram(deltas_path: str) -> dict:
    """{reason: count} over the latest status of every key whose latest status is
    'rejected'. Answers the question the 0/164 sweep could not: WHY are proposals
    rejected? A rejection with no recorded reason counts under 'unspecified' —
    absence is surfaced, never hidden. Missing/unreadable file = {} (the brief
    omits the line — absence is absence). mtime-cached like proposal_track_record.

    Separate from proposal_track_record (kept at its 3-key contract) so the coarse
    counts and the diagnostic breakdown evolve independently."""
    try:
        mtime_ns = os.stat(deltas_path).st_mtime_ns
    except OSError:
        return {}
    hit = _REJECTION_HIST_CACHE.get(deltas_path)
    if hit and hit[0] == mtime_ns:
        return dict(hit[1])
    # latest full record per key (need the reason, not just the status)
    latest: dict = {}
    for d in _load_deltas(deltas_path):
        k = d.get("key")
        if k:
            latest[k] = d
    hist: dict = {}
    for d in latest.values():
        if d.get("status") != "rejected":
            continue
        reason = (d.get("resolved_reason") or "").strip()
        if not reason:
            # "unspecified" USED to cover both of these, and it read as
            # "nobody thought about it". Measured 2026-08-09: of 80 rejected
            # keys, 49 carried no structured reason — and ZERO of those 49
            # lacked a written ``resolved_note``. Every rejection on this box
            # had a stated reason; only the machine-readable field was
            # missing, and the brief was rendering that absence as
            # negligence. Split them, so `unspecified` means what it says and
            # appears only when a rejection really recorded nothing.
            reason = ("note_only" if (d.get("resolved_note") or "").strip()
                      else "unspecified")
        hist[reason] = hist.get(reason, 0) + 1
    _REJECTION_HIST_CACHE[deltas_path] = (mtime_ns, hist)
    return dict(hist)


def _read_history_tail(path: str, last: int) -> list[dict]:
    """Last `last` parsed JSONL objects. Skips malformed lines, never raises."""
    try:
        with open(path) as f:
            lines = [l for l in f if l.strip()][-last:]
    except OSError:
        return []
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------------------
# CLI — the cloud-session side of the trust model as clean commands, so a
# headless cadence session never needs `python3 -c` (banned by the repo deny
# list). Mirrors the mini_dudeai.memory_apply CLI shape: author a memory there,
# close the proposal here.
# ---------------------------------------------------------------------------


def _default_deltas_path() -> str:
    """Standard deltas file in the mini home (package convention)."""
    return os.path.join(resolve_home(), DELTAS_BASENAME)


def main(argv: list[str] | None = None) -> int:
    """CLI: list proposed delta keys, or resolve one (ratify/reject).

    List:    python3 -m mini_dudeai.dreams --list-proposed [--path P]
    Resolve: python3 -m mini_dudeai.dreams --resolve KEY --status ratified|rejected
                                           [--path P] [--note "..."]

    Exit: 0 on success (listed, or one delta resolved), 1 if the key matched no
    proposed delta, 2 on a usage error.
    """
    import argparse
    import sys

    p = argparse.ArgumentParser(
        prog="mini-dudeai-dreams",
        description="Resolve mini's proposed memory-deltas (the cloud-session "
                    "side of the propose/ratify trust model). Authoring the "
                    "memory itself is mini_dudeai.memory_apply; this just closes "
                    "the proposal.",
    )
    p.add_argument("--path", default=_default_deltas_path(),
                   help="deltas JSONL path (default: ~/mini_dudeai_memory_deltas.jsonl)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--resolve", metavar="KEY",
                   help="key of the proposed delta to resolve.")
    g.add_argument("--list-proposed", action="store_true",
                   help="print proposed (unresolved) delta keys, one per line.")
    p.add_argument("--status", choices=("ratified", "rejected"),
                   help="resolution (required with --resolve).")
    p.add_argument("--note", default="", help="optional resolution note.")
    p.add_argument("--reason", default="",
                   help="optional short reason category for a rejection, e.g. "
                        + "|".join(REJECTION_REASONS)
                        + " (open vocabulary; makes low ratification diagnosable).")
    args = p.parse_args(argv)

    path = os.path.expanduser(args.path)

    if args.list_proposed:
        for key in sorted(_unresolved_keys(_load_deltas(path))):
            print(key)
        return 0

    if not args.status:
        print("ERROR: --status is required with --resolve", file=sys.stderr)
        return 2
    try:
        ok = resolve_delta(path, args.resolve, args.status, note=args.note,
                           reason=args.reason)
    except (ValueError, BlockingIOError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if ok:
        print(f"resolved: {args.resolve} -> {args.status}")
        return 0
    print(f"not found: no proposed delta with key {args.resolve!r} in {path}",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    import sys

    sys.exit(main())
