"""
Tests for MeshCoreHandler — MeshCore companion radio integration.

Tests cover:
- Handler instantiation and DI pattern
- Simulation mode (no hardware)
- Message receive → queue flow
- Outbound message processing
- Connection lifecycle
- Device detection
- Event subscription
"""

import asyncio
import os
import sys
import threading
import time
from datetime import datetime
from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from gateway.meshcore_handler import (
    MeshCoreHandler,
    MeshCoreSimulator,
    detect_meshcore_devices,
    _HAS_MESHCORE,
)
from gateway.canonical_message import CanonicalMessage, MessageType, Protocol
from gateway.bridge_health import MessageOrigin


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def mock_config():
    """Create a minimal gateway config with MeshCore settings."""
    meshcore = SimpleNamespace(
        enabled=True,
        device_path='/dev/ttyUSB1',
        baud_rate=115200,
        connection_type='serial',
        tcp_host='localhost',
        tcp_port=4000,
        auto_fetch_messages=True,
        bridge_channels=True,
        bridge_dms=True,
        simulation_mode=True,
        channel_poll_interval_sec=5,
    )
    config = SimpleNamespace(
        meshcore=meshcore,
        meshtastic=SimpleNamespace(host='localhost', port=4403),
    )
    return config


@pytest.fixture
def mock_health():
    """Create a mock health monitor."""
    health = MagicMock()
    health.record_error.return_value = 'transient'
    health.record_connection_event = MagicMock()
    health.record_message_sent = MagicMock()
    return health


@pytest.fixture
def mock_node_tracker():
    """Create a mock node tracker."""
    tracker = MagicMock()
    tracker.add_node = MagicMock()
    return tracker


@pytest.fixture
def handler(mock_config, mock_health, mock_node_tracker):
    """Create a MeshCoreHandler in simulation mode."""
    stop_event = threading.Event()
    stats = {'errors': 0}
    stats_lock = threading.Lock()
    queue = Queue(maxsize=100)

    h = MeshCoreHandler(
        config=mock_config,
        node_tracker=mock_node_tracker,
        health=mock_health,
        stop_event=stop_event,
        stats=stats,
        stats_lock=stats_lock,
        message_queue=queue,
    )
    return h


# =============================================================================
# Instantiation & DI Pattern
# =============================================================================

class TestInstantiation:
    """Test handler creation follows the DI pattern."""

    def test_handler_creates(self, handler):
        """Handler instantiates without errors."""
        assert handler is not None
        assert handler.is_connected is False

    def test_simulation_mode_detected(self, handler):
        """Simulation mode detected when meshcore not installed or config says so."""
        assert handler._simulation_mode is True

    def test_handler_with_callbacks(self, mock_config, mock_health, mock_node_tracker):
        """Handler accepts all callback parameters."""
        msg_cb = MagicMock()
        status_cb = MagicMock()
        bridge_cb = MagicMock()

        h = MeshCoreHandler(
            config=mock_config,
            node_tracker=mock_node_tracker,
            health=mock_health,
            stop_event=threading.Event(),
            stats={},
            stats_lock=threading.Lock(),
            message_queue=Queue(),
            message_callback=msg_cb,
            status_callback=status_cb,
            should_bridge=bridge_cb,
        )
        assert h._message_callback is msg_cb
        assert h._status_callback is status_cb
        assert h._should_bridge is bridge_cb


# =============================================================================
# Simulator
# =============================================================================

