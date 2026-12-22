#!/system/bin/sh
# =============================================================================
# moto-ota-root-keeper.sh — "Path A" on-device OTA root keeper
#
# Device: Motorola Moto G Play 2026 (nevada / XT2615V, MediaTek MT6835,
#         Virtual A/B, GKI init_boot in its own 8 MiB partition, Magisk 31.1)
#
# WHAT IT DOES
#   * Installed as /data/adb/service.d/moto-ota-root-keeper.sh (Magisk
#     late_start service stage, root). Self-backgrounds, then polls every
#     POLL_INTERVAL seconds (default 60) forever.
#   * Detects that an OTA has FINISHED applying to the INACTIVE slot and the
#     automatic reboot has not happened yet (2-of-2 signals, see README).
#   * In that window: archives evidence, patches the new stock init_boot with
#     the device's own Magisk (boot_patch.sh), dd's it to the inactive slot
#     (read-back verified), restores the preserved patched modem image when the
#     baseband is unchanged, and writes a receipt JSON.
#
# SAFETY MODEL (enforced in code)
#   * Never writes the ACTIVE slot's init_boot or md1img  (guard_target()).
#   * Never acts while the OTA is mid-apply: needs 2-of-2 signals AND
#     CONFIRM_POLLS consecutive identical polls (default 2).
#   * Every partition write is read back and sha256-verified.
#   * Idempotent: state lives in baseline.env; re-runs are no-ops or retries.
#   * Bounded log file, evidence retention (2 events), flock single-instance.
#
# MODES
#   (none)         self-background, run forever      (service.d / installer)
#   --foreground   stay in the foreground (internal)
#   --once         single poll cycle, then exit (testing; CONFIRM_POLLS -> 1)
#   DRY_RUN=1      in $STATE_DIR/config: log everything, write NO partitions
#
# See scripts/README.md for design rationale, exact signals, limitations and
# the test plan.
# =============================================================================

SCRIPT_VERSION="1.0.0-s3gate"
KEEPER_TAG="moto-ota-keeper"

# --------------------------- tunables ---------------------------------------
POLL_INTERVAL=60            # seconds between polls
CONFIRM_POLLS=2             # consecutive identical positive polls required
DRY_RUN=0                   # 1 = log only, never write partitions
S2_FALLBACK_BOOTCTL=1       # use bootctl slot-flip as s2 only if blockdev unusable
LOG_MAX_BYTES=131072         # rotate keeper.log past 128 KiB ...
LOG_KEEP_BYTES=65536         # ... keeping the last 64 KiB
EVIDENCE_KEEP=2             # evidence directories retained
INIT_BOOT_MAX_BYTES=8388608 # 8 MiB GKI init_boot partition
PREINITDEVICE=sdc18         # per-device Magisk preinit device (owner's unit)
HEARTBEAT_CYCLES=60         # ~1 h heartbeat at 60 s polls

STATE_DIR=/data/local/tmp/moto-ota-keeper
EVID_DIR=/data/local/tmp/ota-evidence
OTA_PKG_DIR=/data/ota_package
MAGISK_DIR=/data/adb/magisk
STAGED_MODEM=/data/local/tmp/md1img-patched.signed.img
BY_NAME=/dev/block/by-name

LOG_FILE=$STATE_DIR/keeper.log
BASELINE=$STATE_DIR/baseline.env
STATE_FILE=$STATE_DIR/state.env
FLAG_MODEM_REBUILD=$STATE_DIR/modem-rebuild-needed

mkdir -p "$STATE_DIR" "$EVID_DIR" 2>/dev/null

# Optional overrides (DRY_RUN, POLL_INTERVAL, CONFIRM_POLLS, ...)
[ -f "$STATE_DIR/config" ] && . "$STATE_DIR/config"

# --------------------------- argument handling ------------------------------
FOREGROUND=0
ONCE=0
for arg in "$@"; do
  case "$arg" in
    --foreground) FOREGROUND=1 ;;
    --once) ONCE=1; FOREGROUND=1; CONFIRM_POLLS=1 ;;
    *) : ;;
  esac
done

# Self-background so Magisk's service.d runner (and the installer) are not
# blocked by our infinite poll loop.
if [ "$FOREGROUND" != "1" ]; then
  nohup "$0" --foreground </dev/null >>"$LOG_FILE" 2>&1 &
  exit 0
fi

# --------------------------- helpers ----------------------------------------

jesc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

rotate_log() {
  _sz=$(wc -c <"$LOG_FILE" 2>/dev/null | tr -d '[:space:]')
  case "$_sz" in ''|*[!0-9]*) return 0 ;; esac
  if [ "$_sz" -gt "$LOG_MAX_BYTES" ]; then
    tail -c "$LOG_KEEP_BYTES" "$LOG_FILE" >"$LOG_FILE.tmp" 2>/dev/null && mv "$LOG_FILE.tmp" "$LOG_FILE"
  fi
}

