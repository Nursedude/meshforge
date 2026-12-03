#!/bin/bash
# Encrypt the fleet's RNS/LXMF identity PRIVATE KEYS (+ a small allowlist of
# operator-sensitive EnvironmentFile env config) into the memory backup so a box
# rebuild keeps its destination hashes — no fleet-wide path/fan-out churn.
#
# These are SECRETS. They ride the two memory tiers (GitHub private repo + moc1
# rsync) ONLY as gpg-AES256 ciphertext. The passphrase lives in a chmod-600
# on-box file (for this script) AND the operator's password manager (for restore
# after SD death) — it is NEVER in $MEM, never in any backup, never echoed.
#
# Hash-gated: re-encrypts only when an identity actually changes, so gpg's
# non-deterministic output doesn't churn git/rsync on every 6h run.
# ⚠️ A ROTATED passphrase does NOT trigger a re-encrypt: after changing the
# passphrase file, run once with IDENTITY_BACKUP_FORCE_RESEAL=1 (NOT `rm` the
# seal — that disarms the drop guard, review r7) (else the blob still
# needs the OLD passphrase — record both in the password manager until then).
# Auto-discovers identities (RNS identity = a 64-byte file named *identity*) under
# the known roots, so a newly-added identity can't be silently missed.
# Restore: gpg -d identities.tar.gz.gpg | sudo tar xz -C /   (paths preserved)
#
# In the repo since 2026-12-02 (was ~/identity_backup.sh, a backup writer no test
# or deploy could see). utils.state_inventory parses ROOTS and EXTRA_FILES to
# check every spec that claims layer `identity_backup`: keep both one-per-line.
# Scope (operator 2026-12-02): DOMAIN keys only (RNS/LXMF identities, PKI, RNode
# signing keys). Personal credentials (SSH, passkeys, app passwords) NEVER go here.
set -u
# Byte semantics for every grep/sed/sort/case on the seal: under a UTF-8 locale
# grep called a seal line with a non-UTF-8 name "binary" and SKIPPED it, so the
# drop guard could not see that key go (review r9). Cron runs C; the operator's
# shell does not.
export LC_ALL=C

# RUN WITNESS (reviews r8/r9) — ONE rule for every exit, so the audit can never
# read CLEAN beside a writer that is not working:
#   rc 0  -> $FAILED removed, $OK_STAMP touched (utils.state_inventory ages it:
#            a run hung on the lock, or never run, goes stale)
#   rc 75 -> another run holds the lock: not a result, witness untouched
#   other -> $FAILED written (rc, reason, and the paths a refusal names)
# Both live OUTSIDE $MEM (which is mirrored to every peer). Paths pinned by test.
FAILED="$HOME/.local/state/meshforge/ib-writer.failed"
OK_STAMP="$HOME/.local/state/meshforge/ib-writer.ok"
CHANGED="$HOME/.local/state/meshforge/ib-writer.changed"   # D1 key-change notice
# entries older than this are dropped; == utils.state_inventory.IDENTITY_BACKUP_NOTICE_S (test-pinned)
NOTICE_S=604800
TMP=""
OUT=""
FAIL_REASON=""
FAIL_PATHS=()
# Success is EXPLICIT (review r10): bash runs the EXIT trap of a run killed
# by TERM/HUP/INT/PIPE with $? = the last completed command — usually 0 — so
# "rc 0" alone recorded a killed run as a success. Only the two real success
# exits set SUCCEEDED; a 0 without it is an interruption.
SUCCEEDED=0
finish() { local rc=$1; [ "$rc" -eq 0 ] && SUCCEEDED=1; exit "$rc"; }
on_exit() {
  local rc=$?
  if [ "$rc" -eq 0 ] && [ "$SUCCEEDED" -ne 1 ]; then
    rc=1
    FAIL_REASON="interrupted (killed by a signal?) — not a success"
  fi
  [ -n "$TMP" ] && rm -rf "$TMP"
  [ -n "$OUT" ] && rm -f "$OUT/.blob.new" "$OUT/.seal.new" "$OUT/.prev.new"
  [ -n "${CHANGED:-}" ] && rm -f "$CHANGED.new"
  case "$rc" in
    0)  rm -f "$FAILED"; mkdir -p "${OK_STAMP%/*}" && touch "$OK_STAMP" ;;
    75) ;;
    *)  if mkdir -p "${FAILED%/*}"; then
          {
            echo "# identity_backup rc=$rc $(date -u +%Y-%m-%dT%H:%M:%SZ): ${FAIL_REASON:-failed (see the cron_verdict / stderr)}"
            if [ "${#FAIL_PATHS[@]}" -gt 0 ]; then printf '%s\n' "${FAIL_PATHS[@]}"; fi
          } > "$FAILED.new" && mv -fT "$FAILED.new" "$FAILED"
        fi ;;
  esac
  exit "$rc"
}
# Make a signal an explicit failure exit too (deferred while a child runs;
# the SUCCEEDED flag covers that window).
trap 'FAIL_REASON="killed by SIGTERM"; exit 143' TERM
trap 'FAIL_REASON="killed by SIGHUP"; exit 129' HUP
trap 'FAIL_REASON="killed by SIGINT"; exit 130' INT
trap 'FAIL_REASON="killed by SIGPIPE"; exit 141' PIPE
trap on_exit EXIT
MEM="$HOME/.claude/projects/-opt-meshforge/memory"
OUT="$MEM/identity_backup"
PASS_FILE="$HOME/.config/meshforge/.rns_backup_passphrase"   # NO 'identity' in the name → never self-captured by the find below
# 2026-12-02 restore drill: MeshChatX identities (its LXMF address + its isolated rnsd's
# transport identity) were in NO backup layer — added.
ROOTS=(
  "$HOME/.config/meshforge"
  "$HOME/.config/meshanchor"
  "$HOME/.reticulum"
  "/etc/reticulum"
  "$HOME/.nomadnetwork"
  "$HOME/.local/share/meshchatx"
  "$HOME/.local/share/meshchatx-rns"
)
umask 077