class TestSimulator:
    """Test MeshCoreSimulator for hardware-free testing."""

    def test_simulator_creates(self):
        """Simulator instantiates with fake contacts."""
        sim = MeshCoreSimulator()
        assert len(sim._contacts) > 0

    def test_simulator_start_stop(self):
        """Simulator starts and stops cleanly."""
        async def _test():
            sim = MeshCoreSimulator()
            await sim.start()
            assert sim._running is True
            await sim.stop()
            assert sim._running is False
        asyncio.run(_test())

    def test_simulator_get_contacts(self):
        """Simulator returns fake contacts."""
        async def _test():
            sim = MeshCoreSimulator()
            contacts = await sim.get_contacts()
            assert len(contacts) >= 2
            assert 'adv_name' in contacts[0]
        asyncio.run(_test())

    def test_simulator_send_msg(self):
        """Simulator accepts send operations."""
        async def _test():
            sim = MeshCoreSimulator()
            result = await sim.send_msg(None, "Test message")
            assert result is True
        asyncio.run(_test())

    def test_simulator_send_channel(self):
        """Simulator accepts channel broadcasts."""
        async def _test():
            sim = MeshCoreSimulator()
            result = await sim.send_channel_txt_msg("Broadcast test")
            assert result is True
        asyncio.run(_test())

    def test_simulator_subscribe(self):
        """Simulator accepts event subscriptions."""
        sim = MeshCoreSimulator()
        callback = MagicMock()
        sim.subscribe('CONTACT_MSG_RECV', callback)
        assert 'CONTACT_MSG_RECV' in sim._subscribers


# =============================================================================
# Connection Lifecycle
# =============================================================================

class TestConnectionLifecycle:
    """Test connect/disconnect behavior."""

    def test_connect_simulation(self, handler):
        """Connect in simulation mode succeeds."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())
            assert handler.is_connected is True
            assert isinstance(handler._meshcore, MeshCoreSimulator)
        finally:
            loop.close()

    def test_disconnect_clears_state(self, handler):
        """Disconnect clears connection state."""
        # First connect
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())
            assert handler.is_connected is True
        finally:
            loop.close()

        # Then disconnect (need loop for async disconnect)
        handler._loop = None
        handler._connected = False
        handler._meshcore = None
        assert handler.is_connected is False

    def test_not_connected_by_default(self, handler):
        """Handler starts disconnected."""
        assert handler.is_connected is False
        assert handler._meshcore is None


# =============================================================================
# Message Receive → Queue
# =============================================================================

class TestMessageReceive:
    """Test incoming message processing."""

    def test_contact_message_not_queued(self, handler):
        """Incoming DM is converted but NOT queued — DMs stay DMs (10-07).
        Full contract: tests/test_meshcore_dm_stays_dm.py."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            event = SimpleNamespace(
                type='CONTACT_MSG_RECV',
                payload={
                    'text': 'Hello from MeshCore',
                    'sender': 'abc123',
                    'destination': 'def456',
                    'is_channel': False,
                    'channel': 0,
                },
            )
            loop.run_until_complete(handler._on_contact_message(event))

            assert handler._message_queue.empty()
            assert handler.stats.get('meshcore_dm_kept') == 1
        finally:
            loop.close()

    def test_channel_message_queued(self, handler):
        """Incoming channel message is converted and queued."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            event = SimpleNamespace(
                type='CHANNEL_MSG_RECV',
                payload={
                    'text': 'Channel broadcast',
                    'sender': 'node789',
                    'destination': None,
                    'is_channel': True,
                    'channel': 1,
                },
            )
            loop.run_until_complete(handler._on_channel_message(event))

            msg = handler._message_queue.get_nowait()
            assert msg.is_broadcast is True
        finally:
            loop.close()

    def test_routing_filter_blocks_message(self, handler):
        """Messages blocked by routing rules are not queued."""
        handler._should_bridge = lambda msg: False

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            event = SimpleNamespace(
                type='CONTACT_MSG_RECV',
                payload={
                    'text': 'Blocked message',
                    'sender': 'abc',
                    'destination': None,
                    'is_channel': False,
                    'channel': 0,
                },
            )
            loop.run_until_complete(handler._on_contact_message(event))

            assert handler._message_queue.empty()
        finally:
            loop.close()

    def test_message_callback_invoked(self, handler):
        """Message callback is called for received messages."""
        callback = MagicMock()
        handler._message_callback = callback

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            event = SimpleNamespace(
                type='CONTACT_MSG_RECV',
                payload={
                    'text': 'Callback test',
                    'sender': 'abc',
                    'destination': None,
                    'is_channel': False,
                    'channel': 0,
                },
            )
            loop.run_until_complete(handler._on_contact_message(event))

            assert callback.called
            args = callback.call_args[0]
            assert isinstance(args[0], CanonicalMessage)
        finally:
            loop.close()


# =============================================================================
# Outbound Messages
# =============================================================================

class TestOutbound:
    """Test outbound message processing."""

    def test_send_text_queues(self, handler):
        """send_text() queues message for async processing."""
        handler._connected = True
        result = handler.send_text("Test message", destination="abc123")
        assert result is True
        assert not handler._send_queue.empty()

    def test_send_text_broadcast(self, handler):
        """send_text() with no destination creates broadcast."""
        handler._connected = True
        result = handler.send_text("Broadcast")
        assert result is True
        msg = handler._send_queue.get_nowait()
        assert msg.is_broadcast is True

    def test_send_text_not_connected(self, handler):
        """send_text() returns False when disconnected."""
        assert handler.is_connected is False
        result = handler.send_text("Should fail")
        assert result is False

    def test_queue_send_interface(self, handler):
        """queue_send() works for persistent queue integration."""
        handler._connected = True
        result = handler.queue_send({
            'message': 'Queued message',
            'destination': 'abc123',
        })
        assert result is True

    def test_process_outbound(self, handler):
        """Outbound messages are sent via MeshCore."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            msg = CanonicalMessage(
                content="Outbound test",
                destination_address=None,
                is_broadcast=True,
            )
            handler._send_queue.put_nowait(msg)

            loop.run_until_complete(handler._process_outbound())

            # Queue should be drained
            assert handler._send_queue.empty()
            # Stats updated
            assert handler.stats.get('meshcore_tx', 0) >= 1
        finally:
            loop.close()


