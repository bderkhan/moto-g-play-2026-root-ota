# moto-ota-root-keeper — Path A on-device OTA root-keeper (bedroom Moto G Play)

Implements **Path A** of `../OTA-SURVIVAL-RESEARCH.md` §7 for the Straight Talk
bedroom Moto G Play (nevada/XT2615V, MT6835, Virtual A/B, GKI init_boot,
bootloader unlocked, Magisk 31.1 in init_boot): an on-device watcher that
catches the window between "OTA finished applying to the inactive slot" and
"the phone reboots itself into it", and re-applies our modifications to the
incoming slot in that window — so Magisk root (and, when the baseband is
unchanged, the vegas-freedom carrier modem patch) survive **unattended
automatic OTAs** with a zero rootless window.

The complementary host-side build-change watcher (Path B detection) lives in
`README.md` / `moto-update-watch.py` in this same directory.

## Files

| File | Runs on | Purpose |
|---|---|---|
| `moto-ota-root-keeper.sh` | phone (root) | The keeper. Installed at `/data/adb/service.d/` (Magisk late_start, root). Self-backgrounds, polls every 60 s forever. |
| `install-ota-keeper.sh` | host (adb) | Pushes the keeper, stages the preserved patched modem image, records baselines, starts the loop. |
| `keeper-smoke-test.sh` | host (sudo) | Regression harness: simulates the Android env (fake `/data`, `/system/bin/log`, `getprop` stub, loop devices as slot-B partitions in a private mount namespace) and drives the keeper through 6 scenarios. |
| `README-OTA-ROOT-KEEPER.md` | — | This document. |

## Executed verification (2026-12-07, host)

- `sh -n` + `bash -n` clean on both scripts; installer arg handling verified
  (`--help` rc=0, missing image rc=1, unknown arg rc=2 + usage).
- `sudo bash keeper-smoke-test.sh` — **all 6 tests PASS**:
  1. fresh run records baselines, no trigger on a blank inactive slot;
  2. **dry-run trigger** (dtbo RO + changed init_boot): real Magisk-patch
     attempt, "would dd" lines, receipt `dry_run: true`, valid JSON,
     **zero partition writes**;
  3. **real trigger**: init_boot_b patched + write-verified, staged modem
     flashed + write-verified (partition sha == staged sha), OTA zip archived,
     no guard failures;
  4. idempotent re-run: no duplicate trigger (baseline update works);
  5. **baseband change**: stock md1img kept byte-identical,
     `modem-rebuild-needed` flag written, ACTIVE slot untouched across all tests;
  6. **slot flip** (simulated post-OTA reboot on slot b): re-baseline +
     "root SURVIVED" handling.
  Harness note: on this kernel `blockdev --setro` on a loop device persists
  across `losetup` detach/attach, so the harness resets every attach with
  `--setrw`.

## How it works

### Exact detection signals (2-of-2, plus corroboration)

Let `ACTIVE = ro.boot.slot_suffix` (e.g. `_a`) and `INACTIVE` = the other
slot. Every 60 s the keeper computes:

- **s1 — inactive init_boot changed vs stored baseline.**
  `sha256(/dev/block/by-name/init_boot_<INACTIVE>)` differs from
  `BASE_IB_<INACTIVE>` recorded in `baseline.env`. Because slot B ships
  all-zero on this unit, the first OTA that fills it counts as "changed"
  (the baseline *is* the all-zeros hash until then).
- **s2 — inactive dtbo is read-only.**
  `blockdev --getro /dev/block/by-name/dtbo_<INACTIVE>` prints `1`.
  This is the community "OTA applied, waiting for reboot" fix-signal.
  Fallback (only if `blockdev` is unusable on the device):
  `bootctl get-active-boot-slot` (0/1 → `_a`/`_b`) disagrees with
  `ro.boot.slot_suffix`. Which of the two actually flips pre-reboot on this
  Moto build is open question §8.2 of the research; the keeper logs both.
- **Trigger** = `s1 AND s2`, stable across `CONFIRM_POLLS` (default **2**)
  consecutive polls with an identical init_boot hash. The double poll
  removes any race of hashing a partition while `update_engine` is still
  writing (a transient hash mid-apply could otherwise fake s1).
