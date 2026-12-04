"""RESTORE-1 off-site legs L1-L3 (memory repo, identity blob, fleet vault).

Split out of utils.restore_drill (MF025 line cap); the design, verdicts and
safety invariants are that module's docstring. Shared primitives come from it;
the knobs tests patch (CMD_TIMEOUT_S, get_real_user_home) are read THROUGH it
at call time, so one patch covers both modules.
"""

from __future__ import annotations

import calendar
import hashlib
import os
import re
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from utils import restore_drill as _rd
from utils.restore_drill import (
    CLONE_TIMEOUT_S,
    FAIL,
    MEMORY_PUSH_MAX_LAG_S,
    PASS,
    UNKNOWN,
    VAULT_BUNDLE,
    VAULT_MAX_AGE_S,
    WARN,
    Check,
    age_verdict,
    sha256_file,
)
from utils.state_inventory import IDENTITY_BACKUP_BLOB, IDENTITY_BACKUP_OUT, read_identity_seal


# ── L1-L3: the off-site layers (only on the box that writes them) ─────────

def _git(args: Sequence[str], cwd: Optional[Path] = None,
         timeout: int = _rd.CMD_TIMEOUT_S, **kw) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                          timeout=timeout, env=env, stdin=subprocess.DEVNULL, **kw)


def git_blob_id(p: Path) -> str:
    data = p.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _clone(remote: str, dest: Path) -> Optional[str]:
    """Depth-1, no checkout. Returns None on success, else a reason."""
    try:
        r = _git(["clone", "--quiet", "--depth", "1", "--no-checkout", remote, str(dest)],
                 timeout=CLONE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"clone timed out ({CLONE_TIMEOUT_S}s)"
    if r.returncode != 0:
        return f"clone rc {r.returncode}"
    return None


def drill_memory(mem: Path, scratch: Path, host: str, now: float) -> Tuple[List[Check], Optional[Path]]:
    """L1. Returns the checks and the clone (for L2), or None if no clone."""
    leg = "L1 memory"
    if not (mem / ".git").exists():
        return [Check(leg, host, UNKNOWN, f"{mem} is not a git repo here")], None
    r = _git(["remote", "get-url", "origin"], cwd=mem)
    remote = r.stdout.decode().strip()
    if r.returncode == 2 or (r.returncode == 0 and not remote):
        return [Check(leg, host, FAIL, "memory repo has no origin — no off-site copy")], None
    if r.returncode != 0:
        return [Check(leg, host, UNKNOWN, f"could not read the memory repo's origin (git rc {r.returncode})")], None
    clone = scratch / "h" / IDENTITY_BACKUP_OUT.rsplit("/", 1)[0]
    clone.parent.mkdir(parents=True, exist_ok=True)
    why = _clone(remote, clone)
    if why:
        return [Check(leg, host, UNKNOWN, f"off-site memory {why}")], None
    checks: List[Check] = []
    head = _git(["rev-parse", "HEAD"], cwd=clone).stdout.decode().strip()
    local_head = _git(["rev-parse", "HEAD"], cwd=mem).stdout.decode().strip()
    ct = _git(["log", "-1", "--format=%ct"], cwd=clone).stdout.decode().strip()
    head_t = float(ct) if ct.isdigit() else None
    if head == local_head:
        checks.append(Check(leg, host, PASS, f"local HEAD pushed ({head[:8]})"))
    else:
        anc = _git(["merge-base", "--is-ancestor", head, local_head], cwd=mem)
        if anc.returncode != 0:
            checks.append(Check(leg, host, FAIL, f"off-site HEAD {head[:8]} is not in local history"))
        else:
            un = _git(["log", "--format=%ct", f"{head}..{local_head}"], cwd=mem)
            stamps = [float(x) for x in un.stdout.decode().split() if x.isdigit()]
            lag = (now - min(stamps)) if (un.returncode == 0 and stamps) else None
            v, d = age_verdict(lag, MEMORY_PUSH_MAX_LAG_S,
                               f"{len(stamps)} unpushed local commit(s); the oldest")
            checks.append(Check(leg, host, WARN if v == PASS else v, d))
    ls = _git(["ls-tree", "-r", "-z", "HEAD"], cwd=clone)
    n = same = after = gone = 0
    stale: List[str] = []
    for rec in ls.stdout.split(b"\0"):
        if not rec:
            continue
        meta, _, path_b = rec.partition(b"\t")
        mode, typ, oid = meta.decode().split()
        if typ != "blob" or mode not in ("100644", "100755"):
            continue
        n += 1
        live = mem / os.fsdecode(path_b)
        try:
            if git_blob_id(live) == oid:
                same += 1
            elif head_t is not None and _changed_at(live) > head_t:
                after += 1
            else:
                stale.append(os.fsdecode(path_b))
        except FileNotFoundError:
            gone += 1
        except OSError:
            stale.append(os.fsdecode(path_b))
    if n == 0:
        checks.append(Check(leg, host, FAIL, "off-site clone holds no files"))
    elif stale:
        checks.append(Check(leg, host, FAIL, f"{len(stale)} file(s) differ from live with no later edit "
                                             f"(e.g. {stale[0]})"))
    else:
        checks.append(Check(leg, host, PASS, f"{same}/{n} files == live; {after} edited after the push; "
                                             f"{gone} deleted since"))
    # Equal HEADs prove nothing when the writer is DEAD (r2): every change then
    # reads "edited after the push" forever, and a new file never reaches git.
    # Bound the OLDEST unpushed change — a tracked edit after the push or an
    # untracked, non-ignored file — by the push cadence.
    pending = pending_change_mtimes(mem, clone, head_t)
    if pending is None:
        checks.append(Check(leg, host, UNKNOWN, "could not list unpushed changes"))
    elif pending:
        oldest = min(pending)
        v, d = age_verdict(now - oldest, MEMORY_PUSH_MAX_LAG_S,
                           f"{len(pending)} change(s) not yet off-site; the oldest")
        if v == FAIL:
            d += " — is the memory sync cron running?"
        checks.append(Check(leg, host, v, d))
    return checks, clone


def _changed_at(f: Path) -> float:
    """When the file last changed HERE: ctime catches a copy/move that kept an
    old mtime (`cp -p`, `mv`, tar) — r3 F6. Neither is trusted alone."""
    st = f.stat()
    return max(st.st_mtime, st.st_ctime)


def pending_change_mtimes(mem: Path, clone: Path, head_t: Optional[float]) -> Optional[List[float]]:
    """mtimes of changes the off-site copy does not hold: tracked files edited
    after the pushed head, plus untracked non-ignored files. None = unlistable."""
    try:
        others = _git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=mem)
        ls = _git(["ls-tree", "-r", "-z", "HEAD"], cwd=clone)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if others.returncode != 0 or ls.returncode != 0:
        return None
    out: List[float] = []
    for rec in ls.stdout.split(b"\0"):
        meta, _, path_b = rec.partition(b"\t")
        parts = meta.decode(errors="replace").split()
        if len(parts) != 3 or parts[1] != "blob":
            continue
        f = mem / os.fsdecode(path_b)
        try:
            if git_blob_id(f) != parts[2] and head_t is not None and _changed_at(f) > head_t:
                out.append(_changed_at(f))
        except OSError:
            continue
    for path_b in others.stdout.split(b"\0"):
        if not path_b:
            continue
        try:
            out.append(_changed_at(mem / os.fsdecode(path_b)))
        except OSError:
            continue
    return out


