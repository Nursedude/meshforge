"""Honest-signal guard suite (Issues #74-#77, TUI audit 2026-06-08).

The TUI must not show a hardcoded success for an action whose result was never
checked ("the app works and does not fail silently / produce false info"). This
file is the regression home for that class as the multi-session burn-down
proceeds:

  * TestApplyConfigRestartReturnChecked — no handler discards
    apply_config_and_restart()'s (ok, msg) (the MF020 contract).
  * TestRnsRestartReturnChecked — rns_interfaces.py binds stop/start_service()
    so a failed rnsd restart can't read as success (S3 item 1).
  * TestPortConflictVerifyBeforeDone — diagnose_rns_port_conflict() verifies the
    shared instance is up before printing "Done." (S3 item 2).
  * TestReportActionHelper — the shared confirm-or-honest dialog primitive.
  * TestMF020LintRule — the lint rule fires on the bad shape, stays quiet on
    the honest one and outside the handler tree.
  * TestSdrMockProvenance / TestChannelPskProvenance / TestTrafficDemoProvenance
    — S6 fabricated-data labeling: simulated/demo output must carry visible
    provenance (MOCK-MODE banner, honest PSK classification, SAMPLE-DATA note)
    so a HAM never reads np.random noise as real RF and a security audit never
    sees a false encryption verdict.
  * TestSwallowedErrorTailS7 — S7 false-clean swallowed-error tail: a failed
    read in a status surface must render "(status unavailable: …)" not vanish,
    and the RNS health probe must not hardcode the shared-instance name.

Future sessions widen this (the *_service / cfg.save() clusters) — add their
guards here. The S6/S7 guards skip gracefully when a handler file is absent so
the suite ports cleanly to MeshAnchor's divergent tree.
"""
import os
import re
import sys
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HANDLERS_DIR = REPO_ROOT / "src" / "launcher_tui" / "handlers"

# src/launcher_tui on path for `from handler_protocol import TUIContext`
# (conftest also does this; belt-and-suspenders so the file runs standalone).
sys.path.insert(0, str(REPO_ROOT / "src" / "launcher_tui"))
sys.path.insert(0, str(REPO_ROOT / "src"))

# scripts/lint.py is not packaged — import it by file path (mirrors
# tests/test_lint_mf017.py).
_lint_path = REPO_ROOT / "scripts" / "lint.py"
_spec = importlib.util.spec_from_file_location("lint", _lint_path)
lint = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lint)


# Statement-start call (return discarded). Mirrors the MF020 regex in lint.py.
_BARE_APPLY = re.compile(r'^_?apply_config_and_restart\s*\(')

# Statement-start service-control call (return discarded). Scoped per-file, not
# handler-wide: ~10 handler sites legitimately fire-and-forget a stop before a
# checked start, and others belong to later burn-down slices.
_BARE_SVC = re.compile(r'^(?:stop|start|restart)_service\s*\(')


class TestApplyConfigRestartReturnChecked:
    """apply_config_and_restart() returns (success, msg) precisely so callers
    surface a failed restart. A bare-statement call drops it and shows a
    hardcoded "restarted" even when the daemon stayed down (#74-#77)."""

    def test_no_bare_apply_config_and_restart_in_handlers(self):
        violations = []
        for root, _dirs, files in os.walk(HANDLERS_DIR):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                fp = Path(root) / fn
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    for n, line in enumerate(f, 1):
                        s = line.strip()
                        if s.startswith("#"):
                            continue
                        if _BARE_APPLY.match(s):
                            rel = fp.relative_to(REPO_ROOT)
                            violations.append(f"{rel}:{n}")
        assert not violations, (
            "apply_config_and_restart() return discarded (MF020 / honest-signal "
            "#74-#77) — bind 'ok, msg = ...' and surface restart failure:\n  "
            + "\n  ".join(violations)
        )


