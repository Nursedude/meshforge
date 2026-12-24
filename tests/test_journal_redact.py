"""utils/journal_redact.py — message text never reaches the center's journal copy.

The shapes are MEASURED (moc, 2026-12-23: every journal line of 3 days that
repeated a text the radio had received) plus our own source, scanned here: a
new log call that prints message content fails until the redactor knows it.
"""

import ast
import json
import re
import struct
import time
from pathlib import Path

import pytest

from utils import journal_redact as jr

REPO = Path(__file__).resolve().parent.parent
S = "SECRETWORD meet at nine"
MT = "INFO  | 02:43:29 310406 [Router] "
MT_TASK = "INFO  | 02:43:29 310406 "
PY = "2026-12-23 08:00:01,123 | gateway.x | INFO | "


def entry(msg, unit="meshtasticd.service", stream="s1", extra=b"", binary=False):
    m = msg if isinstance(msg, bytes) else msg.encode()
    head = (b"__CURSOR=s=1\n__REALTIME_TIMESTAMP=5\n_SYSTEMD_UNIT=" + unit.encode()
            + b"\n_STREAM_ID=" + stream.encode() + b"\n" + extra)
    body = (b"MESSAGE\n" + struct.pack("<Q", len(m)) + m + b"\n" if binary
            else b"MESSAGE=" + m + b"\n")
    return head + body + b"\n"


def message(raw):
    vals = [v for n, v, _ in jr.split_fields(raw) if n == b"MESSAGE"]
    assert len(vals) == 1
    return vals[0].decode("utf-8", "surrogateescape")


def red(msg, r=None, **kw):
    return message((r or jr.Redactor()).entry(entry(msg, **kw)))


def text_json(**kw):
    d = {"channel": 2, "from": 1656868389, "hops_away": 0, "id": 77, "payload": {"text": S},
         "sender": "!6201ce25", "timestamp": 1797355470, "to": 4294967295, "type": "text"}
    d.update(kw)
    return json.dumps(d, separators=(",", ":"))


# ── the three meshtasticd shapes ──────────────────────────────────────────

@pytest.mark.parametrize("pfx", [MT, MT_TASK])
def test_received_text_keeps_ids_and_size(pfx):
    out = red(pfx + f"Received text msg from=0x6201ce25, id=0x4d, msg={S}")
    assert out == pfx + ("Received text msg from=0x6201ce25, id=0x4d, msg="
                         f"[text removed, {len(S)} bytes]")


@pytest.mark.parametrize("lead", ["serialized json message: ",
                                  "JSON publish message to msh/2/json/PKI/!6201ce25, 190 bytes: "])
def test_json_text_keeps_ids_only(lead):
    out = red(MT + lead + text_json())
    assert "SECRETWORD" not in out and out.startswith(MT + lead)
    kept = json.loads(out[len(MT + lead):].split(" [text removed")[0])
    assert kept == {"channel": 2, "from": 1656868389, "hops_away": 0, "id": 77,
                    "sender": "!6201ce25", "timestamp": 1797355470, "to": 4294967295,
                    "type": "text"}


def test_json_metadata_fields_cannot_carry_text():
    out = red(MT + "serialized json message: " + text_json(sender=S, id=S, channel=[S], odd=S))
    assert "SECRETWORD" not in out


@pytest.mark.parametrize("cut", [text_json()[:-20], "{" + S, "[" * 100000 + S, f'"{S}"'])
def test_json_that_does_not_parse_is_blanked_whole(cut):
    assert "SECRETWORD" not in red(MT + "serialized json message: " + cut)


def test_an_unknown_json_type_is_blanked():
    assert "SECRETWORD" not in red(MT + "serialized json message: " + text_json(type="new"))


@pytest.mark.parametrize("typ", ["position", "telemetry", "nodeinfo"])
def test_json_without_text_is_untouched(typ):
    raw = entry(MT + "serialized json message: "
                + json.dumps({"type": typ, "id": 1, "payload": {"battery_level": 90}}))
    assert jr.Redactor().entry(raw) is raw


