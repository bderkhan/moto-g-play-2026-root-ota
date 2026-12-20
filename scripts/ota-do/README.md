# ota-do — bedroom Moto G Play 2026

Run on mower-host as bder, only for the enrolled Straight Talk nevada / XT2615V. The Python tool uses the existing private phone-control guard, wireless-status.json, paired ADB, the Motorola system updater, ota_ui.py, and the installed keeper. It does not install or start a keeper. No third-party Python packages are required.

## Commands

On mower-host:

    cd ~/bedroom-phone/tools/ota-do
    ./ota-do.py status
    python3 -B -m unittest -v
    ./ota-do.py run [--no-reboot] [--max-verify-rounds 4] [--apply-timeout 1800] [--skip-post]

From the assistant PC, e.g. for read-only status:

    ssh host '~/bedroom-phone/tools/ota-do/ota-do.py status'

`run` is a real unattended install if an update is offered. `--no-reboot` is NOT a dry run: it still permits verified source restores, OTA apply and keeper handling. It stops before reboot and skips post steps. `--skip-post` still reboots and verifies; it skips both allowlists, charging recovery, kiosk relaunch after reboot and the watch service. Check rounds include the final successful check. The apply timeout is seconds after Update now or observing streaming. No-update cleanup returns to the bedroom kiosk.

Use a stable connection and power. Do not operate the updater concurrently. Steps go to stderr; stdout ends with one JSON object. Exit 0: status, no update offered, safely staged with no reboot requested, or verified update. Exit 2: aborted/precondition or post failure. Exit 3: timeout. Exit 4: reboot verification failed. Read `new`, `receipt`, `backups`, `backup_attempt` and the step log before acting after an error. A timeout does not cancel the OEM updater or keeper. There is no automatic rollback, forced slot selection or reset. Do not blindly rerun a staged install or reboot after a failure; the source may now be stock or partially written. Preserve backups and inspect both slots, update_engine and the keeper first.

## Flow

    paired device + exact build, boot ID, slot, keeper baseline and bootctl
      -> wake, open Motorola SettingsActivity, Check for updates
          -> explicit up-to-date or idle Check screen with no verify -> kiosk -> 0
          -> failed source verify -> validate receipt, image, active extents
              -> save + verify original -> restore stock source + read back -> Check again
          -> release notes / Got it -> Update now -> streaming progress
      -> DownloadAction AND final success -> fresh matching keeper trigger + receipt
          -> permission denial + write-failed -> two block flags only -> wait for retry
          -> changed/unknown flagged modem, unverified write or stale evidence -> STOP
      -> verify target hashes + next slot -> --no-reboot? stop here
      -> reboot once -> changed wireless + kernel boot ID, new slot/build, root,
         new keeper ACTIVE SLOT FLIP, both bedroom modules, ADB Wi-Fi enabled
      -> unless --skip-post: extend build guards -> charging recover -> kiosk -> watch

## Safety and local contracts

- `status` is read-only. It does not open the UI, tap, recover, clear logs or change settings. It reports the latest receipt as history, not authorization to reboot. Run mode locks `.local/moto-g-play/ota-do.lock` in the bedroom-phone project. The helper validates the enrolled device and allowed subnet. There is no first-device selection or ADB server reset.
- Use `/data/misc/update_engine_log/update_engine.log` for complete update_engine lines, including multiline metrics that can disappear from logcat. New byte cursors per attempt and before reboot exclude old events; rotation/truncation aborts. The UI helper uses its usual temporary XML only during run. A verification-error Got it is not treated as release notes. No dialog counts as no offer only on a recognizable idle Check screen (75 s); an active verify or unreadable UI never counts. Offer deadline 180 s; keeper deadline 600 s; reboot verification 300 s with recovery `--once` if stale.
- Only init_boot, md1img and lk on the running slot are eligible for runner image writes. Requires a fresh failed verification with matching named ECC device, full stock size and receipt digest, plus 4 KiB source extent hashes matching both the OTA expected value and its calculated value for the current partition. Refuses unknown or repeated mismatches, wrong slots, missing provenance, locked state and exhausted rounds. Stock lk is not substituted from a different build. No arbitrary partition or image argument.
- Stock is staged per fault from the latest running-slot receipt under `/data/local/tmp/ota-evidence/<timestamp>_<slot>/` into `/data/local/tmp/ota-do/stock/<part>.img`. On 111-3, `20261219-204358_b` contains `init_boot_stock_b.img`, `md1img_stock_b.img`, `lk_b.img`. A preexisting cache alone is never trusted. Rollback copies are `/data/local/tmp/ota-do/pre-<oldbuild>/<part>.img`; a conflicting backup is not overwritten. The runner verifies backup and stock before the source write and hashes the readback. Interrupting a flash can still make a phone unbootable.
- The existing keeper, not this runner, owns target writes. Only after a fresh matching permission failure can the runner clear the read-only flags on target init_boot and md1img once; never dtbo. It checks the full MT6835N version from the receipt's stock dump against `/data/local/tmp/md1img-patched.signed.img` when the rebuild flag is set or md1img was left stock. Different, absent or ambiguous versions stop before reboot. The previous successful receipt still has the flag set; its versions matched in live read-only checks.
- Post steps edit only the build lists in `~/bedroom-phone/.local/moto-g-play/phone-control.py` and `~/bedroom-phone/app/charge-control.sh`, syntax-checking both and preserving modes. Then `python3 tools/charging-control.py recover`, `com.bder.bedroom/.BedroomActivity`, and `systemctl --user start moto-update-watch.service` (nonfatal `watch_rc`).

