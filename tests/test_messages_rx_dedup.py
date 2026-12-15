"""BIC-2 deferred `inbox-double-store-refuse-at-write-boundary` (operator 12-14:
"the design questions yes i'm OK"), redesigned after Fable r2 (12-15).

MEASURED 12-14 on moc (counts only): 1219 groups / 1260 extra rows of 6689
id'd rows (~19 %) — one received packet stored twice, identical text, one
copy with snr/rssi and one without: the gateway's mqtt_bridge handler AND the
MQTT listener both call store_incoming for it. Gap p50 0 s / p90 18 s / max
41 s.

r2 IMPORTANT (why there is no UNIQUE index): an index has no time bound, but
the inbox reader's fold does (``utils.inbox_heard.JOIN_AFTER_S`` — a rebooted
node reuses ids). The index merged copies DAYS apart: a message the inbox
shows today was deleted. THE SEAM: the writer imports the reader's window —
one constant (hfm #5). Two rows the inbox would show as two stay two.

Content rides the key: one sender reusing an id for DIFFERENT text keeps
both rows — a dedupe must never lose a message.
"""
import os
import sqlite3
import stat
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

from commands import messaging as messaging_mod  # noqa: E402
from commands import messages_rx_dedup as rxd  # noqa: E402
from utils.inbox_heard import JOIN_AFTER_S  # noqa: E402

PID = 0x1A2B3C4D


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "messages.db"
    monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: path)
    monkeypatch.setattr(messaging_mod, "_last_message_prune_ts", 0.0)
    monkeypatch.setattr(rxd, "_retry_at", {})
    return path


def _rows(path, where="1=1"):
    c = sqlite3.connect(path)
    try:
        return c.execute(f"SELECT id, network, from_id, content, snr, rssi, packet_id "
                         f"FROM messages WHERE {where} ORDER BY id").fetchall()
    finally:
        c.close()


def _store(**kw):
    base = dict(from_id="!a1b2c3d4", content="hello", network="meshtastic",
                to_id=None, channel=0, packet_id=PID)
    base.update(kw)
    r = messaging_mod.store_incoming(**base)
    assert r.success, r.message
    return r.data["message_id"]


def _backups(path):
    return sorted(path.parent.glob(f"{path.name}{rxd.BACKUP_PREFIX}*"))


def test_the_writer_and_the_reader_share_one_window():
    """hfm #5: the window is the reader's constant, imported — never a copy."""
    assert rxd.WINDOW_S is JOIN_AFTER_S


# ---------------------------------------------------------------- the writer

def test_two_writers_one_packet_is_one_row_with_both_writers_facts(db):
    """The moc shape: the bridge stores without snr/rssi, the listener with."""
    a = _store(snr=None, rssi=None)
    b = _store(snr=6.25, rssi=-97)
    rows = _rows(db)
    assert len(rows) == 1
    assert a == b == rows[0][0]
    assert rows[0][4] == 6.25 and rows[0][5] == -97


def test_the_first_writers_signal_is_never_overwritten(db):
    _store(snr=6.25, rssi=-97)
    _store(snr=-3.0, rssi=-120)          # a relayed rebroadcast, heard worse
    (row,) = _rows(db)
    assert row[4] == 6.25 and row[5] == -97


def test_the_signal_is_never_mixed_from_two_receivers(db):
    """Review r1: an MQTT copy (another gateway's snr, no rssi) then a local
    copy (rssi) must not read as a pair no receiver measured."""
    _store(snr=8.0, rssi=None)
    _store(snr=None, rssi=-120)
    (row,) = _rows(db)
    assert row[4:6] == (8.0, None)


def test_a_triple_store_is_one_row(db):
    for snr in (None, 1.5, None):
        _store(snr=snr)
    assert len(_rows(db)) == 1


@pytest.mark.parametrize("other", [
    dict(content="different text"),     # never lose a message
    dict(from_id="!0badf00d"),          # another sender's id
    dict(network="mqtt"),               # another network's id space
    dict(packet_id=PID + 1),
])
def test_a_different_message_is_never_merged(db, other):
    _store()
    _store(**other)
    assert len(_rows(db)) == 2


def test_rows_without_a_packet_id_are_never_merged(db):
    _store(packet_id=None)
    _store(packet_id=None)
    assert len(_rows(db)) == 2


