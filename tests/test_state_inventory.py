"""Tests for utils.state_inventory — every persistent path -> its backup layer.

Born 2026-12-02 (operator: "housekeeping ... this is a bit of a failure").
Measured that day: the RNode signing keys (~/.config/rnodeconf/firmware/) and
/etc/mosquitto sat in NO backup layer; MeshChatX identities had been in none
until that morning. Each was found by hand. The inventory makes the next one
fail a check instead.

Two halves, deliberately split (feedback: a test whose verdict depends on
un-pinned machine state pins nothing):
  * here — the repo contract: a spec may only CLAIM a layer whose writer
    script really captures that path; the audit logic is exercised on a
    planted tmp tree, never on the live $HOME.
  * scripts/state_audit.py — the box check that scans the live roots.
"""

import fnmatch
import os
import re
from pathlib import Path

import pytest

from utils import state_inventory as si
from utils.state_inventory import INVENTORY, LAYERS, StateSpec, audit


REPO = Path(__file__).resolve().parent.parent


class TestSpecContract:
    def test_names_unique(self):
        names = [s.name for s in INVENTORY]
        assert len(names) == len(set(names))

    def test_paths_unique(self):
        paths = [s.path for s in INVENTORY]
        assert len(paths) == len(set(paths))

    def test_kinds_and_layers_from_closed_vocabulary(self):
        for s in INVENTORY:
            assert s.kind in si.KINDS, s
            assert set(s.layers) <= set(LAYERS), s

    def test_no_layer_means_a_stated_reason(self):
        """An unbacked path is allowed only as a written decision."""
        for s in INVENTORY:
            if not s.layers:
                assert len(s.reason.strip()) >= 15, (
                    f"{s.name}: no backup layer and no reason — that is the "
                    "silent gap this inventory exists to refuse"
                )

    def test_identity_and_secret_kinds_never_silently_unbacked(self):
        for s in INVENTORY:
            if s.kind in ("identity", "secret") and not s.layers:
                assert "operator" in s.reason.lower() or "re-issu" in s.reason.lower(), s

    def test_paths_are_absolute_or_home_relative(self):
        for s in INVENTORY:
            assert s.path.startswith(("~/", "/")), s
            assert ".." not in s.path, s


class TestLayerClaimsAreReal:
    """A spec may only claim a layer whose WRITER captures that path."""

    def test_every_layer_writer_exists_in_repo(self):
        for layer, rel in LAYERS.items():
            assert (REPO / rel).is_file(), f"{layer}: {rel} missing"

    @pytest.mark.parametrize("spec", INVENTORY, ids=lambda s: s.name)
    def test_claimed_layer_captures_path(self, spec):
        for layer in spec.layers:
            assert si.layer_captures(layer, spec.path), (
                f"{spec.name} claims layer {layer!r} but {LAYERS[layer]} never "
                f"captures {spec.path} (comments don't count)"
            )

    def test_claim_check_can_fail(self):
        """Guard the guard: a path no writer mentions must read uncaptured."""
        for layer in LAYERS:
            assert not si.layer_captures(layer, "~/.config/no-such-thing-xyzzy")

    def test_identity_backup_roots_parse(self):
        roots = si.identity_backup_roots()
        assert "~/.reticulum" in roots and "/etc/reticulum" in roots, roots

    def test_identity_backup_out_dir_pinned_to_the_script(self):
        text = (REPO / LAYERS["identity_backup"]).read_text()
        mem = re.search(r'^MEM="\$HOME/([^"]+)"', text, re.M).group(1)
        out = re.search(r'^OUT="\$MEM/([^"]+)"', text, re.M).group(1)
        assert f"{mem}/{out}" == si.IDENTITY_BACKUP_OUT
        assert si.IDENTITY_BACKUP_MANIFEST in text and si.IDENTITY_BACKUP_BLOB in text

    def test_plaintext_tar_excludes_pinned_to_the_writer(self):
        assert si.fleet_backup_tar_excludes() == si.PLAINTEXT_TAR_EXCLUDES

    @pytest.mark.parametrize("name,size", [("server.key", 1700),
                                           ("transport_identity", 64)])
    def test_every_audited_key_shape_is_excluded_from_the_plaintext_tar(self, name, size):
        assert si._is_key_name(name, size)
        assert any(fnmatch.fnmatch(name, pat) for pat in si.PLAINTEXT_TAR_EXCLUDES)


