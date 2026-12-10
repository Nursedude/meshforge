#!/bin/bash
# Per-minute power/throttle snapshot for a fleet Pi (written on the manager Pi 5).
#
# WHY: vcgencmd get_throttled carries sticky "has-occurred-since-boot"
# under-voltage/throttle bits (0x1000x) that RESET to 0x0 on every reboot.
# A hard reset therefore erases the one signal that would prove whether a
# brownout preceded it. By appending the value to a PERSISTENT file each
# minute, the last-known reading before a hard cut survives the reboot.
#
# Context: 2026-05-28 manager-box hard-reset, cause unproven (power suspected
# but throttle history was already wiped). See the
# 2026-05-28 manager hard-reset memory. Read by future mini-dudeai
# on-boot crash-detect rule.
#
# throttled bit reference (hex):
#   0x1     under-voltage NOW          0x10000  under-voltage HAS occurred
#   0x2     arm freq capped NOW        0x20000  arm freq cap HAS occurred
#   0x4     throttled NOW              0x40000  throttling HAS occurred
#   0x8     soft temp limit NOW        0x80000  soft temp limit HAS occurred
# A clean box reads throttled=0x0. Any nonzero = investigate.
set -u

LOG="${HOME}/power_history.log"
MAX_LINES=20160   # ~14 days at one sample/min; ring-buffered below
TRIM_SLACK=1440   # one day of samples over the cap before a trim (see below)

ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
thr="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2)"
temp="$(vcgencmd measure_temp 2>/dev/null | cut -d= -f2)"
# pmic_read_adc is Pi 5-only; on Pi 3/4 it errors. Grep the =N.NNV pattern so
# unsupported boards (and multi-line error text) cleanly yield empty -> NA.
v5="$(vcgencmd pmic_read_adc EXT5V_V 2>/dev/null | grep -oE '=[0-9.]+V' | head -n1 | tr -d '=V')"

# Workload forensics (added 2026-06-11 after two kernel hard-lockups -> watchdog
# resets during research sessions): was the box under CPU/mem/IO pressure at the
# freeze instant? Fields are APPENDED so existing consumers (mini boot_health,
# operator tails) keep working on the prefix.
load1="$(cut -d' ' -f1 /proc/loadavg 2>/dev/null)"
memavail="$(grep -m1 MemAvailable /proc/meminfo 2>/dev/null | grep -oE '[0-9]+')"
psi_cpu="$(grep -m1 -oE 'avg10=[0-9.]+' /proc/pressure/cpu 2>/dev/null | cut -d= -f2)"
psi_mem="$(grep -m1 -oE 'avg10=[0-9.]+' /proc/pressure/memory 2>/dev/null | cut -d= -f2)"
psi_io="$(grep -m1 -oE 'avg10=[0-9.]+' /proc/pressure/io 2>/dev/null | cut -d= -f2)"

# One writer at a time: a run that appends while another is mid-trim would have
# its line replaced away by the trim's rename (2026-12-09 review: 20 overlapping
# runs at the trim kept 3/20 samples — overlap happens on a stalled box, exactly
# when this record matters). The append always happens; only the TRIM is
# skipped when the lock cannot be had, so no sample is ever dropped for it.
locked=1
if exec 9>>"${LOG}.lock" 2>/dev/null && flock -w 30 9 2>/dev/null; then
  locked=0
fi

printf '%s throttled=%s temp=%s ext5v=%s load1=%s memavail_kb=%s psi10=%s/%s/%s\n' \
  "$ts" "${thr:-NA}" "${temp:-NA}" "${v5:-NA}" \
  "${load1:-NA}" "${memavail:-NA}" "${psi_cpu:-NA}" "${psi_mem:-NA}" "${psi_io:-NA}" >> "$LOG"

# Ring-buffer cap so the file never grows unbounded (sized-maintenance).
# Trim only once the log is a DAY over the cap (2026-12-09): trimming on every
# line over it rewrote the whole ~1.1 MB file each minute once full — measured
# ~1.6 GB/day of SD writes per box (a fleet Pi 4), over the 1-2 GB/day budget alone.
# Now one rewrite a day; the file holds 14-15 days. The trimmed copy keeps the
# log's own mode (mktemp alone would make it 0600).
lines="$(wc -l < "$LOG" 2>/dev/null || echo 0)"
if [ "$locked" -eq 0 ] && [ "${lines:-0}" -gt "$((MAX_LINES + TRIM_SLACK))" ]; then
  tmp="$(mktemp "${LOG}.XXXXXX")" || exit 0
  if tail -n "$MAX_LINES" "$LOG" > "$tmp" && chmod --reference="$LOG" "$tmp"; then
    mv "$tmp" "$LOG"
  else
    rm -f "$tmp"
  fi
fi
[ "$locked" -eq 0 ] && flock -u 9

