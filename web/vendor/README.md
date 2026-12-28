# Map libraries, served from this box

The map must draw with no internet, so these files are kept here and not
loaded from a CDN. `src/utils/saved_page.py` also puts them INTO the maps the
app saves to a file. The libraries are unmodified copies from the npm packages.

| Folder | Licence | Used by |
|---|---|---|
| `leaflet-1.9.4` | BSD-2-Clause | map, line of sight |
| `leaflet.markercluster-1.5.3` | MIT | map |
| `leaflet.heat-0.2.0` | BSD-2-Clause | map (heatmap) |
| `d3-7.8.5` | ISC | map (topology) |
| `chart.js-4.5.1` | MIT | line of sight |
| `natural-earth-5.1.2` | public domain | map (coastline, by `web/js/coastline.js`) |

`natural-earth-5.1.2/land.json` is data, built by `scripts/build_coastline.py`.

To update a library: take the file from `registry.npmjs.org`, put it in a NEW folder
named with its version (browsers cache by path), keep its licence file, then
change the page, the paths in `src/utils/saved_page.py` and the hash in `tests/test_map_offline.py`.
