#!/usr/bin/env python3
"""journal_pull_key_install.py — grant (or revoke) a box's JOURNAL pull to the center.

SSH-pull slice (operator 12-08: journal history sink = meshforge-pro,
transport = SSH PULL from pro, no new listener, lab Pi first). Run on the
MANAGER, which already has admin ssh to both the center and the box. It writes
nothing on the box itself: the box's key file has ONE writer,
`box_truth_grant.py` (S11), run there as `add --kind journal` with the same
plan / typed-confirm / read-back every grant gets.

    python3 scripts/journal_pull_key_install.py --box meshforge-lab            # dry run
    python3 scripts/journal_pull_key_install.py --box meshforge-lab --apply    # grant + check
    python3 scripts/journal_pull_key_install.py --box meshforge-lab --apply --start
    python3 scripts/journal_pull_key_install.py --box meshforge-lab --revoke --apply

What --apply does, in order (each step verified before the next):
  1. center: refuse unless its checkout has journal_pull.py + the unit template;
     make the dedicated key ~/.ssh/journal_pull_ed25519 if absent (no
     passphrase, comment `journal:<center hostname>`); read its public half;
  2. box: refuse unless its checkout has journal_export_readonly.sh (deploy
     first); `box_truth_grant.py add --kind journal --center <center>`; `list`
     must then show this fingerprint exactly once, kind journal, not FOREIGN;
  3. center: write ~/.config/meshforge/journal_pull/hosts/<box>.conf (Host
     jp-<box>; HostName/Port/User/HostKeyAlias from the MANAGER's `ssh -G
     <box>`; IdentityFile = the pull key, IdentitiesOnly, IdentityAgent none,
     StrictHostKeyChecking yes against hosts/<box>.known_hosts = the box's
     host keys copied from the MANAGER's known_hosts — never learned on first
     use) and the Include-only ssh_config beside it;
  4. center: install the unit template into ~/.config/systemd/user/ +
     daemon-reload; create the data dir;
  5. center: functional check through the pull config — `id` must exit 126
     (the forced command is in force); the empty request must stream export
     format, and `--after-cursor=<its first cursor>` (the relay's resume
     request) must stream the entries AFTER it — never that one again;
  6. --start: `systemctl --user enable --now meshforge-journal-pull@<box>`.
Prints a TOUCH line per box written. Exit: 0 done · 1 refused/failed · 2 usage.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import time
from typing import List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_HERE), "src"))

from utils import box_truth as bt  # noqa: E402
from utils.paths import get_real_user_home  # noqa: E402

REPO = "/opt/meshforge"
GRANT_CLI = f"{REPO}/scripts/box_truth_grant.py"
BOX_WRAPPER = f"{REPO}/scripts/{bt.JOURNAL_BASENAME}"
CENTER_PULLER = f"{REPO}/scripts/journal_pull.py"
UNIT_TEMPLATE = "meshforge-journal-pull@.service"
CENTER_TEMPLATE = f"{REPO}/templates/systemd/{UNIT_TEMPLATE}"
JOURNAL_REMOTE = "/usr/lib/systemd/systemd-journal-remote"
KEY = "~/.ssh/journal_pull_ed25519"
CFG_DIR = "~/.config/meshforge/journal_pull"
DATA_DIR = "~/.local/share/meshforge/journal_pull"
TIMEOUT_S = 60
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")
_KH_LINE = re.compile(r"^(?:\S+) (ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]+$")


def center_name(hostname: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]", "-", hostname.strip().lower())[:64]
    if not name:
        raise ValueError("center hostname gives an empty name")
    return name


def parse_ssh_g(text: str) -> dict:
    want = {"hostname", "port", "user", "hostkeyalias"}
    out = {}
    for line in text.splitlines():
        k, _, v = line.partition(" ")
        if k in want and v:
            out[k] = v.strip()
        # the center would silently lose a hop it never copies (Fable r2)
        if k in ("proxyjump", "proxycommand") and v.strip() not in ("", "none"):
            raise ValueError(f"the manager reaches this box via {k} — the pull config "
                             "copies no proxy; reach the box directly or add it by hand")
    missing = {"hostname", "port", "user"} - set(out)
    if missing:
        raise ValueError(f"`ssh -G` did not give {sorted(missing)}")
    for k in ("hostname", "hostkeyalias"):
        if k in out and not _HOST_RE.match(out[k]):
            raise ValueError(f"`ssh -G` {k} {out[k][:60]!r} is not a plain host")
    if not out["port"].isdigit() or not ALIAS_RE.match(out["user"]):
        raise ValueError("`ssh -G` port/user not plain")
    return out


def render_host_conf(box: str, g: dict) -> str:
    """One Host block for the pull. The puller runs `ssh -F <our ssh_config>`,
    so ~/.ssh/config and /etc/ssh/ssh_config are never read; every option
    that matters is still pinned here so the block stands alone."""
    lines = [
        f"# Written by scripts/journal_pull_key_install.py — journal pull of {box}. Do not edit.",
        f"Host jp-{box}",
        f"  HostName {g['hostname']}",
        f"  Port {g['port']}",
        f"  User {g['user']}",
    ]
    if g.get("hostkeyalias"):
        lines.append(f"  HostKeyAlias {g['hostkeyalias']}")
    lines += [
        f"  IdentityFile {KEY}",
        "  IdentitiesOnly yes",
        "  IdentityAgent none",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  ClearAllForwardings yes",
        "  BatchMode yes",
        "  StrictHostKeyChecking yes",
        f"  UserKnownHostsFile {CFG_DIR}/hosts/{box}.known_hosts",
        "  GlobalKnownHostsFile /dev/null",
        "  UpdateHostKeys no",
        "  ControlMaster no",
        "  ControlPath none",
        "  RequestTTY no",
        "  ConnectTimeout 15",
        "",
    ]
    return "\n".join(lines)


MAIN_CFG = (f"# Written by scripts/journal_pull_key_install.py. Do not edit.\n"
            f"Include {CFG_DIR}/hosts/*.conf\n")


def known_host_lines(text: str) -> list:
    """`ssh-keygen -F` output → the key lines only (comments dropped); every
    line must be a plain known_hosts entry."""
    out = []
    for ln in text.splitlines():
        if not ln.strip() or ln.startswith("#"):
            continue
        if not _KH_LINE.match(ln):
            raise ValueError(f"known_hosts line not plain: {ln[:60]!r}")
        out.append(ln)
    if not out:
        raise ValueError("no known host key")
    return out


def grant_add_cmd(pub: str, center: str, confirm: str) -> str:
    return " ".join(shlex.quote(w) for w in (
        "python3", GRANT_CLI, "add", "--kind", bt.KIND_JOURNAL,
        "--pubkey", pub, "--center", center, "--confirm", confirm))


def grant_revoke_cmd(fp: str) -> str:
    return " ".join(shlex.quote(w) for w in (
        "python3", GRANT_CLI, "revoke", "--fp", fp, "--confirm", fp[-8:]))


def grant_list_cmd() -> str:
    return " ".join(shlex.quote(w) for w in ("python3", GRANT_CLI, "list"))


def listed(list_out: str, fp: str) -> list:
    rows = []
    for line in list_out.split("\n"):
        parts = line.split()
        if parts and parts[0] == fp:
            rows.append((parts[1] if len(parts) > 1 else "", line))
    return rows


def other_center_grants(list_out: str, center: str, fp: str) -> list:
    """Fingerprints of OTHER journal grants for this center in a `list`."""
    out = []
    for line in list_out.split("\n"):
        parts = line.split()
        if (len(parts) > 2 and parts[0] != fp and parts[1] == bt.KIND_JOURNAL
                and parts[2] == f"{bt.KIND_JOURNAL}:{center}"):
            out.append(parts[0])
    return out


NO_GRANTS = "no NOC read grants on this box"   # box_truth_grant.py cmd_list, verbatim
_LIST_ROW = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}  ")


def list_shape_ok(list_out: str) -> bool:
    lines = [ln for ln in list_out.split("\n") if ln.strip()]
    if lines == [NO_GRANTS]:
        return True
    return bool(lines) and all(_LIST_ROW.match(ln) for ln in lines)


#: the box's EFFECTIVE journald Storage= (cat-config order, last wins) and
#: which journal files journald has OPEN (State: ONLINE). Measured 12-09 on a
#: disk-journal box: Storage=persistent last, ONLINE under /var/log/journal;
#: a RAM box's live file is under /run/log/journal (Fable r9 #4/#5: judging
#: the files alone refused a RAM box over a power-cut leftover and passed a
#: disk box before its flush)
STORAGE_CHECK = ("systemd-analyze cat-config systemd/journald.conf 2>/dev/null "
                 "| grep -E '^[[:space:]]*Storage=' | sed 's/^[[:space:]]*/CFG /'; "
                 "timeout 60 journalctl --header 2>/dev/null "
                 "| grep -E '^(File path|State):'")


def journal_storage_verdict(out: str) -> Tuple[Optional[List[str]], Optional[str]]:
    """(the live RAM file paths, None) for a RAM-journal box, else (None, why)
    — pure. Passes ONLY: effective Storage=volatile AND journald has a live
    file under /run/log/journal. Anything unseen is UNKNOWN = refused."""
    storage, path, live = None, None, []
    for line in (out or "").splitlines():
        if line.startswith("CFG Storage="):
            # no trailing comments in systemd config: `volatile # x` is an
            # invalid value journald IGNORES — never read it as volatile
            storage = line[len("CFG Storage="):].strip()
            continue
        k, _, v = line.partition(":")
        v = v.strip()
        if k == "File path":
            path = v
        elif k == "State" and path is not None:
            if v == "ONLINE":
                live.append(path)
            path = None
    ram = [p for p in live if p.startswith("/run/log/journal/")]
    disk = [p for p in live if not p.startswith("/run/log/journal/")]
    if storage != "volatile":
        shown = storage if storage else "not set (systemd default auto) or unreadable"
        return None, (f"this box keeps its journal ON DISK (effective Storage={shown}"
                      + (f"; live: {disk[0]}" if disk else "") + "). The pull supports "
                      "RAM-journal boxes only (the product default since f8b6ac0b, on boxes "
                      "with /run >= 640 MiB since slice B 12-10): a disk "
                      "journal restored from an older image would lose its new entries "
                      "silently. update.sh gives a box the RAM journal only where /run >= "
                      "640 MiB (JD_RAM_MIN_RUN_MIB; operator 12-09: a smaller box keeps the "
                      "SD journal) — a box below that is not eligible; on a bigger one, run "
                      "update.sh there first")
    if not ram:
        return None, ("Storage=volatile is configured but journald has no live file under "
                      "/run/log/journal" + (f" (still writing {disk[0]})" if disk else "")
                      + " — restart systemd-journald there; storage UNKNOWN until then, refusing")
    # a disk file still marked ONLINE beside a live /run one is a leftover of
    # an unclean stop while on disk — history, not where journald writes
    return ram, None


def resume_check_cmd(jp: str) -> str:
    """The center-side shell for step 5: the box's first cursor from the
    empty request, then the relay's own resume request after it. Prints
    `none` or `ok <entries after C> <times C came back>`. C is the box's
    (the wrapper admits only the cursor pattern); it is only ever expanded
    inside double quotes — never evaluated."""
    return (f"C=$(timeout 20 {jp} </dev/null | head -c 65536 | grep -a -m1 '^__CURSOR=' "
            "| cut -d= -f2-); "
            '[ -n "$C" ] || { echo none; exit 0; }; '
            f'O=$(timeout 20 {jp} "--after-cursor=$C" </dev/null | head -c 65536 '
            "| grep -a '^__CURSOR='); "
            'echo ok "$(printf %s "$O" | grep -c .)" "$(printf %s "$O" | grep -c -F -x "__CURSOR=$C")"')


def resume_check_verdict(out: str) -> Tuple[Optional[int], Optional[str]]:
    """(entries after the cursor, None) or (None, why) — pure."""
    w = (out or "").split()
    if w == ["none"]:
        return None, "the empty request streamed no export entry"
    if len(w) != 3 or w[0] != "ok" or not (w[1].isdigit() and w[2].isdigit()):
        return None, f"unreadable result {out.strip()[:120]!r}"
    after, again = int(w[1]), int(w[2])
    if again:
        return None, "--after-cursor sent the cursor's own entry again (not exclusive)"
    if after < 1:
        return None, "--after-cursor streamed nothing (our own login should be after it)"
    return after, None


def run(argv, *, input_=None, timeout: float = TIMEOUT_S):
    """A timeout is a RESULT (rc 124, said), never a traceback (Fable r3)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              input=input_,
                              stdin=None if input_ is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout:.0f}s")


