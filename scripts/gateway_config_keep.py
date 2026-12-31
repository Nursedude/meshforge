#!/usr/bin/env python3
"""Running the gateway setup again: keep the gateway.json in use, change only what setup owns.

configure_gateway.sh wrote the file new from a template that limits nobody, so a second run
opened a restricted gateway. Now everything in the old file stays, except:

- the bridge channel: the name setup uses (it switches MQTT on for that one), and its number
  as just read from the radio. With --channel-guessed it was not read: the number stays;
- this box's own NomadNet, put on the list of who gets the messages from the mesh. A single
  address there is what setup wrote itself: it is replaced, and the old one is named;
- the gateway and the bridge to Reticulum, turned on;
- a setting the template has and the old file has not, added.

Each change is said. A file the gateway itself cannot load is not touched: it may hold a limit.

    gateway_config_keep.py --old gateway.json --new <rendered template, changed in place>

Exit: 0 done / 3 the gateway cannot load the old file: nothing written.
Any other code is a fault of this script, not of the file.
"""
import argparse
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

sys.dont_write_bytecode = True      # it runs as root in a checkout a user owns
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from gateway.config import GatewayConfig  # noqa: E402

DONE, REFUSED = 0, 3
OWN_UNKNOWN = "@LXMF_DESTINATION@"      # a preview does not work out this box's address
ANSWERS = "default_lxmf_destination"


def load(path):
    """The file as the gateway's own loader reads it; `.load_error` says why it would not."""
    class At(GatewayConfig):
        get_config_path = classmethod(lambda cls: path)
    logging.disable(logging.CRITICAL)       # the reason is returned, and said once
    try:
        return At.load()
    finally:
        logging.disable(logging.NOTSET)


def add_missing(doc, template, default, at=""):
    """Put in `doc` what only the template has. -> [(name, value, is it the app's default)]."""
    names = []
    for key, value in template.items():
        usual = default.get(key)
        if isinstance(value, dict) and isinstance(doc.get(key, {}), dict):
            names += add_missing(doc.setdefault(key, {}), value, usual if isinstance(usual, dict) else {}, f"{at}{key}.")
        elif key not in doc and key not in ("__doc__", ANSWERS):
            doc[key] = value
            names.append((at + key, value, value == usual))
    return names


def answers(doc, own):
    """This box's own NomadNet gets the messages from the mesh. -> the lines to show."""
    rns = doc["rns"]
    before = rns.get(ANSWERS)
    if isinstance(before, list):
        if own.lower() in [str(a).strip().lower() for a in before]:
            return []
        rns[ANSWERS] = [own, *before]
        return ["This box's own NomadNet is put on the list of who gets the messages from the mesh, if it is not there."
                if own == OWN_UNKNOWN else
                f"Added this box's own NomadNet, {own}, to the list of who gets the messages from the mesh."]
    if isinstance(before, str) and before.strip().lower() == own.lower():
        return []
    rns[ANSWERS] = own
    if not before:
        return ["Messages from the mesh now go to this box's own NomadNet"
                + ("." if own == OWN_UNKNOWN else f", {own}.") + " There was no address."]
    if own == OWN_UNKNOWN:
        return ["Messages from the mesh go to this box's own NomadNet. If that is not the address in the file now, "
                "that one is replaced. To send to two, make a list first."]
    return [f"Messages from the mesh now go to this box's own NomadNet, {own}, not to {before}.",
            f"To send to both, make rns.{ANSWERS} a list of the two."]


def update(doc, template, config, guessed=False):
    """Change `doc`, the old file, in place. `config` = how the gateway reads it. -> lines to show."""
    said = []
    for key, on, words in (("enabled", config.enabled, "the gateway"),
                           ("rns_bridge_enabled", config.rns_bridge_enabled, "the bridge to Reticulum")):
        if not on:
            doc[key] = True
            said.append(f"TURNED ON: {words} ({key} was off)")
    # only where the file has them: a missing one is added below
    for section, key in (("mqtt_bridge", "channel"), ("meshtastic", "mqtt_channel"), ("meshtastic", "channel")):
        now, was = template[section][key], doc.get(section, {}).get(key)
        if was is None or str(was) == str(now) or (key == "channel" and section == "meshtastic" and guessed):
            continue
        doc[section][key] = now
        said.append(f"Bridge channel: {section}.{key} is now {now} (was {was})")
    added = add_missing(doc, template, asdict(GatewayConfig()))
    said += [f"Added from the template: {name} = {json.dumps(value)}" for name, value, usual in added if not usual]
    if usual := sum(1 for *_, usual in added if usual):
        said.append(f"Added {usual} missing settings with the value the app uses anyway.")
    return said + answers(doc, template["rns"][ANSWERS])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old", type=Path, required=True)
    ap.add_argument("--new", type=Path, required=True)
    ap.add_argument("--channel-guessed", action="store_true")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(errors="backslashreplace")
    config = load(args.old)
    if config.load_error:
        print(f"The gateway cannot load {args.old} ({config.load_error}). It may hold a limit on who may send.")
        return REFUSED
    text = args.old.read_text(encoding="utf-8")
    doc, template = json.loads(text), json.loads(args.new.read_text(encoding="utf-8"))
    said = update(doc, template, config, args.channel_guessed)
    if doc != json.loads(text):         # nothing to change = the old file, byte for byte
        text = json.dumps(doc, indent=2) + "\n"
    args.new.write_text(text, encoding="utf-8")
    if why := load(args.new).load_error:
        raise SystemExit(f"the result would not load: {why}")
    print("\n".join(["Kept your settings.", *said]))
    return DONE


if __name__ == "__main__":
    sys.exit(main())
