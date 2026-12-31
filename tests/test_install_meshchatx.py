"""Regression guards for ``scripts/install_meshchatx.sh``.

Mirrors the shape of ``test_migrate_map_service.py`` — script-level
contract tests that verify (a) bash-syntax cleanliness, (b) the
canonical structure (modes, placeholders, refuses-loud preconditions),
and (c) the wheel-fetch JSON parser logic in isolation.

Doesn't actually run the installer — that path requires network +
sudo + a real pipx, which belong in field-validation, not unit tests.

Run: python3 -m pytest tests/test_install_meshchatx.py -v
"""

import json
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALLER = REPO_ROOT / "scripts" / "install_meshchatx.sh"
WRAPPER_TEMPLATE = REPO_ROOT / "templates" / "python" / "meshchatx_wrapper.sh"
UNIT_TEMPLATE = REPO_ROOT / "templates" / "systemd" / "meshchatx-user.service"


# ─────────────────────────────────────────────────────────────────
# (a) Syntax + script-shape contract
# ─────────────────────────────────────────────────────────────────


class TestScriptStructure:
    """The installer's structure is the SLA — these assertions guard it."""

    def test_installer_exists(self):
        assert INSTALLER.is_file()
        # Must be executable so operators can `bash …` or `./… ` it.
        assert INSTALLER.stat().st_mode & 0o111, "installer not executable"

    def test_wrapper_template_exists(self):
        assert WRAPPER_TEMPLATE.is_file()
        # Wrapper itself must also be executable — install -m 0755
        # copies the bit through, but we want template-side parity.
        assert WRAPPER_TEMPLATE.stat().st_mode & 0o111, \
            "wrapper template not executable"

    def test_unit_template_exists(self):
        assert UNIT_TEMPLATE.is_file()

    def test_bash_syntax_clean(self):
        proc = subprocess.run(
            ["bash", "-n", str(INSTALLER)],
            capture_output=True, text=True, timeout=10,
        )
        assert proc.returncode == 0, (
            f"bash -n failed:\nstderr:\n{proc.stderr}"
        )

    def test_wrapper_bash_syntax_clean(self):
        proc = subprocess.run(
            ["bash", "-n", str(WRAPPER_TEMPLATE)],
            capture_output=True, text=True, timeout=10,
        )
        assert proc.returncode == 0, (
            f"wrapper bash -n failed:\nstderr:\n{proc.stderr}"
        )

    def test_set_minus_e_present(self):
        # The installer MUST exit on first error — losing track of a
        # failed pipx install in the middle would silently corrupt the
        # box.
        text = INSTALLER.read_text()
        assert re.search(r"^set -euo pipefail", text, re.MULTILINE), (
            "installer missing 'set -euo pipefail' — partial-failure "
            "guard"
        )

    def test_refuses_root_install(self):
        # The canonical installer must refuse to install for root —
        # mirrors NomadNet's invariant. Identity in /root would block
        # the user-scope systemd unit and split state between accounts.
        text = INSTALLER.read_text()
        assert "refuses to install MeshChatX for root" in text


class TestModesContract:
    """The 4 install modes are operator-facing API — must not regress."""

    @pytest.mark.parametrize("mode", ["check", "refresh", "reinstall", "uninstall"])
    def test_mode_arg_recognized(self, mode):
        text = INSTALLER.read_text()
        # Each --mode flag must appear in the argparse case statement.
        assert f"--{mode})" in text, f"--{mode} not handled"

    def test_wipe_identity_only_with_reinstall(self):
        text = INSTALLER.read_text()
        # The validation MUST exist to avoid silent identity-wipe.
        assert "--wipe-identity is only valid with --reinstall" in text

    def test_check_mode_is_read_only(self):
        # --check must not write anything — callers script it for
        # automation.
        text = INSTALLER.read_text()
        # The do_check function should not call write_wrapper / write_unit.
        check_block = re.search(
            r"do_check\(\)\s*\{(.+?)\n\}", text, re.DOTALL,
        )
        assert check_block, "do_check function not found"
        body = check_block.group(1)
        assert "write_wrapper" not in body
        assert "write_unit" not in body
        assert "pipx install" not in body
        assert "pipx_install_meshchatx" not in body


