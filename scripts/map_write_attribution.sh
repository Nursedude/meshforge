#!/bin/bash
# map_write_attribution.sh — WHO writes to the SD card, by file, with NO payload.
#
#   scripts/map_write_attribution.sh io     [SECONDS] [PID]   # default: 900 s, meshforge-map's MainPID
#   scripts/map_write_attribution.sh cache  [PATH]            # map_nodes.geojson composition
#
# io:    samples /proc/<pid>/io write_bytes every 10 s and runs
#        `strace -s 0` (no buffer contents recorded) for the window, then prints
#        per-file totals: path, syscall, calls, bytes, and every 10 s bucket
#        with > 1 MB written. Paths + counts only.
#        /proc write_bytes = the PID's own threads, NOT child processes, and
#        block-layer only (tmpfs writes read 0); strace -f does follow children.
#        Smoke-tested 2026-12-02: a 3×4 MB dd child read 12.0 MB / 3 fsync.
# cache: feature counts + serialized MB grouped by (network, source_origin,
#        federated). Never prints ids, names, positions or message text.
#
# Built 2026-12-02 for the SoT lab Pi SD-card arc: the measurement that
# attributed ~99% of the map's writes to the 30 MB last-known cache rewrite.
# Read-only on the target; writes only under a mktemp dir it removes.
# Exit: 0 measured · 2 could not measure (UNKNOWN — never a pass).
set -uo pipefail

mode=${1:-io}

case "$mode" in
io)
    secs=${2:-900}
    pid=${3:-$(systemctl show meshforge-map -p MainPID --value 2>/dev/null)}
    [[ "$secs" =~ ^[0-9]+$ ]] && (( secs >= 10 && secs <= 3600 )) || { echo "UNKNOWN: SECONDS must be 10..3600"; exit 2; }
    [[ "$pid" =~ ^[0-9]+$ ]] && (( pid > 1 )) && [[ -r /proc/$pid/io ]] || { echo "UNKNOWN: pid '$pid' not readable (/proc/<pid>/io)"; exit 2; }
    command -v strace >/dev/null || { echo "UNKNOWN: strace not installed"; exit 2; }
    tmp=$(mktemp -d) || exit 2
    trap 'rm -rf "$tmp"' EXIT
    echo "pid $pid ($(tr '\0' ' ' < /proc/$pid/cmdline | cut -c1-60)) · ${secs}s from $(date +%T)"
    timeout "$secs" strace -f -qq -y -s 0 -e trace=write,pwrite64,writev,fsync,fdatasync,rename,renameat2,unlink \
        -p "$pid" -o "$tmp/st" 2>"$tmp/st.err" &
    spid=$!
    wb() { awk '/^write_bytes/{print $2}' "/proc/$pid/io" 2>/dev/null; }
    w0=$(wb); prev=$w0
    for ((t = 10; t <= secs; t += 10)); do
        timeout 10 tail -f /dev/null
        cur=$(wb); [[ -z "$cur" ]] && { echo "UNKNOWN: pid $pid exited mid-window"; exit 2; }
        d=$(( (cur - prev) / 1048576 )); (( d >= 1 )) && echo "  $(date +%T) +${d} MB"
        prev=$cur
    done
    wait "$spid" 2>/dev/null
    echo "write_bytes total: $(( (prev - w0) / 1048576 )) MB in ${secs}s (/proc, block-layer)"
    if [[ ! -s "$tmp/st" ]]; then
        echo "UNKNOWN: strace recorded nothing ($(head -c 200 "$tmp/st.err"))"; exit 2
    fi
    echo "by file (strace, no payload):"
    grep -oE '(write|pwrite64|writev|fsync|fdatasync|rename|renameat2|unlink)\([0-9]+<[^>]*>[^=]*= -?[0-9]+' "$tmp/st" \
      | sed -E 's/^([a-z0-9]+)\([0-9]+<([^>]*)>.*= (-?[0-9]+)$/\1\t\2\t\3/' \
      | sed -E 's/socket:\[[0-9]+\]/socket/; s/pipe:\[[0-9]+\]/pipe/; s/\.[A-Za-z0-9_]{8}\.tmp/.XXXXXXXX.tmp/' \
      | awk -F'\t' '{k=$2" "$1; n[k]++; if ($1 ~ /write/ && $3 > 0) b[k]+=$3}
                    END {for (k in n) printf "%12.1f MB %7d  %s\n", b[k]/1048576, n[k], k}' \
      | sort -rn | head -25
    ;;
cache)
    path=${2:-$HOME/.local/share/meshforge/map_nodes.geojson}
    [[ -r "$path" ]] || { echo "UNKNOWN: $path not readable"; exit 2; }
    python3 -I - "$path" <<'EOF'
import collections, json, os, sys
p = sys.argv[1]
g = json.load(open(p))
fs = g.get("features") or []
n = collections.Counter(); b = collections.Counter()
for f in fs:
    pr = f.get("properties") or {}
    k = (str(pr.get("network")), str(pr.get("source_origin")),
         "federated" if (pr.get("federated") or pr.get("federated_from")) else "local")
    n[k] += 1
    b[k] += len(json.dumps(f))
print(f"{p}: {os.path.getsize(p)/1e6:.1f} MB, {len(fs)} features")
for k, v in n.most_common(20):
    print(f"{v:7d} {b[k]/1e6:7.1f} MB  {' / '.join(k)}")
EOF
    ;;
*)
    echo "usage: $0 io [SECONDS] [PID] | cache [PATH]"; exit 2 ;;
esac
