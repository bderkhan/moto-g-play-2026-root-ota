#!/usr/bin/env python3
"""Mock adb for moto-update-watch tests. Behavior is driven by a JSON
scenario file at $MOCK_ADB_SCENARIO (path). Supports:
  adb connect ENDPOINT
  adb devices
  adb -s SERIAL shell "getprop ...; ...; cat /proc/sys/kernel/random/boot_id"
  adb -s SERIAL shell "su -c id"
  adb -s SERIAL shell "su -c 'cat /data/misc/update_engine/prefs/update-completed-on-boot-id'"
Scenario schema:
{
  "devices": ["10.0.0.9:41235"],          # lines for `adb devices`
  "connect_result": "connected to ...",    # optional
  "props": {                                # getprop by name
     "ro.serialno": "SERIAL", "ro.product.device": "nevada",
     "ro.boot.hardware.sku": "XT2615V",
     "ro.build.fingerprint": "...", "ro.build.version.incremental": "...",
     "ro.build.id": "...", "ro.build.version.security_patch": "...",
     "ro.boot.slot_suffix": "_a", "sys.boot_completed": "1"
  },
  "boot_id": "<uuid>",
  "su_id": "uid=0(root) gid=0(root) groups=0(root)" ,   # null/absent => su fails (exit 1)
  "marker": "<uuid or null>"
}
"""
import json
import os
import sys

def main():
    with open(os.environ["MOCK_ADB_SCENARIO"]) as f:
        sc = json.load(f)
    args = sys.argv[1:]
    if args[:1] == ["connect"]:
        print(sc.get("connect_result", "connected"))
        return 0
    if args[:1] == ["devices"]:
        print("List of devices attached")
        for d in sc.get("devices", []):
            print(f"{d}\tdevice")
        return 0
    if len(args) >= 4 and args[0] == "-s" and args[2] == "shell":
        serial, cmd = args[1], args[3]
        if serial not in sc.get("devices", []):
            print("error: device not found", file=sys.stderr)
            return 1
        props = sc.get("props", {})
        if cmd.startswith("getprop ro.serialno"):
            for name in [
                "ro.serialno", "ro.product.device", "ro.boot.hardware.sku",
                "ro.build.fingerprint", "ro.build.version.incremental",
                "ro.build.id", "ro.build.version.security_patch",
                "ro.boot.slot_suffix", "sys.boot_completed",
            ]:
                print(props.get(name, ""))
            print(sc.get("boot_id", ""))
            return 0
        if cmd == "su -c id":
            if sc.get("su_id"):
                print(sc["su_id"])
                return 0
            print("su: denied", file=sys.stderr)
            return 1
        if "update-completed-on-boot-id" in cmd:
            if sc.get("marker"):
                print(sc["marker"])
                return 0
            print("cat: no such file", file=sys.stderr)
            return 1
        print(f"mock: unhandled shell cmd {cmd!r}", file=sys.stderr)
        return 1
    print(f"mock: unhandled args {args!r}", file=sys.stderr)
    return 1

if __name__ == "__main__":
    sys.exit(main())
