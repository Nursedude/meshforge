"""SQLite integrity check — tri-state per DB: ok / damaged / unobservable.

Why (2026-12-20): the SQLite WAL-reset race (Debian #1158465; the fleet's
3.46.1-7+deb13u2 is unfixed) needs more than one connection writing one WAL
DB, and the 12-20 survey measured two that have that shape (messages.db,
delivery_counters.db). Nobody was checking. A DB nobody checks is UNKNOWN,
not healthy.

Contract:
  * ``ok``           — ``PRAGMA integrity_check`` ran on THAT file and returned
                       the single row "ok".
  * ``damaged``      — integrity_check returned anything else, or SQLite said
                       CORRUPT (or NOTADB on a DB the inventory names). A real
                       finding.
  * ``unobservable`` — the check could not run or could not be trusted
                       (locked, busy, permission, I/O error, timeout, foreign
                       owner, unreadable dir, symlink, empty file, an
                       unexpected error). NEVER ok, NEVER damaged
                       (honest_failure_modes #1/#2).

integrity_check, NOT quick_check (Fable r1 #1): quick_check does not cross-
check indexes against tables, and the stale page a WAL-reset leaves read a
false "ok" in 2 of 4 drilled cases. integrity_check costs more; the per-DB
timeout bounds it and an overrun reads unobservable, never ok.

Read-only, but not side-effect-free — measured 12-20 on 3.46.1: a ``mode=ro``
open of a WAL DB whose -wal/-shm are absent CREATES both, owned by the
checker, and leaves them. So the checker refuses any DB it does not own
(-> unobservable "owner"): never a root-owned -shm beside the operator's DB.
Accepted cost (Fable r3 #5, measured): those leftover sidecars make the NEXT
``connect_tuned`` writer of an at-rest DB read the -shm as "shared" and run
that one connection at synchronous=FULL (its close removes the sidecars).
One extra-durable connection per at-rest DB per honest_status run — safe
direction, stated rather than hidden. PersistentConnection sets its own.
Accepted cost (Fable r4 nit, measured on scratch): on a ROLLBACK-journal DB
the check holds a SHARED lock for its whole run, so a writer with a short
busy_timeout can get "database is locked" (up to --timeout, 30 s in the
leg). Every DB through connect_tuned is WAL (readers never block writers);
the walk also finds un-inventoried DBs whose mode is not known.
Under a WALKED root it never opens a COPY — a DB name with a non-DB tail
(``*.db.bak…``, ``*.db.quarantined-…``): listed, not checked (Fable r1 #9).
Precisely (r5 #2/#3): a name that still ENDS like a DB (``x.db.bak.db``) is a
DB and IS checked; a dir named like a copy is not walked and reads BLIND; a
path given explicitly as a root is always opened — it was asked for.
Known limit (r5 #8, measured): a WAL with a corrupt frame checksum reads ok —
SQLite recovery silently drops that frame and everything after it, so the
committed tail is lost without any error integrity_check can see.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import quote

from utils.db_helpers import connect_tuned


@dataclass(frozen=True)
class DBResult:
    path: str
    state: str            # ok | damaged | unobservable
    detail: str = ""


# Primary result codes (sqlite3.h). Classified by CODE, never by exception
# class: OperationalError (locked, busy, cantopen) SUBCLASSES DatabaseError, so
# `except DatabaseError -> damaged` would turn a lock into a corruption page.
_SQLITE_CORRUPT = 11
_SQLITE_NOTADB = 26
_SQLITE_INTERRUPT = 9
_SQLITE_HEADER_BYTES = 100
SUMMARY_VERSION = 3   # 3 (12-20): MeshAnchor dirs in scope + role — a v2 box saw MF dirs only
DEFAULT_TIMEOUT_S = 60.0
_PROGRESS_EVERY = 1000      # VM instructions between deadline checks


def _primary_code(exc: sqlite3.Error) -> int:
    return int(getattr(exc, "sqlite_errorcode", -1) or -1) & 0xFF


def _errname(exc: sqlite3.Error) -> str:
    return str(getattr(exc, "sqlite_errorname", "") or type(exc).__name__)


def _finite(x: float, default: float) -> float:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return default
    return max(0.0, x) if math.isfinite(x) else default


def _inventory_names() -> frozenset:
    """Basenames of the DBs of record (utils.db_inventory) — the names for
    which a missing SQLite header can only mean destruction."""
    try:
        from utils.db_inventory import INVENTORY
    except ImportError:
        return frozenset()
    names = set()
    for spec in INVENTORY:
        try:
            names.add(os.path.basename(str(spec.path_factory())))
        except (KeyError, OSError, RuntimeError, ValueError):
            continue        # env-relocated spec (message_queue) unresolved here
    names.add("message_queue.db")
    return frozenset(names)


def check_db(path: Union[str, Path], *, timeout_s: float = DEFAULT_TIMEOUT_S,
             checker_uid: Optional[int] = None,
             of_record: Optional[bool] = None) -> DBResult:
    """integrity_check one DB read-only. Never raises for a DB-level problem.

    ``of_record`` — is this a DB the inventory names (NOTADB -> damaged)?
    None = decide from the basename.
    """
    p = str(path)
    timeout_s = _finite(timeout_s, DEFAULT_TIMEOUT_S)
    uid = os.geteuid() if checker_uid is None else checker_uid
    try:
        st = os.stat(p)
        # The file OPENED must be the file STATTED (Fable r5 #1): os.stat
        # follows the kernel (`a/link/..` = the link target's parent) while a
        # lexical abspath does not — it checked a different file (false ok)
        # and the owner guard judged one file while another was opened. One
        # realpath, verified to be the same inode, feeds the URI.
        real = os.path.realpath(p)
        st_real = os.stat(real)
    except OSError as e:
        return DBResult(p, "unobservable", f"stat: {e.strerror or e}")
    if (st.st_dev, st.st_ino) != (st_real.st_dev, st_real.st_ino):
        return DBResult(p, "unobservable", "path resolved to a different file between stats — not opened")
    if st.st_uid != uid:
        # Refuse BEFORE opening: the open itself would create -wal/-shm
        # owned by us (module docstring).
        return DBResult(p, "unobservable",
                        f"owner uid {st.st_uid} != checker uid {uid} — not opened")
    if of_record is None:
        of_record = os.path.basename(p) in _inventory_names()
    # ONE size rule (Fable r1 #3 then r2 #3 — the same kind twice): SQLite
    # reads a 0- OR 1-byte file as an empty, healthy DB, so integrity_check
    # cannot be asked. Nothing below the 100-byte header can be a healthy DB.
    if st.st_size == 0:
        # An unwritten new file is no data; never ok, but not proof of loss.
        return DBResult(p, "unobservable", "empty file (0 bytes) — no data to check")
    if st.st_size < _SQLITE_HEADER_BYTES:
        if of_record:
            return DBResult(p, "damaged",
                            f"{st.st_size} bytes — smaller than a SQLite header (a DB of record)")
        return DBResult(p, "unobservable",
                        f"{st.st_size} bytes — smaller than a SQLite header (not in db_inventory)")
    deadline = time.monotonic() + timeout_s
    try:
        # Percent-quoted BYTES: an unquoted #/?/% truncates the path, DROPS
        # mode=ro and SQLite creates an empty sibling that reads "ok" (measured
        # 12-20); fsencode so a non-UTF-8 name cannot crash the scan (r1 #4).
        uri = "file:" + quote(os.fsencode(real)) + "?mode=ro"
        conn = connect_tuned(uri, uri=True, busy_timeout_seconds=timeout_s)
        try:
            conn.set_progress_handler(
                lambda: 1 if time.monotonic() >= deadline else 0, _PROGRESS_EVERY)
            rows = conn.execute("PRAGMA integrity_check(5)").fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        code = _primary_code(e)
        if code == _SQLITE_CORRUPT:
            return DBResult(p, "damaged", f"{_errname(e)}: {e}")
        if code == _SQLITE_NOTADB:
            if of_record:
                return DBResult(p, "damaged", f"{_errname(e)}: {e} (a DB of record)")
            return DBResult(p, "unobservable",
                            f"{_errname(e)}: no SQLite header — not a SQLite file, "
                            "or its header is destroyed (not in db_inventory)")
        if code == _SQLITE_INTERRUPT:
            return DBResult(p, "unobservable", f"timeout after {timeout_s:g}s")
        return DBResult(p, "unobservable", f"{_errname(e)}: {e}")
    except OSError as e:
        return DBResult(p, "unobservable", f"os: {e}")
    if [r[0] for r in rows] == ["ok"]:
        return DBResult(p, "ok")
    return DBResult(p, "damaged", "; ".join(str(r[0]) for r in rows[:5]))


# ── discovery ───────────────────────────────────────────────────────────────
# By WALK, not by utils.db_inventory: the 12-20 survey found live DBs the
# inventory does not list (mesh_bridge_queues/p2s.db, s2p.db). An inventory-
# driven checker is blind to exactly the DBs nobody remembered. What the walk
# CANNOT see is reported, never dropped (Fable r1 #2).

_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_SIDECARS = ("-wal", "-shm", "-journal")
_COPY_MARKERS = tuple(s + "." for s in _DB_SUFFIXES)   # messages.db.bak-…
DEFAULT_BUDGET_S = 240.0


def default_roots() -> List[Path]:
    """Every data dir fleet_roles.yaml declares for BOTH apps (incl.
    ~/.nomadnetwork and /opt/meshanchor; one
    declaration, hfm #5). The sister app's dirs are in scope (2026-12-20):
    meshanchor-server's "0 DBs verified" was 13 unchecked MeshAnchor DBs, all
    WAL (header bytes 18/19 = 2), so a reader never blocks their writers. A
    root that does not exist is silent (discover)."""
    from utils.fleet_foundation import meshanchor_data_roots, meshforge_data_roots
    from utils.paths import get_real_user_home
    h = get_real_user_home()
    roots = list(meshforge_data_roots(h)) + list(meshanchor_data_roots(h))
    mq = os.environ.get("MESHFORGE_MESSAGE_QUEUE_DB")
    if mq and Path(mq) not in roots:
        roots.append(Path(mq))
    return roots


# An ALLOWLIST, not a list of writers (Fable r6 #2: a writer list named only
# MeshForge's units while MeshAnchor dirs are in scope — `meshanchor-daemon`
# enabled by override was excused). Zero DBs is by design ONLY on a box whose
# EFFECTIVE declaration (role + honored service_overrides, provision_role's own
# effective_unit_state — ONE rule, hfm #5) runs nothing but these units —
# measured on lehua (field-node) 2026-12-20: these enabled, 0 DBs in any root.
# Any other unit not `absent`, any user timer, or anything unresolvable
# excuses nothing; a NEW unit defaults to "may write" (never to excused).
NON_DB_WRITER_UNITS = frozenset({"meshtasticd", "meshforge-backup.timer",
                                 "meshforge-wifi-guard.timer"})


def db_writer_declaration(read_status=None) -> Tuple[Optional[str], Optional[bool]]:
    """-> (role, no_db_writer). ``no_db_writer`` is True only when every unit
    the box effectively runs is in NON_DB_WRITER_UNITS; False when any other
    unit resolves to a non-absent state; None when undeclared/unreadable/
    unresolvable. Never raises: a label read must never cost the scan its
    verdict (Fable r3 #1). Under sudo it reads the SUDO_USER's home — the same
    home the scan walks, so it stays self-consistent (Fable r6 #1, accepted)."""
    try:
        if read_status is None:
            from utils.paths import get_real_user_home, get_real_username
            from utils.watchdog_probe_core import (_read_deployment_declaration_status,
                                                   deployment_declaration_path)
            user = get_real_username()
            # The declaration must be the one IN the home the scan walks — two
            # derivations (username vs HOME) disagreed under the house isolation
            # recipe and excused a box from another home's file (Fable r5 #2).
            want = os.path.realpath(Path(get_real_user_home()) / ".config" / "meshforge"
                                    / "deployment.json")
            got = deployment_declaration_path(user)
            if not got or os.path.realpath(got) != want:
                return None, None
            status, role, overrides = _read_deployment_declaration_status(user)
        else:
            status, role, overrides = read_status()
        if status != "declared":
            return None, None
        from utils.role_declaration import _MESHFORGE_ROOT, _load_provision_role
        mod = _load_provision_role(_MESHFORGE_ROOT)
        rdef = mod.resolve_role(mod.load_roles(mod.DEFAULT_ROLES_FILE), role)
        services = rdef["services"]
        if rdef.get("repo") != "meshforge" or not services:
            return role, None           # vacuous / another app's role: no evidence
        if any(st != "absent" for st in (rdef.get("user_timers") or {}).values()):
            return role, False          # a user timer may write a DB — not excused
        verdict = True
        for unit in sorted(set(services) | set(overrides or {})):
            st = mod.effective_unit_state(services, overrides, unit)
            if st not in mod.VALID_UNIT_STATES:
                return role, None       # unresolvable anywhere -> excuses nothing
            if st != "absent" and unit not in NON_DB_WRITER_UNITS:
                verdict = False
        return role, verdict
    except (Exception, SystemExit):  # noqa: BLE001 — unresolvable, never a
        # declaration. SystemExit too: provision_role sys.exit(2)s at import
        # without PyYAML, which killed the scan and its FAIL (Fable r5 #1).
        return None, None


def _name_kind(name: str) -> str:
    """THE one name rule (Fable r4 #1: a substring `.db.` test ran first and
    classed LIVE `nodes.db.sqlite` / `a.db.v2.db` as copies — never checked,
    still PASS). Case-insensitive. Order matters:
      sidecar — ``*-wal`` / ``*-shm`` / ``*-journal``: never a DB.
      db      — still ENDS like a DB (``.db``/``.sqlite``/``.sqlite3``).
      copy    — a DB name with a non-DB tail (``messages.db.bak-…``,
                ``….db.quarantined-…``): listed, never opened or walked.
      other   — not ours.
    """
    n = name.lower()
    if n.endswith(_SIDECARS):
        return "sidecar"
    if n.endswith(_DB_SUFFIXES):
        return "db"
    if any(m in n for m in _COPY_MARKERS):
        return "copy"
    return "other"


def _lstat_kind(path: str) -> Tuple[str, str]:
    """THE one classifier every discovery path goes through (Fable r1 #2, r2
    #4, r3 #1 — the same "silently dropped" kind THREE times, each time via a
    different ad-hoc isfile()/islink() branch that reads False on ANY stat
    error). One lstat -> (kind, why): reg | dir | link | other | missing | error.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "missing", "vanished"
    except OSError as e:
        return "error", f"stat: {e.strerror or e}"
    if stat.S_ISLNK(st.st_mode):
        return "link", "symlink — not followed"
    if stat.S_ISDIR(st.st_mode):
        return "dir", ""
    if stat.S_ISREG(st.st_mode):
        return "reg", ""
    return "other", "not a regular file"


def discover(roots: Iterable[Union[str, Path]]
             ) -> Tuple[List[str], List[DBResult], List[str]]:
    """Walk ``roots`` -> (dbs, blind, copies).

    dbs    — regular files NAMED like a DB (``*.db``/``*.sqlite``/``*.sqlite3``;
             a destroyed header is still a DB), and any regular file given
             explicitly AS a root.
    blind  — unobservable rows for everything a DB could hide behind that the
             walk could not see: an unreadable or unstat-able dir/entry, a
             symlink (root, dir or DB), a non-regular file named like a DB.
             Only a root that does not EXIST is silent (most boxes lack some
             data dir). Nothing named like a DB is ever dropped unreported.
    copies — ``*.db.<suffix>`` backups/quarantines: listed, never opened
             (opening writes sidecars; a quarantined-corrupt copy would FAIL
             the gate forever).
    """
    dbs: List[str] = []
    blind: List[DBResult] = []
    copies: List[str] = []
    seen = set()
    norm: List[str] = []
    for root in roots:
        # `link/.` and `link/` must be the SAME root as `link` (r3 #2) — but
        # only trailing "/" and "/." are stripped: a lexical normpath resolved
        # `link/..` against the link, not the kernel's target (r4 nit).
        r = str(root)
        while len(r) > 1 and (r.endswith(os.sep) or r.endswith(os.sep + ".")):
            r = r[:-1] if r.endswith(os.sep) else r[:-2]
        norm.append(r)
    # Real dir roots the walk WILL descend — a link whose target lies inside
    # one is an alias, not a hiding place (2026-12-20: the lab venv's
    # `lib64 -> lib`). Only these; a symlinked root is never walked.
    walked = [os.path.realpath(r) for r in norm if r and _lstat_kind(r)[0] == "dir"]
    # Every alias is a PROMISE that the walk reaches its target; it is
    # re-checked after the walk (Fable r1 #3: a root renamed mid-scan left an
    # aliased link AND its target silent).
    pending: List[Tuple[str, str, str]] = []
    visited = set()

    def alias(fp: str, want: str) -> bool:
        """True only when the walk reaches the target anyway AS what the link
        claims: a dir, or a regular file the name rule calls a DB. A target
        under a pruned (copy-named) dir is NOT reached -> stays blind."""
        real = os.path.realpath(fp)
        if want == "dir" and not os.path.isdir(real):
            return False
        if want == "db" and not (os.path.isfile(real)
                                 and _name_kind(os.path.basename(real)) == "db"):
            return False
        for w in walked:
            if real == w or real.startswith(w.rstrip(os.sep) + os.sep):
                rel = os.path.relpath(real, w)
                parts = [] if rel == "." else rel.split(os.sep)
                dirs = parts if want == "dir" else parts[:-1]
                if not any(_name_kind(p) == "copy" for p in dirs):
                    pending.append((fp, want, real))
                    return True
        return False

    def add_db(fp: str) -> None:
        real = os.path.realpath(fp)
        if real not in seen:
            seen.add(real)
            dbs.append(fp)

    def onerror(err: OSError) -> None:
        blind.append(DBResult(str(getattr(err, "filename", None) or "?"), "unobservable",
                              f"walk: {err.strerror or err} — DBs inside not seen"))

    def consider(fp: str) -> None:
        nk = _name_kind(os.path.basename(fp))
        if nk == "copy":
            copies.append(fp)
            return
        if nk != "db":
            return
        kind, why = _lstat_kind(fp)
        if kind == "reg":
            add_db(fp)
        elif kind == "link" and alias(fp, "db"):
            return                      # the target is walked and checked itself
        elif kind != "missing":         # raced away mid-walk = gone, not hidden
            blind.append(DBResult(fp, "unobservable", why))

    for r in norm:
        if not r:
            blind.append(DBResult("''", "unobservable", "empty root — refused (would scan the cwd)"))
            continue
        kind, why = _lstat_kind(r)
        if kind == "missing":
            continue
        if kind == "reg":
            add_db(r)                   # asked for explicitly: any suffix
            continue
        if kind == "link" and (alias(r, "dir") or alias(r, "db")):
            continue                    # a root inside another walked root (dir or DB)
        if kind != "dir":
            blind.append(DBResult(r, "unobservable",
                                  "symlinked root — not followed" if kind == "link" else why))
            continue
        for dirpath, dirnames, filenames in os.walk(r, onerror=onerror, followlinks=False):
            visited.add(os.path.realpath(dirpath))
            for dn in list(dirnames):
                if _name_kind(dn) == "copy":
                    # Not walked (a quarantined dir must not FAIL the gate
                    # forever) — but BLIND, never a quiet copy: `queue.db.d/`
                    # is a plausible LIVE dir (Fable r5 #4).
                    dirnames.remove(dn)
                    blind.append(DBResult(os.path.join(dirpath, dn), "unobservable",
                                          "dir named like a DB copy — not walked, DBs inside not seen"))
                    continue
                dk, dwhy = _lstat_kind(os.path.join(dirpath, dn))
                if dk != "dir":
                    dirnames.remove(dn)
                    if dk == "link" and alias(os.path.join(dirpath, dn), "dir"):
                        continue        # target dir is walked anyway
                    if dk != "missing":
                        blind.append(DBResult(os.path.join(dirpath, dn), "unobservable",
                                              "symlinked dir — not followed" if dk == "link" else dwhy))
            dirnames.sort()
            for fn in sorted(filenames):
                consider(os.path.join(dirpath, fn))
    for fp, want, real in pending:
        if (real in visited) if want == "dir" else (real in seen):
            continue
        blind.append(DBResult(fp, "unobservable",
                              "symlink target was not reached by the walk — not followed"))
    return dbs, blind, copies


def scan(roots: Iterable[Union[str, Path]], *, timeout_s: float = DEFAULT_TIMEOUT_S,
         budget_s: float = DEFAULT_BUDGET_S) -> Tuple[List[DBResult], List[str]]:
    """check_db every discovered DB inside one overall budget -> (results,
    copies). A DB the budget could not reach is unobservable — never skipped
    (no silent caps); an unexpected error on ONE DB is that DB's
    unobservable row, never the whole scan's crash (r1 #4)."""
    budget_s = _finite(budget_s, DEFAULT_BUDGET_S)
    end = time.monotonic() + budget_s
    dbs, results, copies = discover(roots)
    names = _inventory_names()
    for p in dbs:
        left = end - time.monotonic()
        if left <= 0:
            results.append(DBResult(p, "unobservable", f"budget {budget_s:g}s exhausted"))
            continue
        try:
            results.append(check_db(p, timeout_s=min(_finite(timeout_s, DEFAULT_TIMEOUT_S), left),
                                    of_record=os.path.basename(p) in names))
        except Exception as e:  # noqa: BLE001 — the witness is the row itself
            results.append(DBResult(p, "unobservable", f"checker error {type(e).__name__}: {e}"))
    return results, copies


def summarize(results: List[DBResult], elapsed_s: float,
              copies: Optional[List[str]] = None, role: Optional[str] = None,
              no_db_writer: Optional[bool] = None) -> Dict[str, Any]:
    try:
        from utils.paths import get_real_user_home
        home = str(get_real_user_home())
    except Exception:  # noqa: BLE001 — cosmetic only: paths stay absolute
        home = "\0"

    def short(p: str) -> str:
        return "~" + p[len(home):] if p.startswith(home + os.sep) else p

    return {
        "v": SUMMARY_VERSION,
        "checked": len(results),
        "ok": sum(r.state == "ok" for r in results),
        "damaged": [{"path": short(r.path), "detail": r.detail}
                    for r in results if r.state == "damaged"],
        "unobservable": [{"path": short(r.path), "detail": r.detail}
                         for r in results if r.state == "unobservable"],
        "copies_not_checked": [short(c) for c in (copies or [])],
        "elapsed_s": round(elapsed_s, 2),
        "role": role,                   # the box's declaration; None excuses nothing
        "no_db_writer": no_db_writer,   # True ONLY when every DB writer is effectively absent
    }


RC_OK, RC_BLIND, RC_DAMAGED = 0, 2, 10


def summary_exit_code(s: Dict[str, Any]) -> int:
    """0 = every DB checked and ok · 10 = any damaged (NOT 1 — that is also a
    Python traceback's code) · 2 = blind (some unobservable, or NONE found)."""
    if s["damaged"]:
        return RC_DAMAGED
    if s["unobservable"] or s["checked"] == 0:
        return RC_BLIND
    return RC_OK


# ── judge — the fleet verdict (honest_status `db integrity` leg) ─────────────

def _is_int(x: Any) -> bool:
    return type(x) is int          # NOT isinstance: bool is an int


def _entries_ok(xs: Any) -> bool:
    return isinstance(xs, list) and all(
        isinstance(d, dict) and isinstance(d.get("path"), str) for d in xs)


def _parse_box_line(line: str):
    """``box<TAB>rc<TAB>summary-json`` -> (box, rc, summary|None, why, named).

    A summary is accepted only when it is internally CONSISTENT (Fable r1
    #6/#7): typed fields, list entries are {path: str}, and
    ok == checked - damaged - unobservable. Anything else is blindness.

    ``named`` — damage the line NAMES, extracted BEFORE any rejection: a box on
    an older SUMMARY_VERSION (a push is not a deploy) or with a torn count
    that names a damaged DB is still a FAIL, never demoted (Fable r3 #3). The
    ONE place "damage named anywhere wins" is decided.
    """
    parts = line.rstrip("\n").split("\t", 2)
    box = parts[0].strip() or "?"
    try:
        rc = int(parts[1]) if len(parts) > 1 and parts[1].strip() else -1
    except ValueError:
        rc = -1
    # The box's OWN damage exit code is damage named, even with the summary
    # lost, torn or contradicting it (Fable r4 #3) — rc 10 is unambiguous by
    # construction (RC_DAMAGED), unlike 1.
    said = [{"path": f"(DB not named — box exited {RC_DAMAGED})", "detail": "rc"}] \
        if rc == RC_DAMAGED else []
    if len(parts) > 2 and parts[2].strip() == "NOREPO":
        # No MeshForge checkout: the checker cannot run there. With BOTH apps' dirs
        # in scope that is unchecked DBs, never a by-design exclusion (Fable r2 #1).
        return box, rc, None, "no MeshForge checkout — its DBs NOT checked", said
    if len(parts) < 3 or not parts[2].strip():
        return box, rc, None, "no summary", said
    try:
        # The WHOLE field — never splitlines()[-1]: str.splitlines splits on
        # \f \v \x1c-\x1e \x85 \u2028 (read -r does not) and kept only a
        # clean tail beside named damage (Fable r4 #2). Two documents in one
        # field are unparseable = blind, and rc 10 still names the damage.
        cand = json.loads(parts[2].strip())
    except (ValueError, RecursionError):
        return box, rc, None, "unparseable summary", said
    # Per ENTRY, not all-or-nothing: one malformed entry must not drop a
    # well-formed named one (Fable r4 #3).
    named = [d for d in (cand.get("damaged") if isinstance(cand, dict) else None) or []
             if isinstance(d, dict) and isinstance(d.get("path"), str)] \
        if isinstance(cand, dict) and isinstance(cand.get("damaged"), list) else []
    if not named and isinstance(cand, dict) and cand.get("damaged"):
        # A non-empty damaged field of ANY shape is damage named — a skewed or
        # torn peer with its rc lost must not read WARN (Fable r5 #6).
        named = [{"path": "(damaged field present but malformed)", "detail": "schema"}]
    named = named or said
    if isinstance(cand, dict) and cand.get("v") != SUMMARY_VERSION:
        return box, rc, None, f"summary version {cand.get('v')!r} != {SUMMARY_VERSION}", named
    if not (isinstance(cand, dict) and _is_int(cand.get("checked"))
            and _is_int(cand.get("ok")) and _entries_ok(cand.get("damaged"))
            and _entries_ok(cand.get("unobservable"))):
        return box, rc, None, "malformed summary", named
    c, k, d, u = cand["checked"], cand["ok"], len(cand["damaged"]), len(cand["unobservable"])
    if c < 0 or k < 0 or k != c - d - u:
        return box, rc, None, f"inconsistent summary (checked={c} ok={k} damaged={d} unobservable={u})", named
    return box, rc, cand, "", named


def judge(lines: Iterable[str]) -> "tuple[str, str]":
    """PASS / FAIL / WARN / UNKNOWN + one detail line.

    FAIL    any box names a damaged DB (damage named ANYWHERE wins, whatever rc).
    UNKNOWN zero DBs VERIFIED ok anywhere — nothing was checked.
    WARN    some DB or box could not be checked (unobservable, unreachable,
            unparseable/inconsistent, zero DBs, duplicate box, or an rc that
            disagrees with a clean summary).
    PASS    every box verified >=1 DB and all read ok, or found NONE while
            declaring no DB writer (no_db_writer is True; labelled, never counted).
    Counts are VERIFIED DBs (the summary's ``ok``), never ``checked``.
    """
    damaged: List[str] = []
    blind: List[str] = []
    by_role: List[str] = []
    copies = 0
    boxes_ok, dbs = 0, 0
    seen = set()
    for line in lines:
        if not line.strip():
            continue
        try:
            box, rc, s, why, named = _parse_box_line(line)
        except Exception as e:  # noqa: BLE001 — one bad line is that box's blindness
            blind.append(f"{line.split(chr(9), 1)[0].strip() or '?'}(judge error {type(e).__name__})")
            continue
        damaged += [f"{box}:{d['path']}({d.get('detail', '')})" for d in named]
        if box in seen:
            blind.append(f"{box}(duplicate line — ignored)")
            continue
        seen.add(box)
        if s is None:
            blind.append(f"{box}({why}, rc={rc})")
            continue
        blind += [f"{box}:{u['path']}({u.get('detail', '')})" for u in s["unobservable"]]
        cl = s.get("copies_not_checked")
        copies += len(cl) if isinstance(cl, list) else 0
        if s["damaged"]:
            continue
        if (s["ok"] == 0 and s["checked"] == 0 and rc == RC_BLIND
                and s.get("copies_not_checked") == []
                and s.get("no_db_writer") is True):
            # Nothing found AND the box declares a role with no DB writer:
            # by design, LABELLED, never counted as verified. A backup COPY
            # is evidence a DB existed -> not excused (Fable r1 #1).
            # Residual, stated: the role is the box's OWN declaration — no
            # fleet-side record exists to cross-check it (roles are authored
            # only in each box's deployment.json; see fleet_roles.yaml).
            by_role.append(f"{box}:{s.get('role') if isinstance(s.get('role'), str) else '?'}")
        elif s["ok"] == 0:
            blind.append(f"{box}(0 DBs verified)")
        elif rc != 0 and not s["unobservable"]:
            blind.append(f"{box}(rc={rc} disagrees with a clean summary)")
        else:
            boxes_ok += 1
            dbs += s["ok"]
    cnote = f" · {copies} backup/quarantine cop(ies) listed, not checked" if copies else ""
    if by_role:
        cnote += f" · no DB by role: {' '.join(by_role)}"
    if damaged:
        return "FAIL", "DAMAGED " + " ".join(damaged) + (
            f" · also blind: {' '.join(blind)}" if blind else "") + cnote
    if boxes_ok == 0:
        return "UNKNOWN", "nothing verified" + (f": {' '.join(blind)}" if blind else "") + cnote
    if blind:
        return "WARN", (f"{dbs} DB(s) verified ok on {boxes_ok} box(es) · "
                        f"NOT verified: {' '.join(blind)}{cnote}")
    return "PASS", f"integrity_check ok — {dbs} DB(s) on {boxes_ok} box(es){cnote}"


def _robust_stdio() -> None:
    """ONE encoding seam for every mode (Fable r1 #4 then r2 #2 — the same
    kind twice: the scan survived a non-UTF-8 name, then the judge's print and
    the human-mode print did not). A path is bytes on Linux; stdin may carry a
    peer's raw bytes. Never let an encoding turn a FAIL into "no answer"."""
    for stream, errors in ((sys.stdin, "surrogateescape"),
                           (sys.stdout, "backslashreplace")):
        try:
            stream.reconfigure(errors=errors)
        except (AttributeError, ValueError):
            pass        # a replaced/non-text stream (pytest capture): leave it


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m utils.db_integrity",
                                 description=__doc__.split("\n", 1)[0])
    ap.add_argument("--judge", action="store_true",
                    help="read box<TAB>rc<TAB>summary lines on stdin; print VERDICT<TAB>detail")
    ap.add_argument("--summary", action="store_true",
                    help="one JSON line (the honest_status contract)")
    ap.add_argument("--root", action="append",
                    help="scan this dir/file instead of every declared MeshForge + MeshAnchor data dir")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET_S)
    a = ap.parse_args(argv)
    _robust_stdio()
    if a.judge:
        verdict, detail = judge(sys.stdin)
        print(f"{verdict}\t{detail}")
        return {"PASS": 0, "FAIL": 1, "WARN": 3}.get(verdict, 2)
    role, no_db_writer = db_writer_declaration()   # BEFORE the scan: nothing after a found FAIL may raise (Fable r3 #1)
    t0 = time.monotonic()
    results, copies = scan(a.root or default_roots(), timeout_s=a.timeout, budget_s=a.budget)
    s = summarize(results, time.monotonic() - t0, copies, role=role, no_db_writer=no_db_writer)
    if a.summary:
        print(json.dumps(s, sort_keys=True))
    else:
        for r in results:
            print(f"{r.state:13} {r.path}" + (f"  — {r.detail}" if r.detail else ""))
        for c in copies:
            print(f"{'copy':13} {c}  — not checked")
        print(f"{s['checked']} checked · {s['ok']} ok · {len(s['damaged'])} damaged · "
              f"{len(s['unobservable'])} unobservable · {len(copies)} copies not checked · "
              f"{s['elapsed_s']}s")
    return summary_exit_code(s)


if __name__ == "__main__":
    sys.exit(main())