log() {
  _ts=$(date '+%Y-%m-%d %H:%M:%S')
  echo "$_ts [$$] $*" >>"$LOG_FILE" 2>/dev/null
  /system/bin/log -t "$KEEPER_TAG" "$*" >/dev/null 2>&1
  rotate_log
}

# cat (not a shell redirect) so a missing partition yields an empty hash
# instead of a shell "cannot open" error in the log.
sha_of() { cat "$1" 2>/dev/null | sha256sum 2>/dev/null | awk '{print $1}'; }

part_dev() { printf '%s/%s' "$BY_NAME" "$1"; }

current_slot_suffix() {
  getprop ro.boot.slot_suffix 2>/dev/null | tr -d '[:space:]'
}

other_suffix() {
  case "$1" in
    _a) echo _b ;;
    _b) echo _a ;;
    *) echo '' ;;
  esac
}

BOOTCTL=""
find_bootctl() {
  if command -v bootctl >/dev/null 2>&1; then
    BOOTCTL=bootctl
  elif [ -x /system/bin/bootctl ]; then
    BOOTCTL=/system/bin/bootctl
  elif [ -x "$MAGISK_DIR/bootctl" ]; then
    BOOTCTL=$MAGISK_DIR/bootctl
  fi
}

# bootctl get-active-boot-slot prints 0/1; map to _a/_b (empty if unusable)
bootctl_active_suffix() {
  [ -n "$BOOTCTL" ] || { echo ''; return; }
  _o=$("$BOOTCTL" get-active-boot-slot 2>/dev/null | tr -d '[:space:]')
  case "$_o" in
    0) echo _a ;;
    1) echo _b ;;
    *) echo '' ;;
  esac
}

# --------------------------- baseline / state -------------------------------

# get_base IB|MD1|LK|DTBO -> stored hash for the CURRENT inactive slot
get_base() {
  eval "printf '%s' \"\${BASE_$1$INACTIVE_SUFFIX:-missing}\""
}

set_kv() { # key value — plain key=value persistence in baseline.env
  if grep -q "^$1=" "$BASELINE" 2>/dev/null; then
    sed -i "s|^$1=.*|$1=$2|" "$BASELINE" 2>/dev/null
  else
    echo "$1=$2" >>"$BASELINE"
  fi
}

# set_base IB|MD1|LK|DTBO value — update stored hash AND in-memory baseline (get_base
# reads the sourced vars, so without the eval a successful trigger would re-fire every
# confirm window); no-op in dry-run
set_base() {
  [ "$DRY_RUN" = "1" ] && return 0
  set_kv "BASE_$1$INACTIVE_SUFFIX" "$2"
  eval "BASE_$1$INACTIVE_SUFFIX=\"$2\""
}

# Full rewrite of baseline.env from current device state. Preserves staged
# modem keys from the previously sourced baseline (installer-recorded).
refresh_baselines() {
  _ib=$(sha_of "$(part_dev "init_boot$INACTIVE_SUFFIX")")
  _md=$(sha_of "$(part_dev "md1img$INACTIVE_SUFFIX")")
  _lk=$(sha_of "$(part_dev "lk$INACTIVE_SUFFIX")")
  _dt=$(sha_of "$(part_dev "dtbo$INACTIVE_SUFFIX")")
  _ts=$(date +%Y%m%d-%H%M%S)
  {
    echo "ACTIVE_SLOT_SUFFIX=$ACTIVE_SUFFIX"
    echo "INSTALL_TS=${INSTALL_TS:-$_ts}"
    echo "BUILD_FP=\"$(getprop ro.build.fingerprint)\""
    echo "BUILD_INCREMENTAL=\"$(getprop ro.build.version.incremental)\""
    echo "BASEBAND=\"$(getprop gsm.version.baseband)\""
    echo "STAGED_MODEM_SHA=${STAGED_MODEM_SHA:-missing}"
    echo "STAGED_MODEM_SIZE=${STAGED_MODEM_SIZE:-0}"
    echo "BASE_IB$INACTIVE_SUFFIX=$_ib"
    echo "BASE_MD1$INACTIVE_SUFFIX=$_md"
    echo "BASE_LK$INACTIVE_SUFFIX=$_lk"
    echo "BASE_DTBO$INACTIVE_SUFFIX=$_dt"
  } >"$BASELINE.tmp" && mv "$BASELINE.tmp" "$BASELINE"
  # reload in-memory baseline vars: get_base() reads sourced vars, and after a
  # slot flip they would otherwise refer to the old slot's stale values
  . "$BASELINE" 2>/dev/null || true
  log "baselines refreshed for inactive slot $INACTIVE_SUFFIX (ib=$_ib md1=$_md lk=$_lk)"
}

save_state() {
  printf 'LAST_ACTIVE_SLOT=%s\nLAST_UPDATE=%s\n' \
    "$ACTIVE_SUFFIX" "$(date +%Y%m%d-%H%M%S)" >"$STATE_FILE.tmp" &&
    mv "$STATE_FILE.tmp" "$STATE_FILE"
}

