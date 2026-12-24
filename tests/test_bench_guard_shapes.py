"""bench_guard on the command shapes sessions REALLY type (2026-12-23).

The 11-17 red tests (``test_bench_guard_flashers.py``) use plain one-line
commands. On 12-23 all eight flashes on the lab box went through shell variables
(``E=$(ls …/esptool); $E --port $P … write-flash``): every red test could have
passed while the guard saw none of them. These rows are those shapes, plus the
mentions that must never be refused.

Each row: (id, command, refused on the lab, refused on any other box).
"""
from __future__ import annotations

import os
import sys
import time

import pytest

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "bench_guard.py")
sys.path.insert(0, os.path.dirname(_SCRIPT))
import bench_guard  # noqa: E402

BENCH = "D0:CF:13:0A:68:68"
PORT = f"/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_{BENCH}-if00"
FQBN = "esp32:esp32:axiometa_genesis_one"          # a BOARD name that carries the vendor's name
SETUP = ("H=$HOME/w; T=$H/toolchain\n"
         "E=$(ls $T/data/packages/esp32/tools/esptool_py/*/esptool)\n")
FLASH = "--baud 921600 --before default-reset write-flash -z 0x10000 $H/b.bin > $H/l.log 2>&1"
ARD = 'T=~/w; A="$T/bin/arduino-cli --config-file $T/a.yaml --no-color"; '

