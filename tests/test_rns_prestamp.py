"""scripts/rns_prestamp.py: which addresses get a stamp before the RNS 1.6 roll.

The stamping itself is RNS's and needs RNS 1.6 (drilled against stock 1.6.2,
2026-12-29). Pinned here: what the tool chooses, and that it never reports
success when it could not look.
"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location("rns_prestamp", ROOT / "scripts" / "rns_prestamp.py")
ps = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ps)


def _addr(name, ident):
    return f"{ident}:{name}".encode()


def _row(path, app="lab-echo", copy=False):
    return {"path": path, "app": app, "copy": copy, "lxmf_delivery": _addr("lxmf.delivery", path).hex()}


ROWS = [_row("echo"), _row("echo"), _row("backup", copy=True), _row("broken")]


def _cands():
    return ps.candidates(ROWS, lambda p: None if p == "broken" else p, _addr)


def test_each_address_once_and_no_backups_or_unreadable_keys():
    cands = _cands()
    assert [c[1] for c in cands] == list(ps.NAMES)
    assert {c[2] for c in cands} == {"echo"}


def test_the_address_book_decides():
    cands, heard = _cands(), {b"echo:lxmf.delivery"}
    todo, left = ps.plan(cands, heard, False)
    assert [c[1] for c in todo] == ["lxmf.delivery"]
    assert len(left) == len(ps.NAMES) - 1
    assert ps.plan(cands, heard, True) == (cands, [])
    assert ps.plan(cands, set(), False)[0] == []      # read, and empty: not "all"


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A box whose RNS can stamp; `made` decides what each attempt returns."""
    storage = tmp_path / "rns" / "storage"
    storage.mkdir(parents=True)
    rns = SimpleNamespace(
        __version__="test", Reticulum=SimpleNamespace(storagepath=None),
        Transport=SimpleNamespace(DESTINATION_VALUE=25.0),
        Identity=SimpleNamespace(from_file=lambda p: p),
        Destination=SimpleNamespace(hash_from_name_and_identity=_addr))
    b = SimpleNamespace(rns=rns, rows=ROWS[:1], heard={b"echo:lxmf.delivery"}, made="made", calls=[],
                        argv=["--storage", str(storage), "--home", str(tmp_path)])
    monkeypatch.setattr(ps, "load_rns", lambda d: b.rns)
    monkeypatch.setattr(ps, "_census", lambda: SimpleNamespace(
        scan=lambda home: b.rows, scan_system=lambda roots: [], scan_capped=lambda root: [],
        _walk=lambda root: ([], [], [], []), COPY_HINTS=()))
    monkeypatch.setattr(ps, "heard_addresses", lambda r, s: b.heard)
    (storage / "stamps").mkdir()

    def stamp_one(r, h, n, i):
        b.calls.append(n)
        if b.made:
            (storage / "stamps" / f"{h.hex()}.dstamp").write_bytes(b"stamp")
        return b.made

    monkeypatch.setattr(ps, "stamp_one", stamp_one)
    return b


def test_plan_makes_nothing_and_apply_stamps_only_the_heard_one(box):
    assert ps.main(box.argv) == 0
    assert box.calls == []
    assert ps.main(box.argv + ["--apply"]) == 0
    assert box.calls == ["lxmf.delivery"]


def test_nomadnet_is_stamped_though_never_heard(box, capsys):
    """The address book of a box where it had run for days did not hold its
    message address (moc2, 2026-12-30)."""
    box.rows = [_row("echo"), _row("nn", "NomadNet"), _row("nn-old", "NomadNet", copy=True)]
    assert ps.main(box.argv + ["--apply"]) == 0
    out = capsys.readouterr().out
    assert box.calls == ["lxmf.delivery"] * 2        # not its node address: that one must be heard
    said = [x for x in out.splitlines() if "not heard: chosen" in x]
    assert len(said) == 1 and _addr("lxmf.delivery", "nn").hex() in said[0]     # says why it chose it
    assert ps.starts_only(box.rows[2:]) == set()     # a backup's address is not live
    box.heard.add(_addr("lxmf.delivery", "nn"))
    for heard_or_all in ([], ["--all"]):
        assert ps.main(box.argv + heard_or_all) == 0
        assert "not heard: chosen" not in capsys.readouterr().out
        box.heard.discard(_addr("lxmf.delivery", "nn"))


def test_nomadnet_alone_does_not_hide_an_address_book_without_us(box, capsys):
    """Its stamp is made, but nothing else could be judged: not a success."""
    box.rows, box.heard = [_row("echo"), _row("nn", "NomadNet")], set()
    assert ps.main(box.argv + ["--apply"]) == 2
    assert box.calls == ["lxmf.delivery"]
    assert "UNKNOWN: the address book has none" in capsys.readouterr().out
    assert ps.main(box.argv + ["--all"]) == 0        # everything is planned: nothing left to judge