# --------------------------- write guards -----------------------------------

# A partition write may only ever target the INACTIVE slot, on a live block
# device, with the running slot unchanged since we started. Called immediately
# before every dd.
guard_target() { # $1 = suffixed partition name, e.g. init_boot_b
  case "$1" in
    *"$INACTIVE_SUFFIX") : ;;
    *)
      log "GUARD-FAIL: target $1 is not the inactive slot ($INACTIVE_SUFFIX)"
      return 1
      ;;
  esac
  _p=$BY_NAME/$1
  [ -b "$_p" ] || { log "GUARD-FAIL: $_p is not a block device"; return 1; }
  _now=$(current_slot_suffix)
  [ "$_now" = "$ACTIVE_SUFFIX" ] || {
    log "GUARD-FAIL: active slot changed mid-run (now $_now); aborting write"
    return 1
  }
  return 0
}

# dd the image, then read back exactly size(image) bytes and compare sha256.
dd_write_verify() { # $1 image file, $2 suffixed partition name
  _img=$1
  _part=$2
  _sz=$(wc -c <"$_img" | tr -d '[:space:]')
  dd if="$_img" of="$BY_NAME/$_part" bs=4096 conv=fsync >>"$LOG_FILE" 2>&1 || {
    log "dd FAILED writing $_part"
    return 1
  }
  _src=$(sha_of "$_img")
  _rb=$(head -c "$_sz" "$BY_NAME/$_part" 2>/dev/null | sha256sum 2>/dev/null | awk '{print $1}')
  if [ -n "$_rb" ] && [ "$_rb" = "$_src" ]; then
    log "write-verified $_part (size=$_sz sha=$_src)"
    return 0
  fi
  log "WRITE-VERIFY FAILED: $_part (expected $_src got ${_rb:-none})"
  return 1
}

# Search a printable needle inside the first 16 MiB of an image (used for
# baseband version strings in md1img).
img_has_string() { # $1 file, $2 needle
  dd if="$1" bs=1048576 count=16 2>/dev/null |
    tr -c '[:print:]' '\n' |
    grep -Fq -- "$2" 2>/dev/null
}

