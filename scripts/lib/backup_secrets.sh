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
# A FILE whose name matches but ends in one of these is source/doc/example, not
# a secret: it IS copied (and the audit does not call it a key). A DIRECTORY
# whose name matches is dropped whole, suffix or not (and the audit calls every
# file under it a key). One rule, both sides (review r6: tar used to drop
# token_refresh.sh / identity_map.yaml that the audit never looked for).
NOT_A_KEY_SUFFIXES=(".py" ".pyc" ".md" ".rst" ".patch" ".diff" ".sh" ".html" ".htm" ".js" ".css" ".example" ".sample")

# mf_copy_tree_no_secrets SRC DST
#   Copies SRC's tree into DST (created) minus the secret-shaped paths above.
#   rc 0 = copied whole (minus excludes); rc 1 = find/tar failed —
#   DST is removed so a PARTIAL tree never rides the archive as if complete.
mf_copy_tree_no_secrets() {
    local src="${1:-}" dst="${2:-}" pat suf list
    [[ -d "$src" && -n "$dst" ]] || return 1
    local -a match=() exempt=()
    for pat in "${SECRET_EXCLUDES[@]}"; do match+=(-o -iname "$pat"); done
    for suf in "${NOT_A_KEY_SUFFIXES[@]}"; do exempt+=(-o -iname "*$suf"); done
    match=("${match[@]:1}")
    exempt=("${exempt[@]:1}")
    list=$(mktemp) || return 1
    # The INCLUDE list: every entry except secret-named dirs (pruned whole)
    # and secret-named non-dirs (unless source/doc/example). NUL-separated,
    # archived literally with --no-recursion: exactly this set, nothing else.
    if ! ( cd "$src" && find . -mindepth 1 \
            \( -type d \( "${match[@]}" \) -prune \) -o \
            \( \( -type d -o ! \( "${match[@]}" \) -o \( "${exempt[@]}" \) \) -print0 \) ) \
            > "$list" 2>/dev/null; then
        rm -f -- "$list"
        return 1
    fi
    mkdir -p "$dst" || { rm -f -- "$list"; return 1; }
    # PIPESTATUS, not the caller's pipefail: a failed READ side must count
    # even when this is sourced into a shell without `set -o pipefail`.
    tar -C "$src" --null --no-recursion -T "$list" -cf - 2>/dev/null \
        | tar -C "$dst" -xpf - 2>/dev/null
    local -a rcs=("${PIPESTATUS[@]}")
    rm -f -- "$list"
    if [[ "${rcs[0]}" == 0 && "${rcs[1]}" == 0 ]]; then
        return 0
    fi
    rm -rf -- "$dst"
    return 1
}
