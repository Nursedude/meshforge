"""Security Check — who runs as root, and what the network can reach.

A read-only surface over utils.service_exposure and utils.broker_exposure (both
measured from the running box). SEC-3: every security result shows in the app.

MeshAnchor carries the same file (MeshForge scripts/parity_check.py).
"""
from handler_protocol import BaseHandler

TITLE = "Security Check"


class SecurityCheckHandler(BaseHandler):
    """Renders the running services' user and reach, and the broker's."""

    handler_id = "security_check"
    menu_section = "system"

    def menu_items(self):
        return [("security_check", "Security Check      root services, open ports", None)]

    def execute(self, action):
        if action == "security_check":
            self._show()

    def _show(self):
        from utils.broker_exposure import exposure_lines
        from utils.broker_profiles import BrokerType, get_active_profile
        from utils.service_exposure import screen_lines
        active = get_active_profile()
        # a remote profile's port is another machine's: never asked here
        port = (active.port if active
                and active.broker_type == BrokerType.PRIVATE.value else 1883)
        self.ctx.dialog.textbox(
            TITLE, "\n".join(screen_lines(exposure_lines(port, claim_shown=False))), width=72)
