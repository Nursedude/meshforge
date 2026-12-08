"""
Tests for path utilities.

Run: python3 -m pytest tests/test_paths.py -v
"""

import pytest
import os
from pathlib import Path
from unittest.mock import patch

from utils.paths import get_real_user_home, get_real_username


class TestGetRealUserHome:
    """Tests for get_real_user_home function."""

    def test_normal_user(self):
        """Test returns home when running as normal user."""
        with patch.dict(os.environ, {}, clear=True):
            # Remove SUDO_USER if present
            if 'SUDO_USER' in os.environ:
                del os.environ['SUDO_USER']

            result = get_real_user_home()

            assert isinstance(result, Path)
            assert result.exists() or str(result).startswith('/home/')

    def test_with_sudo_user(self):
        """Test returns real user home when running with sudo."""
        with patch.dict(os.environ, {'SUDO_USER': 'testuser'}):
            result = get_real_user_home()

            assert result == Path('/home/testuser')

    def test_sudo_user_root(self):
        """Test handles SUDO_USER=root correctly."""
        # Clear LOGNAME too — get_real_user_home() falls through to LOGNAME
        # before Path.home(), and GitHub Actions runners export
        # LOGNAME=runner which would otherwise short-circuit the test.
        with patch.dict(os.environ, {'SUDO_USER': 'root', 'LOGNAME': 'root'}):
            with patch('pathlib.Path.home') as mock_home:
                mock_home.return_value = Path('/root')
                result = get_real_user_home()

                # Should fall back to Path.home() when SUDO_USER is root
                assert result == Path('/root')

    def test_empty_sudo_user(self):
        """Test handles empty SUDO_USER."""
        # See test_sudo_user_root — clear LOGNAME so the Path.home() fall-
        # through is actually exercised on CI hosts that set LOGNAME.
        with patch.dict(os.environ, {'SUDO_USER': '', 'LOGNAME': ''}):
            with patch('pathlib.Path.home') as mock_home:
                mock_home.return_value = Path('/home/default')
                result = get_real_user_home()

                # Empty SUDO_USER should fall back
                assert result == Path('/home/default')


class TestGetRealUsername:
    """Tests for get_real_username function."""

    def test_normal_user(self):
        """Test returns current user when not running with sudo."""
        with patch.dict(os.environ, {'USER': 'normaluser'}, clear=False):
            if 'SUDO_USER' in os.environ:
                del os.environ['SUDO_USER']

            result = get_real_username()

            assert isinstance(result, str)
            assert len(result) > 0

    def test_with_sudo_user(self):
        """Test returns real username when running with sudo."""
        with patch.dict(os.environ, {'SUDO_USER': 'realuser', 'USER': 'root'}):
            result = get_real_username()

            assert result == 'realuser'


