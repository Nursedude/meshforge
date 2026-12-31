"""MeshForge NomadNet wrapper — refuses-loud on rpc_key mismatch, and keeps
screen drawing on one thread.

Version: 9

NomadNet's TextUI startup calls RNS.Reticulum.get_interface_stats(),
which opens a multiprocessing.connection.Client to rnsd's RPC socket.
Two distinct failures arrive through that codepath:

  - Transient (rnsd not yet up, or briefly down): swallow + degrade
    (empty interface stats, NomadNet UI still renders).
  - AuthenticationError: rpc_key mismatch — rnsd and NomadNet are using
    different config dirs / different identities / different rpc_keys.
    This is the Issue #46 fleet-wide failure mode. Swallowing it just
    hides the bug behind an empty stats panel and keeps the underlying
    "every RPC fails" condition unresolved. Refuse-loud, exit 87,
    and let the operator fix the alignment via:

      MeshForge TUI > NomadNet > Service Control > Repair RNS alignment
    or
      sudo /opt/meshforge/scripts/rns_alignment.py normalize

The systemd unit pairs this with StartLimitBurst to park the service
in failed state after a few retries, so the journal carries one clear
diagnostic line instead of 392 silent restarts.

Second guard (2026-12-31): NomadNet redraws from its message-delivery
thread. If the main loop is drawing at that moment, urwid finds a
half-filled cache ("'Text' object has no attribute '_cache_translation'")
and NomadNet exits. See _keep_drawing_on_main_thread below.

Both ``scripts/install_nomadnet.sh`` and the TUI's
``_create_nomadnet_wrapper`` copy this file verbatim into
``~/.config/meshforge/nomadnet_wrapper.py``. Bumping the ``Version:``
line above forces both sides to refresh — see ``_WRAPPER_VERSION`` in
``src/launcher_tui/handlers/_nomadnet_install_utils.py``.
"""
import os
import sys
import threading
from multiprocessing.context import AuthenticationError
import RNS

_orig_get_interface_stats = RNS.Reticulum.get_interface_stats

_FALLBACK = dict(interfaces=[])

# Transient RPC failures: degrade to empty stats, keep UI alive.
_TRANSIENT_EXC = (
    ConnectionRefusedError,
    BrokenPipeError,
    TypeError,
    KeyError,
    OSError,
)

# Sentinel exit code so systemd + the TUI can recognise this failure.
_EXIT_AUTH_MISMATCH = 87


def _safe_get_interface_stats(self):
    try:
        result = _orig_get_interface_stats(self)
    except AuthenticationError as e:
        # Refuse-loud — this is the actual root cause (Issue #46).
        sys.stderr.write(
            "\n[meshforge nomadnet_wrapper] RNS rpc_key MISMATCH detected.\n"
            f"  Underlying error: {type(e).__name__}: {e}\n"
            "  rnsd and NomadNet are using different identities / rpc_keys.\n"
            "  FIX:\n"
            "    MeshForge TUI > NomadNet > Service Control > Repair RNS alignment\n"
            "  or:\n"
            "    sudo python3 /opt/meshforge/scripts/rns_alignment.py normalize\n"
            "\n"
        )
        sys.stderr.flush()
        # Hard-exit before NomadNet's TUI loop starts crash-spinning.
        sys.exit(_EXIT_AUTH_MISMATCH)
    except _TRANSIENT_EXC:
        return _FALLBACK
    if not isinstance(result, dict) or 'interfaces' not in result:
        return _FALLBACK
    return result


RNS.Reticulum.get_interface_stats = _safe_get_interface_stats


def _keep_drawing_on_main_thread():
    """Only the main thread draws; any other thread asks it to.

    urwid is not thread-safe: Text marks its width as cached before it
    stores the layout, so a second thread drawing the same widget reads a
    layout that is not there yet. A draw from another thread becomes one
    byte in a pipe the main loop watches; the loop wakes, goes idle, and
    draws there.

    NomadNet runs its loop on the main thread. Other threads still CHANGE
    widgets; this guards the drawing only.
    """
    import urwid

    loop_class = urwid.MainLoop
    orig_run = loop_class.run
    orig_draw = loop_class.draw_screen
    loop_class.watch_pipe  # absent: raise here, before anything is patched

    def run(self):
        wake_fd = self.watch_pipe(lambda _data: True)
        os.set_blocking(wake_fd, False)
        self._mf_wake_fd = wake_fd
        # Not closed when the loop ends: a late thread could then write into
        # whatever reused the number. The process is about to exit anyway.
        return orig_run(self)

    def draw_screen(self):
        if threading.current_thread() is threading.main_thread():
            return orig_draw(self)
        wake_fd = getattr(self, "_mf_wake_fd", None)
        if wake_fd is None:
            return None  # loop not running yet; its first act is a full draw
        try:
            os.write(wake_fd, b"d")
        except BlockingIOError:
            pass  # pipe full: a wake-up is already waiting
        return None

    loop_class.run = run
    loop_class.draw_screen = draw_screen


try:
    _keep_drawing_on_main_thread()
except (ImportError, AttributeError) as e:
    # A different urwid must not keep NomadNet from starting.
    sys.stderr.write(
        "[meshforge nomadnet_wrapper] screen guard NOT active "
        f"({type(e).__name__}: {e}); NomadNet may exit when a message "
        "arrives while it draws.\n"
    )

from nomadnet.nomadnet import main
sys.exit(main())