SHAPES = [
    # ── the 12-23 lab flashes: the tool in a variable ──
    ("lab-flash-port-in-variable", SETUP + f"P={PORT}\ntimeout 60 $E --chip esp32s3 --port $P {FLASH}; echo rc=$?", 1, 1),
    ("lab-flash-port-literal", SETUP + f"timeout 60 $E --chip esp32s3 --port {PORT} {FLASH}; echo rc=$?", 0, 1),
    ("quoted-variable", SETUP + f'"$E" --port "{PORT}" write-flash 0 x', 0, 1),
    ("variable-set-elsewhere", f"$E --port {PORT} write-flash 0 x", 0, 1),
    ("variable-set-elsewhere-no-port", "${E} erase_flash", 1, 1),
    ("command-substitution", "$(command -v esptool) erase_flash", 1, 1),
    ("default-expansion", '"${ESPTOOL:-esptool.py}" read_mac', 1, 1),
    ("arduino-variable-compile", ARD + f"$A compile --fqbn {FQBN} $T/s", 0, 0),
    ("arduino-variable-upload", ARD + f"$A upload --fqbn {FQBN} -p {PORT} s", 0, 1),
    ("arduino-variable-upload-no-port", ARD + f"$A upload --fqbn {FQBN} s", 1, 1),
    ("array", 'cmd=(esptool erase_flash); "${cmd[@]}"', 1, 1),
    # ── the board name is not the vendor's tool (the refusal that caused the above) ──
    ("plain-compile-vendor-board", f"arduino-cli compile -b {FQBN} -v sk", 0, 0),
    ("plain-upload-vendor-board", f"arduino-cli upload -b {FQBN} -p {PORT} sk", 0, 1),
    ("compile-and-upload", "arduino-cli compile -u -b x:y:z sk", 1, 1),
    # ── chains, loops, functions, wrappers ──
    ("after-cd", "cd ~/fw && pio run -t upload", 1, 1),
    ("loop-over-ssh", "for b in box1 box2; do ssh $b esptool chip_id; done", 1, 1),
    ("function", "f() { esptool erase_flash; }; f", 1, 1),
    ("function-keyword", "function f { esptool erase_flash; }; f", 1, 1),
    ("case-arm", "case $x in a) esptool erase_flash;; esac", 1, 1),
    ("until", f"until esptool --port {PORT} chip_id; do sleep 1; done", 0, 1),
    ("substitution", "out=$(esptool read_mac 2>&1)", 1, 1),
    ("substitution-in-quotes", 'echo "mac: $(esptool read_mac)"', 1, 1),
    ("backticks", "echo `esptool read_mac`", 1, 1),
    ("unquoted-heredoc-substitution", "cat <<E > r.txt\nmac $(esptool read_mac)\nE", 1, 1),
    ("xargs", "echo x | xargs -n1 esptool write_flash 0", 1, 1),
    ("find-exec", "find . -name '*.bin' -exec esptool write_flash 0 {} \\;", 1, 1),
    ("sudo-timeout", "sudo -u pi -E timeout -k 5 60 esptool erase_flash", 1, 1),
    ("systemd-run", "systemd-run --user --unit x -p MemoryMax=1G pio device monitor", 1, 1),
    ("bash-c", "bash -lc 'esptool erase_flash'", 1, 1),
    ("bash-heredoc", "bash <<'E'\nesptool erase_flash\nE", 1, 1),
    ("piped-to-shell", "echo 'esptool erase_flash' | bash", 1, 1),
    ("tmux", "tmux new -d 'pio device monitor'", 1, 1),
    ("docker", "docker run --device /dev/ttyACM0 img esptool erase_flash", 1, 1),
    ("unbalanced-quote-is-still-judged", "echo it's; esptool erase_flash", 1, 1),
    ("continuation", "esptool \\\n  --port /dev/ttyACM0 \\\n  erase_flash", 1, 1),
    ("python-script-path", "python3 ~/pkgs/tool-esptoolpy/esptool.py erase_flash", 1, 1),
    ("pio-pkg-exec", "pio pkg exec -p tool-esptoolpy -- esptool.py erase_flash", 1, 1),
    ("pio-dir-env", "pio run -d fw -e v4 -t upload", 1, 1),
    # the monitor picks its own port (platformio/run/cli.py): both must be named
    ("pio-two-targets-one-port", f"pio run -t upload -t monitor --upload-port {PORT}", 1, 1),
    ("pio-two-targets", f"pio run -t upload -t monitor --upload-port {PORT} --monitor-port {PORT}", 0, 1),
    ("output-onto-a-device", f"esptool --port {PORT} read_mac > /dev/ttyACM0", 1, 1),
    ("second-port-is-a-radio", f"esptool --port {PORT} --port /dev/ttyACM1 read_mac", 1, 1),
    ("idf-flash", f"idf.py -p {PORT} flash monitor", 0, 1),
    ("idf-efuse", "idf.py efuse-burn-key x", 1, 1),
    ("mpremote-bench", f"mpremote connect {PORT} fs ls", 0, 1),
    ("mpremote-shortcut", "mpremote a0 fs ls", 1, 1),
    ("espefuse", "espefuse.py burn_key x", 1, 1),
    ("avrdude", "avrdude -p m1284p -P /dev/ttyUSB0 -U flash:w:x.hex", 1, 1),
    ("nrfutil", "adafruit-nrfutil dfu serial -pkg x.zip -p /dev/ttyACM0", 1, 1),
    ("miniterm", f"python3 -m serial.tools.miniterm {PORT} 115200", 0, 1),
    ("screen-on-a-port", "screen /dev/ttyACM0 115200", 1, 1),
    # ── another box ──
    ("ssh-quoted-chain", "ssh box2 'cd /x && sudo rnodeconf /dev/ttyACM0 --info'", 1, 1),
    ("ssh-heredoc", "ssh box2 bash -s <<'E'\nesptool erase_flash\nE", 1, 1),
    ("ssh-options", f"ssh -o ConnectTimeout=5 -p 2222 lab-box esptool --port {PORT} read_mac", 1, 1),
    ("mosh", "mosh box2 -- esptool erase_flash", 1, 1),
    # ── Headless ──
    ("headless-sudo-install", "sudo pip install axiometa-cli", 0, 1),
    ("headless-sudo-upload", f"sudo axiometa upload s -p {PORT}", 0, 1),
    ("headless-chain", f"axiometa compile s g && axiometa upload s -p {PORT}", 0, 1),
    ("headless-chain-no-port", "axiometa compile s g && axiometa upload s", 1, 1),
    # ── never refused: mentions, notes, compiles, safe verbs ──
    ("commit-message", "git commit -m \"$(cat <<'EOF'\nfix: esptool write-flash\n\nesptool erase_flash; it's bad\nEOF\n)\"", 0, 0),
    ("note-heredoc", "cat >> n.md <<'E'\nesptool write_flash 0 x\n`pio run -t upload`\nE", 0, 0),
    ("ssh-note-heredoc", "ssh box2 'cat >> n.md' <<'E'\nesptool write_flash 0 x\nE", 0, 0),
    ("ssh-grep", "ssh box2 'grep -rn \"esptool write_flash\" ~/n | head'", 0, 0),
    ("echo-with-separators", "echo 'run: pio run -t upload; esptool erase_flash'", 0, 0),
    ("grep-alternation", "grep -rnE 'esptool erase_flash|pio run -t upload' docs | head", 0, 0),
    ("vendor-name-grep", "git grep -n 'axiometa' | head; ls ~/.axiometa 2>&1", 0, 0),
    ("vendor-name-ssh-read", "ssh box2 grep -c axiometa docs/fleet_roles.yaml", 0, 0),
    ("comment", "ls # esptool erase_flash", 0, 0),
    ("python-version", 'python3 -c "import esptool; print(esptool.__version__)"', 0, 0),
    ("arithmetic", "echo $((1<<3)); pio run", 0, 0),
    ("image-info", "esptool.py --chip esp32s3 image_info fw.bin", 0, 0),
    ("jq", "jq '.upload' f | grep -c monitor", 0, 0),
    ("pio-size", "pio run -t size", 0, 0),
    ("idf-build", "idf.py set-target esp32s3 && idf.py build", 0, 0),
    ("screen-list", "screen -ls", 0, 0),
    ("list-ports", "python3 -m serial.tools.list_ports", 0, 0),
    ("install-esptool", "pip install esptool platformio", 0, 0),
    ("gh-upload", "gh release upload v1 firmware.bin", 0, 0),
    ("pytest-k", "python3 -m pytest tests -k 'upload or monitor' -q", 0, 0),
    # ── Fable r1 (2026-12-23), by running ──
    ("r1-python-variable-script", "E=$(ls ~/p/tool-esptoolpy/esptool.py); python3 $E --port /dev/ttyACM0 write_flash 0 x", 1, 1),
    ("r1-python-and-script-variables", "PY=~/v/bin/python; E=$(ls ~/p/esptool.py); $PY $E --port /dev/ttyACM0 erase-flash", 1, 1),
    ("r1-python-variable-script-bench", f"E=$(ls ~/p/esptool.py); python3 $E --port {PORT} erase-flash", 0, 1),
    ("r1-ssh-command-variable", 'cmd="rnodeconf /dev/ttyACM0 --info"; ssh box2 "$cmd"', 1, 1),
    ("r1-eval-command-variable", 'cmd="rnodeconf /dev/ttyACM0 --info"; eval "$cmd"', 1, 1),
    ("r1-bash-c-command-variable", 'cmd="rnodeconf /dev/ttyACM0 --info"; bash -c "$cmd"', 1, 1),
    ("r1-pipe-command-variable", 'CMD="pio run -t upload"; echo "$CMD" | bash', 1, 1),
    ("r1-ssh-loop-variable", "CMD='pio run -t upload'; for h in box2 box3; do ssh $h \"$CMD\"; done", 1, 1),
    ("r1-ssh-chain-in-variable", "CMD='cd fw && pio run -t upload'; ssh box2 \"$CMD\"", 1, 1),
    ("r1-ssh-sudo-variable", "CMD='esptool erase_flash'; ssh box2 \"sudo $CMD\"", 1, 1),
    ("r1-variable-note-over-ssh", "N='esptool erase_flash'; ssh box2 \"echo $N >> n.md\"", 0, 0),
    ("r1-pio-exec-c", 'pio pkg exec -c "esptool.py --port /dev/ttyACM0 erase_flash"', 1, 1),
    ("r1-pio-exec-call", 'pio pkg exec --call="esptool.py erase_flash"', 1, 1),
    ("r1-pio-exec-bench", f'pio pkg exec -c "esptool.py --port {PORT} erase_flash"', 0, 1),
    ("r1-array-of-names", 'TOOLS=(rnodeconf meshtastic esptool); for t in "${TOOLS[@]}"; do which $t; done', 0, 0),
    ("r1-array-of-names-run", 'TOOLS=(rnodeconf esptool); for t in "${TOOLS[@]}"; do $t --version; done', 0, 0),
    ("r1-array-count", "FLASHERS=(picotool dfu-util avrdude); echo ${#FLASHERS[@]}", 0, 0),
    ("r1-array-with-substitution", "X=($(esptool read_mac)); echo ok", 1, 1),
    ("r1-named-variable-pio", "$PIO device monitor", 1, 1),
    ("r1-named-variable-idf", "$IDF -p /dev/ttyACM0 flash monitor", 1, 1),
    ("r1-named-variable-rnode", "$RN /dev/ttyACM0 --autoinstall", 1, 1),
    ("r1-expansion-no-signature", "R=rnodeconf; $R /dev/ttyACM0 --info", 1, 1),
    ("r1-expansion-arduino", 'A="arduino-cli --log-level info"; $A burn-bootloader', 1, 1),
    ("r1-systemd-run-nice", "systemd-run --user --nice 19 --wait pio run -t upload", 1, 1),
    ("r1-sudo-cluster", "sudo -Hu root esptool erase_flash", 1, 1),
    ("r1-poetry-run", "poetry run esptool erase_flash", 1, 1),
    ("r1-sg", "sg dialout -c 'esptool erase_flash'", 1, 1),
    ("r1-pkexec", "pkexec esptool erase_flash", 1, 1),
    ("r1-runuser", "runuser -u pi -- esptool erase_flash", 1, 1),
    ("r1-runuser-c", "runuser -l pi -c 'esptool erase_flash'", 1, 1),
    ("r1-parallel", "parallel -j 2 esptool --port {} erase_flash ::: a b", 1, 1),
    ("r1-pio-cluster", "pio run -vt upload", 1, 1),
    ("r1-arduino-config-named-config", "arduino-cli --config-file config upload -p /dev/ttyACM0 .", 1, 1),
    ("r1-esptool-hidden-verb", "esptool --port /dev/ttyACM0 write-nand-spare 0", 1, 1),
    ("r1-screen-scrollback", "screen -h 5000 /dev/ttyACM0 115200", 1, 1),
    ("r1-nordicsemi", "python3 -m nordicsemi dfu serial --package x.zip -p /dev/ttyACM0", 1, 1),
    ("r1-default-with-substitution", "echo ${x:-$(esptool --port /dev/ttyACM0 chip_id)}", 1, 1),
    ("r1-pio-only-monitor-port", f"pio run -t upload --monitor-port {PORT}", 1, 1),
    ("r1-esptool-verb-in-variable", "esptool --port /dev/ttyACM0 $VERB", 1, 1),
    ("r1-help-after-dashes", "arduino-cli upload -- --help", 1, 1),
    ("r1-pio-test-native", "pio test -e native", 0, 0),
    ("r1-pio-test-board", "pio test -e heltec-v4", 1, 1),
    ("r1-pio-list-tests", "pio test --list-tests", 0, 0),
    ("r1-pio-check", "pio check -e debug", 0, 0),
    ("r1-pio-pkg-list", "pio pkg list -e test", 0, 0),
    ("r1-arduino-log-level", "arduino-cli --log-level debug compile -b x:y:z s", 0, 0),
    ("r1-screen-build", "screen -dmS build bash -c 'make > /dev/null 2>&1'", 0, 0),
    ("r1-nrfutil-pkg", f"adafruit-nrfutil dfu serial -pkg fw.zip -p {PORT}", 0, 1),
    ("r1-headless-upgrade", "pipx upgrade axiometa-cli", 0, 1),
    # ── Fable r2 (2026-12-24), by running ──
    ("r2-array-into-bash-c", 'PKGS=(esptool platformio); bash -c "pip show ${PKGS[*]}"', 0, 0),
    ("r2-array-into-ssh", 'TOOLS=(rnodeconf meshtastic esptool); ssh box2 "which ${TOOLS[@]}"', 0, 0),
    ("r2-array-command-into-ssh", 'CMD=(pio run -t upload); ssh box2 "${CMD[*]}"', 1, 1),
    ("r2-own-script-upload", 'python3 "$HERE/tool.py" upload -b main', 0, 0),
    ("r2-own-script-upload-port", 'python3 "$REPO/scripts/deploy.py" upload --port 8080', 0, 0),
    ("r2-tool-name-is-a-directory", "$HOME/esp/esptool/espsecure.py sign_data -k k.pem fw.bin", 0, 0),
    ("r2-pipe-into-ssh", "echo 'pio run -t upload' | ssh box2 bash", 1, 1),
    ("r2-pipe-into-ssh-note", "echo 'pio run -t upload' | ssh box2 'cat >> n.md'", 0, 0),
    ("r2-systemd-run-pty", "systemd-run --user -t pio run -t upload", 1, 1),
    ("r2-array-append", 'CMD=(esptool); CMD+=(--port /dev/ttyACM0 chip_id); "${CMD[@]}"', 1, 1),
    ("r2-string-append", "C='esptool'; C+=' erase_flash'; $C", 1, 1),
    ("r2-tmux-variable", "CMD='pio run -t upload'; tmux new -d \"$CMD\"", 1, 1),
    ("r2-sg-without-c", 'sg dialout "esptool --port /dev/ttyACM0 chip_id"', 1, 1),
    ("r2-python-variable-no-signature", "R=~/.local/bin/rnodeconf; python3 $R /dev/ttyACM0 -i", 1, 1),
    ("r2-unknown-variable-device-monitor", "$TOOL device monitor", 1, 1),
    ("r3-bench-command-piped-to-another-box", f"echo 'esptool --port {PORT} chip_id' | ssh box2 bash", 1, 1),
]
_IDS = [s[0] for s in SHAPES]


