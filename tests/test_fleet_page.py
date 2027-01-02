"""Tests for the /fleet honest-NOC visual (Phase 3 of the fleet-truth arc).

The page (web/fleet.html) is a faithful PROJECTION of /api/fleet/truth — same
bytes both consumers read. These tests pin the projection's honesty contract
statically (the render "money test" pins, minus a live browser):

- the route serves the page with security headers;
- the TRUTH sections read ONLY /api/fleet/truth; the NOC-local visibility
  section (logging/diag/soak, 2026-07-19) reads a fixed, test-pinned
  allowlist of local diagnostics endpoints and never feeds the verdict;
- the state mapping is DEFAULT-DARK — an unknown/new state string can never
  render green;
- no raw IP anywhere in the page source (MF014/MF015);
- the page is self-contained (no external scripts/styles);
- the legend names DARK as a first-class state;
- the logs panel's unit dropdown carries every server-allowlisted unit
  (reader/writer drift pin, honest_failure_modes #5).
"""

import re
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from utils.map_http_handler import MapRequestHandler

FLEET_HTML = Path(__file__).parent.parent / "web" / "fleet.html"


@pytest.fixture(scope="module")
def page_source() -> str:
    assert FLEET_HTML.exists(), "web/fleet.html missing"
    return FLEET_HTML.read_text(encoding="utf-8")


def _make_handler() -> MapRequestHandler:
    h = MapRequestHandler.__new__(MapRequestHandler)
    h.headers = {}
    h.wfile = BytesIO()
    h.send_response = MagicMock()
    h.end_headers = MagicMock()
    sent_headers: list = []
    h.send_header = lambda k, v: sent_headers.append((k, v))
    h._sent_headers = sent_headers
    h.web_dir = None  # fall back to repo web/ next to src/
    return h


class TestFleetPageRoute:
    def test_serve_fleet_page_serves_html(self):
        h = _make_handler()
        h._serve_fleet_page()
        h.send_response.assert_called_once_with(200)
        body = h.wfile.getvalue()
        assert b"Fleet Truth" in body
        assert b"/api/fleet/truth" in body

    def test_serve_fleet_page_sends_security_headers(self):
        h = _make_handler()
        h._serve_fleet_page()
        names = [k for k, _ in h._sent_headers]
        assert "Content-Security-Policy" in names
        assert "X-Content-Type-Options" in names
        assert "Cache-Control" in names

    def test_dispatch_routes_fleet_to_page(self):
        h = _make_handler()
        h.path = "/fleet"
        h.is_warming = False
        h._serve_fleet_page = MagicMock()
        h._dispatch_get("/fleet")
        h._serve_fleet_page.assert_called_once()

    def test_endpoint_label_covers_fleet(self):
        assert MapRequestHandler._endpoint_label("/fleet") == "/fleet"


