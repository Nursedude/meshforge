"""COMPUTE-1: split one repo's whole test suite over the enrolled workers.

Pure decisions only, no ssh and no git (scripts/compute_job.py does those):
which file runs where, and what all the parts together prove.

THE CLAIM IS "THE WHOLE SUITE PASSED", so the judge never adds up what came
back. It starts from the test files the COMMIT holds: each must appear in some
part's junit, or the answer is unknown. (Measured 2026-12-25 on both repos:
every test file yields at least one case, a skipped module included.)
"""
from __future__ import annotations

import math
import statistics
import xml.etree.ElementTree as ET
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

#: A test file with this line runs alone, after the parts: it measures speed.
ALONE_MARK = "# compute-suite: alone"
#: Seconds for a file nobody has timed, and what every file costs besides.
UNTIMED_S, FILE_OVERHEAD_S = 0.3, 0.1
MAX_FAILED_NAMES, MAX_NAME = 50, 300
#: The end of each failure's text: a worker keeps only its last few jobs.
MAX_REASON = 1500

#: {file: (seconds, skipped, tests)}
Files = Dict[str, Tuple[float, int, int]]


class Part(NamedTuple):
    worker: str
    files: Tuple[str, ...]


class Result(NamedTuple):
    part: Part
    outcome: str                    # utils.compute_job.OUTCOMES
    reasons: List[str]
    counts: Optional[dict]
    files: Files
    failed: List[str]
    texts: Dict[str, str] = {}      # failed test: why


def is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


def slots(nproc: int) -> int:
    """Parts at once: three quarters of the cores, or timed tests go wrong."""
    return min(16, max(1, nproc * 3 // 4))


def per_file(junit: bytes, files: Iterable[str]) -> Tuple[Files, Dict[str, str]]:
    """What each file did, and the tests that failed with the end of the reason."""
    modules = {f[:-3].replace("/", "."): f for f in files}
    out: Dict[str, Tuple[float, int, int]] = {}
    failed: Dict[str, str] = {}
    for case in ET.fromstring(junit).iter("testcase"):
        # a module skipped as a whole has no classname, only its name
        cls, name = case.get("classname") or "", case.get("name") or ""
        at = cls or name
        bad = [e for e in case if e.tag in ("failure", "error")]
        if bad and len(failed) < MAX_FAILED_NAMES:
            failed[f"{cls}::{name}"[:MAX_NAME]] = "\n".join(
                e.text or e.get("message") or "" for e in bad)[-MAX_REASON:]
        while at and at not in modules:
            at = at.rpartition(".")[0]
        if not at:
            continue
        try:
            took = float(case.get("time") or 0)
        except ValueError:
            took = 0.0
        # a worker's text: absurd is nothing, and no sum of them is infinite
        took = took if 0 <= took <= 86400 else 0.0
        s, k, n = out.get(modules[at], (0.0, 0, 0))
        out[modules[at]] = (s + took, k + (case.find("skipped") is not None), n + 1)
    return {f: (round(s, 3), k, n) for f, (s, k, n) in out.items()}, failed


def skip_rank(t: Tuple[float, int, int]) -> float:
    """How much a worker skipped of a file. A file skipped WHOLE is one entry in
    the junit however many tests it holds, so it ranks below any other."""
    _s, skipped, tests = t
    return math.inf if tests and skipped >= tests else skipped


def _speed(worker: str, times: Dict[str, Files]) -> float:
    """How slow a worker is beside the others, from files both have run."""
    mine = times.get(worker, {})
    ratios = [mine[f][0] / t[0] for w, theirs in times.items() if w != worker
              for f, t in theirs.items() if f in mine and t[0] > .05 and mine[f][0] > .05]
    return statistics.median(ratios) if ratios else 1.0


def plan(files: Iterable[str], room: Dict[str, int], times: Dict[str, Files]) -> List[Part]:
    """Every file in exactly one part. Longest first, to the part that would end
    first. A worker known to skip more of a file than another here never gets it;
    one that never ran the file is tried before a known skip is accepted."""
    if not room:
        raise ValueError("no worker to run on")
    speed = {w: _speed(w, times) for w in room}

    def cost(w: str, f: str) -> float:
        if f in times.get(w, {}):
            return times[w][f][0] + FILE_OVERHEAD_S
        known = [t[f][0] for t in times.values() if f in t]
        return (max(known) * speed[w] if known else UNTIMED_S) + FILE_OVERHEAD_S

    parts = [(w, i) for w in sorted(room) for i in range(room[w])]
    load = dict.fromkeys(parts, 0.0)
    got: Dict[tuple, List[str]] = {p: [] for p in parts}
    for f in sorted(set(files), key=lambda f: (-max(cost(w, f) for w in room), f)):
        skips = {w: skip_rank(times[w][f]) if f in times.get(w, {}) else 0 for w in room}
        least = min(skips.values())
        p = min((p for p in parts if skips[p[0]] <= least),
                key=lambda p: load[p] + cost(p[0], f))
        load[p] += cost(p[0], f)
        got[p].append(f)
    return [Part(p[0], tuple(sorted(got[p]))) for p in parts if got[p]]


def judge(files: Iterable[str], results: List[Result]) -> Tuple[str, List[str], dict]:
    """(outcome, reasons, counts) for the WHOLE suite. A failed test is a fact
    whatever else is missing; a pass needs every part and every file."""
    counts = dict.fromkeys(("tests", "failures", "errors", "skipped"), 0)
    why: List[str] = []
    seen = set()
    for r in results:
        seen |= {f for f, (_s, _k, n) in r.files.items() if n > 0}
        for k in counts:
            counts[k] += (r.counts or {}).get(k, 0)
        if r.outcome not in ("pass", "fail"):
            why.append(f"a part on {r.part.worker} ({len(r.part.files)} files) gave no verdict: "
                       + "; ".join(r.reasons))
    missing = sorted(set(files) - seen)
    if missing:
        why.append(f"{len(missing)} test file(s) in no result: " + ", ".join(missing[:5]))
    if any(r.outcome == "fail" for r in results):
        return "fail", why, counts
    if why or not results:
        return "refused", why or ["nothing ran"], counts
    return "pass", [], counts


def known_times(times: Dict[str, Files], then: Dict[str, str], now: Dict[str, str]) -> Dict[str, Files]:
    """What still holds of the measured times. A worker whose env changed since
    may skip nothing it skipped then, so those files are untried there again."""
    return {w: {f: t for f, t in fs.items() if not t[1] or w not in now or then.get(w) == now[w]}
            for w, fs in times.items()}


def ran_nothing(results: List[Result]) -> List[str]:
    """Files whose every test was skipped: the pass says nothing about them."""
    return sorted({f for r in results for f, t in r.files.items() if skip_rank(t) == math.inf})


def more_skips(results: List[Result], times: Dict[str, Files]) -> List[str]:
    """Files that skipped more tests here than the best earlier run anywhere."""
    out = []
    for r in results:
        for f, now in sorted(r.files.items()):
            best = min((skip_rank(t[f]) for t in times.values() if f in t), default=math.inf)
            if skip_rank(now) > best:
                what = "the WHOLE file" if skip_rank(now) == math.inf else now[1]
                out.append(f"{f} on {r.part.worker}: {what} skipped, {best} before")
    return out