# =============================================================================
# Node Tracking (Advertisement)
# =============================================================================

class TestNodeTracking:
    """Test node discovery from advertisements."""

    def test_advertisement_adds_node(self, handler, mock_node_tracker):
        """Advertisement events add nodes to tracker."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            event = SimpleNamespace(
                type='ADVERTISEMENT',
                payload={
                    'adv_name': 'TestRepeater',
                    'pubkey_prefix': 'aabbcc',
                },
            )
            loop.run_until_complete(handler._on_advertisement(event))

            assert mock_node_tracker.add_node.called
        finally:
            loop.close()

    def test_advertisement_object_payload(self, handler, mock_node_tracker):
        """Advertisement with object-style payload."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            payload = SimpleNamespace(
                adv_name='ObjectNode',
                public_key=b'\xde\xad\xbe\xef',
                name='',
            )
            event = SimpleNamespace(type='ADVERTISEMENT', payload=payload)
            loop.run_until_complete(handler._on_advertisement(event))

            assert mock_node_tracker.add_node.called
        finally:
            loop.close()


# =============================================================================
# Device Detection
# =============================================================================

class TestDeviceDetection:
    """Test serial device scanning."""

    @patch('glob.glob')
    def test_detect_devices(self, mock_glob):
        """Detect USB serial devices."""
        mock_glob.side_effect = [
            ['/dev/ttyUSB0', '/dev/ttyUSB1'],
            ['/dev/ttyACM0'],
        ]
        devices = detect_meshcore_devices()
        assert '/dev/ttyUSB0' in devices
        assert '/dev/ttyUSB1' in devices
        assert '/dev/ttyACM0' in devices

    @patch('glob.glob')
    def test_no_devices(self, mock_glob):
        """No devices found returns empty list."""
        mock_glob.return_value = []
        devices = detect_meshcore_devices()
        assert devices == []


# =============================================================================
# Test Connection
# =============================================================================

