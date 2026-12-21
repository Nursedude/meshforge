# soak_gate.sh — fleet_sync's REL-1 soak gate (2026-12-21). Sourced, not run.
#
# Operator 12-21: "gaps are one thing being blind another. knowledge is
# power" / "try to avoid gaps". The rule "deploy N has a FULL honest_status
# exit 0 (or a ruling) BEFORE deploy N+1" lived only in prose and memory and
# was broken twice (12-15 a31c9200 over 85d734b4; 12-21 13ff1210 over
# 87581601) — each cost an operator ruling. This makes the deployer ask the
# soak reader first: would deploying HEAD supersede the fleet's newest deploy
# before it is verified? A ledger-only HEAD folds into it and always passes.
#
# soak_gate_check <repo> <host>...
#   Hosts = fleet_hosts.sh's resolved FLEET_HOSTS_LIST (ONE parser — review
#   r1 F3); this box is dropped, exactly as honest_status's PEERS. The sha
#   judged is origin/main — what the fleet pulls — and a local HEAD that is
#   not origin/main is refused (review r1 F4: the gate judged an unpushed
#   HEAD while the boxes pulled a different sha).
#   rc 0  allowed (the reader's verdict line on stdout)
#   rc 1  REFUSED — the reader said FAIL, or UNKNOWN (never a pass), or it
#         could not run; the reason and the override are said on stderr.

soak_gate_check() {
    local repo="$1" head target me h out rc
    shift
    local -a peers=()
    if ! head="$(git -C "$repo" rev-parse HEAD 2>/dev/null)" || [ -z "$head" ]; then
        echo "soak gate: REFUSED — HEAD of $repo unreadable (override: --allow-soak-gap)" >&2
        return 1
    fi
    # review r2 F2: boxes pull the REAL remote — a stale local ref judged a
    # sha that was not the one deployed. Fetch first; a failed fetch refuses.
    if ! timeout 60 git -C "$repo" fetch -q origin main 2>/dev/null; then
        echo "soak gate: REFUSED — git fetch origin main failed: cannot see what the fleet" \
             "will pull (override: --allow-soak-gap)" >&2
        return 1
    fi
    if ! target="$(git -C "$repo" rev-parse origin/main 2>/dev/null)" || [ "$target" != "$head" ]; then
        echo "soak gate: REFUSED — local HEAD ${head:0:8} is not origin/main ${target:0:8}" \
             "(the fleet pulls origin/main: push, or pull, first; override: --allow-soak-gap)" >&2
        return 1
    fi
    if [ ! -f "$repo/scripts/soak_rows_check.py" ]; then
        # r3 N4: python's own exit 2 for a missing file is not the reader's UNKNOWN
        echo "soak gate: REFUSED — soak_rows_check did not run: $repo/scripts/soak_rows_check.py" \
             "missing (override: --allow-soak-gap)" >&2
        return 1
    fi
    me="$(hostname 2>/dev/null || echo localhost)"
    for h in "$@"; do [ "$h" = "$me" ] || peers+=("$h"); done
    out="$(timeout 150 python3 "$repo/scripts/soak_rows_check.py" --repo "$repo" \
           --before-deploy "$target" --hosts "${peers[@]}" 2>&1)"
    rc=$?
    case "$rc" in
        0) echo "soak gate: PASS — $out"; return 0 ;;
        1) echo "soak gate: REFUSED — $out" >&2 ;;
        2) echo "soak gate: REFUSED (UNKNOWN is never a pass) — $out" >&2 ;;
        *) echo "soak gate: REFUSED — soak_rows_check did not run (rc $rc): $out" >&2 ;;
    esac
    echo "soak gate: write the row + run the FULL honest_status on the fleet's newest deploy," \
         "or get an operator ruling; override deliberately with --allow-soak-gap" >&2
    return 1
}