class TestFleetPageHonestyContract:
    # The page's entire fetch surface: the truth SSOT + the three NOC-local
    # diagnostics endpoints (logging/diag/soak). Anything else is a contract
    # break — the truth sections must keep reading the truth document alone.
    ALLOWED_FETCH_TARGETS = {"TRUTH_URL", "SLO_URL", "DELIVERY_URL", "WAN_URL",
                             "UPLINK_URL", "logsUrl"}
    ALLOWED_PATH_LITERALS = {
        "/api/fleet/truth", "/fleet/slo",
        "/fleet/delivery",             # Delivery pane, replaced lab rollup (2026-09-23)
        "/fleet/logs", "/fleet/wan",   # WAN path ladder pane (2026-09-06)
        "/fleet/uplink",               # Starlink dish + sky map pane (2026-09-14)
    }

    def test_fetch_surface_is_allowlisted(self, page_source):
        """Every fetch() targets a named, allowlisted URL constant/helper."""
        fetches = re.findall(r"fetch\(\s*([A-Za-z_]\w*)", page_source)
        assert fetches, "page must fetch the truth endpoint"
        assert set(fetches) <= self.ALLOWED_FETCH_TARGETS, (
            f"unexpected fetch target(s): {set(fetches) - self.ALLOWED_FETCH_TARGETS}"
        )
        assert "TRUTH_URL" in fetches, "the truth endpoint must still be read"

    def test_endpoint_path_literals_are_allowlisted(self, page_source):
        """Belt for the fetch pin: the only absolute-path string literals in
        the page are the allowlisted endpoints — no side-channel URLs."""
        literals = set(re.findall(r"'(/[A-Za-z0-9_./-]+)'", page_source))
        assert literals == self.ALLOWED_PATH_LITERALS, (
            f"path-literal drift: {literals ^ self.ALLOWED_PATH_LITERALS}"
        )

    def test_local_panels_never_feed_the_verdict(self, page_source):
        """renderVerdict (the fleet verdict) is called only from renderAll on
        a truth fetch — the local pollLocal() path must not touch it."""
        m = re.search(r"async function pollLocal\(\)\s*\{(.*?)\n    \}",
                      page_source, re.DOTALL)
        assert m, "pollLocal missing"
        body = m.group(1)
        for forbidden in ("renderVerdict", "renderAll", "renderBoxes",
                          "renderMatrix", "fleet_state"):
            assert not re.search(rf"\b{forbidden}\b", body), (
                f"pollLocal must not touch truth rendering ({forbidden})"
            )

    def test_state_mapping_is_default_dark(self, page_source):
        """stClass: only exact 'healthy'/'failed' escape dark. An unknown or
        undefined state falls through to 'dark' — never green."""
        m = re.search(
            r"function stClass\(s\)\s*\{(.*?)\}", page_source, re.DOTALL)
        assert m, "stClass function missing"
        body = m.group(1)
        assert "if (s === 'healthy') return 'healthy';" in body
        assert "if (s === 'failed') return 'failed';" in body
        # The fall-through — the load-bearing line.
        assert re.search(r"return 'dark';\s*$", body.strip()), (
            "stClass must END by returning 'dark' for everything else"
        )
        # No other return paths exist that could leak a green class.
        returns = re.findall(r"return\s+'(\w+)'", body)
        assert returns == ["healthy", "failed", "dark"]

    def test_no_raw_ip_in_source(self, page_source):
        """MF014/MF015 money test: no dotted-quad anywhere in the page."""
        hits = re.findall(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", page_source)
        assert hits == [], f"raw IP-like literals in fleet.html: {hits}"

    def test_self_contained_no_external_resources(self, page_source):
        assert "<script src=" not in page_source
        assert "<link " not in page_source
        assert "https://" not in page_source and "http://" not in page_source

    def test_legend_names_dark_as_first_class(self, page_source):
        assert "DARK" in page_source
        assert "no data never reads green" in page_source

    def test_fetch_failure_renders_dark_not_held_green(self, page_source):
        """The page itself obeys honest_failure_modes #2: a truth-endpoint
        fetch failure flips the verdict DARK with the failure named."""
        assert "renderFetchFailure" in page_source
        m = re.search(r"function renderFetchFailure\([^)]*\)\s*\{(.*?)\n    \}",
                      page_source, re.DOTALL)
        assert m, "renderFetchFailure missing"
        assert "'state dark'" in m.group(1)
        assert "unreachable" in m.group(1)


class TestFleetPageLocalPanels:
    """The NOC-local visibility section (logging/diag/soak — the 1.0 Fleet
    Monitor features, restored 2026-07-19)."""

    def test_panels_present(self, page_source):
        for panel_id in ("verdicts", "schedules", "soak", "logs",
                         "log-unit", "log-priority", "log-refresh"):
            assert f'id="{panel_id}"' in page_source, f"missing panel: {panel_id}"

    def test_section_is_labeled_local(self, page_source):
        """The section must declare itself LOCAL so an operator can't read a
        one-box journal tail as a fleet-wide claim."""
        assert "NOC-LOCAL VISIBILITY" in page_source
        assert "not the fleet-truth document" in page_source

    def test_panel_failures_render_dark_not_held(self, page_source):
        """Every local fetch path routes its failure into a visible in-panel
        error — no silent catch, no held reading."""
        assert "panelErr" in page_source
        m = re.search(r"function panelErr\([^)]*\)\s*\{(.*?)\n    \}",
                      page_source, re.DOTALL)
        assert m, "panelErr missing"
        assert "unreachable" in m.group(1)

    def test_verdict_pill_mapping_is_default_dark(self, page_source):
        """vstatusClass: only exact OK (non-stale) is green; OK-but-stale is
        CONCERN; unknown statuses fall through to dark."""
        m = re.search(r"function vstatusClass\([^)]*\)\s*\{(.*?)\n    \}",
                      page_source, re.DOTALL)
        assert m, "vstatusClass missing"
        body = m.group(1)
        assert "stale ? 'concern' : 'ok'" in body
        assert re.search(r"return 'dark';\s*$", body.strip()), (
            "vstatusClass must END by returning 'dark'"
        )

    def test_log_unit_dropdown_covers_server_allowlist(self, page_source):
        """Reader/writer drift pin: every unit the server allowlists must be
        offered by the page, so the panel can't silently lose a unit when the
        server side grows (honest_failure_modes #5)."""
        server_units = MapRequestHandler._FLEET_LOG_UNITS
        assert server_units, "server allowlist empty?"
        for unit in server_units:
            assert f"['{unit}'" in page_source, (
                f"log-unit dropdown missing server-allowlisted unit {unit!r}"
            )


class TestSdrLine:
    """The SDR line (2026-10-05): rendered only when the box reports one,
    escaped, and coloured through the default-dark stClass — never green
    on its own say-so."""

    def test_sdr_line_renders_through_stclass_and_esc(self, page_source):
        m = re.search(r"function renderBoxes\(doc\)\s*\{(.*?)\n    \}",
                      page_source, re.DOTALL)
        assert m, "renderBoxes missing"
        body = m.group(1)
        assert re.search(r"b\.sdr\s*\?", body), "sdr line must be optional"
        assert "stClass(b.sdr.state)" in body
        assert "esc(b.sdr.line)" in body


def test_tile_distinguishes_detached_from_dormant_and_shows_rejoined():
    """P3 (2026-10-05): a travelling/bench box is DETACHED, not 'declared off',
    and a detached box that answers has REJOINED — fleet_truth sets
    reach.rejoined and the reason prefix 'declared detached'; the tile must
    render both instead of calling every silent box DORMANT."""
    src = FLEET_HTML.read_text()
    assert "r.rejoined" in src
    assert "declared detached" in src
    assert "DETACHED" in src and "REJOINED" in src


def test_dormant_tile_shows_until_in_the_viewers_zone():
    """10-06: the kiai tile read 'until 2026-10-07T02:49:26Z' only. The tile
    formats reach.until (epoch) with the browser's own locale/zone."""
    src = FLEET_HTML.read_text()
    assert "r.until" in src
    assert "toLocaleString" in src


def test_resolution_chip_is_labelled():
    """The bare 'dns' chip read as a stray word on a dormant tile."""
    src = FLEET_HTML.read_text()
    assert 'title="name resolved via' in src


def _render_structural_dark_body() -> str:
    m = re.search(r"function renderStructuralDark\(doc\) \{(.*?)\n    \}\n",
                  FLEET_HTML.read_text(), re.S)
    assert m, "renderStructuralDark missing"
    return m.group(1)


def test_blind_spot_fold_is_an_explicit_allowlist():
    """10-20: the Known Blind Spots pane was ~12 KB of prose. Rows now fold
    away by status — but ONLY the two deliberate ones (accepted gap, closed
    kept for the record). The fold is a literal allowlist, so a status the
    page has never heard of stays VISIBLE (default-dark, like stClass)."""
    body = _render_structural_dark_body()
    m = re.search(r"const FOLDED = new Set\(\[([^\]]*)\]\)", body)
    assert m, "fold set must be a literal Set"
    assert sorted(re.findall(r"'(\w+)'", m.group(1))) == ["accepted", "closed"]
    assert "rows.filter(sd => !folds(sd))" in body, "visible rows = everything NOT folded"
    assert "FOLDED.has(sd.status) && !offHere(sd)" in body


def test_blind_spot_rows_are_one_line_with_prose_behind_details():
    body = _render_structural_dark_body()
    assert "esc(sd.dark)" in body, "the one-line residual is the visible text"
    assert "<details" in body and "esc(sd.detail)" in body
    assert "esc(sd.status" in body and "esc(sd.since" in body


def test_closed_blind_spot_is_not_styled_dark():
    """2026-10-20 review: inside the fold a closed row wore the same dark
    span as a live blind spot. Status picks the class from a LITERAL map
    (never string-built from data), and closed maps to its own class."""
    body = _render_structural_dark_body()
    m = re.search(r"const SD_CLASS = \{([^}]*)\}", body)
    assert m, "status -> class must be a literal map"
    assert re.search(r"closed:\s*'sd-closed'", m.group(1))
    assert "SD_CLASS[sd.status]" in body


def test_missing_one_liner_shows_a_marker_not_the_record():
    """A row without `dark` (an older peer doc, a new row) must not pour its
    whole record into the one-line summary."""
    body = _render_structural_dark_body()
    assert "sd.dark || sd.detail" not in body
    assert "no one-line residual" in body


#: The only places renderStructuralDark may read a row field WITHOUT esc():
#: none of them puts the value into the HTML.
_SD_UNESCAPED_OK = (
    r"FOLDED\.has\(sd\.status\)",     # fold membership test
    r"SD_CLASS\[sd\.status\]",         # literal-map lookup; the CLASS is ours
    r"sd => sd\.dark\s*\?",            # truthiness test for the marker
    r"sd\.(?:scope|status) [!=]== '\w+'",  # compared with a literal, never rendered
    r"Array\.isArray\(sd\.watched_in\)",  # type test before the escaped join
    r"isOpen\(sd\.id\)",                # Set lookup -> literal ' open'
)


def test_blind_spot_row_fields_are_escaped_in_the_renderer():
    """2026-10-20 review round 2: S9's concatenation regex cannot see
    `(live.map(line)…`, `oneLine(sd)` or `(SD_CLASS[...] || '')`, so it
    could not catch a dropped esc() inside this renderer. Pin it here: every
    sd.<field> is esc()d, or is one of the named non-rendering reads."""
    body = _render_structural_dark_body()
    rest = re.sub(r"esc\(sd\.\w+", "", body)
    for ok in _SD_UNESCAPED_OK:
        assert re.search(ok, rest), f"stale allowlist entry: {ok}"
        rest = re.sub(ok, "", rest)
    assert not re.findall(r"\bsd\.\w+", rest), re.findall(r"\bsd\.\w+", rest)


def test_blind_spot_watched_elsewhere_is_never_folded_or_struck():
    """2026-10-20 review round 3: the registry is served by BOTH NOCs, and a
    status earned by MeshForge's probes folded and struck through on
    MeshAnchor, whose boxes run none of them. scope is resolved server-side;
    the page keeps elsewhere/unknown rows visible, marked, and off the
    closed styling."""
    body = _render_structural_dark_body()
    # default-dark: a row with NO scope (an older server) is off-here too
    assert "const offHere = sd => sd.status !== 'open' && sd.scope !== 'here';" in body
    assert "Array.isArray(sd.watched_in)" in body, "a non-list must not throw the poll"
    assert "offHere(sd) ? 'sd-offhere' : (SD_CLASS[sd.status] || '')" in body
    assert "not on this NOC" in body and "coverage scope not recorded" in body
    assert "unwatched on this NOC" not in body, "the residual is the dark line's claim, not scope's"


def test_blind_spot_open_rows_survive_the_poll():
    """2026-10-20 review round 3: innerHTML rebuilt on every 5 s poll
    snapped an open record shut mid-read."""
    body = _render_structural_dark_body()
    assert "querySelectorAll('details[open][data-sd]')" in body
    assert 'data-sd="\' + esc(sd.id) + \'"\' + isOpen(sd.id)' in body
    assert "data-sd=\"fold:\"' + isOpen('fold:')" in body


class TestMonitorPage:
    """web/monitor.html: the plain-words fleet page beside /fleet (2027-01-01)."""

    @pytest.fixture(scope="class")
    def src(self):
        return (Path(__file__).resolve().parents[1] / "web" / "monitor.html").read_text(encoding="utf-8")

    def test_only_two_exact_words_are_a_verdict(self, src):
        rule = ("const kind=c=>!c?'h':c.state==='healthy'?'o':c.state==='failed'?'x':"
                "c.state==='dark'&&c.absent===true?'-':'h';")
        assert src.count(rule) == 1
        # a box counts as well only while its own reading is young
        assert ("const main=b=>off(b)?'-':b.box_state==='healthy'&&!(now('truth',b.reachable.age_s)<=900)?'h'"
                ":kind({state:b.box_state});") in src

    def test_the_short_address_serves_it_and_the_old_page_links_to_it(self, src, page_source):
        h = _make_handler()
        h.path, h.is_warming = "/monitor", False
        h._dispatch_get("/monitor")
        assert h.wfile.getvalue().decode() == src
        assert 'href="/monitor"' in page_source
        assert '<a href="/fleet">The older fleet page' in src

    def test_a_phone_keeps_the_names_of_the_checks(self, src):
        def block(opening):
            """What stands between the braces of one @media rule, and nothing after it."""
            assert src.count(opening) == 1
            start = end = src.index(opening) + len(opening)
            depth = 1
            while depth:
                depth += {"{": 1, "}": -1}.get(src[end], 0)
                end += 1
            return src[start:end - 1]

        phone = block("@media(max-width:760px){\n")
        assert len(phone) < 4000 and "<script" not in phone
        pinned = ".row.head{position:sticky;top:0;"
        assert pinned in phone and src.count(".row.head{position:sticky") == 1         # the wide screen stays as it is
        assert ".row.head{display:none}" not in src
        assert "max-height:108px;overflow:hidden" in phone and ".c,.name{scroll-margin-top:" in phone
        assert ".row.head{position:static}" in block("@media(max-width:760px) and (max-height:500px){")
        assert not re.search(r"(?:#board|#top \.in|(?<![\w.-])\.in)[^{},]*\{[^}]*overflow", src)   # that would unpin them

    def test_it_reads_only_these_feeds(self, src):
        paths = set(re.findall(r"'(/(?:api|fleet)/[a-z/-]+)", src))
        assert paths == {"/api/fleet/truth", "/fleet/slo", "/fleet/wan", "/fleet/uplink",
                         "/fleet/delivery", "/fleet/tracer-fires", "/fleet/spectrum"}

    def test_a_silent_feed_takes_the_verdict_away(self, src):
        assert "const lostTruth=()=>!got.truth||mono()-at.truth>STALE;" in src
        assert "const s=!L?sentence():" in src
        # ages follow the page's own timer; the wall clock only notices a laptop that slept
        assert src.count("Date.now()") == 2
        assert "if(d>5)for(const k in at)at[k]-=d" in src

    def test_the_document_verdict_outranks_healthy_boxes(self, src):
        i, j = src.index("got.truth.fleet_state!=='healthy'"), src.index("and all is well.`")
        assert i < j and "const E=got.truth.fanout?.error;if(E)return" in src

    def test_it_works_without_internet_and_names_no_address(self, src):
        assert not re.search(r"(?:src|href)=[\"']?https?:|@import|url\(", src)
        assert not re.search(r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+", src)
