/**
 * The map's own coastline, for when the background pictures do not come.
 *
 * coastline(map, onDrawn, load) returns show(). The first show() gets the outline
 * from this box (1.5 MB, once a page), or from load() in a page that holds it,
 * and draws it under the pictures, where it stays:
 * pictures are opaque and hide it. After a failed fetch, show() tries again,
 * 25 s later at the soonest. onDrawn runs once, when the outline is really on the map.
 *
 * Data: Natural Earth, public domain; the format is in scripts/build_coastline.py.
 * It is an outline: a shore can be 1 km off, so a pin near it can sit in the sea.
 * BYTE-IDENTICAL in MeshForge and MeshAnchor.
 */
function coastline(map, onDrawn, load) {
    const URL = 'vendor/natural-earth-5.1.2/land.json';
    const STYLE = { stroke: true, color: '#6b7f96', weight: 1, fillColor: '#2c3a4c',
                    fillOpacity: 1, interactive: false, smoothFactor: 1 };
    let asked = false;

    function unpack(flat) {
        const ring = [];
        for (let i = 0, x = 0, y = 0; i < flat.length; i += 2) {
            x += flat[i]; y += flat[i + 1];
            ring.push([y / 1000, x / 1000]);
        }
        return ring;
    }

    function draw(polygons) {
        const pane = map.createPane('coastline');
        pane.style.zIndex = 150;               // the pictures are at 200
        pane.style.pointerEvents = 'none';
        const renderer = L.canvas({ pane: 'coastline', padding: 0.3 });
        const lands = polygons.map(polygon => {
            const rings = polygon.map(unpack);
            const box = L.latLngBounds(rings[0]);
            return { rings, south: box.getSouth(), north: box.getNorth(),
                     west: box.getWest(), east: box.getEast(), on: new Map() };
        });
        // Only what is in view and at least a pixel wide: the world is 226,000
        // points. The world repeats sideways, as it does in the pictures.
        const update = () => {
            const view = map.getBounds().pad(0.5);
            const pixel = 360 / (256 * Math.pow(2, map.getZoom()));
            const first = Math.floor((view.getWest() + 180) / 360);
            const last = Math.floor((view.getEast() + 180) / 360);
            for (const land of lands) {
                const seen = new Set();
                if (land.north >= view.getSouth() && land.south <= view.getNorth()
                        && Math.max(land.north - land.south, land.east - land.west) >= pixel) {
                    for (let turn = first; turn <= last; turn++) {
                        const by = turn * 360;
                        if (land.east + by >= view.getWest() && land.west + by <= view.getEast()) seen.add(by);
                    }
                }
                land.on.forEach((shape, by) => {
                    if (!seen.has(by)) { shape.remove(); land.on.delete(by); }
                });
                seen.forEach(by => {
                    if (land.on.has(by)) return;
                    const rings = by ? land.rings.map(r => r.map(([y, x]) => [y, x + by])) : land.rings;
                    land.on.set(by, L.polygon(rings, { ...STYLE, pane: 'coastline', renderer }).addTo(map));
                });
            }
        };
        map.on('moveend', update);
        update();
    }

    return function show() {
        if (asked) return;
        asked = true;
        (load ? Promise.resolve().then(load) : fetch(URL)
            .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); }))
            .then(polygons => { draw(polygons); onDrawn(); })
            .catch(e => {
                console.warn('No coastline:', e.message);
                if (!map.getPane('coastline')) setTimeout(() => { asked = false; }, 25000);
            });
    };
}
