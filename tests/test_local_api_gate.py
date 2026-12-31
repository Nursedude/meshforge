"""The config API on :8081 answers this account only, and never a web page.

Every account on the box could read gateway.json through it and empty it, and
so could a web page (SEC-3, found 2026-12-30).
"""
import http.client
import json
import os
import socket

import pytest

from utils import local_api_gate as gate
from utils.config_api import ConfigAPIServer


class _Api:
    def __init__(self):
        self.calls = []

    def get(self, path=""):
        self.calls.append(("get", path))
        return {"password": "planted"}

    def __getattr__(self, name):
        def call(*a, **k):
            self.calls.append((name,) + a)
            return type("R", (), {"success": True, "to_dict": lambda s: {"success": True}})()
        return call


@pytest.fixture(scope="module")
def server():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    api = _Api()
    srv = ConfigAPIServer(api, host="127.0.0.1", port=port)
    assert srv.start()
    yield port, api
    srv.stop()


@pytest.fixture
def box(server):
    server[1].calls.clear()
    return server


VERBS = [("GET", "/config"), ("PUT", "/config/a"), ("PATCH", "/config"),
         ("DELETE", "/config/a"), ("POST", "/config/_reset")]


def _ask(port, verb, path, **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    body = None if verb == "GET" else json.dumps({"value": 1})
    c.request(verb, path, body=body, headers={k.replace("_", "-"): v for k, v in headers.items()})
    r = c.getresponse()
    text = r.read().decode()
    c.close()
    return r.status, text


@pytest.mark.parametrize("verb,path", VERBS)
def test_the_same_account_is_let_in(box, verb, path):
    port, api = box
    assert _ask(port, verb, path)[0] == 200 and api.calls


@pytest.mark.parametrize("verb,path", VERBS)
@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:5000"},
    {"Sec_Fetch_Site": "cross-site"}, {"Sec_Fetch_Site": "same-site"},
    {"Sec_Fetch_Site": "same-origin"}, {"Host": "evil.example:8081"}, {"Host": ""}])
def test_a_web_page_is_refused_on_every_verb(box, verb, path, headers):
    port, api = box
    status, text = _ask(port, verb, path, **headers)
    assert status == 403 and "planted" not in text and api.calls == []


@pytest.mark.parametrize("verb,path", VERBS)
@pytest.mark.parametrize("uid", [os.geteuid() + 4321, None])
def test_another_or_an_unknown_account_is_refused(box, monkeypatch, verb, path, uid):
    port, api = box
    monkeypatch.setattr(gate, "peer_uid", lambda *a, **k: uid)
    status, text = _ask(port, verb, path)
    assert status == 403 and "planted" not in text and api.calls == []


def test_the_kernel_names_the_owner_plain_and_over_ipv6():
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::ffff:127.0.0.1")):
        with socket.create_server(("127.0.0.1", 0)) as srv, socket.socket(family) as cli:
            cli.connect((addr, srv.getsockname()[1]))
            conn, client = srv.accept()
            with conn:
                assert gate.peer_uid(client, conn.getsockname()) == os.geteuid()


@pytest.mark.parametrize("state,inode,want", [("01", "77", 1234), ("05", "77", None), ("06", "0", None),
                                              ("05", "0", None), ("01", "0", None)])
def test_a_closed_connection_does_not_pass_for_root(tmp_path, state, inode, want):
    near = sorted(gate._hex_addresses("127.0.0.1", 40000), key=len)[0]
    far = sorted(gate._hex_addresses("127.0.0.1", 8081), key=len)[0]
    uid = "1234" if want else "0"
    table = tmp_path / "tcp"
    table.write_text("head\n" f" 0: {near} {far} {state} 0:0 0:0 0 {uid} 0 {inode} 1\n")
    assert gate.peer_uid(("127.0.0.1", 40000), ("127.0.0.1", 8081), [str(table)]) == want
    assert gate.peer_uid(("127.0.0.1", 40001), ("127.0.0.1", 8081), [str(table)]) is None
    assert gate.peer_uid(("127.0.0.1", 40000), ("127.0.0.1", 8082), [str(table)]) is None
    assert gate.peer_uid(("127.0.0.1", 40000), ("127.0.0.1", 8081), ["/no/such"]) is None


@pytest.mark.parametrize("hosts,ok", [
    ([], True), (["127.0.0.1:8081"], True), (["localhost:8081"], True), (["[::1]:8081"], True),
    (["127.0.0.1", "evil.example"], False), (["evil.example", "127.0.0.1"], False),
    (["evil-localhost"], False), (["localhost.evil.example"], False),
    (["[::1]evil.example"], False), (["127.0.0.1:8081@evil.example"], False)])
def test_only_a_loopback_name_and_only_one(monkeypatch, hosts, ok):
    headers = http.client.HTTPMessage()
    for h in hosts:
        headers.add_header("Host", h)
    monkeypatch.setattr(gate, "peer_uid", lambda *a, **k: os.geteuid())
    assert (gate.refusal(("127.0.0.1", 1), ("127.0.0.1", 2), headers) is None) is ok


@pytest.mark.parametrize("euid,sudo,want", [(0, "1000", {0, 1000}), (0, "", {0}),
                                            (1000, "1001", {0, 1000}), (0, "-5", {0})])
def test_who_is_allowed(monkeypatch, euid, sudo, want):
    monkeypatch.setattr(gate.os, "geteuid", lambda: euid)
    monkeypatch.setenv("SUDO_UID", sudo)
    assert gate.allowed_uids() == want
