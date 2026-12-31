"""Text that other people send must never become part of the map page's HTML.

A node picks its own name and anyone can send a message, so a name such as
`<img src=x onerror=...>` ran as script in the operator's browser (SEC-3,
found 2026-12-30). The page policy cannot stop it: it allows inline script.
"""
import html
import http.server
import json
import re
import shutil
import threading
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parent.parent / "web" / "node_map.html"

# What a stranger's node or message can fill in, by the names the page uses.
FOREIGN = re.compile(
    r"\b(name|from|preview|content|lastSeen|lastHeardText|rawId)\b"
    r"|\.(name|id|role|hardware|channel_name|link_type|network|content"
    r"|from_id|target|target_name|last_seen|hops_away|relay_node|snr)\b")
# Safe forms: escaped, cut to a safe alphabet, made a number, or only a test.
SAFE = re.compile(r"^(escHtml\(|escapeHtml\(|Number\(|lxmface\()|\.replace\(/\[\^a-zA-Z0-9")
EXPR = re.compile(r"\$\{((?:[^{}`]|\{[^{}]*\})*)\}")
TAG = re.compile(r"</?[a-z][a-z0-9]*[\s>]")


def _raw_values(text):
    bad = []
    for n, line in enumerate(text.splitlines(), 1):
        if not TAG.search(line):
            continue
        for expr in EXPR.findall(line):
            expr = expr.strip()
            if " ? " in expr:  # a test picks between two fixed texts
                expr = expr.split(" ? ", 1)[1]
                expr = re.sub(r"'[^']*'", "", expr)
            if FOREIGN.search(expr) and not SAFE.search(expr):
                bad.append(f"{n}: {expr}")
    return bad


def test_no_foreign_text_goes_into_the_page_raw():
    assert _raw_values(PAGE.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("line", [
    '<span>${name}</span>', '<h3>${props.name || props.id}</h3>',
    '<div title="${msg.content}">', '<b>${cn.name} (${cn.dependents})</b>'])
def test_the_check_sees_a_raw_value(line):
    assert _raw_values(line)


def test_an_id_inside_onclick_is_escaped_for_script_and_for_html():
    calls = re.findall(r'onclick="toggleNodeTrail\((.*?), event\)"',
                       PAGE.read_text(encoding="utf-8"))
    assert calls == ["'${escHtml(escJsString(rawId))}'"]


# ---------------------------------------------------------------- in a browser
# The check above knows only the names it lists. Here every panel gets hostile
# text and the page itself says whether any of it became an element or ran.
EVIL = "x'\"><img src=x data-pwn onerror=__ran()>&#39;);__ran();//"
_HEAD = """<script>window.__n=0;window.__ran=()=>{window.__n++};
window.fetch=()=>Promise.resolve(new Response('{}',{status:200}));const EVIL=%s;</script>""" % json.dumps(EVIL).replace("</", "<\\/")
_TAIL = """<script>window.addEventListener('load',()=>setTimeout(async()=>{
const out={},wait=ms=>new Promise(r=>setTimeout(r,ms));
const see=async(name,where,draw)=>{window.__n=0;let err='';try{await draw()}catch(e){err=String(e)}
  await wait(150);const el=typeof where==='string'?document.querySelector(where):where;
  out[name]={shown:!!el&&(el.textContent.includes('data-pwn')||el.innerHTML.includes('data-pwn')),
             made:el?el.querySelectorAll('[data-pwn]').length:-1,ran:window.__n,err}};
%s
const o=document.createElement('pre');o.id='SAID';o.textContent=JSON.stringify(out);
document.body.appendChild(o)},900));</script></body>"""
_MAP = """const E=EVIL,box=document.body.appendChild(document.createElement('div'));
const f=(i,net)=>({type:'Feature',geometry:{type:'Point',coordinates:[-156+i*0.15,20]},
  properties:{id:E+i,name:E,network:net,is_online:true,role:E,hardware:E,channel_name:E,
    link_type:E,last_seen:E,snr:E,hops_away:E,relay_node:E,peer_heard:E}});
const G={type:'FeatureCollection',properties:{},features:[f(0,'meshtastic'),f(1,'meshtastic'),f(2,'aredn'),f(3,E)]};
const M={id:1,content:E,from_id:E,network:E,target:E,target_name:E,snr:E,timestamp:E};
await see('inbox','#received-items',()=>{state.receivedMessages=[M];renderReceivedMessages()});
await see('queue','#queue-items',()=>{state.messageQueue=[M];renderOutboundQueue()});
await see('nogps','#no-gps-list',()=>{state.nodesWithoutPosition=[{id:E,name:E,last_seen:E,is_online:false}];updateNoGpsList()});
await see('popup',box,()=>{box.innerHTML=G.features.map(x=>createPopupContent(x.properties,x.geometry.coordinates)).join('')});
const ids=[];const real=window.toggleNodeTrail;window.toggleNodeTrail=i=>ids.push(i);
await see('trail',box,()=>box.querySelectorAll('.btn-trail').forEach(b=>b.click()));
out.trail.same=JSON.stringify(ids)===JSON.stringify(G.features.map(x=>x.properties.id));
await see('resilience','#resilience-details',()=>{state.currentGeoJSON=G;showResilienceAnalysis()});
await see('simulator','#sim-links-list',async()=>{document.getElementById('sim-radius').value=50;
  loadNodes(G);window.__n=0;simState.active=true;onSimulatorClick({latlng:{lat:20,lng:-155.8}});await wait(1200)});
if(typeof updateFederationPanel==='function')await see('peers','#federation-list',()=>updateFederationPanel(
  {enabled:true,peer_status:[{hostname:E,last_error:E,ok:false,last_count:E}]}));
if(typeof renderClawCards==='function')await see('claws','#claw-list',()=>renderClawCards(
  {claw:{installed:true,ok:false,host:E,device:E,reason:E}}));"""


def _drive(page, body, tmp_path):
    from tests.test_peer_radio_heard import _dump_dom
    browser = shutil.which("chromium") or shutil.which("chromium-browser")
    if not browser:
        pytest.skip("no headless chromium on this box: the page was NOT executed")
    text = page.read_text(encoding="utf-8")
    cut = text.rindex("</body>")
    text = text[:cut].replace("<head>", "<head>" + _HEAD, 1) + _TAIL.replace("%s", body)

    class Page(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(page.parent), **k)

        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path != "/":
                return super().do_GET()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(text.encode())

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dom, err = _dump_dom(browser, f"http://127.0.0.1:{srv.server_address[1]}/", tmp_path,
                             extra=(
            "--virtual-time-budget=9000",      # and no outside host: a slow one hung this
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"))
    finally:
        srv.shutdown()
        srv.server_close()
    said = re.search(r'<pre id="SAID">(.*?)</pre>', dom, re.S)
    assert said, f"the page never finished: {err[-400:]}"
    return json.loads(html.unescape(said.group(1)))


@pytest.mark.parametrize("page,body,panels", [
    ("node_map.html", _MAP, {"claws", "inbox", "nogps", "peers", "popup", "queue", "resilience", "simulator", "trail"}),
], ids=["map"])
def test_hostile_text_is_shown_as_text_in_every_panel(page, body, panels, tmp_path):
    said = _drive(PAGE.parent / page, body, tmp_path)
    assert set(said) == panels
    for name, r in said.items():
        assert r["shown"] and not r["err"], (name, r)      # the text did reach the panel
        assert r["made"] == 0 and r["ran"] == 0, (name, r)
    assert said.get("trail", {"same": True})["same"]
