#!/usr/bin/env python3
"""The fleet monitor with an invented fleet, for the README pictures.

    python3 scripts/readme_monitor_sample.py            # then open http://127.0.0.1:5099/monitor.html

Serves the real ``web/monitor.html`` on this computer only, with made-up answers for
every feed it reads. Nothing here comes from a real box: no name, no place, no sky.
Redraw the pictures in ``docs/img/readme/monitor_*.png`` when the page changes:

    chromium --headless=new --hide-scrollbars --virtual-time-budget=9000 --window-size=1280,1060 \\
      --screenshot=out.png 'http://127.0.0.1:5099/monitor.html?view=sky'
"""
import base64
import http.server
import json
import math
import random
import sys
import time
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / "web" / "monitor.html"
BOXES = [("Harbor", "full-gateway"), ("Summit", "full-gateway"), ("Ridge", "collector"), ("Reef", "collector"),
         ("Cove", "collector"), ("Pier", "field-node"), ("Lab", "primary")]
CHECKS = ["watchdog", "mini", "services", "radio", "schedules", "rns_paths", "rns_ingress", "ci", "claw"]
WINDOWS = {903.625: [(903.625, .25, .12)], 906.3: [(905.75, .5, .25), (906.875, .25, .6)], 910.525: [(910.525, .0625, .2)]}


def well(reason=None):
    return {"state": "healthy", "reason": reason, "age_s": 4.0, "absent": False}


def absent():
    return {"state": "dark", "reason": "not on this box", "age_s": None, "absent": True}


def truth(now):
    boxes = []
    for name, role in BOXES:
        sub = {c: well() for c in CHECKS}
        for c, who in (("rns_ingress", ("Harbor", "Summit")), ("ci", ("Lab",)), ("claw", ("Cove",))):
            if name not in who:
                sub[c] = absent()
        box = {"alias": name, "box_state": "healthy", "subsystems": sub, "escalations": [], "source_errors": [],
               "reachable": dict(well(), app={"name": "meshforge", "version": "sample", "role": role, "host": name})}
        if name == "Ridge":
            box["box_state"] = "failed"
            sub["radio"] = {"state": "failed", "reason": "no packet for 14 min, its USB port is empty", "absent": False}
            box["escalations"] = [{"rule_id": "radio_silent", "detail": "The radio stopped answering 14 minutes ago. Look at its USB cable first."}]
        if name == "Reef":
            box.update(box_state="dark", subsystems={}, reachable={"state": "dark", "reason": "no answer", "age_s": None})
        if name == "Cove":
            sub["claw"].update(claw_present=True, claws=[
                {"device": f"claw-{n}", "state": "healthy", "age_s": 120.0, "absent": False, "battery": {"volts": v}}
                for n, v in (("one", 4.12), ("two", 4.05), ("three", 3.98))])
        if name in ("Cove", "Lab"):
            box["sdr"] = {"state": "healthy", "line": "sample"}
        boxes.append(box)
    return {"schema": "fleet_truth/v1", "generated_at": now, "noc_host": "Lab", "fleet_state": "failed", "boxes": boxes,
            "fanout": {"hosts_declared": 7, "hosts_answered": 6, "stale": False, "membership": "fleet"}}


def spectrum(now):
    rnd, rows = random.Random(7), []
    for i in range(288):
        ts, w = now - 40 - 300 * i, {}
        hour = ((ts - now) / 3600) % 24
        for centre, channels in WINDOWS.items():
            lv = bytearray(rnd.choice((8, 9, 9, 10)) for _ in range(96))
            for f, bw, share in channels:
                if rnd.random() < share * (.55 + .45 * math.sin(hour / 24 * 2 * math.pi)):
                    top = rnd.randint(24, 74)
                    for b in range(96):
                        if abs(centre - 1.2 + (b + .5) * .025 - f) <= bw / 2:
                            lv[b] = top + rnd.randint(-3, 3)
            w[f"{centre:.3f}"] = base64.b64encode(bytes(lv)).decode()
        if not 130 <= i <= 141:                         # an hour in which nobody listened
            rows.append([ts, w])
    return {"generated_at": now, "unknown": ["Reef"], "error": None,
            "boxes": [{"box": "Cove", "state": "ok", "half_mhz": 1.2, "bins": 96, "rows": rows}]}