[ -r "$PASS_FILE" ] || { FAIL_REASON="no passphrase file"; echo "identity_backup: no passphrase file ($PASS_FILE) — skipping" >&2; exit 3; }
mkdir -p "$OUT" || exit 1

# SEALABLE (review r7 — ONE definition; the drop guard below is "a sealed
# path that is no longer in FILES", so FILES must hold only real keys):
#   discovered: *identity*, a REGULAR file of exactly 64 bytes (raw RNS
#               identity), NOT a source/doc/example suffix (the audit's and the
#               plaintext tar's rule: lib/backup_secrets.sh NOT_A_KEY_SUFFIXES)
#   EXTRA_FILES: a regular, NON-EMPTY file (a truncated RNode key was resealed
#               EMPTY at rc 0 — the only good copy gone)
LIB="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib/backup_secrets.sh"
# shellcheck source=lib/backup_secrets.sh
source "$LIB" 2>/dev/null || { echo "identity_backup: missing $LIB — refusing" >&2; exit 1; }
exempt_suffix() {
  local low="${1,,}" suf
  for suf in "${NOT_A_KEY_SUFFIXES[@]}"; do [[ "$low" == *"$suf" ]] && return 0; done
  return 1
}
# -L: follow symlinks like the reader (and sha256sum, tar -h) do — a key dir
# moved to another disk and linked back must stay the SAME sealed path (r8).
mapfile -d '' found < <(find -L "${ROOTS[@]}" -maxdepth 4 -type f -name '*identity*' -size 64c -print0 2>/dev/null | sort -z)
FILES=()
for f in "${found[@]}"; do exempt_suffix "${f##*/}" || FILES+=("$f"); done
[ "${#FILES[@]}" -gt 0 ] || { echo "identity_backup: no identity files found" >&2; exit 4; }

# Plus operator-sensitive CONFIG the units need at restore — EnvironmentFile=
# env files. Scanned 2026-06-13: no hard credentials, but MINI_DUDEAI_NTFY_TOPIC
# is a publish/subscribe capability and the *_URL values may carry LAN IPs, so
# they ride this ENCRYPTED blob rather than plaintext-to-GitHub. Explicit
# allowlist (NOT globbed) — review any new file before adding it here.
# 2026-12-02: + the RNode provisioning keys (rnodeconf EEPROM signing key, RSA;
# device signing identity). In NO layer until then; losing them means hand
# re-provisioning every RNode this box signed.
EXTRA_FILES=(
  "$HOME/.config/meshforge/mini_dudeai.env"
  "$HOME/.config/meshanchor/chat_pane.env"
  "$HOME/.config/rnodeconf/firmware/signing.key"
  "$HOME/.config/rnodeconf/firmware/device.key"
)
# key-shaped = the audit's / tar's rule (SECRET_EXCLUDES, not an exempt suffix)
key_shaped() {
  local n="${1##*/}" pat
  exempt_suffix "$n" && return 1
  shopt -s nocasematch
  for pat in "${SECRET_EXCLUDES[@]}"; do
    # shellcheck disable=SC2053
    if [[ "$n" == $pat ]]; then shopt -u nocasematch; return 0; fi
  done
  shopt -u nocasematch
  return 1
}
# A key-shaped extra must be NON-EMPTY (a truncated RNode key was resealed
# empty, r7); a config file may be emptied on purpose — an EnvironmentFile is
# cleared, not deleted, and that is a change to back up, not a loss (r8).
for e in "${EXTRA_FILES[@]}"; do
  [ -f "$e" ] || continue
  if key_shaped "$e" && [ ! -s "$e" ]; then continue; fi
  FILES+=("$e")
