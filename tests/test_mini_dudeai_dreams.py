"""Tests for B3 — the dreams / synthesis + memory-delta loop.

Covers the four detectors (pure), the narrative renderer, dedup-on-append,
ratification, count_pending_deltas, the brief integration, and the write_dreams
I/O wrapper (round-trip + tolerance of missing files).
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mini_dudeai import (
    build_brief,
    build_dreams,
    count_pending_deltas,
    resolve_delta,
    write_brief,
    write_dreams,
)
from mini_dudeai.dreams import (
    detect_chronic_flap,
    detect_escalation_rollup,
    detect_new_subject,
    detect_persistent_active,
)

NOW = 1_780_000_000.0
HOST = "TestBox"


def _rs(rule_id, subject, *, currently_active=False, last_fired_ts=0.0,
        fire_count=0, fire_count_24h=0, fires_window=None, last_detail=""):
    return {
        "rule_id": rule_id, "subject": subject,
        "currently_active": currently_active, "last_fired_ts": last_fired_ts,
        "fire_count": fire_count, "fire_count_24h": fire_count_24h,
        "fires_window": fires_window if fires_window is not None else [],
        "last_detail": last_detail,
    }


def _state(rules):
    return {"host": HOST, "rule_count": len(rules), "rules": rules}


def _flap_history(rule_id, subject, n, *, base=NOW - 80000, gap=600, active=30):
    """n quick up/down pairs: each clears in `active` seconds."""
    hist = []
    for i in range(n):
        up = base + i * gap
        hist.append({"ts": up, "iso": "x", "rule_id": rule_id, "subject": subject,
                     "transition": "edge_up", "detail": "d"})
        hist.append({"ts": up + active, "iso": "x", "rule_id": rule_id,
                     "subject": subject, "transition": "edge_down", "detail": "d"})
    return hist


# --- detect_chronic_flap ------------------------------------------------------

def test_chronic_flap_fires_on_frequent_quick_clears():
    rules = {"r::s": _rs("r", "s", fire_count=5, fire_count_24h=5,
                         fires_window=[NOW - i * 600 for i in range(5)])}
    hist = _flap_history("r", "s", 5, active=30)
    out = detect_chronic_flap(_state(rules), hist, NOW, HOST)
    assert len(out) == 1
    d = out[0]
    assert d["kind"] == "chronic_flap"
    assert d["key"] == "chronic_flap::r::s"
    assert d["evidence"]["fire_count_24h"] == 5
    assert d["evidence"]["mean_active_s"] == 30.0
    assert d["confidence"] == "medium"  # 5 fires < 2*min(4)=8 -> medium


def test_chronic_flap_confidence_tiers():
    rules = {"r::s": _rs("r", "s", fire_count=4, fire_count_24h=4)}
    out = detect_chronic_flap(_state(rules), _flap_history("r", "s", 4), NOW, HOST)
    assert out[0]["confidence"] == "medium"
    rules = {"r::s": _rs("r", "s", fire_count=8, fire_count_24h=8)}
    out = detect_chronic_flap(_state(rules), _flap_history("r", "s", 8), NOW, HOST)
    assert out[0]["confidence"] == "high"


def test_chronic_flap_ignores_low_fire_count():
    rules = {"r::s": _rs("r", "s", fire_count=2, fire_count_24h=2)}
    out = detect_chronic_flap(_state(rules), _flap_history("r", "s", 2), NOW, HOST)
    assert out == []


def test_chronic_flap_ignores_long_active_periods():
    # fires often but stays active ~1h each time -> real condition, not a flap
    rules = {"r::s": _rs("r", "s", fire_count=5, fire_count_24h=5)}
    hist = _flap_history("r", "s", 5, active=3600)
    out = detect_chronic_flap(_state(rules), hist, NOW, HOST)
    assert out == []


def test_chronic_flap_needs_paired_clears():
    # frequent fires but no edge_down in history -> can't confirm it clears
    rules = {"r::s": _rs("r", "s", fire_count=5, fire_count_24h=5)}
    hist = [{"ts": NOW - i * 600, "iso": "x", "rule_id": "r", "subject": "s",
             "transition": "edge_up", "detail": "d"} for i in range(5)]
    out = detect_chronic_flap(_state(rules), hist, NOW, HOST)
    assert out == []


# --- detect_new_subject -------------------------------------------------------
#
# v2 (2026-08-09): "new" comes from the DURABLE subjects_seen map, not from
# fire_count == fire_count_24h. The old inference was invalid — prune_24h
# retires a quiet key after STALE_KEY_RETENTION_S and get_or_init rebuilds it
# at fire_count 0, so a subject known for months came back indistinguishable
# from one never seen. Measured: 76 of 186 proposals in the live ledger, 74
# rejected. These helpers inject both the map and the fleet registry, so no
# verdict here depends on the box running the suite.

NO_REGISTRY = (set(), False)


def _seen(**pairs):
    """subjects_seen map: keyword `rule__subject=ts` -> {"rule::subject": ts}."""
    return {k.replace("__", "::"): v for k, v in pairs.items()}


def _ns(rules, seen, *, now=NOW, known=NO_REGISTRY, **kw):
    st = _state(rules)
    st["subjects_seen"] = seen
    return detect_new_subject(st, [], now, HOST, known_fn=lambda: known, **kw)


def test_new_subject_when_durably_first_seen_in_window():
    # The rule itself is old (a sibling subject from 30d back), so this is a
    # statement about the SUBJECT — see the rule-birth test for the other case.
    out = _ns({"r::newbox": _rs("r", "newbox", fire_count=2, fire_count_24h=2,
                                fires_window=[NOW - 1000, NOW - 500])},
              _seen(r__settled=NOW - 30 * 86400, r__newbox=NOW - 1000))
    assert len(out) == 1
    assert out[0]["kind"] == "new_subject"
    assert "newbox" in out[0]["summary"]


def test_new_subject_skips_when_durably_known_from_before_the_window():
    """THE root fix. State says fire_count == fire_count_24h == 1 — the exact
    shape a REBUILT key has after prune_24h retired it — but the durable map
    remembers this subject from 40 days ago, so it is not new. Under v1 this
    fired: it is `ntfy` on 2026-08-06, live since June, announced as a
    first-ever sighting."""
    out = _ns({"r::ntfy": _rs("r", "ntfy", fire_count=1, fire_count_24h=1,
                              fires_window=[NOW - 500])},
              _seen(r__ntfy=NOW - 40 * 86400))
    assert out == []


def test_new_subject_needs_a_fire():
    out = _ns({"r::s": _rs("r", "s", fire_count=0, fire_count_24h=0)},
              _seen(r__s=NOW - 100))
    assert out == []


def test_no_durable_memory_proposes_nothing():
    """A fresh or pre-upgrade state cannot honestly claim first-ever about
    anything. "I have no memory" must not be spoken as "everything is new"
    (honest_failure_modes #2) — abstain, and self-heal as rules fire."""
    rules = {"r::whoever": _rs("r", "whoever", fire_count=1, fire_count_24h=1,
                               fires_window=[NOW - 100])}
    assert _ns(rules, {}) == []
    st = _state(rules)                      # key absent entirely, not just empty
    assert detect_new_subject(st, [], NOW, HOST, known_fn=lambda: NO_REGISTRY) == []


def test_known_fleet_member_is_suppressed():
    out = _ns({"r::meshforge-boxa": _rs("r", "meshforge-boxa", fire_count=1,
                                        fire_count_24h=1, fires_window=[NOW - 100])},
              _seen(r__settled=NOW - 30 * 86400,
                    **{"r__meshforge-boxa": NOW - 100}),
              known=({"boxa", "meshforge-boxa"}, True))
    assert out == []


def test_unreadable_registry_FAILS_OPEN():
    """An unreadable registry means we do not know what is expected — which
    must never be spoken as "nothing is expected". Same subject as the test
    above; with no registry it proposes, and says so in the evidence."""
    out = _ns({"r::meshforge-boxa": _rs("r", "meshforge-boxa", fire_count=1,
                                        fire_count_24h=1, fires_window=[NOW - 100])},
              _seen(r__settled=NOW - 30 * 86400,
                    **{"r__meshforge-boxa": NOW - 100}), known=NO_REGISTRY)
    assert len(out) == 1
    assert out[0]["evidence"]["fleet_registry_readable"] is False


def test_per_event_subject_identity_is_suppressed():
    """`host@boot_id` is minted per reboot: new by construction, forever. The
    reboot it stands for has its own signal kind (unexpected_reboot), which is
    what the one ratified delta of this kind was actually ratified on."""
    subj = "boxa@bc8580f6"
    out = _ns({f"r::{subj}": _rs("r", subj, fire_count=1, fire_count_24h=1,
                                 fires_window=[NOW - 100])},
              {"r::settled": NOW - 30 * 86400, f"r::{subj}": NOW - 100})
    assert out == []


def test_rule_birth_suppresses_every_subject_it_mints():
    """detector_blind_any, merged 2026-07-25, minted FOUR first-ever sightings
    on its first fire — four proposals, one event, four identical rejections.
    The subjects arrived because the RULE did."""
    rules, seen = {}, {}
    for s in ("a", "b", "c", "d"):
        rules[f"newrule::{s}"] = _rs("newrule", s, fire_count=1,
                                     fire_count_24h=1, fires_window=[NOW - 100])
        seen[f"newrule::{s}"] = NOW - 100
    assert _ns(rules, seen) == []


def test_a_settled_rule_still_reports_a_genuinely_new_subject():
    """The other side of rule-birth: once the rule is older than the grace,
    a subject that shows up now IS the topology change this exists to catch."""
    seen = {"oldrule::longtime": NOW - 30 * 86400,
            "oldrule::stranger": NOW - 300}
    rules = {"oldrule::stranger": _rs("oldrule", "stranger", fire_count=1,
                                      fire_count_24h=1, fires_window=[NOW - 300])}
    out = _ns(rules, seen)
    assert len(out) == 1
    assert "stranger" in out[0]["summary"]
    assert out[0]["evidence"]["rule_first_seen_iso"]


# --- detect_persistent_active -------------------------------------------------

def test_persistent_active_fires_after_hours():
    rules = {"r::moc3": _rs("r", "moc3", currently_active=True,
                            last_fired_ts=NOW - 7200, last_detail="backoff mult=60")}
    out = detect_persistent_active(_state(rules), [], NOW, HOST)
    assert len(out) == 1
    assert out[0]["kind"] == "persistent_active"
    assert out[0]["evidence"]["active_for_s"] == 7200
    assert "moc3" in out[0]["summary"]


def test_persistent_active_skips_recent_and_inactive():
    rules = {
        "r::a": _rs("r", "a", currently_active=True, last_fired_ts=NOW - 60),  # too recent
        "r::b": _rs("r", "b", currently_active=False, last_fired_ts=NOW - 999999),  # not active
    }
    out = detect_persistent_active(_state(rules), [], NOW, HOST)
    assert out == []


# --- detect_escalation_rollup -------------------------------------------------

def test_escalation_rollup_groups_by_rule_subject():
    esc = {"rule": "boom", "subject": "moc1", "detail": "peer down", "note": "chase"}
    hist = [{"ts": NOW - i * 100, "iso": f"i{i}", "rule_id": "boom", "subject": "moc1",
             "transition": "edge_up", "outcome": {"extras": {"escalation": esc}}}
            for i in range(3)]
    out = detect_escalation_rollup(_state({}), hist, NOW, HOST)
    assert len(out) == 1
    assert out[0]["evidence"]["count"] == 3
    assert out[0]["confidence"] == "high"


def test_escalation_rollup_ignores_outside_window():
    esc = {"rule": "boom", "subject": "moc1", "detail": "d", "note": ""}
    hist = [{"ts": NOW - 999999, "iso": "old", "rule_id": "boom", "subject": "moc1",
             "transition": "edge_up", "outcome": {"extras": {"escalation": esc}}}]
    out = detect_escalation_rollup(_state({}), hist, NOW, HOST)
    assert out == []


# --- build_dreams (composition + narrative) -----------------------------------

def test_build_dreams_quiet_when_nothing_crosses_threshold():
    narrative, deltas = build_dreams(_state({}), [], NOW)
    assert deltas == []
    assert "nothing to propose" in narrative.lower()
    assert "dream log — TestBox" in narrative


def test_build_dreams_first_person_scientific_voice():
    narrative, _ = build_dreams(_state({}), [], NOW)
    assert "I reviewed" in narrative
    assert "deterministic distillation" in narrative


def test_build_dreams_aggregates_multiple_detectors():
    rules = {
        "flap::s": _rs("flap", "s", fire_count=5, fire_count_24h=5),
        "r::moc3": _rs("r", "moc3", currently_active=True, last_fired_ts=NOW - 7200),
        "r::newbox": _rs("r", "newbox", fire_count=1, fire_count_24h=1,
                         fires_window=[NOW - 500]),
    }
    hist = _flap_history("flap", "s", 5, active=20)
    st = _state(rules)
    # v2 needs durable memory to make a first-ever claim, and a rule older
    # than its birth grace for the claim to be about the SUBJECT.
    st["subjects_seen"] = {"r::settled": NOW - 30 * 86400,
                           "r::newbox": NOW - 500}
    narrative, deltas = build_dreams(st, hist, NOW)
    kinds = {d["kind"] for d in deltas}
    assert {"chronic_flap", "persistent_active", "new_subject"} <= kinds
    assert "Proposed memory-deltas" in narrative


def test_build_dreams_detector_error_is_contained(monkeypatch):
    import mini_dudeai.dreams as dr

    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(dr, "_DETECTORS", (boom,))
    narrative, deltas = build_dreams(_state({}), [], NOW)
    assert any(d["kind"] == "detector_error" for d in deltas)
    assert "kaboom" in deltas[0]["summary"]


# --- write_dreams + dedup + ratification --------------------------------------

def _persistent_state_file(tmp_path):
    rules = {"r::moc3": _rs("r", "moc3", currently_active=True,
                            last_fired_ts=NOW - 7200, last_detail="backoff")}
    sp = tmp_path / "state.json"
    sp.write_text(json.dumps(_state(rules)))
    hp = tmp_path / "history.jsonl"
    hp.write_text("")
    return sp, hp


def test_write_dreams_round_trip(tmp_path):
    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    summary = write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    assert summary["detected"] == 1
    assert summary["appended"] == 1
    assert np_.exists() and "dream log" in np_.read_text()
    lines = [json.loads(l) for l in dp.read_text().splitlines() if l.strip()]
    assert lines[0]["key"] == "persistent_active::r::moc3"
    assert lines[0]["status"] == "proposed"


def test_write_dreams_dedups_unresolved(tmp_path):
    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    s2 = write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW + 86400)
    assert s2["detected"] == 1
    assert s2["appended"] == 0  # same key still proposed -> not re-appended
    assert s2["deduped"] == 1
    lines = [l for l in dp.read_text().splitlines() if l.strip()]
    assert len(lines) == 1


