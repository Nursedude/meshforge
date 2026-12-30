#!/usr/bin/env python3
"""rns_prestamp.py: make this box's announce stamps BEFORE rnsd moves to RNS 1.6.

From RNS 1.6 a node is not heard until each of its addresses has a stamp, a
proof of work that takes minutes on a Pi. Made ahead of time, while the old
rnsd still runs, the restart costs no silence.

First the commit whose requirements/rns.txt pins RNS 1.6 must be on the box. Then:

    pip install --target /tmp/rns-new --no-deps -r requirements/rns.txt
    python3 scripts/rns_prestamp.py --rns-dir /tmp/rns-new            # shows the plan
    python3 scripts/rns_prestamp.py --rns-dir /tmp/rns-new --apply    # makes them

(In /tmp, not /var/tmp: fork_roll_install.py stops at an RNS it cannot place.)

Run it as the user that owns the storage directory. It never starts
Reticulum, touches a radio or contacts rnsd; it adds files under
<storage>/stamps and in ~/.config/<app>/rns_stamps, where our own programs
look (utils.rns_init), and changes nothing else. RNS checks every stamp again
when it loads it. A stamp already there and good enough is kept.

Which addresses: every live identity file (lxmf_identity_census.py) under the
names in NAMES, if this box's own address book has heard it announce, and
NomadNet's message address always: the book of a box where it had run for days
did not hold it (moc2, 2026-12-30). NomadNet is known by its folder
under the home directory; one in /etc/nomadnetwork is not searched. Not
heard = left out, and live message addresses among them are named (--all
includes everything). An unreadable address book stops it: --all would then
mean hours of work on a Pi. A place that may hold an identity it has not
read is printed as BLIND.

Exit: 0 = every planned stamp is there (or the plan was shown and nothing is UNKNOWN);
      1 = a stamp could not be made or saved; 2 = UNKNOWN, could not look
      (also when a folder was BLIND, or the address book has none of this
      box's addresses: the stamps that could be made are made).
"""
import argparse
import importlib.util
import os
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
STORAGE = Path("/etc/reticulum/storage")
# Everything RNS, LXMF and NomadNet announce under. The address book decides
# which of these a given identity really uses.
NAMES = ("lxmf.delivery", "lxmf.propagation", "nomadnetwork.node",
         "rnstransport.probe", "rnstransport.remote.management",
         "rnstransport.info.blackhole", "rnstransport.discovery.interface",
         "meshforge.linktest")
# ~/.config/<app>/rns_stamps = each repo's ReticulumPaths.lasting_stamp_dir().
APPS = ("meshforge", "meshanchor")
# The census's word for a program whose lxmf.delivery address may be missing from
# the book though it is in use, so "not heard" says nothing about it.
STARTS_ONLY_APP = "NomadNet"