done

# A name with a backslash/newline/CR cannot round-trip a line-based seal
# (the seal is one line per file): leave it OUT, LOUDLY, and exit 5 — the state audit
# then names that file as uncovered (review r4). Never blind the whole layer.
SKIPPED=0
kept=()
for f in "${FILES[@]}"; do
  case "$f" in
    *\\*|*$'\n'*|*$'\r'*) echo "identity_backup: NOT sealed (unsafe file name): ${f@Q}" >&2
                          SKIPPED=$((SKIPPED + 1)) ;;
    *) kept+=("$f") ;;
  esac
done
FILES=("${kept[@]}")

# One run at a time (review r4: two runs could pair one's seal with the
# other's blob).
LOCK="$HOME/.local/state/meshforge/ib-writer.lock"   # NOT in $MEM (git/rsync'd); no key-shaped name
mkdir -p "${LOCK%/*}" || exit 1
exec 9>"$LOCK"
flock -n 9 || { echo "identity_backup: another run holds $LOCK" >&2; exit 75; }

# Never DROP a sealed file silently (review r6): a key this host's seal holds
# that is no longer a sealable file (deleted, truncated, grown, not a regular
# file) would leave the blob at the next reseal — and with it the only good
# copy. Refuse (exit 6). A key retired ON PURPOSE:
#   IDENTITY_BACKUP_ALLOW_DROP=1 /opt/meshforge/scripts/identity_backup.sh
# A CHANGED but still-sealable key is NOT refused: a new 64-byte identity at the
# same path, or ANY non-empty change to an EXTRA key (signing.key) — it is
# indistinguishable from a deliberate regeneration. It reseals WITHOUT an ack
# (operator D1, 12-02) and is SAID: the KEY-CHANGE NOTICE below keeps the
# previous blob and lists the change for state_audit.
#
# A refusal names its paths in the run witness (on_exit writes it).
refuse() {   # refuse REASON PATH...
  FAIL_REASON="REFUSED: $1"; shift
  FAIL_PATHS=("$@")
  exit 6
}
SEAL="$OUT/MANIFEST.sha256"
PREV="$OUT/.seal.prev"   # the last good seal while a reseal is in flight/failed
HOST=$(hostname -s)
# The guard reads the live seal, else the one a failed reseal set aside
# (review r7: a failed reseal used to disarm the guard for the next run).
guard_seal="$SEAL"
[ -e "$guard_seal" ] || guard_seal="$PREV"
# host line parsed EXACTLY as the reader does: exactly one "host <name>" line
n_host=$(grep -c '^host ' "$guard_seal" 2>/dev/null)
sealed_host=$(sed -n 's/^host //p' "$guard_seal" 2>/dev/null)
if [ -e "$guard_seal" ] && [ "${n_host:-0}" != 1 ] && [ "${IDENTITY_BACKUP_ALLOW_DROP:-}" != "1" ]; then
  echo "identity_backup: REFUSED — $guard_seal has ${n_host:-0} host lines (want 1); cannot tell" \
       "which keys it holds. Inspect it, then re-run with IDENTITY_BACKUP_ALLOW_DROP=1" >&2
  refuse "seal has ${n_host:-0} host lines" "${guard_seal/#$HOME/\~}"
fi
if [ -e "$guard_seal" ] && [ "$sealed_host" = "$HOST" ]; then
  dropped=()
  while IFS= read -r sealed_path; do
    hit=0
    for f in "${FILES[@]}"; do [ "$f" = "$sealed_path" ] && { hit=1; break; }; done
    [ "$hit" -eq 1 ] || dropped+=("$sealed_path")
  done < <(grep -E '^[0-9a-f]{64}  ' "$guard_seal" | cut -c67-)
  if [ "${#dropped[@]}" -gt 0 ] && [ "${IDENTITY_BACKUP_ALLOW_DROP:-}" != "1" ]; then
    echo "identity_backup: REFUSED to reseal — ${#dropped[@]} sealed file(s) are no longer sealable" \
         "(missing / empty / not 64 bytes / not a regular file); the blob keeps the last good copy:" >&2
    printf '  %q\n' "${dropped[@]}" >&2
    echo "  retired on purpose? re-run with IDENTITY_BACKUP_ALLOW_DROP=1" >&2
    refuse "sealed file(s) no longer sealable" "${dropped[@]}"
  fi
