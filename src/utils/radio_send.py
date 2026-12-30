"""What became of one text handed to a radio — SEND-2 (operator 2026-12-29).

Three outcomes, and the third is not a kind of the second:

``sent``      the radio took it.
``not_sent``  the radio never had it. ONLY this may be retried or go another way.
``unknown``   it left us and no answer came back. The radio may have sent it, so
              it is never sent again and never called "not sent". It keeps its
              packet id, so a later ACK or echo can settle it.

Code whose answer is a bool raises :class:`SendUnknown` for the third outcome.
"""
import os
from dataclasses import dataclass
from typing import Optional, Union

try:
    import termios
except ImportError:      # not a Unix box
    termios = None

SENT = "sent"
NOT_SENT = "not_sent"
UNKNOWN = "unknown"

UNKNOWN_TEXT = ("UNKNOWN: the radio did not answer after it was given the "
                "message. It may have been sent. It is not sent again.")


@dataclass(frozen=True)
class SendResult:
    state: str
    packet_id: Optional[int] = None
    reason: str = ""

    @classmethod
    def sent(cls, packet_id: Optional[int] = None) -> "SendResult":
        return cls(SENT, packet_id)

    @classmethod
    def not_sent(cls, reason: str) -> "SendResult":
        return cls(NOT_SENT, None, reason)

    @classmethod
    def unknown(cls, reason: str, packet_id: Optional[int] = None) -> "SendResult":
        return cls(UNKNOWN, packet_id, reason)

    def __bool__(self) -> bool:
        raise TypeError("a send has three outcomes: compare .state, or use .accepted()")

    def accepted(self) -> bool:
        """True = sent, False = not sent; raises SendUnknown for the third."""
        if self.state == UNKNOWN:
            raise SendUnknown(self)
        return self.state == SENT


class SendUnknown(Exception):
    """The radio may or may not have sent it. Do not send it again."""

    def __init__(self, result: SendResult):
        super().__init__(f"send outcome unknown: {result.reason}")
        self.result = result


def raise_if_maybe_sent(exc: BaseException) -> None:
    """For a send through the meshtastic library. A socket or serial WRITE that
    raises left part of the packet behind, so the radio has no complete one and
    a retry is right (run on real sockets, 2026-12-29). Only the wait for a USB
    port to drain comes AFTER the whole packet was written: that is UNKNOWN."""
    if termios is not None and isinstance(exc, termios.error):
        raise SendUnknown(SendResult.unknown(
            f"the USB port failed after the write: {exc}")) from exc


def cli_env() -> dict:
    """The environment for a ``meshtastic`` run whose output is judged: without
    this the child holds its output back, and a killed run says nothing."""
    return {**os.environ, "PYTHONUNBUFFERED": "1"}


def cli_result(returncode: Optional[int], stdout: Union[str, bytes, None] = "") -> SendResult:
    """A ``meshtastic --sendtext`` run (under ``cli_env``). ``returncode`` None
    = stopped at its time limit. The CLI prints "Sending text message" just
    before it sends, so without that line the text never reached the radio."""
    if returncode == 0:
        return SendResult.sent()
    if isinstance(stdout, bytes):        # TimeoutExpired keeps bytes
        stdout = stdout.decode("utf-8", "replace")
    if "Sending text message" in (stdout or ""):
        return SendResult.unknown("the meshtastic command stopped while sending")
    if returncode is None:
        return SendResult.not_sent("the meshtastic command ran out of time before sending")
    return SendResult.not_sent(f"the meshtastic command failed (rc={returncode})")
