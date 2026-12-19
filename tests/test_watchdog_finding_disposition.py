"""The ``finding`` disposition (2026-12-19, operator decision (d) of 12-18).

An OBSERVE-ONLY class (``OBSERVE_ONLY_CLASSES``) never builds a Signal — so
before this, the only way it could say "I SAW the fault" was ``indeterminate``,
which every consumer renders as BLIND: /fleet greyed it into the dark bucket
and mini filed it under ``detector_blind``. moc2 + moc3 sat 7 days at 0 nodes
online with the gate's TIMEOUT authenticated, rendered as a blind detector,
and nobody acted (operator: "an observe-only verdict styled as blind reads as
furniture").

``finding`` = the probe RAN, OBSERVED the fault shape, and is not allowed to
page. It is:
  * reserved for OBSERVE_ONLY_CLASSES — any other class noting it is a probe
    bug and records ``indeterminate`` (a paging class must page, not whisper);
  * the WORST rank (a seen fault outranks an unseen leg in worst-wins);
  * never clear-permitting in the tracker (it is not a healthy observation);
  * its own cell + count on /fleet (never dark, never red: red = a Signal);
  * its own mini condition kind ``detector_finding`` with an annotate-only seed
    rule (never ntfy — paging waits for decision (b) + a soak), and NOT a
    ``detector_blind`` condition.
"""

import json
import os
import re

import pytest

from utils import watchdog_probe_core as core
from utils.watchdog_probe_core import (
    OBSERVE_ONLY_CLASSES, collect_dispositions, note_disposition, reset_dispositions)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OO = "meshtasticd_clock_unrated"


@pytest.fixture(autouse=True)
def _fresh():
    reset_dispositions()
    yield
    reset_dispositions()


class TestCore:
    def test_the_clock_class_is_still_observe_only(self):
        assert OO in OBSERVE_ONLY_CLASSES

    def test_an_observe_only_class_records_a_finding(self):
        note_disposition(OO, "finding", reason="saw it")
        assert collect_dispositions()[OO] == {"disp": "finding", "reason": "saw it"}

    def test_a_paging_class_noting_finding_is_a_probe_bug(self):
        cls = "service_inactive"
        assert cls not in OBSERVE_ONLY_CLASSES
        note_disposition(cls, "finding", reason="whisper")
        got = collect_dispositions()[cls]
        assert got["disp"] == "indeterminate"
        assert "probe bug" in got["reason"] and "finding" in got["reason"]

    @pytest.mark.parametrize("before", ["clean", "inert", "indeterminate"])
    def test_finding_is_the_worst_rank(self, before):
        note_disposition(OO, before, reason="x")
        note_disposition(OO, "finding", reason="seen")
        assert collect_dispositions()[OO]["disp"] == "finding"

    @pytest.mark.parametrize("after", ["clean", "inert", "indeterminate"])
    def test_nothing_overrides_a_finding(self, after):
        note_disposition(OO, "finding", reason="seen")
        note_disposition(OO, after, reason="x")
        assert collect_dispositions()[OO] == {"disp": "finding", "reason": "seen"}

    def test_the_rank_table_names_every_noted_disposition(self):
        assert set(core._DISP_RANK) == {"clean", "inert", "indeterminate", "finding"}
        assert core._DISP_RANK["finding"] > core._DISP_RANK["indeterminate"]

    def test_finding_never_permits_a_clear(self):
        from utils import watchdog_tracker as tr
        assert "finding" not in tr._CLEAR_PERMITTING_DISPOSITIONS


