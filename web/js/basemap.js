/**
 * Is the background (map tile) picture really there? Used by the live map and
 * by the maps saved to a file (js/saved_map.js).
 *
 * watchBasemap(layer, showOutline, onChange): call it before the layer is
 * added, the first tiles count too. onChange(missing) gets '' (all there),
 * 'part' or 'all'. showOutline() is called each time a picture is missing.
 * basemapNotice(missing, outlineDrawn): the words for it.
 * BYTE-IDENTICAL in MeshForge and MeshAnchor.
 */
function basemapNotice(missing, outlineDrawn) {
    return !missing ? ''
        : missing === 'part' ? 'Part of the background did not load.'
        : outlineDrawn ? 'Outline map only: the full background needs the internet. Shores are rough.'
        : 'No background map: it needs the internet. Pins do not.';
}

function watchBasemap(layer, showOutline, onChange) {
    // Leaflet asks for each tile once and never again, so without a retry the
    // map stays blank (and the notice stays up) after the internet returns.
    const RETRY_MS = 30000;
    const shown = new Set();       // real pictures on screen now
    const failed = new Set();      // tiles on screen with no picture
    const urls = new WeakMap();    // each tile's own address; an error overwrites src
    let missing = '';
    let timer = null;
    let bad = false;               // the last thing heard: no picture came
    const judge = () => {
        const next = shown.size === 0 ? (bad || failed.size ? 'all' : '')
            : failed.size ? 'part' : '';
        if (next) showOutline();   // it also fills the gaps between pictures
        if (next !== missing) { missing = next; onChange(missing); }
    };
    const retry = () => failed.forEach(tile => { tile.src = urls.get(tile); });
    layer.on('tileloadstart', (e) => urls.set(e.tile, e.tile.src));
    layer.on('loading', () => {
        // A dead uplink can hang for minutes before the browser gives up.
        clearTimeout(timer);
        timer = setTimeout(() => { bad = true; judge(); }, 8000);
    });
    layer.on('load', () => clearTimeout(timer));   // every tile has answered
    layer.on('tileload', (e) => {
        // After an error Leaflet loads errorTileUrl into the same tile and
        // fires tileload for it: that is not a picture of the map.
        if (e.tile.src.startsWith('data:')) return;
        failed.delete(e.tile);
        shown.add(e.tile);
        bad = false;
        judge();
    });
    // An animated zoom cancels waiting tiles: tileabort, and no tileunload.
    layer.on('tileunload tileabort', (e) => { shown.delete(e.tile); failed.delete(e.tile); judge(); });
    layer.on('tileerror', (e) => { failed.add(e.tile); bad = true; judge(); });
    setInterval(retry, RETRY_MS);
    window.addEventListener('online', retry);
}