def test_outgoing_rows_are_untouched(db):
    """from_id 'local' = this box's own sends; their ids are not RX evidence."""
    for _ in range(2):
        r = messaging_mod.store_outgoing("hi", "meshtastic", "!b03da894",
                                         channel=0, packet_id=PID)
        assert r.success, r.message
    assert len(_rows(db, "from_id = 'local'")) == 2


def _age_all(path, seconds):
    c = sqlite3.connect(path)
    c.execute("UPDATE messages SET timestamp = datetime('now', ?)",
              (f"{-seconds} seconds",))
    c.commit()
    c.close()


def test_the_same_id_and_text_outside_the_window_is_a_new_message(db):
    """r2 IMPORTANT: a rebooted node reuses an id. The inbox shows a copy
    past JOIN_AFTER_S as its own message — so the store must KEEP it."""
    _store(snr=1.0, rssi=-100)
    _age_all(db, JOIN_AFTER_S + 60)
    _store(snr=2.0, rssi=-90)
    rows = _rows(db)
    assert len(rows) == 2
    assert rows[1][4:6] == (2.0, -90)    # the new one keeps its own signal


def test_a_copy_just_inside_the_window_merges(db):
    _store()
    _age_all(db, JOIN_AFTER_S - 60)
    _store(snr=3.0, rssi=-95)
    (row,) = _rows(db)
    assert row[4:6] == (3.0, -95)


def test_a_row_stamped_in_the_future_past_the_window_is_not_merged(db):
    """hfm #6: a Pi clock stepped back leaves rows 'in the future'. Distance
    is |Δ| — a far-future row is not the same packet either."""
    _store()
    _age_all(db, -(JOIN_AFTER_S + 60))
    _store()
    assert len(_rows(db)) == 2


def test_concurrent_writers_of_one_packet_leave_one_row(db):
    """Two processes' writers (bridge + listener) race: the lookup and the
    insert sit in ONE immediate transaction, never interleaved (hfm #8)."""
    _store(packet_id=PID + 7, content="warm")       # schema + marker first
    n = 8
    gate = threading.Barrier(n)
    errs = []

    def one(i):
        try:
            gate.wait(timeout=10)
            _store(snr=float(i), rssi=-90 - i)
        except Exception as e:      # noqa: BLE001 — reported below
            errs.append(e)
    ts = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=60)
    assert not errs
    assert len(_rows(db, f"packet_id = {PID}")) == 1


# ------------------------------------------------------------- the migration