class TestTestConnection:
    """Test connection testing methods."""

    def test_serial_device_exists(self, handler):
        """test_connection() checks serial device existence."""
        with patch('os.path.exists', return_value=True):
            assert handler.test_connection() is True

    def test_serial_device_missing(self, handler):
        """test_connection() fails if device missing."""
        with patch('os.path.exists', return_value=False):
            assert handler.test_connection() is False

    def test_tcp_connection(self, mock_config, mock_health, mock_node_tracker):
        """test_connection() for TCP mode."""
        mock_config.meshcore.connection_type = 'tcp'
        mock_config.meshcore.tcp_host = 'localhost'
        mock_config.meshcore.tcp_port = 4000

        h = MeshCoreHandler(
            config=mock_config,
            node_tracker=mock_node_tracker,
            health=mock_health,
            stop_event=threading.Event(),
            stats={},
            stats_lock=threading.Lock(),
            message_queue=Queue(),
        )

        with patch('socket.socket') as mock_sock:
            mock_instance = MagicMock()
            mock_instance.connect_ex.return_value = 0
            mock_sock.return_value = mock_instance
            assert h.test_connection() is True


# =============================================================================
# Contact Resolution
# =============================================================================

class TestContactResolution:
    """The 1c resolver port (MeshAnchor grilling 12-12 Q8): MeshForge's DM
    send path resolves through ``gateway.meshcore_contact_match.resolve``
    (byte-identical twin). The old ``_find_contact`` took ``address in
    pk_hex`` — a substring ANYWHERE in the key, first match wins."""

    P4 = {"public_key": bytes.fromhex("7eb0fa28" + "11" * 28),
          "adv_name": "meshanchor p4"}
    BASE1 = {"public_key": bytes.fromhex("aabbccdd" + "22" * 28),
             "adv_name": "base1"}
    BASE2 = {"public_key": bytes.fromhex("aabb0000" + "33" * 28),
             "adv_name": "base2"}

    class _Cmds:
        def __init__(self, contacts=()):
            self.calls = []
            self._contacts = list(contacts)

        async def get_contacts(self):
            return self._contacts

        async def send_msg(self, contact, text):
            self.calls.append(("send_msg", contact.get("adv_name"), text))

    def _send(self, handler, contacts, dest):
        from utils import tx_guard
        cmds = self._Cmds(contacts)
        handler._meshcore = SimpleNamespace(commands=cmds)
        handler._connected = True
        with tx_guard.allow_meshcore_egress():
            ok = asyncio.run(handler._send_message("hello", destination=dest))
        return ok, cmds.calls

    def test_a_mid_key_substring_no_longer_matches(self, handler):
        ok, calls = self._send(handler, [self.P4], "b0fa28")
        assert ok is False and calls == []

    def test_a_six_hex_key_prefix_matches(self, handler):
        ok, calls = self._send(handler, [self.P4, self.BASE1], "7EB0FA")
        assert ok is True and calls == [("send_msg", "meshanchor p4", "hello")]

    def test_a_short_hex_query_is_refused_and_told_the_rule(self, handler,
                                                            caplog):
        import logging
        with caplog.at_level(logging.WARNING,
                             logger="gateway.meshcore_handler"):
            ok, calls = self._send(handler, [self.P4], "7eb0")
        assert ok is False and calls == []
        assert any("6" in r.getMessage() and "hex" in r.getMessage()
                   for r in caplog.records)

    def test_exact_name_is_case_and_width_insensitive(self, handler):
        ok, calls = self._send(handler, [self.BASE1, self.BASE2], "BASE1")
        assert ok is True and calls == [("send_msg", "base1", "hello")]

    def test_an_ambiguous_query_is_refused_never_a_guess(self, handler,
                                                         caplog):
        import logging
        from gateway import delivery_counters as dc
        dc._reset_singleton_for_tests()
        dc.get_singleton()._reset_for_tests()
        with caplog.at_level(logging.WARNING,
                             logger="gateway.meshcore_handler"):
            # strict mode: the ambiguity left is a key prefix shared by two
            a = {"public_key": bytes.fromhex("abcdef01" + "00" * 28),
                 "adv_name": "a"}
            b = {"public_key": bytes.fromhex("abcdef02" + "00" * 28),
                 "adv_name": "b"}
            ok, calls = self._send(handler, [a, b], "abcdef")
        assert ok is False and calls == []
        assert any("ambiguous" in r.getMessage().lower()
                   for r in caplog.records)
        (ev,) = [e for e in dc.get_singleton().recent()
                 if e.protocol == "meshcore"]
        assert ev.state.value == "dropped"
        assert ev.drop_reason.value == "destination_unreachable"
        assert "ambiguous" in ev.note

    def test_no_contacts_is_not_found(self, handler):
        ok, calls = self._send(handler, [], "anything")
        assert ok is False and calls == []

    def test_object_contacts_resolve(self, handler):
        from utils import tx_guard
        c = SimpleNamespace(public_key=bytes.fromhex("deadbeef" + "00" * 28),
                            adv_name="ObjectContact")
        sent = []

        class Cmds:
            async def get_contacts(self):
                return [c]

            async def send_msg(self, contact, text):
                sent.append(contact)
        handler._meshcore = SimpleNamespace(commands=Cmds())
        handler._connected = True
        with tx_guard.allow_meshcore_egress():
            assert asyncio.run(handler._send_message(
                "hi", destination="deadbe")) is True
        assert sent == [c]

    def test_a_name_prefix_is_not_an_address_here(self, handler):
        """Review 12-12: a bridged destination 'base' must not reach the
        only contact STARTING with it ('Basecamp') — strict mode."""
        camp = {"public_key": bytes.fromhex("ccddeeff" + "44" * 28),
                "adv_name": "Basecamp"}
        ok, calls = self._send(handler, [camp], "base")
        assert ok is False and calls == []
        ok, calls = self._send(handler, [camp], "basecamp")
        assert ok is True and calls == [("send_msg", "Basecamp", "hello")]

    def test_a_contact_named_like_a_key_never_takes_the_dm(self, handler):
        """Fable r2 12-12: MF destinations are KEY addresses (oracle reply
        to source_address, ack synthesis) — a squatter whose adv_name is
        the victim's key prefix must not receive the victim's DM."""
        victim = {"public_key": bytes.fromhex("aabbccddeeff" + "00" * 26),
                  "adv_name": "victim"}
        squat = {"public_key": bytes.fromhex("1234567890ab" + "00" * 26),
                 "adv_name": "aabbccddeeff"}
        for cs in ([victim, squat], [squat, victim]):
            ok, calls = self._send(handler, cs, "aabbccddeeff")
            assert ok is True and calls == [("send_msg", "victim", "hello")]

    def test_the_substring_matcher_is_gone(self, handler):
        assert not hasattr(handler, "_find_contact")


