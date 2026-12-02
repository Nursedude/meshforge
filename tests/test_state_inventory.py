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

    def test_identity_under_identity_backup_root_is_covered(self, tree):
        home, etc = tree
        _plant(home, ".config/meshforge/some_new_identity")
        assert audit(home=home, etc=etc).findings == []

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

    def test_listed_key_file_is_covered(self, tree):
        home, etc = tree
        _plant(home, ".config/rnodeconf/firmware/signing.key", size=634)
        assert audit(home=home, etc=etc).findings == []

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
        assert r.opaque == ["/etc/meshtasticd/ssl"] and r.unreadable == []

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

    def test_deciding_kinds_carry_a_reason(self):
        for s in INVENTORY:
            if s.kind in si.KEY_DECIDING_KINDS and not s.layers:
                assert s.reason, s