def test_a_non_text_type_that_carries_a_text_key_is_blanked():
    line = json.dumps({"type": "telemetry", "payload": {"a": [{"text": S}]}})
    assert "SECRETWORD" not in red(MT + "serialized json message: " + line)


def test_a_topic_with_a_space_still_blanks():
    lead = "JSON publish message to msh/US/2/json/My Channel/!6201ce25, 190 bytes: "
    out = red(MT + lead + text_json())
    assert "SECRETWORD" not in out and '"id":77' in out
    assert "SECRETWORD" not in red(MT + "JSON publish message to odd " + text_json())


@pytest.mark.parametrize("line", [f"Send message id=7, dest=1f, msg={S}",
                                  f"[DeviceUI] received text message '{S}'"])
def test_meshtasticd_lines_known_only_from_its_binary(line):
    assert "SECRETWORD" not in red(MT + line)


@pytest.mark.parametrize("line", [
    "RX: " * 4000 + " -> " * 4000 + "x" * 16000, "RX: " + " -> " * 12000,
    "Message bridged:" + " -> " * 12000, "Message bridged: " * 2800,
    "Sent text " * 4800, "Bridge a→" * 4800, "Received " * 5300,
    "JSON publish message to " * 2000, "Cross-preset hand-off" * 2200,
    "MeshCore channel rx " * 2400, "x" * 48000])
def test_a_crafted_line_cannot_hold_the_relay(line):
    """Review 12-23: 6 KB took 11 s, cubic. 48 KB = journald's line cap."""
    t0 = time.process_time()
    jr.Redactor().entry(entry(PY + line))
    assert time.process_time() - t0 < 2.0


# ── the other lines of a text: journald stores each one as its own entry ──

def test_the_further_lines_of_a_text_are_blanked_until_the_next_log_line():
    r = jr.Redactor()
    red(MT + "Received text msg from=0x1, id=0x2, msg=first", r)
    assert "SECRETWORD" not in red(S, r)
    assert "SECRETWORD" not in red("  " + S, r)
    keep = MT + "Lora RX (id=0x01)"
    assert red(keep, r) == keep
    assert red("banner line", r) == "banner line"


@pytest.mark.parametrize("start", [
    PY, "2026-12-23 08:00:01 [gateway.x] INFO: ",                    # both daemons
    "2026-12-23 08:00:01 | gateway.x                      | INFO     | ",
    "2026-12-23 08:00:01,123 | gateway.x:12 | DEBUG | ", "2026-12-23 08:00:01 - a.b - INFO - ",
    MT, "WARN  | ??:??:?? 12 "])
def test_every_log_format_of_ours_ends_a_text(start):
    r = jr.Redactor()
    red(MT + "Received text msg from=0x1, id=0x2, msg=hi", r)
    assert red(start + "up", r) == start + "up"
    assert red("plain", r) == "plain"


@pytest.mark.parametrize("like", ["2026-12-24 09:00:00 [x] y", "2026-12-24 09:00:00 lunch", "INFO | x", "[2026-12-24 09:00:00] y"])
def test_a_line_that_only_resembles_a_log_line_does_not_end_the_text(like):
    r = jr.Redactor()
    red(MT + "Received text msg from=0x1, id=0x2, msg=hi", r)
    assert like not in red(like, r)
    assert "SECRETWORD" not in red(S, r)


def test_another_stream_does_not_end_or_start_a_continuation():
    r = jr.Redactor()
    red(MT + "Received text msg from=0x1, id=0x2, msg=first", r, stream="a")
    red(MT + "Lora RX", r, stream="b")
    assert red("plain", r, stream="b") == "plain"
    assert "SECRETWORD" not in red(S, r, stream="a")


def test_a_pull_that_starts_inside_a_text_blanks_the_loose_line():
    assert "SECRETWORD" not in red(S, jr.Redactor())
    assert "SECRETWORD" not in red(S, jr.Redactor(), unit="meshforge-gateway.service")