class TestReticulumPathsDiscovery:
    """Tests for ETC_DISCOVERY directory in ReticulumPaths."""

    def test_discovery_constant_exists(self):
        """ETC_DISCOVERY path constant is defined."""
        from utils.paths import ReticulumPaths
        assert ReticulumPaths.ETC_DISCOVERY == (
            Path('/etc/reticulum/storage/discovery')
        )

    def test_ensure_system_dirs_creates_discovery(self, tmp_path):
        """ensure_system_dirs creates the discovery directory."""
        from utils.paths import ReticulumPaths

        # Temporarily override class paths to use tmp_path
        orig_base = ReticulumPaths.ETC_BASE
        orig_storage = ReticulumPaths.ETC_STORAGE
        orig_discovery = ReticulumPaths.ETC_DISCOVERY
        orig_ratchets = ReticulumPaths.ETC_RATCHETS
        orig_resources = ReticulumPaths.ETC_RESOURCES
        orig_cache = ReticulumPaths.ETC_CACHE
        orig_announce = ReticulumPaths.ETC_ANNOUNCE_CACHE
        orig_ifaces = ReticulumPaths.ETC_INTERFACES

        try:
            ReticulumPaths.ETC_BASE = tmp_path / 'reticulum'
            ReticulumPaths.ETC_STORAGE = tmp_path / 'reticulum' / 'storage'
            ReticulumPaths.ETC_DISCOVERY = (
                tmp_path / 'reticulum' / 'storage' / 'discovery'
            )
            ReticulumPaths.ETC_RATCHETS = (
                tmp_path / 'reticulum' / 'storage' / 'ratchets'
            )
            ReticulumPaths.ETC_RESOURCES = (
                tmp_path / 'reticulum' / 'storage' / 'resources'
            )
            ReticulumPaths.ETC_CACHE = (
                tmp_path / 'reticulum' / 'storage' / 'cache'
            )
            ReticulumPaths.ETC_ANNOUNCE_CACHE = (
                tmp_path / 'reticulum' / 'storage' / 'cache' / 'announces'
            )
            ReticulumPaths.ETC_INTERFACES = (
                tmp_path / 'reticulum' / 'interfaces'
            )

            result = ReticulumPaths.ensure_system_dirs()

            assert result is True
            assert ReticulumPaths.ETC_DISCOVERY.is_dir()
        finally:
            ReticulumPaths.ETC_BASE = orig_base
            ReticulumPaths.ETC_STORAGE = orig_storage
            ReticulumPaths.ETC_DISCOVERY = orig_discovery
            ReticulumPaths.ETC_RATCHETS = orig_ratchets
            ReticulumPaths.ETC_RESOURCES = orig_resources
            ReticulumPaths.ETC_CACHE = orig_cache
            ReticulumPaths.ETC_ANNOUNCE_CACHE = orig_announce
            ReticulumPaths.ETC_INTERFACES = orig_ifaces


class TestPathConsistency:
    """Test consistency between path functions."""

    def test_home_contains_username(self):
        """Test that home path is consistent with username."""
        with patch.dict(os.environ, {'SUDO_USER': 'wh6gxz'}):
            home = get_real_user_home()
            user = get_real_username()

            assert user in str(home)


# =============================================================================
# ReticulumPaths Discovery (added for diagnostics/Q&A)
# =============================================================================


