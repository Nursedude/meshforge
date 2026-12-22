#!/bin/bash
# Share a USB GPS that gpsd already owns with meshtasticd (firmware < 2.8.3 has
# no gpsd support of its own). ONE installer: the TUI and update.sh call it.
#
#   gps_bridge_setup.sh status    what is installed, and is it feeding
#   gps_bridge_setup.sh check     could install work here? says why not
#   gps_bridge_setup.sh install   opt in on this box (root)
#   gps_bridge_setup.sh refresh   update files, and a running bridge that keeps the
#                                 radio's port, ONLY where installed (root)
#   gps_bridge_setup.sh remove    undo (root)
#
# It never restarts the radio: it says when that is owed.
# Exit: 0 ok · 1 failed or refused, nothing left half-installed · 2 usage
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
R="${MF_GPS_ROOT:-}"                      # tests point this at a sandbox
UNIT=meshforge-gps-bridge.service
UNIT_DST="$R/etc/systemd/system/$UNIT"
DROP_DST="$R/etc/systemd/system/meshtasticd.service.d/60-gps-bridge.conf"
CONF="$R/etc/meshtasticd/config.yaml"
YAML_DST="$R/etc/meshtasticd/config.d/meshforge-gps.yaml"
LINK="${MF_GPS_LINK:-/run/meshforge-gps/nmea}"
WAIT_S="${MF_GPS_WAIT_S:-20}"
OWED="restart meshtasticd to apply (its GPS search takes about a minute)"

die() { echo "gps_bridge: $*" >&2; exit 1; }
need_root() { [ -n "$R" ] || [ "$(id -u)" = 0 ] || die "needs root (sudo)"; }

put() {  # src dst: write only on difference, atomically; prints what changed
    local body; body="$(sed "s#/opt/meshforge/#${HERE}/#g" "$1")" || return 1
    [ "$(cat "$2" 2>/dev/null)" = "$body" ] && return 0
    mkdir -p "$(dirname "$2")" && printf '%s\n' "$body" > "$2.mf-tmp.$$" \
        && chmod 644 "$2.mf-tmp.$$" && mv "$2.mf-tmp.$$" "$2" && echo "  wrote $2"
}
put_units() {
    put "$HERE/templates/systemd/$UNIT" "$UNIT_DST" \
        && put "$HERE/templates/systemd/meshtasticd.service.d/60-gps-bridge.conf" "$DROP_DST"
}
count() { local n=0 f; for f in "$UNIT_DST" "$DROP_DST" "$YAML_DST"; do [ -f "$f" ] && n=$((n+1)); done; echo $n; }
unput() {  # fails if anything is left
    systemctl disable --now "$UNIT" >/dev/null 2>&1
    rm -f "$YAML_DST" "$DROP_DST" "$UNIT_DST"
    systemctl daemon-reload
    [ "$(count)" = 0 ]
}
last_feed() {  # the CURRENT process only: a line from before a restart proves nothing
    local id; id="$(systemctl show -p InvocationID --value "$UNIT" 2>/dev/null)"
    if [ -n "$id" ]; then set -- "_SYSTEMD_INVOCATION_ID=$id"; else set -- -u "$UNIT"; fi
    journalctl "$@" -n 200 -o cat --no-pager 2>/dev/null | grep '^GPS feed' | tail -1
}
flowing() {  # wait up to WAIT_S: a bridge just restarted has not spoken yet
    local i
    for ((i = 0; i <= WAIT_S; i++)); do
        case "$(last_feed)" in "GPS feed UP"*|"GPS feed UNREAD"*|"GPS feed WAITING"*) return 0 ;; esac
        [ "$i" = "$WAIT_S" ] || sleep 1
    done
    return 1
}
version() {  # what the RUNNING bridge is: off, same, other, unstated, unknown
    [ "$(systemctl is-active "$UNIT" 2>/dev/null)" = active ] || { echo off; return; }
    local ours theirs
    ours="$(sha256sum "$HERE/scripts/gps_bridge.py" 2>/dev/null | cut -d' ' -f1)"
    theirs="$(cat "$(dirname "$LINK")/version" 2>/dev/null)"
    if [ -z "$ours" ]; then echo unknown
    elif [ -z "$theirs" ]; then echo unstated
    elif [ "$ours" = "$theirs" ]; then echo same
    else echo other; fi
}
name_it() {  # say so, with commands to paste; nothing to say when same or off
    case "$1" in
        unknown) echo "UNKNOWN which version of the bridge is running" ;;
        other|unstated)
            echo "bridge is running a DIFFERENT VERSION; to load this one:"
            echo "  sudo systemctl restart ${UNIT%.service}"
            # Too old to state its version: it may drop the radio's port.
            [ "$1" = other ] || echo "  sudo systemctl restart meshtasticd" ;;
    esac
}
renew() {  # what put_units wrote: restart a bridge known to keep the radio's port
    local v; v="$(version)"
    case "$v:$1" in
        other:*|same:*"$UNIT_DST"*)
            systemctl try-restart "$UNIT" || die "$UNIT did not restart"
            case "$(version)" in
                same) echo "bridge restarted on this version" ;;
                *) die "$UNIT restarted, but it is still not this version" ;;
            esac ;;
        *) name_it "$v" ;;
    esac
}
sentences() {  # whole NMEA sentences read from the PTY in up to WAIT_S seconds
    timeout "$WAIT_S" head -n 3 "$LINK" 2>/dev/null | grep -c '^[$]G.*[*]'
}
precheck() {
    [ -f "$CONF" ] || die "no $CONF: meshtasticd is not installed here"
    id meshtasticd >/dev/null 2>&1 || die "no 'meshtasticd' user on this box"
    grep -qE '^[[:space:]]*ConfigDirectory:[[:space:]]*/etc/meshtasticd/config[.]d/?[[:space:]]*$' "$CONF" \
        || die "$CONF does not load /etc/meshtasticd/config.d; add General: ConfigDirectory"
    # A second GPS setting would win or lose by file order. ANY uncommented
    # SerialPath counts, whatever YAML shape it is written in.
    for f in "$CONF" "$R"/etc/meshtasticd/config.d/*.yaml; do
        [ -f "$f" ] && [ "$f" != "$YAML_DST" ] || continue
        [ -r "$f" ] || die "cannot read $f to check for another GPS"
        if sed 's/#.*//' "$f" | grep -q SerialPath; then
            die "$f already sets a GPS SerialPath; remove it first"
        fi
    done
    systemctl is-active --quiet gpsd.service gpsd.socket \
        || die "gpsd is not running: plug in the GPS and set up gpsd first"
}
undo() { if [ "$fresh" = 1 ]; then unput || echo "gps_bridge: could not remove everything; run remove" >&2; fi; }