def drill_identity(clone: Optional[Path], scratch: Path, host: str, passfile: Path,
                   live_sha: Callable[[Sequence[str]], Dict[str, Tuple[str, str]]]) -> List[Check]:
    """L2 — decrypt the OFF-SITE blob (from the clone), streamed, to the seal; seal == live."""
    leg = "L2 identity"
    if clone is None:
        return [Check(leg, host, UNKNOWN, "no off-site clone (L1) to read the blob from")]
    out = clone / "identity_backup"
    co = _git(["checkout", "--quiet", "HEAD", "--", "identity_backup"], cwd=clone)
    if co.returncode != 0:
        return [Check(leg, host, FAIL, "off-site memory repo has no identity_backup/")]
    state, seal = read_identity_seal(_clone_home(clone), host)
    if state != "live":
        return [Check(leg, host, FAIL if state in ("stale", "foreign") else UNKNOWN,
                      f"off-site seal reads {state!r} (blob not the one sealed?)")]
    if not passfile.is_file():
        return [Check(leg, host, UNKNOWN, "no on-box passphrase — cannot decrypt (by design after SEC-POS)")]
    gh = scratch / "gnupg"
    gh.mkdir(mode=0o700, exist_ok=True)
    got: Dict[str, str] = {}
    p = None
    rc: object = None
    killed: List[bool] = []          # set ONLY by the deadline
    try:
        p = subprocess.Popen(
            ["gpg", "--homedir", str(gh), "--batch", "--quiet", "--pinentry-mode", "loopback",
             "--passphrase-file", str(passfile), "--decrypt", str(out / IDENTITY_BACKUP_BLOB)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        # The tar read blocks on gpg's stdout with no timeout of its own: a
        # deadline KILLS gpg (EOF -> the read ends) and marks the run unjudged.
        import threading

        def _expire() -> None:
            killed.append(True)
            p.kill()
        deadline = threading.Timer(_rd.CMD_TIMEOUT_S, _expire)
        deadline.daemon = True
        deadline.start()
        try:
            with tarfile.open(fileobj=p.stdout, mode="r|gz") as tf:
                for m in tf:
                    fh = tf.extractfile(m) if m.isreg() else None
                    if fh is not None:
                        got["/" + m.name.lstrip("/")] = hashlib.sha256(fh.read()).hexdigest()
        finally:
            if p.stdout:
                p.stdout.close()      # a reader that stopped early must not leave gpg blocked
            try:
                rc = p.wait(timeout=_rd.CMD_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=30)
                raise
            finally:
                deadline.cancel()
        if killed:
            return [Check(leg, host, UNKNOWN, f"gpg did not finish in {_rd.CMD_TIMEOUT_S}s — the blob was not judged")]
    except OSError as e:
        if p is None:                 # gpg never started (missing, ENOMEM, EACCES): unjudged
            return [Check(leg, host, UNKNOWN, f"gpg could not be started ({type(e).__name__}) — "
                                              "the blob was not judged")]
        if killed:
            return [Check(leg, host, UNKNOWN, f"gpg did not finish in {_rd.CMD_TIMEOUT_S}s — the blob was not judged")]
        return [Check(leg, host, FAIL, f"off-site blob did not decrypt to a tar ({type(e).__name__})")]
    except subprocess.TimeoutExpired:
        if p is not None and p.poll() is None:
            p.kill()
        return [Check(leg, host, UNKNOWN, "gpg did not finish — the blob was not judged")]
    except (tarfile.TarError, EOFError) as e:
        if p is not None and p.poll() is None:
            p.kill()
        if killed:
            return [Check(leg, host, UNKNOWN, f"gpg did not finish in {_rd.CMD_TIMEOUT_S}s — the blob was not judged")]
        return [Check(leg, host, FAIL, f"off-site blob did not decrypt to a tar ({type(e).__name__})")]
    finally:
        for argv in (["gpgconf", "--homedir", str(gh), "--kill", "gpg-agent"],
                     # gpg makes /run/user/<uid>/gnupg/d.<hash> per homedir (r4 nit)
                     ["gpgconf", "--homedir", str(gh), "--remove-socketdir"]):
            try:
                subprocess.run(argv, capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.TimeoutExpired):
                pass                  # no gpgconf: nothing was started that it could stop
    if rc != 0:
        return [Check(leg, host, FAIL, f"gpg rc {rc} on the off-site blob")]
    sealed = {_abs(k): v for k, v in seal.sha.items()}
    checks: List[Check] = []
    if not sealed:
        # a validator rejects what the author cannot have meant (honest #3):
        # the identity layer exists to hold keys
        return [Check(leg, host, FAIL, "the off-site seal lists ZERO keys")]
    if got != sealed:
        miss = sorted(set(sealed) - set(got))
        diff = sorted(k for k in sealed if k in got and got[k] != sealed[k])
        checks.append(Check(leg, host, FAIL, f"blob != seal: {len(miss)} missing, {len(diff)} differ"))
        return checks
    checks.append(Check(leg, host, PASS, f"off-site blob decrypts to the seal ({len(got)}/{len(sealed)})"))
    live = live_sha(sorted(sealed))
    bad = [k for k in sealed if live.get(k, ("", ""))[0] == "OK" and live[k][1] != sealed[k]]
    blind = [k for k in sealed if live.get(k, ("", ""))[0] not in ("OK", "MISSING")]
    gone = [k for k in sealed if live.get(k, ("", ""))[0] == "MISSING"]
    if bad:
        checks.append(Check(leg, host, FAIL, f"{len(bad)} live key(s) changed since the off-site seal "
                                             f"(e.g. {bad[0]}) — the backup holds the OLD key"))
    if gone:
        checks.append(Check(leg, host, WARN, f"{len(gone)} sealed key(s) no longer on the box"))
    if blind:
        checks.append(Check(leg, host, UNKNOWN, f"{len(blind)} live key(s) unreadable (sudo -n?)"))
    if not (bad or gone or blind):
        checks.append(Check(leg, host, PASS, f"seal == live ({len(sealed)} keys)"))
    return checks


def _clone_home(clone: Path) -> Path:
    """The fake home whose IDENTITY_BACKUP_OUT parent is the clone."""
    depth = IDENTITY_BACKUP_OUT.count("/")   # ".claude/projects/-opt-meshforge/memory/identity_backup"
    return clone.parents[depth - 1]


def _abs(display: str) -> str:
    return str(_rd.get_real_user_home()) + display[1:] if display.startswith("~/") else display


def drill_vault(vault: Path, key: Path, scratch: Path, host: str, now: float) -> List[Check]:
    """L3 — fresh clone of fleet-vault; manifest shas; bundle verify; freshness."""
    leg = "L3 vault"
    if not (vault / ".git").exists():
        return [Check(leg, host, UNKNOWN, f"{vault} is not a git repo here")]
    r = _git(["remote", "get-url", "origin"], cwd=vault)
    remote = r.stdout.decode().strip()
    if r.returncode == 2 or (r.returncode == 0 and not remote):
        return [Check(leg, host, FAIL, "fleet-vault has no origin — no off-site copy")]
    if r.returncode != 0:
        return [Check(leg, host, UNKNOWN, f"could not read fleet-vault's origin (git rc {r.returncode})")]
    clone = scratch / "vault"
    why = _clone(remote, clone)
    if why:
        return [Check(leg, host, UNKNOWN, f"off-site vault {why}")]
    _git(["checkout", "--quiet", "HEAD", "--", "."], cwd=clone)
    man = parse_vault_manifest((clone / "MANIFEST.txt").read_text(errors="replace")
                               if (clone / "MANIFEST.txt").is_file() else "")
    checks: List[Check] = []
    created = man.get("created_utc", "")
    try:
        ts = float(calendar.timegm(time.strptime(created, "%Y-%m-%dT%H:%M:%SZ")))
    except (ValueError, OverflowError):
        ts = None
    v, d = age_verdict(None if ts is None else now - ts, VAULT_MAX_AGE_S, "vaulted bundle")
    checks.append(Check(leg, host, v, d))
    ct = clone / VAULT_BUNDLE
    if not ct.is_file() or sha256_file(ct) != man.get("bundle_sha256_ciphertext"):
        checks.append(Check(leg, host, FAIL, "ciphertext missing or != MANIFEST"))
        return checks
    if not key.is_file():
        checks.append(Check(leg, host, UNKNOWN, "no on-box age key — cannot decrypt (by design after SEC-POS)"))
        return checks
    bundle = scratch / "fleet-configs.bundle"
    try:
        with open(bundle, "wb") as fo:
            rc = subprocess.run(["age", "-d", "-i", str(key), str(ct)], stdout=fo,
                                stderr=subprocess.DEVNULL, timeout=_rd.CMD_TIMEOUT_S,
                                stdin=subprocess.DEVNULL).returncode
    except FileNotFoundError:
        bundle.unlink(missing_ok=True)
        checks.append(Check(leg, host, UNKNOWN, "age is not installed — cannot decrypt the vault here"))
        return checks
    except subprocess.TimeoutExpired:
        bundle.unlink(missing_ok=True)
        checks.append(Check(leg, host, UNKNOWN, "age did not finish — the vault was not judged"))
        return checks
    except OSError as e:              # age could not start (ENOMEM, EACCES): unjudged (r5)
        bundle.unlink(missing_ok=True)
        checks.append(Check(leg, host, UNKNOWN, f"age could not be started ({type(e).__name__}) — "
                                                "the vault was not judged"))
        return checks
    if rc != 0:
        checks.append(Check(leg, host, FAIL, f"age decrypt rc {rc}"))
        return checks
    if sha256_file(bundle) != man.get("bundle_sha256_plaintext"):
        checks.append(Check(leg, host, FAIL, "decrypted bundle != MANIFEST plaintext sha"))
        return checks
    repo = scratch / "bv"
    _git(["init", "--quiet", str(repo)])
    ver = _git(["bundle", "verify", "--quiet", str(bundle)], cwd=repo)
    heads = _git(["bundle", "list-heads", str(bundle)], cwd=repo).stdout.decode()
    bundle.unlink(missing_ok=True)
    if ver.returncode != 0:
        checks.append(Check(leg, host, FAIL, f"git bundle verify rc {ver.returncode}"))
    elif not head_in_bundle(man.get("source_head", ""), heads):
        checks.append(Check(leg, host, FAIL, "MANIFEST source_head is not (exactly) a head in the bundle"))
    else:
        checks.append(Check(leg, host, PASS, f"decrypts, sha == MANIFEST, bundle verifies @ "
                                             f"{man.get('source_head', '')[:8]}"))
    return checks


def head_in_bundle(head: str, list_heads: str) -> bool:
    """A FULL hex object id, matched exactly against list-heads' hash column."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head or ""):
        return False
    return any(ln.split(" ", 1)[0] == head for ln in list_heads.splitlines())


def parse_vault_manifest(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for ln in text.splitlines():
        if ln.startswith("#"):
            continue
        k, sep, v = ln.partition(": ")
        if sep:
            out.setdefault(k.strip(), v.strip())
    return out
