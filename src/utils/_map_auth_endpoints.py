"""Operator gate + login/logout for the map service (BIC-3, 2026-10-13).

DEFAULT-DENY: every POST/PUT needs a live operator session unless its path is
in ``SESSIONLESS_WRITES`` (only the login exchange itself), and the GETs with
side effects are listed in ``OPERATOR_GETS``. A new write route is therefore
gated the day it is written; nobody has to remember to add it (a denylist
defaults every new field to exposed — the 09-19 lesson).

The gate is a layer ON TOP of the Host, LAN and cross-site checks, never a
replacement: a request must pass all of them. Spec:
``.claude/plans/bic3_web_auth_2026_10_13.md``.
"""
from __future__ import annotations

import html
import json
from utils.strict_json import dumps_bytes
import threading
import time
from typing import Optional

from utils import web_auth, web_pair
from utils._map_trust_gate import browser_origin_allowed

_LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MeshForge operator login</title>
<style>body{font:16px system-ui,sans-serif;max-width:26rem;margin:3rem auto;padding:0 1rem;
color:#17202a;background:#f6f7f8}input,button{font:inherit;padding:.5rem .7rem}
input{width:100%;box-sizing:border-box;letter-spacing:.2em;text-transform:uppercase}
button{margin-top:.8rem}code{background:#fff;border:1px solid #ccc;padding:0 .3em}
@media (prefers-color-scheme:dark){body{color:#e4e8ec;background:#12171c}code{background:#1a2027}}
</style></head><body>
<h1>Operator login</h1>
<p id="a" role="status"></p>
<p>Viewing needs no login. To send or change settings from this browser, get a one-time
code on the box, then type it here. In the MeshForge TUI: <b>__TUI__</b>. Or at a shell on the box:</p>
<p><code>__PAIR__</code></p>
<form id="f"><label for="c">Pairing code</label>
<input id="c" autocomplete="one-time-code" autocapitalize="characters" autocorrect="off" spellcheck="false" maxlength="12" required autofocus>
<button type="submit">Log in</button></form>
<p id="m" role="status"></p>
<script>
// LOGIN-UX (3): say so when this browser is ALREADY logged in. Only a literal
// true claims it; a failed or odd answer shows nothing (never a false yes).
(async () => {
  try {
    const r = await fetch('/api/auth/status', {cache: 'no-store'});
    const j = await r.json();
    if (r.ok && j.operator === true) {
      const a = document.getElementById('a');
      a.textContent = 'This browser is already logged in as operator. ';
      const l = document.createElement('a');
      l.href = '/';
      l.textContent = 'Back to the map';
      a.appendChild(l);
    }
  } catch (err) { /* unknown: say nothing */ }
})();
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const m = document.getElementById('m');
  const b = e.target.querySelector('button');
  if (b.disabled) return;
  b.disabled = true;   // one try in flight at a time: a double tap spent the budget (11-16)
  m.textContent = 'Checking…';
  try {
    const r = await fetch('/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code: document.getElementById('c').value})});
    const j = await r.json();
    if (r.ok) { m.textContent = 'Logged in as operator.';
      const back = new URLSearchParams(location.search).get('next');
      let dest = '/';
      try { const u = new URL(back || '/', location.origin); if (u.origin === location.origin) dest = u.href; } catch (e) {}
      location.href = dest; }
    else { m.textContent = j.detail || j.error || ('Refused (' + r.status + ')'); }
  } catch (err) { m.textContent = 'Could not reach the box: ' + err; }
  finally { b.disabled = false; }
});
</script></body></html>
"""


def _budget_key(client: str, expires: Optional[float]) -> str:
    """ONE spelling of the budget key for the take, the refund and the
    racing-mint charge. Comparing keys as strings, not floats, keeps a
    hand-edited NaN equal to itself (review r2 LOW-B: nan != nan
    double-charged)."""
    return f"{client}|{expires!r}"


def _clock(ts: float) -> Optional[str]:
    """Box-local HH:MM, or None for a stamp the platform cannot render
    (review r1 LOW-4: a hand-edited 1e30/inf expiry dropped the connection)."""
    try:
        return time.strftime("%H:%M", time.localtime(ts))
    except (OverflowError, OSError, ValueError):
        return None


def _pause_body(wait: float, expires: Optional[float]) -> dict:
    """The 429 says why, says the code may be fine, and gives clock times.
    A right code is refused here too, by design: if a right code could
    bypass the pause, guessing would just continue."""
    retry = int(wait) + 1
    now = time.time()
    detail = (f"Paused after {web_auth.LOGIN_TRIES_PER_CLIENT} wrong tries from this "
              f"browser. Your code may be fine, but it can't be checked until "
              f"{_clock(now + retry) or f'{retry} s from now'}. Faster: make a new "
              f"code on the box (a new code gets fresh tries).")
    # only a stamp a real mint could have written; ONE judge with the TUI box
    until = web_pair.expiry_hhmm(expires, now)
    if until:
        detail += f" The current code is valid until {until}."
    return {"error": "too many wrong codes from this client", "detail": detail,
            "retry_after_s": retry}


class AuthEndpointsMixin:
    """Mixed into MapRequestHandler. Needs ``_serve_json``, ``_client_is_trusted``,
    ``_send_security_headers``, ``allowed_origins``, ``headers``, ``server``."""

    auth_store: Optional[web_auth.SessionStore] = None
    auth_refusals = web_auth.RefusalLog()
    #: F4: per-client budget of wrong pairing codes, ahead of the shared burn.
    login_tries = web_auth.TryBudget()
    #: review r2: serialises the login judging step (see _handle_login)
    login_lock = threading.Lock()

    SESSIONLESS_WRITES = frozenset({"/login", "/logout"})
    OPERATOR_GETS = frozenset({"/fleet/logs", "/api/v1/fromradio", "/json/blink"})

    # ── plumbing ────────────────────────────────────────────────────────

    @classmethod
    def _auth(cls) -> web_auth.SessionStore:
        if cls.auth_store is None:
            cls.auth_store = web_auth.SessionStore()
        return cls.auth_store

    def _client_addr(self) -> str:
        try:
            return str(self.client_address[0])
        except (IndexError, AttributeError, TypeError):
            return "unknown"

    def _origin_ok(self) -> bool:
        """A PRESENT Origin that the map trusts — CSRF defence: a browser on
        a hostile page cannot forge Origin. It is NOT cookie-theft defence: a
        cookie sniffed off plain HTTP replays from curl with two forged
        headers (Host + Origin naming any single-label host), accepted until
        BIC-13b puts TLS under the cookie (adversarial pass 2026-10-14, F2)."""
        origin = self.headers.get("Origin")
        if not origin:
            return False
        try:
            page_port = self.server.server_address[1]
        except (AttributeError, IndexError, TypeError):
            page_port = None
        return browser_origin_allowed(origin, self.allowed_origins,
                                      self.headers.get("Host"), page_port)

    def _refuse_operator(self, method: str, path: str, detail: str) -> None:
        self.auth_refusals.note(self._client_addr(), method, path, detail)
        self._serve_json({"error": "operator login required",
                          "how": (f"on the box, in the MeshForge TUI: {web_pair.PAIR_TUI_PATH} — or run "
                                  f"{web_auth.PAIR_COMMAND} — then open /login"),
                          "detail": detail}, status=401)

    # ── the gate ────────────────────────────────────────────────────────

    def _refuse_without_operator(self, method: str, path: str) -> bool:
        """Send 401 + return True unless this request carries a live operator
        session from a trusted LAN browser on this page. On success
        ``_operator_ok`` is set for THIS request so a consumer-side re-check
        (``_refuse_side_effect_get``) costs no second store read."""
        self._operator_ok = False
        self._renew_cookie_token = None   # one-shot; see end_headers
        if method == "GET" and path not in self.OPERATOR_GETS:
            return False
        if method != "GET" and path in self.SESSIONLESS_WRITES:
            return False
        if not self._client_is_trusted():
            self._refuse_operator(method, path, "this client is not on the box's trusted LAN")
            return True
        token = web_auth.cookie_token(self.headers.get("Cookie"))
        try:
            live = self._auth().validate(token)
        except web_auth.StoreUnavailable as e:
            self._refuse_operator(method, path, str(e))
            return True
        if not live:
            self._refuse_operator(method, path, "no live operator session in this browser")
            return True
        if method != "GET" and not self._origin_ok():
            self._refuse_operator(method, path,
                                  "a session cookie without this page's Origin is not this browser")
            return True
        self._operator_ok = True
        self._renew_cookie_token = token
        return False

    def end_headers(self):
        """Renew the session cookie on a request that PASSED the operator gate
        (11-14). The cookie's Max-Age used to be set once at /login while the
        server slid its idle window, so a phone was logged out 30 d after
        pairing however often it sent. Same token, fresh Max-Age — never a new
        session. One-shot: popped here so a kept-alive connection cannot carry
        it into the next response (and /logout, a sessionless write, never
        reaches the line that sets it)."""
        token = self.__dict__.pop("_renew_cookie_token", None)
        if token:
            self.send_header("Set-Cookie", web_auth.set_cookie_value(token))
        super().end_headers()

    def _refuse_side_effect_get(self, canonical: str) -> bool:
        """The gate at the CONSUMER (adversarial pass 2026-10-14, F1): a
        side-effect GET handler calls this with its canonical path, so every
        spelling that dispatches to it — the ``/mesh/`` alias, a percent-
        encoded slash, a dot or extra segment the exact-path list never saw —
        meets the same gate. ``OPERATOR_GETS`` stays as the outer layer; a
        request it already admitted is not re-validated."""
        if getattr(self, "_operator_ok", False):
            return False
        return self._refuse_without_operator("GET", canonical)

    # ── routes ──────────────────────────────────────────────────────────

    def _serve_login_page(self) -> None:
        """The pairing-code login page (BIC-3)."""
        body = (_LOGIN_PAGE.replace("__PAIR__", html.escape(web_auth.PAIR_COMMAND))
                .replace("__TUI__", html.escape(web_pair.PAIR_TUI_PATH)).encode("utf-8"))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _serve_auth_status(self) -> None:
        """Which mode is this browser in — so the page can show it."""
        try:
            operator = self._auth().validate(web_auth.cookie_token(self.headers.get("Cookie")))
            out = {"operator": operator, "store": "ok"}
        except web_auth.StoreUnavailable as e:
            out = {"operator": False, "store": "unavailable", "detail": str(e)}
        out["login"] = "/login"
        out["auth"] = self.auth_status_block()
        self._serve_json(out)

    def _pairing_expires(self) -> Optional[float]:
        """The pending code's ``expires`` stamp, which names the code without
        its secret, or None when no code is pending. Raises StoreUnavailable:
        the caller refuses with the store's own reason (review r1 LOW-2, where
        swallowing it here turned a corrupt store into 'wrong code')."""
        p = self._auth()._read().get("pairing")
        if not isinstance(p, dict):
            return None
        try:
            return float(p.get("expires"))
        except (TypeError, ValueError):
            return None

    def _judge_login(self, client: str, code: str):
        """The judging step, called under ``login_lock``. Returns (outcome,
        payload): ("store", reason) | ("pause", 429 body) | ("wrong", None) |
        ("ok", token). Sends nothing."""
        try:
            expires = self._pairing_expires()
        except web_auth.StoreUnavailable as e:
            # one read, one error, no try charged (review r1 LOW-2/LOW-3)
            return "store", str(e)
        # LOGIN-UX 11-16: the budget is per (client, CODE). The pause (600 s)
        # outlives a code (300 s), so a per-client key made a code minted on
        # the box during a pause dead on arrival. A console mint is the
        # operator's intent, so it gets fresh tries; guessing stays bounded
        # per code (3 per client here, 5 shared in the store's burn).
        key = _budget_key(client, expires)
        wait = self.login_tries.take(key)
        if wait > 0:
            return "pause", _pause_body(wait, expires)
        try:
            token = self._auth().redeem(code)
        except web_auth.StoreUnavailable as e:
            self.login_tries.refund(key)
            return "store", str(e)
        if not token:
            self._charge_a_racing_mint(client, expires)
            return "wrong", None
        self.login_tries.refund(key)   # a right code is not a wrong try
        return "ok", token

    def _charge_a_racing_mint(self, client: str, keyed: Optional[float]) -> None:
        """Review r1 MED-1: the key is read unlocked and redeem() judges under
        the store lock, so a mint between them spends the NEW code's store
        tries while the try was charged to the old key. After a wrong try,
        re-read: if a different code is now pending, charge it as well, so
        one client stays at 3 wrong tries per code."""
        try:
            now_pending = self._pairing_expires()
        except web_auth.StoreUnavailable:
            return   # redeem just read it; nothing pending to protect is judgeable
        new_key = _budget_key(client, now_pending)
        if now_pending is not None and new_key != _budget_key(client, keyed):
            self.login_tries.wrong(new_key)

    def _read_json_body(self, limit: int = 1024) -> Optional[dict]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._serve_json({"error": "unsupported media type",
                              "detail": "Send the body as JSON with 'Content-Type: application/json'."},
                             status=415)
            return None
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0 or n > limit:
                raise ValueError("size")
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError("shape")
            return data
        except (ValueError, TypeError):
            self._serve_json({"error": "bad request", "detail": "expected a small JSON object"},
                             status=400)
            return None

    def _handle_login(self) -> None:
        """Trade a one-time pairing code for an operator session cookie."""
        if not self._client_is_trusted() or not self._origin_ok():
            self.auth_refusals.note(self._client_addr(), "POST", "/login", "untrusted origin/client")
            self._serve_json({"error": "forbidden",
                              "detail": "log in from the map page on the box's own LAN"}, status=403)
            return
        data = self._read_json_body()
        if data is None:
            return
        client = self._client_addr()
        # Review r2 (11-16), the SEAM after two rounds of the same race: the
        # whole judging step runs under ONE lock, so no two logins in this
        # process interleave between the key read and the charge. A mint from
        # another process (the CLI/TUI) can still land inside the step, and
        # the re-read charges it. The reply is sent AFTER the lock, so a slow
        # client cannot stall other logins.
        with self.login_lock:
            outcome, payload = self._judge_login(client, str(data.get("code", "")))
        if outcome == "store":
            self._refuse_operator("POST", "/login", payload)
            return
        if outcome == "pause":
            self.auth_refusals.note(client, "POST", "/login", "wrong-code budget spent")
            self._serve_json(payload, status=429)
            return
        if outcome == "wrong":
            self._refuse_operator("POST", "/login",
                                  "that code is wrong, used, expired or burned — run pair again")
            return
        token = payload
        body = dumps_bytes({"operator": True})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", web_auth.set_cookie_value(token))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_logout(self) -> None:
        """End this browser's operator session."""
        if not self._origin_ok():
            self._serve_json({"error": "forbidden", "detail": "log out from the map page"},
                             status=403)
            return
        try:
            self._auth().end(web_auth.cookie_token(self.headers.get("Cookie")))
        except web_auth.StoreUnavailable:
            pass  # nothing to end; the cookie is cleared below either way
        body = dumps_bytes({"operator": False})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", web_auth.clear_cookie_value())
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def auth_status_block(self) -> dict:
        """For /api/status: counts only (unauthenticated endpoint)."""
        block = {"refusals": self.auth_refusals.count}
        try:
            st = self._auth().status()
            block.update(store="ok", sessions=st["sessions"])
        except web_auth.StoreUnavailable:
            block["store"] = "unavailable"
        block["store_errors"] = self._auth().store_errors
        return block