class TestClaimParserIsStrict:
    """review r1 nit: a warning string or a prefix is not a capture."""

    @pytest.fixture
    def fake_writer(self, tmp_path, monkeypatch):
        def make(body):
            (tmp_path / "scripts").mkdir(exist_ok=True)
            (tmp_path / "scripts" / "fleet_backup.sh").write_text(body)
            monkeypatch.setattr(si, "_REPO", tmp_path)
            si._code_text.cache_clear()
        yield make
        si._code_text.cache_clear()

    def test_log_line_mention_is_not_a_capture(self, fake_writer):
        fake_writer('log_warn "/etc/mosquitto/ present but NOT captured"\n')
        assert not si.layer_captures("fleet_backup", "/etc/mosquitto")

    def test_trailing_comment_is_not_a_capture(self, fake_writer):
        fake_writer('true  # cp -a /etc/mosquitto/. x\n')
        assert not si.layer_captures("fleet_backup", "/etc/mosquitto")

    def test_prefix_is_not_a_capture(self, fake_writer):
        fake_writer('cp -a /etc/meshforge/. "$staging"\n')
        assert not si.layer_captures("fleet_backup", "/etc/mesh")
        assert si.layer_captures("fleet_backup", "/etc/meshforge")


class TestTheFindingsOfRecord:
    """The paths measured uncovered on 2026-12-02 are covered now."""

    @pytest.mark.parametrize("path,layer", [
        ("~/.config/rnodeconf/firmware/signing.key", "identity_backup"),
        ("~/.config/rnodeconf/firmware/device.key", "identity_backup"),
        ("/etc/mosquitto", "fleet_backup"),
        ("/etc/meshforge", "fleet_backup"),
    ])
    def test_covered(self, path, layer):
        spec = si.find_spec(path)
        assert spec is not None and spec.path == path, path
        assert layer in spec.layers
        assert si.layer_captures(layer, path)


def _plant(home: Path, rel: str, size: int = 64) -> Path:
    p = home / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\0" * size)
    return p


def _manifest(home: Path, abs_paths, blob_newer=True) -> Path:
    """Plant identity_backup's OUT dir as the live script leaves it."""
    out = home / si.IDENTITY_BACKUP_OUT
    out.mkdir(parents=True, exist_ok=True)
    man, blob = out / si.IDENTITY_BACKUP_MANIFEST, out / si.IDENTITY_BACKUP_BLOB
    man.write_text("# header\n" + "".join(f"{x}\n" for x in abs_paths))
    blob.write_bytes(b"gpg")
    import time
    now = time.time()
    os.utime(man, (now, now))
    t = now + 100 if blob_newer else now - 1000
    os.utime(blob, (t, t))
    return man


@pytest.fixture
def tree(tmp_path):
    home, etc = tmp_path / "home", tmp_path / "etc"
    (home / ".config" / "meshforge").mkdir(parents=True)
    (home / ".local" / "share").mkdir(parents=True)
    (home / ".local" / "state").mkdir(parents=True)
    etc.mkdir()
    return home, etc


