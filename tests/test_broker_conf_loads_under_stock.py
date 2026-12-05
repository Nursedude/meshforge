"""The generated private-broker config must LOAD under a stock mosquitto.conf.

Found by the MeshAnchor SEC-3/B port review (Fable r1, 2026-12-04), MEASURED
the same day on the manager box (mosquitto 2.0.21-1, non-root scratch broker):
Debian/RPi OS's stock /etc/mosquitto/mosquitto.conf already sets
`persistence true` + `persistence_location /var/lib/mosquitto/` and THEN
`include_dir /etc/mosquitto/conf.d`. Our conf.d file set persistence_location
again -> mosquitto exits rc 3 "Error: Duplicate persistence_location value in
configuration." So "Install Mosquitto Config" + restart took down a working
broker. Control: the same stack with the two persistence lines removed starts.
Latent since the template was written; no fleet box carries meshforge.conf.

The stock main config owns persistence; the conf.d file sets none of it.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from utils.broker_profiles import create_private_profile, generate_mosquitto_conf  # noqa: E402

EXAMPLE = ROOT / "examples" / "configs" / "broker-private.conf"
# Every shipped mosquitto file an operator copies into /etc/mosquitto/conf.d/
# rides _confs() below; a new one must be added there.

# Directives the stock Debian main config sets before include_dir (measured
# 2026-12-04: persistence, persistence_location, log_dest file, include_dir).
# persistence_location is the measured fatal duplicate; persistence goes with it.
STOCK_OWNED = ("persistence", "persistence_location", "include_dir")


def _directives(text: str) -> list[str]:
    return [l.split()[0] for l in text.splitlines()
            if l.strip() and not l.lstrip().startswith("#")]


def _confs():
    for anon in (False, True):
        for lan in (False, True):
            p = create_private_profile(password="pw")
            p.allow_anonymous, p.lan_listener = anon, lan
            if lan and anon:
                continue                     # refused by listener_refusal
            yield f"generated(anon={anon},lan={lan})", generate_mosquitto_conf(p)
    yield EXAMPLE.name, EXAMPLE.read_text()
    # the local-broker drop-in (its header: cp to /etc/mosquitto/conf.d/)
    yield "templates/mqtt/mosquitto.conf", (ROOT / "templates" / "mqtt" / "mosquitto.conf").read_text()


@pytest.mark.parametrize("name,text", list(_confs()), ids=lambda v: v if isinstance(v, str) and "\n" not in v else "")
def test_conf_d_file_sets_nothing_the_stock_main_config_owns(name, text):
    owned = [d for d in _directives(text) if d in STOCK_OWNED]
    assert not owned, f"{name} sets {owned} — a stock mosquitto.conf already does (rc 3)"


@pytest.mark.skipif(shutil.which("mosquitto") is None, reason="mosquitto not installed")
def test_generated_conf_starts_a_real_broker_under_a_stock_shaped_main_config(tmp_path):
    """Behaviour: a real (non-root) mosquitto, stock-shaped main config with
    scratch paths, the generated file in conf.d, a spare port. It must still be
    running after 2 s (a config error exits at once, rc 3)."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    confd = tmp_path / "confd"
    confd.mkdir()
    (tmp_path / "persist").mkdir()
    main = tmp_path / "main.conf"
    main.write_text("persistence true\n"
                    f"persistence_location {tmp_path / 'persist'}/\n"
                    f"log_dest file {tmp_path / 'main.log'}\n"
                    f"include_dir {confd}\n")
    p = create_private_profile(password="pw")
    p.port, p.allow_anonymous = port, True      # no passwd/acl files: a load test
    (confd / "meshforge.conf").write_text(generate_mosquitto_conf(p))
    proc = subprocess.Popen(["mosquitto", "-c", str(main)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        rc = proc.wait(timeout=2)
        out = proc.stdout.read()
        pytest.fail(f"mosquitto exited rc={rc}: {out.strip()[-300:]}")
    except subprocess.TimeoutExpired:
        pass                                     # still running = config loaded
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