fi

[ "${#FILES[@]}" -gt 0 ] || { echo "identity_backup: no sealable identity files" >&2; exit 4; }


# SEAL (state-inventory reviews r3/r4) — MANIFEST.sha256:
#   host <hostname -s>        this dir is rsync'd fleet-wide; a mirrored seal
#                             must not vouch for a peer's keys
#   blob <sha256 of the ciphertext>   binds the seal to THIS blob
#   <sha256>  <path>          one per file, content as ARCHIVED (tar -h
#                             follows symlinks exactly like sha256sum does)
# Written only after gpg succeeded; the ONE thing utils.state_inventory reads.
# The change-gate compares the WHOLE expected seal with the file on disk, so a
# swapped/truncated blob or seal, a mirrored seal, or a changed key reseals.
BLOB="$OUT/identities.tar.gz.gpg"
# The seal LINE format is OURS, never sha256sum's: coreutils escapes some
# names and uutils (Ubuntu 26.04 CI) prints a non-UTF-8 name LOSSILY (U+FFFD)
# — the seal then named a path that does not exist (CI, 12-02). Each file is
# hashed through stdin (follows links, like tar -h) and printed verbatim.
seal_of() {
  local f h
  for f in "$@"; do
    h=$(sha256sum < "$f") || return 1
    printf '%s  %s\n' "${h%% *}" "$f"
  done
}
seal_lines=$(seal_of "${FILES[@]}") || exit 1

expected_seal() {
  echo "# identity_backup seal — what identities.tar.gz.gpg holds (sha256, path)"
  echo "host $HOST"
  echo "blob $1"
  printf '%s\n' "$seal_lines"
}
done_rc() { [ "$SKIPPED" -eq 0 ] && return 0; FAIL_REASON="$SKIPPED file(s) with unsafe names left out"; return 5; }

cur_blob=$( { sha256sum < "$BLOB" | awk '{print $1}'; } 2>/dev/null )
# BYTE compare (cmp), not $(cat): command substitution drops NULs and trailing
# newlines, so a damaged seal could pass the gate and never heal (review r5).
if [ "${IDENTITY_BACKUP_FORCE_RESEAL:-}" != "1" ] && [ -n "$cur_blob" ] && [ -s "$BLOB" ] \
   && expected_seal "$cur_blob" | cmp -s - "$SEAL"; then
  done_rc; finish $?
fi
# KEY-CHANGE NOTICE (operator D1, 12-02): a sealed file whose bytes changed
# reseals WITHOUT asking, but never silently and never losing the old key:
#   * the previous blob is KEPT beside the new one as prev-<blob12>.gpg
#     (same passphrase) — measured on disk, not "probably in git" (r1);
#   * one line per changed path is MERGED into $CHANGED:
#       <epoch> <blob12 of the kept copy | -> <path>
#     earlier entries inside NOTICE_S are kept (r1: a 2nd change wiped the 1st).
# Both land BEFORE the seal is touched: a run that dies after this point
# leaves the old seal, so the next run sees the same change again (r1: a
# notice written after the swap could be lost for good). Which paths are KEYS
# is the reader's call (ONE classifier, utils.state_inventory).
changed=() old_blob=""
if [ -e "$guard_seal" ] && [ "$sealed_host" = "$HOST" ]; then
  old_blob=$(sed -n 's/^blob //p' "$guard_seal" 2>/dev/null)
  while IFS= read -r line; do
    while IFS= read -r nl; do
      [ "${nl:66}" = "${line:66}" ] && [ "${nl:0:64}" != "${line:0:64}" ] && changed+=("${line:66}")
    done <<< "$seal_lines"
  done < <(grep -E '^[0-9a-f]{64}  ' "$guard_seal")