def test_resolve_delta_then_redetect_reproposes(tmp_path):
    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    assert count_pending_deltas(str(dp)) == 1
    ok = resolve_delta(str(dp), "persistent_active::r::moc3", "ratified",
                       note="known-normal gateway box", now_ts=NOW + 10)
    assert ok is True
    assert count_pending_deltas(str(dp)) == 0
    # past the resolve-suppress window, a still-active condition re-proposes
    s2 = write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW + 8 * 86400)
    assert s2["appended"] == 1
    assert count_pending_deltas(str(dp)) == 1


def test_resolved_delta_not_reproposed_within_window(tmp_path):
    """After ratify/reject, the same key is NOT re-proposed by the next pass while
    the signal still detects — prevents the nightly timer resurrecting handled work."""
    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    assert resolve_delta(str(dp), "persistent_active::r::moc3", "ratified", now_ts=NOW + 10)
    # next pass shortly after: signal still present (moc3 still active) but resolved recently
    s2 = write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW + 3600)
    assert s2["appended"] == 0
    assert s2["deduped"] == 1
    assert count_pending_deltas(str(dp)) == 0


def test_resolved_delta_resurfaces_after_window(tmp_path):
    """Past the suppress window, a still-detecting condition re-surfaces (it's
    genuinely persistent, so worth another look)."""
    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    resolve_delta(str(dp), "persistent_active::r::moc3", "rejected", now_ts=NOW + 10)
    # 8 days later (> 7d default suppress window) — re-propose
    s2 = write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW + 8 * 86400)
    assert s2["appended"] == 1
    assert count_pending_deltas(str(dp)) == 1