def test_a_start_up_crash_after_we_joined_keeps_its_traceback():
    r = jr.Redactor()
    u = "meshforge-gateway.service"
    red(PY + "Bridge up", r, unit=u, stream="a")
    line = "Traceback (most recent call last):"
    assert red(line, r, unit=u, stream="b") == line


@pytest.mark.parametrize("unit", ["init.scope", "meshforge-map.service", "meshforge-sdr.service",
                                  "meshforge-mini-dudeai.service", "meshanchor-map.service"])
def test_a_unit_that_prints_no_messages_keeps_its_loose_lines(unit):
    r = jr.Redactor()
    assert red("plain line", r, unit=unit) == "plain line"
    assert not r._open                                    # and takes no memory


def test_a_text_line_from_any_unit_still_blanks_its_further_lines():
    r = jr.Redactor()
    red(f"RX: !a -> ^all [ch=0, hops=1, SNR=5]: {S}", r, unit="meshforge-map.service")
    assert "SECRETWORD" not in red(S, r, unit="meshforge-map.service")


def test_stream_memory_is_bounded_and_forgetting_closes():
    r = jr.Redactor()
    red(MT + "Received text msg from=0x1, id=0x2, msg=first", r, stream="victim")
    for i in range(jr.STREAMS_KEPT + 5):
        red(MT + "Lora RX", r, stream=f"n{i}")
    assert len(r._open) <= jr.STREAMS_KEPT
    assert "SECRETWORD" not in red(S, r, stream="victim")


# ── bytes ────────────────────────────────────────────────────────────────

def test_an_entry_with_no_text_is_the_same_object():
    raw = entry(MT + "Lora RX (id=0x01)", extra=b"BLOB\n" + struct.pack("<Q", 3) + b"\n\n=\n")
    assert jr.Redactor().entry(raw) is raw


def test_a_binary_message_stays_export_format_and_loses_its_text():
    extra = b"BLOB\n" + struct.pack("<Q", 3) + b"\n\n=\n"
    raw = entry(MT.encode() + b"Received text msg from=0x1, id=0x2, msg=\x07\xff\n" + S.encode(),
                extra=extra, binary=True)
    out = jr.Redactor().entry(raw)
    assert b"SECRETWORD" not in out and extra in out and out.endswith(b"\n\n")
    assert [n for n, _, _ in jr.split_fields(out)] == [n for n, _, _ in jr.split_fields(raw)]


def test_every_other_field_is_kept_and_the_raw_twin_is_dropped():
    raw = entry(MT + f"Received text msg from=0x1, id=0x2, msg={S}",
                extra=b"SYSLOG_RAW=" + S.encode() + b"\nPRIORITY=6\n")
    r = jr.Redactor()
    out = r.entry(raw)
    assert b"SECRETWORD" not in out and b"PRIORITY=6\n" in out and b"__CURSOR=s=1\n" in out
    assert r.blanked == 1


def test_two_message_fields_are_both_blanked():
    line = f"MESSAGE={MT}Received text msg from=0x1, id=0x2, msg={S}\n".encode()
    raw = entry("x", extra=line)
    assert b"SECRETWORD" not in jr.Redactor().entry(raw)


def test_a_text_sent_from_a_command_line_is_blanked():
    cmd = f"wh : TTY=pts/0 ; COMMAND=/usr/bin/meshtastic --host localhost --sendtext {S}"
    raw = entry(cmd, unit="session-1.scope", extra=f"_CMDLINE=meshtastic --sendtext={S}\n".encode())
    out = jr.Redactor().entry(raw)
    assert b"SECRETWORD" not in out and b"--host localhost" in out


# ── the gateways' own lines ──────────────────────────────────────────────

