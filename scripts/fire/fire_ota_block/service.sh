#!/system/bin/sh
MODDIR=${0%/*}
i=0; while [ $i -lt 120 ] && [ "$(getprop sys.boot_completed)" != 1 ]; do i=$((i+1)); sleep 1; done
settings put global ota_disable_automatic_update 1
for p in com.amazon.device.software.ota com.amazon.device.software.ota.override com.amazon.kindle.otter.oobe.forced.ota; do
  if pm path "$p" >/dev/null 2>&1; then pm disable-user --user 0 "$p" >/dev/null 2>&1; fi
done
exit 0
