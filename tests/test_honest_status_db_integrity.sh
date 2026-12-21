#!/usr/bin/env bash
# honest_status.sh — the `db integrity` leg (2026-12-20).
#
# Drives the REAL leg block extracted from the script (NOT the whole script:
# sourcing it runs a fleet-wide probe) with run_on stubbed per box, through the
# REAL `utils.db_integrity --judge`. Asserts which printer the leg called:
# damage must FAIL, blindness must never PASS, a no-checkout box is NOT checked (WARN).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
# Overridable so this pin can itself be DRILLED against a planted-violation copy.
SCRIPT="${HS_DBI_SCRIPT:-$HERE/../scripts/honest_status.sh}"
REPO="$(cd "$HERE/.." && pwd)"
fails=0
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

BLOCK="$TMP/dbi_block.sh"
awk '/^# --- db integrity ---/{f=1} f{print} f&&/^esac$/{exit}' "$SCRIPT" > "$BLOCK"
if ! grep -q 'utils.db_integrity --judge' "$BLOCK" || ! grep -q '^esac$' "$BLOCK"; then
    echo "FAIL could not extract the db integrity block from $SCRIPT"
    echo "SOME FAILED (1 assertion(s))"; exit 1
fi

CLEAN='{"v":3,"checked":4,"ok":4,"damaged":[],"unobservable":[],"elapsed_s":0.5}'
DAMAGED='{"v":3,"checked":4,"ok":3,"damaged":[{"path":"~/.config/meshforge/messages.db","detail":"malformed"}],"unobservable":[],"elapsed_s":0.5}'

# Fixture per box: $FIX/<box> holds what the box prints (incl. DBIRC=) — absent
# = unreachable; $FIX/<box>.hang = the box prints, then stalls (never exits).
# A fake ssh EXECUTABLE (not a function) so the leg's REAL `timeout` wraps it.
FAKE_SSH="$TMP/fake_ssh"
cat > "$FAKE_SSH" <<'SSHEOF'
#!/usr/bin/env bash
cat "$FIX/$1" 2>/dev/null
[ -f "$FIX/$1.hang" ] && exec sleep 60
# .holdpipe = exit at once but leave a descendant holding stdout (r5 #7)
[ -f "$FIX/$1.holdpipe" ] && { sleep 25 & }
exit 0
SSHEOF
chmod +x "$FAKE_SSH"
SSH="$FAKE_SSH"; SELF="__not_a_fleet_box__"; export FIX
HS_DBI_BOX_TIMEOUT=2
fleet_posture_is_silent() { [ "$1" = "${DORMANT_BOX:-}" ]; }
ok()    { LEG="PASS|$2"; }
bad()   { LEG="FAIL|$2"; }
warnf() { LEG="WARN|$2"; }
unk()   { LEG="UNKNOWN|$2"; }

# $1 label  $2 expected verdict  $3 substring the detail must carry ("" = none)
expect() {
    local HS_TMP="$TMP/hs.$RANDOM"; mkdir -p "$HS_TMP"; LEG=""
    . "$BLOCK"
    local v="${LEG%%|*}" d="${LEG#*|}"
    if [ "$v" = "$2" ] && { [ -z "$3" ] || [[ "$d" == *"$3"* ]]; }; then
        echo "ok   $1 -> $v"
    else
        echo "FAIL $1 expected $2 (detail ~ '$3'), got '$LEG'"; fails=$((fails+1))
    fi
}

newfix() { FIX="$TMP/fix.$RANDOM"; mkdir -p "$FIX"; export FIX; }

newfix; FLEET_SSOT=1; BOXES="moc moc3"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"; printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc3"
expect "all clean"                PASS "8 DB(s) on 2 box(es)"

printf '%s\nDBIRC=10\n' "$DAMAGED" > "$FIX/moc3"
expect "one box damaged"          FAIL "moc3:~/.config/meshforge/messages.db"

newfix; BOXES="moc kiai"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"     # kiai: no fixture = unreachable
expect "unreachable box"          WARN "kiai(no summary"

