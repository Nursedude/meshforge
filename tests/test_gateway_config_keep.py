"""Running the gateway setup again must not open a restricted gateway.

`configure_gateway.sh` wrote gateway.json new from the template, which limits nobody: a second
run lifted a list of senders, a drop rule or a closed route, and said nothing. Three tries at
carrying the limits over each missed one, so now the old file stays and setup changes its own few.
These run the script's own render step, not a copy of it.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SH = (ROOT / "scripts/configure_gateway.sh").read_text(encoding="utf-8")
STEP = SH[SH.index('step "Rendering gateway.json"'):SH.index("# Post-configure: nudge the service")]
TEMPLATE = (ROOT / "templates/gateway/gateway.json.template").read_text(encoding="utf-8")
OWN, ANN, BOB, PEER = "a" * 32, "b" * 32, "c" * 32, "d" * 32


def setup_again(home, old, dry="0", step=STEP, guessed=""):
    """Run the render step over `old` (dict, raw text, or None). -> (result, path)"""
    cfg = home / "gateway.json"
    if old is not None:
        cfg.write_text(old if isinstance(old, str) else json.dumps(old), encoding="utf-8")
    script = f"""
step() {{ echo "==> $1"; }}; warn() {{ echo "WARN: $1"; }}; die() {{ echo "ERR: $1"; exit 1; }}
chown() {{ :; }}
install() {{    # the real one, without the owner: a test is not root
  local a=(); while (( $# )); do case "$1" in -o|-g) shift 2;; *) a+=("$1"); shift;; esac; done
  command install "${{a[@]}}"; }}
DRY_RUN={dry}; TARGET_USER=ham; SYS_PY=/usr/bin/python3; REPO_ROOT='{ROOT}'
TEMPLATE="$REPO_ROOT/templates/gateway/gateway.json.template"
CONFIG_DIR='{home}'; CONFIG_FILE='{cfg}'; LXMF_HASH='{"@LXMF_DESTINATION@" if dry == "1" else OWN}'; CHANNEL_INDEX=2
CHANNEL_GUESSED=({guessed})
{step}
echo WENT-ON"""
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True,
                       timeout=30, env={"PATH": os.environ["PATH"], "TMPDIR": str(home), "HOME": str(home)})
    return r, cfg


def in_use(**changed):
    """A gateway.json setup wrote, with a person's changes in it."""
    doc = json.loads(TEMPLATE.replace("@LXMF_DESTINATION@", OWN).replace("@MESHFORGE_CHANNEL_INDEX@", "2"))
    for key, value in changed.items():
        doc[key] = {**doc.get(key, {}), **value} if isinstance(value, dict) else value
    return doc


def test_a_first_run_is_the_template(tmp_path):
    r, cfg = setup_again(tmp_path, None)
    assert r.returncode == 0, r.stdout + r.stderr
    assert cfg.read_text() == TEMPLATE.replace("@LXMF_DESTINATION@", OWN).replace("@MESHFORGE_CHANNEL_INDEX@", "2")


@pytest.mark.parametrize("changed", [
    {"rns": {"bridge_source_identities": [ANN], "bridge_source_policy": "enforce",
             "peer_gateway_destinations": [PEER], "default_lxmf_destination": [ANN, OWN.upper(), BOB]}},
    {"rns": {"bridge_source_identities": ANN, "default_lxmf_destination": OWN.upper()}},
    {"default_route": "mesh_to_rns", "telemetry": {"share_position": False}},
    {"routing_rules": [{"name": "no-rns", "direction": "drop", "source_filter": "rns"}]},
    {"mqtt_bridge": {"password": "hunter2"}, "log_level": "DEBUG", "a_later_section": {"limit": 1}}])
def test_what_a_person_set_stays_to_the_byte(tmp_path, changed):
    text = json.dumps(in_use(**changed), indent=3)
    r, cfg = setup_again(tmp_path, text)
    assert r.returncode == 0 and cfg.read_text() == text, r.stdout + r.stderr
    assert "needs no change" in r.stdout and "hunter2" not in r.stdout


@pytest.mark.parametrize("changed, key, now, says", [
    ({"enabled": False}, "enabled", True, "TURNED ON: the gateway"),
    ({"rns_bridge_enabled": 0}, "rns_bridge_enabled", True, "TURNED ON: the bridge"),
    ({"meshtastic": {"channel": 5}}, "meshtastic.channel", 2, "meshtastic.channel is now 2 (was 5)"),
    ({"mqtt_bridge": {"channel": "LongFast"}}, "mqtt_bridge.channel", "meshforge", "now meshforge (was LongFast)"),
    ({"rns": {"default_lxmf_destination": ""}}, "rns.default_lxmf_destination", OWN, f"own NomadNet, {OWN}. There was no address"),
    ({"rns": {"default_lxmf_destination": [ANN]}}, "rns.default_lxmf_destination", [OWN, ANN], f"Added this box's own NomadNet, {OWN}"),
    ({"rns": {"default_lxmf_destination": ANN}}, "rns.default_lxmf_destination", OWN, f"not to {ANN}")])
def test_what_setup_owns_is_changed_and_said(tmp_path, changed, key, now, says):
    changed["rns"] = {"bridge_source_identities": [ANN], "bridge_source_policy": "enforce", **changed.get("rns", {})}
    old = in_use(default_route="mesh_to_rns", a_later_section={"limit": 1},
                 routing_rules=[{"name": "no-rns", "direction": "drop"}], **changed)
    r, cfg = setup_again(tmp_path, old)
    doc = json.loads(cfg.read_text())
    top, _, sub = key.partition(".")
    assert (doc[top][sub] if sub else doc[top]) == now and says in r.stdout, r.stdout + r.stderr
    if sub:
        doc[top][sub] = old[top][sub]
    else:
        doc[top] = old[top]
    assert doc == old                                   # and nothing else
    assert "needs no change" in setup_again(tmp_path, None)[0].stdout


def test_a_channel_number_that_was_not_read_stays(tmp_path):
    """No radio answered: 2 is a placeholder, not news. The name still has to be setup's own."""
    old = in_use(meshtastic={"channel": 5}, mqtt_bridge={"channel": "LongFast"})
    _, cfg = setup_again(tmp_path, old, guessed="--channel-guessed")
    doc = json.loads(cfg.read_text())
    assert doc["meshtastic"]["channel"] == 5 and doc["mqtt_bridge"]["channel"] == "meshforge"
    assert SH.count("CHANNEL_INDEX=2; CHANNEL_GUESSED=(--channel-guessed)") == SH.count("CHANNEL_INDEX=2") == 2


def test_a_short_file_written_by_hand(tmp_path):
    """The gateway reads a missing "enabled" as off: setup turns it on, and says so."""
    r, cfg = setup_again(tmp_path, {"rns": {"bridge_source_identities": [ANN], "bridge_source_policy": "enforce"}})
    doc = json.loads(cfg.read_text())
    assert doc["rns"]["bridge_source_identities"] == [ANN] and doc["rns"]["default_lxmf_destination"] == OWN
    assert "TURNED ON: the gateway" in r.stdout and "rns.true_origin_downlink_enabled" in r.stdout
    assert doc["rns"]["true_origin_downlink_enabled"] is True and doc["default_route"] == "bidirectional"
    assert "default_route" not in r.stdout              # the app's own default: no news


@pytest.mark.parametrize("dry", ["0", "1"])
@pytest.mark.parametrize("old", [
    '{"rns": {"bridge_source_ident', '[]', '{"rns": null}', '{"schema_version": 999}', '{"routing_rules": null}',
    '{"routing_rules": [{"name": "no-rns", "direction": "drop", "source": "rns"}]}',        # no such key
    '{"rns": {"bridge_source_identites": ["%s"], "bridge_source_policy": "enforce"}}' % ANN])  # misspelled
def test_a_file_the_gateway_cannot_load_stops_it(tmp_path, old, dry):
    """It may hold a limit. The gateway was down; setup must not start it open."""
    r, cfg = setup_again(tmp_path, old, dry)
    assert r.returncode != 0 and "WENT-ON" not in r.stdout
    assert cfg.read_text() == old and "mv " in r.stdout


def test_the_preview_says_it_and_writes_nothing(tmp_path):
    old = in_use(enabled=False, mqtt_bridge={"password": "hunter2"})
    r, cfg = setup_again(tmp_path, old, dry="1")
    assert r.returncode == 0 and "TURNED ON" in r.stdout and "hunter2" not in r.stdout
    assert "own NomadNet" in r.stdout and json.loads(cfg.read_text()) == old


def test_a_fault_of_the_script_is_not_blamed_on_the_file(tmp_path):
    """Following "move the file away" would open the gateway."""
    r, cfg = setup_again(tmp_path, in_use(), step=STEP.replace("gateway_config_keep.py", "not_there.py"))
    assert r.returncode != 0 and "mv " not in r.stdout and json.loads(cfg.read_text()) == in_use()


@pytest.mark.parametrize("old", [None, in_use(enabled=False), in_use()])
def test_only_its_owner_can_read_it(tmp_path, old):
    """It can hold the MQTT password. Nor does the backup, or the folder, open up."""
    if old is not None:
        (tmp_path / "gateway.json").write_text(json.dumps(old))
        (tmp_path / "gateway.json").chmod(0o644)
    tmp_path.chmod(0o700)
    r, _ = setup_again(tmp_path, None)
    assert r.returncode == 0, r.stdout + r.stderr
    modes = {p.name: oct(p.stat().st_mode & 0o777) for p in tmp_path.glob("gateway.json*")}
    assert set(modes.values()) == {"0o600"}, modes
    assert len(modes) == (2 if old and not old["enabled"] else 1) and tmp_path.stat().st_mode & 0o777 == 0o700
