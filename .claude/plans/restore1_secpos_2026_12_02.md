# RESTORE-1 + SEC-POS — agreed with the operator 2026-12-02

Order (operator 12-02): state inventory → fleet_backup rotation → **RESTORE-1** → **SEC-POS**.

## RESTORE-1 — a self-running monthly restore drill
`scripts/restore_drill.sh`, monthly, through `cron_verdict`. Legs (the first manual
drill, 12-02 08:11, 4/4 PASS — memory `project_volcanoai_sd_card_sot_risk`):
- L1 memory repo: fresh clone == live (RPO ≤ 6 h).
- L2 identity blob: gpg-decrypt-list == `MANIFEST.sha256` seal (host + blob sha).
- L3 fleet-vault: age-decrypt + `git bundle verify` (inside a repo).
- L4 peer archive: sha == local + `fleet_restore.sh --dry-run` rc 0.
- + `scripts/state_audit.py` coverage (every key in a layer).

## SEC-POS — security posture
1. Backups encrypt to an age PUBLIC key; the private half lives OFF-box (the box
   writes, cannot read; the drill checks manifests; the operator decrypts quarterly).
2. No plaintext identities in fleet_backup peer pushes (`/etc/reticulum`,
   `~/.reticulum` still ride the plaintext tar).
3. Deterministic permission DENY rules for secret paths, generated from
   `utils.state_inventory`.
4. A one-command kill switch for session ssh/sudo reach (UNKNOWN if one exists).
Today the gpg passphrase + age key sit ON-box: encryption guards a GitHub leak,
not the box/session. Personal credentials never enter any layer (operator 12-02).
