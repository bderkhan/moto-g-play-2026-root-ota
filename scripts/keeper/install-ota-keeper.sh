#!/usr/bin/env bash
# =============================================================================
# install-ota-keeper.sh — host-side installer for the Path A OTA root keeper
#
# Runs ON THE HOST (mower-host or any PC with adb + the phone connected).
# Pushes moto-ota-root-keeper.sh to the phone's /data/adb/service.d/ (Magisk
# late_start, root), stages the preserved patched modem image at
# /data/local/tmp/md1img-patched.signed.img (hash-verified), records the
# baseline hashes the keeper's detection logic compares against, and
# optionally starts the keeper loop immediately (it also starts by itself at
# every boot).
#
# Usage:
#   ./install-ota-keeper.sh --modem-img <md1img-nevada-patched.signed.img> \
#        [-s <adb-serial>] [--keeper-dry-run] [--dry-run] [--no-start]
#
#   --modem-img PATH    host path to the preserved patched modem image
#                       (this unit: .local/moto-g-play/carrier-unlock/prepared/
#                        md1img-nevada-patched.signed.img on mower-host)
#   -s, --serial S      adb serial if more than one device is connected
#   --keeper-dry-run    install with the keeper's DRY_RUN=1 (no partition
#                       writes; logs what it WOULD do)
#   --dry-run           installer report only: probes the device, prints the
#                       plan, pushes nothing
#   --no-start          do not start the keeper loop now (boot start remains)
#
# Requires: adb in PATH, phone connected (USB is the path of record),
# root via Magisk su, and moto-ota-root-keeper.sh next to this script.
# =============================================================================

set -u

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
KEEPER_SRC="$SCRIPT_DIR/moto-ota-root-keeper.sh"

MODEM_IMG=""
ADB_SERIAL=""
KEEPER_DRY_RUN=0
DRY_RUN=0
START_NOW=1

STATE_DIR=/data/local/tmp/moto-ota-keeper
STAGED_MODEM_DEV=/data/local/tmp/md1img-patched.signed.img
KEEPER_DEV=/data/adb/service.d/moto-ota-root-keeper.sh

usage() {
  sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --modem-img) MODEM_IMG=${2:-}; shift 2 ;;
    -s|--serial) ADB_SERIAL=${2:-}; shift 2 ;;
    --keeper-dry-run) KEEPER_DRY_RUN=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-start) START_NOW=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

die() { echo "FATAL: $*" >&2; exit 1; }
note() { echo "[install] $*"; }

clean() { tr -d '\r'; }

ADB="adb"
[ -n "$ADB_SERIAL" ] && ADB="adb -s $ADB_SERIAL"

# run a command as root on the device (inner quoting: no single quotes in cmd)
sudev() { $ADB shell "su -c '$*'"; }

[ -f "$KEEPER_SRC" ] || die "keeper script not found: $KEEPER_SRC"
[ -n "$MODEM_IMG" ] || { usage; die "--modem-img is required"; }
[ -f "$MODEM_IMG" ] || die "modem image not found: $MODEM_IMG"
command -v adb >/dev/null 2>&1 || die "adb not found in PATH"

# --------------------------- device + root checks ---------------------------

state=$($ADB get-state 2>/dev/null | clean)
[ "$state" = "device" ] || die "device not in adb 'device' state (got: ${state:-none}); connect the phone (USB is the path of record)"

rootout=$(sudev id 2>/dev/null | clean)
echo "$rootout" | grep -q 'uid=0' || die "no root: 'su -c id' did not return uid=0 (is Magisk root granted to the shell?)"

slot=$($ADB shell getprop ro.boot.slot_suffix 2>/dev/null | clean)
case "$slot" in
  _a) inactive=_b ;;
  _b) inactive=_a ;;
  *) die "unexpected ro.boot.slot_suffix: '$slot'" ;;
esac

note "device online, root OK, active slot $slot (inactive: $inactive)"
note "build:  $($ADB shell getprop ro.build.fingerprint | clean)"
note "baseband: $($ADB shell getprop gsm.version.baseband | clean)"

# --------------------------- device capability probes ------------------------

magiskok=$(sudev "ls /data/adb/magisk/boot_patch.sh" 2>/dev/null | clean)
echo "$magiskok" | grep -q boot_patch.sh || die "/data/adb/magisk/boot_patch.sh not found on device (Magisk 31.x runtime required)"