newfix; BOXES="moc meshanchor-server"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"; echo NOREPO > "$FIX/meshanchor-server"
expect "no-checkout box is unchecked" WARN "meshanchor-server(no MeshForge checkout"

newfix; BOXES="moc moc4"; DORMANT_BOX=moc4
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"
expect "dormant box skipped+named" PASS "moc4:dormant"
DORMANT_BOX=""

newfix; BOXES="moc"; FLEET_SSOT=0
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"
expect "no fleet SSOT never PASS" UNKNOWN "no fleet_hosts SSOT"
FLEET_SSOT=1

newfix; BOXES="lehua"
printf 'Traceback\nModuleNotFoundError: No module named utils.db_integrity\nDBIRC=1\n' > "$FIX/lehua"
expect "module absent (pre-deploy)" UNKNOWN "lehua(unparseable summary, rc=1)"

newfix; BOXES="moc moc3"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"; printf '%s\n' "$CLEAN" > "$FIX/moc3"; : > "$FIX/moc3.hang"
t0=$SECONDS; sleep 8 & _bg=$!
expect "stalled box bounded locally" WARN "moc3(rc=255"
el=$((SECONDS-t0)); kill "$_bg" 2>/dev/null; wait "$_bg" 2>/dev/null
if [ "$el" -le 5 ]; then echo "ok   leg returned in ${el}s (box bound 2s; an unrelated 8s child not awaited)"
else echo "FAIL leg took ${el}s — a stalled box or an unrelated child held the gate"; fails=$((fails+1)); fi

newfix; BOXES="moc moc3"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"; printf 'NOREPO\n%s\nDBIRC=10\n' "$DAMAGED" > "$FIX/moc3"
expect "NOREPO beside a damaged summary is NOT by-design" FAIL "moc3:~/.config/meshforge/messages.db"

newfix; BOXES="moc"
printf '%s\nDBIRC=2\n' '{"v":3,"checked":2,"ok":0,"damaged":[],"unobservable":[{"path":"~/a.db","detail":"owner"},{"path":"~/b.db","detail":"owner"}]}' > "$FIX/moc"
expect "all DBs unobservable is never PASS/WARN-ok" UNKNOWN "nothing verified"

newfix; BOXES="moc kiai"
printf '%s\nDBIRC=10\n' "$DAMAGED" > "$FIX/moc"; printf '%s\nDBIRC=0\n' '{"v":3,"checked":1,"ok":0,"damaged":["x"],"unobservable":[]}' > "$FIX/kiai"
expect "a malformed box cannot mask real damage" FAIL "moc:~/.config/meshforge/messages.db"

newfix; BOXES="moc"; FLEET_SSOT=0
printf '%s\nDBIRC=2\n' '{"v":3,"checked":3,"ok":2,"damaged":[],"unobservable":[{"path":"~/x.db","detail":"SQLITE_BUSY"}]}' > "$FIX/moc"
expect "no SSOT + a blind DB is never greener than no SSOT clean" UNKNOWN "no fleet_hosts SSOT"
FLEET_SSOT=1


newfix; BOXES="moc moc3"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"; printf '%s\n%s\nDBIRC=0\n' "$DAMAGED" "$CLEAN" > "$FIX/moc3"
expect "two summary lines from one box are not trusted (r3 #4)" FAIL "moc3:~/.config/meshforge/messages.db"


newfix; BOXES="moc moc3"
printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc"; printf '%s\nDBIRC=0\n' "$CLEAN" > "$FIX/moc3"; : > "$FIX/moc3.holdpipe"
t0=$SECONDS
expect "a descendant holding the pipe" PASS "8 DB(s)"
el=$((SECONDS-t0))
if [ "$el" -le 6 ]; then echo "ok   held pipe did not hold the gate (${el}s)"
else echo "FAIL held pipe held the gate ${el}s (r5 #7)"; fails=$((fails+1)); fi

if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; fi
echo "SOME FAILED ($fails assertion(s))"; exit 1