def test_resolve_delta_rejects_bad_status(tmp_path):
    dp = tmp_path / "deltas.jsonl"
    dp.write_text(json.dumps({"key": "k", "status": "proposed"}) + "\n")
    try:
        resolve_delta(str(dp), "k", "maybe")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_resolve_delta_returns_false_when_no_match(tmp_path):
    dp = tmp_path / "deltas.jsonl"
    dp.write_text(json.dumps({"key": "k", "status": "proposed"}) + "\n")
    assert resolve_delta(str(dp), "nonexistent", "ratified") is False


def test_count_pending_deltas_ignores_resolved(tmp_path):
    dp = tmp_path / "deltas.jsonl"
    dp.write_text(
        json.dumps({"key": "a", "status": "proposed"}) + "\n"
        + json.dumps({"key": "b", "status": "ratified"}) + "\n"
        + json.dumps({"key": "c", "status": "rejected"}) + "\n")
    assert count_pending_deltas(str(dp)) == 1


def test_write_dreams_tolerates_missing_files(tmp_path):
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    summary = write_dreams(str(tmp_path / "nope.json"), str(tmp_path / "nope.jsonl"),
                           str(dp), str(np_), now_ts=NOW)
    assert summary["detected"] == 0
    assert np_.exists()


# --- deltas-file rotation (B3 risk #3: unbounded append-only growth) -----------

def test_write_dreams_rotates_oversized_deltas_file(tmp_path, monkeypatch):
    """An oversized memory-deltas file is trimmed under its cap before the next
    append, the newest proposal lands, and the file stays valid JSONL — without
    breaking the dedup/tail readers (the on-disk format is unchanged)."""
    from mini_dudeai import dreams as dreams_mod

    # tiny cap so a modest pre-existing file is "over"
    monkeypatch.setattr(dreams_mod, "DEFAULT_DELTAS_MAX_BYTES", 4_000)

    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"

    # seed many OLD resolved deltas (resolved long ago so they won't be re-proposed
    # and won't block the fresh persistent_active key) — they only exist to bloat.
    with open(dp, "w") as f:
        for i in range(400):
            f.write(json.dumps({
                "key": f"old::{i}", "status": "rejected",
                "resolved_ts": NOW - 10 * 86400, "ts": NOW - 11 * 86400,
                "summary": "x" * 40,
            }) + "\n")
    assert dp.stat().st_size > 4_000

    summary = write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    assert summary["appended"] == 1            # the fresh persistent_active proposal
    assert dp.stat().st_size <= 4_000          # bounded now

    lines = [l for l in dp.read_text().splitlines() if l.strip()]
    keys = [json.loads(l)["key"] for l in lines]   # every line still valid JSON
    # the just-written proposal survived rotation
    assert "persistent_active::r::moc3" in keys
    # oldest bloat entries were dropped (newest-kept contract)
    assert "old::0" not in keys


def test_write_dreams_under_cap_deltas_untouched(tmp_path):
    """A small deltas file is not rotated — second pass simply dedups, file grows
    only by genuinely new lines (no spurious rotation churn)."""
    sp, hp = _persistent_state_file(tmp_path)
    dp = tmp_path / "deltas.jsonl"
    np_ = tmp_path / "dreams.md"
    write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW)
    body_after_first = dp.read_bytes()
    # same still-proposed key -> deduped, nothing appended, file unchanged
    write_dreams(str(sp), str(hp), str(dp), str(np_), now_ts=NOW + 60)
    assert dp.read_bytes() == body_after_first


