#!/usr/bin/env python3
"""public_snapshot.py — what the public map may know, and nothing else.

    public_snapshot.py RAW OUT --anchors FILE [--hide "lat,lon;lat,lon"]

push_snapshot.sh used to send the map service's whole answer to the internet:
every box name, the federation, thousands of nodes the page never drew, and our
own site to the metre (found 2026-12-31). This keeps an ALLOWLIST: the fields in
FIELDS, which are the ones web/cloud/index.html draws. A field added to the map
later stays private until someone adds it here.

Home is left out (operator, 2026-12-31): every node within HIDE_KM of this box's
own radio. By distance and not by the map's "is_local" mark, because that mark
missed 10 of 28. Once seen, a home stays hidden: it is kept in --anchors (mode
0600, never sent), so a restarted radio or one on a trip does not uncover it.
--hide adds places by hand. The very first run must be made at home (or with
--hide): a radio that is away then is taken for home. No home known at all = refused and no OUT: sending
nothing is the safe way to fail.

Everyone else's position is rounded to 0.01 degree, about 1 km.

Exit: 0 written (prints "<count> <counts by network as JSON>");
      1 the map's answer is empty or not readable, try again later;
      2 refused, or something here needs a person.
"""
import argparse
import json
import math
import os
import sys
from collections import Counter

FIELDS = ("id", "node_id", "name", "long_name", "short_name", "role", "hardware",
          "hw_model", "snr", "avg_snr", "packet_count")
HIDE_KM = 5.0
DECIMALS = 2


def km(a, b):
    """Great-circle distance of two (lat, lon)."""
    la, lo, lb, lp = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin((lp - lo) / 2) ** 2
    return 12742 * math.asin(min(1.0, math.sqrt(h)))


def _point(lat, lon):
    for v in (lat, lon):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return float(lat), float(lon)


def position(feature):
    """(lat, lon) of a GeoJSON point, or None."""
    geometry = feature.get("geometry")
    if not isinstance(geometry, dict) or geometry.get("type") != "Point":
        return None
    c = geometry.get("coordinates")
    return _point(c[1], c[0]) if isinstance(c, list) and len(c) >= 2 else None


def properties(feature):
    p = feature.get("properties")
    return p if isinstance(p, dict) else {}


def parse_hide(text):
    """'lat,lon;lat,lon' -> points. ValueError on anything else: a place someone
    meant to hide must not be dropped quietly."""
    out = []
    for part in filter(None, (p.strip() for p in text.split(";"))):
        lat, lon = (float(x) for x in part.split(","))
        point = _point(lat, lon)
        if point is None:
            raise ValueError("not a position")
        out.append(point)
    return out


def read_homes(path):
    """The saved homes. A file that is there and not readable raises: guessing
    'none' would uncover them."""
    if not os.path.lexists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        saved = json.load(fh)
    # it is only ever written with a home in it: an empty one is damage
    homes = [_point(*p) for p in saved] if isinstance(saved, list) else []
    if not homes or None in homes:
        raise ValueError("no usable home saved")
    return homes


def merged(known, new):
    """known plus each new home more than 1 km from all of them."""
    out = list(known)
    for p in new:
        if all(km(p, q) > 1.0 for q in out):
            out.append(p)
    return out


def shown(features, homes):
    """The features that may be seen, still with all their fields."""
    return [f for f in features
            if position(f) and all(km(position(f), home) > HIDE_KM for home in homes)]


def _sendable(value):
    """Text or a real number. NaN would make the whole file unreadable to a browser."""
    if isinstance(value, bool):
        return False
    return isinstance(value, str) or (isinstance(value, (int, float)) and math.isfinite(value))


def public(feature):
    lat, lon = position(feature)
    props = properties(feature)
    return {"type": "Feature",
            "geometry": {"type": "Point", "coordinates": [round(lon, DECIMALS), round(lat, DECIMALS)]},
            "properties": {k: props[k] for k in FIELDS if _sendable(props.get(k))}}


def _write(path, doc, mode):
    tmp = f"{path}.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, separators=(",", ":"))
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("raw")
    ap.add_argument("out")
    ap.add_argument("--anchors", required=True)
    ap.add_argument("--hide", default="")
    args = ap.parse_args(argv)
    try:
        with open(args.raw, encoding="utf-8") as fh:
            features = [f for f in json.load(fh)["features"] if isinstance(f, dict)]
    except (OSError, ValueError, KeyError, TypeError):
        features = []
    if not features:
        print("the map's answer is empty or not readable", file=sys.stderr)
        return 1
    try:
        known = read_homes(args.anchors)
        own = [position(f) for f in features if properties(f).get("is_self")]
        homes = merged(known, [p for p in own if p] + parse_hide(args.hide))
        if not homes:
            print("REFUSED: this box's own position is not known, so home cannot be left out. "
                  "Set PUBLIC_HIDE=\"lat,lon\" in /etc/default/meshforge-cloud-push.", file=sys.stderr)
            return 2
        if homes != known:
            _write(args.anchors, homes, 0o600)
        kept = shown(features, homes)
        if not kept:
            print("no node is left to show after leaving home out", file=sys.stderr)
            return 1
        _write(args.out, {"type": "FeatureCollection", "features": [public(f) for f in kept]}, 0o644)
    except (OSError, ValueError, TypeError) as e:
        # the kind only, never the value: it may be a position
        print(f"REFUSED: {type(e).__name__} in the saved homes, PUBLIC_HIDE or the output folder",
              file=sys.stderr)
        return 2
    names = [properties(f).get("network") for f in kept]             # counted, not sent
    print(len(kept), json.dumps(Counter(n for n in names if isinstance(n, str)), separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
