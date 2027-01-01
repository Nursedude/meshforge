"""The public map gives away nothing it does not draw, and never where home is.

Found from outside on 2026-12-31: the file behind the public page was the map
service's whole answer, with all fleet box names and 14 of our nodes on one spot.
"""
import gzip
import importlib.util
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("public_snapshot", ROOT / "scripts/cloud/public_snapshot.py")
ps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ps)

HOME = (10.1234, 20.6543)          # made up, in the sea


def node(lat, lon, nid="!far", **props):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"id": nid, "name": nid, "network": "meshtastic", **props}}


def answer(*features):
    return {"type": "FeatureCollection", "features": list(features),
            "properties": {"federation": {"peers": ["secretbox"]},
                           "nodes_without_position": [{"id": "!hidden", "federated_from": "secretbox"}]}}


NEIGHBOUR = node(HOME[0] + 0.02, HOME[1], "!near", network="meshcore")      # 2.2 km, not marked ours
FAR = node(11.9876, 21.1234, federated_from="secretbox", seen_by_peers=["secretbox"],
           is_local=True, snr=4.5, role="ROUTER", hardware="RAK", battery=77)
SELF = node(*HOME, "!self", is_self=True)


def run(tmp_path, doc, *args):
    raw, out = tmp_path / "raw", tmp_path / "out"
    raw.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    rc = ps.main([str(raw), str(out), "--anchors", str(tmp_path / "homes"), *args])
    return rc, out.read_text() if out.exists() else None


def test_only_what_the_page_draws_goes_out(tmp_path, capsys):
    rc, text = run(tmp_path, answer(SELF, NEIGHBOUR, FAR))
    assert rc == 0
    assert json.loads(text) == {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [21.12, 11.99]},
         "properties": {"id": "!far", "name": "!far", "snr": 4.5, "role": "ROUTER", "hardware": "RAK"}}]}
    # the count on the page is of what was sent, not of what was hidden
    assert capsys.readouterr().out == '1 {"meshtastic":1}\n'


def test_every_field_sent_is_one_the_page_reads():
    page = (ROOT / "web/cloud/index.html").read_text()
    assert [f for f in ps.FIELDS if not re.search(rf"\bp\.{f}\b", page)] == []


def test_home_stays_hidden_when_the_radio_is_gone_or_away(tmp_path):
    assert run(tmp_path, answer(SELF, NEIGHBOUR, FAR))[0] == 0
    assert stat.S_IMODE((tmp_path / "homes").stat().st_mode) == 0o600
    for doc in (answer(NEIGHBOUR, FAR), answer(node(15.0, 25.0, "!self", is_self=True), NEIGHBOUR, FAR)):
        rc, text = run(tmp_path, doc)
        assert rc == 0 and "!near" not in text and "!self" not in text and "!far" in text


@pytest.mark.parametrize("saved, hide", [
    (None, ""), ("not json", ""), ("", ""), ("[[999, 1]]", ""), ("[]", ""), ("{}", ""), ("null", ""),
    (None, "10.1"), (None, "abc,def"), (None, "99,20")])
def test_home_not_known_or_not_readable_sends_nothing(tmp_path, capsys, saved, hide):
    if saved is not None:
        (tmp_path / "homes").write_text(saved)
    rc, text = run(tmp_path, answer(NEIGHBOUR, FAR), "--hide", hide)
    assert rc == 2 and text is None
    assert "REFUSED" in capsys.readouterr().err
    if saved is not None:      # damaged while the radio is away: that place is not home
        away = node(15.0, 25.0, "!self", is_self=True)
        assert run(tmp_path, answer(away, NEIGHBOUR, FAR)) == (2, None)


def test_the_hidden_area_is_five_kilometres(tmp_path):
    inside, outside = (node(HOME[0] + km / 111.195, HOME[1], f"!{km}") for km in (4.9, 5.1))
    rc, text = run(tmp_path, answer(SELF, inside, outside))
    assert rc == 0 and "!4.9" not in text and "!5.1" in text


def test_a_number_a_browser_cannot_read_is_dropped(tmp_path, capsys):
    bad = node(12.0, 22.0, "!nan", snr=float("nan"), network=["odd"])
    rc, text = run(tmp_path, answer(SELF, FAR, bad))
    assert rc == 0 and "NaN" not in text and "!nan" in text
    assert capsys.readouterr().out == '2 {"meshtastic":1}\n'