fi
if [ "${#changed[@]}" -gt 0 ]; then
  kept="-"
  if [[ "$old_blob" =~ ^[0-9a-f]{64}$ ]]; then
    id=${old_blob:0:12} prev="$OUT/prev-${old_blob:0:12}.gpg"
    # a kept copy counts only if its CONTENT is the old blob (r2: any
    # non-empty file of that name was trusted)
    if [ -s "$prev" ] && [ "$(sha256sum < "$prev" | cut -c1-12)" = "$id" ]; then
      kept=$id                       # an earlier (failed) run already kept it
    elif [ "$cur_blob" = "$old_blob" ]; then
      cp -- "$BLOB" "$OUT/.prev.new" && mv -fT "$OUT/.prev.new" "$prev" || exit 1
      kept=$id
    fi
  fi
  now=$(date +%s)
  mkdir -p "${CHANGED%/*}" || exit 1
  live=""
  if [ -e "$CHANGED" ]; then
    live=$(awk -v cut=$((now - NOTICE_S)) '/^[0-9]+ [0-9a-f-]+ / && $1 >= cut' "$CHANGED") || exit 1
  fi
  {
    echo "# identity_backup key-change notice: <epoch> <prev blob kept as prev-<id>.gpg | -> <path>"
    [ -z "$live" ] || printf '%s\n' "$live"
    for p in "${changed[@]}"; do
      # dedupe against the LIVE entries only (r2: an expired twin in the old
      # file suppressed the new line — a sealed change with no notice at all)
      printf '%s\n' "$live" | cut -d' ' -f2- | grep -qxF -- "$kept $p" \
        || printf '%s %s %s\n' "$now" "$kept" "$p"
    done
  } > "$CHANGED.new" && mv -fT "$CHANGED.new" "$CHANGED" || exit 1
  echo "identity_backup: ${#changed[@]} sealed file(s) CHANGED — resealing; previous blob" \
       "$( [ "$kept" = - ] && echo "NOT on disk (blob did not match its seal)" || echo "kept as prev-$kept.gpg"):" >&2
  printf '  %q\n' "${changed[@]}" >&2
fi

# No LIVE seal while the blob is being replaced: a failed run leaves none (the
# audit then reads the layer absent — honest), never an old seal beside a new
# blob. The old one is set aside as $PREV so the drop guard stays armed.
if [ -e "$SEAL" ]; then mv -fT "$SEAL" "$PREV" || exit 1; fi

# Stage tarball OUTSIDE $MEM (plaintext must never land in the backup dir) with
# root-relative paths so restore is a clean `tar xz -C /`. -h: archive the
# bytes the seal hashed, never a bare symlink (review r4).
TMP=$(mktemp -d) || exit 1
rel=(); for f in "${FILES[@]}"; do rel+=("${f#/}"); done
tar -czhf "$TMP/identities.tar.gz" -C / -- "${rel[@]}" || exit 1
# a key that changed while it was being archived: the seal would lie — retry next run
[ "$(seal_of "${FILES[@]}")" = "$seal_lines" ] || { echo "identity_backup: a key changed during the run — not sealed" >&2; exit 1; }

# Manifest = paths only (NOT secret), for the restore doc. Staged; it lands
# only beside the blob it describes (review r8 N7).
{ echo "# RNS/LXMF identity keys + operator env config — ${#FILES[@]} files, gpg AES256."
  echo "# Restore: gpg -d identities.tar.gz.gpg | sudo tar xz -C /"
  echo "# (passphrase from your password manager; sudo only needed for /etc paths)"
  echo "# generated $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf '%s\n' "${FILES[@]}"; } > "$TMP/MANIFEST.txt" || exit 1

# Encrypt into the SAME dir, then rename (atomic): the blob is never half-written.
gpg --batch --yes --quiet --pinentry-mode loopback \
    --passphrase-file "$PASS_FILE" --cipher-algo AES256 \
    -o "$OUT/.blob.new" -c "$TMP/identities.tar.gz" || exit 1
mv -fT "$OUT/.blob.new" "$BLOB" || exit 1   # -T: never INTO a dir named like the blob
new_blob=$(sha256sum < "$BLOB" | awk '{print $1}')
[[ "$new_blob" =~ ^[0-9a-f]{64}$ ]] || { echo "identity_backup: cannot hash the new blob — not sealed" >&2; exit 1; }
expected_seal "$new_blob" > "$OUT/.seal.new" && mv -fT "$OUT/.seal.new" "$SEAL" || exit 1
mv -fT "$TMP/MANIFEST.txt" "$OUT/MANIFEST.txt" || exit 1
rm -f "$OUT/.source_sha256" "$PREV"   # pre-r4 gate file; set-aside seal

echo "identity_backup: encrypted ${#FILES[@]} identities (blob ${new_blob:0:12})" >&2
done_rc; finish $?