def _old_store_with_dups(path, rows=None):
    """A store as the pre-fix writers left it: duplicates, no marker."""
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            network TEXT NOT NULL, from_id TEXT NOT NULL, to_id TEXT,
            content TEXT NOT NULL, channel INTEGER DEFAULT 0,
            is_dm BOOLEAN DEFAULT 1, snr REAL, rssi INTEGER,
            delivered BOOLEAN DEFAULT 0, packet_id INTEGER);
    """)
    ins = ("INSERT INTO messages (timestamp, network, from_id, content, snr, rssi, "
           "packet_id) VALUES (datetime('now', ?), ?, ?, ?, ?, ?, ?)")
    c.executemany(ins, rows if rows is not None else [
        ("-3000 seconds", "meshtastic", "!a1", "x", None, None, 11),  # pair
        ("-2990 seconds", "meshtastic", "!a1", "x", 4.0, -90, 11),
        ("-3000 seconds", "meshtastic", "!a2", "y", None, None, 22),  # triple
        ("-2999 seconds", "meshtastic", "!a2", "y", 2.0, None, 22),
        ("-2980 seconds", "meshtastic", "!a2", "y", 9.0, -80, 22),
        ("-3000 seconds", "meshtastic", "!a3", "z", None, None, 33),  # other text
        ("-3000 seconds", "meshtastic", "!a3", "zz", None, None, 33),
        ("-3000 seconds", "meshtastic", "!a4", "n", None, None, None),  # no id
        ("-3000 seconds", "meshtastic", "!a4", "n", None, None, None),
        ("-3000 seconds", "meshtastic", "local", "o", None, None, 44),  # own sends
        ("-3000 seconds", "meshtastic", "local", "o", None, None, 44),
        ("-90000 seconds", "meshtastic", "!a5", "r", 1.0, -99, 55),   # id reused
        ("-3000 seconds", "meshtastic", "!a5", "r", 7.0, -70, 55),    #  a day later
    ])
    c.commit()
    c.close()


def _migrate_by_a_writer():
    _store(from_id="!zz", content="trigger", packet_id=999)


def test_existing_duplicates_inside_the_window_merge_into_the_lowest_id(db):
    _old_store_with_dups(db)
    _migrate_by_a_writer()
    rows = _rows(db, "from_id != '!zz'")
    by = {(r[2], r[3]): r for r in rows}
    assert len(rows) == 10                      # 13 - 1 (pair) - 2 (triple)
    assert by[("!a1", "x")][0] == 1 and by[("!a1", "x")][4:6] == (4.0, -90)
    # the pair from the earliest copy that has either — never mixed
    assert by[("!a2", "y")][0] == 3 and by[("!a2", "y")][4:6] == (2.0, None)
    assert len(_rows(db, "from_id = '!a3'")) == 2
    assert len(_rows(db, "from_id = '!a4'")) == 2
    assert len(_rows(db, "from_id = 'local'")) == 2
    # r2 IMPORTANT: a day apart = two messages the inbox shows — both kept
    assert [r[4:6] for r in _rows(db, "from_id = '!a5'")] == [(1.0, -99), (7.0, -70)]


def test_the_merge_compares_to_the_kept_row_never_transitively(db):
    """Copies at t, t+0.7W, t+1.4W: the middle one joins t; the last is
    1.4W from the kept row — its own message, even though it is 0.7W from
    the copy just merged away (a chain would swallow any stream of reuses)."""
    w = int(JOIN_AFTER_S)
    _old_store_with_dups(db, [
        (f"-{3 * w} seconds", "meshtastic", "!c", "t", None, None, 77),
        (f"-{3 * w - int(0.7 * w)} seconds", "meshtastic", "!c", "t", None, None, 77),
        (f"-{3 * w - int(1.4 * w)} seconds", "meshtastic", "!c", "t", None, None, 77),
    ])
    _migrate_by_a_writer()
    assert [r[0] for r in _rows(db, "from_id = '!c'")] == [1, 3]


def test_the_merge_is_backed_up_first_once_and_private(db):
    _old_store_with_dups(db)
    _migrate_by_a_writer()
    (bk,) = _backups(db)
    c = sqlite3.connect(bk)
    assert c.execute("SELECT count(*) FROM messages").fetchone()[0] == 13
    c.close()
    assert stat.S_IMODE(os.stat(bk).st_mode) == 0o600     # r2 nit 10
    _migrate_by_a_writer()                      # marker: no second pass
    assert len(_backups(db)) == 1


def test_a_store_without_duplicates_gets_no_backup_but_is_marked(db):
    _store()
    assert not _backups(db)
    c = sqlite3.connect(db)
    assert c.execute("SELECT 1 FROM messages_meta WHERE key = ?",
                     (rxd.MARKER,)).fetchone()
    c.close()


def test_a_reader_never_migrates(db):
    """r2 nit 9: get_messages under a sudo TUI merged + wrote a root-owned
    copy. Only writers migrate."""
    _old_store_with_dups(db)
    messaging_mod.get_messages(limit=50)
    messaging_mod._init_db().close()
    assert not _backups(db)
    assert len(_rows(db)) == 13


def test_a_process_that_does_not_own_the_store_never_migrates(db, monkeypatch):
    """r2 nit 9: euid 0 writing a user's store would leave a root-owned copy
    the user cannot prune. Writes go on; the owner's writer migrates."""
    _old_store_with_dups(db)
    monkeypatch.setattr(rxd, "_euid", lambda: os.stat(db).st_uid + 1)
    _migrate_by_a_writer()
    assert not _backups(db)
    assert len(_rows(db)) == 14


def test_a_failed_backup_never_stops_writes_and_leaves_no_partial_copy(
        db, monkeypatch, caplog):
    """Review r1 + r2 nit 5: a full SD card must not stop receives, and a
    failed copy is unlinked (one 0-byte file per retry filled the dir)."""
    _old_store_with_dups(db)
    real = rxd._vacuum_into
    calls = []

    def full_disk(src_path, target):
        calls.append(target)
        with open(target, "wb") as f:      # the engine began writing
            f.write(b"")
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(rxd, "_vacuum_into", full_disk)
    with caplog.at_level("ERROR", logger=rxd.logger.name):
        mid = _store(from_id="!a9", content="q", packet_id=99)
    assert mid
    assert "merge FAILED" in caplog.text
    assert not _backups(db)                     # the partial copy is gone
    assert len(_rows(db)) == 14                 # 13 untouched + the new row
    _store(from_id="!a8", content="q2", packet_id=98)
    assert len(calls) == 1                      # no retry inside the hour
    monkeypatch.setattr(rxd, "_vacuum_into", real)


