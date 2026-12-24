"""Daemon entrypoint. Built so a systemd ExecStart line is one of:

    python3 -m mini_dudeai --preset meshforge_fleet
    python3 -m mini_dudeai --config /path/to/config.json
    python3 -m mini_dudeai --preset meshforge_fleet --once   # smoke test

Used by both the fleet systemd unit and standalone users.
"""
from __future__ import annotations

import argparse
import importlib
import os
import sys

from .config import build_engine_from_config, load_config


def _acquire_instance_lock(lock_path: str):
    """Exclusive advisory lock keyed to the state file. Returns the open file
    (hold it for process lifetime; the kernel releases on exit) or None when
    another process already holds it.

    Why: the daemon and a `--once`/`--dream` invocation share the same state/
    history/deltas paths. Two concurrent writers are a read-modify-write race
    on edge state (duplicate fires, bypassed cooldowns) — refusing loudly is
    the honest behavior, not interleaving quietly.
    """
    import fcntl
    try:
        f = open(lock_path, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            f.close()
        except Exception:
            pass
        return None
    try:
        f.write(str(os.getpid()))
        f.flush()
    except OSError:
        pass
    return f


def _resolve_preset_name(name: str, env=None, *, announce: bool = True) -> str:
    """``auto`` follows the box's fleet-membership declaration — the same
    fleet_hosts SSOT the TUI Fleet Membership wizard writes and every fleet
    consumer reads (hosts declared -> meshforge_fleet). With no hosts
    declared it picks standalone ONLY when a NATS bus is configured;
    otherwise standalone provably cannot start, so auto falls back to
    meshforge_fleet and says why.
    Any other name passes through untouched, so deployed units that pin an
    explicit preset keep their exact behavior.

    ``env`` is WHOSE environment to resolve against; None = this process's.
    It exists because this rule has a SECOND consumer: the watchdog probe
    `probe_mini_watchdog_source_unwired` must decide what a RUNNING mini's
    `--preset auto` resolved to, and it must ask using that process's own
    environ — not the watchdog's root view (calibrated_claims #7). Before
    2026-09-14 the probe carried its OWN copy of this rule, and when the
    2026-09-12 moc5 fix landed here it did not land there: the daemon said
    meshforge_fleet while the probe still said standalone about the SAME
    pid, so the probe skipped it and reported `no_process` on a box whose
    mini was ticking every 30s. One rule, two callers, parameterised by
    whose environment — never two copies (honest_failure_modes #5).
    ``announce`` is False for the probe: it re-resolves every tick per pid,
    and printing that into the watchdog journal would be pure noise."""
    if name != "auto":
        return name
    from .rollup import resolve_fleet_hosts
    env = os.environ if env is None else env
    from utils.fleet_hosts import FleetHostsUnreadable
    try:
        hosts = resolve_fleet_hosts(env=env)
        unreadable = None
    except FleetHostsUnreadable as e:
        # r7f F1: refuse ONLY when the list decides the answer. Without NATS
        # every branch below lands on meshforge_fleet, so refusing would just
        # blind the night watcher over a permission slip.
        if env.get("MINI_DUDEAI_NATS_SERVER"):
            raise
        hosts, unreadable = [], e
    if unreadable is not None:
        resolved = "meshforge_fleet"
        why = (f"fleet host list UNREADABLE ({unreadable}); without "
               f"MINI_DUDEAI_NATS_SERVER the list cannot change the preset - "
               f"fix the list")
    elif hosts:
        resolved, why = "meshforge_fleet", f"{len(hosts)} fleet host(s) declared"
    elif env.get("MINI_DUDEAI_NATS_SERVER"):
        resolved, why = "standalone", "no fleet hosts declared; NATS configured"
    else:
        # auto must not resolve to a preset it can PROVE cannot start.
        # standalone raises without MINI_DUDEAI_NATS_SERVER, so on a box with
        # neither a membership declaration nor a NATS bus the old rule sent
        # every start into that ValueError and systemd crashlooped it forever.
        #
        # Measured 2026-09-12 on moc5's rebuild: fleet_hosts is a MANAGER-side
        # artifact -- moc1/moc2/moc3/moc4/kiai carry none and run a pinned
        # preset -- so a freshly installed member box resolved to standalone
        # and never ticked. install_noc ships this template, so it was latent
        # on every future install, not only that one.
        resolved = "meshforge_fleet"
        why = ("no fleet hosts declared AND no MINI_DUDEAI_NATS_SERVER -- "
               "standalone cannot start, so auto will not choose it")
    if announce:
        print(f"mini-dudeai: preset auto -> {resolved} ({why})")
    return resolved


def _import_preset(name: str):
    """Resolve a preset name to its build_engine() function.

    Bare name (e.g. "meshforge_fleet") looks up under mini_dudeai.presets.
    Dotted path is treated as a fully-qualified module (third-party presets).
    """
    if "." in name:
        mod = importlib.import_module(name)
    else:
        mod = importlib.import_module(f"mini_dudeai.presets.{name}")
    if not hasattr(mod, "build_engine"):
        raise SystemExit(f"preset {name!r} has no build_engine() function")
    return mod.build_engine



def _brief_out_path(engine, requested):
    """Where --brief writes. An explicit path wins; else THE engine's own
    brief_path — the file the daemon writes each tick and warmstart reads.
    The old default invented a THIRD path convention (sibling-of-state
    ``mini_dudeai_brief.md``): invisible on MeshForge where the values
    coincide, but on MeshAnchor it wrote an orphan brief beside the state
    that no reader ever read (2026-08-11, the artifact-path adapter arc).
    Sibling fallback kept only for engines with no brief wired."""
    if requested:
        return requested
    bp = getattr(engine, "brief_path", None)
    if bp:
        return bp
    state_path = engine.state_store.path
    return os.path.join(os.path.dirname(state_path) or ".",
                        "mini_dudeai_brief.md")

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="mini-dudeai",
        description="Wireclaw.io-shaped rule runtime: cloud Claude is the compiler, "
                    "mini-dudeai is the runtime.",
    )
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--preset", help="Named preset (e.g. meshforge_fleet) OR dotted module path.")
    g.add_argument("--config", help="Path to JSON config file describing sources + actions.")
    p.add_argument("--once", action="store_true",
                   help="Run one tick and exit. Useful for cron and smoke tests.")
    p.add_argument("--brief", metavar="OUT_PATH", nargs="?", const="",
                   help="Write a warm-start brief from current state+history and exit "
                        "(no tick). Optional path; defaults to the engine's own "
                        "brief path (the file the daemon writes and "
                        "warmstart reads).")
    p.add_argument("--dream", action="store_true",
                   help="Run the low-frequency synthesis pass (B3): distill "
                        "state+history into a dream log + candidate memory-deltas, "
                        "then exit (no tick). Meant for a nightly cron/timer.")
    p.add_argument("--interval", type=float, default=None,
                   help="Override tick interval (seconds). Default: preset's default "
                        "or config.interval_s or 30.")
    args = p.parse_args(argv)

    if args.preset:
        resolved_preset = args.preset
        if args.preset == "auto":
            # Only `auto` consults the fleet list; a pinned preset never
            # imports the resolver (r7g F3).
            from utils.fleet_hosts import FleetHostsUnreadable
            try:
                resolved_preset = _resolve_preset_name("auto")
            except FleetHostsUnreadable as e:
                # r7e #2: refuse to start rather than guess a preset from a list
                # that exists and could not be read.
                raise SystemExit(f"mini-dudeai: preset auto cannot be resolved — {e}")
        build_engine = _import_preset(resolved_preset)
        engine = build_engine()
        interval = args.interval if args.interval is not None else 30.0
    else:
        config = load_config(args.config)
        engine, interval_default = build_engine_from_config(config)
        interval = args.interval if args.interval is not None else interval_default

    if args.brief is not None:
        from .brief import write_brief
        out = _brief_out_path(engine, args.brief)
        write_brief(engine.state_store.path, engine.history.path, out)
        print(f"mini-dudeai brief: wrote {out}")
        return 0

    if args.dream:
        from .dreams import write_dreams, DELTAS_BASENAME
        state_path = engine.state_store.path
        base = os.path.dirname(state_path) or "."
        summary = write_dreams(
            state_path=state_path,
            history_path=engine.history.path,
            deltas_path=os.path.join(base, DELTAS_BASENAME),
            narrative_path=os.path.join(base, "mini_dudeai_dreams.md"),
            rules_path=engine.rules_path,
        )
        print(f"mini-dudeai dream: detected={summary['detected']} "
              f"appended={summary['appended']} deduped={summary['deduped']} "
              f"withdrawn={summary['withdrawn']} "
              f"-> {summary['narrative_path']}")
        if (summary["append_error"] or summary["narrative_error"]
                or summary["withdraw_error"]):
            print(f"  WARN: append_error={summary['append_error']} "
                  f"narrative_error={summary['narrative_error']} "
                  f"withdraw_error={summary['withdraw_error']}")
        return 0

    # --once and the daemon run a full tick — the SAME writers on the SAME
    # state/history files, a read-modify-write race on edge state. The
    # single-instance lock makes the loser refuse loudly. Scope: tick paths
    # ONLY — the daemon holds the lock for its lifetime, and --dream/--brief
    # write DIFFERENT files (deltas/narrative/brief), so gating them here
    # would make the nightly dream timer refuse forever on every box.
    lock_path = engine.state_store.path + ".lock"
    instance_lock = _acquire_instance_lock(lock_path)
    if instance_lock is None:
        print(f"mini-dudeai: another mini-dudeai process holds {lock_path} "
              f"(the daemon?) — refusing to run a concurrent tick against the "
              f"same state files. Stop the daemon or point --config at "
              f"different paths.", file=sys.stderr)
        return 1

    if args.once:
        state = engine.tick()
        err_names = "; ".join(state.get("source_errors") or [])
        print(f"mini-dudeai once: rules={state.get('rule_count')} "
              f"conds={state.get('condition_count')} "
              f"fires={state.get('fire_count')} "
              f"src_errors={state.get('error_count')}"
              + (f" ({err_names})" if err_names else ""))
        return 0

    engine.run(interval_s=interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