# --- brief integration --------------------------------------------------------

def test_brief_surfaces_pending_deltas():
    out = build_brief({"last_tick_ts": NOW, "host": HOST, "rules": {}}, [], NOW,
                      pending_deltas=3)
    assert "3 memory-delta(s) await ratification" in out
    assert "mini_dudeai_dreams.md" in out
    assert "Quiet" not in out  # pending deltas means not quiet


def test_write_brief_reads_pending_deltas(tmp_path):
    sp = tmp_path / "state.json"
    sp.write_text(json.dumps({"last_tick_ts": NOW, "host": HOST, "rules": {}}))
    hp = tmp_path / "history.jsonl"
    hp.write_text("")
    dp = tmp_path / "mini_dudeai_memory_deltas.jsonl"
    dp.write_text(json.dumps({"key": "persistent_active::r::moc3",
                              "status": "proposed"}) + "\n")
    text = write_brief(str(sp), str(hp), str(tmp_path / "brief.md"), now_ts=NOW,
                       deltas_path=str(dp))
    assert "1 memory-delta(s) await ratification" in text


# ---------------------------------------------------------------------------
# CLI (mini_dudeai.dreams.main) — the cloud-session resolve path as a clean
# command, so a headless cadence session never needs `python3 -c`.
# ---------------------------------------------------------------------------

from mini_dudeai.dreams import main as dreams_main


def _deltas_file(tmp_path, *rows):
    dp = tmp_path / "deltas.jsonl"
    dp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return dp


def test_cli_list_proposed(tmp_path, capsys):
    dp = _deltas_file(
        tmp_path,
        {"key": "k.alpha", "status": "proposed"},
        {"key": "k.beta", "status": "proposed"},
        {"key": "k.done", "status": "ratified"},
    )
    rc = dreams_main(["--list-proposed", "--path", str(dp)])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines() == ["k.alpha", "k.beta"]  # sorted, resolved excluded


def test_cli_list_proposed_empty(tmp_path, capsys):
    dp = _deltas_file(tmp_path, {"key": "k.done", "status": "rejected"})
    rc = dreams_main(["--list-proposed", "--path", str(dp)])
    assert rc == 0
    assert capsys.readouterr().out == ""