class TestRnsRestartReturnChecked:
    """S3 item 1 (#74-#77): rns_interfaces._fix_rns_ownership restarts rnsd after
    a permission fix. The stop/start_service returns must be bound so a daemon
    left stopped never reads "rnsd restarted" (mirrors rns_monitor.py:149-153).
    Scoped to rns_interfaces.py — the broad *_service sweep is later slices."""

    def test_no_bare_service_control_in_rns_interfaces(self):
        fp = HANDLERS_DIR / "rns_interfaces.py"
        violations = []
        with open(fp, encoding="utf-8", errors="ignore") as f:
            for n, line in enumerate(f, 1):
                s = line.strip()
                if s.startswith("#"):
                    continue
                if _BARE_SVC.match(s):
                    violations.append(f"rns_interfaces.py:{n}: {s}")
        assert not violations, (
            "stop/start_service() return discarded in rns_interfaces.py "
            "(honest-signal #74-#77) — bind 'ok, msg = ...' and gate the "
            "'restarted' message on the start result:\n  "
            + "\n  ".join(violations)
        )


class TestPortConflictVerifyBeforeDone:
    """S3 item 2 (#74-#77): _rns_diagnostics_engine.diagnose_rns_port_conflict()
    must confirm rnsd actually claimed the shared instance
    (handler._wait_for_rns_shared_instance) before printing 'Done.' — starting
    rnsd != resolving the port conflict, and the discarded start_service() return
    hid a failed start. Behavioral (not a source scan: line 459's sibling
    stop_service is a legitimate stop-then-pkill path)."""

    def _run(self, monkeypatch, capsys, *, start_ok, instance_up):
        import handlers._rns_diagnostics_engine as eng
        # Isolate side effects: replace the module's subprocess/time refs so the
        # real pkill never fires and sleeps are no-ops (real modules untouched).
        monkeypatch.setattr(eng, "subprocess", MagicMock())
        monkeypatch.setattr(eng, "time", MagicMock())
        monkeypatch.setattr(eng, "start_service", lambda name: (start_ok, "boom"))
        handler = MagicMock()
        handler._check_lxmf_app_conflict.return_value = "NomadNet"
        handler.ctx.dialog.yesno.return_value = True
        handler._wait_for_rns_shared_instance.return_value = instance_up
        eng.diagnose_rns_port_conflict(handler)
        return capsys.readouterr().out, handler

    def test_done_only_when_instance_verified(self, monkeypatch, capsys):
        out, _ = self._run(monkeypatch, capsys, start_ok=True, instance_up=True)
        assert "Done." in out

    def test_no_done_when_instance_never_up(self, monkeypatch, capsys):
        out, _ = self._run(monkeypatch, capsys, start_ok=True, instance_up=False)
        assert "Done." not in out
        assert "NOT available" in out

    def test_no_done_and_no_verify_when_start_fails(self, monkeypatch, capsys):
        out, handler = self._run(monkeypatch, capsys, start_ok=False, instance_up=True)
        assert "Done." not in out
        assert "FAILED to start rnsd" in out
        # Never started → never claim to have verified.
        handler._wait_for_rns_shared_instance.assert_not_called()


class TestReportActionHelper:
    """TUIContext.report_action — the shared confirm-or-honest dialog primitive."""

    def _ctx(self):
        from handler_protocol import TUIContext
        return TUIContext(dialog=MagicMock())

    def test_success_shows_success_dialog_and_returns_true(self):
        ctx = self._ctx()
        assert ctx.report_action(True, "Applied", "did it") is True
        ctx.dialog.msgbox.assert_called_once_with("Applied", "did it")

    def test_failure_shows_failure_dialog_and_returns_false(self):
        ctx = self._ctx()
        assert ctx.report_action(False, "Applied", "did it", "Restart Failed", "nope") is False
        ctx.dialog.msgbox.assert_called_once_with("Restart Failed", "nope")

    def test_failure_default_title_and_body(self):
        ctx = self._ctx()
        ctx.report_action(False, "Applied", "did it")
        title, body = ctx.dialog.msgbox.call_args[0]
        assert title == "Action Failed"
        assert "did not complete" in body

    def test_truthiness_is_coerced_to_bool(self):
        ctx = self._ctx()
        # a (False, msg)[0]-style falsy value still routes to the failure dialog
        assert ctx.report_action(0, "Applied", "did it") is False
        assert ctx.report_action(1, "Applied", "did it") is True


