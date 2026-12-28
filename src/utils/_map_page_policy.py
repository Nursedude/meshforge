"""Which code may run in the map's pages: the Content-Security-Policy.

The same file in MeshForge and MeshAnchor.
"""
import logging
import re

logger = logging.getLogger(__name__)


class PagePolicyMixin:
    """Mixed into MapRequestHandler, ahead of everything that sends headers."""

    # Code and style load from this box only (web/vendor/, MAP-OFF).
    # 'unsafe-inline': the pages carry inline scripts and onclick= handlers.
    # img-src https: is for the background pictures; their server can change.
    _CSP_POLICY = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    )
    _HOSTNAME_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")

    _is_page = False           # this answer is HTML
    _has_policy = False        # a policy was already sent, or must not be
    _reads_other_boxes = False  # MeshAnchor's Fleet Monitor asks its peers

    def _ws_connect_source(self) -> str:
        """The live-updates WebSocket as a CSP source: the URL
        _serve_websocket_status hands the page, or '' when it is not running.
        The hostname comes from a client header, so it must be a plain
        hostname or IPv4 before it goes into a response header."""
        from utils import map_http_handler as mh   # it imports this module
        try:
            if not (mh._HAS_WS_SERVER and mh._is_websocket_available()):
                return ""
            ws_server = mh._get_websocket_server()
            if not ws_server._running:
                return ""
            hostname = self.headers.get('Host', 'localhost:5000').split(':')[0]
            if not self._HOSTNAME_RE.fullmatch(hostname):
                return ""
            return f" ws://{hostname}:{int(ws_server.port)}"
        except Exception as e:  # the header path never fails the page
            logger.debug("no WebSocket source for the page policy: %s", e)
            return ""

    def _csp_policy(self) -> str:
        # Any http host for the Fleet Monitor: a row it opens can name a box
        # that is in the round-trip table only, not in fleet.json.
        more = self._ws_connect_source() + (" http:" if self._reads_other_boxes else "")
        return self._CSP_POLICY.replace("connect-src 'self';", f"connect-src 'self'{more};", 1)

    def _send_security_headers(self):
        self.send_header('Content-Security-Policy', self._csp_policy())
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer-when-downgrade')
        self.send_header('X-Frame-Options', 'DENY')

    def send_header(self, keyword, value):
        name = keyword.lower()
        if name == 'content-type':
            self._is_page = str(value).lower().startswith('text/html')
        elif name == 'content-security-policy':
            self._has_policy = True
        super().send_header(keyword, value)

    def end_headers(self):
        """Every HTML answer gets the page policy HERE, so no route, query,
        folder listing or error page can go out without one."""
        if self._is_page and not self._has_policy:
            self._send_security_headers()
        self._is_page = self._has_policy = self._reads_other_boxes = False
        super().end_headers()
