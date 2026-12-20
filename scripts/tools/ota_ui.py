#!/usr/bin/env python3
"""Tiny uiautomator driver for the moto OTA UI: texts | tap <substr> | find <substr>."""
import re, subprocess, sys, time, json

CFG = "/home/you/bedroom-phone/.local/moto-g-play/wireless-status.json"

def adb(*args, timeout=30):
    ep = json.load(open(CFG))["endpoint"]
    return subprocess.run(["adb", "-s", ep, *args], capture_output=True, text=True, timeout=timeout).stdout

def dump():
    adb("shell", "uiautomator dump /data/local/tmp/ui.xml >/dev/null 2>&1")
    return adb("shell", "cat /data/local/tmp/ui.xml", timeout=30)

def nodes(xml):
    out = []
    for m in re.finditer(r'<node [^>]*>', xml):
        tag = m.group(0)
        t = re.search(r'text="([^"]*)"', tag)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', tag)
        if b:
            out.append((t.group(1) if t else "", tuple(map(int, b.groups()))))
    return out

cmd = sys.argv[1] if len(sys.argv) > 1 else "texts"
if cmd == "texts":
    for t, b in nodes(dump()):
        if t:
            print(repr(t))
elif cmd in ("tap", "find"):
    sub = sys.argv[2]
    for t, (x1, y1, x2, y2) in nodes(dump()):
        if sub.lower() in t.lower():
            print("match:", repr(t), (x1, y1, x2, y2))
            if cmd == "tap":
                adb("shell", f"input tap {(x1+x2)//2} {(y1+y2)//2}")
                print("tapped")
            break
    else:
        print("NOT FOUND:", sub); sys.exit(1)
elif cmd == "wait":
    sub, secs = sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 30
    for _ in range(secs // 2):
        hits = [t for t, _ in nodes(dump()) if sub.lower() in t.lower()]
        if hits:
            print("seen:", hits[:3]); break
        time.sleep(2)
    else:
        print("TIMEOUT waiting", sub)