def test_the_retry_backoff_is_per_store_not_per_process(db, tmp_path, monkeypatch):
    """r2 nit 7: one store's failure must not hold another store's merge."""
    monkeypatch.setattr(rxd, "_retry_at", {str(db): float("inf")})
    other = tmp_path / "other" / "messages.db"
    other.parent.mkdir()
    _old_store_with_dups(other)
    monkeypatch.setattr(messaging_mod, "_get_db_path", lambda: other)
    _migrate_by_a_writer()
    assert len(_backups(other)) == 1


def test_the_backup_never_overwrites_an_existing_file(db, monkeypatch):
    """Measured 12-14: SQLite 3.46 VACUUM INTO silently OVERWROTE an existing
    non-empty file. The copy is created O_EXCL; a taken name = no merge."""
    _old_store_with_dups(db)
    victim = db.parent / "victim"
    victim.write_text("keep me")
    monkeypatch.setattr(rxd, "backup_path", lambda p: victim)
    _store(from_id="!a9", content="q", packet_id=99)
    assert victim.read_text() == "keep me"
    assert len(_rows(db)) == 14                 # not merged without a backup


def test_copy_names_differ_within_one_second_and_one_pid(db):
    """r2 nit 6: same-second same-pid threads collided on the name."""
    assert rxd.backup_path(db) != rxd.backup_path(db)


def test_old_sqlite_skips_the_migration_but_still_merges_new_writes(db, monkeypatch):
    monkeypatch.setattr(rxd, "SQLITE_OK", False)
    _old_store_with_dups(db)
    _store()
    _store()
    assert len(_rows(db, f"packet_id = {PID}")) == 1
    assert not _backups(db)


# ------------------------------------------------------------- copies' life

def _plant_copies(db):
    import time as _t
    old = db.parent / f"{db.name}{rxd.BACKUP_PREFIX}20250101T000000-1-1-1"
    new = db.parent / f"{db.name}{rxd.BACKUP_PREFIX}20261214T000000-2-2-2"
    for p in (old, new):
        p.write_text("x")
    now = _t.time()
    os.utime(old, (now - 31 * 86400, now - 31 * 86400))
    return old, new, now


def test_auto_prune_keeps_a_copy_at_most_a_week(db):
    """r3 nit 1: a copy holds text up to the retention old AT COPY TIME — so
    it lives a short fixed time, never a full retention past its newest."""
    import time as _t
    _store()
    old, new, now = _plant_copies(db)
    week = db.parent / f"{db.name}{rxd.BACKUP_PREFIX}20261201T000000-3-3-3"
    week.write_text("x")
    os.utime(week, (now - (rxd.COPY_KEEP_DAYS + 1) * 86400,) * 2)
    messaging_mod._last_message_prune_ts = 0.0
    messaging_mod._maybe_prune_messages(now=now)
    assert not old.exists() and not week.exists() and new.exists()


def test_any_clear_takes_every_copy(db):
    """r2 nit 10 + r3 nit 1: clearing messages left their text alive in the
    copies (a 3-day-old message cleared at 1 day survived in a copy)."""
    _store()
    old, new, _ = _plant_copies(db)
    assert messaging_mod.clear_messages(older_than_days=30).success
    assert not old.exists() and not new.exists()


# --------------------------------------- r3 IMPORTANT: the recipient decides

DM_TO = "!0000beef"


def _dest(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT id, to_id, channel, is_dm, snr FROM messages "
                         "WHERE from_id != 'local' ORDER BY id").fetchall()
    finally:
        c.close()


def test_an_unknown_recipient_copy_adopts_the_dm_it_pairs_with(db):
    """The listener's default-key /e/ leg files to_id='' ch 0; landing first
    it absorbed the gateway's DM copy and filed a DM under channel 0."""
    _store(to_id="", channel=0)
    _store(to_id=DM_TO, channel=0, snr=4.0, rssi=-90)
    (row,) = _dest(db)
    assert row[1:4] == (DM_TO, 0, 1) and row[4] == 4.0