- `bootctl get-active-boot-slot` is additionally recorded in the log and the
  receipt as corroborating evidence either way.

On boot, and whenever `ro.boot.slot_suffix` changes (i.e. the OTA reboot
happened and the phone came up on the new slot), the keeper re-records
baselines from actual partition contents — this is what makes it survive an
arbitrary number of successive OTAs without host intervention. The fact the
keeper is running at all after a flip is itself proof Magisk survived.

### What it does when triggered (before the auto-reboot)

1. **Evidence** → `/data/local/tmp/ota-evidence/<ts>_<slot>/`:
   `dd` of the inactive slot's `init_boot`, `md1img` (200 MiB) and `lk`
   (skipped with a warning if `/data` has < 256 MiB free), a copy of every
   zip in `/data/ota_package/` (skipped per-zip if space is tight), and
   `ota-context.txt` (build fingerprint/incremental, baseband, signal
   sources). Retention: newest 2 event dirs, older ones pruned.
2. **Re-patch init_boot with the device's own Magisk** — the scriptural
   equivalent of the Magisk app's "Install to Inactive Slot (After OTA)":
   ```
   cd /data/adb/magisk
   KEEPVERITY=true KEEPFORCEENCRYPT=true PREINITDEVICE=sdc18 \
     sh boot_patch.sh <evidence-dumped stock init_boot>
   ```
   Size guard on `new-boot.img` (must be > 0, ≤ 8 MiB **and** ≤ the actual
   `blockdev --getsize64` of the target partition), then `dd` to
   `init_boot_<INACTIVE>`, read back and sha256-verified. Writing with `dd`
   from inside Android bypasses Motorola LK's `mot_sec` fastboot preflight,
   so no random pad is added (the pad stays a host/fastboot-only concern).
3. **Modem (carrier patch)** — decision tree:
   - Inactive `md1img` hash **unchanged vs baseline** (still the retail
     all-zero image) → the OTA shipped no modem; the new slot would boot with
     **no radio**, so our preserved patched image is flashed (baseband is
     unchanged by definition).
   - OTA wrote a modem → compare baseband: the current
     `gsm.version.baseband` string must be found as printable text in the
     first 16 MiB of **both** the OTA-written `md1img` dump and the staged
     patched image → same baseband → flash the staged image (after guards).
   - Strings don't match / can't be read → **different baseband**: leave the
     OTA's stock modem in place (wrong-build patch offsets can soft-brick the
     radio) and write the flag file `…/moto-ota-keeper/modem-rebuild-needed`
     for the host-side Path B rebuild (pinned vegas-freedom re-derivation).
   - Flash guards: staged image exists, its sha256 equals the
     installer-recorded baseline, its size equals the exact `md1img`
     partition size (200 MiB), target is the inactive slot.
