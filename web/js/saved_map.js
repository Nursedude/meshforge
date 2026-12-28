/**
 * The page script of a map saved to a file (coverage, heatmap, tactical).
 * utils/saved_page.py puts it, its libraries and its data INTO the file, so
 * the file opens from a disk, a stick or a mail with no internet and no server.
 *
 * Data (script#data): { center, zoom, groups: [{ name, show, shapes }], heat }.
 * Shapes: dot { at, color, r }, circle { at, m }, line { pts }, area { pts };
 * each may carry tip (text) and card { title, rows, face }.
 * Every name comes off the air: it is set as TEXT, never as HTML.
 * BYTE-IDENTICAL in MeshForge and MeshAnchor.
 */
(() => {
    const data = JSON.parse(document.getElementById('data').textContent);
    const map = L.map('map', { preferCanvas: true, worldCopyJump: true })
        .setView(data.center, data.zoom);

    // --- background: Esri only. OpenStreetMap answers a page opened from a
    // file with an "Access blocked" picture (seen 2026-12-27).
    const ESRI = 'https://server.arcgisonline.com/ArcGIS/rest/services/';
    const base = (service, credit) => L.tileLayer(`${ESRI}${service}/MapServer/tile/{z}/{y}/{x}`, {
        attribution: `Background &copy; Esri, ${credit}`, maxZoom: 19, maxNativeZoom: 17,
        errorTileUrl: 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7'
    });
    const bases = {
        Street: base('World_Street_Map', 'HERE, Garmin, OpenStreetMap contributors'),
        Satellite: base('World_Imagery', 'Maxar, Earthstar Geographics'),
        Terrain: base('World_Topo_Map', 'HERE, Garmin, OpenStreetMap contributors')
    };
    const missing = new Map();
    let now = bases.Street;
    let outlineDrawn = false;
    const say = () => {
        const words = basemapNotice(missing.get(now), outlineDrawn);
        const notice = document.getElementById('notice');
        notice.textContent = words;
        notice.hidden = !words;
    };
    const outline = coastline(map, () => { outlineDrawn = true; say(); },
        () => JSON.parse(document.getElementById('land').textContent));
    for (const layer of Object.values(bases)) {
        watchBasemap(layer, outline, (what) => { missing.set(layer, what); say(); });
    }
    map.on('baselayerchange', (e) => { now = e.layer; say(); });
    now.addTo(map);

    // --- what is on the map
    const text = (tag, words) => {
        const el = document.createElement(tag);
        el.textContent = words;
        return el;
    };
    function card({ title, rows, face }) {
        const el = document.createElement('div');
        if (face) {
            const picture = document.createElement('div');
            picture.className = 'face';
            picture.title = 'LXMFace identity (made from the address)';
            picture.innerHTML = lxmface(seedForId(face), 36);   // drawn from the id, holds none of its text
            el.append(picture);
        }
        el.append(text('h4', title));
        const table = document.createElement('table');
        for (const [label, value] of rows) {
            const tr = document.createElement('tr');
            tr.append(text('th', label), text('td', value));
            table.append(tr);
        }
        el.append(table);
        return el;
    }
    const style = (s) => ({ color: s.color, weight: s.weight || 2, dashArray: s.dash || null,
                            opacity: s.opacity || 0.8, fillOpacity: s.fill || 0.1 });
    const make = {
        dot: (s) => L.circleMarker(s.at, { radius: s.r || 6, color: '#fff', weight: 1.5,
                                           fillColor: s.color, fillOpacity: 0.9 }),
        circle: (s) => L.circle(s.at, { ...style(s), radius: s.m }),
        line: (s) => L.polyline(s.pts, style(s)),
        area: (s) => L.polygon(s.pts, style(s))
    };
    const reach = L.latLngBounds([]);
    const overlays = {};
    for (const group of data.groups) {
        const layer = L.layerGroup();
        for (const s of group.shapes) {
            const shape = make[s.kind](s);
            if (s.tip) shape.bindTooltip(text('span', s.tip));
            // built when it is opened: a card for each of 50,000 nodes is not
            if (s.card) shape.bindPopup(() => card(s.card), { maxWidth: 300 });
            shape.addTo(layer);
            if (s.kind === 'circle') reach.extend(L.latLng(s.at).toBounds(2 * s.m));
            else reach.extend(s.at || L.latLngBounds(s.pts));
        }
        overlays[group.name] = layer;
        if (group.show) layer.addTo(map);
    }
    if (data.heat) {
        overlays[data.heat.name] = L.heatLayer(data.heat.points, {
            radius: data.heat.radius, blur: 15, gradient: { 0.4: 'blue', 0.65: 'lime', 1: 'red' }
        }).addTo(map);
        data.heat.points.forEach(p => reach.extend([p[0], p[1]]));
    }
    L.control.layers(bases, overlays).addTo(map);
    if (reach.isValid()) map.fitBounds(reach, { padding: [40, 40], maxZoom: data.zoom });
})();
