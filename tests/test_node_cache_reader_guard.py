"""Guard: the gateway node cache has ONE reader — utils.node_cache_reader.

REL-1 SD split (12-16): the gateway is moving to a full snapshot every
1800 s plus a hot sibling every 300 s. A reader that opens node_cache.json /
rns_nodes.json directly sees last_seen up to 30 min stale — silently, and the
LXMF propagation probe judges a verdict on it. This scan fails on a new
direct read so the next reader cannot bypass the overlay.

Scope: read-mode ``open(X)`` / ``X.open()`` / ``X.read_text()`` in src/
whose path expression — or the local or module-level variable's assigned
value it names — mentions the node cache. Also ``.read_bytes()`` and ``r+``. Writers and the seam itself are allowlisted, each
with a reason. NOT caught (stated blind spots, not passes — Fable r1):
``self.x``/class attributes, a path passed into a helper as a parameter,
``io.open``, two-hop variables, walrus/tuple/for targets, ``.stat()`` mtime
freshness reads.
"""
import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"

_CACHE = re.compile(
    r"node_cache\.json|rns_nodes\.json|NODE_CACHE_REL|RNS_NODES_CACHE_REL"
    r"|rns_nodes_cache_path|get_cache_file|node_cache_hot|rns_nodes_hot|node_cache\.hot|rns_nodes\.hot")

ALLOWED = {
    # The seam.
    "utils/node_cache_reader.py": "the one reader",
    # Second WRITER (TUI set-position read-modify-write). Slice 3 routes it
    # through the writer seam; until then it reads the full file on purpose.
    "launcher_tui/handlers/rns_menu.py": "second writer — slice 3",
}


def _is_read_mode(call: ast.Call, mode_pos: int) -> bool:
    mode = None
    if len(call.args) > mode_pos and isinstance(call.args[mode_pos], ast.Constant):
        mode = call.args[mode_pos].value
    for kw in call.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            mode = kw.value.value
    # "r+" READS (read-modify-write), so it counts; "w"/"a"/"x" alone do not.
    return mode is None or "r" in str(mode)


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _own_nodes(scope):
    """Nodes in ``scope`` excluding nested function bodies — so a local
    variable resolves against ITS function's assignments only (a ``path``
    holding gateway.json is not the ``path`` holding the cache next door)."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, _SCOPES):
            stack.extend(ast.iter_child_nodes(n))


def direct_cache_reads(source: str):
    tree = ast.parse(source)
    scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, _SCOPES)]
    module_assigned = _assignments(source, list(_own_nodes(tree)))
    hits = []
    for scope in scopes:
        own = list(_own_nodes(scope))
        # A function sees its own locals AND module-level constants (Fable
        # r1: ``CACHE = ...node_cache.json`` opened inside a function).
        inherited = {} if scope is tree else module_assigned
        hits.extend(_scope_reads(source, own, inherited))
    return sorted(hits)


def _assignments(source, nodes):
    assigned = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            seg = ast.get_source_segment(source, node.value) or ""
            for t in node.targets:
                if isinstance(t, ast.Name):
                    assigned[t.id] = assigned.get(t.id, "") + " " + seg
    return assigned


def _scope_reads(source, nodes, inherited):
    assigned = dict(inherited)
    for name, seg in _assignments(source, nodes).items():
        assigned[name] = assigned.get(name, "") + " " + seg

    def mentions_cache(expr) -> bool:
        seg = ast.get_source_segment(source, expr) or ""
        if _CACHE.search(seg):
            return True
        names = {n.id for n in ast.walk(expr) if isinstance(n, ast.Name)}
        return any(_CACHE.search(assigned.get(n, "")) for n in names)

    hits = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Name) and f.id == "open" and node.args:
            if _is_read_mode(node, 1) and mentions_cache(node.args[0]):
                hits.append(node.lineno)
        elif isinstance(f, ast.Attribute) and f.attr in ("open", "read_text", "read_bytes"):
            if f.attr == "open" and not _is_read_mode(node, 0):
                continue
            if mentions_cache(f.value):
                hits.append(node.lineno)
    return hits


def test_no_direct_node_cache_reads_outside_the_seam():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in ALLOWED:
            continue
        text = path.read_text(encoding="utf-8")
        # Exact pre-filter, not sampling: every hit needs a _CACHE match in
        # the file's text, so a file without one cannot hit. Keeps the scan
        # well under CI's 30 s/test cap (full AST of src/ measured 32 s).
        if not _CACHE.search(text):
            continue
        for line in direct_cache_reads(text):
            offenders.append(f"src/{rel}:{line}")
    assert not offenders, (
        "Direct node-cache read(s) bypass utils.node_cache_reader."
        "load_node_cache (no hot overlay → last_seen up to 30 min stale):\n  "
        + "\n  ".join(offenders))


def test_guard_catches_the_shapes_it_claims():
    """The guard's own red: each shape it claims to catch, caught."""
    direct = 'with open(home / "node_cache.json") as f:\n    json.load(f)\n'
    via_var = ('p = MeshForgePaths.rns_nodes_cache_path()\n'
               'with open(p) as f:\n    json.load(f)\n')
    method = 'data = get_cache_file().read_text()\n'
    write = 'with open(home / "node_cache.json", "w") as f:\n    f.write(x)\n'
    other = 'with open(home / "mqtt_nodes.json") as f:\n    json.load(f)\n'
    # Same variable name, different functions: only the cache one is a hit.
    scoped = ('def a():\n    path = join(home, RNS_NODES_CACHE_REL)\n'
              '    with open(path) as f:\n        json.load(f)\n'
              'def b():\n    path = join(home, "gateway.json")\n'
              '    with open(path) as f:\n        json.load(f)\n')
    assert direct_cache_reads(scoped) == [3]
    assert direct_cache_reads(direct) == [1]
    assert direct_cache_reads(via_var) == [2]
    assert direct_cache_reads(method) == [1]
    assert direct_cache_reads(write) == []
    assert direct_cache_reads(other) == []


def test_allowlist_entries_still_exist():
    for rel in ALLOWED:
        assert (SRC / rel).is_file(), f"stale allowlist entry: {rel}"


def test_guard_catches_fable_r1_blind_spots():
    module_const = ('CACHE = home / "node_cache.json"\n'
                    'def load():\n    with open(CACHE) as f:\n        return f.read()\n')
    read_bytes = 'raw = get_cache_file().read_bytes()\n'
    rmw = 'with open(home / "node_cache.json", "r+") as f:\n    f.read()\n'
    assert direct_cache_reads(module_const) == [3]
    assert direct_cache_reads(read_bytes) == [1]
    assert direct_cache_reads(rmw) == [1]