class TestMF020LintRule:
    """The MF020 lint rule: fire on a discarded apply_config_and_restart() in a
    TUI handler, stay quiet on the honest bound form and outside the handler tree."""

    def _handler_file(self, tmp_path: Path, body: str) -> Path:
        d = tmp_path / "src" / "launcher_tui" / "handlers"
        d.mkdir(parents=True)
        fp = d / "fake_handler.py"
        fp.write_text(body)
        return fp

    def _mf020(self, issues):
        return [i for i in issues if i.code == "MF020"]

    def test_fires_on_bare_call(self, tmp_path):
        fp = self._handler_file(
            tmp_path,
            "def go(self):\n    apply_config_and_restart('meshtasticd')\n",
        )
        issues = lint.MeshForgeLinter().lint_file(str(fp))
        assert self._mf020(issues), "MF020 should fire on a discarded apply_config_and_restart()"

    def test_fires_on_aliased_bare_call(self, tmp_path):
        fp = self._handler_file(
            tmp_path,
            "def go(self):\n    _apply_config_and_restart('meshtasticd')\n",
        )
        assert self._mf020(lint.MeshForgeLinter().lint_file(str(fp)))

    def test_quiet_when_result_is_bound(self, tmp_path):
        fp = self._handler_file(
            tmp_path,
            "def go(self):\n    ok, msg = apply_config_and_restart('meshtasticd')\n"
            "    self.ctx.report_action(ok, 'A', 'b', 'C', msg)\n",
        )
        assert not self._mf020(lint.MeshForgeLinter().lint_file(str(fp)))

    def test_quiet_outside_handler_tree(self, tmp_path):
        # Same bare call, but not under launcher_tui/handlers/ — out of scope.
        d = tmp_path / "src" / "utils"
        d.mkdir(parents=True)
        fp = d / "elsewhere.py"
        fp.write_text("def go():\n    apply_config_and_restart('meshtasticd')\n")
        assert not self._mf020(lint.MeshForgeLinter().lint_file(str(fp)))


# --- S6: fabricated-data provenance (mock/demo paths must be labeled) ---

SDR_HANDLER = HANDLERS_DIR / "sdr.py"
CHANNEL_HANDLER = HANDLERS_DIR / "channel_config.py"
TRAFFIC_HANDLER = HANDLERS_DIR / "traffic_inspector.py"


class _FakeBackend:
    def __init__(self, name):
        self.name = name


class _FakeRF:
    """Minimal stand-in for RFAwareness: only .backend.name is read by the banner."""
    def __init__(self, name):
        self.backend = _FakeBackend(name)


class TestSdrMockProvenance:
    """S6 (#74-#77): in the MOCK backend every SDR measurement is np.random noise
    (utils.rf_awareness.MockSDR.receive_samples). Each measurement surface must
    carry a provenance banner so a HAM never reads simulated dBm as real RF."""

    def _cls(self):
        if not SDR_HANDLER.exists():
            pytest.skip("sdr.py not present in this repo")
        from handlers.sdr import SDRHandler
        return SDRHandler

    def test_banner_fires_in_mock_backend(self):
        banner = self._cls()._mock_banner(_FakeRF("MOCK"))
        assert "MOCK MODE" in banner and "SIMULATED" in banner

    @pytest.mark.parametrize("present,expect", [
        (True, "An Airspy IS attached"),
        (False, "No Airspy is attached"),
        (None, "could not be read (UNKNOWN)"),
    ])
    def test_banner_says_why_and_what_is_on_the_bus(self, monkeypatch, present, expect):
        """2026-09-24: on moc5 the banner said "(no SDR hardware)" beside a
        live Airspy — the mock is caused by the LIBRARY (SoapySDR absent),
        not the hardware. The banner now names the reason and the bus."""
        import handlers.sdr as sdr_mod
        monkeypatch.setattr(sdr_mod, "_airspy_on_usb", lambda: present)
        banner = self._cls()._mock_banner(_FakeRF("MOCK"))
        assert expect in banner
        assert "Why: " in banner and "SoapySDR" in banner
        assert "no SDR hardware" not in banner
        assert "NOT real RF" in banner

    def test_airspy_probe_reads_the_bus_or_says_unknown(self, tmp_path, monkeypatch):
        import handlers.sdr as sdr_mod
        dev = tmp_path / "1-1.3"
        dev.mkdir()
        (dev / "idVendor").write_text("1d50\n")
        (dev / "idProduct").write_text("60a1\n")
        real_path = sdr_mod.Path
        monkeypatch.setattr(sdr_mod, "Path", lambda p: tmp_path if p == "/sys/bus/usb/devices" else real_path(p))
        assert sdr_mod._airspy_on_usb() is True
        (dev / "idProduct").write_text("0001\n")
        assert sdr_mod._airspy_on_usb() is False
        monkeypatch.setattr(sdr_mod, "Path", lambda p: tmp_path / "missing" if p == "/sys/bus/usb/devices" else real_path(p))
        assert sdr_mod._airspy_on_usb() is None

    def test_banner_silent_on_real_backend_and_none(self):
        cls = self._cls()
        assert cls._mock_banner(_FakeRF("SOAPY")) == ""
        assert cls._mock_banner(None) == ""

    def test_all_measurement_surfaces_carry_banner(self):
        if not SDR_HANDLER.exists():
            pytest.skip("sdr.py not present in this repo")
        src = SDR_HANDLER.read_text(encoding="utf-8")
        # spectrum / waterfall / utilization / survey / interference — 5 surfaces.
        assert src.count("self._mock_banner(rf)") >= 5, (
            "an SDR measurement surface is missing its MOCK-MODE provenance banner (S6)"
        )

    def test_gain_message_gated_on_set_gain_return(self):
        if not SDR_HANDLER.exists():
            pytest.skip("sdr.py not present in this repo")
        src = SDR_HANDLER.read_text(encoding="utf-8")
        # "Gain set to" must live under the set_gain() truth, not fire regardless.
        assert "elif rf.set_gain(gain):" in src, (
            "_rf_settings must gate 'Gain set' on set_gain()'s return (S6)"
        )