def test_an_unknown_recipient_copy_adopts_the_broadcast_channel(db):
    _store(to_id="", channel=0)
    _store(to_id=None, channel=2)
    (row,) = _dest(db)
    assert row[1:4] == (None, 2, 0)


def test_a_known_recipient_is_never_overwritten_by_an_unknown_copy(db):
    _store(to_id=DM_TO, channel=0)
    _store(to_id="", channel=0, snr=1.0)
    (row,) = _dest(db)
    assert row[1:4] == (DM_TO, 0, 1)


@pytest.mark.parametrize("a, b", [
    ((DM_TO, 0), (None, 0)),            # a DM and a broadcast: two packets' worth
    ((None, 0), (None, 2)),             # two channels
    (("!00000001", 0), ("!00000002", 0)),
])
def test_two_known_different_recipients_are_never_merged(db, a, b):
    _store(to_id=a[0], channel=a[1])
    _store(to_id=b[0], channel=b[1])
    assert len(_dest(db)) == 2


def test_the_migration_keeps_the_recipient_of_the_real_copy(db):
    """Reviewer r3's mig case: the '' copy holds the LOWER id."""
    _old_store_with_dups(db, [])
    c = sqlite3.connect(db)
    ins = ("INSERT INTO messages (timestamp, network, from_id, to_id, content, "
           "channel, is_dm, snr, rssi, packet_id) VALUES "
           "(datetime('now', ?), 'meshtastic', '!a1', ?, ?, ?, ?, ?, ?, ?)")
    c.executemany(ins, [
        ("-100 seconds", "", "dm", 0, 1, 4.0, -90, 11),
        ("-99 seconds", DM_TO, "dm", 0, 1, None, None, 11),
        ("-100 seconds", "", "bc", 0, 1, None, None, 22),
        ("-99 seconds", None, "bc", 2, 0, 5.0, -80, 22),
    ])
    c.commit()
    c.close()
    _migrate_by_a_writer()
    rows = {r[0]: r[1:] for r in _dest(db) if r[0] in (1, 2, 3, 4)}
    assert rows == {1: (DM_TO, 0, 1, 4.0), 3: (None, 2, 0, 5.0)}


def test_the_migration_never_gives_one_row_two_recipients(db):
    """'' then DM then broadcast: '' adopts the DM; the broadcast is judged
    against the row's EFFECTIVE recipient (the DM) and stays its own row."""
    _old_store_with_dups(db, [
        ("-100 seconds", "meshtastic", "!a1", "m", None, None, 11),
    ])
    c = sqlite3.connect(db)
    c.execute("UPDATE messages SET to_id = ''")
    ins = ("INSERT INTO messages (timestamp, network, from_id, to_id, content, "
           "channel, is_dm, packet_id) VALUES (datetime('now', ?), 'meshtastic', "
           "'!a1', ?, 'm', ?, ?, 11)")
    c.executemany(ins, [("-99 seconds", DM_TO, 0, 1), ("-98 seconds", None, 0, 0)])
    c.commit()
    c.close()
    _migrate_by_a_writer()
    assert [r[:4] for r in _dest(db) if r[0] <= 3] == [(1, DM_TO, 0, 1), (3, None, 0, 0)]


def test_a_merge_failing_after_the_copy_leaves_no_copy(db, monkeypatch, caplog):
    """r3 nit 3: each hourly retry in each process would add a full copy."""
    _old_store_with_dups(db)

    def bad_plan(conn):
        return [2], {1: {"not_a_column": 1}, 3: {"snr": object()}}
    monkeypatch.setattr(rxd, "_plan", bad_plan)
    with caplog.at_level("ERROR", logger=rxd.logger.name):
        _migrate_by_a_writer()
    assert "merge FAILED" in caplog.text
    assert not _backups(db)
    assert len(_rows(db)) == 14


def test_a_foreign_owner_skip_is_said_once(db, monkeypatch, caplog):
    """r3 nit 2: a silent skip on every store is blindness."""
    _old_store_with_dups(db)
    monkeypatch.setattr(rxd, "_euid", lambda: os.stat(db).st_uid + 1)
    monkeypatch.setattr(rxd, "_said_foreign", set())
    with caplog.at_level("WARNING", logger=rxd.logger.name):
        _migrate_by_a_writer()
        _store(from_id="!y", content="again", packet_id=5)
    assert caplog.text.count("not merging received duplicates") == 1