# ── WHO, not just how much (added 2026-07-24 after the 8th hard reset) ──
#
# The 07-24 reset was fully characterised by the line above and still
# undiagnosable. The record proved the mechanism — MemAvailable fell
# 9.85 -> 5.24 -> 2.56 GB over two minutes while ext5v held 5.03-5.08 V and
# throttled stayed 0x0, so brownout and thermal were positively excluded, and
# the box then died mid-journal-line with ~2.5 GB free and no oom-kill (a
# memory stall starved PID 1 past RuntimeWatchdogUSec=1min and the HARDWARE
# watchdog reset it). But it never recorded WHICH PROCESS was allocating, and
# every other source that could have said so was gone by the time anyone
# looked: /tmp is tmpfs (wiped by the reset), sysstat is ENABLED="false", and
# the kernel's own view died with the box. The culprit is still unidentified.
#
# So under pressure — and ONLY under pressure, this runs every minute — snapshot
# the top RSS holders to a COMPANION file. Deliberately not appended to
# power_history.log: mini-dudeai's boot_health source reads that file's LAST
# LINE as "the last power reading before the cut", so a differently-shaped line
# landing last would silently replace the evidence it surfaces after a crash
# (honest_failure_modes #5 — two consumers of one artifact).
#
# tmpfs is included because it is RAM that the OOM killer cannot reclaim: /tmp
# and /dev/shm are 8 GB each on a 16 GB box, so a runaway writing there can
# exhaust the machine without any process showing a large RSS at all.
TOPLOG="${HOME}/memory_pressure_top.log"
TOP_MAX_LINES=5000

# Fire when either leg says tight. Percent-of-total, not an absolute, because
# the fleet spans 2 GB Pi 4s to a 16 GB Pi 5. Thresholds match
# probe_host_memory_pressure's degraded gate so the two agree by construction.
memtotal="$(grep -m1 MemTotal /proc/meminfo 2>/dev/null | grep -oE '[0-9]+')"
pressure=0
if [ -n "${memtotal:-}" ] && [ -n "${memavail:-}" ] && [ "${memtotal:-0}" -gt 0 ]; then
  # integer percent; avoids any float dependency
  avail_pct=$(( memavail * 100 / memtotal ))
  [ "$avail_pct" -lt 20 ] && pressure=1
else
  avail_pct="NA"
fi
# PSI avg10 above 1.0 — the incident showed 1.04 a full 94s before the reset,
# which is the earliest warning either signal gave.
case "${psi_mem:-0}" in
  ''|NA) : ;;
  *) awk -v v="${psi_mem:-0}" 'BEGIN{exit !(v>1.0)}' 2>/dev/null && pressure=1 ;;
esac

if [ "$pressure" -eq 1 ]; then
  {
    printf '%s PRESSURE avail_pct=%s memavail_kb=%s psi_mem10=%s load1=%s\n' \
      "$ts" "${avail_pct:-NA}" "${memavail:-NA}" "${psi_mem:-NA}" "${load1:-NA}"
    # Top RSS holders. `ps` output is the whole point — if it fails, say so
    # rather than writing nothing (silence here would read as "no big
    # processes", which is exactly the false-healthy this file exists to stop).
    # `args`, not `comm`: comm reports two distinct 600MB+ processes on this box
    # as plain "python", which attributes nothing. Truncated so one runaway with
    # a pathological command line cannot flood the log.
    if ! ps -eo rss,pid,args --sort=-rss 2>/dev/null | head -n 7 \
         | cut -c1-160 | sed 's/^/    /'; then
      printf '    TOP-RSS UNREADABLE (ps failed)\n'
    fi
    # tmpfs is RAM and is NOT reclaimable — a runaway here leaves no RSS trail.
    if ! df -k /tmp /dev/shm /run 2>/dev/null | sed 's/^/    tmpfs /'; then
      printf '    TMPFS UNREADABLE (df failed)\n'
    fi
    # Per-cgroup attribution (added 2026-07-24 after the allocator dig). THE
    # missing view: top-RSS cannot see an aggregate, and a user/agent session
    # that reaches GBs as dozens of ~100MB processes is invisible per-process
    # yet obvious per-cgroup. Measured peaks on this box: ollama.service
    # 5839MB, one session-N.scope 3965MB — the latter being exactly the class
    # the 07-24 reset implicated and the one no per-process view would name.
    if [ -d /sys/fs/cgroup ]; then
      find /sys/fs/cgroup -name memory.current 2>/dev/null | while read -r f; do
        v="$(cat "$f" 2>/dev/null)" || continue
        case "$v" in ''|*[!0-9]*) continue ;; esac
        [ "$v" -gt 104857600 ] || continue      # >100MB only; keep it readable
        printf '    cgroup %6s MB  %s\n' "$((v/1048576))" "$(dirname "${f#/sys/fs/cgroup/}")"
      done | sort -rn -k2 | head -n 6
    else
      printf '    CGROUP ATTRIBUTION UNAVAILABLE (no cgroup2 mount)\n'
    fi
    # Non-RSS places memory hides: tmpfs/shm is charged to no process and the
    # OOM killer cannot reclaim it; slab is kernel-side. If the allocation went
    # here, every process looks small and top-RSS names nothing.
    grep -E '^(Shmem|Slab|SReclaimable|SUnreclaim|Dirty|SwapFree|SwapTotal|Committed_AS):' \
      /proc/meminfo 2>/dev/null | awk '{printf "    meminfo %-14s %8.0f MB\n", $1, $2/1024}' \
      || printf '    MEMINFO EXTRA UNREADABLE\n'
  } >> "$TOPLOG" 2>/dev/null

  toplines="$(wc -l < "$TOPLOG" 2>/dev/null || echo 0)"
  if [ "${toplines:-0}" -gt "$TOP_MAX_LINES" ]; then
    ttmp="$(mktemp "${TOPLOG}.XXXXXX")" || exit 0
    tail -n "$TOP_MAX_LINES" "$TOPLOG" > "$ttmp" && mv "$ttmp" "$TOPLOG"
  fi
fi