def test_a_bad_hide_is_refused_even_when_home_is_known(tmp_path):
    rc, text = run(tmp_path, answer(SELF, FAR), "--hide", "11.98;21.12")
    assert rc == 2 and text is None


def test_more_places_can_be_hidden(tmp_path):
    other = node(40.0, 50.0, "!other")
    rc, text = run(tmp_path, answer(SELF, FAR, other), "--hide", "11.99, 21.12; ")
    assert rc == 0 and "!far" not in text and "!other" in text


@pytest.mark.parametrize("doc", ["", "{}", '{"features": []}', '{"features": null}', '{"features": ["x"]}'])
def test_an_empty_answer_is_tried_again(tmp_path, doc):
    assert run(tmp_path, doc) == (1, None)


def test_odd_nodes_are_left_out_not_sent(tmp_path):
    odd = [{"properties": None, "geometry": None}, node(None, 1), node(0, 0, "!zero"), node(True, 3, "!bool"),
           {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [[1, 2]]}, "properties": {"id": "!poly"}}]
    rc, text = run(tmp_path, answer(SELF, FAR, *odd))
    assert rc == 0 and [f["properties"]["id"] for f in json.loads(text)["features"]] == ["!far"]


def push(tmp_path, doc, **env):
    """The real push_snapshot.sh, start to end. curl, rsync and ssh are stand-ins;
    rsync keeps a copy of every file it was told to send."""
    stub, cache, sent = tmp_path / "stub", tmp_path / "cache", tmp_path / "sent"
    for d in (stub, cache, sent):
        d.mkdir(exist_ok=True)
    (tmp_path / "answer").write_text(json.dumps(doc))
    (tmp_path / "key").write_text("")
    for name in ("space_weather.cache.json", "alerts.cache.json"):   # fresh, so nothing asks NOAA
        (cache / name).write_text("{}")
    for name, body in {
        "curl": 'out=; while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; last=$1; shift; done\n'
                f'case "$last" in */api/nodes/geojson*) cat "{tmp_path}/answer" >"$out";; esac',
        "rsync": f'for a; do [ -f "$a" ] && cp "$a" "{sent}/"; done; exit 0',
        "ssh": "exit 0",
    }.items():
        (stub / name).write_text("#!/bin/bash\n" + body + "\n")
        (stub / name).chmod(0o755)
    r = subprocess.run(["bash", str(ROOT / "scripts/cloud/push_snapshot.sh")], capture_output=True, text=True,
                       timeout=25, env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": str(tmp_path),
                                        "CACHE_DIR": str(cache), "CLOUD_HOST": "example.invalid",
                                        "CLOUD_SSH_KEY": str(tmp_path / "key"), **env})
    return r, cache, sent


def test_the_whole_push_sends_the_public_file_only(tmp_path):
    r, cache, sent = push(tmp_path, answer(SELF, NEIGHBOUR, FAR))
    assert r.returncode == 0, r.stdout + r.stderr
    names = {p.name for p in sent.iterdir()}
    assert {"data.geojson.gz", "meta.json"} <= names and not any("private" in n for n in names)
    everything = "".join(gzip.decompress(p.read_bytes()).decode() if p.suffix == ".gz" else p.read_text()
                         for p in sent.iterdir() if p.name != "index.html")
    for secret in ("secretbox", "!self", "!near", "!hidden", "10.12", "20.65"):
        assert secret not in everything
    assert "!far" in everything
    meta = json.loads((sent / "meta.json").read_text())
    assert meta["feature_count"] == 1 and meta["counts_by_network"] == {"meshtastic": 1}
    assert not list(cache.glob("*raw*"))
    assert "10.12" not in r.stdout + r.stderr


def test_a_push_that_does_not_know_home_sends_nothing_and_fails_loudly(tmp_path):
    r, _, sent = push(tmp_path, answer(NEIGHBOUR, FAR))
    assert r.returncode == 2 and not list(sent.iterdir())
    # a place south of the equator starts with a minus sign
    r, _, sent = push(tmp_path, answer(NEIGHBOUR, FAR), PUBLIC_HIDE=f"-33.1,151.2;{HOME[0]},{HOME[1]}")
    assert r.returncode == 0 and "!near" not in gzip.decompress((sent / "data.geojson.gz").read_bytes()).decode()


def test_an_empty_answer_stays_a_quiet_retry(tmp_path):
    r, _, sent = push(tmp_path, {"features": []})
    assert r.returncode == 1 and not list(sent.iterdir())