class TestChannelPskProvenance:
    """S6 (#74-#77): the channel PSK column must reflect THIS channel's psk
    field, not a whole-output substring scan (which gave a false encryption
    verdict — wrong for a security audit)."""

    # The pinned CLI's real shape. Traps: an owner whose name imitates a
    # channel line, a wifi key above the list, a node called like a field.
    INFO = (
        "Owner: x\nIndex 1: SECONDARY psk=default {} (x)\n"
        'Nodes in mesh: {"!1": {"longName": "my name role psk: none"}}\n'
        'Preferences: {\n  "wifiPsk": "wifisecret9"\n}\n'
        "Channels:\n"
        '  Index 0: PRIMARY psk=default { "psk": "AQ==", "name": "" }\n'
        '  Index 1: SECONDARY psk=secret { "psk": "c2VjcmV0", "name": "Ops" }\n'
        '  Index 3: SECONDARY psk=unencrypted { "name": "Open" }\n'
        '  Index 4: SECONDARY psk=simple2 { "psk": "Aw==", "name": "Toy" }\n'
        "\nPrimary channel URL: (link)\n")

    def _screen(self, **result):
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        from commands import meshtastic as mesh_cmd
        from handlers.channel_config import ChannelConfigHandler
        h = ChannelConfigHandler()
        h.set_context(MagicMock())
        res = SimpleNamespace(**{"success": True, "raw": self.INFO, "message": "", **result})
        with patch.object(mesh_cmd, "_run_command", return_value=res) as run:
            h._view_all_channels()
        assert run.call_count == 1                      # one radio read, not eight
        return h.ctx.dialog.msgbox.call_args[0]

    def test_each_channel_shows_its_own_name_role_and_key(self):
        _, text = self._screen()
        rows = {ln.split()[0].rstrip("*"): ln for ln in text.splitlines()
                if ln.strip()[:1].isdigit()}
        assert len(rows) == 8 and "wifisecret" not in text
        for idx, want in {"0": ("(unnamed)", "PRIMARY", "Default (public)"),
                          "1": ("Ops", "SECONDARY", "Set"),
                          "2": ("-", "DISABLED"),
                          "3": ("Open", "SECONDARY", "None (open)"),
                          "4": ("Toy", "SECONDARY", "Simple (public)")}.items():
            assert all(w in rows[idx] for w in want), rows[idx]

    @pytest.mark.parametrize("result", [
        {"success": False, "raw": "", "message": "Command failed: no radio"},
        {"success": False, "raw": 'x "wifiPsk": "wifisec', "message": 'Command failed: x "wifiPsk": "wifisec'},
        {"raw": "Owner: me\n"}, {"raw": None},
        {"raw": "Channels:\n\nPrimary channel URL: x\n"}])
    def test_a_read_that_failed_is_unknown_not_eight_disabled_channels(self, result):
        title, text = self._screen(**result)
        assert "UNKNOWN" in title and "DISABLED" not in text and "wifisec" not in text

    def test_an_unknown_key_word_is_a_question_mark(self):
        from utils.meshtastic_info import psk_label
        assert [psk_label(w) for w in ("", None, "hunter2", "simple")] == ["?"] * 4

    def test_no_whole_output_substring_idiom(self):
        if not CHANNEL_HANDLER.exists():
            pytest.skip("channel_config.py not present in this repo")
        src = CHANNEL_HANDLER.read_text(encoding="utf-8")
        assert "'none' not in raw.lower()" not in src, (
            "channel PSK must not be derived from a whole-output substring scan "
            "(false encryption verdict — S6)"
        )