def schedule_check() -> Tuple[bool, str]:
    r = run([sys.executable, f"{_HERE}/journal_pull_check.py", "--ensure-cron", "--apply"])
    return r.returncode == 0, (r.stdout + r.stderr).strip()[-300:] or "no output"


def admin_ssh(host: str, remote: str, *, input_=None, timeout: float = TIMEOUT_S):
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", host, remote],
               input_=input_, timeout=timeout)


def fail(msg: str) -> int:
    print(f"journal_pull_key_install: REFUSED — {msg}", file=sys.stderr)
    return 1


def put(host: str, path: str, text: str, mode: str = "600") -> bool:
    """Write a small file on `host` atomically (tmp + mv) with `mode`."""
    remote = (f"set -e; umask 077; p={path}; mkdir -p \"$(dirname \"$p\")\"; "
              f"cat > \"$p.tmp\"; chmod {mode} \"$p.tmp\"; mv -f \"$p.tmp\" \"$p\"")
    return admin_ssh(host, remote, input_=text).returncode == 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--box", required=True, help="the box's admin ssh alias on THIS host")
    ap.add_argument("--center", default="meshforge-pro", help="the center's admin ssh alias")
    ap.add_argument("--apply", action="store_true", help="make changes (default: dry run)")
    ap.add_argument("--start", action="store_true", help="also enable --now the pull unit")
    ap.add_argument("--revoke", action="store_true", help="stop the pull and revoke the grant")
    a = ap.parse_args(argv)
    for name, v in (("--box", a.box), ("--center", a.center)):
        if not ALIAS_RE.match(v) or v == "status":   # `journal_pull.py status` is a verb
            print(f"journal_pull_key_install: {name} {v!r} is not an ssh alias", file=sys.stderr)
            return 2
    unit = f"meshforge-journal-pull@{a.box}.service"
    home = str(get_real_user_home())

    if not a.apply:
        print(f"DRY RUN — would {'REVOKE' if a.revoke else 'GRANT'} the journal pull "
              f"{a.box} → {a.center}:")
        if a.revoke:
            print(f"  center  systemctl --user disable --now {unit}; rm {CFG_DIR}/hosts/{a.box}.*"
                  f" (pulled data under {DATA_DIR}/{a.box} is KEPT)")
            print(f"  box     {GRANT_CLI} revoke --fp <journal key fp>")
        else:
            print(f"  center  require {CENTER_PULLER} + {CENTER_TEMPLATE}; key {KEY} "
                  f"(comment {bt.KIND_JOURNAL}:<center hostname>)")
            print(f"  box     require {BOX_WRAPPER}, a journal-reading user and a RAM journal "
                  "(live file under /run/log/journal)")
            print(f"  box     {GRANT_CLI} add --kind {bt.KIND_JOURNAL} ...")
            print(f"  center  {CFG_DIR}/hosts/{a.box}.conf + .known_hosts (from THIS host's "
                  "ssh -G / known_hosts); unit template → ~/.config/systemd/user/")
            print(f"  check   jp-{a.box} id → 126 ; '' streams export ; --after-cursor=<C> "
                  "streams after C, never C")
            if a.start:
                print(f"  start   systemctl --user enable --now {unit}")
                print("  here    this host's crontab: the hourly scripts/journal_pull_check.py, "
                      "if no line runs it")
        print("Re-run with --apply to do it.")
        return 0

    # the center's public key (also needed to revoke: it names the fingerprint)
    r = admin_ssh(a.center, f"cat {KEY}.pub 2>/dev/null; hostname")
    out = r.stdout.strip().split("\n") if r.returncode == 0 else []
    if not out:
        hint = (f"; to withdraw the box's grant without the center: `{GRANT_CLI} list` "
                f"then `revoke --fp <fp>` on {a.box}") if a.revoke else ""
        return fail(f"cannot reach the center {a.center} (rc {r.returncode}){hint}")
    center = center_name(out[-1])
    pub = out[0] if len(out) == 2 else None

    if a.revoke:
        if pub is None:
            return fail(f"no {KEY}.pub on {a.center} — cannot name the grant to revoke; "
                        f"use `{GRANT_CLI} list` + `revoke --fp` on {a.box} by hand")
        try:
            k = bt.parse_noc_pubkey(pub, kind=bt.KIND_JOURNAL)
        except bt.KeyRejected as e:
            return fail(f"{a.center}:{KEY}.pub unusable ({e}) — revoke by hand: "
                        f"`{GRANT_CLI} list` then `revoke --fp <fp>` on {a.box}")
        # every step VERIFIED by a read-back, never by its own rc alone (Fable r2);
        # idempotent: an already-absent piece is said, not failed
        q = shlex.quote(unit)
        # the unit may take up to its TimeoutStopSec (150 s) to stop cleanly
        admin_ssh(a.center, f"systemctl --user disable --now {q}", timeout=200)
        st = admin_ssh(a.center, f"systemctl --user is-active {q}; "
                                 f"systemctl --user is-enabled {q} 2>/dev/null; true")
        states = st.stdout.split()
        if st.returncode != 0 or not states or states[0] in ("active", "activating",
                                                             "deactivating", "reloading"):
            return fail(f"{unit} on {a.center}: still running or unreadable ({states!r})")
        if len(states) > 1 and states[1] in ("enabled", "enabled-runtime"):
            return fail(f"{unit} on {a.center} is still enabled")
        hc = f"{CFG_DIR}/hosts/{shlex.quote(a.box)}"
        r = admin_ssh(a.center, f"rm -f {hc}.conf {hc}.known_hosts && "
                                f"! test -e {hc}.conf && ! test -e {hc}.known_hosts && echo ok")
        if r.stdout.strip() != "ok":
            return fail(f"could not remove {hc}.conf/.known_hosts on {a.center}")
        lst = admin_ssh(a.box, grant_list_cmd())
        if lst.returncode != 0 or not list_shape_ok(lst.stdout):
            return fail(f"`list` on {a.box} unusable — revoke not attempted")
        stamp = time.strftime('%Y-%m-%d %H:%M %Z')
        if not listed(lst.stdout, k.fingerprint):
            print(f"{a.box}: no grant for {k.fingerprint} — already revoked")
        else:
            r = admin_ssh(a.box, grant_revoke_cmd(k.fingerprint))
            if r.returncode != 0:
                return fail(f"revoke on {a.box} rc={r.returncode}: "
                            f"{(r.stdout + r.stderr).strip()[-300:]}")
            lst = admin_ssh(a.box, grant_list_cmd())
            if lst.returncode != 0 or not list_shape_ok(lst.stdout):
                return fail(f"read-back `list` on {a.box} unusable — revoke UNVERIFIED")
            if listed(lst.stdout, k.fingerprint):
                return fail(f"read-back: {k.fingerprint} still listed on {a.box}")
            print(f"TOUCH: {stamp} · {a.box} · journal grant REVOKED {k.fingerprint} "
                  "via box_truth_grant.py (read back: absent)")
        print(f"TOUCH: {stamp} · {a.center} · {unit} disabled + inactive (read back); "
              f"hosts/{a.box}.* removed (read back); data {DATA_DIR}/{a.box} kept")
        others = other_center_grants(lst.stdout, center, k.fingerprint)
        if others:
            # a regenerated center key leaves the OLD grant live (Fable r3)
            return fail(f"{a.box} still lists journal grant(s) for center {center} under "
                        f"another key: {', '.join(others)} — revoke each by hand: "
                        f"`{GRANT_CLI} revoke --fp <fp> --confirm <fp last 8>`")
        return 0

    # 0. LOCAL first: everything THIS host must know about the box, before
    #    any write anywhere (Fable r3: a proxied / unknown-host-key box was
    #    refused only AFTER its grant was written)
    g = run(["ssh", "-G", "--", a.box])
    if g.returncode != 0:
        return fail(f"`ssh -G {a.box}` failed: {g.stderr.strip()[:200]}")
    try:
        gg = parse_ssh_g(g.stdout)
    except ValueError as e:
        return fail(str(e))
    kh_name = gg.get("hostkeyalias") or (gg["hostname"] if gg["port"] == "22"
                                         else f"[{gg['hostname']}]:{gg['port']}")
    khf = os.path.join(home, ".ssh", "known_hosts")
    kh = run(["ssh-keygen", "-F", kh_name, "-f", khf])
    try:
        kh_lines = known_host_lines(kh.stdout)
    except ValueError as e:
        return fail(f"host key for {kh_name} not in {khf} ({e}) — ssh {a.box} once from here")
    # the center will look the key up by the SAME name ssh uses for it
    kh_text = "\n".join(f"{kh_name} {ln.split(' ', 1)[1]}" for ln in kh_lines) + "\n"
    host_conf = render_host_conf(a.box, gg)

    # 1. center: code present, key
    r = admin_ssh(a.center, f"test -f {CENTER_PULLER} && test -f {CENTER_TEMPLATE} && echo ok")
    if r.stdout.strip() != "ok":
        return fail(f"{a.center}'s checkout lacks journal_pull.py / {UNIT_TEMPLATE} — "
                    f"`git -C {REPO} pull --ff-only` there first")
    r = admin_ssh(a.center, f"test -x {JOURNAL_REMOTE} && echo ok")
    if r.stdout.strip() != "ok":
        return fail(f"{a.center} has no {JOURNAL_REMOTE} — "
                    "`sudo apt-get install systemd-journal-remote` there first "
                    "(nothing needs enabling; the pull runs it per box)")
    # a USER unit outlives our ssh session and starts at boot only with
    # linger (Fable r2: --start verified presence, not survival)
    r = admin_ssh(a.center, 'loginctl show-user "$(id -un)" -p Linger --value')
    if r.stdout.strip() != "yes":
        return fail(f"linger is {r.stdout.strip() or 'UNKNOWN'!s} for the center user on "
                    f"{a.center} — its pull would stop at logout and not start at boot; "
                    "`sudo loginctl enable-linger <user>` there first")
    # 2. box: wrapper present + journal-readable user — BEFORE the center key is
    #    made (Fable r4: a refused box left a fresh key behind)
    r = admin_ssh(a.box, f"test -f {shlex.quote(BOX_WRAPPER)} && echo ok")   # run via /bin/bash
    if r.stdout.strip() != "ok":
        return fail(f"{BOX_WRAPPER} is not on {a.box} (deploy first: fleet_sync then fleet_pull)")
    # the forced command runs as this user: without adm / systemd-journal it
    # streams only its OWN user journal — a pull that passes the check and is
    # a gap on nearly every entry (Fable r2)
    r = admin_ssh(a.box, "id -u; id -nG")
    words = r.stdout.split()
    if r.returncode != 0 or not words:
        return fail(f"cannot read the user's groups on {a.box}")
    if words[0] != "0" and not {"adm", "systemd-journal"} & set(words[1:]):
        return fail(f"the user on {a.box} is in neither adm nor systemd-journal — the "
                    "pull would see only its own user journal; add it to one first")
    # RAM-journal boxes only (Fable r8, the operator's 12-09 scope: a disk
    # journal is not given a guarantee we cannot back). A disk journal
    # restored from an older image keeps its id and answers our resume with
    # silence; its new entries would be deduped as held. Refused, named.
    r = admin_ssh(a.box, STORAGE_CHECK)
    live, why = journal_storage_verdict(r.stdout)
    if why:
        return fail(f"{a.box}: {why}")
    if pub is None:
        r = admin_ssh(a.center, f"mkdir -p -m 700 ~/.ssh && ssh-keygen -q -t ed25519 -N '' "
                                f"-C {shlex.quote(bt.KIND_JOURNAL + ':' + center)} -f {KEY} "
                                f"</dev/null && cat {KEY}.pub")
        if r.returncode != 0:
            return fail(f"ssh-keygen on {a.center} rc {r.returncode}: {r.stderr.strip()[:200]}")
        pub = r.stdout.strip()
    try:
        k = bt.parse_noc_pubkey(pub, kind=bt.KIND_JOURNAL)
    except bt.KeyRejected as e:
        return fail(f"{a.center}:{KEY}.pub unusable ({e}) — remove it and re-run")
    if k.comment != f"{bt.KIND_JOURNAL}:{center}":
        return fail(f"key comment {k.comment!r} is not {bt.KIND_JOURNAL}:{center}")


    # 2b. the one writer, read back
    lst = admin_ssh(a.box, grant_list_cmd())
    if lst.returncode != 0 or not list_shape_ok(lst.stdout):
        return fail(f"`list` on {a.box} unusable (rc {lst.returncode})")
    rows = listed(lst.stdout, k.fingerprint)
    live = (f" — the journal grant IS installed on {a.box}; fix and re-run, or withdraw it: "
            f"--box {a.box} --revoke --apply")
    maybe = (f" — the grant MAY be installed on {a.box}; check `{GRANT_CLI} list` there, or "
             f"--box {a.box} --revoke --apply")
    wrote = False
    if not rows:
        r = admin_ssh(a.box, grant_add_cmd(k.line(), center, k.fingerprint[-8:]))
        if r.returncode != 0:
            return fail(f"grant on {a.box} rc={r.returncode}: "
                        f"{(r.stdout + r.stderr).strip()[-400:]}" + maybe)
        wrote = True
        lst = admin_ssh(a.box, grant_list_cmd())
        if lst.returncode != 0 or not list_shape_ok(lst.stdout):
            return fail(f"read-back `list` on {a.box} unusable" + maybe)
        rows = listed(lst.stdout, k.fingerprint)
    if len(rows) != 1 or rows[0][0] != bt.KIND_JOURNAL or "FOREIGN" in rows[0][1]:
        return fail(f"read-back on {a.box}: want exactly 1 {bt.KIND_JOURNAL} grant for "
                    f"{k.fingerprint}, got {rows!r}" + (live if rows else maybe))
    stamp = time.strftime('%Y-%m-%d %H:%M %Z')
    if wrote:
        # recorded NOW: every later refusal leaves this grant live on the box
        print(f"TOUCH: {stamp} · {a.box} · journal grant {k.fingerprint} (kind {bt.KIND_JOURNAL}, "
              f"center {center}) via box_truth_grant.py (read back)")
    else:
        print(f"{a.box}: journal grant {k.fingerprint} already present (read back) — nothing written")

    # 3. center: the pull ssh config (derived in step 0)
    ok = (put(a.center, f"{CFG_DIR}/hosts/{a.box}.conf", host_conf)
          and put(a.center, f"{CFG_DIR}/hosts/{a.box}.known_hosts", kh_text)
          and put(a.center, f"{CFG_DIR}/ssh_config", MAIN_CFG))
    if not ok:
        return fail(f"writing the pull ssh config on {a.center} failed" + live)

    # 4. center: unit template + data dir
    r = admin_ssh(a.center, f"mkdir -p ~/.config/systemd/user {DATA_DIR} && chmod 700 {DATA_DIR} "
                            f"&& install -m 644 {CENTER_TEMPLATE} ~/.config/systemd/user/{UNIT_TEMPLATE} "
                            f"&& systemctl --user daemon-reload && echo ok")
    if r.stdout.strip() != "ok":
        return fail(f"unit install on {a.center} failed: {r.stderr.strip()[:200]}" + live)

    # 5. functional check from the center through the pull config
    jp = f"ssh -F {CFG_DIR}/ssh_config -- jp-{shlex.quote(a.box)}"
    no = admin_ssh(a.center, f"{jp} id >/dev/null 2>&1; echo rc=$?")
    if no.stdout.strip() != "rc=126":
        return fail(f"jp-{a.box} `id` gave {no.stdout.strip()!r}, want rc=126 — the forced "
                    "command is NOT in force or the pull cannot connect" + live)
    yes = admin_ssh(a.center, resume_check_cmd(jp))
    n, why = resume_check_verdict(yes.stdout)
    if why:
        return fail(f"jp-{a.box} resume check: {why}; check the box's "
                    "journal_export_readonly.log" + live)

    # 6. this manager's TUI (Logs ▸ Journal History) asks the center it names here
    cf = os.path.join(home, ".config", "meshforge", "journal_pull", "center")
    os.makedirs(os.path.dirname(cf), mode=0o700, exist_ok=True)
    with open(cf + ".tmp", "w", encoding="utf-8") as fh:
        fh.write(a.center + "\n")
    os.replace(cf + ".tmp", cf)

    print(f"granted {k.fingerprint} on {a.box} (kind {bt.KIND_JOURNAL}, center {center}); "
          f"id rc 126, --after-cursor streamed {n} entr(y/ies) after the cursor")
    print(f"TOUCH: {stamp} · {a.center} · {CFG_DIR}/hosts/{a.box}.conf + .known_hosts, "
          f"{UNIT_TEMPLATE} installed (user)")

    if a.start:
        # is-active right after `enable --now` passes a unit in a restart loop
        # (Fable r4): settle, then require active AND not restarted
        q = shlex.quote(unit)
        r = admin_ssh(a.center, f"systemctl --user enable --now {q} && sleep 15 && "
                                f"test \"$(systemctl --user show -p NRestarts --value {q})\" = 0 && "
                                f"systemctl --user is-active {q}")
        if r.stdout.strip() != "active":
            return fail(f"{unit} did not start on {a.center}: "
                        f"{(r.stdout + r.stderr).strip()[-200:]}" + live)
        print(f"TOUCH: {stamp} · {a.center} · {unit} enabled + started")
        # a pull nobody checks is how one box was copied and six were not
        # (2026-12-22): starting one schedules the hourly check HERE
        scheduled, said = schedule_check()
        if not scheduled:
            return fail(f"the pull runs, but its hourly check is not scheduled: {said}")
        print(f"hourly check on this host: {said}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