GATEWAY = [  # MeshForge + MeshAnchor (its repo is not on a CI runner: literal here)
    f"Bridge Mesh→RNS: Lehua (!7c) via moc → 2/4 dest(s) — {S}",
    f"Bridge Mesh→RNS: a:b — {S}",
    f"Bridge RNS→Mesh suppressed (dual-path dedup [x] — already on RF via mesh_bridge): {S}...",
    f"Bridge RNS→Mesh (queued to ch 2/3): {S}...",
    f"Bridge MC→RNS [ch1]: 2/2 dest(s) — {S}...",
    f"Bridge meshcore→MC ch1: {S}...",
    f"Bridged LONG_FAST -> secondary (downlink as !0000abcd): {S}...",
    f"Message bridged: meshtastic -> abcd: {S}",
    f"Cross-preset hand-off noted: left to the RNS path, watching the secondary radio: {S}",
    f"Cross-preset hand-off confirmed: heard on the secondary radio after 3.1s: {S}",
    f"Cross-preset hand-offs: 3 in a row not heard by this box's secondary radio within 60s (x): {S}",
    f"MeshCore channel rx idx=1 name=Public hops=2 text='{S}'",
    f"[SIM] MeshCore channel TX: {S}",
    f"Failed to bridge Mesh→RNS: {S}...",
    f"mesh_bridge drop leg=primary reason=dup: {S}",
    f"Mesh→RNS queue full and persistent spill unavailable — message dropped: '{S}'",
    f"Meshtastic broadcast command IGNORED — unverified sender !7c: claimed command '{S}'",
    f"LXMF broadcast command IGNORED — x: y claimed command '{S}'",
    f"Mesh→RNS echo suppressed — already bridge-tagged (from !6201ce25): '{S}'",
    f"RNS→Mesh echo suppressed — already bridge-tagged (from abcd1234): '{S}'",
    f"Cross-preset copy dropped from primary: content_id already claimed (M->R leg); "
    f"left to the RNS path, delivery unconfirmed: {S}",
    f"→MeshCore: bridge-tagged Meshtastic line not fanned out (already bridged): '{S}'",
    f"Bridge RNS→MC: dropping MeshCore-origin content (split-horizon echo guard): '{S}'",
    f"Bridge RNS→MC DM @Lehua: {S}...",
    f"Bridge RNS→MC: {S}",
    f"Bridge RNS→MC: refusing a PRIVATE message (DM) — {S}",
    f"Bridge Mesh→RNS: {'long name ' * 60} — {S}",
    f"Queue dispatch suppressed (dual-path dedup — already on RF): {S}...",
    f"Sending to Meshtastic: dest=^all, ch=0, msg={S}",
    f"Already-bridged content dropped from !7c: {S}...",
    f"meshtastic_reemit: dropping synth-ACK shaped content from x: {S}",
    f"MQTT RX: !7c -> ^all [ch=0, SNR=5.2]: {S}...",
]


@pytest.mark.parametrize("line", GATEWAY)
@pytest.mark.parametrize("pfx", [PY, "2026-12-23 08:00:01,123 [gateway.x] INFO: "])
def test_gateway_lines_lose_the_text_and_keep_the_head(pfx, line):
    out = red(pfx + line, unit="meshforge-gateway.service")
    assert "SECRETWORD" not in out and out.startswith(pfx + line[:10])
    assert "[text removed, " in out


def test_the_handoff_timing_survives():
    out = red(PY + GATEWAY[9], unit="meshforge-gateway.service")
    assert "after 3.1s: [text removed" in out


@pytest.mark.parametrize("line", [
    "Message received: from meshtastic, 12 characters", "Bridge up", "Bridge started: 2 legs",
    "Bridge RNS→MC: refusing a PRIVATE message (DM) — it would go out on MeshCore channel; not sent",
    "Bridge RNS→MC DM @Lehua REFUSED: unverified sender abcd1234 (never announced, or a bad "
    "signature) — not sent",
    "Bridge Mesh→RNS (session): Lehua (!7c) -> abcd1234 (23 chars)",
    "MQTT Bridge connected: localhost", "Alloc an err=0,to=0x1,idFrom=0x2,id=0x3"])
def test_lines_with_no_text_are_kept(line):
    assert red(PY + line, unit="meshforge-gateway.service") == PY + line


# ── the gate: our own source ─────────────────────────────────────────────

