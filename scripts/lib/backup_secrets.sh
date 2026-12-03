# shellcheck shell=bash
# backup_secrets.sh — what fleet_backup.sh must NEVER put in its plaintext tar.
#
# The nightly fleet_backup archive is plaintext and scp'd to every peer, so a
# secret-shaped file must not ride it (2026-12-02 state inventory, review r1).
# A key that is excluded here belongs in identity_backup (gpg) — the state
# audit (utils.state_inventory) flags every name these patterns match until a
# layer that is NOT this tar holds it.
#
# ONE list, two consumers: SECRET_EXCLUDES below and
# utils.state_inventory.PLAINTEXT_TAR_EXCLUDES are pinned equal by test, and
# both match case-INsensitively (tar --ignore-case / Python .lower()).
SECRET_EXCLUDES=("*.key" "*.pem" "*.p12" "*.pfx" "*passw*" "*pwfile*" "*psk*" "*secret*" "*token*" "*credential*" "*identity*")

# mf_copy_tree_no_secrets SRC DST
#   Copies SRC's tree into DST (created) minus SECRET_EXCLUDES.
#   rc 0 = copied whole (minus excludes); rc 1 = tar failed on either side —
#   DST is removed so a PARTIAL tree never rides the archive as if complete.
mf_copy_tree_no_secrets() {
    local src="${1:-}" dst="${2:-}" pat
    local -a ex=(--ignore-case)
    [[ -d "$src" && -n "$dst" ]] || return 1
    for pat in "${SECRET_EXCLUDES[@]}"; do ex+=(--exclude="$pat"); done
    mkdir -p "$dst" || return 1
    # PIPESTATUS, not the caller's pipefail: a failed READ side must count
    # even when this is sourced into a shell without `set -o pipefail`.
    tar -C "$src" "${ex[@]}" -cf - . 2>/dev/null | tar -C "$dst" -xpf - 2>/dev/null
    local -a rcs=("${PIPESTATUS[@]}")
    if [[ "${rcs[0]}" == 0 && "${rcs[1]}" == 0 ]]; then
        return 0
    fi
    rm -rf -- "$dst"
    return 1
}
