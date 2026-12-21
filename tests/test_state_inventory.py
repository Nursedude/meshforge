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
import subprocess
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
        assert si.IDENTITY_BACKUP_SEAL in text and si.IDENTITY_BACKUP_BLOB in text
        assert "hostname -s" in text  # the host the seal binds to == local_host()

    def test_run_witness_paths_pinned_to_the_script(self):
        text = (REPO / LAYERS["identity_backup"]).read_text()
        assert f'FAILED="$HOME/{si.IDENTITY_BACKUP_REFUSED}"' in text
        assert f'OK_STAMP="$HOME/{si.IDENTITY_BACKUP_OK}"' in text
        assert "export LC_ALL=C" in text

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


def _manifest(home: Path, abs_paths, host=None) -> Path:
    """Plant identity_backup's OUT dir as the live script leaves it: blob +
    the host-bound sha256 seal of each file's CURRENT content."""
    import hashlib
    out = home / si.IDENTITY_BACKUP_OUT
    out.mkdir(parents=True, exist_ok=True)
    seal, blob = out / si.IDENTITY_BACKUP_SEAL, out / si.IDENTITY_BACKUP_BLOB
    lines = [f"{hashlib.sha256(Path(x).read_bytes()).hexdigest()}  {x}"
             for x in abs_paths]
    blob.write_bytes(b"gpg")
    ok = home / si.IDENTITY_BACKUP_OK          # the writer's last success: now
    ok.parent.mkdir(parents=True, exist_ok=True)
    ok.touch()
    seal.write_text("# seal\nhost " + (host or si.local_host()) + "\n"
                    + "blob " + hashlib.sha256(b"gpg").hexdigest() + "\n"
                    + "".join(ln + "\n" for ln in lines))
    return seal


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

    def test_operator_archive_is_a_written_decision_not_unlisted(self, tree):
        # 12-20: dormant node_history DBs moved here under operator GO
        # (the manager box + a gateway); state_audit FAIL(1) paged until it was listed.
        home, etc = tree
        _plant(home, ".local/share/meshforge-archive/"
                     "maps_node_history-20261220/maps_node_history.db")
        r = audit(home=home, etc=etc)
        assert r.findings == [] and r.exit_code == 0
        spec = next(s for s in si.INVENTORY
                    if s.path == "~/.local/share/meshforge-archive")
        assert spec.layers == () and "operator" in spec.reason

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

    def test_a_seal_mirrored_from_another_host_vouches_for_nothing(self, tree):
        """review r3 I1: fleet_sync rsyncs the memory dir (seal + blob) to
        every peer; a peer's same-path keys must not read covered."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)], host="some-other-box")
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "foreign"
        assert ("identity_uncovered", "~/.config/meshforge/some_new_identity") in r.findings

    @pytest.mark.parametrize("garbage", [b"\xff\xfe not utf-8", b"host h\nnot-a-sha  /x\n"])
    def test_an_unreadable_seal_is_unknown_not_absent(self, tree, garbage):
        home, etc = tree
        _manifest(home, [])
        (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL).write_bytes(garbage)
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "unread" and r.exit_code == 2
        assert any(si.IDENTITY_BACKUP_SEAL in u for u in r.unreadable)

    def test_seal_oserror_is_unknown(self, tree, monkeypatch):
        home, etc = tree
        _manifest(home, [])
        real = Path.read_bytes

        def rb(self, *a, **k):
            if self.name == si.IDENTITY_BACKUP_SEAL:
                raise PermissionError(self)
            return real(self, *a, **k)
        monkeypatch.setattr(Path, "read_bytes", rb)
        assert audit(home=home, etc=etc).identity_layer == "unread"

    def test_identity_too_deep_for_the_writer_is_uncovered(self, tree):
        """identity_backup runs find -maxdepth 4; deeper is NOT captured."""
        home, etc = tree
        _plant(home, ".config/meshforge/a/b/c/d/deep_identity")
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.config/meshforge/a/b/c/d/deep_identity") in r.findings

    def test_wrong_size_identity_named_file_is_a_key_shape_now(self, tree):
        """review r6 N2: the plaintext tar drops *identity* at ANY size, so the
        audit must look at any size too (was: 64 bytes only)."""
        home, etc = tree
        _plant(home, ".config/meshforge/identity_notes.txt", size=300)
        assert audit(home=home, etc=etc).findings == [
            ("identity_uncovered", "~/.config/meshforge/identity_notes.txt")]

    def test_exempt_suffix_is_case_insensitive(self, tree):
        """review r7 survivor: low.endswith."""
        home, etc = tree
        _plant(etc, "mosquitto/psk_rotate.SH", size=10)
        assert audit(home=home, etc=etc).findings == []

    def test_exempt_suffix_suffix_list_pinned_to_the_writer(self):
        assert tuple(si._NOT_A_KEY_SUFFIXES) == si.fleet_backup_tar_exempt_suffixes()

    def test_no_suffix_exemption_under_a_secret_dir(self, tree):
        home, etc = tree
        _plant(etc, "mosquitto/secrets/rotate.sh", size=10)
        assert ("identity_uncovered", "/etc/mosquitto/secrets/rotate.sh") in \
            audit(home=home, etc=etc).findings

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

    def test_a_touched_key_is_still_covered(self, tree):
        """review r3 I3: mtime moved, content did not — the writer never
        reseals, so an mtime rule was a permanent false finding."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)])
        os.utime(p, (4_000_000_000, 4_000_000_000))
        assert audit(home=home, etc=etc).findings == []

    def test_a_swapped_key_with_an_old_mtime_is_a_finding(self, tree):
        """review r3 I3 inverse: a different key restored with cp -a / rsync -t."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)])
        p.write_bytes(b"\1" * 64)
        os.utime(p, (1_000_000, 1_000_000))
        r = audit(home=home, etc=etc)
        assert ("identity_differs_from_backup",
                "~/.config/meshforge/some_new_identity") in r.findings

    @pytest.mark.parametrize("rel", ["secrets/acl.conf", "passwords/users.db",
                                     "a/Tokens/x"])
    def test_files_under_a_secret_named_dir_are_keys(self, tree, rel):
        """review r3 I2: tar --exclude drops the whole SUBTREE."""
        home, etc = tree
        _plant(etc, f"mosquitto/{rel}", size=10)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", f"/etc/mosquitto/{rel}") in r.findings

    def test_symlink_into_the_system_tree_is_witnessed_not_walked(self, tree):
        home, etc = tree
        (home / ".config" / "meshforge" / "rootlink").symlink_to("/usr/share")
        r = audit(home=home, etc=etc)
        assert "~/.config/meshforge/rootlink" in r.truncated
        assert r.scanned_files < 50 and r.exit_code == 2

    def test_dangling_key_named_link_is_unknown(self, tree, tmp_path):
        home, etc = tree
        (home / ".config" / "meshforge" / "a.key").symlink_to(tmp_path / "gone")
        r = audit(home=home, etc=etc)
        assert "~/.config/meshforge/a.key" in r.unreadable

    def test_alias_path_to_a_sealed_key_is_covered(self, tree):
        home, etc = tree
        p = _plant(home, ".reticulum/storage/transport_identity")
        _manifest(home, [str(p)])
        (home / ".config" / "rns-gateway").symlink_to(home / ".reticulum")
        assert audit(home=home, etc=etc).findings == []

    def test_nested_symlinked_dir_is_followed(self, tree, tmp_path):
        home, etc = tree
        _plant(tmp_path / "ext", "deep/transport_identity")
        (home / ".config" / "meshforge" / "sub").symlink_to(tmp_path / "ext")
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered",
                "~/.config/meshforge/sub/deep/transport_identity") in r.findings

    def test_top_level_identity_file_under_a_home_glob_is_checked(self, tree):
        home, etc = tree
        _plant(home, ".reticulum_identity")
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "~/.reticulum_identity") in r.findings

    def test_exact_file_secret_spec_is_decided(self, tree):
        home, etc = tree
        _plant(home, ".local/share/meshchatx/session_secret", size=32)
        assert audit(home=home, etc=etc).findings == []

    def test_key_stat_error_is_unknown(self, tree, monkeypatch):
        home, etc = tree
        _plant(home, ".config/meshforge/x.key", size=10)
        real = Path.stat

        def st(self, *a, **k):
            if self.name == "x.key":
                raise PermissionError(self)
            return real(self, *a, **k)
        monkeypatch.setattr(Path, "stat", st)
        r = audit(home=home, etc=etc)
        assert "~/.config/meshforge/x.key" in r.unreadable and r.exit_code == 2

    @pytest.mark.parametrize("target", ["etc", "home"])
    def test_unreadable_etc_or_home_is_unknown(self, tree, monkeypatch, target):
        home, etc = tree
        real = si._listdir
        bad = etc if target == "etc" else home

        def boom(p):
            if Path(p) == bad:
                raise PermissionError(p)
            return real(p)
        monkeypatch.setattr(si, "_listdir", boom)
        r = audit(home=home, etc=etc)
        assert ("/etc" if target == "etc" else "~") in r.unreadable
        assert r.exit_code == 2

    def test_etc_entry_stat_failure_is_unknown(self, tree, monkeypatch):
        home, etc = tree
        (etc / "meshforge").mkdir()
        real = si._is_dir
        monkeypatch.setattr(si, "_is_dir",
                            lambda p: None if p.name == "meshforge" else real(p))
        r = audit(home=home, etc=etc)
        assert "/etc/meshforge" in r.unreadable

    def test_identity_root_stat_failure_is_unknown(self, tree, monkeypatch):
        home, etc = tree
        (home / ".reticulum").mkdir()
        real = si._is_dir
        monkeypatch.setattr(si, "_is_dir",
                            lambda p: None if p.name == ".reticulum" else real(p))
        r = audit(home=home, etc=etc)
        assert "~/.reticulum" in r.unreadable

    def test_a_swapped_blob_is_stale_unknown(self, tree):
        """review r4 I2: the seal is bound to THE blob it was written for."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/some_new_identity")
        _manifest(home, [str(p)])
        (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB).write_bytes(b"not a gpg blob")
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "stale"
        assert ("identity_uncovered", "~/.config/meshforge/some_new_identity") in r.findings

    def test_a_stale_seal_alone_is_unknown(self, tree):
        """review r4 #33: no keys on the box, stale layer -> exit 2, never 0."""
        home, etc = tree
        _manifest(home, [])
        (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB).write_bytes(b"other")
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "stale" and r.exit_code == 2

    def test_a_seal_without_a_blob_line_is_stale(self, tree):
        home, etc = tree
        seal = _manifest(home, [])
        seal.write_text("\n".join(ln for ln in seal.read_text().split("\n")
                                  if not ln.startswith("blob ")))
        assert audit(home=home, etc=etc).identity_layer == "stale"

    def test_host_line_is_compared_exactly(self, tree):
        """review r8 N3: the reader must not .strip() — the writer doesn't."""
        home, etc = tree
        seal = _manifest(home, [])
        seal.write_text(seal.read_text().replace(f"host {si.local_host()}\n",
                                                 f"host {si.local_host()} \n"))
        assert audit(home=home, etc=etc).identity_layer == "foreign"

    def test_an_unreadable_refusal_witness_is_unknown(self, tree):
        home, etc = tree
        w = home / si.IDENTITY_BACKUP_REFUSED
        w.parent.mkdir(parents=True, exist_ok=True)
        w.mkdir()   # read_bytes -> IsADirectoryError (an OSError)
        r = audit(home=home, etc=etc)
        assert "~/" + si.IDENTITY_BACKUP_REFUSED in r.unreadable

    def test_an_escaped_sha256sum_line_is_unread(self, tree):
        home, etc = tree
        seal = _manifest(home, [])
        seal.write_text(seal.read_text() + "\\" + "a" * 64 + "  /x\\\\y\n")
        assert audit(home=home, etc=etc).identity_layer == "unread"

    def test_a_sealed_key_gone_from_the_box_is_a_finding(self, tree):
        """review r4 N1: the next writer run would drop it from the blob."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/gateway_identity")
        _manifest(home, [str(p)])
        p.unlink()
        r = audit(home=home, etc=etc)
        assert ("sealed_key_missing", "~/.config/meshforge/gateway_identity") in r.findings

    def test_sealed_etc_key_is_verified_under_the_given_etc_root(self, tree):
        """review r5: the /etc mapping in the sealed-path check."""
        import hashlib
        home, etc = tree
        k = _plant(etc, "reticulum/storage/transport_identity")
        seal = _manifest(home, [])
        seal.write_text(seal.read_text() + hashlib.sha256(k.read_bytes()).hexdigest()
                        + "  /etc/reticulum/storage/transport_identity\n")
        assert audit(home=home, etc=etc).findings == []
        k.write_bytes(b"")
        assert ("identity_differs_from_backup", "/etc/reticulum/storage/transport_identity") \
            in audit(home=home, etc=etc).findings
        k.unlink()
        assert ("sealed_key_missing", "/etc/reticulum/storage/transport_identity") \
            in audit(home=home, etc=etc).findings

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir permissions")
    def test_an_unreadable_parent_is_unknown_not_missing(self, tree):
        """review r5 N4."""
        home, etc = tree
        p = _plant(home, ".reticulum/storage/transport_identity")
        _manifest(home, [str(p)])
        p.parent.chmod(0)
        try:
            r = audit(home=home, etc=etc)
        finally:
            p.parent.chmod(0o755)
        assert not any(k == "sealed_key_missing" for k, _ in r.findings)
        assert "~/.reticulum/storage/transport_identity" in r.unreadable

    def test_a_nul_in_the_seal_is_unread(self, tree):
        home, etc = tree
        seal = _manifest(home, [])
        seal.write_bytes(seal.read_bytes() + b"\0")
        assert audit(home=home, etc=etc).identity_layer == "unread"

    def test_blob_hash_oserror_is_unread_not_live(self, tree, monkeypatch):
        """review r5 survivor."""
        home, etc = tree
        _manifest(home, [])
        real = si._sha256

        def boom(q):
            if Path(q).name == si.IDENTITY_BACKUP_BLOB:
                raise PermissionError(q)
            return real(q)
        monkeypatch.setattr(si, "_sha256", boom)
        r = audit(home=home, etc=etc)
        assert r.identity_layer == "unread" and r.exit_code == 2

    def test_hash_oserror_is_unknown(self, tree, monkeypatch):
        """review r4 #20."""
        home, etc = tree
        p = _plant(home, ".config/meshforge/gateway_identity")
        _manifest(home, [str(p)])
        real = si._sha256

        def boom(q):
            if Path(q).name == "gateway_identity":
                raise PermissionError(q)
            return real(q)
        monkeypatch.setattr(si, "_sha256", boom)
        r = audit(home=home, etc=etc)
        assert "~/.config/meshforge/gateway_identity" in r.unreadable

    def test_secret_dir_propagates_through_plain_subdirs(self, tree):
        """review r4 #24."""
        home, etc = tree
        _plant(etc, "mosquitto/secrets/a/b/plain.conf", size=10)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "/etc/mosquitto/secrets/a/b/plain.conf") in r.findings

    def test_a_secret_named_root_makes_its_files_keys(self, tree):
        """review r4 #25/#26: the /etc root itself matches a secret pattern."""
        home, etc = tree
        _plant(etc, "mosquitto_secrets/plain.conf", size=10)
        r = audit(home=home, etc=etc)
        assert ("identity_uncovered", "/etc/mosquitto_secrets/plain.conf") in r.findings

    def test_local_host_is_the_short_name(self, monkeypatch):
        """review r4 #12: must equal `hostname -s`."""
        monkeypatch.setattr(si.socket, "gethostname", lambda: "Box1.lan.example")
        assert si.local_host() == "Box1"

    def test_root_is_off_box(self):
        """review r4 #28."""
        assert si._off_box("/") and si._off_box("/usr/share")
        assert not si._off_box("/home/x") and not si._off_box("/usrlocal")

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


