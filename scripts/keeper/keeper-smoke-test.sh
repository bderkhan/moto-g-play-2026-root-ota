#!/bin/bash
# Functional smoke test for moto-ota-root-keeper.sh on the host.
# Simulates the Android environment: bind-mounted fake /data and /system,
# stub getprop + /system/bin/log, loop devices as slot-B partitions.
# Runs inside a private mount namespace (unshare -m) so the host is untouched
# except transient loop devices (removed at the end). Must run as root.
# NOTE: blockdev --setro on a loop device persists across losetup detach/attach
# on this kernel, so every attach is explicitly reset with --setrw.
set -u

SCRATCH=$HOME/.cache/moto-smokev/cache/scratch/keeper-test
SCRIPTS=$HOME/projects/hacker/findings/moto-st-phone-20261207/scripts
KEEPER=$SCRIPTS/moto-ota-root-keeper.sh
BB="MT6835N_NR17.RC.MP.V18.6.6.P128.02.332R"

[ "$(id -u)" = "0" ] || { echo "must run as root (sudo bash $0)"; exit 1; }

rm -rf "$SCRATCH"
mkdir -p "$SCRATCH"/{bin,root/devblock,imgs}
T=$SCRATCH

fail() { echo "FAIL: $*"; exit 1; }

# ---- stubs ------------------------------------------------------------------
cat >"$T/bin/getprop" <<EOF
#!/bin/sh
case "\$1" in
  ro.boot.slot_suffix) echo "\${GETPROP_SLOT:-_a}" ;;
  ro.build.fingerprint) echo "motorola/nevada_regress/nevada:16/U1TNS36.18-111-9/9:user/release-keys" ;;
  ro.build.version.incremental) echo "U1TNS36.18-111-9" ;;
  gsm.version.baseband) echo "\${GETPROP_BB:-$BB}" ;;
esac
exit 0
EOF
chmod +x "$T/bin/getprop"

mkdir -p "$T/root/system/bin" "$T/root/data/local/tmp" "$T/root/data/adb/magisk" "$T/root/data/ota_package"
cat >"$T/root/system/bin/log" <<'EOF'
#!/bin/sh
exit 0
EOF
chmod +x "$T/root/system/bin/log"

# Magisk boot_patch.sh stub: "patch" = copy input to new-boot.img
cat >"$T/root/data/adb/magisk/boot_patch.sh" <<'EOF'
#!/bin/sh
# stub: pretend to patch; keep the image size
cp "$1" ./new-boot.img
EOF

# slot images (partition-backed files)
truncate -s 8388608 "$T/imgs/init_boot_b"     # 8 MiB like the real partition
truncate -s 4194304 "$T/imgs/dtbo_b"
truncate -s 8388608 "$T/imgs/md1img_b"          # 8 MiB stand-in for 200 MiB
truncate -s 4194304 "$T/imgs/lk_b"
truncate -s 8388608 "$T/imgs/init_boot_a"
truncate -s 4194304 "$T/imgs/lk_a"

# preserved patched modem image: same size as md1img partition, carries BB string
truncate -s 8388608 "$T/root/data/local/tmp/md1img-patched.signed.img"
printf 'PATCHED-MODEM-HEAD %s TAIL' "$BB" | dd of="$T/root/data/local/tmp/md1img-patched.signed.img" bs=1 seek=4096 conv=notrunc 2>/dev/null

echo "dummy ota zip" > "$T/root/data/ota_package/ota-test.zip"

# ---- loop devices ------------------------------------------------------------
LOOPS=""
cleanup() { for l in $LOOPS; do losetup -d "$l" 2>/dev/null; done; }
trap cleanup EXIT
for p in init_boot_b dtbo_b md1img_b lk_b init_boot_a lk_a; do
  lo=$(losetup -f --show "$T/imgs/$p") || fail "losetup $p"
  blockdev --setrw "$lo"   # kernel persists RO flag across detach/attach
  ln -sf "$lo" "$T/root/devblock/$p"
  LOOPS="$LOOPS $lo"
done

mkdir -p /data /system /dev/block/by-name 2>/dev/null

run_keeper() { # runs one --once cycle in the private mount namespace
  unshare -m --propagation private env \
    PATH="$T/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
    "GETPROP_SLOT=${GETPROP_SLOT:-_a}" "GETPROP_BB=${GETPROP_BB:-$BB}" \
    sh -c "
      mount --bind '$T/root/data' /data
      mount --bind '$T/root/system' /system
      mount --bind '$T/root/devblock' /dev/block/by-name
      sh '$KEEPER' --once
    "
}

keeper_log() { cat "$T/root/data/local/tmp/moto-ota-keeper/keeper.log"; }
receipt() { cat "$T/root/data/local/tmp/moto-ota-keeper/latest-receipt.json"; }
part_sha() { head -c 8388608 "$T/imgs/$1" | sha256sum | awk '{print $1}'; }
dtbo_ro() { blockdev --getro "$(readlink -f "$T/root/devblock/dtbo_b")"; }

[ "$(dtbo_ro)" = "0" ] || fail "precondition: dtbo_b loop must start read-write"

# ================= test 1: fresh install, no OTA pending =======================
echo "=== TEST 1: first run records baselines, no trigger ==="
run_keeper || fail "run1 rc"
keeper_log | tail -4
keeper_log | grep -q "recording initial baselines" || fail "test1: no baseline recording"
keeper_log | grep -q "TRIGGER (" && fail "test1: unexpected trigger"
IB_A_BEFORE=$(part_sha init_boot_a)
echo "TEST 1 PASS"