class TestReticulumPathsResolution:
    """Test ReticulumPaths config resolution order and edge cases.

    These tests validate the 3-tier resolution that mirrors RNS.Reticulum.__init__:
      1. /etc/reticulum/config (system-wide)
      2. ~/.config/reticulum/config (XDG-style)
      3. ~/.reticulum/config (traditional fallback)

    Critical for diagnostics: when a user says "I edited my config but nothing
    changed", the answer is usually that they edited the wrong file.
    """

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/wh6gxz'))
    def test_etc_reticulum_highest_priority(self, mock_home):
        """System-wide /etc/reticulum wins when both dir and config file exist."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) == '/etc/reticulum'

        def mock_is_file(self_path):
            return str(self_path) == '/etc/reticulum/config'

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                assert ReticulumPaths.get_config_dir() == Path('/etc/reticulum')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/<user>'))
    def test_xdg_when_etc_missing(self, mock_home):
        """XDG config wins when /etc/reticulum doesn't exist."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) in ('/home/<user>/.config/reticulum',)

        def mock_is_file(self_path):
            return str(self_path) == '/home/<user>/.config/reticulum/config'

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                assert ReticulumPaths.get_config_dir() == Path('/home/<user>/.config/reticulum')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/<user>'))
    def test_traditional_fallback(self, mock_home):
        """~/.reticulum is the fallback when nothing else exists."""
        from utils.paths import ReticulumPaths

        with patch.object(Path, 'is_dir', return_value=False):
            with patch.object(Path, 'is_file', return_value=False):
                result = ReticulumPaths.get_config_dir()
                assert result == Path('/home/<user>/.reticulum')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/<user>'))
    def test_config_file_returned_from_config_dir(self, mock_home):
        """get_config_file() appends 'config' to get_config_dir()."""
        from utils.paths import ReticulumPaths

        with patch.object(Path, 'is_dir', return_value=False):
            with patch.object(Path, 'is_file', return_value=False):
                result = ReticulumPaths.get_config_file()
                assert result == Path('/home/<user>/.reticulum/config')

    def test_shared_rpc_key_present(self, tmp_path):
        """Pinned rpc_key is returned (64 lowercase hex)."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        key = "bea1bf1aab671abb5aa9a0b7b013c1ddcbe5c7b71dd87e15bd0a7ebdc64fc96a"
        cfg.write_text(f"[reticulum]\n  share_instance = Yes\n  rpc_key = {key}\n")

        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() == key

    def test_shared_rpc_key_legacy_name_ignored(self, tmp_path):
        """Legacy ``shared_instance_rpc_key`` option (ignored by RNS) must NOT be
        honored — RNS 1.1.x parses only ``rpc_key``. Treating the old name as a
        hit would make the helper claim identity-independence that RNS does not
        actually deliver.
        """
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        key = "bea1bf1aab671abb5aa9a0b7b013c1ddcbe5c7b71dd87e15bd0a7ebdc64fc96a"
        cfg.write_text(f"[reticulum]\n  shared_instance_rpc_key = {key}\n")

        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() is None

    def test_shared_rpc_key_absent(self, tmp_path):
        """No key line in config => None (not an error)."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  share_instance = Yes\n")

        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() is None

    def test_shared_rpc_key_malformed_rejected(self, tmp_path):
        """Non-hex or wrong-length key is treated as absent, not returned verbatim."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  rpc_key = not-a-hex-string-xyz\n")

        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() is None

    def test_shared_rpc_key_comment_ignored(self, tmp_path):
        """Commented-out key lines are ignored."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text(
            "[reticulum]\n"
            "# rpc_key = aa" + "bb" * 31 + "\n"
        )
        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() is None

    def test_shared_rpc_key_uppercase_normalized(self, tmp_path):
        """Uppercase hex is accepted and normalized to lowercase."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        key_upper = "BEA1BF1AAB671ABB5AA9A0B7B013C1DDCBE5C7B71DD87E15BD0A7EBDC64FC96A"
        cfg.write_text(f"[reticulum]\n  rpc_key = {key_upper}\n")
        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() == key_upper.lower()

    def test_shared_rpc_key_missing_file(self, tmp_path):
        """Missing config file => None, no exception."""
        from utils.paths import ReticulumPaths

        missing = tmp_path / "does-not-exist"
        with patch.object(ReticulumPaths, 'get_config_file', return_value=missing):
            assert ReticulumPaths.get_shared_rpc_key() is None

    def test_shared_rpc_key_derives_when_no_explicit(self, tmp_path):
        """No explicit rpc_key in config + transport_identity present at
        ``<configdir>/storage/transport_identity`` => derive
        ``Identity.full_hash(transport_identity.private_key)`` (RNS 1.2.0+
        default behavior). Sister-project MeshAnchor commits e226ccbb +
        0a6502b6 traced inbound LXMF DM drop to rpc_key mismatch when this
        derivation fallback was missing.
        """
        try:
            import RNS  # type: ignore
        except ImportError:
            pytest.skip("RNS not installed")
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  share_instance = Yes\n")
        storage = tmp_path / "storage"
        storage.mkdir()
        identity = RNS.Identity()
        identity_path = storage / "transport_identity"
        identity.to_file(str(identity_path))
        expected = RNS.Identity.full_hash(identity.get_private_key()).hex()

        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() == expected

    def test_shared_rpc_key_explicit_wins_over_derivation(self, tmp_path):
        """Explicit rpc_key in config beats the derivation fallback —
        operator pinning is intentional and identity-independent.
        """
        try:
            import RNS  # type: ignore
        except ImportError:
            pytest.skip("RNS not installed")
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        explicit = "ab" * 32
        cfg.write_text(
            "[reticulum]\n"
            f"  rpc_key = {explicit}\n"
        )
        # Lay down a transport_identity that would derive to something else.
        storage = tmp_path / "storage"
        storage.mkdir()
        RNS.Identity().to_file(str(storage / "transport_identity"))

        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_shared_rpc_key() == explicit

    def test_configured_instance_name_default_when_unset(self, tmp_path):
        """Missing ``instance_name`` option => 'default'."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  share_instance = Yes\n")
        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_configured_instance_name() == 'default'

    def test_configured_instance_name_explicit(self, tmp_path):
        """Set ``instance_name`` is returned exactly (trimmed)."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  instance_name = volcano ai rns\n")
        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_configured_instance_name() == 'volcano ai rns'

    def test_configured_instance_name_comment_ignored(self, tmp_path):
        """Commented-out line is ignored — fall back to 'default'."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n# instance_name = shadow\n")
        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_configured_instance_name() == 'default'

    def test_configured_instance_name_empty_value_falls_back(self, tmp_path):
        """``instance_name =`` (no value) => 'default', not empty string."""
        from utils.paths import ReticulumPaths

        cfg = tmp_path / "config"
        cfg.write_text("[reticulum]\n  instance_name = \n")
        with patch.object(ReticulumPaths, 'get_config_file', return_value=cfg):
            assert ReticulumPaths.get_configured_instance_name() == 'default'

    def test_configured_instance_name_missing_file(self, tmp_path):
        """Missing config file => 'default', no exception."""
        from utils.paths import ReticulumPaths

        missing = tmp_path / "does-not-exist"
        with patch.object(ReticulumPaths, 'get_config_file', return_value=missing):
            assert ReticulumPaths.get_configured_instance_name() == 'default'

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/wh6gxz'))
    def test_interfaces_dir_under_config_dir(self, mock_home):
        """get_interfaces_dir() returns config_dir/interfaces."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) == '/etc/reticulum'

        def mock_is_file(self_path):
            return str(self_path) == '/etc/reticulum/config'

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                result = ReticulumPaths.get_interfaces_dir()
                assert result == Path('/etc/reticulum/interfaces')

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/wh6gxz'))
    def test_sudo_user_gets_correct_home(self, mock_home):
        """Under sudo, paths resolve to real user's home, not /root."""
        from utils.paths import ReticulumPaths

        with patch.object(Path, 'is_dir', return_value=False):
            with patch.object(Path, 'is_file', return_value=False):
                result = ReticulumPaths.get_config_dir()
                # Should be /home/wh6gxz, NOT /root
                assert '/root' not in str(result)
                assert 'wh6gxz' in str(result)

    @patch('utils.paths.get_real_user_home', return_value=Path('/home/<user>'))
    def test_etc_dir_without_config_file_skipped(self, mock_home):
        """/etc/reticulum exists but has no config file => skip to next tier."""
        from utils.paths import ReticulumPaths

        def mock_is_dir(self_path):
            return str(self_path) == '/etc/reticulum'

        def mock_is_file(self_path):
            return False

        with patch.object(Path, 'is_dir', mock_is_dir):
            with patch.object(Path, 'is_file', mock_is_file):
                result = ReticulumPaths.get_config_dir()
                assert result == Path('/home/<user>/.reticulum')

    def test_system_paths_are_absolute(self):
        """All static system paths should be absolute."""
        from utils.paths import ReticulumPaths
        assert ReticulumPaths.ETC_BASE.is_absolute()
        assert ReticulumPaths.ETC_STORAGE.is_absolute()
        assert ReticulumPaths.ETC_RATCHETS.is_absolute()
        assert ReticulumPaths.ETC_CACHE.is_absolute()
        assert ReticulumPaths.ETC_INTERFACES.is_absolute()

    def test_storage_subdirs_under_etc_base(self):
        """Storage, ratchets, cache are all under /etc/reticulum."""
        from utils.paths import ReticulumPaths
        assert str(ReticulumPaths.ETC_STORAGE).startswith(str(ReticulumPaths.ETC_BASE))
        assert str(ReticulumPaths.ETC_RATCHETS).startswith(str(ReticulumPaths.ETC_STORAGE))
        assert str(ReticulumPaths.ETC_CACHE).startswith(str(ReticulumPaths.ETC_STORAGE))

    @patch.dict(os.environ, {'SUDO_USER': 'wh6gxz'}, clear=False)
    def test_meshforge_paths_use_real_user_home(self):
        """MeshForgePaths should use get_real_user_home, not Path.home()."""
        from utils.paths import MeshForgePaths

        config_dir = MeshForgePaths.get_config_dir()
        data_dir = MeshForgePaths.get_data_dir()
        cache_dir = MeshForgePaths.get_cache_dir()

        # All should be under /home/wh6gxz, not /root
        for d in (config_dir, data_dir, cache_dir):
            assert '/root' not in str(d), f"{d} should not be under /root"
            assert 'wh6gxz' in str(d), f"{d} should be under wh6gxz's home"

    def test_resolve_home_for_user_uses_pwd(self):
        """_resolve_home_for_user uses pwd module for real home lookup."""
        from utils.paths import _resolve_home_for_user
        import pwd

        # Test with current user - should match pwd database
        try:
            current_user = os.environ.get('USER', 'root')
            expected = Path(pwd.getpwnam(current_user).pw_dir)
            result = _resolve_home_for_user(current_user)
            assert result == expected
        except KeyError:
            pytest.skip("Current user not in passwd database")

    def test_resolve_home_for_nonexistent_user(self):
        """_resolve_home_for_user falls back to /home/<user> for unknown users."""
        from utils.paths import _resolve_home_for_user

        result = _resolve_home_for_user('nonexistent_user_xyz_12345')
        assert result == Path('/home/nonexistent_user_xyz_12345')


