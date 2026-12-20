# Unlock + persistent Magisk root (nevada)

## 0. What you touch

| piece | value |
| --- | --- |
| hardware | `nevada` MT6835, Android 16, Virtual A/B, dynamic parts, `init_boot` 8 MiB (`/dev/block/by-name/init_boot_a|b`) |
| Magisk | 31.1 (`magisk -c` → `31.1:MAGISK:R`); `PREINITDEVICE=sdc18` on our unit (verify!) |
| boot chain | `lk_a` (Val Protocol unlock patch), `init_boot_a` (Magisk), `boot/dtb/vendor_boot` stock |
| what survives reboot | bootloader unlock state (not in lk), Magisk in init_boot_a, modules under `/data/adb/modules` |

Full AT&T `XT2615-3` writeup (same tree, more prose): [motorola-att-prepaid-unlock-root](https://github.com/bderkhan/motorola-att-prepaid-unlock-root).

## 1. Temporary root + backups (before unlock)

Prior art: DFRoot/KernelSU temp-root → `adb shell su` → **own** dumps of every partition
(`boot, init_boot_a/b, lk_a/b, dtbo_a/b, md1img_a/b, vbmeta*, super…`) + hashes to compare later
(you will dd these "stock" files back during OTA verify!).

## 2. Bootloader unlock — Val Protocol (own LK, own key)

Val Protocol patches your own dumped `lk_a` (serial-string unlock write path) → flash `lk` and let
it flip `securestate=flashing_unlocked`.

- flash **`lk_a` only first**, verify `fastboot getvar securestate` → `flashing_unlocked`, boot Android once.
- then **parity**: `dd if=/dev/block/by-name/lk_a of=/dev/block/by-name/lk_b bs=1M` (16 MiB full copy).
  OTA later writes a fresh stock LK to the other slot — **stock 111-3 LK boots fine unlocked** (proven),
  so you don't need to re-patch LK after OTA; keep the Val-patched image in your backups
  (padded to 16 MiB = sha `8e23877c…` in our case).
- FF: `lk_a` head = patched image 3,351,920 B (`9bfc068e…`); rest zeros.

## 3. Magisk in `init_boot` (dd route — skips `mot_sec`)

Fastboot-flashing a plain Magisk-patched init_boot can bounce with `Preflash validation failed`
(Moto LK `mot_sec` AVB): either add the **~786 KiB incompressible random pad** or, easier,
**dd from a root shell** (what we do):

```bash
# on host (Magisk 31.1 toolchain: boot_patch.sh):
cd /data/adb/magisk   # on device, OR host copy
KEEPVERITY=true KEEPFORCEENCRYPT=true PREINITDEVICE=sdc18 sh boot_patch.sh stock_init_boot_a.img
# → new-boot.img  (8 MiB, sha d729045b… when patch of 111-1 stock 42c886c8…)
adb push new-boot.img /data/local/tmp/init_boot_patched.img
adb shell 'su -c "dd if=/data/local/tmp/init_boot_patched.img of=/dev/block/by-name/init_boot_a bs=1M; sync"'
adb shell 'su -c "sha256sum /dev/block/by-name/init_boot_a"'   # readback
```

Reboot → Magisk app shows installed; grant `su` to **Shell**. Confirm:
`adb shell 'su -c id'` → `uid=0(root) … u:r:magisk:s0`.

> `PREINITDEVICE` is the metadata-encryption device (ours `sdc18`) — check `ls -l /dev/block/by-name/metadata`.

## 4. Modules that make it a "set and forget" box

- `moto_bedroom_access` v3 (`scripts/access/`) — USB/MTP + **wireless-debug watchdog** (see WIRELESS-DEBUG.md)
- `moto_reversible_bloat` (`scripts/bloat/`) — 3 whiteouts only; **never whiteout `3c_devicemanagement`** or OTA stalls
- `moto_wifi_ota_guard` — only for the *updates-off* playbook; when you go OTA-ON, delete the module dir + reboot
  (backup: `cp -r /data/adb/modules/<m> /data/local/tmp/`).

## 5. Carrier/modem patch (optional; the vegas-freedom relocation)

Stock md1img → patch `md1rom` + CERT2 for the SIM-lock enforcement → flash active `md1img_<slot>`.
Keep an exact **full-partition** staged copy (200 MiB; `.full.img` = patched 76,562,592 B + zeros) —
the keeper re-flashes that onto the *new* slot during OTA. Same-baseband rule only:
`grep -a MT6835N <md1img dump>` must show the same `MT6835N_NR17…332R …` strings you staged.