class TestRPCKeyRefusesLoud:
    """Issue #41 guard — the installer + wrapper must both refuse-loud."""

    def test_installer_checks_rpc_key_pinned(self):
        text = INSTALLER.read_text()
        # r13.6: resolve rnsd's config ONCE, check THAT path (executed in
        # test_rnsd_config_seam / test_rpc_key_unjudged; this is the name pin)
        assert ("rpc_key_check" in text and "--rnsd-config --home" in text
                and '--check "${RNSD_CFG}"' in text), (
            "installer missing rpc_key precondition check (Issue #41)"
        )
        assert "rns_alignment.py" in text, (
            "installer should point operator at the alignment script"
        )

    def test_wrapper_checks_rpc_key_pinned(self):
        text = WRAPPER_TEMPLATE.read_text()
        assert '"${checker}" --check --home "${HOME}"' in text and "rns_rpc_key_pin.py" in text, (
            "wrapper missing rpc_key precondition check"
        )

    def test_wrapper_exits_87_on_mismatch(self):
        # Sentinel matches NomadNet's wrapper for fleet consistency.
        text = WRAPPER_TEMPLATE.read_text()
        assert "EXIT_AUTH_MISMATCH=87" in text
        assert 'exit "${EXIT_AUTH_MISMATCH}"' in text or \
               "exit ${EXIT_AUTH_MISMATCH}" in text, (
            "wrapper does not exit 87 on rpc_key mismatch"
        )


class TestUnitTemplate:
    """The systemd unit must mirror NomadNet's resilience knobs."""

    def test_placeholder_present(self):
        # The installer substitutes this at install time. Drift here
        # silently produces a unit that won't start.
        text = UNIT_TEMPLATE.read_text()
        assert "__MESHCHATX_EXEC__" in text

    def test_no_tmux_machinery(self):
        # MeshChatX is a daemon, not a TUI. tmux-related directives
        # in the systemd body would point at a NomadNet-shaped
        # artefact that doesn't apply here. Comments may compare and
        # contrast against NomadNet, so we filter those out before
        # checking — the SLA is "no tmux in the actual systemd
        # directives", not "no tmux in the doc-block".
        directive_text = "\n".join(
            line for line in UNIT_TEMPLATE.read_text().splitlines()
            if line and not line.lstrip().startswith("#")
        )
        assert "tmux" not in directive_text.lower(), (
            "MeshChatX unit must not contain tmux directives — it is a "
            "web daemon, not a TUI:\n" + directive_text
        )

    def test_type_simple(self):
        # Type=simple matches "long-lived process is the daemon" model.
        # NomadNet uses Type=forking because tmux daemonises away from
        # the tmux command — that doesn't apply here.
        text = UNIT_TEMPLATE.read_text()
        assert re.search(r"^Type=simple\s*$", text, re.MULTILINE), (
            "MeshChatX unit must be Type=simple"
        )

    def test_start_limit_burst_5(self):
        # Issue #46 guard: caps a refuse-loud restart loop at 5 hits in
        # 300s, then parks the unit. Without this the journal carries
        # 392 silent retries and the operator sees nothing useful.
        text = UNIT_TEMPLATE.read_text()
        assert "StartLimitIntervalSec=300" in text
        assert "StartLimitBurst=5" in text

    def test_after_rnsd_no_requires(self):
        # rnsd is optional — the wrapper tolerates transient
        # unavailability. After= ordering is fine; Requires= would
        # block startup and isn't appropriate.
        text = UNIT_TEMPLATE.read_text()
        assert "After=" in text
        assert "rnsd.service" in text
        # No hard Requires= on rnsd
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("Requires=") or \
               stripped.startswith("BindsTo="):
                assert "rnsd" not in stripped, (
                    f"unit must not Require= rnsd: {stripped}"
                )

    def test_journal_logging(self):
        text = UNIT_TEMPLATE.read_text()
        assert "StandardOutput=journal" in text
        assert "StandardError=journal" in text
        assert "SyslogIdentifier=meshchatx" in text


# ─────────────────────────────────────────────────────────────────
# (b) Wheel-fetch JSON parser — extracted and exercised in isolation.
# Live API calls are a separate concern; here we feed canned payloads.
# ─────────────────────────────────────────────────────────────────