for p in init_boot md1img lk dtbo; do
  ok=$(sudev "[ -b /dev/block/by-name/${p}${inactive} ] && echo ok" 2>/dev/null | clean)
  [ "$ok" = "ok" ] || die "/dev/block/by-name/${p}${inactive} is missing on device"
done

ib_sz=$(sudev "blockdev --getsize64 /dev/block/by-name/init_boot${inactive}" 2>/dev/null | clean)
md_sz=$(sudev "blockdev --getsize64 /dev/block/by-name/md1img${inactive}" 2>/dev/null | clean)
free_kb=$(sudev "df -k /data" 2>/dev/null | clean | tail -n 1 | awk '{print $4}')
ro_test=$(sudev "blockdev --getro /dev/block/by-name/dtbo${inactive}" 2>/dev/null | clean)
bootctl_bin=$(sudev "command -v bootctl" 2>/dev/null | clean)

host_modem_sha=$(sha256sum "$MODEM_IMG" | awk '{print $1}')
host_modem_sz=$(wc -c <"$MODEM_IMG" | tr -d '[:space:]')

note "inactive init_boot partition: ${ib_sz:-?} bytes (expected 8388608)"
note "inactive md1img partition:   ${md_sz:-?} bytes (expected 209715200)"
note "inactive dtbo --getro now:    ${ro_test:-?} (0 expected at idle)"
note "bootctl on device:            ${bootctl_bin:-not found (blockdev signal only)}"
note "/data free:                   ${free_kb:-?} KB"
note "modem image (host):           $host_modem_sz bytes sha256 $host_modem_sha"

case "$ib_sz" in
  8388608) : ;;
  *) note "WARNING: inactive init_boot is not 8 MiB; keeper will still use blockdev --getsize64" ;;
esac
[ "$host_modem_sz" = "$md_sz" ] ||
  die "staged modem image size ($host_modem_sz) != md1img partition size (${md_sz:-unknown}); refusing to install a modem image that cannot be flashed safely"

# --------------------------- dry run: report and stop -----------------------

if [ "$DRY_RUN" = "1" ]; then
  cat <<EOF

[DRY RUN] no changes will be made. Planned actions:
  1. push moto-ota-root-keeper.sh -> $KEEPER_DEV (chmod 755)
  2. push $MODEM_IMG -> $STAGED_MODEM_DEV (sha verified against $host_modem_sha)
  3. record baseline.env in $STATE_DIR (hashes of init_boot/lk/md1img/dtbo on $inactive,
     staged modem sha, build fingerprint, baseband)
  4. write config (DRY_RUN=$KEEPER_DRY_RUN, POLL_INTERVAL=60, CONFIRM_POLLS=2)
  5. start keeper now: $([ "$START_NOW" = "1" ] && echo yes || echo no)
     (it also self-starts at every boot via Magisk service.d)
EOF
  exit 0
fi

# --------------------------- install ----------------------------------------

note "pushing keeper script"
$ADB push "$KEEPER_SRC" /data/local/tmp/moto-ota-root-keeper.sh >/dev/null || die "adb push keeper failed"
sudev "mkdir -p /data/adb/service.d" || die "cannot create /data/adb/service.d"
sudev "cp /data/local/tmp/moto-ota-root-keeper.sh $KEEPER_DEV" || die "cannot copy keeper into service.d"
sudev "chmod 755 $KEEPER_DEV" || die "cannot chmod keeper"
sudev "ls -l $KEEPER_DEV" | clean

note "staging preserved patched modem image"
$ADB push "$MODEM_IMG" "$STAGED_MODEM_DEV" >/dev/null || die "adb push modem image failed"
dev_modem_sha=$(sudev "sha256sum $STAGED_MODEM_DEV" 2>/dev/null | clean | awk '{print $1}')
[ "$dev_modem_sha" = "$host_modem_sha" ] ||
  die "staged modem sha mismatch on device ($dev_modem_sha != $host_modem_sha)"
note "staged modem verified: $dev_modem_sha"

# --------------------------- baseline recorder (device side) ---------------

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT

cat >"$TMPD/record-baseline.sh" <<'EOS'
#!/system/bin/sh
# records baseline.env for the OTA root keeper (run as root on the device)
STATE_DIR=/data/local/tmp/moto-ota-keeper
STAGED=/data/local/tmp/md1img-patched.signed.img
EVID=/data/local/tmp/ota-evidence
mkdir -p "$STATE_DIR" "$EVID"
A=$(getprop ro.boot.slot_suffix | tr -d '[:space:]')
case "$A" in
  _a) I=_b ;;
  _b) I=_a ;;
  *) echo "FATAL: bad slot suffix '$A'"; exit 1 ;;