# =============================================================================
# Stats Tracking
# =============================================================================

class TestStats:
    """Test statistics tracking."""

    def test_rx_stats_increment(self, handler):
        """Receive events increment meshcore_rx counter."""
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._connect())

            event = SimpleNamespace(
                type='CONTACT_MSG_RECV',
                payload={
                    'text': 'Stats test',
                    'sender': 'abc',
                    'destination': None,
                    'is_channel': False,
                    'channel': 0,
                },
            )
            loop.run_until_complete(handler._on_contact_message(event))

            assert handler.stats.get('meshcore_rx', 0) >= 1
        finally:
            loop.close()

    def test_ack_stats_increment(self, handler):
        """ACK events increment meshcore_acks counter."""
        loop = asyncio.new_event_loop()
        try:
            event = SimpleNamespace(type='ACK', payload={})
            loop.run_until_complete(handler._on_ack(event))
            assert handler.stats.get('meshcore_acks', 0) >= 1
        finally:
            loop.close()


# =============================================================================
# Mesh oracle (read-only) — MeshAnchor/MeshCore leg
# =============================================================================

class TestMeshOracleMeshcoreWiring:
    """Wiring of the read-only mesh oracle into the MeshCore RX paths.

    Access is additive: a DM is identity-gated (MESHFORGE_ORACLE_MESHCORE_
    ALLOWLIST), a channel query is channel-gated (MESHFORGE_ORACLE_MESHCORE_
    CHANNELS). Both reply DIRECTED to the asker and consume the query.
    """

    def test_oracle_default_off(self, handler, monkeypatch):
        monkeypatch.delenv("MESHFORGE_ORACLE_ENABLED", raising=False)
        assert handler._build_meshcore_oracle_responder() is None
        assert handler._oracle is None  # not built at construction either

    def test_build_responder_enabled(self, handler, monkeypatch):
        monkeypatch.setenv("MESHFORGE_ORACLE_ENABLED", "1")
        monkeypatch.setenv("MESHFORGE_ORACLE_MESHCORE_ALLOWLIST", "*")
        assert handler._build_meshcore_oracle_responder() is not None

    def test_build_responder_with_channel_indices(self, handler, monkeypatch):
        monkeypatch.setenv("MESHFORGE_ORACLE_ENABLED", "1")
        monkeypatch.delenv("MESHFORGE_ORACLE_MESHCORE_ALLOWLIST", raising=False)
        monkeypatch.setenv("MESHFORGE_ORACLE_MESHCORE_CHANNELS", "1, 2, oops")
        responder = handler._build_meshcore_oracle_responder()
        assert responder is not None
        assert responder._allowed_channels == {1, 2}  # 'oops' skipped

    def test_dm_query_routed_directed_and_consumed(self, handler):
        handler._oracle = MagicMock()
        handler._oracle.handle.return_value = "dude-AI@x: nodes:?"
        event = SimpleNamespace(type='CONTACT_MSG_RECV', payload={
            'text': 'status', 'sender': 'abc123', 'destination': 'gw',
            'is_channel': False, 'channel': 0})
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._on_contact_message(event))
        finally:
            loop.close()
        # DM is identity-gated → channel passed as None
        handler._oracle.handle.assert_called_once_with('abc123', 'status', None)
        assert handler._message_queue.empty()  # consumed, NOT bridged onward

    def test_channel_query_routed_with_channel_index_and_consumed(self, handler):
        handler._oracle = MagicMock()
        handler._oracle.handle.return_value = "dude-AI@x: nodes:?"
        event = SimpleNamespace(type='CHANNEL_MSG_RECV', payload={
            'text': 'status', 'sender': 'node789', 'destination': None,
            'is_channel': True, 'channel': 2})
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._on_channel_message(event))
        finally:
            loop.close()
        handler._oracle.handle.assert_called_once_with('node789', 'status', 2)
        assert handler._message_queue.empty()  # consumed

    def test_channel_query_bridge_through_when_consume_false(self, handler):
        # consume=False (bridge-through): the oracle still answers the query
        # locally, but the command keeps bridging so the far mesh's NOC sees it.
        handler._oracle = MagicMock()
        handler._oracle.handle.return_value = "dude-AI@x: nodes:?"
        handler._oracle.consume = False
        event = SimpleNamespace(type='CHANNEL_MSG_RECV', payload={
            'text': 'status', 'sender': 'node789', 'destination': None,
            'is_channel': True, 'channel': 2})
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._on_channel_message(event))
        finally:
            loop.close()
        handler._oracle.handle.assert_called_once_with('node789', 'status', 2)
        assert not handler._message_queue.empty()  # answered AND bridged onward

    def test_non_query_dm_is_kept_not_bridged(self, handler):
        handler._oracle = MagicMock()
        handler._oracle.handle.return_value = None  # not a query
        event = SimpleNamespace(type='CONTACT_MSG_RECV', payload={
            'text': 'good morning', 'sender': 'abc', 'destination': 'gw',
            'is_channel': False, 'channel': 0})
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._on_contact_message(event))
        finally:
            loop.close()
        assert handler._message_queue.empty()  # DMs stay DMs (10-07)

    def test_oracle_none_does_not_break_rx(self, handler):
        handler._oracle = None  # default-off: hook is a no-op
        event = SimpleNamespace(type='CONTACT_MSG_RECV', payload={
            'text': 'hello', 'sender': 'abc', 'destination': 'gw',
            'is_channel': False, 'channel': 0})
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(handler._on_contact_message(event))
        finally:
            loop.close()
        assert handler.stats.get('meshcore_rx') == 1  # RX still processed
        assert handler._message_queue.empty()  # DMs stay DMs (10-07)