# ================= test 2: dry-run trigger ====================================
echo "DRY_RUN=1" > "$T/root/data/local/tmp/moto-ota-keeper/config"
blockdev --setro "$(readlink -f "$T/root/devblock/dtbo_b")"   # fake s2
dd if=/dev/urandom of="$(readlink -f "$T/root/devblock/init_boot_b")" bs=1M count=1 2>/dev/null
IB_RANDOM=$(part_sha init_boot_b)

echo "=== TEST 2: dry-run trigger (no partition writes) ==="
run_keeper || fail "run2 rc"
keeper_log | tail -6
keeper_log | grep -q "TRIGGER (" || fail "test2: no trigger"
keeper_log | grep -q "DRY-RUN: would dd.*init_boot_b" || fail "test2: no dry-run init_boot line"
keeper_log | grep -q "DRY-RUN: would dd.*md1img_b" || fail "test2: no dry-run md1img line"
[ "$(part_sha init_boot_b)" = "$IB_RANDOM" ] || fail "test2: DRY_RUN wrote init_boot_b!"
receipt | python3 -m json.tool >/dev/null || fail "test2: receipt is not valid JSON"
receipt | grep -q '"dry_run": true' || fail "test2: receipt not marked dry_run"
echo "TEST 2 PASS (receipt valid JSON, no writes)"

# ================= test 3: real trigger =======================================
echo "DRY_RUN=0" > "$T/root/data/local/tmp/moto-ota-keeper/config"
rm -f "$T/root/data/local/tmp/moto-ota-keeper/dryrun-seen"*
echo "=== TEST 3: real trigger: patch init_boot_b + flash staged modem ==="
run_keeper || fail "run3 rc"
keeper_log | tail -8
keeper_log | grep -q "init_boot_b re-patched with Magisk and write-verified" || fail "test3: init_boot not patched+verified"
keeper_log | grep -q "md1img_b restored to preserved patched modem, write-verified" || fail "test3: modem not flashed"
receipt | grep -q '"status": "patched-verified"' || fail "test3: receipt init_boot status"
receipt | grep -q '"status": "flashed-staged-patched"' || fail "test3: receipt md1img status"
[ "$(part_sha init_boot_b)" = "$IB_RANDOM" ] || fail "test3: init_boot_b content unexpected (stub patch = copy)"
MD1_NOW=$(part_sha md1img_b)
STAGED_SHA=$(sha256sum "$T/root/data/local/tmp/md1img-patched.signed.img" | awk '{print $1}')
[ "$MD1_NOW" = "$STAGED_SHA" ] || fail "test3: md1img_b != staged image"
keeper_log | grep -q "GUARD-FAIL" && fail "test3: guard failure logged"
ls "$T/root/data/local/tmp/ota-evidence/"*/ota-test.zip >/dev/null 2>&1 || fail "test3: OTA zip not archived"
echo "TEST 3 PASS"

# ================= test 4: idempotent re-run ==================================
echo "=== TEST 4: re-run after handled trigger is a no-op ==="
run_keeper || fail "run4 rc"
N=$(keeper_log | grep -c "TRIGGER (")
[ "$N" = "2" ] || { echo "trigger count=$N (expected 2: dry-run + real; re-run must add none)"; fail "test4: extra triggers on re-run"; }
keeper_log | tail -2
echo "TEST 4 PASS (no duplicate trigger)"

# ================= test 5: baseband change -> leave stock + flag ==============
echo "=== TEST 5: OTA ships a NEW baseband -> stock kept, flag written ==="
dd if=/dev/urandom of="$(readlink -f "$T/root/devblock/init_boot_b")" bs=1M count=2 2>/dev/null
dd if=/dev/zero of="$(readlink -f "$T/root/devblock/md1img_b")" bs=1M count=8 2>/dev/null
NEWBB="MT6835N_NR17.RC.MP.V19.9.9.P999.99.999R"
printf 'NEWMODEM %s' "$NEWBB" | dd of="$(readlink -f "$T/root/devblock/md1img_b")" bs=1 seek=4096 conv=notrunc 2>/dev/null
MD1_NEWOTA=$(part_sha md1img_b)
GETPROP_BB="$NEWBB" run_keeper || fail "run5 rc"
keeper_log | tail -6
keeper_log | grep -q "FLAG: modem-rebuild-needed" || fail "test5: no modem-rebuild flag"
receipt | grep -q '"status": "left-stock-baseband-changed"' || fail "test5: receipt md1img status"
[ "$(part_sha md1img_b)" = "$MD1_NEWOTA" ] || fail "test5: md1img_b was modified despite baseband change!"
[ "$(part_sha init_boot_a)" = "$IB_A_BEFORE" ] || fail "test5: ACTIVE slot init_boot_a was modified!"
echo "TEST 5 PASS (active slot untouched across ALL tests)"

# ================= test 6: slot flip after OTA reboot ==========================
echo "=== TEST 6: slot flip (OTA reboot) re-baselines + notes root survived ==="
blockdev --setrw "$(readlink -f "$T/root/devblock/dtbo_b")"
GETPROP_SLOT=_b run_keeper || fail "run6 rc"
keeper_log | tail -4
keeper_log | grep -q "ACTIVE SLOT FLIP: _a -> _b" || fail "test6: no slot-flip handling"
keeper_log | grep -q "root SURVIVED" || fail "test6: no root-survived note"
echo "TEST 6 PASS"

echo
echo "ALL KEEPER SMOKE TESTS PASSED"
echo "final receipt:"; receipt | python3 -m json.tool
