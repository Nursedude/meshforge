# Usage Guide

Installing is covered in the [README Quick start](../README.md#quick-start).
This page covers running MeshForge day to day.

## Start it

```bash
scripts/meshforge-launcher.sh          # the NOC launcher: menu, then the TUI
meshforge                              # the same, once install_noc.sh has run
meshforge tui                          # straight to the TUI, no service startup
meshforge help                         # every command
```

The TUI is a whiptail/dialog menu (raspi-config style) and works over SSH.
There is no desktop interface.

Zero-dependency RF tools, no install needed:

```bash
python3 src/standalone.py
```

## Other commands

| Command | Does |
|---------|------|
| `meshforge-status` | One-shot terminal status |
| `meshforge-noc --status` | NOC orchestrator: service status (also `--start`, `--stop`, `--restart`) |
| `meshforge-map status` | Live NOC map server control (`start`, `stop`, `restart`, `url`, `enable`, `disable`); the map serves on port 5000 |
| `meshforge-lora` | LoRa configuration helper |
| `meshforge-web` | Show the meshtasticd web client URL (https, port 9443) |

## Logs

The TUI always logs at DEBUG level to
`~/.config/meshforge/logs/meshforge_YYYYMMDD.log` (crashes additionally to
`~/.cache/meshforge/logs/tui_errors.log`). There is no `--debug` flag —
read the log files. To skip the startup environment sweep and update
check:

```bash
scripts/meshforge-launcher.sh tui --no-startup-checks
```

## Deployment profiles

A profile declares what this box runs (gateway, monitor, field kit, …). See
[install.md](install.md#deployment-profiles) for the list; the choice is saved
in `~/.config/meshforge/deployment.json`.

## Troubleshooting

### Permission issues

```bash
sudo bash scripts/setup_permissions.sh
```

Then log out and back in for group changes to take effect.

### meshtasticd

```bash
systemctl status meshtasticd
journalctl -u meshtasticd -f
```

### SPI not working

```bash
grep spi /boot/firmware/config.txt     # older images: /boot/config.txt
```

You should see `dtparam=spi=on`. The installer adds it; a reboot may be needed.

### Can't reach the radio

1. **Hardware**: the LoRa module is seated (HAT) or plugged in (USB).
2. **Device**: `ls /dev/ttyUSB* /dev/ttyACM*` for USB radios.
3. **Permissions**: your user is in the `dialout` group.
4. **Service**: `systemctl status meshtasticd`.

## Resources

- [Gateway deployment](GATEWAY_DEPLOYMENT.md)
- [Meshtastic documentation](https://meshtastic.org/docs/)
- [meshtasticd on Linux](https://meshtastic.org/docs/software/linux/usage/)
