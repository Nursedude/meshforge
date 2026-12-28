"""Web pages the app saves to a file: coverage, heatmap, tactical, topology, paths.

Such a file is opened from a disk, a stick or a mail, on any computer, with or
without internet. So everything it needs is INSIDE it: libraries, data and the
coastline. Only the background pictures of a map come from the internet, and
the page says so when they do not.

The page's own policy (CSP) lets only the scripts put here run, by their hash.
Node names come off the air; one that carries markup stays text, and if a page
ever got that wrong, its script would still not run.

BYTE-IDENTICAL in MeshForge and MeshAnchor.
"""

import base64
import hashlib
import json
import math
import re
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

WEB = Path(__file__).resolve().parents[2] / "web"

LEAFLET = "vendor/leaflet-1.9.4/leaflet"
HEAT_JS = "vendor/leaflet.heat-0.2.0/leaflet-heat.js"
D3_JS = "vendor/d3-7.8.5/d3.min.js"
LAND = "vendor/natural-earth-5.1.2/land.json"


def _asset(rel: str) -> str:
    """A file kept under web/. Missing = OSError: a page without it is blank."""
    # The browser hashes the script after it turned \r\n into \n.
    return (WEB / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def _licences(rels: Sequence[str]) -> str:
    """The licence of each library that goes into the page, as its terms ask."""
    folders = dict.fromkeys((WEB / rel).parent for rel in rels if rel.startswith("vendor/"))
    texts = [f"{folder.name}\n{next(folder.glob('*LICEN*')).read_text(encoding='utf-8')}"
             for folder in folders]
    return "<!--\n" + "\n\n".join(texts).replace("--", "- -") + "\n-->\n"


def _style(rel: str) -> str:
    """A stylesheet with its pictures inside."""
    def inline(match):
        ref = match.group(1).strip("'\"")
        if ref.startswith(("data:", "#")):
            return match.group(0)
        picture = (WEB / rel).parent / ref
        if picture.suffix != ".png":
            raise ValueError(f"{rel}: cannot put {ref} into the page")
        return f"url(data:image/png;base64,{base64.b64encode(picture.read_bytes()).decode()})"
    return re.sub(r"url\(([^)]+)\)", inline, _asset(rel))


def _finite(value: Any) -> Any:
    """NaN and infinity are not JSON; the page would not open. They become null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _json_for_html(value: Any) -> str:
    """JSON that cannot end the <script> element it is put in."""
    try:
        text = json.dumps(value, allow_nan=False, default=str, separators=(",", ":"))
    except ValueError:
        text = json.dumps(_finite(value), allow_nan=False, default=str, separators=(",", ":"))
    return text.replace("<", "\\u003c")


def build_page(title: str, css: str, body: str, scripts: Sequence[str], data: Any,
               styles: Sequence[str] = (), libraries: Sequence[str] = (),
               blocks: Dict[str, str] = None) -> str:
    """One whole page. ``title`` is text; ``css``, ``body`` and ``scripts`` are
    ours and go in as they are. The page reads ``data`` from ``script#data``."""
    code = [_asset(rel) for rel in libraries] + list(scripts)
    for text in code:
        if re.search(r"</script|<!--", text, re.I):
            raise ValueError("a script holds text that would end its element")
    hashes = " ".join(
        f"'sha256-{base64.b64encode(hashlib.sha256(text.encode('utf-8')).digest()).decode()}'"
        for text in code)
    policy = (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline'; "
              "img-src data: https://server.arcgisonline.com; base-uri 'none'; form-action 'none'")
    held = {"data": _json_for_html(data), **(blocks or {})}
    return "".join([
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="UTF-8">\n',
        _licences(libraries),
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">\n',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n',
        f"<title>{escape(title)}</title>\n",
        *(f"<style>{_style(rel)}</style>\n" for rel in styles),
        f"<style>{css}</style>\n</head>\n<body>\n{body}\n",
        *(f'<script type="application/json" id="{name}">{text}</script>\n'
          for name, text in held.items()),
        *(f"<script>{text}</script>\n" for text in code),
        "</body>\n</html>\n",
    ])


# --------------------------------------------------------------- Leaflet maps

_MAP_CSS = """
html, body, #map { margin: 0; height: 100%; }
#map { background: #0a0e1a; }
#notice { position: fixed; top: 10px; left: 50%; transform: translateX(-50%); z-index: 1000;
  max-width: 60%; background: #37474f; color: #fff; padding: 6px 12px; border-radius: 6px;
  font: 13px sans-serif; text-align: center; }
#notice[hidden] { display: none; }
#about { position: fixed; bottom: 30px; left: 10px; z-index: 1000; background: #fff; color: #222;
  padding: 10px 15px; border-radius: 8px; box-shadow: 0 2px 6px rgba(0,0,0,.3); font: 13px sans-serif; }
.leaflet-popup-content h4 { margin: 0 0 8px; font-size: 15px; overflow-wrap: anywhere; }
.leaflet-popup-content th { text-align: left; padding-right: 8px; white-space: nowrap; }
.leaflet-popup-content td { overflow-wrap: anywhere; }
.face { float: right; margin: 0 0 4px 8px; line-height: 0; }
"""


def on_earth(lat: Any, lon: Any) -> bool:
    """A position that can be drawn. 0,0 is what a radio with no fix sends."""
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in (lat, lon)) and abs(lat) <= 90 and abs(lon) <= 180 and (lat, lon) != (0, 0)


def leaflet_page(title: str, groups: List[Dict[str, Any]], about: str = "",
                 center: Tuple[float, float] = (20.0, 0.0), zoom: int = 13,
                 heat: Dict[str, Any] = None) -> str:
    """A map page; the shapes are described in web/js/saved_map.js.

    ``about`` is HTML for the box in the corner: escape what goes in it.
    ``zoom`` is also the closest the page goes when it fits the shapes.
    """
    return build_page(
        title, _MAP_CSS,
        '<div id="map"></div>\n<div id="notice" role="status" hidden></div>'
        + (f'\n<div id="about">{about}</div>' if about else ""),
        scripts=[], data={"center": center, "zoom": zoom, "groups": groups, "heat": heat},
        styles=[f"{LEAFLET}.css"],
        libraries=[f"{LEAFLET}.js", *([HEAT_JS] if heat else []),
                   "js/basemap.js", "js/coastline.js", "js/lxmface.js", "js/saved_map.js"],
        blocks={"land": _asset(LAND)})