prune_evidence() {
  ls -1dt "$EVID_DIR"/*/ 2>/dev/null | tail -n +$((EVIDENCE_KEEP + 1)) | while read -r d; do
    _dd=${d%/}
    rm -rf "$_dd" && log "pruned old evidence dir $_dd"
  done
}

# --------------------------- init -------------------------------------------

init() {
  # single instance
  # Single instance via pidfile: Android's shell `exec N>file` FD does not
  # survive into child commands (toybox flock -n N -> EBADF), so use a pidfile.
  LOCK_PID="$STATE_DIR/keeper.pid"
  if [ -f "$LOCK_PID" ]; then
    _old=$(tr -dc '0-9' < "$LOCK_PID" 2>/dev/null)
    if [ -n "$_old" ] && [ "$_old" != "$$" ] && kill -0 "$_old" 2>/dev/null && \
       tr '\0' ' ' < "/proc/$_old/cmdline" 2>/dev/null | grep -q 'moto-ota-root-keeper'; then
      echo "another keeper instance is running (pid $_old)" >&2
      exit 0
    fi
  fi
  echo "$$" > "$LOCK_PID"

  ACTIVE_SUFFIX=$(current_slot_suffix)
  if [ -z "$ACTIVE_SUFFIX" ]; then
    log "FATAL: ro.boot.slot_suffix is empty; cannot determine slots; exiting"
    exit 1
  fi
  INACTIVE_SUFFIX=$(other_suffix "$ACTIVE_SUFFIX")
  find_bootctl

  BASELINE_REFRESHED=0
  if [ -f "$BASELINE" ]; then
    . "$BASELINE"
    if [ "${ACTIVE_SLOT_SUFFIX:-}" != "$ACTIVE_SUFFIX" ]; then
      log "baseline slot ($ACTIVE_SLOT_SUFFIX) != running slot ($ACTIVE_SUFFIX); refreshing baselines"
      refresh_baselines
      BASELINE_REFRESHED=1
    fi
  else
    log "no baseline.env found; recording initial baselines"
    refresh_baselines
    BASELINE_REFRESHED=1
  fi

  # self-heal: record the staged modem sha if the installer baseline lacks it
  if [ "${STAGED_MODEM_SHA:-missing}" = "missing" ] && [ -f "$STAGED_MODEM" ]; then
    STAGED_MODEM_SHA=$(sha_of "$STAGED_MODEM")
    STAGED_MODEM_SIZE=$(wc -c <"$STAGED_MODEM" | tr -d '[:space:]')
    set_kv STAGED_MODEM_SHA "$STAGED_MODEM_SHA"
    set_kv STAGED_MODEM_SIZE "$STAGED_MODEM_SIZE"
    log "self-heal: recorded staged modem sha $STAGED_MODEM_SHA"
  fi

  if [ -f "$STATE_FILE" ]; then
    . "$STATE_FILE"
  fi
  if [ "${LAST_ACTIVE_SLOT:-}" != "$ACTIVE_SUFFIX" ]; then
    if [ -n "${LAST_ACTIVE_SLOT:-}" ]; then
      log "ACTIVE SLOT FLIP: $LAST_ACTIVE_SLOT -> $ACTIVE_SUFFIX (OTA reboot happened; keeper is running, so Magisk root SURVIVED)"
    fi
    [ "$BASELINE_REFRESHED" = "1" ] || refresh_baselines
    save_state
  fi

  log "keeper v$SCRIPT_VERSION started (pid $$) active=$ACTIVE_SUFFIX inactive=$INACTIVE_SUFFIX dry_run=$DRY_RUN poll=${POLL_INTERVAL}s confirm=$CONFIRM_POLLS bootctl=${BOOTCTL:-none})"
}

# --------------------------- trigger handler --------------------------------

# receipt fields are populated into globals by handle_trigger, then emitted
write_receipt() { # $1 output path
  _R=$1
  _ibw=false; [ "$IB_WRITE_VERIFIED" = "true" ] && _ibw=true
  _mdw=false; [ "$MD_WRITE_VERIFIED" = "true" ] && _mdw=true
  _dr=false;  [ "$DRY_RUN" = "1" ] && _dr=true
  _s1=true;  [ "$S1_VAL" = "1" ] && _s1=true
  _s2=true;  [ "$S2_VAL" = "1" ] && _s2=true
  {
    printf '{\n'
    printf '  "schema": "moto-ota-keeper-receipt/1",\n'
    printf '  "keeper_version": "%s",\n' "$SCRIPT_VERSION"
    printf '  "generated": "%s",\n' "$(date '+%Y-%m-%dT%H:%M:%S')"
    printf '  "dry_run": %s,\n' "$_dr"
    printf '  "device": {\n'
    printf '    "active_slot": "%s",\n' "$(jesc "$ACTIVE_SUFFIX")"
    printf '    "target_slot": "%s",\n' "$(jesc "$INACTIVE_SUFFIX")"
    printf '    "build_fingerprint": "%s",\n' "$(jesc "$BUILD_FP")"
    printf '    "build_incremental": "%s",\n' "$(jesc "$BUILD_INC")"
    printf '    "baseband": "%s"\n' "$(jesc "$BASEBAND_VAL")"
    printf '  },\n'
    printf '  "trigger": {\n'
    printf '    "s1_init_boot_changed": %s,\n' "$_s1"
    printf '    "s1_baseline_hash": "%s",\n' "$(jesc "$BASE_IB_OLD")"
    printf '    "s1_observed_hash": "%s",\n' "$(jesc "$STOCK_IB_SHA")"
    printf '    "s2_readonly": %s,\n' "$_s2"
    printf '    "s2_source": "%s",\n' "$(jesc "$S2_USED")"
    printf '    "bootctl_active_slot": "%s",\n' "$(jesc "$BT_USED")"
    printf '    "confirm_polls": %s\n' "$CONFIRM_POLLS"
    printf '  },\n'
    printf '  "evidence": {\n'
    printf '    "dir": "%s",\n' "$(jesc "$EV")"
    printf '    "init_boot_stock_sha256": "%s",\n' "$(jesc "$IB_STOCK_SHA")"
    printf '    "init_boot_stock_size": %s,\n' "${IB_STOCK_SZ:-0}"
    printf '    "md1img_sha256": "%s",\n' "$(jesc "$MD_CUR_SHA")"
    printf '    "lk_sha256": "%s",\n' "$(jesc "$LK_SHA")"
    printf '    "ota_zips": %s,\n' "$OTA_ZIPS_JSON"
    printf '    "data_free_kb_at_trigger": %s\n' "${FREE_KB:-0}"
    printf '  },\n'
    printf '  "actions": {\n'
    printf '    "init_boot": {\n'
    printf '      "status": "%s",\n' "$(jesc "$IB_STATUS")"
    printf '      "patched_sha256": "%s",\n' "$(jesc "$IB_PATCHED_SHA")"
    printf '      "patched_size": %s,\n' "${IB_PATCHED_SZ:-0}"
    printf '      "partition": "init_boot%s",\n' "$(jesc "$INACTIVE_SUFFIX")"
    printf '      "write_verified": %s\n' "$_ibw"
    printf '    },\n'
    printf '    "md1img": {\n'
    printf '      "status": "%s",\n' "$(jesc "$MD_STATUS")"
    printf '      "reason": "%s",\n' "$(jesc "$MD_REASON")"
    printf '      "staged_sha256": "%s",\n' "$(jesc "$MD_STAGED_SHA")"
    printf '      "staged_size": %s,\n' "${MD_STAGED_SZ:-0}"
    printf '      "write_verified": %s\n' "$_mdw"
    printf '    },\n'
    printf '    "lk": {\n'
    printf '      "status": "%s",\n' "$(jesc "$LK_STATUS")"
    printf '      "sha256": "%s"\n' "$(jesc "$LK_SHA")"
    printf '    }\n'
    printf '  },\n'
    printf '  "flags": {\n'
    printf '    "modem_rebuild_needed": %s\n' "$([ -f "$FLAG_MODEM_REBUILD" ] && echo true || echo false)"
    printf '  }\n'
    printf '}\n'
  } >"$_R"
}

handle_trigger() {
  STOCK_IB_SHA=$1
  BASE_IB_OLD=$2
  S2_USED=$3
  BT_USED=$4

  # dry-run dedupe: don't re-handle the same OTA image every poll
  if [ "$DRY_RUN" = "1" ]; then
    _m=$STATE_DIR/dryrun-seen$INACTIVE_SUFFIX
    if [ -f "$_m" ] && [ "$(cat "$_m" 2>/dev/null)" = "$STOCK_IB_SHA" ]; then
      return 0
    fi
    echo "$STOCK_IB_SHA" >"$_m"
  fi

  TS=$(date +%Y%m%d-%H%M%S)
  EV=$EVID_DIR/$TS$INACTIVE_SUFFIX
  mkdir -p "$EV" || { log "cannot create evidence dir $EV"; return 1; }
  log "===== TRIGGER ($TS): OTA applied to slot $INACTIVE_SUFFIX, auto-reboot not yet happened ====="

  IB_PART=$(part_dev "init_boot$INACTIVE_SUFFIX")
  MD_PART=$(part_dev "md1img$INACTIVE_SUFFIX")
  LK_PART=$(part_dev "lk$INACTIVE_SUFFIX")

  BUILD_FP=$(getprop ro.build.fingerprint)
  BUILD_INC=$(getprop ro.build.version.incremental)
  BASEBAND_VAL=$(getprop gsm.version.baseband)

  # ---- 1. evidence ---------------------------------------------------------
  FREE_KB=$(df -k /data 2>/dev/null | tail -n 1 | awk '{print $4}')
  case "$FREE_KB" in ''|*[!0-9]*) FREE_KB=0 ;; esac

  IB_STOCK_IMG=$EV/init_boot_stock$INACTIVE_SUFFIX.img
  dd if="$IB_PART" of="$IB_STOCK_IMG" bs=4096 >>"$LOG_FILE" 2>&1
  IB_STOCK_SHA=$(sha_of "$IB_STOCK_IMG")
  IB_STOCK_SZ=$(wc -c <"$IB_STOCK_IMG" | tr -d '[:space:]')

  MDUMP=$EV/md1img_stock$INACTIVE_SUFFIX.img
  if [ "$FREE_KB" -gt 262144 ]; then
    dd if="$MD_PART" of="$MDUMP" bs=1048576 >>"$LOG_FILE" 2>&1
  else
    MDUMP=""
    log "WARN: only ${FREE_KB}KB free on /data; skipping md1img evidence dump"
  fi

  LKDUMP=$EV/lk$INACTIVE_SUFFIX.img
  dd if="$LK_PART" of="$LKDUMP" bs=1048576 >>"$LOG_FILE" 2>&1

  OTA_ZIPS_JSON='[]'
  if [ -d "$OTA_PKG_DIR" ]; then
    _items=""
    _found=0
    for z in "$OTA_PKG_DIR"/*.zip; do
      [ -f "$z" ] || continue
      _zk=$(wc -c <"$z" | tr -d '[:space:]')
      if [ $((FREE_KB * 1024)) -lt $((_zk + 209715200)) ]; then
        log "WARN: not enough free space to copy $(basename "$z") ($_zk B); leaving it in $OTA_PKG_DIR"
        continue
      fi
      if cp "$z" "$EV/" >>"$LOG_FILE" 2>&1; then
        if [ "$_found" = 1 ]; then _items="$_items, "; fi
        _items="$_items\"$(jesc "$(basename "$z")")\""
        _found=1
      else
        log "WARN: could not copy $(basename "$z")"
      fi
    done
    [ "$_found" = 1 ] && OTA_ZIPS_JSON="[$_items]"
  fi

  {
    echo "trigger_ts=$TS"
    echo "active_slot=$ACTIVE_SUFFIX target_slot=$INACTIVE_SUFFIX"
    echo "build_fingerprint=$BUILD_FP"
    echo "build_incremental=$BUILD_INC"
    echo "baseband=$BASEBAND_VAL"
    echo "stock_init_boot_sha256=$IB_STOCK_SHA (size $IB_STOCK_SZ)"
    echo "s2_source=$S2_USED bootctl_active=$BT_USED bootctl_binary=${BOOTCTL:-none}"
    getprop 2>/dev/null | grep -E 'ro\.build\.(fingerprint|version|date)|ro\.boot\.slot|gsm\.version' || true
  } >"$EV/ota-context.txt" 2>/dev/null

  # ---- 2. patch the NEW stock init_boot with the device's own Magisk -------
  IB_STATUS=not-attempted
  IB_PATCHED_SHA=""
  IB_PATCHED_SZ=0
  IB_WRITE_VERIFIED=false
  NEW_IMG=$MAGISK_DIR/new-boot.img
  if [ ! -f "$MAGISK_DIR/boot_patch.sh" ]; then
    IB_STATUS=no-magisk
    log "ERROR: $MAGISK_DIR/boot_patch.sh not found; cannot patch init_boot"
  else
    rm -f "$NEW_IMG"
    log "patching stock init_boot with device Magisk (KEEPVERITY KEEPFORCEENCRYPT PREINITDEVICE=$PREINITDEVICE)"
    (
      cd "$MAGISK_DIR" || exit 1
      KEEPVERITY=true KEEPFORCEENCRYPT=true PREINITDEVICE="$PREINITDEVICE" \
        sh boot_patch.sh "$IB_STOCK_IMG"
    ) >>"$LOG_FILE" 2>&1
    _rc=$?
    if [ "$_rc" -eq 0 ] && [ -f "$NEW_IMG" ]; then
      IB_PATCHED_SZ=$(wc -c <"$NEW_IMG" | tr -d '[:space:]')
      IB_PATCHED_SHA=$(sha_of "$NEW_IMG")
      PART_SZ=$(blockdev --getsize64 "$IB_PART" 2>/dev/null | tr -d '[:space:]')
      case "$PART_SZ" in ''|*[!0-9]*) PART_SZ=$INIT_BOOT_MAX_BYTES ;; esac
      if [ "$IB_PATCHED_SZ" -le 0 ]; then
        IB_STATUS=patch-empty
        log "ERROR: boot_patch.sh produced an empty image"
      elif [ "$IB_PATCHED_SZ" -gt "$INIT_BOOT_MAX_BYTES" ] || [ "$IB_PATCHED_SZ" -gt "$PART_SZ" ]; then
        IB_STATUS=patch-too-big
        log "ERROR: patched init_boot is $IB_PATCHED_SZ B (partition $PART_SZ B, max $INIT_BOOT_MAX_BYTES B); NOT flashing"
      elif [ "$DRY_RUN" = "1" ]; then
        IB_STATUS=dry-run-would-flash
        log "DRY-RUN: would dd $NEW_IMG ($IB_PATCHED_SZ B sha $IB_PATCHED_SHA) -> init_boot$INACTIVE_SUFFIX"
      else
        # extra guard: inactive init_boot must be byte-identical to our dump
        _cur=$(sha_of "$IB_PART")
        if [ "$_cur" != "$IB_STOCK_SHA" ]; then
          IB_STATUS=target-changed-mid-run
          log "ERROR: inactive init_boot changed since evidence dump; NOT flashing"
        elif guard_target "init_boot$INACTIVE_SUFFIX" &&
          dd_write_verify "$NEW_IMG" "init_boot$INACTIVE_SUFFIX"; then
          IB_STATUS=patched-verified
          IB_WRITE_VERIFIED=true
          set_base IB "$IB_PATCHED_SHA"
          log "init_boot$INACTIVE_SUFFIX re-patched with Magisk and write-verified; root will survive the slot flip"
        else
          IB_STATUS=write-failed
        fi
      fi
    else
      IB_STATUS=boot-patch-failed
      log "ERROR: boot_patch.sh failed (rc=$_rc) for $IB_STOCK_IMG"
    fi
  fi

  # ---- 3. modem (carrier patch) --------------------------------------------
  MD_STATUS=not-attempted
  MD_REASON=""
  MD_WRITE_VERIFIED=false
  MD_STAGED_SHA=""
  MD_STAGED_SZ=0
  MD_BASE_SHA=$(get_base MD1)
  MD_CUR_SHA=$(sha_of "$MD_PART")

  SAME_BB=0
  if [ -z "$MD_CUR_SHA" ]; then
    MD_REASON=md1img-partition-unreadable
  elif [ "$MD_CUR_SHA" = "$MD_BASE_SHA" ]; then
    # unchanged (typically still the retail all-zero image): the OTA payload
    # did not carry a modem; flashing our preserved patched image is required
    # (slot B would otherwise boot with no radio) and is baseband-safe.
    SAME_BB=1
    MD_REASON="ota-shipped-no-modem (inactive md1img unchanged vs baseline)"
  elif [ -z "$MDUMP" ]; then
    MD_REASON="no md1img evidence dump; cannot compare baseband"
  else
    _BB=$(getprop gsm.version.baseband | tr -d '[:space:]')
    if [ -z "$_BB" ]; then
      MD_REASON="baseband prop empty; cannot compare"
    elif img_has_string "$MDUMP" "$_BB" && img_has_string "$STAGED_MODEM" "$_BB"; then
      SAME_BB=1
      MD_REASON="baseband unchanged ($_BB)"
    else
      MD_REASON="baseband changed or not detected in images ($_BB)"
    fi
  fi

  if [ "$SAME_BB" = "1" ]; then
    if [ ! -f "$STAGED_MODEM" ]; then
      MD_STATUS=no-staged-image
      MD_REASON="$MD_REASON; staged patched md1img missing at $STAGED_MODEM"
    else
      MD_STAGED_SHA=$(sha_of "$STAGED_MODEM")
      MD_STAGED_SZ=$(wc -c <"$STAGED_MODEM" | tr -d '[:space:]')
      MD_PART_SZ=$(blockdev --getsize64 "$MD_PART" 2>/dev/null | tr -d '[:space:]')
      _sha_ok=1
      if [ "${STAGED_MODEM_SHA:-missing}" != "missing" ] && [ "$MD_STAGED_SHA" != "$STAGED_MODEM_SHA" ]; then
        _sha_ok=0
      fi
      if [ "$_sha_ok" = "0" ]; then
        MD_STATUS=staged-sha-mismatch
        MD_REASON="$MD_REASON; staged md1img sha differs from installer-recorded baseline"
      elif [ -z "$MD_PART_SZ" ] || [ "$MD_STAGED_SZ" != "$MD_PART_SZ" ]; then
        MD_STATUS=staged-size-mismatch
        MD_REASON="$MD_REASON; staged $MD_STAGED_SZ B vs partition ${MD_PART_SZ:-unknown} B"
      elif [ "$DRY_RUN" = "1" ]; then
        MD_STATUS=dry-run-would-flash
        log "DRY-RUN: would dd $STAGED_MODEM -> md1img$INACTIVE_SUFFIX"
      elif guard_target "md1img$INACTIVE_SUFFIX" &&
        dd_write_verify "$STAGED_MODEM" "md1img$INACTIVE_SUFFIX"; then
        MD_STATUS=flashed-staged-patched
        MD_WRITE_VERIFIED=true
        set_base MD1 "$MD_STAGED_SHA"
        log "md1img$INACTIVE_SUFFIX restored to preserved patched modem, write-verified"
      else
        MD_STATUS=write-failed
      fi
    fi
  else
    # different/unknown baseband: NEVER flash old-build modem offsets
    # (wrong-build offsets can soft-brick the radio). Leave OTA stock in
    # place, flag for host-side Path B rebuild.
    MD_STATUS=left-stock-baseband-changed
    if [ "$DRY_RUN" != "1" ]; then
      {
        echo "reason=$MD_REASON"
        echo "detected=$(date '+%Y-%m-%d %H:%M:%S')"
        echo "target=md1img$INACTIVE_SUFFIX"
        echo "stock_sha256=$MD_CUR_SHA"
        echo "evidence=$MDUMP"
      } >"$FLAG_MODEM_REBUILD"
      set_base MD1 "$MD_CUR_SHA"
    fi
    log "FLAG: modem-rebuild-needed ($MD_REASON); leaving stock md1img$INACTIVE_SUFFIX in place for Path B"
  fi

  # ---- 4. lk: archive + compare only, never write (anti-rollback) ----------
  LK_SHA=""
  LK_STATUS=not-attempted
  if [ -f "$LKDUMP" ]; then
    LK_SHA=$(sha_of "$LKDUMP")
    if [ "$LK_SHA" = "$(get_base LK)" ]; then
      LK_STATUS=unchanged
    else
      LK_STATUS=overwritten-by-ota
    fi
    [ "$DRY_RUN" != "1" ] && set_base LK "$LK_SHA"
  fi
  if [ "$LK_STATUS" = "overwritten-by-ota" ]; then
    log "WARN: lk$INACTIVE_SUFFIX differs from baseline (OTA shipped a new lk); keeping the OTA's lk (anti-rollback); Path B decides if action is needed"
  fi

  # ---- 5. receipt + housekeeping ------------------------------------------
  write_receipt "$EV/receipt.json"
  cp "$EV/receipt.json" "$STATE_DIR/latest-receipt.json" 2>/dev/null
  prune_evidence
  log "===== TRIGGER complete: init_boot=$IB_STATUS md1img=$MD_STATUS lk=$LK_STATUS; receipt=$EV/receipt.json ====="
  return 0
}

# --------------------------- main poll loop ---------------------------------

CYCLE=0
CONFIRM_N=0
CONFIRM_HASH=""
LAST_PENDING_LOGGED=0

main_cycle() {
  CYCLE=$((CYCLE + 1))

  _slot=$(current_slot_suffix)
  if [ -z "$_slot" ]; then
    [ $((CYCLE % 10)) = 1 ] && log "WARN: ro.boot.slot_suffix currently empty; skipping cycle"
    return 0
  fi
  if [ "$_slot" != "$ACTIVE_SUFFIX" ]; then
    log "ACTIVE SLOT FLIP: $ACTIVE_SUFFIX -> $_slot (OTA reboot happened; keeper running => root SURVIVED)"
    ACTIVE_SUFFIX=$_slot
    INACTIVE_SUFFIX=$(other_suffix "$ACTIVE_SUFFIX")
    refresh_baselines
    save_state
    CONFIRM_N=0
    CONFIRM_HASH=""
    LAST_PENDING_LOGGED=0
    return 0
  fi

  # s1: inactive-slot init_boot became non-blank / changed vs stored hash
  IB_DEV=$(part_dev "init_boot$INACTIVE_SUFFIX")
  CUR_IB=$(sha_of "$IB_DEV")
  BASE_IB=$(get_base IB)
  S1_VAL=0
  if [ -n "$CUR_IB" ] && [ "$CUR_IB" != "missing" ] && [ "$CUR_IB" != "$BASE_IB" ]; then
    S1_VAL=1
  fi

  # s2: inactive-slot dtbo is read-only => OTA applied, waiting for reboot
  S2_VAL=0
  S2_SRC=unavailable
  DTBO_DEV=$(part_dev "dtbo$INACTIVE_SUFFIX")
  if [ -b "$DTBO_DEV" ] && blockdev --getro "$DTBO_DEV" >/dev/null 2>&1; then
    S2_SRC=blockdev-dtbo-ro
    [ "$(blockdev --getro "$DTBO_DEV" 2>/dev/null | tr -d '[:space:]')" = "1" ] && S2_VAL=1
  elif [ "$S2_FALLBACK_BOOTCTL" = "1" ] && [ -n "$BOOTCTL" ]; then
    S2_SRC=bootctl-slot-flip
    _bt=$(bootctl_active_suffix)
    [ -n "$_bt" ] && [ "$_bt" != "$ACTIVE_SUFFIX" ] && S2_VAL=1
  fi

  BT_ACTIVE=$(bootctl_active_suffix)
  # s3 gate: only after update_engine finalised the apply (it switches bootctl to the
  # target slot ONLY after full FilesystemVerifier success). Without this the keeper
  # re-patches init_boot mid-apply and FS-verify then fails on the patched hash.
  BT_GATE=1
  if [ -n "$BT_ACTIVE" ] && [ "$BT_ACTIVE" != "$INACTIVE_SUFFIX" ]; then BT_GATE=0; fi

  if [ "$S1_VAL" = "1" ] && [ "$S2_VAL" = "1" ] && [ "$BT_GATE" = "0" ]; then
    if [ "$LAST_PENDING_LOGGED" != "2" ]; then
      log "HELD: s1=1 s2=1 but bootctl=$BT_ACTIVE still active (apply not finalised yet)"
      LAST_PENDING_LOGGED=2
    fi
  elif [ "$S1_VAL" = "1" ] && [ "$S2_VAL" = "1" ]; then
    log "PENDING-OTA: s1=1 (init_boot$INACTIVE_SUFFIX $BASE_IB -> $CUR_IB) s2=1 ($S2_SRC) bootctl=$BT_ACTIVE confirm=$CONFIRM_N/$CONFIRM_POLLS"
    LAST_PENDING_LOGGED=1
    if [ "$CUR_IB" = "$CONFIRM_HASH" ]; then
      CONFIRM_N=$((CONFIRM_N + 1))
    else
      CONFIRM_HASH=$CUR_IB
      CONFIRM_N=1
    fi
    if [ "$CONFIRM_N" -ge "$CONFIRM_POLLS" ]; then
      handle_trigger "$CUR_IB" "$BASE_IB" "$S2_SRC" "$BT_ACTIVE" ||
        log "handle_trigger reported failure; will retry next poll"
      CONFIRM_N=0
      CONFIRM_HASH=""
      LAST_PENDING_LOGGED=0
    fi
  else
    if [ "$LAST_PENDING_LOGGED" = "1" ]; then
      log "signals cleared (s1=$S1_VAL s2=$S2_VAL)"
      LAST_PENDING_LOGGED=0
    fi
    CONFIRM_N=0
    CONFIRM_HASH=""
  fi

  if [ $((CYCLE % HEARTBEAT_CYCLES)) = 0 ]; then
    log "heartbeat: cycle=$CYCLE active=$ACTIVE_SUFFIX s1=$S1_VAL s2=$S2_VAL($S2_SRC) dry_run=$DRY_RUN"
  fi
}

init

if [ "$ONCE" = "1" ]; then
  main_cycle
  log "keeper exiting (--once)"
  exit 0
fi

log "entering poll loop (interval ${POLL_INTERVAL}s)"
while :; do
  main_cycle || log "cycle error (continuing)"
  sleep "$POLL_INTERVAL"
done