class TestReticulumClientConfigdir:
    """ReticulumPaths.ensure_rns_client_configdir() — the ONE source of the
    gateway's RNS client configdir, so the process singleton's resourcepath is
    deterministic (gw-resourcepath-determinism, 2026-06-27). The FIXED location
    + NO-interface config are the two load-bearing invariants."""

    def _call(self, tmp_path, instance="volcano", rpc="deadbeef"):
        from utils.paths import ReticulumPaths
        with patch("tempfile.gettempdir", return_value=str(tmp_path)), \
             patch.object(ReticulumPaths, "get_configured_instance_name",
                          return_value=instance), \
             patch.object(ReticulumPaths, "get_shared_rpc_key",
                          return_value=rpc):
            return ReticulumPaths.ensure_rns_client_configdir()

    def test_returns_canonical_meshforge_rns_client(self, tmp_path):
        d = self._call(tmp_path)
        assert d == os.path.join(str(tmp_path), "meshforge_rns_client")

    def test_deterministic_same_path_each_call(self, tmp_path):
        # The whole point: two callers (bridge + node_tracker) get the SAME dir.
        assert self._call(tmp_path) == self._call(tmp_path)

    def test_writes_no_interface_client_config(self, tmp_path):
        d = self._call(tmp_path)
        with open(os.path.join(d, "config"), encoding="utf-8") as fh:
            cfg = fh.read()
        assert "share_instance = Yes" in cfg
        assert "[reticulum]" in cfg
        # Invariant: NO interface section ([[...]]) — would bind ports rnsd
        # owns. (The header comment mentions "interfaces" by design, so match
        # the section marker, not the word.)
        assert "[[" not in cfg

    def test_includes_instance_name_and_rpc_key(self, tmp_path):
        d = self._call(tmp_path, instance="volcano ai rns", rpc="ab12cd")
        with open(os.path.join(d, "config"), encoding="utf-8") as fh:
            cfg = fh.read()
        assert "instance_name = volcano ai rns" in cfg
        assert "rpc_key = ab12cd" in cfg

    def test_omits_rpc_key_when_unpinned(self, tmp_path):
        d = self._call(tmp_path, rpc=None)
        with open(os.path.join(d, "config"), encoding="utf-8") as fh:
            cfg = fh.read()
        assert "rpc_key" not in cfg

    def test_config_and_dir_are_not_world_readable(self, tmp_path):
        # QA 2026-07-05: the config holds rnsd's rpc_key (a shared-instance
        # credential) in a possibly-shared /tmp — dir 0700, file 0600.
        import stat
        d = self._call(tmp_path)
        dmode = stat.S_IMODE(os.stat(d).st_mode)
        fmode = stat.S_IMODE(os.stat(os.path.join(d, "config")).st_mode)
        assert dmode == 0o700, oct(dmode)
        assert fmode == 0o600, oct(fmode)

    def test_refuses_foreign_owned_dir(self, tmp_path, monkeypatch):
        # a pre-existing dir owned by someone else must not be written into.
        # The real dir is owned by getuid(); make getuid() report a DIFFERENT
        # uid so the ownership check sees the dir as foreign.
        d = tmp_path / "meshforge_rns_client"
        d.mkdir(mode=0o700)
        import utils.paths as up
        real_uid = os.getuid()
        monkeypatch.setattr(up.os, "getuid", lambda: real_uid + 12345)
        with patch("tempfile.gettempdir", return_value=str(tmp_path)), \
             patch.object(up.ReticulumPaths, "get_configured_instance_name",
                          return_value="x"), \
             patch.object(up.ReticulumPaths, "get_shared_rpc_key",
                          return_value="k"):
            with pytest.raises(RuntimeError, match="foreign-owned|owned by"):
                up.ReticulumPaths.ensure_rns_client_configdir()

    def test_refuses_symlinked_config(self, tmp_path):
        # a 'config' symlink (the /tmp redirect attack) must be refused, not
        # written through
        d = tmp_path / "meshforge_rns_client"
        d.mkdir(mode=0o700)
        target = tmp_path / "victim"
        (d / "config").symlink_to(target)
        import utils.paths as up
        with patch("tempfile.gettempdir", return_value=str(tmp_path)), \
             patch.object(up.ReticulumPaths, "get_configured_instance_name",
                          return_value="x"), \
             patch.object(up.ReticulumPaths, "get_shared_rpc_key",
                          return_value="k"):
            with pytest.raises(RuntimeError, match="symlink"):
                up.ReticulumPaths.ensure_rns_client_configdir()
        assert not target.exists()  # the symlink target was never written