class TestTrafficDemoProvenance:
    """S6 (#74-#77): the HTML path view falls back to demo hops with fabricated
    SNR/RSSI when no real paths exist. The final 'generated' dialog must label
    that as sample data, not just the dismissable prompt."""

    def test_demo_path_labels_final_dialog(self):
        if not TRAFFIC_HANDLER.exists():
            pytest.skip("traffic_inspector.py not present in this repo")
        src = TRAFFIC_HANDLER.read_text(encoding="utf-8")
        assert "used_demo" in src and "SAMPLE DATA" in src, (
            "demo path visualization must carry a SAMPLE DATA provenance note "
            "into the final dialog (S6)"
        )


# --- S7: false-clean swallowed-error tail (status reads must not vanish) ---

GATEWAY_HANDLER = HANDLERS_DIR / "gateway.py"
MESHCORE_HANDLER = HANDLERS_DIR / "meshcore.py"
UPDATES_HANDLER = HANDLERS_DIR / "updates.py"
NOMADNET_HANDLER = HANDLERS_DIR / "nomadnet.py"
NOMADNET_CHECKS = HANDLERS_DIR / "_nomadnet_rns_checks.py"


def _src_or_skip(fp: Path) -> str:
    if not fp.exists():
        pytest.skip(f"{fp.name} not present in this repo")
    return fp.read_text(encoding="utf-8")


class TestSwallowedErrorTailS7:
    """S7 (#74-#77): the last Thread-1 slice. A failed read in a status surface
    must render '(status unavailable: …)' rather than silently vanish (an empty
    section reads as 'all clear'); and the RNS pre-launch health probe must not
    hardcode the shared-instance socket name. Static source guards (zero-FP,
    skip-if-absent so they port to MeshAnchor's divergent tree)."""

    def test_gateway_breaker_read_failure_surfaces(self):
        src = _src_or_skip(GATEWAY_HANDLER)
        assert "CIRCUIT BREAKERS: (status unavailable" in src, (
            "a failed circuit-breaker read must render '(status unavailable: …)' "
            "in _show_gateway_status, not an empty section that reads as "
            "'no open breakers' (S7)"
        )

    def test_meshcore_subtitle_distinguishes_read_failure(self):
        src = _src_or_skip(MESHCORE_HANDLER)
        assert "MeshCore: status unavailable" in src, (
            "_meshcore_status_line must not let a config-read failure masquerade "
            "as the neutral 'feature unavailable' subtitle (S7)"
        )

    def test_updates_service_step_failure_surfaces(self):
        src = _src_or_skip(UPDATES_HANDLER)
        # 2026-07-10 self-update redesign: the unit-file step returns
        # (ok, detail) into the per-step completion report — a failure becomes
        # a [FAIL] line in the dialog instead of an inline "(service update
        # error:" note. Pin the new mechanism.
        assert "_refresh_service_files" in src and "unit-file refresh error" in src, (
            "the unit-file refresh step must surface an unexpected failure into "
            "the per-step completion report, not pass so the update reads clean (S7)"
        )

    def test_nomadnet_storage_prep_failure_surfaced(self):
        src = _src_or_skip(NOMADNET_HANDLER)
        assert "_rns_storage_prep_warning" in src and "Storage perms not fixed" in src, (
            "a swallowed /etc/reticulum/storage perms-fix failure must reach the "
            "NomadNet launch surface (drift/permission risk), not just a log (S7)"
        )

    def test_nomadnet_rns_probe_is_instance_aware(self):
        src = _src_or_skip(NOMADNET_CHECKS)
        assert "_probe_shared_instance_connect" in src, (
            "the RNS health probe must use the canonical instance-aware helper (S7)"
        )
        assert "rns/default" not in src, (
            "the RNS health probe must not hardcode the 'default' shared-instance "
            "socket — a non-default box gets a false health verdict (#72 class, S7)"
        )