@pytest.mark.parametrize("folder", [".nomadnetwork", ".config/nomadnetwork"])
def test_the_census_names_nomadnet(folder):
    assert ps._census()._app(f"{folder}/storage/identity") == ps.STARTS_ONLY_APP
    assert ps._census()._app(".config/sideband/nomadnetwork_peer_identity") == "Sideband"


def test_our_own_programs_find_the_stamp(box, tmp_path, monkeypatch):
    """They look in lasting_stamp_dir(), not in <storage>."""
    spec = importlib.util.spec_from_file_location("real_paths", ROOT / "src" / "utils" / "paths.py")
    paths = importlib.util.module_from_spec(spec)          # conftest redirects the shared one
    spec.loader.exec_module(paths)
    monkeypatch.setattr(paths, "get_real_user_home", lambda: tmp_path)
    keep = paths.ReticulumPaths.lasting_stamp_dir()
    keep.parent.mkdir(parents=True)
    assert ps.main(box.argv + ["--apply"]) == 0
    assert [f.read_bytes() for f in keep.iterdir()] == [b"stamp"]
    assert not (tmp_path / ".config" / "meshanchor").exists()    # an app not on this box
    (tmp_path / ".config" / "meshanchor").mkdir()
    (tmp_path / ".config" / "meshanchor" / "rns_stamps").write_text("in the way")
    assert ps.main(box.argv + ["--apply"]) == 1


def test_a_stamp_that_could_not_be_made_is_a_failure(box):
    box.made = ""
    assert ps.main(box.argv + ["--apply"]) == 1


@pytest.mark.parametrize("change", [
    {"rns": None},            # RNS older than 1.6
    {"rows": []},             # no identity found
    {"heard": set()},         # nothing of ours in the address book
    {"heard": None},          # address book unreadable
])
def test_could_not_look_is_never_success(box, change):
    for k, v in change.items():
        setattr(box, k, v)
    assert ps.main(box.argv + ["--apply"]) == 2
    assert box.calls == []


def test_refuses_another_users_storage(box, monkeypatch):
    monkeypatch.setattr(ps.os, "geteuid", lambda: 10 ** 6)
    assert ps.main(box.argv + ["--apply"]) == 2
    assert box.calls == []


def _key(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"k" * 64)
    return path


@pytest.mark.parametrize("hide", ["unreadable key", "link into .cache", "link out", "link to /", "file link"])
def test_an_identity_we_did_not_read_is_blind(hide, tmp_path):
    """The REAL census walk. Each case once reported success (review 2026-12-29)."""
    census, home = ps._census(), tmp_path / "my-backup" / "home"     # a copy word ABOVE home
    good, nn = _key(home / "a" / "identity"), home / ".nomadnetwork"
    if hide == "unreadable key":
        _key(nn / "storage" / "identity")               # found by the walk, never loaded
    elif hide == "link into .cache":
        _key(home / ".cache" / "nn" / "identity")
        nn.symlink_to(home / ".cache" / "nn")
    elif hide == "link out":
        _key(tmp_path / "out" / "identity")
        nn.symlink_to(tmp_path / "out")
    elif hide == "link to /":
        nn.symlink_to("/")                              # not walked: too big
    else:
        nn.mkdir()
        (nn / "identity").symlink_to(_key(home / "keys" / "nn.key"))
    assert len(ps.blind_spots(census, [home], [str(good)])) == 1


def test_links_to_what_was_read_are_not_blind(tmp_path):
    census, home = ps._census(), tmp_path / "home"
    good = _key(home / "a" / "identity")
    (home / "again").symlink_to(home / "a")
    (home / "loop").symlink_to(home)
    (home / "identity").symlink_to(good)
    _key(home / "backup" / "identity")
    (tmp_path / "pulse").mkdir()
    (home / "abc-runtime").symlink_to(tmp_path / "pulse")      # leads out, hides nothing
    assert ps.blind_spots(census, [home], [str(good)]) == []


def test_blind_is_never_success_but_stamps_what_it_can(box, monkeypatch, capsys):
    monkeypatch.setattr(ps, "blind_spots", lambda *a: ["/x/.lxmd (unreadable folder)"])
    assert ps.main(box.argv + ["--apply"]) == 2
    assert "BLIND: /x/.lxmd" in capsys.readouterr().out
    assert box.calls == ["lxmf.delivery"]