class TestStateAuditCLI:
    """scripts/state_audit.py is the cron's consumer of record (review r3)."""

    def _run(self, home, etc):
        import contextlib
        import importlib.util
        import io
        spec = importlib.util.spec_from_file_location(
            "state_audit_cli", REPO / "scripts" / "state_audit.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = mod.main(["--home", str(home), "--etc", str(etc)])
        return rc, out.getvalue()

    def test_clean(self, tree):
        rc, out = self._run(*tree)
        assert rc == 0 and out.startswith("state_audit: CLEAN")

    def test_findings_and_etc_flag_honoured(self, tree):
        home, etc = tree
        (etc / "lxmd").mkdir()
        rc, out = self._run(home, etc)
        assert rc == 1 and "FINDINGS" in out and "/etc/lxmd" in out

    def test_unknown_and_too_deep_are_printed(self, tree, monkeypatch):
        home, etc = tree
        monkeypatch.setattr(si, "_SCAN_MAXDEPTH", 0)
        (home / ".config" / "meshforge" / "a" / "b").mkdir(parents=True)
        rc, out = self._run(home, etc)
        assert rc == 2 and "UNKNOWN" in out and "too deep (unscanned)" in out


class TestWriterReaderPair:
    """identity_backup.sh WRITES the seal, audit() READS it — run both
    (honest_failure_modes #4). The copy drops the /etc/reticulum root so no
    real key on the test box is ever read or archived."""

    @pytest.fixture
    def writer(self, tmp_path):
        import shutil
        if not shutil.which("gpg"):
            pytest.skip("gpg not installed")
        home = tmp_path / "home"
        (home / ".config" / "meshforge").mkdir(parents=True)
        (home / ".local" / "share").mkdir(parents=True)
        (home / ".local" / "state").mkdir(parents=True)
        (home / ".config" / "meshforge" / ".rns_backup_passphrase").write_text("test-pass\n")
        (tmp_path / "gnupg").mkdir(mode=0o700)
        src = (REPO / "scripts" / "identity_backup.sh").read_text()
        assert '"/etc/reticulum"' in src
        script = tmp_path / "identity_backup.sh"
        script.write_text(src.replace('  "/etc/reticulum"\n', ""))
        shutil.copytree(REPO / "scripts" / "lib", tmp_path / "lib")

        fake = tmp_path / "fakebin"
        fake.mkdir()
        (fake / "gpg").write_text("#!/bin/sh\nexit 2\n")
        (fake / "gpg").chmod(0o755)

        tmpd = tmp_path / "tmpdir"          # the writer's mktemp lands here
        tmpd.mkdir()

        def run(fail_gpg=False, **extra_env):
            path = (f"{fake}:" if fail_gpg else "") + os.environ["PATH"]
            return subprocess.run(
                ["bash", str(script)], capture_output=True, text=True, timeout=60,
                env={"HOME": str(home), "PATH": path, "TMPDIR": str(tmpd),
                     "GNUPGHOME": str(tmp_path / "gnupg"), **extra_env})
        yield home, tmp_path / "etc", run
        # one gpg-agent per scratch GNUPGHOME otherwise lingers (review r5 N7)
        subprocess.run(["gpgconf", "--kill", "gpg-agent"], capture_output=True,
                       timeout=30, env={**os.environ, "GNUPGHOME": str(tmp_path / "gnupg")})

    @staticmethod
    def _blob_members(home, tmp_path):
        """Decrypt the blob with the test passphrase; tar members -> (type, size)."""
        import tarfile
        import io
        out = home / si.IDENTITY_BACKUP_OUT
        r = subprocess.run(
            ["gpg", "--batch", "--quiet", "--pinentry-mode", "loopback",
             "--passphrase-file", str(home / ".config/meshforge/.rns_backup_passphrase"),
             "-d", str(out / si.IDENTITY_BACKUP_BLOB)],
            capture_output=True, timeout=60, env={**os.environ, "GNUPGHOME": str(tmp_path / "gnupg")})
        assert r.returncode == 0, r.stderr
        with tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:gz") as t:
            return {"/" + m.name: (m.type, m.size) for m in t.getmembers()}

    def test_the_blob_holds_every_sealed_file_as_regular_bytes(self, writer, tmp_path):
        """review r4 #8/#9/#10/I1: decrypt and LIST — seal == blob, no links."""
        home, etc, run = writer
        etc.mkdir()
        a = _plant(home, ".config/meshforge/gateway_identity")
        b = _plant(home, ".reticulum/storage/transport_identity")
        real = _plant(tmp_path, "keystore/real_signing.bin", size=200)
        sk = home / ".config/rnodeconf/firmware/signing.key"
        sk.parent.mkdir(parents=True)
        sk.symlink_to(real)
        _plant(home, ".config/meshforge/short_identity", size=63)   # -size 64c
        assert run().returncode == 0
        members = self._blob_members(home, tmp_path)
        import tarfile
        assert members == {str(a): (tarfile.REGTYPE, 64), str(b): (tarfile.REGTYPE, 64),
                           str(sk): (tarfile.REGTYPE, 200)}
        state, seal = si.read_identity_seal(home)
        assert state == "live" and len(seal.sha) == 3
        # the 63-byte one is not an RNS key the writer takes — and the audit
        # says so (any-size rule, review r6)
        assert audit(home=home, etc=etc).findings == [
            ("identity_uncovered", "~/.config/meshforge/short_identity")]

    def test_a_mirrored_seal_is_resealed_for_this_host(self, writer):
        """review r4 #1: the gate compares the host too."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        seal = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL
        seal.write_text(seal.read_text().replace(f"host {si.local_host()}", "host other-box"))
        assert si.read_identity_seal(home)[0] == "foreign"
        assert run().returncode == 0
        assert si.read_identity_seal(home)[0] == "live"

    def test_a_swapped_blob_is_resealed(self, writer):
        """review r4 I2 + #2: the gate binds the blob."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB).write_text("not a gpg blob")
        assert si.read_identity_seal(home)[0] == "stale"
        assert run().returncode == 0
        assert si.read_identity_seal(home)[0] == "live"

    def test_a_failed_reseal_removes_the_prior_seal(self, writer):
        """review r4 #3: never an old seal beside a new/failed blob."""
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        k.write_bytes(b"\2" * 64)                       # forces a reseal
        r = run(fail_gpg=True)                          # dies AFTER the seal is removed
        assert r.returncode != 0
        assert not (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL).exists()

    def test_an_unreadable_key_seals_nothing(self, writer):
        """review r4 #5."""
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        k.chmod(0)
        try:
            r = run()
        finally:
            k.chmod(0o600)
        assert r.returncode != 0
        assert not (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL).exists()

    @pytest.mark.parametrize("how", ["truncate", "grow", "dir"])
    def test_a_sealed_identity_that_stops_looking_like_a_key_is_a_finding(self, writer, how):
        """review r5 I1: truncated/grown/replaced identities read CLEAN and the
        next writer run dropped them from the blob."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        if how == "truncate":
            k.write_bytes(b"")
            want = "identity_differs_from_backup"
        elif how == "grow":
            k.write_bytes(b"\0" * 65)
            want = "identity_differs_from_backup"
        else:
            k.unlink()
            k.mkdir()
            want = "sealed_key_missing"
        r = audit(home=home, etc=etc)
        assert (want, "~/.reticulum/storage/transport_identity") in r.findings
        assert r.exit_code == 1

    @pytest.mark.parametrize("how", ["truncate", "delete", "grow", "rename"])
    def test_the_writer_refuses_to_drop_a_sealed_key(self, writer, how):
        """review r6 I1: the next run used to reseal WITHOUT the damaged key
        (rc 0) and the audit then read CLEAN — the good copy gone."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        blob = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB
        before = blob.read_bytes()
        if how == "truncate":
            k.write_bytes(b"")
        elif how == "delete":
            k.unlink()
        elif how == "grow":
            k.write_bytes(b"\0" * 65)
        else:
            k.rename(k.with_name("moved_away"))
        r = run()
        assert r.returncode == 6 and "REFUSED" in r.stderr
        assert blob.read_bytes() == before
        assert audit(home=home, etc=etc).exit_code == 1   # the finding PERSISTS

    @pytest.mark.parametrize("name", ["signing.key", "device.key"])
    def test_a_truncated_extra_key_is_refused_not_resealed_empty(self, writer, name):
        """review r7 I1: a 0-byte RNode key was resealed EMPTY at rc 0."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, f".config/rnodeconf/firmware/{name}", size=200)
        assert run().returncode == 0
        blob = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB
        before = blob.read_bytes()
        k.write_bytes(b"")
        r = run()
        assert r.returncode == 6 and "REFUSED" in r.stderr
        assert blob.read_bytes() == before
        assert ("identity_differs_from_backup", f"~/.config/rnodeconf/firmware/{name}") \
            in audit(home=home, etc=etc).findings

    def test_the_guard_survives_a_failed_reseal(self, writer):
        """review r7 N1: a failed reseal removed the seal and disarmed the guard."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        env = home / ".config/meshforge/mini_dudeai.env"
        env.write_text("A=1\n")
        assert run().returncode == 0
        env.write_text("A=2\n")                       # forces a reseal ...
        assert run(fail_gpg=True).returncode != 0      # ... that fails
        k.unlink()
        r = run()
        assert r.returncode == 6, r.stderr            # guard read the set-aside seal
        assert "transport_identity" in r.stderr

    def test_force_reseal_keeps_the_guard(self, writer, tmp_path):
        """the documented passphrase-rotation path (was `rm` the seal)."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        env = {"HOME": str(home), "PATH": os.environ["PATH"],
               "GNUPGHOME": str(tmp_path / "gnupg"), "IDENTITY_BACKUP_FORCE_RESEAL": "1"}
        blob = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB
        m = blob.stat().st_mtime_ns
        r = subprocess.run(["bash", str(tmp_path / "identity_backup.sh")],
                           capture_output=True, text=True, timeout=60, env=env)
        assert r.returncode == 0 and blob.stat().st_mtime_ns != m
        k.unlink()
        r = subprocess.run(["bash", str(tmp_path / "identity_backup.sh")],
                           capture_output=True, text=True, timeout=60, env=env)
        assert r.returncode == 6

    @pytest.mark.parametrize("damage", ["two_hosts", "no_host"])
    def test_a_seal_with_a_bad_host_count_refuses_and_reads_unread(self, writer, damage):
        """review r7 N2: reader and writer parse the host line the same way."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        seal = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL
        lines = seal.read_text().split("\n")
        if damage == "two_hosts":
            lines.insert(1, "host other-box")
        else:
            lines = [ln for ln in lines if not ln.startswith("host ")]
        seal.write_text("\n".join(lines))
        assert si.read_identity_seal(home)[0] == "unread"
        k.unlink()
        assert run().returncode == 6

    def test_an_exempt_suffix_identity_is_never_sealed(self, writer):
        """review r7 N3: identity_notes.md (64 bytes) sealed, then wedged exit 6
        while the audit read CLEAN. Writer and audit now share the exemption."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        notes = _plant(home, ".config/meshforge/identity_notes.MD")
        assert run().returncode == 0
        state, seal = si.read_identity_seal(home)
        assert "~/.config/meshforge/identity_notes.MD" not in seal.sha
        notes.write_text("edited, now longer than 64 bytes " * 3)
        assert run().returncode == 0
        assert audit(home=home, etc=etc).findings == []

    @pytest.mark.parametrize("how", ["truncate_identity", "empty_key_extra",
                                     "two_host_lines", "identity_to_dir"])
    def test_writer_refusal_implies_audit_not_clean_until_healed(self, writer, how):
        """review r8 I1 (the seam): rc 6 must NEVER sit beside a CLEAN audit,
        whatever rule made the writer refuse — it leaves a witness."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        sk = _plant(home, ".config/rnodeconf/firmware/signing.key", size=200)
        assert run().returncode == 0
        good_k, good_sk = k.read_bytes(), sk.read_bytes()
        seal = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL
        good_seal = seal.read_bytes()
        if how == "truncate_identity":
            k.write_bytes(b"\0" * 10)
        elif how == "empty_key_extra":
            sk.write_bytes(b"")
        elif how == "two_host_lines":
            seal.write_text(seal.read_text().replace("\nblob ", "\nhost x\nblob ", 1))
        else:
            k.unlink()
            k.mkdir()
        r = run()
        assert r.returncode == 6, r.stderr
        res = audit(home=home, etc=etc)
        assert res.exit_code != 0
        assert any(kind == "backup_writer_refuses" for kind, _ in res.findings), res
        # heal -> a good run clears the witness and the audit is clean again
        if how == "identity_to_dir":
            k.rmdir()
        k.write_bytes(good_k)
        sk.write_bytes(good_sk)
        seal.write_bytes(good_seal)
        assert run().returncode == 0
        assert not (home / si.IDENTITY_BACKUP_REFUSED).exists()
        assert audit(home=home, etc=etc).findings == []

    def test_an_emptied_env_file_is_backed_up_not_refused(self, writer):
        """review r8 I1(a): an EnvironmentFile is cleared by emptying it."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        env = home / ".config/meshforge/mini_dudeai.env"
        env.write_text("A=1\n")
        assert run().returncode == 0
        env.write_text("")
        assert run().returncode == 0
        state, seal = si.read_identity_seal(home)
        assert state == "live" and "~/.config/meshforge/mini_dudeai.env" in seal.sha
        assert audit(home=home, etc=etc).findings == []

    @pytest.mark.parametrize("what", ["root", "file"])
    def test_a_key_moved_behind_a_symlink_stays_sealed(self, writer, tmp_path, what):
        """review r8 I1(b): the SD-to-SSD move — find did not follow links."""
        import shutil
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        ssd = tmp_path / "ssd"
        ssd.mkdir()
        if what == "root":
            shutil.move(str(home / ".reticulum"), str(ssd / "reticulum"))
            (home / ".reticulum").symlink_to(ssd / "reticulum")
        else:
            shutil.move(str(k), str(ssd / "transport_identity"))
            k.symlink_to(ssd / "transport_identity")
        r = run()
        assert r.returncode == 0, r.stderr
        res = audit(home=home, etc=etc)
        assert res.findings == [] and res.identity_layer == "live", res

    def test_a_failed_run_leaves_no_temp_files_and_success_clears_prev(self, writer):
        """review r8 N1/N4/N7."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        env = home / ".config/meshforge/mini_dudeai.env"
        env.write_text("A=1\n")
        assert run().returncode == 0
        out = home / si.IDENTITY_BACKUP_OUT
        manifest_before = (out / "MANIFEST.txt").read_bytes()
        env.write_text("A=2\n")
        assert run(fail_gpg=True).returncode != 0
        assert not (out / ".blob.new").exists() and not (out / ".seal.new").exists()
        assert (out / ".seal.prev").exists()
        assert (out / "MANIFEST.txt").read_bytes() == manifest_before
        assert run().returncode == 0
        assert not (out / ".seal.prev").exists()

    @pytest.mark.parametrize("lang", ["en_US.UTF-8", "C.UTF-8"])
    def test_the_guard_sees_a_non_utf8_name_in_a_utf8_locale(self, writer, lang):
        """review r9 I1: grep called the seal binary and skipped that line."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        d = home / ".nomadnetwork" / "storage"
        d.mkdir(parents=True)
        odd = os.path.join(os.fsencode(d), b"identity_caf\xe9")
        with open(odd, "wb") as f:
            f.write(b"\4" * 64)
        assert run(LANG=lang, LC_ALL=lang).returncode == 0
        os.unlink(odd)
        r = run(LANG=lang, LC_ALL=lang)
        assert r.returncode == 6, r.stderr
        assert audit(home=home, etc=etc).exit_code == 1

    @pytest.mark.parametrize("how", ["exit1_unreadable_extra", "exit3_no_passphrase"])
    def test_any_failing_exit_leaves_a_witness(self, writer, how):
        """review r9 I2: exits 1/3 left nothing; the audit read CLEAN."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        if how == "exit3_no_passphrase":
            (home / ".config/meshforge/.rns_backup_passphrase").unlink()
            want = 3
        else:
            env = home / ".config/meshanchor/chat_pane.env"
            env.parent.mkdir(parents=True, exist_ok=True)
            env.write_text("x")
            env.chmod(0)
            want = 1
        try:
            r = run()
        finally:
            for f in (home / ".config/meshanchor/chat_pane.env",):
                if f.exists():
                    f.chmod(0o600)
        assert r.returncode == want, r.stderr
        res = audit(home=home, etc=etc)
        assert ("backup_writer_failed", "~/" + si.IDENTITY_BACKUP_REFUSED) in res.findings
        if how == "exit3_no_passphrase":
            assert "no passphrase file" in (home / si.IDENTITY_BACKUP_REFUSED).read_text()
            (home / ".config/meshforge/.rns_backup_passphrase").write_text("test-pass\n")
        assert run().returncode == 0
        assert audit(home=home, etc=etc).findings == []

    def test_a_held_lock_leaves_the_witness_alone_and_the_stamp_ages(self, writer):
        import fcntl
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        ok = home / si.IDENTITY_BACKUP_OK
        m = ok.stat().st_mtime_ns
        lock = home / ".local/state/meshforge/ib-writer.lock"
        with open(lock, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert run().returncode == 75
        assert not (home / si.IDENTITY_BACKUP_REFUSED).exists()
        assert ok.stat().st_mtime_ns == m            # not a success
        os.utime(ok, (1_000_000, 1_000_000))         # ... and a forever-hung run
        assert any(k == "backup_writer_stale" for k, _ in audit(home=home, etc=etc).findings)

    @pytest.mark.parametrize("hang_in", ["hostname", "find"])
    def test_a_killed_run_is_never_recorded_as_a_success(self, writer, tmp_path, hang_in):
        """review r10 I1: the EXIT trap of a TERM-killed run saw $? = 0 and
        touched the success stamp + erased the failure witness."""
        import signal
        import time
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        ok = home / si.IDENTITY_BACKUP_OK
        os.utime(ok, (time.time() - 30 * 3600,) * 2)       # 30 h: already stale
        before = ok.stat().st_mtime_ns
        hang = tmp_path / "hangbin"
        hang.mkdir()
        real = subprocess.run(["bash", "-c", f"command -v {hang_in}"],
                              capture_output=True, text=True).stdout.strip()
        (hang / hang_in).write_text(f"#!/bin/sh\nsleep 2\nexec {real} \"$@\"\n")
        (hang / hang_in).chmod(0o755)
        p = subprocess.Popen(
            ["bash", str(tmp_path / "identity_backup.sh")], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"HOME": str(home), "PATH": f"{hang}:" + os.environ["PATH"],
                 "TMPDIR": str(tmp_path / "tmpdir"), "GNUPGHOME": str(tmp_path / "gnupg")})
        time.sleep(0.7)
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=30) != 0
        assert ok.stat().st_mtime_ns == before                   # NOT refreshed
        res = audit(home=home, etc=etc)
        assert ("backup_writer_failed", "~/" + si.IDENTITY_BACKUP_REFUSED) in res.findings
        assert any(k == "backup_writer_stale" for k, _ in res.findings)

    def test_the_plaintext_tarball_never_outlives_the_run(self, writer, tmp_path):
        """review r10 N1: the key tarball is staged in $TMP — success or not."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        assert list((tmp_path / "tmpdir").iterdir()) == []
        (home / ".config/meshforge/mini_dudeai.env").write_text("A=1\n")
        assert run(fail_gpg=True).returncode != 0
        assert list((tmp_path / "tmpdir").iterdir()) == []
        out = home / si.IDENTITY_BACKUP_OUT
        assert not (out / ".blob.new").exists() and not (out / ".seal.new").exists()

    def test_a_retired_key_drops_only_on_purpose(self, writer, tmp_path):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        k = _plant(home, ".config/meshforge/lab_echo_identity")
        assert run().returncode == 0
        k.unlink()
        assert run().returncode == 6
        r = subprocess.run(
            ["bash", str(tmp_path / "identity_backup.sh")], capture_output=True, text=True,
            timeout=60, env={"HOME": str(home), "PATH": os.environ["PATH"],
                             "GNUPGHOME": str(tmp_path / "gnupg"),
                             "IDENTITY_BACKUP_ALLOW_DROP": "1"})
        assert r.returncode == 0, r.stderr
        res = audit(home=home, etc=etc)
        assert res.findings == [] and res.identity_layer == "live"

    def test_an_edited_sealed_config_file_is_not_a_key_finding(self, writer):
        """review r6 N1: mini_dudeai.env edited between runs."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        env = home / ".config/meshforge/mini_dudeai.env"
        env.write_text("A=1\n")
        assert run().returncode == 0
        env.write_text("A=2\n")
        assert audit(home=home, etc=etc).findings == []
        env.unlink()
        assert ("sealed_key_missing", "~/.config/meshforge/mini_dudeai.env") in \
            audit(home=home, etc=etc).findings

    def test_an_empty_blob_reseals(self, writer):
        """review r6 N3: the gate's -s blob check."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        blob = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB
        blob.write_bytes(b"")
        seal = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL
        import hashlib
        empty = hashlib.sha256(b"").hexdigest()
        lines = seal.read_text().split("\n")
        seal.write_text("\n".join(("blob " + empty) if ln.startswith("blob ") else ln
                                  for ln in lines))
        assert run().returncode == 0
        assert blob.stat().st_size > 0
        assert si.read_identity_seal(home)[0] == "live"

    def test_a_sealed_extra_key_replaced_by_a_dir_is_missing(self, writer):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        sk = _plant(home, ".config/rnodeconf/firmware/signing.key", size=200)
        assert run().returncode == 0
        sk.unlink()
        sk.mkdir()
        assert ("sealed_key_missing", "~/.config/rnodeconf/firmware/signing.key") \
            in audit(home=home, etc=etc).findings

    def test_a_damaged_seal_with_a_nul_is_resealed(self, writer):
        """review r5 N1: $(cat) dropped the NUL, the gate matched forever."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        seal = home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL
        seal.write_bytes(seal.read_bytes().replace(b"blob ", b"blob \0", 1))
        assert si.read_identity_seal(home)[0] == "unread"
        assert run().returncode == 0
        assert si.read_identity_seal(home)[0] == "live"

    @pytest.mark.parametrize("name", [b"caf\xe9_identity", "a\u2028b_identity".encode(),
                                      b"a\x0cb_identity"])
    def test_unusual_but_safe_names_seal_and_read_covered(self, writer, name):
        """review r5 N2 (non-UTF-8) + the split('\\n') pin (U+2028, \\x0c)."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        d = home / ".config" / "meshforge"
        with open(os.path.join(os.fsencode(d), name), "wb") as f:
            f.write(b"\3" * 64)
        r = run()
        assert r.returncode == 0, r.stderr
        res = audit(home=home, etc=etc)
        assert res.identity_layer == "live" and res.findings == [], res

    def test_the_seal_never_trusts_sha256sum_name_printing(self, writer, tmp_path):
        """CI 12-02 (Ubuntu 26.04): uutils sha256sum printed a non-UTF-8 FILE
        NAME lossily (U+FFFD), so the seal named a path that does not exist.
        Simulated: a sha256sum that mangles names it is GIVEN; stdin untouched."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        d = home / ".config" / "meshforge"
        with open(os.path.join(os.fsencode(d), b"caf\xe9_identity"), "wb") as f:
            f.write(b"\3" * 64)
        real = subprocess.run(["bash", "-c", "command -v sha256sum"],
                              capture_output=True, text=True).stdout.strip()
        fb = tmp_path / "lossybin"
        fb.mkdir()
        (fb / "sha256sum").write_text(
            "#!/bin/bash\n"
            f'if [ $# -eq 0 ]; then exec {real}; fi\n'
            f'{real} "$@" | LC_ALL=C sed "s/\\xe9/\\xef\\xbf\\xbd/g"\n')
        (fb / "sha256sum").chmod(0o755)
        r = run(PATH=f"{fb}:" + os.environ["PATH"])
        assert r.returncode == 0, r.stderr
        res = audit(home=home, etc=etc)
        assert res.identity_layer == "live" and res.findings == [], res

    @pytest.mark.parametrize("bad", ["new\nline_identity", "car\rret_identity"])
    def test_newline_and_cr_names_are_left_out(self, writer, bad):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        _plant(home, f".config/meshforge/{bad}")
        r = run()
        assert r.returncode == 5 and "unsafe file name" in r.stderr
        assert sorted(audit(home=home, etc=etc).findings) == sorted([
            ("identity_uncovered", f"~/.config/meshforge/{bad}"),
            ("backup_writer_failed", "~/" + si.IDENTITY_BACKUP_REFUSED),
            ("backup_writer_stale", "~/" + si.IDENTITY_BACKUP_OK + " (no success recorded)")])

    def test_exit_5_holds_on_the_unchanged_steady_state(self, writer):
        """review r5: the no-change gate path must keep saying 5."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        _plant(home, ".config/meshforge/back\\slash_identity")
        assert run().returncode == 5
        m = (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB).stat().st_mtime_ns
        assert run().returncode == 5
        assert (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_BLOB).stat().st_mtime_ns == m

    def test_only_unsafe_names_is_exit_4(self, writer):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/back\\slash_identity")
        assert run().returncode == 4

    def test_a_held_lock_refuses_75(self, writer):
        import fcntl
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        lock = home / ".local/state/meshforge/ib-writer.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = run()
        assert r.returncode == 75
        assert not (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL).exists()

    def test_seal_and_blob_are_owner_only(self, writer):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        out = home / si.IDENTITY_BACKUP_OUT
        for n in (si.IDENTITY_BACKUP_SEAL, si.IDENTITY_BACKUP_BLOB):
            assert ((out / n).stat().st_mode & 0o077) == 0, n

    def test_an_odd_name_is_left_out_loudly_and_named_by_the_audit(self, writer):
        """review r4 N2: one odd name must not blind the whole layer."""
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        _plant(home, ".config/meshforge/back\\slash_identity")
        r = run()
        assert r.returncode == 5 and "unsafe file name" in r.stderr
        res = audit(home=home, etc=etc)
        assert res.identity_layer == "live"
        # exit 5 is not a success: the run witness says so too (review r9)
        assert sorted(res.findings) == sorted([
            ("identity_uncovered", "~/.config/meshforge/back\\slash_identity"),
            ("backup_writer_failed", "~/" + si.IDENTITY_BACKUP_REFUSED),
            ("backup_writer_stale", "~/" + si.IDENTITY_BACKUP_OK + " (no success recorded)")])

    def test_sealed_keys_audit_clean_and_a_rerun_does_not_reseal(self, writer):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        r1 = run()
        assert r1.returncode == 0, r1.stderr
        out = home / si.IDENTITY_BACKUP_OUT
        assert (out / si.IDENTITY_BACKUP_SEAL).read_text().count("\nhost ") == 1
        res = audit(home=home, etc=etc)
        assert res.identity_layer == "live" and res.findings == [], res
        m = (out / si.IDENTITY_BACKUP_BLOB).stat().st_mtime_ns
        assert run().returncode == 0
        assert (out / si.IDENTITY_BACKUP_BLOB).stat().st_mtime_ns == m

    def test_a_changed_key_is_resealed(self, writer):
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        k.write_bytes(b"\1" * 64)
        assert ("identity_differs_from_backup", "~/.config/meshforge/gateway_identity") \
            in audit(home=home, etc=etc).findings
        assert run().returncode == 0
        assert audit(home=home, etc=etc).findings == []

    @staticmethod
    def _sealed_blob(home):
        text = (home / si.IDENTITY_BACKUP_OUT / si.IDENTITY_BACKUP_SEAL).read_text()
        return re.search(r"^blob ([0-9a-f]{64})$", text, re.M).group(1)

    def test_a_changed_key_reseals_keeps_the_old_blob_and_is_SAID(self, writer, tmp_path):
        """D1 (operator 12-02): a changed key reseals without asking — never
        silently, and the previous blob is KEPT on disk (r1: not 'in git')."""
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        notice = home / si.IDENTITY_BACKUP_CHANGED
        assert not notice.exists()                    # a first seal is not a change
        out = home / si.IDENTITY_BACKUP_OUT
        old_bytes = (out / si.IDENTITY_BACKUP_BLOB).read_bytes()
        old_id = self._sealed_blob(home)[:12]
        k.write_bytes(b"\1" * 64)
        r = run()
        assert r.returncode == 0, r.stderr
        assert "CHANGED" in r.stderr
        assert (out / f"prev-{old_id}.gpg").read_bytes() == old_bytes
        entries = [ln.split(" ", 2) for ln in notice.read_text().splitlines()
                   if not ln.startswith("#")]
        assert [(e[1], e[2]) for e in entries] == [(old_id, str(k))]
        res = audit(home=home, etc=etc)
        assert res.findings == [] and res.exit_code == 0, res
        assert res.notices == [("key_changed", "~/.config/meshforge/gateway_identity"
                                f" · previous key kept: prev-{old_id}.gpg")]
        m = notice.stat().st_mtime_ns
        assert run().returncode == 0                  # unchanged rerun: notice untouched
        assert notice.stat().st_mtime_ns == m

    def test_a_second_change_adds_to_the_notice(self, writer):
        """r1: the 2nd key change in a week rewrote the notice, dropping the 1st."""
        home, etc, run = writer
        etc.mkdir()
        a = _plant(home, ".config/meshforge/gateway_identity")
        b = _plant(home, ".reticulum/storage/transport_identity")
        assert run().returncode == 0
        a.write_bytes(b"\1" * 64)
        assert run().returncode == 0
        b.write_bytes(b"\2" * 64)
        assert run().returncode == 0
        kinds = [k for k, _ in audit(home=home, etc=etc).notices]
        assert kinds == ["key_changed", "key_changed"]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores dir permissions")
    def test_a_notice_that_cannot_be_written_leaves_the_old_seal(self, writer):
        """r1: the notice landed AFTER the swap; a run dying there lost it for
        good (the next run's gate matched). Now the seal is untouched."""
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        before = self._sealed_blob(home)
        k.write_bytes(b"\1" * 64)
        state = home / ".local/state/meshforge"
        state.chmod(0o555)
        try:
            assert run().returncode != 0
        finally:
            state.chmod(0o755)
        assert self._sealed_blob(home) == before      # not resealed
        assert run().returncode == 0                   # the change is seen AGAIN
        assert [n for n, _ in audit(home=home, etc=etc).notices] == ["key_changed"]

    def test_an_expired_twin_never_suppresses_a_sealed_change(self, writer):
        """Fable r2: dedupe read the UNFILTERED file — a change whose reseal
        failed for > NOTICE_S was sealed with no notice at all."""
        import time
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        k.write_bytes(b"\1" * 64)
        assert run(fail_gpg=True).returncode != 0
        notice = home / si.IDENTITY_BACKUP_CHANGED
        old = int(time.time()) - si.IDENTITY_BACKUP_NOTICE_S - 3600
        notice.write_text("".join(
            (f"{old} " + ln.split(" ", 1)[1] + "\n") if not ln.startswith("#") else ln + "\n"
            for ln in notice.read_text().splitlines()))
        assert run().returncode == 0
        assert [k_ for k_, _ in audit(home=home, etc=etc).notices] == ["key_changed"]

    def test_a_junk_prev_file_is_replaced_by_the_real_old_blob(self, writer):
        """Fable r2: any non-empty prev-<id>.gpg was trusted as the old key."""
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        out = home / si.IDENTITY_BACKUP_OUT
        old_bytes = (out / si.IDENTITY_BACKUP_BLOB).read_bytes()
        prev = out / f"prev-{self._sealed_blob(home)[:12]}.gpg"
        prev.write_bytes(b"junk")
        k.write_bytes(b"\1" * 64)
        assert run().returncode == 0
        assert prev.read_bytes() == old_bytes

    def test_a_retried_change_is_one_entry(self, writer):
        """Fable r3: the in-window dedupe line had no test (a mutant survived)."""
        home, etc, run = writer
        etc.mkdir()
        k = _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        k.write_bytes(b"\1" * 64)
        assert run(fail_gpg=True).returncode != 0
        assert run(fail_gpg=True).returncode != 0
        assert run().returncode == 0
        lines = [ln for ln in (home / si.IDENTITY_BACKUP_CHANGED).read_text().splitlines()
                 if not ln.startswith("#")]
        assert len(lines) == 1, lines

    def test_a_forced_reseal_with_no_change_says_nothing(self, writer):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        assert run().returncode == 0
        assert run(IDENTITY_BACKUP_FORCE_RESEAL="1").returncode == 0
        assert not (home / si.IDENTITY_BACKUP_CHANGED).exists()

    def test_a_failed_seal_leaves_no_seal(self, writer, tmp_path):
        home, etc, run = writer
        etc.mkdir()
        _plant(home, ".config/meshforge/gateway_identity")
        out = home / si.IDENTITY_BACKUP_OUT
        out.mkdir(parents=True)
        (out / si.IDENTITY_BACKUP_BLOB).mkdir()   # the rename onto it fails
        r = run()
        assert r.returncode != 0
        assert not (out / si.IDENTITY_BACKUP_SEAL).exists()
        assert audit(home=home, etc=etc).identity_layer == "absent"


class TestRunWitness:
    """review r9: ONE witness for every writer exit + an aged success stamp."""

    def test_empty_witness_is_a_failure_finding(self, tree):
        home, etc = tree
        w = home / si.IDENTITY_BACKUP_REFUSED
        w.parent.mkdir(parents=True, exist_ok=True)
        w.write_text("# identity_backup rc=3 x: no passphrase file\n")
        assert ("backup_writer_failed", "~/" + si.IDENTITY_BACKUP_REFUSED) in \
            audit(home=home, etc=etc).findings

    def test_witness_paths_become_findings(self, tree):
        home, etc = tree
        w = home / si.IDENTITY_BACKUP_REFUSED
        w.parent.mkdir(parents=True, exist_ok=True)
        w.write_text(f"# rc=6\n{home}/.reticulum/storage/transport_identity\n")
        assert ("backup_writer_refuses", "~/.reticulum/storage/transport_identity") in \
            audit(home=home, etc=etc).findings

    @pytest.mark.parametrize("age_h,kind", [(None, "stale"), (30, "stale"),
                                           (-5, "unknown"), (2, "ok")])
    def test_the_success_stamp_is_aged(self, tree, age_h, kind):
        import time
        home, etc = tree
        _manifest(home, [])
        ok = home / si.IDENTITY_BACKUP_OK
        if age_h is None:
            ok.unlink()
        else:
            t = time.time() - age_h * 3600
            os.utime(ok, (t, t))
        r = audit(home=home, etc=etc)
        stale = [f for f in r.findings if f[0] == "backup_writer_stale"]
        if kind == "stale":
            assert stale and r.exit_code == 1
        elif kind == "unknown":
            assert not stale and r.exit_code == 2
        else:
            assert r.findings == [] and r.exit_code == 0


def test_stale_threshold_spans_several_missed_runs():
    """review r10 N2: the writer runs every 6 h; one missed run must not page."""
    assert 3 * 6 * 3600 <= si.IDENTITY_BACKUP_STALE_S <= 48 * 3600


class TestKeyChangeNotice:
    """The reader half of the D1 notice: key-shaped paths only, for a week."""

    KEY = ".config/meshforge/gateway_identity"

    def _notice(self, home, entries):
        """entries: (age_s, kept_id_or_dash, abs_path)."""
        import time
        p = home / si.IDENTITY_BACKUP_CHANGED
        p.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        p.write_text("# notice\n" + "".join(f"{now - age} {kept} {path}\n"
                                             for age, kept, path in entries))
        return p

    def _kept(self, home):
        """A kept copy whose content IS the blob its name claims (r2)."""
        import hashlib
        out = home / si.IDENTITY_BACKUP_OUT
        out.mkdir(parents=True, exist_ok=True)
        kid = hashlib.sha256(b"old blob").hexdigest()[:12]
        (out / f"prev-{kid}.gpg").write_bytes(b"old blob")
        return kid

    def _read(self, home):
        res = si.AuditResult()
        si._read_key_changes(res, home)
        return res

    def test_an_edited_config_file_is_not_news(self, tmp_path):
        home = tmp_path / "home"
        kid = self._kept(home)
        self._notice(home, [(0, kid, str(home / ".config/meshforge/mini_dudeai.env")),
                            (0, kid, str(home / self.KEY))])
        res = self._read(home)
        assert res.notices == [("key_changed", f"~/{self.KEY} · previous key kept: prev-{kid}.gpg")]
        assert res.exit_code == 0

    def test_a_week_old_entry_is_retired_by_its_own_stamp(self, tmp_path):
        home = tmp_path / "home"
        kid = self._kept(home)
        self._notice(home, [(si.IDENTITY_BACKUP_NOTICE_S + 60, kid, str(home / self.KEY)),
                            (60, kid, str(home / ".reticulum/storage/transport_identity"))])
        assert [d.split(" ")[0] for _, d in self._read(home).notices] == [
            "~/.reticulum/storage/transport_identity"]

    def test_a_future_stamp_is_shown_and_said(self, tmp_path):
        """#6: a clock that went backward never hides (or silently keeps) it."""
        home = tmp_path / "home"
        kid = self._kept(home)
        self._notice(home, [(-30 * 24 * 3600, kid, str(home / self.KEY))])
        [(kind, detail)] = self._read(home).notices
        assert kind == "key_changed" and "clock?" in detail

    @pytest.mark.parametrize("kept", ["-", "aaaaaaaaaaaa"])   # never kept / gone from disk
    def test_an_old_key_not_kept_is_a_finding(self, tmp_path, kept):
        home = tmp_path / "home"
        self._notice(home, [(0, kept, str(home / self.KEY))])
        res = self._read(home)
        assert res.notices == []
        assert res.findings == [("key_changed_old_lost", f"~/{self.KEY} · previous key NOT kept")]

    def test_malformed_is_unknown_never_quiet(self, tmp_path):
        home = tmp_path / "home"
        p = home / si.IDENTITY_BACKUP_CHANGED
        p.parent.mkdir(parents=True)
        p.write_text("garbage line\n")
        res = self._read(home)
        assert res.unreadable and res.exit_code == 2

    def test_absent_is_quiet_and_unreadable_is_said(self, tmp_path):
        home = tmp_path / "home"
        res = self._read(home)
        assert res.notices == [] and res.unreadable == []
        p = self._notice(home, [(0, "-", "/x/gateway_identity")])
        p.chmod(0)
        try:
            if os.access(p, os.R_OK):
                pytest.skip("root reads mode-0 files")
            si._read_key_changes(res, home)
        finally:
            p.chmod(0o644)
        assert res.unreadable == ["~/" + si.IDENTITY_BACKUP_CHANGED]

    def test_writer_and_reader_share_the_window(self):
        """#5: two consumers of one constant."""
        src = (REPO / "scripts" / "identity_backup.sh").read_text()
        assert re.search(r"^NOTICE_S=(\d+)$", src, re.M).group(1) == str(si.IDENTITY_BACKUP_NOTICE_S)


class TestKeyChangeNoticeR2:
    """Fable r2 reader nits."""

    def test_a_kept_copy_that_is_not_the_blob_is_a_finding(self, tmp_path):
        import time
        home = tmp_path / "home"
        out = home / si.IDENTITY_BACKUP_OUT
        out.mkdir(parents=True)
        (out / "prev-0123456789ab.gpg").write_bytes(b"")          # truncated
        p = home / si.IDENTITY_BACKUP_CHANGED
        p.parent.mkdir(parents=True)
        p.write_text(f"{int(time.time())} 0123456789ab {home}/.config/meshforge/gateway_identity\n")
        res = si.AuditResult()
        si._read_key_changes(res, home)
        assert res.notices == [] and [k for k, _ in res.findings] == ["key_changed_old_lost"]

    @pytest.mark.parametrize("epoch", ["\u00b2", "9" * 5000])
    def test_an_isdigit_lookalike_reads_unknown_not_a_crash(self, tmp_path, epoch):
        home = tmp_path / "home"
        p = home / si.IDENTITY_BACKUP_CHANGED
        p.parent.mkdir(parents=True)
        p.write_text(f"{epoch} - /x/gateway_identity\n")
        res = si.AuditResult()
        si._read_key_changes(res, home)
        assert res.unreadable and res.exit_code == 2


def test_fix2_honest_verdict_history_is_a_listed_bounded_record():
    """Fix 2 (12-21): the per-SHA honest_status record is soak EVIDENCE, not
    regenerable state — its own spec, a named pruner, never `meshforge_state`'s
    'regenerates' reason."""
    spec = next(s for s in si.INVENTORY
                if s.path == "~/.local/state/meshforge/honest_verdicts.jsonl")
    assert spec.kind == "history" and spec.pruner and "soak" in spec.reason
