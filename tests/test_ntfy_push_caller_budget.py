"""Every Python caller of scripts/fleet_ntfy_push.sh must give it enough time.

WHY (2026-11-29, the lab Pi): deferred_work_watch.py ran the push with
timeout=20 while the push script's own worst case is curl --max-time 12 +
flock -w 5 + one python record step. One slow ntfy.sh publish got the page
killed mid-flight -> cron FAIL(2), a possibly-duplicated page (the orphaned
curl could still deliver), and the push script's own send record never
written, so `fleet_ntfy_push.sh --check` kept reading failed=0.

Two consumers, one budget (honest_failure_modes #5): the caller timeout is
DERIVED here from the script's own literals, so raising --max-time or the
flock wait fails this test until every caller is raised with it.
"""
import ast
import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUSH = os.path.join(REPO, "scripts", "fleet_ntfy_push.sh")

# ASSERTED, NOT MEASURED: headroom for bash + cat/mkdir + ONE python startup
# and the record's small JSON read/write after the flock is won. Upgrade to a
# measured number by timing a forced-slow push on the smallest fleet box.
OVERHEAD_MARGIN_S = 8

# Callers known on 2026-11-30. Discovery must find at least these, so a
# refactor that hides a caller from the AST walk fails LOUDLY instead of
# passing on zero checked calls (honest_failure_modes #3).
KNOWN_CALLERS = {
    "scripts/deferred_work_watch.py",
    "scripts/bot_deaf_check.py",
    "scripts/claw_direct_snapshot.py",
}
# Files that NAME the push script but never execute it (helpers it runs,
# docs-in-comments). Anything else naming it with no recognised call FAILS.
NOT_CALLERS = {
    "scripts/_ntfy_push_record.py",  # the record step the push script runs
}

_TIMEOUT_KW_FUNCS = {"run", "call", "check_call", "check_output"}
_WAIT_METHODS = {"communicate", "wait"}


def _push_budget_s():
    with open(PUSH, encoding="utf-8") as fh:
        src = fh.read()
    max_time = re.findall(r"--max-time\s+(\d+)", src)
    flock_w = re.findall(r"flock\s+-w\s+(\d+)", src)
    assert len(max_time) == 1, "expected ONE curl --max-time in %s, got %r" % (PUSH, max_time)
    assert len(flock_w) == 1, "expected ONE flock -w in %s, got %r" % (PUSH, flock_w)
    return int(max_time[0]) + int(flock_w[0]) + OVERHEAD_MARGIN_S


def _bindings(tree):
    """name -> value node, for every Assign / AnnAssign to a plain Name."""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out[t.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            out[node.target.id] = node.value
    return out


def _resolve_number(node, binds, depth=0):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.Name) and depth < 5 and node.id in binds:
        return _resolve_number(binds[node.id], binds, depth + 1)
    return None


def _push_call_timeouts(path):
    """(lineno, timeout) per subprocess call whose argv[0] names the push."""
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    tree = ast.parse(src, path)
    binds = _bindings(tree)
    push_names = {n for n, v in binds.items()
                  if "fleet_ntfy_push" in (ast.get_source_segment(src, v) or "")}

    def argv_is_push(arg):
        if isinstance(arg, ast.Name) and isinstance(binds.get(arg.id), ast.List):
            arg = binds[arg.id]                      # cmd = [PUSH, ...]; run(cmd)
        return (isinstance(arg, ast.List) and arg.elts
                and isinstance(arg.elts[0], ast.Name) and arg.elts[0].id in push_names)

    # Popen bound to a name -> the timeout of its .communicate/.wait in the same function
    out = []
    for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        for node in ast.walk(fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.args and argv_is_push(node.args[0])):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            if node.func.attr in _TIMEOUT_KW_FUNCS:
                out.append((node.lineno, _resolve_number(kw.get("timeout"), binds)))
            elif node.func.attr == "Popen":
                calls = [c for c in ast.walk(fn)
                         if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                         and c.func.attr in _WAIT_METHODS]
                # The BOUND is communicate(timeout=); a bare wait() after it is
                # the reap of an already-killed group, not the budget. With no
                # communicate, the wait() is the bound. None anywhere = unbounded.
                bound = [c for c in calls if c.func.attr == "communicate"] or calls
                waits = [_resolve_number({k.arg: k.value for k in c.keywords}.get("timeout"), binds)
                         for c in bound]
                out.append((node.lineno, min(waits, key=lambda w: (w is not None, w or 0)) if waits else None))
    return sorted(set(out))


def _files_naming_push():
    for sub in ("scripts", "src"):
        for root, _dirs, files in os.walk(os.path.join(REPO, sub)):
            for name in files:
                if name.endswith(".py"):
                    path = os.path.join(root, name)
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        if "fleet_ntfy_push" in fh.read():
                            yield os.path.relpath(path, REPO), path


def _all_callers():
    return {rel: calls for rel, path in _files_naming_push()
            if (calls := _push_call_timeouts(path))}


def test_discovery_finds_every_known_caller():
    missing = KNOWN_CALLERS - set(_all_callers())
    assert not missing, "push callers no longer discovered (AST walk blind?): %s" % sorted(missing)


def test_no_file_names_the_push_without_a_recognised_call():
    callers = _all_callers()
    blind = sorted(rel for rel, _ in _files_naming_push()
                   if rel not in callers and rel not in NOT_CALLERS)
    assert not blind, (
        "these files name fleet_ntfy_push but the budget walk recognises no call "
        "in them — teach _push_call_timeouts the new shape, or add to NOT_CALLERS "
        "if they truly never run it: %s" % blind)


def test_every_caller_timeout_covers_the_push_scripts_worst_case():
    budget = _push_budget_s()
    short = []
    for rel, calls in sorted(_all_callers().items()):
        for lineno, timeout in calls:
            if timeout is None or timeout < budget:
                short.append("%s:%d timeout=%r" % (rel, lineno, timeout))
    assert not short, (
        "fleet_ntfy_push.sh can legitimately take ~%d s (curl --max-time + flock -w + "
        "%d s margin); these callers would kill a slow-but-healthy page: %s"
        % (budget, OVERHEAD_MARGIN_S, short))