def _census():
    spec = importlib.util.spec_from_file_location(
        "lxmf_identity_census", ROOT / "scripts" / "lxmf_identity_census.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_rns(rns_dir: Optional[Path]):
    """The RNS to stamp with, or None when it is too old to make stamps."""
    if rns_dir is not None:
        if not (rns_dir / "RNS" / "__init__.py").is_file():
            raise FileNotFoundError(f"no RNS package in {rns_dir}")
        sys.path.insert(0, str(rns_dir))
    import RNS
    if rns_dir is not None and rns_dir.resolve() not in Path(RNS.__file__).resolve().parents:
        raise ImportError(f"RNS came from {RNS.__file__}, not from {rns_dir}")
    try:
        import RNS.Stamps  # noqa: F401  (1.6 and later)
    except ImportError:
        return None
    return RNS


def heard_addresses(rns, storage: Path) -> Optional[Set[bytes]]:
    """Addresses this box's address book holds. None = could not read it."""
    try:
        new, old = storage / "known_destinations.db", storage / "known_destinations"
        if new.is_file():
            from RNS.Storage import KnownDestinationsStore
            store = KnownDestinationsStore(str(new), read_only=True)
            try:
                return {h for h, _ in store.load_all()}
            finally:
                store.close()
        import RNS.vendor.umsgpack as umsgpack
        with open(old, "rb") as f:
            return set(umsgpack.load(f))
    except Exception as e:  # noqa: BLE001 (any failure means: could not look)
        print(f"address book in {storage} not readable ({type(e).__name__}: {e})")
        return None


def candidates(rows: Iterable[dict], load: Callable, address: Callable) -> List[Tuple[bytes, str, str, object]]:
    """(address, name, path, identity) for every live identity, once per address."""
    seen, out = set(), []
    for row in rows:
        if row["copy"]:
            continue
        ident = load(row["path"])
        if ident is None:
            continue
        for name in NAMES:
            h = address(name, ident)
            if h not in seen:
                seen.add(h)
                out.append((h, name, row["path"], ident))
    return out


def starts_only(rows: Iterable[dict]) -> Set[bytes]:
    """Message addresses to stamp whether or not they were heard."""
    return {bytes.fromhex(r["lxmf_delivery"]) for r in rows
            if r["app"] == STARTS_ONLY_APP and not r["copy"]}


def blind_spots(census, roots: Iterable[Path], read: Iterable[str]) -> List[str]:
    """Every place that may hold an identity we have not READ.

    `read` = the files the census loaded. Asking "is it inside a folder we
    search?" was wrong twice: the census skips folders such as .cache, and
    drops a key file it cannot open.
    """
    roots = [Path(r) for r in roots if Path(r).exists()]
    tops = {r.resolve() for r in roots}
    read = {os.path.realpath(p) for p in read}
    out, seen = [], set()

    def look(place: Path) -> None:
        found, blind, _, links = census._walk(place)
        out.extend(f"{d} (unreadable folder)" for d in blind)
        for f in found:
            if os.path.realpath(f) not in read and not any(
                    c in os.path.relpath(f, place).lower() for c in census.COPY_HINTS):
                out.append(f"{f} (identity file not readable, or in a folder not searched)")
        for link in links:
            real = Path(os.path.realpath(link))
            if str(real) in read or real in seen:
                continue
            seen.add(real)
            if real in tops:
                continue
            # Look where it leads. Not into a folder that CONTAINS a searched
            # one ("/", "/home"): that walk could take minutes.
            if real.is_dir() and not any(real in t.parents for t in tops):
                look(real)
            else:
                out.append(f"{link} (link to {real})")

    for root in roots:
        look(root)
    return sorted(set(out))


def plan(cands, heard: Set[bytes], everything: bool):
    """(to stamp, left out)."""
    if everything:
        return list(cands), []
    return [c for c in cands if c[0] in heard], [c for c in cands if c[0] not in heard]


def stamp_one(rns, h: bytes, name: str, ident) -> str:
    """'kept', 'made', or '' when it could not be made and read back."""
    from RNS.Stamps import generate_stamp, load_destination_stamp, store_destination_stamp
    value = rns.Transport.DESTINATION_VALUE
    name_hash = rns.Identity.full_hash(name.encode())[:rns.Identity.NAME_HASH_LENGTH // 8]
    material = h + ident.get_public_key() + name_hash     # Destination.stamp_material()
    if load_destination_stamp(h, material, value) is not None:
        return "kept"
    stamp, got = generate_stamp(material, stamp_cost=value, expand_rounds=0,
                                size=rns.Identity.STAMPLENGTH)
    if stamp is None or not store_destination_stamp(h, stamp, got):
        return ""
    return "made" if load_destination_stamp(h, material, value) is not None else ""


def share(h: bytes, storage: Path, home: Path) -> List[str]:
    """Copy one stamp to each app's lasting folder; what went wrong, if anything.

    Our clients run RNS from a folder under /tmp and never look in <storage>.
    On moc5 the prepared stamps sat unused there (canary, 2026-12-29).
    """
    src, bad = storage / "stamps" / f"{h.hex()}.dstamp", []
    for app in APPS:
        if not (home / ".config" / app).is_dir():
            continue
        dst = home / ".config" / app / "rns_stamps" / src.name
        tmp = dst.with_name(f"{dst.name}.{os.getpid()}.tmp")
        try:
            dst.parent.mkdir(exist_ok=True)
            tmp.write_bytes(src.read_bytes())
            os.replace(tmp, dst)
        except OSError as e:
            tmp.unlink(missing_ok=True) if dst.parent.is_dir() else None
            bad.append(f"{dst}: {e}")
    return bad


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rns-dir", type=Path, help="folder holding the new RNS (default: the installed one)")
    ap.add_argument("--storage", type=Path, default=STORAGE, help=f"default {STORAGE}")
    ap.add_argument("--home", type=Path, help="where to look for identity files")
    ap.add_argument("--all", action="store_true", help="also addresses this box has not heard announce")
    ap.add_argument("--apply", action="store_true", help="make the stamps (default: show the plan)")
    a = ap.parse_args(argv)

    try:
        owner = a.storage.stat().st_uid
    except OSError as e:
        print(f"UNKNOWN: cannot look at {a.storage}: {e}")
        return 2
    if owner != os.geteuid():
        print(f"UNKNOWN: {a.storage} belongs to uid {owner}, this is uid {os.geteuid()}. "
              "Run it as the owner, or RNS cannot use the files.")
        return 2
    try:
        rns = load_rns(a.rns_dir)
    except (ImportError, OSError) as e:
        print(f"UNKNOWN: cannot load RNS: {e}")
        return 2
    if rns is None:
        print("UNKNOWN: this RNS is older than 1.6 and makes no stamps. Point --rns-dir at the new one.")
        return 2
    rns.Reticulum.storagepath = str(a.storage)

    if a.home is None:
        sys.path.insert(0, str(ROOT / "src"))
        from utils.paths import get_real_user_home
        a.home = get_real_user_home()
    census = _census()
    rows = census.scan(a.home) + census.scan_system([a.storage.parent])
    if not rows:
        print(f"UNKNOWN: no identity file found under {a.home} or {a.storage.parent}")
        return 2
    blind = blind_spots(census, [a.home, a.storage.parent], [x["path"] for x in rows])
    heard = heard_addresses(rns, a.storage)
    if heard is None and not a.all:
        print("UNKNOWN: cannot tell which addresses announce. --all makes a stamp for every one.")
        return 2
    cands = candidates(rows, lambda p: rns.Identity.from_file(p),
                       rns.Destination.hash_from_name_and_identity)
    forced = starts_only(rows) - (heard or set())
    todo, left = plan(cands, (heard or set()) | forced, a.all)
    # A book with none of our addresses cannot say what else announces.
    unjudged = not a.all and not any(c[0] in heard for c in cands)
    print(f"RNS {rns.__version__}, value {rns.Transport.DESTINATION_VALUE:g}: "
          f"{len(todo)} address(es) to stamp, {len(left)} not heard announcing and left out")
    for h, name, path, _ in left:
        if name == "lxmf.delivery" and "transport_identity" not in path:
            print(f"  left out {h.hex()} {name}  {path}")
    deep = sum(len(census.scan_capped(r)) for r in (a.home, a.storage.parent) if r.exists())
    if deep:
        print(f"  not searched: {deep} folder(s) nested too deep for an app's own identity")
    for b in blind:
        print(f"  BLIND: {b}")
    if not todo:
        print("UNKNOWN: nothing to stamp. The address book has none of this box's addresses; try --all.")
        return 2

    apps = [x for x in APPS if (a.home / ".config" / x).is_dir()]
    print(f"  copied for the programs of: {', '.join(apps) or 'none, no app folder in ' + str(a.home / '.config')}")
    bad = 0
    for h, name, path, ident in todo:
        why = "  (not heard: chosen because it is NomadNet's)" if h in forced and not a.all else ""
        if not a.apply:
            print(f"  would stamp {h.hex()} {name}  {path}{why}")
            continue
        t = time.monotonic()
        did = stamp_one(rns, h, name, ident)
        lost = share(h, a.storage, a.home) if did else []
        bad += not did or bool(lost)
        print(f"  {did or 'FAILED'} {h.hex()} {name}  {time.monotonic() - t:.0f} s{why}", flush=True)
        for x in lost:
            print(f"  FAILED to copy to {x}")
    if unjudged and todo:
        print("UNKNOWN: the address book has none of this box's addresses, so only NomadNet's "
              "message address was chosen. For the rest try --all.")
    if not a.apply:
        print("plan only; add --apply")
    return 1 if bad else 2 if blind or unjudged else 0


if __name__ == "__main__":
    sys.exit(main())
