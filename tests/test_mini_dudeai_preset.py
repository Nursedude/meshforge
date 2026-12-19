"""Fleet preset tests — verify the wiring matches today's ~/mini_dudeai.py."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest

from mini_dudeai.presets.meshforge_fleet import build_engine, _watchdog_extractor


def test_fleet_preset_requires_ntfy_topic(tmp_path, monkeypatch):
    monkeypatch.delenv("MINI_DUDEAI_NTFY_TOPIC", raising=False)
    with pytest.raises(ValueError, match="ntfy_topic"):
        build_engine(home=str(tmp_path))


def test_fleet_preset_wires_expected_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    engine = build_engine(
        home=str(tmp_path),
        watchdog_path=str(tmp_path / "watchdog.json"),
        federator_url="http://127.0.0.1:1/nope",
        digest_path=str(tmp_path / "digest.md"),
    )
    source_names = [getattr(s, "name", "?") for s in engine.sources]
    assert "watchdog" in source_names
    assert "federation" in source_names
    assert "digest" in source_names
    assert "boot_health" in source_names


def test_fleet_preset_wires_expected_actions(tmp_path, monkeypatch):
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    engine = build_engine(home=str(tmp_path))
    assert set(engine.actions.keys()) == {
        "ntfy", "annotate_digest", "propose_escalation", "none",
    }


def test_fleet_preset_candidate_path(tmp_path, monkeypatch):
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    engine = build_engine(home=str(tmp_path))
    assert engine.candidate_path.endswith(".candidate")
    assert engine.rules_path + ".candidate" == engine.candidate_path


def test_watchdog_extractor_reads_class_key():
    """Regression: on-disk watchdog.json uses key 'class' (signal_to_dict), not
    'cls'. Reading 'cls' silently disabled every signal_class rule."""
    # exact on-disk shape from utils.watchdog_probes.signal_to_dict
    data = {"signals": [{
        "class": "tracer_peer_unreachable", "subject": "primary-box",
        "severity": "wedge", "detail": "3 consecutive failed tracer fires",
        "first_seen": 1780039930.0,
        "extra": {"leading_fail": 3, "tier": "persistent"},
    }]}
    out = _watchdog_extractor(data)
    assert len(out) == 1
    assert out[0]["class"] == "tracer_peer_unreachable"  # NOT "unknown"
    assert out[0]["subject"] == "primary-box"
    assert out[0]["severity"] == "wedge"


def test_watchdog_extractor_legacy_cls_fallback():
    out = _watchdog_extractor({"signals": [{"cls": "main_thread_wedge", "subject": "x"}]})
    assert out[0]["class"] == "main_thread_wedge"


def test_gateway_mode_disables_federation_and_digest(tmp_path, monkeypatch):
    """Gateway boxes (no :5000, no digest) wire watchdog-only — no per-tick
    source_error noise from an unreachable federator / missing digest.
    boot_health stays: a hard reset is fleet-relevant on gateways too
    (unexpected-reboot wiring, 2026-06-06)."""
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    engine = build_engine(
        home=str(tmp_path),
        watchdog_path=str(tmp_path / "watchdog.json"),
        enable_federation=False,
        enable_digest=False,
    )
    names = [getattr(s, "name", "?") for s in engine.sources]
    # watchdog_coverage is the SAME file's coverage block, projected for
    # detector blindness (T1, 2026-07-26) — it rides the watchdog gate, so a
    # box with no watchdog gets neither. watchdog_findings (12-19, decision
    # (d)) is the third projection of that file: observe-only findings.
    assert names == ["watchdog", "watchdog_coverage", "watchdog_findings",
                     "wan_path", "boot_health"]


def test_source_gating_via_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    monkeypatch.setenv("MINI_DUDEAI_ENABLE_FEDERATION", "0")
    monkeypatch.setenv("MINI_DUDEAI_ENABLE_DIGEST", "0")
    engine = build_engine(home=str(tmp_path), watchdog_path=str(tmp_path / "w.json"))
    assert [getattr(s, "name", "?") for s in engine.sources] == [
        "watchdog", "watchdog_coverage", "watchdog_findings", "wan_path", "boot_health"]


def test_watchdog_wired_by_default(tmp_path, monkeypatch):
    """The watchdog source needs NO opt-in — every MeshForge box gets it, so
    the source_error_watchdog dead-watchdog rule keeps its feed."""
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    engine = build_engine(
        home=str(tmp_path),
        watchdog_path=str(tmp_path / "w.json"),
        enable_federation=False,
        enable_digest=False,
    )
    assert "watchdog" in [getattr(s, "name", "?") for s in engine.sources]


def test_watchdog_env_gate_off_for_no_mf_watchdog_box(tmp_path, monkeypatch):
    """MINI_DUDEAI_ENABLE_WATCHDOG=0 — the MeshAnchor-only box class: no MF
    watchdog exists there by DESIGN, so the source must not be wired (else
    source_error_watchdog pages forever and src_errors pins at 1). Declared
    absent ≠ unobservable ≠ error (meshanchor-server enrollment, 2026-07-14)."""
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    monkeypatch.setenv("MINI_DUDEAI_ENABLE_WATCHDOG", "0")
    engine = build_engine(
        home=str(tmp_path),
        watchdog_path=str(tmp_path / "w.json"),
        enable_federation=False,
        enable_digest=False,
    )
    names = [getattr(s, "name", "?") for s in engine.sources]
    assert "watchdog" not in names
    assert "boot_health" in names    # reboot detection stays — fleet-relevant everywhere


# === boot_health wiring (unexpected-reboot, 2026-06-06) ============


def test_boot_health_wired_by_default_with_ssot_paths(tmp_path, monkeypatch):
    """BootHealthSource defaults ON for every box, and the clean_exit_path is
    a single source of truth: the SAME path feeds the source (reader) and the
    engine (writer-on-graceful-stop). A path mismatch silently breaks the
    whole mechanism — every planned reboot would page as a crash."""
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    engine = build_engine(
        home=str(tmp_path),
        watchdog_path=str(tmp_path / "watchdog.json"),
        enable_federation=False,
        enable_digest=False,
    )
    bh = next(s for s in engine.sources if getattr(s, "name", "") == "boot_health")
    home = str(tmp_path)
    assert bh.clean_exit_path == os.path.join(home, "mini_dudeai_clean_exit")
    assert engine.clean_exit_path == bh.clean_exit_path          # the SSOT pairing
    assert bh.state_path == os.path.join(home, "mini_dudeai_state.json")
    assert bh.assessment_path == os.path.join(home, "mini_dudeai_boot_assessment.json")
    assert bh.power_log_path == os.path.join(home, "power_history.log")


def test_boot_health_env_gate_off(tmp_path, monkeypatch):
    monkeypatch.setenv("MINI_DUDEAI_NTFY_TOPIC", "test-topic")
    monkeypatch.setenv("MINI_DUDEAI_ENABLE_BOOT_HEALTH", "0")
    engine = build_engine(
        home=str(tmp_path),
        watchdog_path=str(tmp_path / "w.json"),
        enable_federation=False,
        enable_digest=False,
    )
    names = [getattr(s, "name", "?") for s in engine.sources]
    assert "boot_health" not in names
    assert engine.clean_exit_path is None    # gate covers writer AND reader


# ------------------------------------------------- preset auto-resolution

def test_resolve_preset_name_passthrough():
    from mini_dudeai.daemon import _resolve_preset_name
    assert _resolve_preset_name("standalone") == "standalone"
    assert _resolve_preset_name("meshforge_fleet") == "meshforge_fleet"
    assert _resolve_preset_name("my.dotted.preset") == "my.dotted.preset"


def test_resolve_preset_auto_follows_fleet_declaration(tmp_path, monkeypatch):
    """--preset auto reads the SAME fleet_hosts SSOT the membership wizard
    writes: hosts declared -> fleet preset, none -> standalone."""
    from mini_dudeai.daemon import _resolve_preset_name
    hosts = tmp_path / "fleet_hosts"
    hosts.write_text("boxa\nboxb\n")
    monkeypatch.setenv("MESHFORGE_FLEET_HOSTS", str(hosts))
    assert _resolve_preset_name("auto") == "meshforge_fleet"


def test_resolve_preset_auto_standalone_when_no_declaration(tmp_path, monkeypatch):
    """No declaration -> standalone, PROVIDED standalone can actually start.

    Amended 2026-09-12. The original contract was purely "declaration drives
    the preset", and this test pinned it without setting a NATS server -- which
    is the configuration standalone raises on. On moc5's rebuild that combination
    (fleet_hosts is manager-side, so member boxes declare nothing; no NATS bus)
    resolved to standalone on every start and systemd crashlooped it forever.
    The contract now has a viability gate: auto will not choose a preset it can
    prove cannot start. The declaration still drives the choice -- this test
    supplies the NATS server standalone requires, so it pins the ORIGINAL intent
    on a box where standalone is actually viable. The no-NATS branch is pinned in
    test_mini_preset_auto_resolution.py.
    """
    from mini_dudeai.daemon import _resolve_preset_name
    monkeypatch.setenv("MESHFORGE_FLEET_HOSTS", str(tmp_path / "absent"))
    monkeypatch.setenv("MINI_DUDEAI_NATS_SERVER", "localhost:4222")
    assert _resolve_preset_name("auto") == "standalone"


def test_fleet_preset_routes_artifact_paths_through_the_adapter():
    """Source tripwire (limits known: a grep pin, not behavior — the behavior
    pins live in test_mini_warmstart / test_mini_dudeai_rollup). The preset
    must resolve brief/state/history via _util.app_artifact_paths, never
    re-hardcode the basenames: independent hardcodes across writer and the
    byte-locked readers are exactly how the MA twin's readers drifted onto
    paths its writer never used (2026-08-11)."""
    import inspect
    from mini_dudeai.presets import meshforge_fleet
    src = inspect.getsource(meshforge_fleet)
    assert "app_artifact_paths" in src
    for literal in ("mini_dudeai_state.json", "mini_dudeai_brief.md",
                    "mini_dudeai_history.jsonl"):
        assert literal not in src, (
            "artifact basename %r re-hardcoded in the preset — route it "
            "through _util.app_artifact_paths" % literal)


def test_watchdog_extractor_says_held_instead_of_presenting_a_stale_detail():
    """Operator, 2026-10-06: keep paging a held signal, never suppress it,
    but the page must SAY it is held. 13:24 that day mini paged
    "1 failing: router_scout(FAIL(1))" off a held signal 17 min after the
    cron had passed, and nothing in the message said the detail was
    last-known."""
    import time as _t
    since = 1_800_000_000.0
    data = {"signals": [{
        "class": "cron_verdict_stale", "subject": "cron", "severity": "degraded",
        "detail": "Cron(s) unhealthy — 1 failing: router_scout(FAIL(1))",
        "first_seen": since - 900,
        "extra": {"unobserved_hold": True, "unobserved_since": since,
                  "verdict_band": "fail"},
    }]}
    out = _watchdog_extractor(data)
    assert out[0]["unobserved_hold"] is True
    stamp = _t.strftime("%Y-%m-%d %H:%M", _t.localtime(since))
    assert out[0]["detail"].startswith(f"HELD since {stamp} (currently unobservable): ")
    assert out[0]["detail"].endswith("router_scout(FAIL(1))")
    assert out[0]["verdict_band"] == "fail"       # the band still rides along


def test_watchdog_extractor_held_without_a_start_still_says_held():
    """Half-rolled fleet: a watchdog older than the stamp still holds."""
    out = _watchdog_extractor({"signals": [{
        "class": "main_thread_wedge", "subject": "x", "detail": "wedged",
        "extra": {"unobserved_hold": True}}]})
    assert out[0]["unobserved_hold"] is True
    assert out[0]["detail"].startswith("HELD (currently unobservable")
    assert out[0]["detail"].endswith(": wedged")


def test_watchdog_extractor_leaves_a_live_signal_alone():
    out = _watchdog_extractor({"signals": [{
        "class": "main_thread_wedge", "subject": "x", "detail": "wedged",
        "extra": {"pid": 4}}]})
    assert "unobserved_hold" not in out[0]
    assert out[0]["detail"] == "wedged"


def test_watchdog_extractor_survives_an_absurd_hold_stamp():
    """Non-author review 2026-10-07: strftime on 1e300 / NaN raised and the
    engine recorded the whole watchdog source as a source_error."""
    for bad in (1e300, float("nan")):
        out = _watchdog_extractor({"signals": [{
            "class": "main_thread_wedge", "subject": "x", "detail": "wedged",
            "extra": {"unobserved_hold": True, "unobserved_since": bad}}]})
        assert out[0]["detail"].startswith("HELD (currently unobservable")