@pytest.mark.parametrize("_id, cmd, lab, other", SHAPES, ids=_IDS)
def test_shape(_id, cmd, lab, other):
    assert bool(bench_guard.decide_bash(cmd, True, frozenset({BENCH}))) is bool(lab), "lab"
    assert bool(bench_guard.decide_bash(cmd, False, frozenset())) is bool(other), "other box"


def test_shape_ids_are_unique():
    assert len(set(_IDS)) == len(_IDS)


@pytest.mark.parametrize("cmd, says", [
    (f"$E --port $P write-flash 0 x", "variable"),
    ("esptool erase_flash", "names no port"),
    ("esptool --port /dev/ttyACM0 erase_flash", "not a by-id path"),
    (f"esptool --port {PORT.replace(BENCH, '80:F1:B2:A7:C3:94')} erase_flash", "not a bench board"),
])
def test_a_refusal_says_what_is_wrong_and_how_to_fix_it(cmd, says):
    why = bench_guard.decide_bash(cmd, True, frozenset({BENCH}))
    assert says in why and "/dev/serial/by-id/<name>" in why


def test_off_lab_refusal_says_compiling_is_fine():
    assert "Compiling" in bench_guard.decide_bash("pio run -t upload", False, frozenset())


@pytest.mark.parametrize("sep", [";", "&&", "||", "|", "&", "\n", ";\n", " ; ", "|&", "\n\n"])
def test_the_command_after_every_separator_is_judged(sep):
    for first in ("true", f"esptool --port {PORT} read_mac"):
        assert bench_guard.decide_bash(f"{first}{sep}esptool erase_flash", True,
                                       frozenset({BENCH})), repr(sep)