_NAMED_LIKE_TEXT = re.compile(r"(?:^|_)(?:content|text|body|norm|shown|message|msg|payload|"
                              r"snippet|preview|line|raw|data|decoded)$")
#: (file, part of the call's source): named like a message, is not one — why
NOT_MESSAGE_TEXT = {
    ("gateway/message_routing.py", "logger.info(text + "): "the refusal's own prose",
    ("gateway/message_routing.py", "logger.debug(text)"): "the refusal's own prose",
    ("gateway/identity_binding.py", "link refused: "): "a normalized address",
    ("gateway/bounded_rpc.py", "ignoring malformed"): "an environment value",
    ("gateway/bridge_cli.py", "logger.error(msg)"): "a start-up error",
    ("gateway/bridge_cli.py", "logger.warning(warn_msg)"): "a start-up warning",
    ("gateway/gateway_cli.py", "logger.error(msg)"): "a start-up error",
    ("gateway/gateway_cli.py", "print(msg)"): "a start-up error",
    ("gateway/bridge_cli.py", "CONFIG ERROR"): "a start-up error",
    ("gateway/bridge_cli.py", "MIGRATION: "): "a start-up notice",
    ("gateway/bridge_cli.py", "print(line)"): "a counter line",
    ("gateway/bridge_cli.py", "print(f'    {line}')"): "a counter line",
    ("gateway/meshcore_handler.py", "MeshCore ACK received"): "an ACK code",
    ("gateway/radio_failover.py", "WATCHDOG: "): "systemctl's answer",
}


def _is_text(n):
    """Does this expression touch a variable named like a message? A length
    or a hash of one is not text; ``x.message`` of a service status is prose."""
    if isinstance(n, ast.Call):
        f = ast.unparse(n.func).split(".")[-1]
        if f in ("len", "type", "bool") or "hash" in f:
            return False
        name = n.args[0] if f == "get" and n.args else (
            n.args[1] if f == "getattr" and len(n.args) > 1 else None)
        if isinstance(name, ast.Constant):
            return bool(_NAMED_LIKE_TEXT.search(str(name.value)))
        return any(_is_text(a) for a in n.args) or (      # content.strip(), "…".format(x)
            isinstance(n.func, ast.Attribute) and _is_text(n.func.value))
    if isinstance(n, ast.Name):
        return bool(_NAMED_LIKE_TEXT.search(n.id))
    if isinstance(n, ast.Attribute):
        return (bool(_NAMED_LIKE_TEXT.search(n.attr))
                and not ast.unparse(n).endswith("status.message"))
    if isinstance(n, ast.Subscript):
        if isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
            return bool(_NAMED_LIKE_TEXT.search(n.slice.value))
        return _is_text(n.value)
    return any(_is_text(c) for c in ast.iter_child_nodes(n))


def _log_calls(tree):
    """(call, its line's arguments) for every logger / print / _log call."""
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and n.args):
            continue
        f = ast.unparse(n.func)
        if f == "print" or re.search(r"(?:^|\.)_log$", f):
            yield n, n.args
        elif f.endswith(("stderr.write", "stdout.write")):
            yield n, n.args
        elif re.search(r"log", f, re.I):
            if re.search(r"\.(?:debug|info|warn|warning|error|exception|critical)$", f):
                yield n, n.args
            elif f.endswith(".log"):
                yield n, n.args[1:]


#: arguments whose printed form is part of the shape
_ARG_AS = {"where": "leg=primary"}


def _render(node, rest=()):
    """The line(s) this argument can print, message text = S."""
    if isinstance(node, ast.IfExp):
        return _render(node.body, rest) + _render(node.orelse, rest)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [a + b for a in _render(node.left, rest) for b in _render(node.right, rest)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        r = node.right
        return _render(node.left, r.elts if isinstance(r, ast.Tuple) else [r])
    if isinstance(node, ast.Constant):
        it = iter(rest)
        named = bool(rest) and isinstance(rest[0], ast.Dict)     # "%(t)s", {"t": …}

        def fill(m):
            if m.group() == "%%":
                return "%"
            return _render(rest[0] if named and m.group(1) else next(it, ast.Constant(7)))[0]
        return [re.sub(r"%%|%(\(\w+\))?[-+ #0]*\d*(?:\.\d+)?[a-zA-Z]", fill, str(node.value))]
    if isinstance(node, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else
                        (S if _is_text(v.value) else _ARG_AS.get(ast.unparse(v.value), "7"))
                        for v in node.values)]
    return [S if _is_text(node) else _ARG_AS.get(ast.unparse(node), "7")]


