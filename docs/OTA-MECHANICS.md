# OTA mechanics — verify pins, keeper signals, and the 111-1 → 111-3 drill

## What the Moto app does (and where it fails on a modded slot)

`System update → Check for updates`:
1. CDS lookup → delta `ab_dp_…_delta-Ota_Version_nevada_g_sys_<old>-<new>_release-keys_cid50.zip`
   (payload_metadata.bin at zip offset **4578**, len 6,846,195; payload.bin 104,361,240; METADATA_SIZE 6,845,672; sig 523 B).
2. downloads `payload_metadata.bin` (the zip's first metadata region) → `android.os.UpdateEngine.verifyPayloadMetadata`
   → logtag `update_engine`:
   - `Verified correct signature 1 out of 1 signatures` … `metadata hash signature matches value in Omaha response`
   - `Starting VerifyPayloadApplicable` → **hashes the LIVE slot**:
     - full-partition `old_partition_info`: `boot_a`, `dtbo_a`, `init_boot_a`, `vendor_boot_a`
       (the full sha256 is embedded in the metadata blob — grep it to see what's pinned)
     - per-op source extents: `md1img_a` (blocks 1540:512), `lk_a` (blocks 0:818), dynamic parts mapped (`system_ext_a` etc.)
   - mismatch → `partition_writer.cc … Expected sha256… Calculated… Operation source (offset:size) in blocks: N:M`
3. pass → dialog notes → `Update now` → streaming apply (7135 ops) → `sessionAttemptResult 0`,
   boot slot set to `_b` (verify by `cat /proc/cmdline/…` or the OTA's own log), target written.

## The dance (what we ran)

```text
20:27:58 verify#1  start (signature ok) → 20:28:37 ERROR lk 0:818      (after fixing md1img)
20:28:43 dd stock lk_a (51f32bab…) → recheck
20:31:30 app: "Software download is in progress"
20:38:00 Completed 7135/7135 ops, 104,361,240 bytes (100% of 104 MB)
20:38:01 Completed DownloadAction → filesystem_verifier FEC phase
20:39:43 keeper PENDING-OTA s1=1 (init_boot_b 2daeb1(blank) → 9bc033dd) s2=1 dtbo_b ro, confirm 1/2
20:40:50 TRIGGER#1 → boot_patch ok (patched 7da30466) → dd init_boot_b EPERM (target RO!) → md1img left-stock (baseband scan missed) → flag modem-rebuild-needed
        → blockdev --setrw init_boot_b md1img_b   (keep dtbo_b ro=1!)
20:44:04 TRIGGER#2 → init_boot_b patched-verified 7da30466 … md1img_b := staged patched 0a3f493b (200 MB, write-verified) → "no-modem(blank)→flash staged" branch (baseline already bumped at 20:41 — result correct: 111-3 baseband == 332R == staged)
20:47:30 svc power reboot → 20:49:21 back on _b: keeper "ACTIVE SLOT FLIP _a→_b (keeper running => root SURVIVED)", re-baselined _a
```

Receipts (real fields):
```
trigger {s1_init_boot_changed:true, s1_baseline_hash:"2daeb1f3…"(8MB zeros), s1_observed_hash:"9bc033dd…",
         s2_readonly:true, s2_source:"blockdev-dtbo-ro", bootctl_active_slot:"_b", confirm_polls:2}
actions.init_boot {status:"patched-verified", patched_sha256:"7da30466…", write_verified:true}
actions.md1img   {status:"flashed-staged-patched", staged_sha256:"0a3f493b…", write_verified:true}
actions.lk       {status:"overwritten-by-ota"→ then "unchanged", sha256:"3bd3d28d…"}
```

## Keeper signals (must-know)

- **s1** = `init_boot_<inactive>` sha ≠ `baseline.env BASE_IB_<inactive>`; **s2** = `blockdev --getro dtbo_<inactive>` == 1.
  Trigger = s1&amp;&amp;s2 for `CONFIRM_POLLS=2` consecutive 60 s polls with identical hash.
- After trigger: evidence dump (`/data/local/tmp/ota-evidence/<ts>_<slot>/`: stock init_boot/md1img/lk dumps + ota-context.txt + receipt.json),
  `cd /data/adb/magisk && KEEPVERITY=true KEEPFORCEENCRYPT=true PREINITDEVICE=sdc18 sh boot_patch.sh <stock_ib>`
  → size guard → `dd` → readback sha. Modem: unchanged/blank → staged; else baseband-string scan (first 16 MiB)
  in **both** new dump and staged → same → flash staged; else leave stock + `modem-rebuild-needed` flag. lk: archive only.
- **Target slot is READ-ONLY after apply** → `dd … Operation not permitted` → `blockdev --setrw init_boot_<slot> md1img_<slot>`
  (leave `dtbo` ro!). Keeper retries on next confirm.
- Slot flip → keeper refreshes all baselines for the new inactive slot (and re-sources in-memory after our fix).
- Stale `modem-rebuild-needed`: `rm /data/local/tmp/moto-ota-keeper/modem-rebuild-needed` once you've verified baseband.
- `bootctl` lives at `/data/adb/magisk/bootctl` (not in PATH).

## Next OTA (from 111-3; target = slot A)

Same dance, swap slot names: verify fails on `init_boot_b`/`md1img_b`/`lk_b` → dd the **111-3** stock copies you can
recreate: init_boot_b stock = the 8 MiB `ota-evidence/<ts>_b/init_boot_stock_b.img` dump (9bc033dd…),
md1img_b stock = `md1img_stock_b.img` (…), lk_b stock = `lk_b.img`; then app flow as above; keeper patches A.

## App-only bits (for `scripts/tools/ota_ui.py`)

- `am start -n com.motorola.ccc.ota/.ui.SettingsActivity` → texts: "Check for updates" → "Got it" (notes dialog) →
  "Update now" (after "See what's new") → wait; after apply the status line flips to "Your system is updating…".
- Screen asleep? `input keyevent KEYCODE_WAKEUP; input swipe 540 1800 540 400 120` (our 1080×2400).
- `logcat --uid=<ota app uid> | grep OtaApp` for states: `VerifyPayloadMetadata` → `Result` etc.
- uid: `su -c "stat -c %u /data/data/com.motorola.ccc.ota"` (10389 here).


## Third upgrade — 111-7 → W1WN36.18-111-7-2 (2026-12-22), three new lessons

Delta: `delta-…W1WNS36.18-111-7-W1WN36.18-111-7-2…cid50.zip`, 74.3 MB (5813 ops), patch Aug-2026, target slot `_b`.

1. **Keeper raced FilesystemVerifier → FS-verify fail.** Apply wrote `init_boot_b` (target stock `44E2C0DC…`) early in the op stream;
   `dtbo_b` was already ro; keeper saw s1+s2 and patched `init_boot_b` (Magisk) **while update_engine was still applying** →
   at the end `FilesystemVerifierAction: Hash of init_boot B1383A32… != 44E2C0DC… → kNewRootfsVerificationError` (sessionAttemptResult 1)
   — twice. **Fix (s3 gate in keeper):** trigger only when `bootctl get-active-boot-slot` already equals the *inactive* suffix —
   update_engine flips bootctl **only after** full FS-verify success. Held state logs `HELD: s1=1 s2=1 but bootctl=_a still active`.
   (`SCRIPT_VERSION="1.0.0-s3gate"`.)
2. **Inactive-slot stale contents**: old delta skipped-op regions rely on target == source(old). Our `_b` still held 111-3-era
   partitions from the previous cycle, so even after killing the keeper the FS verify was wrong. Before re-apply, sync the
   partitions the payload writes: `for p in boot connsys_bt dpm dtbo gz init_boot lk logo mcf_ota mcupm md1img pi_img preloader
   scp spmfw sspm tee vbmeta vbmeta_system vcp vendor_boot; do dd if=<p>_a of=<p>_b; done` (source slot = restocked/stock first).
   Then the very next apply goes 5813/5813 → `sessionAttemptResult 0`, bootctl→`_b`.
3. **CDN 416 tail + auto-retry**: first streaming run died at 74,314,169/74,346,320 B (`libcurl_http_fetcher … error (416)`,
   DownloadAction aborted). App retried by itself → DownloadAction kSuccess from the same offset. If you drive it, treat
   `sessionAttemptResult 1` + downloader 416 as retryable (don't assume payload bad).
Post-flip: keeper trigger (bootctl now `_b`, s3 open) → `init_boot_b patched-verified b1383a32` (Magisk of 44E2), modem again
`flashed-staged-patched` 0a3f (old 332R patched; new build ships its own modem P144-ish → flag stays, baseband read 332R runs fine).
Reboot 72 s → `_b`, `W1WN36.18-111-7-2`, `ACTIVE SLOT FLIP _a→_b`, root OK. App UI still says *“Software update is in progress”*
/ “Finishing update…” on Check for a while (post-install finalize) — harmless.