_ALLOW = ["mcp__claude-artifacts__upload_asset", "mcp__claude-in-chrome__file_upload",
          "mcp__claude-in-chrome__upload_image", "mcp__grafana__monitor_list",
          "mcp__arduino__compile", "mcp__esp-idf__list_serial_ports"]


@pytest.mark.parametrize("tool", _ALLOW)
def test_mcp_uploads_that_are_not_hardware_pass(tool):
    bench_guard.judge_mcp(tool, {}, bench_guard.Box(False, frozenset()))


def test_mcp_flash_follows_the_bench_list():
    lab = bench_guard.Box(True, frozenset({BENCH}))
    bench_guard.judge_mcp("mcp__esp-idf__flash_project", {"port": PORT}, lab)
    for args in ({}, {"port": "/dev/ttyACM0"}, {"port": 3}):
        with pytest.raises(bench_guard.Refuse):
            bench_guard.judge_mcp("mcp__esp-idf__flash_project", args, lab)


@pytest.mark.parametrize("text, want", [
    ("[interfaces]\n[[R]]\ntype = RNodeInterface\ninterface_enabled = True\nport = %s\n", 1),
    ("[interfaces]\n[[R]]\ntype = RNodeMultiInterface\nenabled = yes\nport = %s\n[[[A]]]\nenabled = no\n", 1),
    ("[interfaces]\n[[R]]\ntype = RNodeInterface\nenabled = no\nport = %s\n", 0),
    ("[interfaces]\n[[R]]\ntype = RNodeInterface\nport = %s\n", 0),
    ("[interfaces]\n[[R]]\ntype = SerialInterface\nenabled = yes\nport = %s\n", 0),
    ("[interfaces]\n[[R]]\ntype = RNodeInterface\nenabled = yes\n# port = %s\n", 0),
    ("[interfaces]\n[[R]]\ntype = RNodeMultiInterface\nenabled = no\nport = %s\n[[[A]]]\ninterface_enabled = True\n", 0),
    ("[interfaces]  # radios\n[[R]]  # one\ntype = RNodeInterface\nenabled = yes\nport = %s\n", 1),
    ("[other]\n[[R]]\ntype = RNodeInterface\nenabled = yes\nport = %s\n", 0),
    ("[interfaces]\n[[A]]\ntype = RNodeInterface\nport = %s\n[[B]]\nenabled = yes\n", 0),
])
def test_only_an_enabled_rnode_interface_declares_a_port(tmp_path, monkeypatch, text, want):
    cfg = tmp_path / "config"
    cfg.write_text(text % PORT)
    monkeypatch.setenv("BENCH_GUARD_RNS_CONFIG", str(cfg))
    assert bench_guard.rnode_ports() == (frozenset({PORT}) if want else frozenset())