def leaking_calls(src, rel):
    """(calls that print message text, those the redactor would let through)."""
    seen, leaks = 0, []
    for call, args in _log_calls(ast.parse(src)):
        if not any(_is_text(a) for a in args):
            continue
        code = ast.unparse(call)
        if any(rel == f and part in code for f, part in NOT_MESSAGE_TEXT):
            continue
        seen += 1
        outs = _render(args[0], args[1:])
        if ast.unparse(call.func) == "print":       # print joins every argument
            outs = [" ".join([o] + [_render(a)[0] for a in args[1:]]) for o in outs]
        for out in outs:
            r = jr.Redactor()
            red(PY + "up", r, unit="meshforge-gateway.service")
            lines = (PY + out).split("\n")          # journald: one entry per line
            if any("SECRETWORD" in red(x, r, unit="meshforge-gateway.service") for x in lines):
                leaks.append(f"{rel}:{call.lineno}: {out}")
    return seen, leaks


def test_every_gateway_log_line_that_prints_message_text_is_known():
    seen, leaks = 0, []
    src = REPO / "src"
    for p in [*sorted((src / "gateway").rglob("*.py")), src / "utils" / "message_listener.py"]:
        n, bad = leaking_calls(p.read_text(encoding="utf-8"), str(p.relative_to(src)))
        seen, leaks = seen + n, leaks + bad
    assert seen >= 40, "the scan found almost nothing — it is broken, not clean"
    assert not leaks, ("log lines that would carry message text to the center — print a "
                       "length instead, or teach utils/journal_redact.py the shape:\n"
                       + "\n".join(leaks))


@pytest.mark.parametrize("call", [
    "logger.info(f'New: {text[:50]}')", "logger.info(f'New: {str(msg.content)[:48]}')",
    "logger.info('New: %r', text[:50] if text else '')", "logger.info('New: %s' % text)",
    "logger.info('New: %s', content.strip()[:24])", "logger.info('New: {}'.format(text))",
    "logger.info('New: ' + text)", "logger.info(f'New: {repr(text)}')",
    "logger.info(f\"New: {text or '(empty)'}\")", "logger.info(f\"New: {getattr(m, 'content', '')}\")",
    "logger.info(f'New: {payload}')", "logger.info(f'New: {message}')",
    "logger.info(f\"New: {decoded['text']}\")", "logger.info(f\"New: {d.get('text')}\")",
    "print(f'New: {text}')", "logger.log(20, 'New: %s', text)", "self._log(f'New: {text}')",
    "print('New:', text)", "print('New', msg.content[:50], file=sys.stderr)",
    "logger.info('id=%x New %s', n, text)", "logger.info('n=%5d New %s', n, text)",
    "logger.info('%-8s 100%% New %s', who, text)", "logger.info('New %(t)s', {'t': text})",
    "logger.warn('New: %s', text)", "sys.stderr.write(text)",
    "logger.info('New:\\n%s', text)", "logger.debug('a' if x else f'New: {text}')"])
def test_the_gate_catches_a_planted_leak(call):
    seen, leaks = leaking_calls(call, "gateway/planted.py")
    assert seen == 1 and leaks


@pytest.mark.parametrize("call", ["logger.info(f'New: {len(text)} characters')",
                                  "logger.info('New: %s', content_hash(text))",
                                  "logger.info('down: %s', rnsd_status.message)"])
def test_the_gate_lets_a_length_or_hash_through(call):
    assert leaking_calls(call, "gateway/planted.py") == (0, [])