# ── path_present: strict existence (Python 3.14 exists() swallows EACCES) ────
# 2026-12-07: 3.13.5 Path.exists() RAISED PermissionError under a 0000 dir;
# 3.14.10 RETURNS False. Readers that did `if not p.exists(): return "absent"`
# reported a blocked store as "first run, nothing there" on the 3.14 workers.

_ROOT = os.geteuid() == 0


def py314_exists(self, *, follow_symlinks=True):
    """Python 3.14's Path.exists() semantics on ANY interpreter: never
    raises, an EACCES reads False (os.path.exists/lexists swallow OSError)."""
    return os.path.exists(self) if follow_symlinks else os.path.lexists(self)


def test_path_present_true_false_on_plain_states(tmp_path):
    from utils.paths import path_present
    f = tmp_path / "f"
    f.write_text("x")
    assert path_present(f) is True
    assert path_present(tmp_path / "missing") is False
    assert path_present(f / "under-a-file") is False          # ENOTDIR = absent


@pytest.mark.skipif(_ROOT, reason="root traverses a 0000 dir")
def test_path_present_raises_on_untraversable_dir_under_py314_semantics(tmp_path, monkeypatch):
    from utils.paths import path_present
    monkeypatch.setattr(Path, "exists", py314_exists)
    d = tmp_path / "d"
    d.mkdir()
    (d / "f").write_text("x")
    os.chmod(d, 0o000)
    try:
        assert (d / "f").exists() is False        # the 3.14 trap, reproduced
        with pytest.raises(PermissionError):
            path_present(d / "f")
    finally:
        os.chmod(d, 0o700)


