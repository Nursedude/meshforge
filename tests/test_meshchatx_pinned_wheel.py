"""install_meshchatx.sh installs ONE release of a third-party wheel, and only
when its bytes match (MCX-PIN, 2026-12-26). It took `releases/latest` before.

Identical in MeshForge and MeshAnchor.
"""
import re
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parent.parent / "scripts" / "install_meshchatx.sh"


class TestPinnedWheel:
    def test_the_release_is_a_tag_never_latest(self):
        text = INSTALLER.read_text()
        assert "releases/latest" not in text
        assert re.search(r'^MCX_TAG="v\d+\.\d+\.\d+"$', text, re.M)
        assert re.search(r'^MCX_SHA256="[0-9a-f]{64}"$', text, re.M)

    @pytest.mark.parametrize("cached", [True, False])
    @pytest.mark.parametrize("genuine", [True, False])
    def test_only_the_pinned_bytes_are_installed(self, tmp_path, genuine, cached):
        """The REAL install function, with curl and pipx replaced."""
        import hashlib
        text = INSTALLER.read_text()
        func = re.search(r"^pipx_install_meshchatx\(\) \{.*?^\}", text, re.S | re.M)[0]
        good, body = b"the wheel", b"the wheel" if genuine else b"something else"
        wheel = tmp_path / "reticulum_meshchatx-0-py3-none-any.whl"
        if cached:
            wheel.write_bytes(body)
        (tmp_path / "served").write_bytes(body)
        script = f"""
set -euo pipefail
REAL_USER=nobody MCX_TAG=v0 MCX_SHA256={hashlib.sha256(good).hexdigest()}
fetch_pinned_wheel() {{ echo "v0|https://example.invalid/{wheel.name}"; }}
curl() {{ cp {tmp_path}/served "{wheel}"; }}
chown() {{ :; }}
run_as_user_with_path() {{ echo "RAN $*"; }}
{func.replace('/tmp/$(basename', str(tmp_path) + '/$(basename')}
pipx_install_meshchatx
"""
        r = subprocess.run(["bash"], input=script, capture_output=True, text=True, timeout=20)
        assert ("RAN pipx install" in r.stdout) is genuine, r.stderr
        assert (r.returncode == 0) is genuine
        assert wheel.exists() is genuine, "a wheel that fails the check is removed"