class TestAudit:
    def test_clean_tree_is_clean(self, tree):
        home, etc = tree
        r = audit(home=home, etc=etc)
        assert r.findings == [] and r.unreadable == [] and r.exit_code == 0

    def test_unlisted_config_dir_fails(self, tree):
        home, etc = tree
        (home / ".config" / "brand-new-mesh-app").mkdir()
        r = audit(home=home, etc=etc)
        assert ("unlisted", "~/.config/brand-new-mesh-app") in r.findings
        assert r.exit_code == 1

    def test_planted_identity_in_unlisted_dir_fails_twice(self, tree):
        home, etc = tree
        _plant(home, ".config/brand-new-mesh-app/storage/identity")
        r = audit(home=home, etc=etc)
        kinds = {k for k, p in r.findings if "brand-new-mesh-app" in p}
        assert kinds == {"unlisted", "identity_uncovered"}

    def test_identity_in_the_live_manifest_is_covered(self, tree):
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)])
        r = audit(home=home, etc=etc)
        assert r.findings == [] and r.identity_layer == "live"

    def test_identity_under_a_root_but_not_in_the_manifest_is_uncovered(self, tree):
        """review r1 #1: the script WOULD capture it; the blob does NOT hold it."""
        home, etc = tree
        _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [])
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.config/meshforge/some_new_identity") in r.findings

    def test_no_identity_layer_on_this_box_vouches_for_nothing(self, tree):
        """review r1 #1: a box with no passphrase/cron has no manifest."""
        home, etc = tree
        _plant(home, ".config/meshforge/some_new_identity")
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "absent"
        assert ("identity_uncovered", "~/.config/meshforge/some_new_identity") in r.findings

    def test_manifest_newer_than_blob_is_unknown(self, tree):
        """gpg failed after MANIFEST was written: the list is not the blob."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)], blob_newer=False)
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "stale"
        assert ("identity_uncovered", "~/.config/meshforge/some_new_identity") in r.findings
        assert any(si.IDENTITY_BACKUP_MANIFEST in u for u in r.unreadable)

    def test_identity_too_deep_for_the_writer_is_uncovered(self, tree):
        """identity_backup runs find -maxdepth 4; deeper is NOT captured."""
        home, etc = tree
        _plant(home, ".config/meshforge/a/b/c/d/deep_identity")
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.config/meshforge/a/b/c/d/deep_identity") in r.findings

    def test_wrong_size_identity_named_file_is_not_a_key(self, tree):
        home, etc = tree
        _plant(home, ".config/meshforge/identity_notes.txt", size=300)
        assert audit(home=home, etc=etc).findings == []

    def test_stray_dot_key_in_listed_unbacked_dir_fails(self, tree):
        home, etc = tree
        _plant(home, ".config/rnodeconf/firmware/new_vendor.key", size=634)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.config/rnodeconf/firmware/new_vendor.key") in r.findings

    def test_listed_key_file_is_covered_when_the_manifest_holds_it(self, tree):
        home, etc = tree
        p = _plant(home, ".config/rnodeconf/firmware/signing.key", size=634)
        _manifest(home, [str(p)])
        assert audit(home=home, etc=etc).findings == []

    def test_listed_key_file_without_a_live_layer_is_uncovered(self, tree):
        home, etc = tree
        _plant(home, ".config/rnodeconf/firmware/signing.key", size=634)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.config/rnodeconf/firmware/signing.key") in r.findings

    def test_key_under_whole_tree_etc_copy_is_uncovered(self, tree):
        """review r1 #3: fleet_backup copies /etc/mosquitto whole MINUS secret
        names, so a broker TLS key there is truly in no layer -> a finding."""
        home, etc = tree
        _plant(etc, "mosquitto/certs/server.key", size=1700)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "/etc/mosquitto/certs/server.key") in r.findings

    def test_depth_truncation_is_witnessed_as_unknown(self, tree, monkeypatch):
        home, etc = tree
        monkeypatch.setattr(si, "_SCAN_MAXDEPTH", 1)
        (home / ".config" / "meshforge" / "a" / "b").mkdir(parents=True)
        r = audit(home=home, etc=etc)
        assert "~/.config/meshforge/a/b" in r.truncated and r.exit_code == 2

    def test_stat_permission_error_is_unknown_not_a_crash(self, tree, monkeypatch):
        """review r1 nit: Python 3.13 is_dir() propagates EACCES."""
        home, etc = tree
        (home / ".config" / "meshforge" / "locked").mkdir()
        real = Path.is_dir

        def is_dir(self, *a, **k):
            if self.name == "locked":
                raise PermissionError(self)
            return real(self, *a, **k)
        monkeypatch.setattr(Path, "is_dir", is_dir)
        r = audit(home=home, etc=etc)
        assert "~/.config/meshforge/locked" in r.unreadable and r.exit_code == 2

    def test_unlisted_domain_etc_dir_fails(self, tree):
        home, etc = tree
        (etc / "lxmd").mkdir()
        r = audit(home=home, etc=etc)
        assert ("unlisted", "/etc/lxmd") in r.findings

    def test_unreadable_root_is_unknown_not_clean(self, tree, monkeypatch):
        home, etc = tree
        real = si._listdir

        def boom(p):
            if p.name == "share":
                raise PermissionError(p)
            return real(p)
        monkeypatch.setattr(si, "_listdir", boom)
        r = audit(home=home, etc=etc)
        assert r.unreadable and r.exit_code == 2

    def test_findings_beat_unknown(self, tree, monkeypatch):
        home, etc = tree
        (home / ".config" / "brand-new-mesh-app").mkdir()
        real = si._listdir

        def boom(p):
            if p.name == "share":
                raise PermissionError(p)
            return real(p)
        monkeypatch.setattr(si, "_listdir", boom)
        assert audit(home=home, etc=etc).exit_code == 1


class TestOpaque:
    def test_unreadable_specced_dir_is_opaque_not_unknown(self, tree, monkeypatch):
        home, etc = tree
        (etc / "meshtasticd" / "ssl").mkdir(parents=True)
        real = si._listdir

        def boom(p):
            if p.name == "ssl":
                raise PermissionError(p)
            return real(p)
        monkeypatch.setattr(si, "_listdir", boom)
        r = audit(home=home, etc=etc)
        # secret-kind spec: DECIDED, never opened (review r1 fold) — and
        # either way never UNKNOWN
        assert r.unreadable == [] and r.exit_code == 0

    @pytest.mark.parametrize("name", ["meshanchor", "reticulum"])
    def test_unreadable_exactly_specced_dir_is_unknown(self, tree, monkeypatch, name):
        """review r2 #2: 'opaque by spec' read an unreadable identity dir CLEAN."""
        home, etc = tree
        (etc / name).mkdir()
        real = si._listdir

        def boom(p):
            if p.name == name:
                raise PermissionError(p)
            return real(p)
        monkeypatch.setattr(si, "_listdir", boom)
        r = audit(home=home, etc=etc)
        assert f"/etc/{name}" in r.unreadable and r.exit_code == 2

    def test_unreadable_unspecced_subdir_stays_unknown(self, tree, monkeypatch):
        home, etc = tree
        (etc / "meshtasticd" / "private").mkdir(parents=True)
        real = si._listdir

        def boom(p):
            if p.name == "private":
                raise PermissionError(p)
            return real(p)
        monkeypatch.setattr(si, "_listdir", boom)
        r = audit(home=home, etc=etc)
        assert r.unreadable == ["/etc/meshtasticd/private"] and r.exit_code == 2