def test_path_present_symlink_loop_raises_and_lstat_mode_sees_links(tmp_path):
    from utils.paths import path_present
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises(OSError):                  # ELOOP: broken, not absent
        path_present(loop)
    assert path_present(loop, follow_symlinks=False) is True
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    assert path_present(dangling) is False
    assert path_present(dangling, follow_symlinks=False) is True


#: Known sites of the class NOT yet converted — FROZEN, may only SHRINK
#: (Fable r2, 2026-12-07). Keyed by (file, stripped probe line), not line
#: numbers. The os.path ones swallow EACCES on EVERY Python (not 3.14-only)
#: and feed watchdog INERT — they need their own pass, not a blind swap.
#: COUNTED per (file, stripped probe line) — two identical probe lines in one
#: file are two sites, so a NEW identical one is caught and fixing one of
#: three shrinks the count (Fable r3: a set masked both). 8 sites today.
EXISTS_ABSENT_BASELINE = {
    ("src/monitoring/traffic_pulse.py", "if path is None or not path.exists():"): 2,
    ("src/utils/user_unit_templates.py", "if not path.exists():"): 1,
    ("src/utils/watchdog_probes_aredn.py", "if not os.path.exists(path):"): 1,
    ("src/utils/watchdog_probes_gateway_lxmf.py", "if not os.path.exists(path):"): 3,
    ("scripts/provision_role.py", "elif not tpl.is_file():"): 1,
}