esac
BN=/dev/block/by-name
sha() { sha256sum <"$1" 2>/dev/null | awk '{print $1}'; }
zeros_sha() { head -c "$1" /dev/zero 2>/dev/null | sha256sum | awk '{print $1}'; }
STATUS=""
emit() { # $1 partition name, $2 short key
  p="$BN/$1$I"
  if [ -b "$p" ]; then
    h=$(sha "$p")
    sz=$(blockdev --getsize64 "$p" 2>/dev/null | tr -d '[:space:]')
    if [ "$h" = "$(zeros_sha "$sz")" ]; then
      STATUS="$STATUS $1$I=blank"
    else
      STATUS="$STATUS $1$I=content"
    fi
  else
    h=noblockdev
    STATUS="$STATUS $1$I=MISSING"
  fi
  echo "BASE_$2$I=$h"
}
{
  echo "ACTIVE_SLOT_SUFFIX=$A"
  echo "INSTALL_TS=$(date +%Y%m%d-%H%M%S)"
  echo "BUILD_FP=\"$(getprop ro.build.fingerprint)\""
  echo "BUILD_INCREMENTAL=\"$(getprop ro.build.version.incremental)\""
  echo "BASEBAND=\"$(getprop gsm.version.baseband)\""
  if [ -f "$STAGED" ]; then
    echo "STAGED_MODEM_SHA=$(sha "$STAGED")"
    echo "STAGED_MODEM_SIZE=$(wc -c <"$STAGED" | tr -d '[:space:]')"
  else
    echo "STAGED_MODEM_SHA=missing"
    echo "STAGED_MODEM_SIZE=0"
  fi
  emit init_boot IB
  emit md1img MD1
  emit lk LK
  emit dtbo DTBO
} >"$STATE_DIR/baseline.env.tmp" && mv "$STATE_DIR/baseline.env.tmp" "$STATE_DIR/baseline.env"
echo "baseline recorded: active=$A inactive=$I"
echo "inactive slot partition state:$STATUS"
echo "NOTE: init_boot$I=content means an OTA may already be pending/applied; verify before relying on detection."
exit 0
EOS

note "recording baselines (hashes of the inactive slot's partitions)"
$ADB push "$TMPD/record-baseline.sh" /data/local/tmp/install-baseline.sh >/dev/null || die "adb push baseline recorder failed"
sudev "sh /data/local/tmp/install-baseline.sh" || die "baseline recording failed"
sudev "rm -f /data/local/tmp/install-baseline.sh /data/local/tmp/moto-ota-root-keeper.sh"
echo "--- baseline.env on device ---"
sudev "cat $STATE_DIR/baseline.env" | clean

# --------------------------- keeper config ----------------------------------

printf 'DRY_RUN=%s\nPOLL_INTERVAL=60\nCONFIRM_POLLS=2\n' "$KEEPER_DRY_RUN" >"$TMPD/config"
$ADB push "$TMPD/config" "$STATE_DIR/config" >/dev/null || die "adb push config failed"
note "keeper config: DRY_RUN=$KEEPER_DRY_RUN POLL_INTERVAL=60 CONFIRM_POLLS=2"

# --------------------------- start / report ---------------------------------

if [ "$START_NOW" = "1" ]; then
  note "starting keeper loop now (self-backgrounds; also starts at every boot)"
  sudev "sh $KEEPER_DEV"
  sleep 3
  echo "--- last keeper.log lines ---"
  sudev "tail -n 15 $STATE_DIR/keeper.log" | clean
else
  note "keeper not started now (--no-start); it will start at the next boot"
fi

cat <<EOF

[install] DONE.
  Keeper:     $KEEPER_DEV (Magisk service.d, late_start, root; self-backgrounds)
  State:      $STATE_DIR/ (baseline.env, state.env, config, keeper.log)
  Evidence:   /data/local/tmp/ota-evidence/ (one dir per OTA event, 2 retained)
  Staged modem: $STAGED_MODEM_DEV (sha $host_modem_sha)

Useful on-device commands (adb shell, root):
  tail -f $STATE_DIR/keeper.log
  cat  $STATE_DIR/latest-receipt.json
  edit $STATE_DIR/config            (e.g. DRY_RUN=1)
  pkill -f moto-ota-root-keeper    (stop the loop until next boot)

Next: follow the test plan in $SCRIPT_DIR/README.md (start with the
--keeper-dry-run signal simulation before trusting a live OTA).
EOF