class TestWheelFetchParser:
    """The inline python3 -c parser inside fetch_pinned_wheel().

    We extract its logic into a parametrizable shell invocation so the
    fixture runs without curl. Drift in the parser silently breaks the
    installer.
    """

    PARSER_SCRIPT = textwrap.dedent('''\
        import json, sys
        try:
            data = json.load(sys.stdin)
        except Exception as exc:
            sys.stderr.write(f"ERROR: failed to parse gitea response: {exc}\\n")
            sys.exit(1)
        tag = data.get("tag_name") or ""
        url = ""
        for asset in data.get("assets") or []:
            name = asset.get("name") or ""
            if name.endswith(".whl") and "py3-none-any" in name:
                url = asset.get("browser_download_url") or ""
                break
        if not tag or not url:
            sys.stderr.write("ERROR: no wheel asset found in latest release\\n")
            sys.exit(1)
        print(f"{tag}|{url}")
    ''')

    def _run_parser(self, payload):
        proc = subprocess.run(
            ["python3", "-c", self.PARSER_SCRIPT],
            input=json.dumps(payload), capture_output=True, text=True,
            timeout=5,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()

    def test_extracts_wheel_url_from_real_shape(self):
        # Real gitea shape, captured 2026-05-02 — the SLA we promise to
        # the installer. If MeshChatX upstream shifts to per-arch wheels
        # or renames assets, this test is the canary.
        payload = {
            "tag_name": "v4.5.1",
            "assets": [
                {"name": "app-full-release.apk",
                 "browser_download_url": "https://x/apk"},
                {"name": "reticulum_meshchatx-4.5.1-py3-none-any.whl",
                 "browser_download_url": "https://x/whl"},
                {"name": "ReticulumMeshChatX-v4.5.1-linux-arm64.deb",
                 "browser_download_url": "https://x/deb"},
            ],
        }
        rc, out, err = self._run_parser(payload)
        assert rc == 0, err
        tag, url = out.split("|", 1)
        assert tag == "v4.5.1"
        assert url == "https://x/whl"

    def test_no_wheel_asset_fails_loudly(self):
        # Some future release might omit the wheel — installer MUST
        # abort cleanly rather than fall back to an arch-specific
        # build silently.
        payload = {
            "tag_name": "v5.0.0",
            "assets": [
                {"name": "ReticulumMeshChatX-v5.0.0-linux-arm64.deb",
                 "browser_download_url": "https://x/deb"},
            ],
        }
        rc, out, err = self._run_parser(payload)
        assert rc != 0
        assert "no wheel asset" in err

    def test_skips_wheels_with_arch_specific_tag(self):
        # If a build ever produces e.g. a 'cp311-linux_aarch64' wheel,
        # we must NOT pick it — pipx install of an arch-specific wheel
        # on a different Pi family silently fails at runtime.
        payload = {
            "tag_name": "v9.9.9",
            "assets": [
                {"name": "reticulum_meshchatx-9.9.9-cp311-cp311-"
                         "manylinux_2_17_aarch64.whl",
                 "browser_download_url": "https://x/arch_whl"},
                {"name": "reticulum_meshchatx-9.9.9-py3-none-any.whl",
                 "browser_download_url": "https://x/pure_whl"},
            ],
        }
        rc, out, err = self._run_parser(payload)
        assert rc == 0, err
        _, url = out.split("|", 1)
        assert url == "https://x/pure_whl"

    def test_invalid_json_fails_loudly(self):
        proc = subprocess.run(
            ["python3", "-c", self.PARSER_SCRIPT],
            input="not json", capture_output=True, text=True,
            timeout=5,
        )
        assert proc.returncode != 0
        assert "failed to parse" in proc.stderr


# ─────────────────────────────────────────────────────────────────
# (c) --check mode dry-run on this dev box. Skip if rnsd not aligned —
# this is a behavioural test for the audit, not the install.
# ─────────────────────────────────────────────────────────────────


class TestCheckModeAudit:
    """End-to-end exercise of `install_meshchatx.sh --check`."""

    def test_check_mode_runs_cleanly(self):
        proc = subprocess.run(
            ["bash", str(INSTALLER), "--check"],
            capture_output=True, text=True, timeout=30,
        )
        # rc == 0 means aligned; rc == 1 means drift. Both are valid
        # exits; rc >= 2 would indicate a script bug (bad args etc.).
        assert proc.returncode in (0, 1), (
            f"--check returned {proc.returncode}; "
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
        assert "MeshChatX canonical install audit" in proc.stdout
        assert "RESULT:" in proc.stdout


class TestInstallerIsTheOnlySurface:
    """2026-09-06: the MeshChatX TUI handler was retired (operator decision —
    NomadNet is the supported LXMF client). The installer is now the ONLY
    in-repo surface, so the things the handler used to do that would leave a
    box in a crashlooping half-state must live here, verified, or nowhere."""

    def test_uninstall_mode_verifies_it_left_nothing_to_crashloop(self):
        text = INSTALLER.read_text()
        body = text.split("do_uninstall() {", 1)[1].split("\n}\n", 1)[0]
        for must in ("stop meshchatx", "disable meshchatx", 'rm -f "${UNIT_DEST}"',
                     "daemon-reload", "pipx_uninstall_meshchatx",
                     "is-enabled meshchatx", '-x "${MCX_BIN}"'):
            assert must in body, f"--uninstall must {must!r}"
        assert 'uninstall)\n        do_uninstall' in text, "--uninstall is not dispatched"

    def test_liveness_is_the_bound_socket_not_unit_state(self):
        """A Type=simple unit reads active while the daemon never binds; the
        installer must not print ACTIVE on presence alone."""
        text = INSTALLER.read_text()
        verify = text.split('echo "=== Verifying ==="', 1)[1]
        assert "ss -ltn" in verify and ":8000" in verify
        assert "active but :8000 is NOT bound" in verify
        assert "sleep 5\nif run_user_systemctl is-active" not in verify

    def test_wrapper_fix_line_names_no_tui_menu(self):
        text = WRAPPER_TEMPLATE.read_text()
        assert "MeshForge TUI >" not in text, "the wrapper points at a menu that no longer exists"
        assert "rns_alignment.py normalize" in text

    def test_templates_name_the_installer_as_the_only_writer(self):
        for path in (WRAPPER_TEMPLATE, UNIT_TEMPLATE):
            assert "_install_user_unit" not in path.read_text(), path

    def test_storage_dir_matches_the_lxmf_coexistence_table(self):
        """honest_failure_modes #5: the storage dir is spelled in the installer,
        the wrapper AND _lxmf_utils.DEFAULT_CONFIG_DIRS (the coexistence check
        falls through to that entry because the wrapper passes --storage-dir,
        which _argv_config_dir never parses). The deleted MeshChatXPaths was
        the constant that tied them; this pin replaces it."""
        import sys
        sys.path.insert(0, str(INSTALLER.parent.parent / "src" / "launcher_tui"))
        from handlers._lxmf_utils import DEFAULT_CONFIG_DIRS
        rel = DEFAULT_CONFIG_DIRS["meshchatx"]
        assert rel.startswith(".local/")
        assert f'STORAGE_DIR="${{REAL_HOME}}/{rel}"' in INSTALLER.read_text()
        assert rel in WRAPPER_TEMPLATE.read_text()


class TestReinstallAndRestart:
    """2026-12-31: over a `pip install --user` copy, --reinstall reported success
    while the old version kept running; pipx never replaces a file it did not make."""

    @staticmethod
    def _whole_script(tmp_path, *args, launcher="pip-user", pipx_ok=True, key_ok=True,
                      restart_ok=True):
        """The real script, start to end, on a pretend home."""
        home, stub, log = tmp_path / "home", tmp_path / "stub", tmp_path / "calls"
        for d in (home / ".local/bin", home / ".reticulum", stub):
            d.mkdir(parents=True, exist_ok=True)
        (home / ".reticulum/config").write_text("")  # else the script waits 30 s for it
        mcx = home / ".local/bin/meshchatx"
        venv = home / ".local/share/pipx/venvs/reticulum-meshchatx/bin"
        if launcher == "pip-user":
            mcx.write_text("# old one\n")
        elif launcher in ("own-venv", "other-pipx"):
            own = home / ("myvenv/bin" if launcher == "own-venv" else "old/pipx/venvs/meshchatx/bin")
            own.mkdir(parents=True)
            for f in ("meshchatx", "python3"):
                (own / f).write_text("# old one\n")
                (own / f).chmod(0o755)
            mcx.symlink_to(own / "meshchatx")
        elif not mcx.is_symlink():
            venv.mkdir(parents=True)
            (venv / "meshchatx").write_text("")
            mcx.symlink_to(venv / "meshchatx")
        log.write_text("")
        stubs = {
            "getent": f'echo "u:x:1:1::{home}:/bin/sh"',
            "pipx": f"""[ "$1" = install ] || exit 0
{"" if pipx_ok else "exit 1"}
mkdir -p {venv}; : >{venv}/meshchatx
[ -e {mcx} ] || ln -s {venv}/meshchatx {mcx}""",
            "systemctl": f'echo "$*" >>{log}\ncase "$*" in *restart*) exit {0 if restart_ok else 1};; esac',
            "python3": "echo 'v0|https://example.invalid/mf-test-never-written.whl'"
                       + ("" if key_ok else """; case "$*" in *--check*) exit 3;; esac"""),
            "ss": "echo 'LISTEN 127.0.0.1:8000 x'",
            "install": """# as Ubuntu 26.04's Rust install(1): no pipe over a file that is there
for last; do :; done
case " $* " in *" /dev/stdin "*) [ ! -e "$last" ] || { echo "install: No such file or directory" >&2; exit 1; };; esac
exec /usr/bin/install "$@\"""",
        }
        for name in ("curl", "sha256sum", "sudo", "loginctl", "sleep"):
            stubs[name] = "exit 0"
        for name, body in stubs.items():
            (stub / name).write_text("#!/bin/sh\n" + body + "\n")
            (stub / name).chmod(0o755)
        r = subprocess.run(
            ["bash", str(INSTALLER), *args], capture_output=True, text=True, timeout=25,
            env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(home)})
        return r, mcx, log.read_text()

    @pytest.mark.parametrize("launcher", ["pip-user", "own-venv", "other-pipx"])
    def test_a_copy_pipx_did_not_install_is_really_replaced(self, tmp_path, launcher):
        r, mcx, calls = self._whole_script(tmp_path, "--reinstall", launcher=launcher)
        assert r.returncode == 0, r.stdout + r.stderr
        assert ".local/share/pipx/venvs" in str(mcx.resolve()), "the old version is still the one that runs"
        kept = mcx.with_name("meshchatx.before-pipx")
        assert "old one" in kept.read_text() and str(kept) in r.stdout
        assert "--user restart meshchatx" in calls

    def test_a_failed_reinstall_puts_the_old_one_back(self, tmp_path):
        r, mcx, calls = self._whole_script(tmp_path, "--reinstall", pipx_ok=False)
        assert r.returncode != 0 and "old one" in mcx.read_text()
        assert "restart" not in calls
        assert not list(tmp_path.rglob("*.restart-owed"))

    def test_a_refresh_restarts_only_when_something_changed(self, tmp_path):
        _, _, first = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert "--user restart meshchatx" in first
        r, _, second = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "restart" not in second and "--user start meshchatx" in second
        # nothing differs on disk after a reinstall, but the program is a new one
        _, _, third = self._whole_script(tmp_path, "--reinstall", launcher="pipx")
        assert "--user restart meshchatx" in third

    def test_a_reinstall_that_stopped_half_way_still_restarts_next_run(self, tmp_path):
        self._whole_script(tmp_path, "--refresh", launcher="pipx")
        r, _, calls = self._whole_script(tmp_path, "--reinstall", launcher="pipx", key_ok=False)
        assert r.returncode == 3 and "restart" not in calls
        # a restart that failed is still owed
        assert self._whole_script(tmp_path, "--refresh", launcher="pipx", restart_ok=False)[0].returncode != 0
        r, _, calls = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert r.returncode == 0 and "--user restart meshchatx" in calls
        _, _, calls = self._whole_script(tmp_path, "--refresh", launcher="pipx")
        assert "restart" not in calls