@pytest.mark.parametrize("junk", ["[a-", "{a,", "$(", "[", "*?", "'\"\\", "`", "(", "<<E ", "\\`",
                                  "$x ", "a=b ", "sudo ", "|sh", "find . -exec x ",
                                  "pio pkg exec -- ", "${a:-", "bash -c '$x' ", "x=esptool;$x "])
def test_hostile_text_is_decided_fast(junk):
    """A hook that times out may let the tool run: no input may take seconds."""
    for cmd in (": ax" + junk * 40_000 + " ; esptool erase_flash",
                "esptool erase_flash " + junk * 100_000,
                "upload" + junk * 15_000):
        t0 = time.monotonic()
        bench_guard.decide_bash(cmd, True, frozenset())
        assert time.monotonic() - t0 < 5.0, repr(junk)


def test_a_headless_server_is_registered_under_its_own_name():
    """r1 M5: `claude mcp add headless -- axiometa mcp` made `mcp__headless__upload`
    unrecognisable, so its auto-picked port was allowed on the lab."""
    lab = (True, frozenset({BENCH}))
    assert bench_guard.decide_bash("claude mcp add headless -- axiometa mcp", *lab)
    assert bench_guard.decide_bash("claude mcp add axiometa -- axiometa mcp", *lab) is None


@pytest.mark.parametrize("raw, denied", [
    ('{"tool_name": "Bash", "tool_input": {"command": "esptool erase_flash"', True),
    ('{"tool_name": "Bash", "tool_input": {"command": "pio run -t upload"', True),
    ('{"tool_name": "Bash", "tool_input": {"command": "ls -la"', False),
    ("pio " * 250_000, False),
], ids=["esptool", "pio", "ls", "1MB"])
def test_an_unreadable_payload_that_looks_like_a_flash_is_refused(tmp_path, monkeypatch, raw, denied):
    witness = tmp_path / "w.log"
    monkeypatch.setenv("BENCH_GUARD_WITNESS", str(witness))
    t0 = time.monotonic()
    assert bool(bench_guard.hook(raw)) is denied
    assert time.monotonic() - t0 < 2.0
    assert "parse-failed" in witness.read_text()
