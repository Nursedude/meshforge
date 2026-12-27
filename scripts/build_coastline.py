#!/usr/bin/env python3
"""Build web/vendor/natural-earth-5.1.2/land.json, the map's own coastline.

The live map draws it when the background pictures do not come (no internet).
Natural Earth is public domain: naturalearthdata.com/about/terms-of-use/.

    mkdir ne && cd ne
    B=https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson
    curl -fO $B/ne_10m_land.geojson -fO $B/ne_10m_minor_islands.geojson
    python3 scripts/build_coastline.py ne/      # about 6 s

Islands keep their shape (200 m); land wider than 3 degrees is cut to 1 km, or
the file would be 8 MB. Output, one polygon a line: [ring, ...], each ring
[x, y, dx, dy, ...] in thousandths of a degree, each point as the step from the
one before, first point not repeated. web/js/coastline.js reads it.
BYTE-IDENTICAL in MeshForge and MeshAnchor.
"""
import hashlib
import json
import math
import sys
from pathlib import Path

SOURCES = {
    "ne_10m_land.geojson":
        "1ac90796408bc6ad6911d69448485d3c4dbf2190370080368a09976e1c9f7416",
    "ne_10m_minor_islands.geojson":
        "8c933ca7a4760256bdc46408355706e39764b0fa01c160c28888b90b4faec29f",
}
OUT = Path(__file__).resolve().parent.parent / "web/vendor/natural-earth-5.1.2/land.json"
WIDE, COARSE, FINE = 3.0, 0.01, 0.002      # degrees


def polygons(folder: Path) -> list:
    found = []
    for name, sha in SOURCES.items():
        raw = (folder / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise SystemExit(f"{name}: not the v5.1.2 file")
        for feature in json.loads(raw)["features"]:
            shape = feature["geometry"]
            found += [shape["coordinates"]] if shape["type"] == "Polygon" else shape["coordinates"]
    return found


def simplify(ring: list, tolerance: float) -> list:
    """Douglas-Peucker on a closed ring; east-west is scaled by the latitude."""
    last = len(ring) - 1
    far = max(range(last), key=lambda i: math.dist(ring[i][:2], ring[0][:2]))
    keep = {0, far, last}
    todo = [(0, far), (far, last)]
    while todo:
        a, b = todo.pop()
        if b - a < 2:
            continue
        # never near 0: at the pole every longitude would look like one place
        k = max(0.01, *(math.cos(math.radians(ring[i][1])) for i in (a, b)))
        ax, ay = ring[a][0] * k, ring[a][1]
        dx, dy = ring[b][0] * k - ax, ring[b][1] - ay
        length = dx * dx + dy * dy
        worst, at = -1.0, a
        for i in range(a + 1, b):
            px, py = ring[i][0] * k - ax, ring[i][1] - ay
            t = max(0.0, min(1.0, (px * dx + py * dy) / length)) if length else 0.0
            off = (px - t * dx) ** 2 + (py - t * dy) ** 2
            if off > worst:
                worst, at = off, i
        if worst > tolerance * tolerance:
            keep.add(at)
            todo += [(a, at), (at, b)]
    return [ring[i] for i in sorted(keep)]


def steps(ring: list, tolerance: float) -> list:
    """The ring as steps; [] when it is too small to be a shape."""
    for points in (simplify(ring, tolerance), ring):     # a tiny islet: keep it whole
        flat, count, x, y = [], 0, None, None
        for lon, lat, *_ in points[:-1]:
            nx, ny = round(lon * 1000), round(lat * 1000)
            if (nx, ny) != (x, y):
                flat += [nx - (x or 0), ny - (y or 0)] if count else [nx, ny]
                x, y, count = nx, ny, count + 1
        if count >= 3:
            return flat
    return []


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    lines = []
    for polygon in polygons(Path(sys.argv[1])):
        xs, ys = [p[0] for p in polygon[0]], [p[1] for p in polygon[0]]
        wide = max(max(xs) - min(xs), max(ys) - min(ys)) > WIDE
        rings = [steps(ring, COARSE if wide else FINE) for ring in polygon]
        if rings[0]:
            lines.append(json.dumps([r for r in rings if r], separators=(",", ":")))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("[" + ",\n".join(lines) + "]\n", encoding="utf-8")
    print(f"{len(lines)} polygons, {OUT.stat().st_size} bytes: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