# --- S8 M1/M2: meshcore config.save() must gate the success dialog (shared) ---

class TestMeshcoreSaveGatedM12:
    """S8 M1/M2 (#74-#77): _meshcore_configure / _meshcore_toggle call
    GatewayConfig.save(), which returns False on a failed write (never raises),
    so the 'Saved'/'enabled' dialog must gate on the bool — it had fired even
    when nothing persisted. Shared with MeshAnchor (the meshcore slice of the
    deferred GatewayConfig/SettingsManager .save() sweep)."""

    def test_meshcore_save_dialogs_gate_on_bool(self):
        src = _src_or_skip(MESHCORE_HANDLER)
        assert src.count("saved = config.save()") >= 2, (
            "_meshcore_configure and _meshcore_toggle must bind config.save()'s "
            "bool and branch on it, not fire 'Saved' unconditionally (S8 M1/M2)"
        )
        assert "Save Failed" in src, (
            "a failed meshcore config write must surface a 'Save Failed' dialog (S8)"
        )


# --- S8 L3: uptime_percent surface honesty (shared with MeshAnchor) ---

ACTIVE_HEALTH_PROBE = REPO_ROOT / "src" / "utils" / "active_health_probe.py"


class TestUptimePercentSurfaceL3:
    """S8 L3 (#74-#77): a never-checked service must not report 0.0% uptime — a
    fabricated value for 'no data'. get_status() emits None instead (the property
    keeps 0.0 for the Prometheus gauge). Shared with MeshAnchor."""

    def test_uptime_percent_none_when_never_checked(self):
        src = _src_or_skip(ACTIVE_HEALTH_PROBE)
        assert "if state.total_checks else None" in src, (
            "active_health_probe get_status must emit uptime_percent=None (not 0.0) "
            "for a never-checked service (S8 L3)"
        )


# --- Gate self-review: lookahead rules must use THIS line's offset ---

class TestLinterLineOffsetContext20260709:
    """2026-07-09 frontier review of the gates themselves. The lookahead/
    lookback rules (MF001/MF004/MF009/MF010) resolved a line's position via
    content.find(line) — the FIRST textual occurrence. Because lines like
    `time.sleep(1)` and `result = subprocess.run(` repeat across a file, a
    real violation on a LATER duplicate line was judged against an EARLIER
    twin's context and silently passed. lint_file now threads the true
    per-line offset; these pin that a duplicate-line violation is caught."""

    def _lint(self, tmp_path, body):
        d = tmp_path / "src" / "monitoring"
        d.mkdir(parents=True)
        fp = d / "dupe_lines.py"
        fp.write_text(body)
        return lint.MeshForgeLinter().lint_file(str(fp))

    def test_mf010_caught_on_second_identical_sleep(self, tmp_path):
        """A benign `time.sleep(1)` in a helper, then a BYTE-IDENTICAL one
        (same indentation) inside a daemon `_poll_loop` — the loop violation
        must fire even though the earlier twin resolves to a non-daemon def.
        Identical indentation is what makes the two lines textually equal and
        exercises the content.find(line) defect."""
        body = (
            "import time\n"
            "class C:\n"
            "    def helper(self):\n"
            "        time.sleep(1)\n"      # benign — enclosing def not a loop
            "    def _poll_loop(self):\n"
            "        time.sleep(1)\n"      # VIOLATION — byte-identical line
        )
        mf010 = [i for i in self._lint(tmp_path, body) if i.code == "MF010"]
        assert len(mf010) == 1, f"expected the loop sleep flagged, got {mf010}"
        assert mf010[0].line == 6

    def test_mf004_caught_on_second_identical_subprocess(self, tmp_path):
        """First `subprocess.run(cmd)` has a timeout on its continuation line;
        an identical-first-line call later has NONE. The later one must fire
        (its context is its own, not the earlier twin's)."""
        body = (
            "import subprocess\n"
            "def a(cmd):\n"
            "    result = subprocess.run(\n"
            "        cmd, timeout=5)\n"
            "def b(cmd):\n"
            "    result = subprocess.run(\n"   # identical first line
            "        cmd)\n"                    # NO timeout — VIOLATION
        )
        mf004 = [i for i in self._lint(tmp_path, body) if i.code == "MF004"]
        assert len(mf004) == 1, f"expected the untimed call flagged, got {mf004}"
        assert mf004[0].line == 6