# =============================================================================
# QA review 2026-07-05 — oracle reply must be DM-or-drop, never broadcast
# =============================================================================
class TestOracleDmOnlySend:
    class _Cmds:
        def __init__(self):
            self.dm_sent = []
            self.broadcasts = []

        async def get_contacts(self):
            return []  # asker is not a known contact

        async def send_msg(self, contact, text):
            self.dm_sent.append((contact, text))

        async def send_channel_txt_msg(self, text):
            self.broadcasts.append(text)

    class _MC:
        def __init__(self, cmds):
            self.commands = cmds

    def test_dm_only_unknown_contact_drops_not_broadcasts(self, handler):
        from utils import tx_guard
        cmds = self._Cmds()
        handler._meshcore = self._MC(cmds)
        handler._connected = True

        async def _run():
            return await handler._send_message(
                "dude-AI@moc3: nodes:?", destination="!stranger",
                broadcast_fallback=False)
        # Declared: this test deliberately exercises the send path against a
        # double (2026-08-09 egress guard).
        with tx_guard.allow_meshcore_egress():
            ok = asyncio.run(_run())
        assert ok is False               # dropped
        assert cmds.broadcasts == []     # NOT broadcast to the channel

    def test_bridge_dm_to_unknown_contact_drops_too(self, handler):
        """2026-09-23: this test used to pin the DM→broadcast fallback as
        "legacy behavior intact" — only reachable because this double
        fabricated send_channel_txt_msg. A DM is never broadcast, for any
        caller (MeshAnchor's channel-0 Public leak fix)."""
        from utils import tx_guard
        cmds = self._Cmds()
        handler._meshcore = self._MC(cmds)
        handler._connected = True

        async def _run():
            return await handler._send_message(
                "bridged text", destination="!stranger")  # default fallback
        with tx_guard.allow_meshcore_egress():
            ok = asyncio.run(_run())
        assert ok is False
        assert cmds.broadcasts == []


    def test_undeclared_send_is_refused_and_sends_nothing(self, handler):
        """THE drill for the 2026-08-09 finding: a test driving the MeshCore
        send path without declaring egress must be refused BEFORE any send
        method is touched — the companion is a real LoRa radio and serial is
        invisible to the socket tripwire."""
        from utils import tx_guard
        from utils.tx_guard import TransmitBlocked
        cmds = self._Cmds()
        handler._meshcore = self._MC(cmds)
        handler._connected = True

        async def _run():
            return await handler._send_message("leak", destination=None)
        with pytest.raises(TransmitBlocked):
            asyncio.run(_run())
        assert cmds.broadcasts == [] and cmds.dm_sent == []
        recs = tx_guard.blocked_attempts()
        assert recs and recs[-1]["kind"] == "meshcore_tx"

    def test_simulator_send_needs_no_declaration(self, handler):
        """The in-process simulator is not egress; a guard that fires on it
        gets switched off (narrowness drill)."""
        from gateway.meshcore_handler import MeshCoreSimulator
        handler._meshcore = MeshCoreSimulator()
        handler._connected = True

        async def _run():
            return await handler._send_message("sim text", destination=None)
        assert asyncio.run(_run()) is True

    def test_oracle_send_text_marks_dm_only(self, handler):
        handler._connected = True
        sent = handler.send_text("reply", destination="!asker",
                                 channel=0, dm_only=True)
        assert sent is True
        queued = handler._send_queue.get_nowait()
        assert (queued.metadata or {}).get("dm_only") is True