def dish():
    n, cells = 123, []
    for i in range(n * n):
        x, y = i % n - 61, i // n - 61
        r, az = math.hypot(x, y), math.degrees(math.atan2(x, -y)) % 360
        seen = r < 54 and y < 26 - abs(x) * .25
        tree = 38 < r < 50 and (62 < az < 84 or 300 < az < 311)
        cells.append(-1 if not seen else 0 if tree and (x + y) % 3 else 50 if tree else 100)
    return {"state": "ok", "reference_frame": 1, "num_rows": n, "num_cols": n, "max_theta_deg": 80.0, "cells_scale": 100,
            "cells": cells, "status": {"state": "ok", "pop_ping_latency_ms": 42.0, "pop_ping_drop_rate": 0.0,
                                       "downlink_throughput_bps": 8.4e6, "uplink_throughput_bps": 1.1e6, "eth_speed_mbps": 1000,
                                       "fraction_obstructed": .012, "currently_obstructed": False, "uptime_s": 1.9e6,
                                       "software_version": "sample", "active_alerts": []}}


def wan(now):
    rungs = [("lan", "router", .4), ("edge", "provider", .9), ("near", "name server", 44.0), ("far", "web server", 61.0)]
    return {"generated_at": now - 90, "status": "ok", "cause": "clean", "concern_pct": 5.0, "freshness": {"age_s": 90.0, "stale": False},
            "rungs": [{"rung": r, "label": n, "loss_pct": 0.0, "avg_ms": ms} for r, n, ms in rungs],
            "history": [{"t": now - 90 - 600 * i, "r": {f"{r}:{n}": 20.0 if i == 50 and r == "far" else 0.0 for r, n, _ in rungs}}
                        for i in range(143)]}


def slo():
    names = ["backup", "round trip test", "map upload", "time check", "disk check", "security updates", "log clean up", "weather"]
    return {"schedules": {"verdicts": {"available": True, "jobs": [
        {"name": n, "status": "CONCERN" if n == "disk check" else "OK", "stale": n == "weather", "age_s": 1800.0 * (i + 1),
         "message": "82% full" if n == "disk check" else ""} for i, n in enumerate(names)]}}}


def fires(peer, now):
    k = [b[0] for b in BOXES].index(peer) if peer in [b[0] for b in BOXES] else -1
    if k < 0 or peer == "Lab":
        return {"fires": []}
    rnd = random.Random(k)
    out = []
    for i in range(143):
        lost = (peer == "Ridge" and i < 2) or (peer == "Reef" and i < 4)
        ms = int(40 * (k + 1) * rnd.choice((1, 1, 1, 2, 3, 9)) * (4 if 60 <= i <= 63 else 1))
        out.append({"fire_at_unix": now - 20 - 600 * i, "result": "fail" if lost else "ok", "rtt_ms": None if lost else ms})
    return {"fires": out}


def answer(path, query, now):
    feeds = {"/api/fleet/truth": lambda: truth(now), "/fleet/spectrum": lambda: spectrum(now), "/fleet/uplink": dish,
             "/fleet/wan": lambda: wan(now), "/fleet/slo": slo,
             "/fleet/tracer-fires": lambda: fires(query.split("peer=")[-1], now),
             "/fleet/delivery": lambda: {"headline": "112 of 112 messages from the mesh arrived in the last 24 hours.", "legs": []}}
    return feeds[path]() if path in feeds else None


class Sample(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if path == "/monitor.html":
            body, kind = PAGE.read_bytes(), "text/html"
            view = query.partition("view=")[2]
            if view.isalpha():                          # open on one of the views, for a picture
                body += f"<script>setTimeout(()=>document.querySelector('[data-v={view}]').click(),2500)</script>".encode()
        else:
            doc = answer(path, query, time.time())
            if doc is None:
                self.send_error(404)
                return
            body, kind = json.dumps(doc).encode(), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5099
    print(f"http://127.0.0.1:{port}/monitor.html (made-up fleet, this computer only)")
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Sample).serve_forever()
