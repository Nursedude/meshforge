#!/bin/bash
# The install drills' stand-in radio: the real meshtasticd with a SIMULATED radio.
# Nothing transmits. Only for a box to throw away (GitHub drills); run as root.
#
# The LAST line says what came up. The gateway SENDS through the web server on
# :9443; until 2026-12-30 the drills started meshtasticd with -s, and with -s it
# reads no config file (PortduinoGlue.cpp, portduinoSetup), so there was no web
# server, no drill could test a reply, and nothing said so. Now the config file
# asks for the simulated radio. If that does not come up, -s is the second try,
# so the mesh to NomadNet half is still tested.
#
# Not like a real radio: it sends without a region, and nobody else is on the air.
set -u
[ "$(id -u)" = 0 ] || { echo "run as root, on a drill box"; exit 2; }
[ -f /.dockerenv ] || { echo "REFUSED: not a drill container (it stops meshtasticd)"; exit 3; }
[ -x /usr/bin/meshtasticd ] || { echo "no /usr/bin/meshtasticd: dispatch with installer_args=--force-native"; exit 1; }

CFG=/etc/mf-drill-sim DATA=/var/lib/mf-drill-sim UNIT=mf-drill-sim-radio
listening() { timeout 2 bash -c "</dev/tcp/127.0.0.1/$1" >/dev/null 2>&1; }
wait_for() { for _ in $(seq 1 "$2"); do listening "$1" && return 0; sleep 1; done; return 1; }
start() { systemd-run --unit=$UNIT /usr/bin/meshtasticd "$@" -c $CFG/config.yaml -d $DATA; }

systemctl stop meshtasticd
mkdir -p $CFG $DATA
cat > $CFG/config.yaml <<YAML
---
Lora:
  Module: sim
Webserver:
  Port: 9443
  SSLKey: $CFG/key.pem
  SSLCert: $CFG/cert.pem
Logging:
  LogLevel: debug
General:
  MaxNodes: 50
  MaxMessageQueue: 100
YAML

HOW="from its config"
start -h 020000000A01
if ! wait_for 4403 45; then
    echo "== did not come up from its config:"
    journalctl -u $UNIT --no-pager -n 40
    systemctl stop $UNIT; systemctl reset-failed $UNIT 2>/dev/null
    HOW="with -s, so WITHOUT a web server"
    start -s
    wait_for 4403 45
fi
wait_for 9443 30
dpkg -l meshtasticd 2>&1 | tail -1
journalctl -u $UNIT --no-pager -n 80
up() { listening "$1" && echo "up" || echo "NOT up"; }
echo "sim radio $HOW: :4403 $(up 4403), :9443 (the gateway sends here) $(up 9443)"