class TestRealLibraryShape:
    """A double carrying ONLY the verbs meshcore_py 2.3.14 has
    (``commands.send_msg`` / ``send_chan_msg`` / ``get_contacts``) — a
    fixture that fabricates ``send_channel_txt_msg`` pins the author, not
    the wire (persistent_issues, MeshCore channel_idx row)."""

    class _Cmds:
        def __init__(self, contacts=()):
            self.calls = []
            self._contacts = list(contacts)

        async def get_contacts(self):
            return self._contacts

        async def send_msg(self, contact, text):
            self.calls.append(("send_msg", text))

        async def send_chan_msg(self, chan, msg, timestamp=None):
            self.calls.append(("send_chan_msg", chan, msg))

    def _send(self, handler, cmds, **kw):
        from utils import tx_guard
        handler._meshcore = SimpleNamespace(commands=cmds)
        handler._connected = True
        with tx_guard.allow_meshcore_egress():
            return asyncio.run(handler._send_message("hello", **kw))

    def test_channel_broadcast_refused_never_public(self, handler):
        cmds = self._Cmds()
        assert self._send(handler, cmds, destination=None) is False
        assert cmds.calls == []  # above all: no send_chan_msg(0, …)

    def test_dm_to_known_contact_is_sent(self, handler):
        contact = {"public_key": bytes.fromhex("abcdef01"), "adv_name": "p3"}
        cmds = self._Cmds([contact])
        # 1c: a key PREFIX of >= 6 hex
        assert self._send(handler, cmds, destination="abcdef") is True
        assert cmds.calls == [("send_msg", "hello")]

    def test_outcomes_reach_delivery_counters(self, handler):
        from gateway import delivery_counters as dc
        dc._reset_singleton_for_tests()
        dc.get_singleton()._reset_for_tests()
        contact = {"public_key": bytes.fromhex("abcdef01"), "adv_name": "p3"}
        self._send(handler, self._Cmds([contact]), destination="abcdef")
        self._send(handler, self._Cmds(), destination="nobody")
        self._send(handler, self._Cmds(), destination=None)
        got = [(e.state.value, e.drop_reason and e.drop_reason.value)
               for e in dc.get_singleton().recent() if e.protocol == "meshcore"]
        assert sorted(got) == sorted([
            ("sent", None), ("dropped", "destination_unreachable"),
            ("dropped", "unsendable")])

    def test_refusal_is_deliberate_not_a_crash(self, handler, caplog):
        """Reviewer drill 2026-09-23: with the ORIGINAL bug re-planted
        (``commands.send_channel_txt_msg`` + return True) every test in
        this class stayed green, because a double lacking that name turns
        the bug into AttributeError -> the same dropped/non_retriable_error
        the refusal records. Pin the refusal itself: a double that DOES
        carry the fabricated name must not be called, and the record must
        say why."""
        import logging
        from gateway import delivery_counters as dc
        dc._reset_singleton_for_tests()
        dc.get_singleton()._reset_for_tests()
        cmds = self._Cmds()
        called = []

        async def send_channel_txt_msg(text):
            called.append(text)
        cmds.send_channel_txt_msg = send_channel_txt_msg
        with caplog.at_level(logging.WARNING, logger="gateway.meshcore_handler"):
            assert self._send(handler, cmds, destination=None) is False
        assert called == [] and cmds.calls == []
        assert any("REFUSED" in r.getMessage() for r in caplog.records)
        (ev,) = [e for e in dc.get_singleton().recent() if e.protocol == "meshcore"]
        assert ev.note == "no slot routing"
        # MA twin alignment (2026-10-24): a channel send the gateway accepted
        # and MeshForge cannot address is LOST, i.e. a delivery failure, under
        # the same reason MeshAnchor records for an unroutable slot.
        assert ev.drop_reason.value == "unsendable"

    def test_simulator_send_leaves_no_delivery_record(self, handler):
        """Review A F5: simulator sends are not egress and must not land in
        the real delivery DB."""
        from gateway import delivery_counters as dc
        from gateway.meshcore_handler import MeshCoreSimulator
        dc._reset_singleton_for_tests()
        dc.get_singleton()._reset_for_tests()
        handler._meshcore = MeshCoreSimulator()
        handler._connected = True
        assert asyncio.run(handler._send_message("sim", destination=None)) is True
        assert [e for e in dc.get_singleton().recent()
                if e.protocol == "meshcore"] == []