def test_cli_resolve_ratify(tmp_path, capsys):
    dp = _deltas_file(tmp_path, {"key": "k.alpha", "status": "proposed"})
    rc = dreams_main(["--resolve", "k.alpha", "--status", "ratified",
                      "--path", str(dp), "--note", "verified live"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "resolved: k.alpha -> ratified" in out
    # File reflects the resolution.
    rows = [json.loads(l) for l in dp.read_text().splitlines() if l.strip()]
    assert rows[0]["status"] == "ratified"
    assert rows[0]["resolved_note"] == "verified live"
    assert count_pending_deltas(str(dp)) == 0


def test_cli_resolve_reject(tmp_path, capsys):
    dp = _deltas_file(tmp_path, {"key": "k.alpha", "status": "proposed"})
    rc = dreams_main(["--resolve", "k.alpha", "--status", "rejected", "--path", str(dp)])
    assert rc == 0
    rows = [json.loads(l) for l in dp.read_text().splitlines() if l.strip()]
    assert rows[0]["status"] == "rejected"


def test_cli_resolve_unknown_key_is_not_found(tmp_path, capsys):
    dp = _deltas_file(tmp_path, {"key": "k.alpha", "status": "proposed"})
    rc = dreams_main(["--resolve", "k.nope", "--status", "ratified", "--path", str(dp)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "not found" in err
    # The real proposed delta is untouched.
    assert count_pending_deltas(str(dp)) == 1


def test_cli_resolve_requires_status(tmp_path, capsys):
    dp = _deltas_file(tmp_path, {"key": "k.alpha", "status": "proposed"})
    rc = dreams_main(["--resolve", "k.alpha", "--path", str(dp)])
    err = capsys.readouterr().err
    assert rc == 2
    assert "--status is required" in err


def test_cli_resolve_bad_status_rejected_by_argparse(tmp_path):
    dp = _deltas_file(tmp_path, {"key": "k.alpha", "status": "proposed"})
    # argparse choices= enforces valid status → SystemExit(2)
    try:
        dreams_main(["--resolve", "k.alpha", "--status", "maybe", "--path", str(dp)])
        assert False, "expected SystemExit"
    except SystemExit as e:
        assert e.code == 2


def test_cli_requires_an_action(tmp_path):
    # Neither --resolve nor --list-proposed → mutually-exclusive group required.
    try:
        dreams_main(["--path", str(tmp_path / "d.jsonl")])
        assert False, "expected SystemExit"
    except SystemExit as e:
        assert e.code == 2


# ---------------------------------------------------------- track record


def test_track_record_counts_latest_status_per_key(tmp_path):
    from mini_dudeai.dreams import proposal_track_record
    dp = _deltas_file(
        tmp_path,
        {"key": "a", "status": "proposed"},   # superseded by the next row
        {"key": "a", "status": "rejected"},
        {"key": "b", "status": "ratified"},
        {"key": "c", "status": "proposed"},
    )
    tr = proposal_track_record(str(dp))
    assert (tr["proposed"], tr["ratified"], tr["rejected"]) == (1, 1, 1)
    # ROW counts ride alongside: key "a" was judged once, and both of its rows
    # existed, so rows_rejected counts the row while rejected counts the key.
    assert tr["rows_rejected"] == 1 and tr["rows_ratified"] == 1
    assert tr["reproposed_keys"] == 1          # "a" appears twice


def test_track_record_missing_file_is_all_zero(tmp_path):
    from mini_dudeai.dreams import proposal_track_record
    tr = proposal_track_record(str(tmp_path / "nope.jsonl"))
    assert tr == {"proposed": 0, "ratified": 0, "rejected": 0, "withdrawn": 0,
                  "rows_ratified": 0, "rows_rejected": 0, "reproposed_keys": 0}


# --- rejection-reason taxonomy (WS-C: make low ratification diagnosable) -------

def test_resolve_delta_records_reason(tmp_path):
    dp = _deltas_file(tmp_path, {"key": "k", "status": "proposed"})
    assert resolve_delta(str(dp), "k", "rejected", reason="noisy_detector",
                         now_ts=NOW) is True
    rows = [json.loads(l) for l in dp.read_text().splitlines() if l.strip()]
    assert rows[-1]["status"] == "rejected"
    assert rows[-1]["resolved_reason"] == "noisy_detector"


def test_resolve_delta_reason_omitted_leaves_no_key(tmp_path):
    # Backward-compat: no reason given → no resolved_reason field (absence is absence).
    dp = _deltas_file(tmp_path, {"key": "k", "status": "proposed"})
    resolve_delta(str(dp), "k", "rejected", now_ts=NOW)
    rows = [json.loads(l) for l in dp.read_text().splitlines() if l.strip()]
    assert "resolved_reason" not in rows[-1]


def test_rejection_histogram_counts_by_reason(tmp_path):
    from mini_dudeai.dreams import rejection_reason_histogram
    dp = _deltas_file(
        tmp_path,
        {"key": "a", "status": "rejected", "resolved_reason": "noisy_detector"},
        {"key": "b", "status": "rejected", "resolved_reason": "noisy_detector"},
        {"key": "c", "status": "rejected", "resolved_reason": "known_benign"},
        {"key": "d", "status": "rejected"},          # no reason → 'unspecified'
        {"key": "e", "status": "ratified"},          # ignored
        {"key": "f", "status": "proposed"},          # ignored
    )
    assert rejection_reason_histogram(str(dp)) == {
        "noisy_detector": 2, "known_benign": 1, "unspecified": 1}


def test_rejection_histogram_uses_latest_status_per_key(tmp_path):
    # A key first rejected then (a later row) ratified must NOT count as rejected.
    from mini_dudeai.dreams import rejection_reason_histogram
    dp = _deltas_file(
        tmp_path,
        {"key": "a", "status": "rejected", "resolved_reason": "noisy_detector"},
        {"key": "a", "status": "ratified"},          # supersedes → not a rejection
    )
    assert rejection_reason_histogram(str(dp)) == {}


def test_rejection_histogram_missing_file_is_empty(tmp_path):
    from mini_dudeai.dreams import rejection_reason_histogram
    assert rejection_reason_histogram(str(tmp_path / "nope.jsonl")) == {}


def test_cli_resolve_reject_with_reason(tmp_path, capsys):
    dp = _deltas_file(tmp_path, {"key": "k.noise", "status": "proposed"})
    rc = dreams_main(["--path", str(dp), "--resolve", "k.noise",
                      "--status", "rejected", "--reason", "known_benign"])
    assert rc == 0
    rows = [json.loads(l) for l in dp.read_text().splitlines() if l.strip()]
    assert rows[-1]["resolved_reason"] == "known_benign"


class TestTrackRecordRowsVsKeys:
    """2026-08-09: the brief's ratio looked like it disagreed with its own
    source file by half — 17/97 rendered while the deltas file held 37
    ratified + 149 rejected = 186 rows. Nothing was broken: keys answer "how
    many distinct FINDINGS did I get right", rows answer "how many PROPOSALS
    did a human have to judge", and both were correct under one label. The
    gap between them is re-proposal churn — a key resurfaces once
    DEFAULT_RESOLVE_SUPPRESS_S expires and the condition still detects.
    """

    def test_a_repeatedly_reproposed_key_counts_once_by_key_and_n_by_row(self, tmp_path):
        from mini_dudeai.dreams import proposal_track_record
        rows = []
        for _ in range(5):                       # same finding, judged 5 times
            rows.append({"key": "same", "status": "proposed"})
            rows.append({"key": "same", "status": "rejected"})
        rows.append({"key": "other", "status": "ratified"})
        tr = proposal_track_record(str(_deltas_file(tmp_path, *rows)))
        assert (tr["ratified"], tr["rejected"]) == (1, 1)        # findings
        assert (tr["rows_ratified"], tr["rows_rejected"]) == (1, 5)  # proposals
        assert tr["reproposed_keys"] == 1

    def test_no_churn_means_the_two_views_agree(self, tmp_path):
        from mini_dudeai.dreams import proposal_track_record
        tr = proposal_track_record(str(_deltas_file(
            tmp_path,
            {"key": "a", "status": "rejected"},
            {"key": "b", "status": "ratified"})))
        assert tr["rejected"] == tr["rows_rejected"] == 1
        assert tr["ratified"] == tr["rows_ratified"] == 1
        assert tr["reproposed_keys"] == 0

    def test_brief_renders_the_row_view_only_when_it_differs(self, tmp_path):
        from mini_dudeai.brief import build_brief
        churn = {"proposed": 0, "ratified": 1, "rejected": 1,
                 "rows_ratified": 1, "rows_rejected": 5, "reproposed_keys": 1}
        txt = build_brief({}, [], NOW, delta_track_record=churn)
        assert "distinct findings ratified" in txt
        assert "1/6 PROPOSALS judged" in txt and "churn, not disagreement" in txt

        quiet = {"proposed": 0, "ratified": 1, "rejected": 1,
                 "rows_ratified": 1, "rows_rejected": 1, "reproposed_keys": 0}
        txt2 = build_brief({}, [], NOW, delta_track_record=quiet)
        assert "PROPOSALS judged" not in txt2      # no churn, no second line


class TestRejectionReasonNoteOnly:
    """`unspecified` used to mean two different things, and the brief printed
    the merged number as if it meant the worse one. Measured on the live
    ledger: 49 rejected keys carried no structured reason and ZERO of those
    lacked a written note — every rejection had a stated reason; only the
    machine-readable field was missing.
    """

    def test_a_written_note_is_note_only_not_unspecified(self, tmp_path):
        from mini_dudeai.dreams import rejection_reason_histogram
        h = rejection_reason_histogram(str(_deltas_file(
            tmp_path,
            {"key": "a", "status": "rejected",
             "resolved_note": "verified live: expected fleet member"})))
        assert h == {"note_only": 1}

    def test_nothing_recorded_at_all_is_still_unspecified(self, tmp_path):
        """The word keeps its meaning — and now it means it."""
        from mini_dudeai.dreams import rejection_reason_histogram
        h = rejection_reason_histogram(str(_deltas_file(
            tmp_path, {"key": "a", "status": "rejected"})))
        assert h == {"unspecified": 1}

    def test_whitespace_note_is_not_a_reason(self, tmp_path):
        from mini_dudeai.dreams import rejection_reason_histogram
        h = rejection_reason_histogram(str(_deltas_file(
            tmp_path, {"key": "a", "status": "rejected",
                       "resolved_note": "   ", "resolved_reason": "  "})))
        assert h == {"unspecified": 1}

    def test_structured_reason_still_wins(self, tmp_path):
        from mini_dudeai.dreams import rejection_reason_histogram
        h = rejection_reason_histogram(str(_deltas_file(
            tmp_path, {"key": "a", "status": "rejected",
                       "resolved_reason": "known_benign",
                       "resolved_note": "also has a note"})))
        assert h == {"known_benign": 1}

    def test_brief_explains_note_only_inline(self, tmp_path):
        from mini_dudeai.brief import build_brief
        txt = build_brief({}, [], NOW,
                          delta_track_record={"proposed": 0, "ratified": 1,
                                              "rejected": 3},
                          rejection_reasons={"note_only": 3})
        assert "note_only" in txt
        assert "WRITTEN in the delta's resolved_note" in txt


# --- _known_fleet_subjects: the membership registries --------------------------
# 2026-09-07. `fleet_hosts` resolves only on the MANAGER — it was absent on all
# nine fleet boxes, so this leg returned readable=False with 3 self-names and
# every membership suppression was inert (a box proposed "first-ever sighting" of
# its own declared, running meshtasticd.service). The /etc/hosts fleet block is
# the registry that IS on every box. Both registries are injected here so no
# verdict depends on the box running the suite (feedback_tests_must_pin_ambient_state):
# hosts_path= for the block, and an authoritative MESHFORGE_FLEET_HOSTS override
# pointed at a nonexistent path to hold fleet_hosts deterministically ABSENT.

_BLOCK = """\
127.0.0.1	localhost
127.0.1.1	testbox
# BEGIN meshforge fleet (generated by scripts/gen_fleet_hosts.py)
10.0.0.1	boxa.mf.internal boxa
10.0.0.2	boxb.mf.internal boxb    # via ip_fallback
# END meshforge fleet
10.0.0.99	handadded.example
"""


def _known(tmp_path, monkeypatch, hosts_text=None, fleet_hosts=None):
    """(known, readable) with BOTH registries pinned."""
    from mini_dudeai.dreams import _known_fleet_subjects
    if fleet_hosts is None:
        monkeypatch.setenv("MESHFORGE_FLEET_HOSTS", str(tmp_path / "nope"))
    else:
        f = tmp_path / "fleet_hosts"
        f.write_text(fleet_hosts, encoding="utf-8")
        monkeypatch.setenv("MESHFORGE_FLEET_HOSTS", str(f))
    hp = tmp_path / "hosts"
    hp.write_text(hosts_text if hosts_text is not None else "", encoding="utf-8")
    return _known_fleet_subjects(hosts_path=str(hp))


def test_hosts_block_supplies_membership_when_fleet_hosts_is_absent(tmp_path, monkeypatch):
    """THE fix. With no fleet_hosts anywhere, the block alone must make the
    fleet known — this is the exact state all nine fleet boxes were in."""
    known, readable = _known(tmp_path, monkeypatch, _BLOCK)
    assert readable is True
    for name in ("boxa", "boxa.mf.internal", "boxb", "boxb.mf.internal",
                 "meshforge-boxa", "meshforge-boxb", "10.0.0.1", "10.0.0.2"):
        assert name in known, name


def test_hosts_block_only_the_delimited_block_counts(tmp_path, monkeypatch):
    """Parsing the whole file would make localhost and any hand-added entry a
    fleet member. Widening what is 'expected' is the one direction a membership
    registry must never fail in."""
    known, _ = _known(tmp_path, monkeypatch, _BLOCK)
    assert "localhost" not in known
    assert "handadded.example" not in known
    assert "10.0.0.99" not in known


def test_torn_hosts_block_knows_nothing(tmp_path, monkeypatch):
    """BEGIN without END = damaged artifact. The safe read is to know LESS, not
    to guess more — so it must not go readable off a torn block."""
    torn = _BLOCK.replace("# END meshforge fleet\n", "")
    known, readable = _known(tmp_path, monkeypatch, torn)
    assert readable is False
    assert "boxa" not in known


def test_neither_registry_FAILS_OPEN(tmp_path, monkeypatch):
    """Not knowing what is expected must never be spoken as 'nothing is
    expected': readable stays False so every subject remains proposable."""
    known, readable = _known(tmp_path, monkeypatch, "127.0.0.1 localhost\n")
    assert readable is False
    assert "boxa" not in known


def test_fleet_hosts_registry_still_wins_on_the_manager(tmp_path, monkeypatch):
    """Registry 1 is not replaced by registry 2 — a manager with fleet_hosts and
    no block still knows its fleet."""
    known, readable = _known(tmp_path, monkeypatch, "127.0.0.1 localhost\n",
                             fleet_hosts="boxa\nboxb  # comment\n")
    assert readable is True
    assert {"boxa", "boxb", "meshforge-boxa", "meshforge-boxb"} <= known


def test_block_delimiters_are_shared_with_the_writer():
    """Two consumers, ONE constant (honest_failure_modes #5): gen_fleet_hosts
    WRITES the block and this leg PARSES it. A silent drift here would leave
    every reader quietly finding no block at all."""
    import importlib.util
    from utils import fleet_hosts as fh
    spec = importlib.util.spec_from_file_location(
        "_gen_fleet_hosts",
        os.path.join(os.path.dirname(__file__), "..", "scripts", "gen_fleet_hosts.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.BEGIN == fh.HOSTS_BLOCK_BEGIN
    assert mod.END == fh.HOSTS_BLOCK_END
    assert mod.DEFAULT_DOMAIN == fh.DEFAULT_DOMAIN


def test_address_shaped_name_does_not_teach_a_digit_label(tmp_path, monkeypatch):
    """A block entry whose NAME field is itself an address must not make the
    first octet an expected member: learning "10" (and "meshforge-10") would
    suppress any real subject that merely shares that string. Widening what
    counts as known is the one direction this must never fail in."""
    hosts = ("# BEGIN meshforge fleet (generated by scripts/gen_fleet_hosts.py)\n"
             "10.0.0.1\t10.0.0.1\n"
             "# END meshforge fleet\n")
    known, readable = _known(tmp_path, monkeypatch, hosts)
    assert readable is True
    assert "10.0.0.1" in known           # the address itself is a real peer id
    assert "10" not in known
    assert "meshforge-10" not in known


# --- r7f F8: an UNREADABLE fleet_hosts leaves a witness ----------------------
# r7e #2 made the shared resolver raise FleetHostsUnreadable; this module's
# `except Exception: pass` turned that into "registry 1 said nothing" — the
# same value as "no fleet_hosts on this box" (every member box, by design).
# Still FAILS OPEN (more proposals, never fewer), but now it SAYS so.

import pytest  # noqa: E402

_BLIND = "fleet host list /x/fleet_hosts is unreadable (permission denied)"


def _known_ex(tmp_path, monkeypatch, fleet_hosts_path, hosts_text=""):
    from mini_dudeai.dreams import _known_fleet_subjects_ex
    monkeypatch.setenv("MESHFORGE_FLEET_HOSTS", str(fleet_hosts_path))
    monkeypatch.delenv("FLEET_HOSTS", raising=False)
    hp = tmp_path / "hosts"
    hp.write_text(hosts_text, encoding="utf-8")
    return _known_fleet_subjects_ex(hosts_path=str(hp))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_unreadable_fleet_hosts_is_named_not_swallowed(tmp_path, monkeypatch):
    f = tmp_path / "fleet_hosts"
    f.write_text("boxa\n")
    f.chmod(0)
    try:
        known, readable, blind = _known_ex(tmp_path, monkeypatch, f, _BLOCK)
    finally:
        f.chmod(0o600)
    assert blind and str(f) in blind and "unreadable" in blind
    assert readable is True            # the /etc/hosts block still answered
    assert "boxa" in known             # ... from the block, fail-open intact


def test_absent_fleet_hosts_is_not_a_witness(tmp_path, monkeypatch):
    """Absent BY DESIGN on every member box: silence, never a page."""
    _, _, blind = _known_ex(tmp_path, monkeypatch, tmp_path / "nope", _BLOCK)
    assert blind is None


def test_two_value_api_is_unchanged(tmp_path, monkeypatch):
    known, readable = _known(tmp_path, monkeypatch, _BLOCK)
    assert readable is True and "boxa" in known


def test_blind_registry_emits_a_detector_witness_even_with_no_memory():
    """The witness must not depend on there being a new subject to propose."""
    st = _state({})
    out = detect_new_subject(st, [], NOW, HOST,
                             known_fn=lambda: (set(), False, _BLIND))
    assert len(out) == 1
    d = out[0]
    assert d["kind"] == "detector_error"
    assert d["key"] == "detector_error::detect_new_subject::fleet_hosts_unreadable"
    assert _BLIND in d["summary"] and d["evidence"]["error"] == _BLIND
    assert "permission" in d["proposed_action"].lower()


def test_new_subject_evidence_carries_the_blindness():
    out = _ns({"r::meshforge-boxa": _rs("r", "meshforge-boxa", fire_count=1,
                                        fire_count_24h=1, fires_window=[NOW - 100])},
              _seen(r__settled=NOW - 30 * 86400,
                    **{"r__meshforge-boxa": NOW - 100}),
              known=(set(), False, _BLIND))
    kinds = sorted(d["kind"] for d in out)
    assert kinds == ["detector_error", "new_subject"]
    ns = next(d for d in out if d["kind"] == "new_subject")
    assert ns["evidence"]["fleet_hosts_unreadable"] == _BLIND


def test_readable_registry_adds_no_witness_and_evidence_says_none():
    out = _ns({"r::newbox": _rs("r", "newbox", fire_count=1, fire_count_24h=1,
                                fires_window=[NOW - 100])},
              _seen(r__settled=NOW - 30 * 86400, r__newbox=NOW - 100),
              known=({"boxa"}, True, None))
    assert [d["kind"] for d in out] == ["new_subject"]
    assert out[0]["evidence"]["fleet_hosts_unreadable"] is None


# --- withdrawal: a proposal nobody reviewed, about something long gone --------
# 2026-12-24: 75 proposals sat on 8 boxes, the oldest three weeks; none of their
# conditions was still active. Only one box has a scheduled reviewer, and nothing
# ever aged out. Never HIDE a finding (several accepted ones were already clear
# when reviewed): propose it, look again on seven nights, then withdraw it.

class TestWithdrawQuietProposals:
    DAY = 86400.0
    KEY = "escalation::r_any::moc"
    RULES = {"rules": [
        {"id": "r_any", "match": {"kind": "signal_class", "class": "r"}},
        # Fed by a class its own name does not start with, as two seed rules are.
        {"id": "loud_any", "match": {"kind": "signal_class", "class": "quiet_cls"}},
        {"id": "r::x_any", "match": {"kind": "signal_class", "class": "rx"}},
    ]}

    @pytest.fixture(autouse=True)
    def _files(self, tmp_path):
        self.d = tmp_path
        self.deltas = tmp_path / "d.jsonl"
        (tmp_path / "rules.json").write_text(json.dumps(self.RULES))
        self.propose(self.KEY)

    def propose(self, key, raw_before="", **over):
        row = {"ts": NOW, "key": key, "status": "proposed", **over}
        self.deltas.write_text(raw_before + json.dumps(row) + "\n")

    def night(self, n, rules=(), history=(), rules_path="rules.json", **state):
        now = NOW + n * self.DAY
        st = {**_state(rules or {}), "rules": rules if rules is None else dict(rules),
              "rule_count": 3, "error_count": 0,
              "last_tick_ts": now - 20, **state}
        (self.d / "s.json").write_text(json.dumps(st))
        (self.d / "h.jsonl").write_text(
            "".join(json.dumps(h) + "\n" for h in history))
        return write_dreams(
            str(self.d / "s.json"), str(self.d / "h.jsonl"), str(self.deltas),
            str(self.d / "n.md"), now_ts=now,
            rules_path=str(self.d / rules_path) if rules_path else None)

    def row(self):
        return [json.loads(l) for l in self.deltas.read_text().splitlines()
                if l.startswith("{")][-1]

    def test_withdrawn_on_the_seventh_quiet_night_not_the_sixth(self):
        for n in range(1, 7):
            assert self.night(n)["withdrawn"] == 0
        assert self.row()["status"] == "proposed"
        assert self.night(7)["withdrawn"] == 1
        r = self.row()
        assert r["status"] == "withdrawn" and "7 nightly looks" in r["resolved_note"]
        assert r["resolved_ts"] == NOW + 7 * self.DAY
        assert count_pending_deltas(str(self.deltas)) == 0

    def test_hourly_passes_are_one_look_a_night(self):
        for h in range(1, 48):
            self.night(h / 24)
        assert self.row()["quiet_looks"] == 2

    def test_a_clock_step_is_one_look_not_a_week(self):
        self.night(60)
        assert self.row()["quiet_looks"] == 1

    def test_a_clock_going_backwards_counts_nothing(self):
        for i in range(12):
            self.night(-i / 1000)
        assert self.row()["status"] == "proposed" and not self.row().get("quiet_looks")
        self.night(1)
        assert self.row()["quiet_looks"] == 1

    def test_a_rule_that_names_no_class_waits_while_any_detector_is_blind(self):
        (self.d / "rules.json").write_text(json.dumps(
            {"rules": [{"id": "r_any", "match": {"kind": "signal_class"}}]}))
        self.night(1, rules={"b": _rs("detector_blind_any", "zz", currently_active=True)})
        assert "quiet_looks" not in self.row()
        self.night(2)
        assert self.row()["quiet_looks"] == 1

    def test_a_key_two_rules_could_own_waits_for_a_person(self):
        (self.d / "rules.json").write_text(json.dumps(
            {"rules": [{"id": "r", "match": {}}, {"id": "r::x", "match": {}}]}))
        self.propose("escalation::r::x::moc")
        self.night(1)
        assert "quiet_looks" not in self.row()

    def test_a_verdict_is_refused_not_lost_when_the_file_is_locked(
            self, monkeypatch, capsys):
        import fcntl
        from mini_dudeai.dreams import main
        monkeypatch.setattr("mini_dudeai.history._LOCK_RETRY_DELAY_S", 0)
        before = self.deltas.read_text()
        with open(str(self.deltas) + ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            rc = main(["--path", str(self.deltas), "--resolve", self.KEY,
                       "--status", "ratified"])
        assert rc == 2 and "run it again" in capsys.readouterr().err
        assert self.deltas.read_text() == before

    def test_the_cadence_backoff_hash_ignores_the_look_count(self):
        """A stuck set must look the same tomorrow, or its backoff is skipped."""
        import re
        import subprocess
        src = (Path(__file__).parent.parent / "scripts/mini_cadence_launch.sh").read_text()
        expr = re.search(r"sed -E '([^']*quiet_look[^']*)'", src).group(1)

        def strip():
            return subprocess.run(["sed", "-E", expr], input=self.deltas.read_text(),
                                  capture_output=True, text=True, timeout=10).stdout
        first = strip()
        self.night(1)
        assert "quiet_looks" in self.deltas.read_text() and strip() == first

    def test_a_blind_week_counts_nothing(self):
        for blind in ({"error_count": 1}, {"error_count": None},
                      {"last_tick_ts": NOW}, {"last_tick_ts": None},
                      {"last_tick_ts": True}, {"last_tick_ts": NOW * 2},
                      {"rule_count": 0}, {"rules": None},
                      {"rules_path": None}, {"rules_path": "absent.json"}):
            for n in range(1, 10):
                self.night(n, **blind)
            assert "quiet_looks" not in self.row(), blind

    def test_one_seeing_night_after_a_blind_week_is_one_look(self):
        for n in range(1, 9):
            self.night(n, error_count=1)
        self.night(9)
        assert self.row()["quiet_looks"] == 1

    @pytest.mark.parametrize("live", [{"currently_active": True},
                                      {"pending_since_ts": NOW}])
    def test_a_condition_that_is_there_starts_the_count_over(self, live):
        for n in range(1, 7):
            self.night(n)
        self.night(7, rules={"x": {**_rs("r_any", "moc"), **live}})
        assert self.row()["quiet_looks"] == 0
        self.night(8)
        assert self.row()["quiet_looks"] == 1

    @pytest.mark.parametrize("seen", ["state", "history"])
    def test_a_sighting_between_two_looks_starts_the_count_over(self, seen):
        for n in range(1, 7):
            self.night(n)
        ts = NOW + 6.5 * self.DAY
        if seen == "state":
            self.night(7, rules={"x": _rs("r_any", "moc", last_fired_ts=ts)})
        else:
            self.night(7, history=[{"ts": ts, "rule_id": "r_any", "subject": "moc",
                                    "transition": "edge_down_suppressed"}])
        assert self.row()["quiet_looks"] == 0

    @pytest.mark.parametrize("flag", [{"currently_active": True},
                                      {"pending_since_ts": NOW}])
    def test_a_blind_detector_holds_the_rules_it_feeds_and_no_others(self, flag):
        blind = {"b": {**_rs("detector_blind_any", "quiet_cls"), **flag}}
        self.propose("escalation::loud_any::cron")
        self.night(1, rules=blind)
        assert "quiet_looks" not in self.row()
        self.propose(self.KEY)
        self.night(1, rules=blind)
        assert self.row()["quiet_looks"] == 1

    def test_keys_mini_cannot_read_wait_for_a_person(self):
        for key in ("detector_error::x", "novel::r_any::moc",
                    "escalation::retired_any::moc", "escalation"):
            self.propose(key)
            self.night(1)
            assert "quiet_looks" not in self.row(), key

    def test_a_rule_id_or_subject_with_colons_is_matched_whole(self):
        self.propose("escalation::r::x_any::a::b")
        self.night(1, rules={"x": _rs("r::x_any", "a::b", currently_active=True)})
        assert self.row()["quiet_looks"] == 0
        self.night(2)
        assert self.row()["quiet_looks"] == 1

    def test_a_verdict_is_never_touched_nor_any_other_line(self):
        before = (json.dumps({"key": self.KEY, "ts": 1, "status": "ratified"})
                  + '\n{"key": "k",  "status": "rejected"}\nnot json\n[1]\n')
        self.propose(self.KEY, raw_before=before.replace("[1]\n", ""))
        for n in range(1, 8):
            self.night(n)
        assert self.row()["status"] == "withdrawn"
        assert self.deltas.read_text().startswith(before.replace("[1]\n", ""))

    def test_a_proposal_without_a_date_is_left_alone(self):
        self.propose(self.KEY, ts=None)
        assert self.night(1)["withdraw_error"] is None
        assert "quiet_looks" not in self.row()

    def test_a_locked_file_is_left_and_said_so(self, monkeypatch):
        import fcntl
        monkeypatch.setattr("mini_dudeai.history._LOCK_RETRY_DELAY_S", 0)
        before = self.deltas.read_text()
        with open(str(self.deltas) + ".lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            s = self.night(1)
        assert "locked" in s["withdraw_error"]
        assert self.deltas.read_text() == before

    @pytest.mark.parametrize("who", ["withdraw", "resolve"])
    def test_both_rewriters_hold_the_lock_while_they_write(self, who, monkeypatch):
        import fcntl
        from mini_dudeai import dreams
        real, held = dreams.atomic_write_text, []

        def spy(path, text):
            if path == str(self.deltas):
                with open(path + ".lock", "w") as f:
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held.append(False)
                    except OSError:
                        held.append(True)
            return real(path, text)

        monkeypatch.setattr(dreams, "atomic_write_text", spy)
        if who == "withdraw":
            self.night(1)
        else:
            assert resolve_delta(str(self.deltas), self.KEY, "rejected")
        assert held == [True]

    def test_it_comes_back_at_once_if_the_condition_does(self):
        self.propose("persistent_active::r_any::moc")
        for n in range(1, 8):
            self.night(n)
        s = self.night(7.1, rules={"x": _rs("r_any", "moc", currently_active=True,
                                            last_fired_ts=NOW + 7 * self.DAY)})
        assert s["appended"] == 1 and count_pending_deltas(str(self.deltas)) == 1

    def test_the_brief_says_no_one_judged_them(self):
        from mini_dudeai.dreams import proposal_track_record
        for n in range(1, 8):
            self.night(n)
        tr = proposal_track_record(str(self.deltas))
        assert tr["withdrawn"] == 1 and tr["rejected"] == 0
        text = build_brief(_state({}), [], NOW, delta_track_record=tr)
        assert "1 withdrawn unreviewed" in text

    def test_the_dream_command_hands_over_its_rules_file(self):
        """Without rules_path nothing is ever counted, and nothing would say so."""
        import inspect
        from mini_dudeai import daemon
        assert "rules_path=engine.rules_path" in inspect.getsource(daemon.main)