class TestFleetTruth:
    def _cov(self, disp, reason="the gate timed out at this start"):
        from utils import fleet_truth as ft
        wd = {"installed": True, "ts": 1.0, "signals": [],
              "coverage": {OO: {"disp": disp, "reason": reason},
                           "service_inactive": {"disp": "clean"}}}
        return ft.merge_coverage(wd, [OO, "service_inactive"])

    def test_a_finding_is_its_own_cell_never_dark(self):
        cov = self._cov("finding")
        cell = cov["classes"][OO]
        assert cell == {"disp": "finding", "reason": "the gate timed out at this start"}
        assert cov["finding"] == 1
        assert cov["dark"] == 0 and cov["red"] == 0 and cov["green"] == 1
        assert cov["total"] == 2

    def test_no_finding_counts_zero(self):
        cov = self._cov("indeterminate")
        assert cov["finding"] == 0 and cov["dark"] == 1

    def test_a_disposition_this_server_does_not_know_is_named(self):
        """hfm #7: a box on newer code reporting a disposition an older map
        server does not know is NAMED, never "pre-coverage" (which says the
        box reported nothing)."""
        cov = self._cov("brand_new_state")
        cell = cov["classes"][OO]
        assert cell["disp"] == "unknown" and "brand_new_state" in cell["reason"]
        assert "pre-coverage" not in cell["reason"]
        assert cov["dark"] == 1


    def test_the_producers_own_unknown_keeps_its_reason(self):
        """Fable r1 I-1: build_coverage emits disp 'unknown' for a class no
        probe noted — the producer's OWN vocabulary, never "this server does
        not know it (redeploy)"."""
        from utils import fleet_truth as ft
        wd = {"installed": True, "ts": 1.0, "signals": [],
              "coverage": {OO: {"disp": "unknown",
                                "reason": "no disposition reported this tick"}}}
        cell = ft.merge_coverage(wd, [OO])["classes"][OO]
        assert cell == {"disp": "unknown", "reason": "no disposition reported this tick"}

    def test_coverage_active_without_a_signal_row_is_named_not_redeploy(self):
        from utils import fleet_truth as ft
        wd = {"installed": True, "ts": 1.0, "signals": [],
              "coverage": {OO: {"disp": "active"}}}
        cell = ft.merge_coverage(wd, [OO])["classes"][OO]
        assert cell["disp"] == "unknown"
        assert "redeploy" not in cell["reason"] and "no signal row" in cell["reason"]


class TestMini:
    def _data(self, disp, reason="the gate timed out"):
        return {"coverage": {OO: {"disp": disp, "reason": reason},
                             "service_inactive": {"disp": "clean"}}}

    def test_a_finding_is_not_a_blind_detector(self):
        from mini_dudeai.presets import meshforge_fleet as mf
        assert mf._coverage_blind_extractor(self._data("finding")) == []

    def test_a_finding_is_its_own_condition(self):
        from mini_dudeai.presets import meshforge_fleet as mf
        out = mf._coverage_finding_extractor(self._data("finding"))
        assert len(out) == 1
        item = out[0]
        assert item["subject"] == OO and item["class"] == OO
        assert item["detail"].startswith("observe-only finding (not paged): ")
        assert "the gate timed out" in item["detail"]

    @pytest.mark.parametrize("disp", ["clean", "inert", "indeterminate", "active", "unknown"])
    def test_only_finding_feeds_the_finding_condition(self, disp):
        from mini_dudeai.presets import meshforge_fleet as mf
        assert mf._coverage_finding_extractor(self._data(disp)) == []

    @pytest.mark.parametrize("data", [None, {}, {"coverage": None}, {"coverage": []},
                                      {"coverage": {OO: "finding"}}])
    def test_a_torn_block_invents_nothing(self, data):
        from mini_dudeai.presets import meshforge_fleet as mf
        assert mf._coverage_finding_extractor(data) == []

    def test_the_preset_wires_the_finding_source(self, monkeypatch):
        from mini_dudeai.presets import meshforge_fleet as mf
        src = open(mf.__file__, encoding="utf-8").read()
        assert re.search(r'kind="detector_finding",\s*extractor=_coverage_finding_extractor',
                         src), "the finding projection must be wired beside the blind one"


SEEDS_WITH_BLIND = ["federator", "fleet_gateway"]


class TestSeedRules:
    @pytest.mark.parametrize("seed", SEEDS_WITH_BLIND)
    def test_every_seed_that_reads_blindness_reads_findings(self, seed):
        path = os.path.join(ROOT, "configs", f"mini_dudeai_rules.{seed}.json")
        doc = json.load(open(path, encoding="utf-8"))
        rules = doc["rules"] if isinstance(doc, dict) else doc
        by_id = {r["id"]: r for r in rules}
        assert "detector_blind_any" in by_id
        r = by_id.get("detector_finding_any")
        assert r is not None, f"{seed}: no detector_finding_any rule"
        assert r["match"] == {"kind": "detector_finding", "subject_glob": "*"}
        # decision (a) NOT chosen: never a page until (b) + a soak
        assert r["action"] == {"kind": "annotate_digest"}
        # grace 0: the probe already judged (a 24 h wait is how 7 days happened)
        assert r["grace_s"] == 0 and r["cooldown_s"] >= 3600
        assert "ntfy" not in json.dumps(r["action"])


class TestFleetPage:
    def test_the_page_renders_a_finding_chip_and_count(self):
        html = open(os.path.join(ROOT, "web", "fleet.html"), encoding="utf-8").read()
        assert ".cls-chip.finding" in html
        assert "disp === 'finding'" in html
        assert "cov.finding" in html
        assert "'<span class=\"cov-seg-finding\" style=\"width:' + pct(f)" in html