case "${1:-}" in
status)
    case "$(count)" in
        0) echo "absent"; exit 0 ;;
        3) ;;
        *) echo "partial: setup is incomplete; run it again"; exit 0 ;;
    esac
    state="$(systemctl is-active "$UNIT" 2>/dev/null)"
    last="$(last_feed)"
    echo "${state:-unknown}: ${last:-no feed state in the journal, UNKNOWN}"
    name_it "$(version)"
    ;;
check)
    precheck; echo "ok"
    ;;
install)
    need_root
    precheck
    fresh=1; [ "$(count)" = 3 ] && fresh=0
    trap 'undo; echo "gps_bridge: interrupted" >&2; exit 1' INT TERM HUP
    out="$(put_units)" || { undo; die "could not write the unit files"; }
    [ -z "$out" ] || echo "$out"
    systemctl daemon-reload
    systemctl enable --now "$UNIT" >/dev/null 2>&1 || { undo; die "$UNIT did not start: journalctl -u $UNIT"; }
    if [ "$fresh" = 1 ]; then
        if [ "$(sentences)" -lt 1 ]; then
            undo; die "no GPS data within ${WAIT_S}s; the radio config was not touched"
        fi
        # The bridge took OUR read for the radio's; a restart forgets it.
        systemctl restart "$UNIT" || { undo; die "$UNIT did not restart"; }
    else
        renew "$out"
        # the radio is reading the port: do not steal its data, ask the journal
        flowing || die "installed, but the bridge has not reported GPS data within ${WAIT_S}s"
    fi
    put "$HERE/templates/meshtasticd/meshforge-gps.yaml" "$YAML_DST" || { undo; die "could not write $YAML_DST"; }
    trap - INT TERM HUP
    echo "GPS bridge installed and feeding; $OWED"
    ;;
refresh)
    need_root
    [ -f "$UNIT_DST" ] || { echo "not installed on this box"; exit 0; }
    out="$(put_units)" || { systemctl daemon-reload; die "refresh failed"; }
    if [ -n "$out" ]; then
        echo "$out"; systemctl daemon-reload || die "daemon-reload failed"
        echo "unit files updated"
    else
        echo "files already current"
    fi
    renew "$out"
    ;;
remove)
    need_root
    [ "$(count)" != 0 ] || { echo "not installed on this box"; exit 0; }
    unput || die "NOT fully removed; still present: $(ls "$UNIT_DST" "$DROP_DST" "$YAML_DST" 2>/dev/null | tr '\n' ' ')"
    echo "GPS bridge removed; $OWED"
    ;;
*) sed -n '2,14p' "$0" >&2; exit 2 ;;
esac
