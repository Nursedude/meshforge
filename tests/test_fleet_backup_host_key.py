"""A backup never goes to a box whose SSH key changed, and it says so.

The archive holds this box's identity keys, unencrypted. Every ssh and scp
call used StrictHostKeyChecking=no, which connects anyway (SEC-3, 2026-12-30).
"""
import getpass
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SH = REPO / "scripts" / "fleet_backup.sh"


def test_no_backup_or_restore_call_skips_the_key_check():
    for name in ("fleet_backup.sh", "fleet_restore.sh"):
        text = (REPO / "scripts" / name).read_text()
        assert set(re.findall(r"StrictHostKeyChecking=(\S+?)[\s)]", text)) == {"accept-new"}
        assert "UserKnownHostsFile" not in text


CHANGED = "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed."


@pytest.mark.parametrize("err,refused", [(CHANGED, True), ("Connection timed out", False)])
def test_a_changed_key_is_named_and_nothing_is_sent(tmp_path, err, refused):
    text = SH.read_text()
    push = text[text.index("do_push() {"):]
    push = push[:push.index("\n}\n") + 3]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").write_text(f"#!/bin/bash\ncat >&2 <<'X'\n{err}\nX\nexit 255\n")
    (bindir / "scp").write_text(f"#!/bin/bash\ntouch {tmp_path}/SENT\n")
    for f in bindir.iterdir():
        f.chmod(0o755)
    (tmp_path / "key").write_text("k")
    script = f"""set -euo pipefail
PATH={bindir}:$PATH; REAL_HOME={tmp_path}; REAL_USER=u; HOSTNAME_SHORT=a; YELLOW=; NC=
PUSH_NONE=false; ROTATE_FAILED=false
log_info() {{ :; }}; log_warn() {{ echo "W $*" >&2; }}; log_header() {{ :; }}
fleet_config_get() {{ echo {tmp_path}/key; }}; fleet_keep_backups() {{ echo 5; }}
get_backup_targets() {{ echo "boxb 192.0.2.7"; }}
FLEET_CONFIG={tmp_path}/fleet.json; touch $FLEET_CONFIG
{push}
do_push {tmp_path}/a.tar.gz
"""
    r = subprocess.run(["bash"], input=script, capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    assert "push: pushed 0 failed 1" in r.stderr
    # as WHOM matters: under the timer it is root's saved key, not the operator's
    cure = f"as {getpass.getuser()}: ssh-keygen -R 192.0.2.7"
    assert ("REFUSED boxb" in r.stderr and cure in r.stderr) is refused
    assert ("will retry" in r.stderr) is not refused
    assert not (tmp_path / "SENT").exists()