## Evidence and limits

17/17 offline tests passed locally and on mower-host; live status OK (111-3, _b, root, keeper PID 1600); one Check found an init_boot_b verification mismatch, kiosk restored, no install, partition write or reboot.

`samples/check-111-3.logcat` is the filtered live Check trace. The OTA UI showed **Package verification failed**, not “up to date.” The stock and active SHA-256 values for blocks `0:1,803:1` matched the expected and calculated fields respectively. This does not identify a new build. The next boot slot stayed B; no Update now tap was sent. On this 720x1604 display the original 1800-pixel swipe left the lock screen visible; the in-bounds wake/swipe was verified. The kiosk was confirmed in the foreground.

`samples/engine-111-3.log` is a filtered extract from the phone's archived `update_engine.20261219-200034` for the prior 111-1 to 111-3 drill. `samples/keeper-111-3.json` contains the paired failed/successful receipts and selected keeper log lines. Offline tests also use `samples/check-111-3.logcat` with slot substitution only for the mixed-slot mock flow. All tests mock host/device operations. A separate regular-file simulation exercised the backup/restore shell, conflicting-backup refusal and idempotent allowlist edits. The new runner has not installed an OTA, changed device block flags, rebooted, or run production post steps. The no-offer path is mock-tested, not a live observation.


## Live rehearsal 2 — a REAL second OTA (2026-12-20 00:04–00:25): 111-3 → 111-7, slot B→A

The app was still offering a delta after the 111-3 reboot — it was the NEXT one (111-3→111-7, 7040 ops).
`ota-do run --no-reboot` did, unattended: Check → (error dialog) → backup+dd stock init_boot_b → Check →
Update now → verify failed on md1img_b → dismissed → backup+dd stock md1img_b → Check → Update now →
7040/7040 ops → keeper trigger 20261220-001620_a → RO EPERM (write-failed) → `--reuse-old-modem` route:
`blockdev --setrw` init_boot_a/md1img_a (dtbo_a left ro) → keeper retrigger 00:21:53: init_boot_a Magisk
`c862eb58…` write-verified, md1img_a staged-patched `0a3f493b…` → reboot 72 s → **111-7 slot _a, root
survived (ACTIVE SLOT FLIP _b→_a)**, post-OTA: allowlists +111-7, charging `recover`, kiosk, watcher
`new_build …111-3 _b -> …111-7 _a`.
- **Real baseband finding:** the 111-7 payload ships modem **P144.02.348R**; staged patch is P128/332R.
  The modem guard fired (`modem baseband: evidence …348R staged …332R`) → STOP with flag set (pre-`--reuse-old-modem`,
  the flag is why that option exists now). Phone runs 111-7 on the old patched 332R modem; rebuild
  vegas-freedom for 348R when a SIM matters (`modem-rebuild-needed` intent). Also: first 111-3 install had
  kept 332R via the no-modem branch, so 111-3 also ran old modem — both builds tolerate it.
- Evidence dirs: `20261220-001620_a`, `20261220-001934_a`; pre-OTA backups `/data/local/tmp/ota-do/pre-W1WNS36.18-111-3/{init_boot,md1img}.img`.
