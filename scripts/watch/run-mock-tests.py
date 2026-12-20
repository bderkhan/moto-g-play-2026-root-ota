#!/usr/bin/env python3
"""Mock-harness test driver for moto-update-watch.

Runs the watcher against mocks/mock-adb.py + mocks/mock-bot-notify.py in a
scratch dir, across the UPDATE-WATCHER.md acceptance scenarios that can be
exercised without a real device. Each scenario writes a scenario JSON, runs
`moto-update-watch --once`, then asserts on the state file and the notify
log. Exit 0 only if every scenario passes.

Usage: python3 run-mock-tests.py [path-to-moto-update-watch.py]
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "moto-update-watch.py"
MOCK_ADB = HERE / "mocks/mock-adb.py"
MOCK_NOTIFY = HERE / "mocks/mock-bot-notify.py"

SERIAL = "MOCKSERIAL123"
FP_OLD = "motorola/nevada/nevada:16/W1WNS36.18-111-1/abcdef:user/release-keys"
FP_NEW = "motorola/nevada/nevada:16/W1WNS36.18-115-3/123456:user/release-keys"
BOOT_ID = "11111111-2222-3333-4444-555555555555"
BOOT_ID_2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

BASE_PROPS = {
    "ro.serialno": SERIAL,
    "ro.product.device": "nevada",
    "ro.boot.hardware.sku": "XT2615V",
    "ro.build.fingerprint": FP_OLD,
    "ro.build.version.incremental": "111-1",
    "ro.build.id": "W1WNS36.18-111",
    "ro.build.version.security_patch": "2026-04-01",
    "ro.boot.slot_suffix": "_a",
    "sys.boot_completed": "1",
}

failures = []


def run_poll(env_dir, scenario, notify_rc="0"):
    """One watcher poll under the given scenario; returns (state, notify_log)."""
    scenario_path = env_dir / "scenario.json"
    scenario_path.write_text(json.dumps(scenario, indent=1))
    notify_log = env_dir / "notify.log"
    if notify_log.exists():
        notify_log.unlink()
    state_path = env_dir / "state.json"
    cfg = {
        "adb_path": str(MOCK_ADB),
        "wireless_status_json": str(env_dir / "wireless-status.json"),
        "device_json": str(env_dir / "device.json"),
        "allowed_subnet": "10.0.0.0/24",
        "identity": {"serial": None, "product_device": "nevada", "hardware_sku": "XT2615V"},
        "adb_call_timeout_s": 5,
        "run_ceiling_s": 45,
        "offline_streak_threshold": 4,
        "event_max_attempts": 3,
        "notify_command": [str(MOCK_NOTIFY)],
        "notify_recipient": "hacker",
        "notify_sender": "moto-update-watch-test",
        "notify_timeout_s": 10,
    }
    (env_dir / "config.json").write_text(json.dumps(cfg))
    (env_dir / "device.json").write_text(json.dumps({"adb_serial": SERIAL}))
    (env_dir / "wireless-status.json").write_text(json.dumps({
        "status": "waiting_for_phone_tls_advertisement",
        "checked_at": "2026-12-07T00:00:00+00:00",
    }))
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(env_dir),
        "MOCK_ADB_SCENARIO": str(scenario_path),
        "MOCK_NOTIFY_LOG": str(notify_log),
        "MOCK_NOTIFY_RC": notify_rc,
    }
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--once",
         "--config", str(env_dir / "config.json"), "--state", str(state_path)],
        capture_output=True, text=True, env=env, timeout=60,
    )
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    notified = [line for line in notify_log.read_text().splitlines()] if notify_log.exists() else []
    return proc, state, notified


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {name}{(' — ' + detail) if detail and not cond else ''}")
    if not cond:
        failures.append(name)


def scenario(name):
    print(f"\n== {name}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="moto-watch-test-"))
    try:
        # 1. Baseline: first good sample is a quiet baseline.
        scenario("baseline quiet")
        e1 = tmp / "s1"
        e1.mkdir()
        proc, st, notes = run_poll(e1, {
            "devices": [f"10.0.0.9:41235"], "props": BASE_PROPS,
            "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None,
        })
        check("exit 0", proc.returncode == 0, proc.stderr[-300:])
        check("baseline recorded", st.get("last_good_build", {}).get("fingerprint") == FP_OLD)
        check("no notify", notes == [], str(notes))
        check("no pending events", st.get("pending_events") == [])
        check("offline streak 0", st.get("offline_streak") == 0)

        # 2. New build WITH root -> single new_build notify, no Path B.
        scenario("new build, root present")
        e2 = tmp / "s2"
        e2.mkdir()
        new_props = dict(BASE_PROPS, **{
            "ro.build.fingerprint": FP_NEW, "ro.build.version.incremental": "115-3",
            "ro.build.id": "W1WNS36.18-115", "ro.build.version.security_patch": "2026-08-01",
            "ro.boot.slot_suffix": "_b",
        })
        run_poll(e2, {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS,
                      "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None})
        proc, st, notes = run_poll(e2, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": "uid=0(root)", "marker": None})
        kinds = [ev["kind"] for ev in st.get("pending_events", [])] if False else None
        check("one notify", len(notes) == 1, str(notes))
        check("new_build notify", "NEW BUILD observed" in notes[0] if notes else False)
        check("no Path B notify", all("Path B" not in n for n in notes))
        check("last_good updated", st["last_good_build"]["fingerprint"] == FP_NEW)
        check("no pending left", st.get("pending_events") == [])
        check("root missing flag cleared", st.get("root_missing_notified_for") is None)

        # 3. New build WITHOUT root -> new_build + Path B recovery notify, once.
        scenario("new build, root missing (Path A missed window)")
        e3 = tmp / "s3"
        e3.mkdir()
        run_poll(e3, {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS,
                      "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None})
        proc, st, notes = run_poll(e3, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": None, "marker": None})
        check("two notifies (new build + Path B)", len(notes) == 2, str(notes))
        check("Path B message", any("Path A missed the window, run Path B recovery" in n for n in notes))
        proc, st, notes = run_poll(e3, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": None, "marker": None})
        check("no repeat on next poll", notes == [], str(notes))
        check("root_missing_notified_for pinned", st.get("root_missing_notified_for") == FP_NEW)

        # 4. Staged OTA: marker == current boot id -> staged notify once.
        scenario("staged OTA marker matches current boot")
        e4 = tmp / "s4"
        e4.mkdir()
        run_poll(e4, {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS,
                      "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None})
        proc, st, notes = run_poll(e4, {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS,
                                        "boot_id": BOOT_ID, "su_id": "uid=0(root)",
                                        "marker": BOOT_ID})
        check("staged notify on first poll after marker", len(notes) == 1 and
              "OTA staged, reboot pending, Path A should catch it" in notes[0], str(notes))
        proc, st, notes = run_poll(e4, {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS,
                                        "boot_id": BOOT_ID, "su_id": "uid=0(root)",
                                        "marker": BOOT_ID})
        check("no duplicate staged notify", notes == [], str(notes))
        # marker stale (different boot id) -> no staged event
        proc, st, notes = run_poll(e4, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": "uid=0(root)",
                                        "marker": BOOT_ID})
        check("stale marker after reboot+new build: no staged event",
              all("OTA staged" not in n for n in notes) and len(notes) == 1, str(notes))

        # 5. Offline streak -> one health notice then quiet; recovery notice.
        scenario("offline streak -> single notice, then recovery")
        e5 = tmp / "s5"
        e5.mkdir()
        offline = {"devices": [], "props": BASE_PROPS, "boot_id": BOOT_ID,
                  "su_id": "uid=0(root)", "marker": None}
        online = {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS, "boot_id": BOOT_ID,
                 "su_id": "uid=0(root)", "marker": None}
        for i in range(4):
            proc, st, notes = run_poll(e5, offline)
        check("offline notice exactly once", len(notes) == 1 and "unreachable" in notes[0], str(notes))
        proc, st, notes = run_poll(e5, offline)
        check("quiet on 5th offline poll", notes == [], str(notes))
        check("streak counting", st.get("offline_streak") == 5)
        proc, st, notes = run_poll(e5, online)
        check("recovery notice", len(notes) == 1 and "back online" in notes[0], str(notes))
        check("streak reset", st.get("offline_streak") == 0)
        proc, st, notes = run_poll(e5, online)
        check("quiet when stable", notes == [], str(notes))

        # 6. Wrong device identity -> fail closed (counts as unreachable).
        scenario("wrong device rejected")
        e6 = tmp / "s6"
        e6.mkdir()
        wrong = {"devices": ["10.0.0.9:41235"],
                 "props": dict(BASE_PROPS, **{"ro.serialno": "SOMEONEELSE"}),
                 "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None}
        proc, st, notes = run_poll(e6, wrong)
        check("no baseline from wrong device", st.get("last_good_build") is None)
        check("counted unreachable", st.get("offline_streak") == 1)
        check("no notify", notes == [], str(notes))

        # 7. Notify failure -> pending retry, bounded attempts, then drop.
        scenario("notifier failure and bounded retry")
        e7 = tmp / "s7"
        e7.mkdir()
        run_poll(e7, {"devices": ["10.0.0.9:41235"], "props": BASE_PROPS,
                      "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None})
        proc, st, notes = run_poll(e7, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": "uid=0(root)",
                                        "marker": None}, notify_rc="1")
        check("event pending after failure", len(st.get("pending_events", [])) == 1, json.dumps(st.get("pending_events")))
        proc, st, notes = run_poll(e7, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": "uid=0(root)",
                                        "marker": None}, notify_rc="1")
        check("still pending on 2nd failure", len(st.get("pending_events", [])) == 1)
        proc, st, notes = run_poll(e7, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": "uid=0(root)",
                                        "marker": None}, notify_rc="1")
        check("3rd attempt fired then dropped from pending",
              st.get("pending_events") == [] and len(notes) == 1 and
              "NEW BUILD" in notes[0], json.dumps(st.get("pending_events")))
        proc, st, notes = run_poll(e7, {"devices": ["10.0.0.9:41235"], "props": new_props,
                                        "boot_id": BOOT_ID_2, "su_id": "uid=0(root)",
                                        "marker": None}, notify_rc="0")
        check("no phantom event once dropped", notes == [], str(notes))

        # 8. Boot not completed -> reachable but no promotion.
        scenario("boot in progress")
        e8 = tmp / "s8"
        e8.mkdir()
        booting = {"devices": ["10.0.0.9:41235"],
                   "props": dict(BASE_PROPS, **{"sys.boot_completed": "0"}),
                   "boot_id": BOOT_ID, "su_id": "uid=0(root)", "marker": None}
        proc, st, notes = run_poll(e8, booting)
        check("no baseline during boot", st.get("last_good_build") is None)
        check("not counted offline", st.get("offline_streak") == 0)
        check("last_poll outcome booting", st.get("last_poll", {}).get("outcome") == "booting")

        # 9. Advertised TLS endpoint route (wireless-status.json with endpoint).
        scenario("advertised endpoint from wireless-status.json")
        e9 = tmp / "s9"
        e9.mkdir()
        cfg_dir = e9
        # reuse run_poll then patch wireless-status to advertise, run again
        run_poll(e9, {"devices": [], "props": BASE_PROPS, "boot_id": BOOT_ID,
                      "su_id": "uid=0(root)", "marker": None})
        (e9 / "wireless-status.json").write_text(json.dumps({
            "status": "wireless_control_connected", "endpoint": "10.0.0.9:41235",
        }))
        scenario_file = e9 / "scenario.json"
        sc = json.loads(scenario_file.read_text())
        sc["devices"] = ["10.0.0.9:41235"]
        scenario_file.write_text(json.dumps(sc))
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--once", "--config", str(e9 / "config.json"),
             "--state", str(e9 / "state.json")],
            capture_output=True, text=True, timeout=60,
            env={"PATH": "/usr/bin:/bin", "HOME": str(e9),
                 "MOCK_ADB_SCENARIO": str(scenario_file),
                 "MOCK_NOTIFY_LOG": str(e9 / "notify.log"), "MOCK_NOTIFY_RC": "0"},
        )
        st = json.loads((e9 / "state.json").read_text())
        check("baseline via advertised endpoint", st.get("last_good_build", {}).get("fingerprint") == FP_OLD)
        check("transport=wireless logged", "transport resolved: wireless" in proc.stdout, proc.stdout[-300:])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print(f"RESULT: {len(failures)} FAILED -> {failures}")
        return 1
    print("RESULT: all mock scenarios passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