4. **lk** — archived and hash-compared only, never written (anti-rollback
   favors the OTA's lk on the incoming slot). If it differs from baseline
   the receipt says `lk: overwritten-by-ota` and Path B decides. (The
   pre-emptive lk_b flash, step P1 of the research, is a separate
   fastboot action performed once before enabling auto-updates.)
5. **Receipt** — `receipt.json` in the evidence dir, copied to
   `…/moto-ota-keeper/latest-receipt.json` (schema
   `moto-ota-keeper-receipt/1`: device ids, trigger signals + hashes,
   per-partition action status, write-verified booleans, flag states).

### Safety guards (all enforced in code)

- **Never writes the ACTIVE slot's `md1img` or `init_boot`**: every write
  goes through `guard_target()`, which asserts the partition name carries
  the *inactive* suffix, is a live block device, and that
  `ro.boot.slot_suffix` has not changed since startup (re-read immediately
  before each `dd`).
- **Never acts while the OTA is mid-apply**: 2-of-2 signals plus
  `CONFIRM_POLLS` identical consecutive polls; a pre-write check re-hashes
  the inactive `init_boot` and requires it to still match the evidence dump
  (`target-changed-mid-run` otherwise).
- **All partition writes are read back and sha256-verified**
  (`dd_write_verify()`), and update the stored baseline only on success —
  a failed cycle simply retries on the next poll (idempotent: `dd` is
  re-runnable, `boot_patch.sh` regenerates `new-boot.img`).
- **Modem flashed only when** staged image sha + exact partition size +
  baseband match all hold; otherwise stock is left and a flag file written.
- **Never touches**: `lk` (write), `preloader`, `boot`, `vendor_boot`,
  `vbmeta*`, dynamic partitions, `/system`, `/vendor`, the active slot.
- **Single instance** (`flock`), **bounded log** (rotates past 128 KiB,
  keeps 64 KiB), **bounded evidence** (2 events ≈ 460 MiB + OTA zips),
  heartbeat log line every ~1 h.
- **DRY_RUN** (config `DRY_RUN=1`): performs detection, evidence archive,
  Magisk patch and all guard checks, logs "would dd …", writes a receipt
  marked `dry_run: true`, but writes **no partitions and no flag file** and
  does not update baselines (so a later real run can act on the same OTA).
  A dry-run-seen marker prevents re-handling the same image hash every poll.

### Design decisions (why)

- **Poll loop in service.d rather than a broadcast receiver**: the OTA apply
  → reboot window on a plugged-in bedroom controller is minutes-to-hours
  (auto-reboot waits for idle), so 60 s polling catches it comfortably with
  zero dependencies beyond Magisk + toybox, and survives Android component
  debloat (34 packages disabled on this unit).
- **Self-backgrounding** (`nohup "$0" --foreground &`): Magisk's service.d
  runner is not blocked by our infinite loop, so other service.d scripts
  (charging daemon restorer etc.) start normally.
- **Baseline file is the idempotency mechanism**: after a verified write the
  baseline hash is updated to the new on-disk content, so the same trigger
  can't fire twice; after a slot flip baselines are re-recorded from reality,
  so successive OTAs chain indefinitely.
- **Patch from the dumped partition, not payload parsing**: no payload.bin
  parsing, no delta-image dependencies; the OTA already wrote the exact
  stock image to the inactive partition — we read it back and patch it in
  place, exactly what the Magisk app does for "Install to Inactive Slot".
- **bootctl is corroboration, not a trigger** (research §8.2 unresolved
  whether it flips pre- or post-reboot on this build); `blockdev --getro`
  is the primary s2, with bootctl as fallback only when blockdev is absent.
- **2 consecutive polls**: an 8 MiB hash read *during* an update_engine
  write could differ from both baseline and final content; requiring two
  identical positive hashes 60 s apart plus the dtbo-RO completion signal
  makes a mid-apply patch practically impossible.

## Device-side state (all under `/data/local/tmp/moto-ota-keeper/`)

| File | Meaning |
|---|---|
| `baseline.env` | Slot + per-slot partition hashes, staged-modem sha/size, build/baseband ids. The keeper's ground truth. |
| `state.env` | `LAST_ACTIVE_SLOT` (flip detection across boots). |
| `config` | `DRY_RUN`, `POLL_INTERVAL`, `CONFIRM_POLLS` overrides (installer writes it). |
| `keeper.log` | Bounded log. |
| `latest-receipt.json` | Copy of the newest trigger receipt. |
| `modem-rebuild-needed` | Flag file: OTA changed the baseband; Path B must rebuild the carrier patch. |
| `dryrun-seen_<slot>` | Dry-run dedupe marker. |

## Known limitations

- **Old-slot normalization (research §7 A.5) is NOT automated**: the
  previous slot keeps our patched `init_boot`/`md1img` after the flip. The
  next OTA targeting that slot may therefore be served a *full* payload
  instead of a delta (larger download, still succeeds). Detection is
  unaffected (baselines are re-recorded from actual contents). Can be added
  later once the first real OTA confirms update_engine's behavior.
- **Missed window**: if the phone reboots before the keeper acts, the new
  slot boots cleanly but unrooted (stock slot boot; Magisk app + `/data/adb`
  survive) — the keeper then cannot run (no root) and **Path B** (host-side,
  `bedroom-phone-recovery` + fastboot re-patch, see `README.md` in this
  directory) takes over. This is by design.
- **Baseband detection is a heuristic**: printable-string search for the
  current `gsm.version.baseband` in the first 16 MiB of the images. On
  failure it degrades safely (leave stock + flag), never guesses.
- **lk is never auto-rewritten** (anti-rollback; OTA-shipped lk preferred).
- If the reboot lands *during* the 8 MiB `dd` to `init_boot` (sub-second),
  that partition could be torn — not expected in the idle-wait window, but
  listed for completeness; recovery is the same as a missed window (Path B
  or re-flash).
- Requires `/data/adb/magisk` intact (it is — OTAs don't touch `/data`),
  `/data/local/tmp` persistent (true across boots; lost only on factory
  reset, which loses root anyway → reinstall).
- Assumes classic A/B slot suffixes; untested on non-A/B devices.
- Evidence dir needs ~256 MiB free per event (+ OTA zip size if copied);
  md1img dump and zip copies are skipped with warnings when space is low.
- The keeper does not disable/enable OTA itself; auto-updates are a
  separate owner decision (`settings put global ota_disable_automatic_update 0`).

## Install

On the host, phone connected via USB (path of record), root granted to shell:

```
./install-ota-keeper.sh \
  --modem-img /path/to/md1img-nevada-patched.signed.img
```

(mower-host path: `~/bedroom-phone/.local/moto-g-play/carrier-unlock/prepared/md1img-nevada-patched.signed.img`)

Options: `--dry-run` (report only, no pushes), `--keeper-dry-run`
(install with DRY_RUN=1), `--no-start`, `-s <serial>`. The installer dies
if the modem image size ≠ the on-device `md1img` partition size, or its
on-device sha mismatches after push.

## Test plan (in order)

1. **Syntax**: `sh -n moto-ota-root-keeper.sh && sh -n install-ota-keeper.sh`
   (done at delivery).
2. **Host installer dry-run**: `./install-ota-keeper.sh --modem-img <img> --dry-run`
   — verifies adb/root/probes, partition sizes, modem-image size match,
   prints the plan; touches nothing.
3. **Install with keeper dry-run**: `./install-ota-keeper.sh --modem-img <img> --keeper-dry-run`
   — real install, keeper in DRY_RUN=1. Check `keeper.log` shows the startup
   line and baselines; `cat baseline.env`.
4. **Signal simulation (safe — slot B is blank/unused today)**, in an
   `adb shell` root session:
   ```
   su
   blockdev --setro /dev/block/by-name/dtbo_b        # fake s2
   dd if=/dev/urandom of=/dev/block/by-name/init_boot_b bs=1M count=1   # fake s1
   ```
   Within 2–3 polls the keeper should log `TRIGGER …`, run the real Magisk
   patch on the fake "stock" image — note: `boot_patch.sh` will fail on
   random bytes, which is itself a useful failure-path test (expect
   `init_boot=boot-patch-failed`, receipt written, no partition writes);
   to also exercise the happy path, instead dd a **pulled real stock
   init_boot image** into `init_boot_b` before setting the dtbo flag.
   Then clean up:
   ```
   blockdev --setrw /dev/block/by-name/dtbo_b
   dd if=/dev/zero of=/dev/block/by-name/init_boot_b bs=1M count=8
   rm /data/local/tmp/moto-ota-keeper/dryrun-seen_*
   ```
   and re-run the installer (or let the next boot re-baseline) to restore
   the true baseline hashes.
5. **Live OTA drill** (research §9.3, supervised): Settings → System
   update with the keeper LIVE (DRY_RUN=0). Expect: `PENDING-OTA` lines →
   `TRIGGER` → `init_boot=patched-verified`, `md1img=…`, receipt; after the
   auto-reboot: `ACTIVE SLOT FLIP … root SURVIVED`, `su -c id` works,
   charging daemon runs, radio registers, snapshot merge completes.
6. **Post-first-OTA**: capture the §8 checklist (payload partition list via
   `payload-dumper-go -l` on the archived zip, bootctl flip timing, zip
   retention window) and file it with the bedroom-phone records.

Only after 4–5 pass: set
`settings put global ota_disable_automatic_update 0` and declare
auto-updates live (owner's call).