class TestReviewR2:
    """Fable r2 reproductions, each CLEAN before the fold."""

    @pytest.mark.parametrize("rel", ["passwd", "pwfile", "psk_file",
                                     "certs/server.pem", "certs/client.p12",
                                     "certs/SERVER.KEY", "Broker.PEM",
                                     "api_token", "smtp_credentials"])
    def test_every_excluded_shape_is_audited(self, tree, rel):
        home, etc = tree
        _plant(etc, f"mosquitto/{rel}", size=10)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", f"/etc/mosquitto/{rel}") in r.findings

    @pytest.mark.parametrize("rel", ["pwfile.example", "pskfile.example",
                                     "credits.html", "psk_guard.py",
                                     "x-password.patch", "Identity.md"])
    def test_source_doc_and_example_names_are_not_keys(self, tree, rel):
        home, etc = tree
        _plant(etc, f"mosquitto/{rel}", size=64)
        assert audit(home=home, etc=etc).findings == []

    def test_identity_behind_a_symlinked_root_is_seen(self, tree, tmp_path):
        home, etc = tree
        real = tmp_path / "elsewhere"
        _plant(real, "identity")
        (home / ".reticulum").symlink_to(real)
        _manifest(home, [])
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.reticulum/identity") in r.findings

    def test_symlinked_key_file_is_seen(self, tree, tmp_path):
        home, etc = tree
        target = _plant(tmp_path, "real.key", size=10)
        (etc / "meshforge").mkdir()
        (etc / "meshforge" / "a.key").symlink_to(target)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "/etc/meshforge/a.key") in r.findings

    def test_symlink_loop_terminates(self, tree):
        home, etc = tree
        d = home / ".config" / "meshforge" / "loop"
        d.mkdir()
        (d / "back").symlink_to(d)
        assert audit(home=home, etc=etc).exit_code == 0

    def test_key_rewritten_after_the_blob_is_a_finding(self, tree):
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)])
        blob = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB
        man = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_MANIFEST
        os.utime(man, (1_000_000, 1_000_000))
        os.utime(blob, (1_000_100, 1_000_100))
        r = audit(home=home, etc=etc)
        assert ("identity_newer_than_backup",
                "~/.config/meshforge/some_new_identity") in r.findings

    def test_empty_blob_is_stale(self, tree):
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)])
        (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB).write_bytes(b"")
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "stale" and r.exit_code == 1