# a probe may carry follow_symlinks=; the state may sit up to 2 lines BEFORE
# the probe (`state = "absent"` then `if p.exists():`) or 3 after (Fable r3)
_PROBE = (r"\.(exists|is_file|is_dir)\((follow_symlinks=\w+)?\)"
          r"|os\.path\.(exists|isfile|isdir|lexists)\(")
_STATE = r"""["'][a-z_]*(absent|unset)["']|\b[A-Z_]*ABSENT\b|\bUNSET\b"""


def _exists_absent_sites():
    import collections
    import re
    root = Path(__file__).resolve().parent.parent
    probe, state = re.compile(_PROBE), re.compile(_STATE)
    hits = collections.Counter()
    for top in ("src", "scripts"):
        for py in sorted((root / top).rglob("*.py")):
            lines = py.read_text(encoding="utf-8", errors="replace").splitlines()
            for i, line in enumerate(lines):
                if not probe.search(line.split("#", 1)[0]):
                    continue
                window = [l.split("#", 1)[0] for l in lines[max(0, i - 2):i + 4]]
                if any(state.search(w) for w in window):
                    hits[(str(py.relative_to(root)), line.strip())] += 1
    return hits


def test_no_reader_maps_exists_false_to_absent():
    """Guard (widened after Fable r2): an existence probe — Path.exists /
    is_file / is_dir or os.path.exists / isfile / isdir / lexists — within 3
    lines of an absent/unset state (a string like "absent"/"db_absent"/
    "unset" or a constant like ABSENT/STATE_ABSENT/UNSET), in src/ or
    scripts/. Those probes return False on EACCES (Path.* since Python 3.14,
    os.path.* always), so a BLOCKED path reports absent. Use
    utils.paths.path_present. MEASURED on the pre-fix tree: flags 5 of the 7
    sites fixed 12-07. BLIND to (by construction): a state held in a variable
    (global_config's `return unset`), a returned exists-flag mapped later
    (mqtt_settings._read), state words outside this vocabulary — the
    per-reader matrix above pins those known ones."""
    hits = _exists_absent_sites()
    new = sorted(f"{k} ×{n - EXISTS_ABSENT_BASELINE.get(k, 0)}"
                 for k, n in hits.items() if n > EXISTS_ABSENT_BASELINE.get(k, 0))
    assert not new, ("existence probe feeding an absent/unset state (EACCES "
                     f"reads False) — use utils.paths.path_present: {new}")