class TestDecidedKeys:
    """A key is 'decided' only under a spec whose KIND decides keys."""

    def test_key_under_secret_spec_is_decided(self, tree):
        home, etc = tree
        _plant(home, ".config/age/fleet-vault.key", size=200)
        assert audit(home=home, etc=etc).findings == []

    def test_key_under_fixture_spec_is_decided(self, tree):
        home, etc = tree
        _plant(home, ".local/state/meshforge/virtual_fleet/gw/storage/transport_identity")
        assert audit(home=home, etc=etc).findings == []

    def test_key_under_history_spec_is_still_a_finding(self, tree):
        home, etc = tree
        _plant(home, ".local/share/meshforge/somewhere/transport_identity")
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered",
                "~/.local/share/meshforge/somewhere/transport_identity") in r.findings

    def test_no_scan_spec_is_not_walked(self, tree, monkeypatch):
        home, etc = tree
        monkeypatch.setattr(si, "_SCAN_MAXDEPTH", 1)
        _plant(home, ".local/share/pipx/venvs/x/lib/site/deep/a.key", size=10)
        r = audit(home=home, etc=etc)
        assert r.findings == [] and r.truncated == [] and r.exit_code == 0

    def test_fixture_tree_is_not_walked(self, tree, monkeypatch):
        home, etc = tree
        monkeypatch.setattr(si, "_SCAN_MAXDEPTH", 1)
        _plant(home, ".local/state/meshforge/virtual_fleet/gw/a/b/c/identity")
        assert audit(home=home, etc=etc).truncated == []

    def test_no_scan_needs_a_reason_and_never_on_identity_kinds(self):
        for s in INVENTORY:
            if not s.scan_keys:
                assert len(s.reason) >= 15 and s.kind not in ("identity", "config"), s

    def test_deciding_kinds_carry_a_reason(self):
        for s in INVENTORY:
            if s.kind in si.KEY_DECIDING_KINDS and not s.layers:
                assert s.reason, s