def test_exists_absent_baseline_only_shrinks():
    """A baseline count above today's was FIXED (or moved): lower it in
    EXISTS_ABSENT_BASELINE so the list cannot silently re-admit a site."""
    hits = _exists_absent_sites()
    stale = sorted(f"{k}: baseline {n}, now {hits.get(k, 0)}"
                   for k, n in EXISTS_ABSENT_BASELINE.items() if hits.get(k, 0) < n)
    assert not stale, f"lower/remove fixed sites in EXISTS_ABSENT_BASELINE: {stale}"


# ── every state reader: a BLOCKED path is never "absent" (Fable r2, 12-07) ───

def _blocked(tmp_path, name, content=b"x"):
    """A real file under a 0000 dir; returns (dir, file)."""
    d = tmp_path / "blocked"
    d.mkdir()
    f = d / name
    f.write_bytes(content)
    os.chmod(d, 0o000)
    return d, f


def _reader_cases():
    import importlib.util
    from monitoring import mqtt_settings as ms
    from gateway import lxmf_identity_registry as reg
    from utils import global_config as gc
    script = Path(__file__).resolve().parent.parent / "scripts" / "sdr_interference.py"
    spec = importlib.util.spec_from_file_location("sdr_interference_t", script)
    si = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(si)
    return [
        ("mqtt_settings.load", ms.FILENAME,
         lambda d, f: ms.load(d).state, "unreadable"),
        ("lxmf_identity_registry.load_registry", reg.REGISTRY_FILENAME,
         lambda d, f: reg.load_registry(d).state, reg.STATE_UNREADABLE),
        ("global_config.read_own_node_id", "global.ini",
         lambda d, f: gc.read_own_node_id(f)["state"], "unreadable"),
        ("sdr_interference.load_references", f"reference_g{si.GAIN_B}.npz",
         lambda d, f: si.load_references(d)[1], "unreadable"),
    ]


@pytest.mark.skipif(_ROOT, reason="root traverses a 0000 dir")
@pytest.mark.parametrize("case", range(4))
def test_blocked_path_is_unreadable_not_absent_under_py314(tmp_path, monkeypatch, case):
    """Python 3.14's Path.exists() RETURNS False on EACCES (3.13 raised) —
    each of these read a blocked file as absent/unset (Fable r2, run).
    Pinned on ANY interpreter by giving Path.exists the 3.14 semantics."""
    name, fname, read, want = _reader_cases()[case]
    monkeypatch.setattr(Path, "exists", py314_exists)
    d, f = _blocked(tmp_path, fname)
    try:
        assert f.exists() is False                 # the 3.14 trap is live
        assert read(d, f) == want, name
    finally:
        os.chmod(d, 0o700)


@pytest.mark.parametrize("impl", ["paths", "mqtt_settings"])
def test_strict_existence_twins_share_one_errno_table(tmp_path, impl):
    """mqtt_settings may import the stdlib only, so it carries a TWIN of
    path_present; both must answer every state identically (hfm #5)."""
    if impl == "paths":
        from utils.paths import path_present as present
    else:
        from monitoring.mqtt_settings import _present as present
    f = tmp_path / "f"
    f.write_text("x")
    assert present(f) is True
    assert present(tmp_path / "missing") is False
    assert present(f / "under-a-file") is False
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises(OSError):
        present(loop)
    assert present(loop, follow_symlinks=False) is True
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nowhere")
    assert present(dangling) is False
    assert present(dangling, follow_symlinks=False) is True
    if not _ROOT:
        d = tmp_path / "d"
        d.mkdir()
        os.chmod(d, 0o000)
        try:
            with pytest.raises(PermissionError):
                present(d / "x")
        finally:
            os.chmod(d, 0o700)
