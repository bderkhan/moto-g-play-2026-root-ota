#!/usr/bin/env python3
"""moto-update-watch: read-only OTA/build watcher for the bedroom Moto G Play.

One bounded poll per invocation (``--once``), driven by a systemd user timer
every 15 minutes. Resolves the paired TLS ADB transport via the existing
bedroom-phone machinery where possible (reads wireless-status.json and tries
``adb connect`` on the advertised endpoint); USB transports whose getprop
identity matches the enrolled serial (device.json) are also accepted. Per poll
it verifies device identity, reads build fingerprint/incremental/build id/
security patch/slot/boot id, checks root health (``su -c id``) and, when root
is available, the update_engine staged marker
(/data/misc/update_engine/prefs/update-completed-on-boot-id vs the current
boot id). Notifies via ``bot-notify``. Never mutates the device: every probe
is a read, and every adb call has a timeout inside an overall run ceiling.

Design basis: UPDATE-WATCHER.md (same directory). No private values are
hardcoded here; identity fields come from the JSON config next to the script
(or defaults below plus device.json for the serial).
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPT_NAME = "moto-update-watch"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9_.:/+-]{8,}$")

# Defaults used for any key the config file does not set. Paths are mower-host
# deployment values; the config next to this script overrides them. Only
# non-private model identifiers appear here; the enrolled serial is read from
# device.json (or set in the deployed config copy).
DEFAULT_CONFIG = {
    "adb_path": "/usr/bin/adb",
    "wireless_status_json": "/home/bder/bedroom-phone/.local/moto-g-play/wireless-status.json",
    "device_json": "/home/bder/bedroom-phone/.local/moto-g-play/device.json",
    "allowed_subnet": "10.0.0.0/24",
    "identity": {"serial": None, "product_device": "nevada", "hardware_sku": "XT2615V"},
    "adb_call_timeout_s": 5,
    "run_ceiling_s": 45,
    "offline_streak_threshold": 4,
    "history_max": 25,
    "event_max_attempts": 3,
    "notify_command": ["bot-notify"],
    "notify_recipient": "hacker",
    "notify_sender": SCRIPT_NAME,
    "notify_timeout_s": 10,
}

STATE_VERSION = 1


def log(msg: str) -> None:
    print(f"{datetime.datetime.now(datetime.timezone.utc).isoformat()} {SCRIPT_NAME}: {msg}", flush=True)


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


class Deadline:
    """Overall run ceiling; every subprocess timeout is clamped to it."""

    def __init__(self, seconds: float):
        self.t0 = time.monotonic()
        self.limit = float(seconds)

    def remaining(self) -> float:
        return max(0.0, self.limit - (time.monotonic() - self.t0))

    def expired(self) -> bool:
        return self.remaining() <= 0

    def clamp(self, timeout: float) -> float:
        return max(1.0, min(timeout, self.remaining()))


def load_config(path: str | None) -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy of defaults
    candidates = []
    if path:
        candidates.append(Path(path))
    else:
        candidates.append(Path(__file__).resolve().parent / "moto-update-watch.config.json")
        candidates.append(Path.home() / ".config/moto-update-watch/config.json")
    for cand in candidates:
        if cand.is_file():
            loaded = json.loads(cand.read_text())
            for key, value in loaded.items():
                if key == "identity" and isinstance(value, dict):
                    cfg["identity"].update(value)
                else:
                    cfg[key] = value
            log(f"config loaded from {cand}")
            break
    else:
        log("no config file found; using built-in defaults (serial from device.json)")
    return cfg


def resolve_identity(cfg: dict) -> dict:
    """Enrolled identity; serial falls back to device.json's adb_serial."""
    ident = dict(cfg["identity"])
    if not ident.get("serial") and cfg.get("device_json"):
        try:
            dj = json.loads(Path(cfg["device_json"]).read_text())
            ident["serial"] = dj.get("adb_serial") or None
        except (OSError, ValueError) as exc:
            log(f"device.json unreadable ({exc}); relying on config serial")
    if not ident.get("serial"):
        raise SystemExit(f"{SCRIPT_NAME}: no enrolled serial (config identity.serial or device.json adb_serial)")
    if not ident.get("product_device") or not ident.get("hardware_sku"):
        raise SystemExit(f"{SCRIPT_NAME}: identity.product_device / identity.hardware_sku required")
    return ident


class Adb:
    """Bounded adb wrapper. Every call gets a timeout; errors return None."""

    def __init__(self, cfg: dict, deadline: Deadline):
        self.path = cfg["adb_path"]
        self.timeout = float(cfg["adb_call_timeout_s"])
        self.deadline = deadline

    def _run(self, args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess | None:
        if self.deadline.expired():
            log("run ceiling reached; skipping adb call")
            return None
        to = self.deadline.clamp(self.timeout if timeout is None else timeout)
        try:
            return subprocess.run(
                [self.path] + args, capture_output=True, text=True, timeout=to
            )
        except subprocess.TimeoutExpired:
            log(f"adb timeout: {' '.join(args[:4])}")
            return None
        except OSError as exc:
            log(f"adb error: {exc}")
            return None

    def connect(self, endpoint: str) -> None:
        self._run(["connect", endpoint], timeout=6)

    def devices(self) -> list[str]:
        proc = self._run(["devices"])
        if proc is None or proc.returncode != 0:
            return []
        out = []
        for line in (proc.stdout or "").splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 2 and fields[1] == "device":
                out.append(fields[0])
        return out

    def shell_lines(self, serial: str, command: str) -> list[str] | None:
        proc = self._run(["-s", serial, "shell", command])
        if proc is None or proc.returncode != 0:
            return None
        return [line.replace("\r", "").strip() for line in (proc.stdout or "").split("\n")]

    def shell(self, serial: str, command: str) -> str | None:
        lines = self.shell_lines(serial, command)
        return None if lines is None else "\n".join(lines).strip()


class Watcher:
    def __init__(self, cfg: dict, state_path: Path):
        self.cfg = cfg
        self.identity = resolve_identity(cfg)
        self.state_path = state_path
        self.state = self._load_state()

    # ---------- state ----------

    def _fresh_state(self) -> dict:
        return {
            "version": STATE_VERSION,
            "last_good_build": None,
            "last_poll": None,
            "offline_streak": 0,
            "offline_notice_sent": False,
            "staged_notified": None,
            "root_missing_notified_for": None,
            "pending_events": [],
            "history": [],
        }

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text())
            if isinstance(data, dict) and data.get("version") == STATE_VERSION:
                fresh = self._fresh_state()
                fresh.update({k: v for k, v in data.items() if k in fresh})
                return fresh
            raise ValueError("unknown state version")
        except FileNotFoundError:
            return self._fresh_state()
        except (OSError, ValueError) as exc:
            corrupt = self.state_path.with_suffix(self.state_path.suffix + f".corrupt-{int(time.time())}")
            try:
                self.state_path.rename(corrupt)
                log(f"state unreadable ({exc}); archived to {corrupt.name}")
            except OSError:
                pass
            return self._fresh_state()

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=str(self.state_path.parent), prefix=".state-", text=True)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.state, f, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(name, 0o600)
            os.replace(name, self.state_path)
        except BaseException:
            try:
                os.unlink(name)
            except OSError:
                pass
            raise

    # ---------- events / notify ----------

    def _event_id(self, kind: str, key: str) -> str:
        digest = hashlib.sha1(f"{kind}|{key}".encode()).hexdigest()[:8]
        return f"evt-{digest}"

    def add_event(self, kind: str, key: str, message: str) -> None:
        event = {
            "id": self._event_id(kind, key),
            "kind": kind,
            "message": message,
            "created_at": now_iso(),
            "attempts": 0,
            "delivered_at": None,
            "receipt": None,
        }
        self.state["pending_events"].append(event)
        self.state["history"].append({"id": event["id"], "kind": kind, "at": event["created_at"], "message": message})
        del self.state["history"][: max(0, len(self.state["history"]) - self.cfg["history_max"])]
        log(f"event {event['id']} kind={kind}: {message}")

    def dispatch_events(self) -> None:
        """Fire-and-forget bot-notify; persist before and after, log the return."""
        still_pending = []
        for event in self.state["pending_events"]:
            if event["delivered_at"] or event["attempts"] >= self.cfg["event_max_attempts"]:
                if not event["delivered_at"]:
                    log(f"event {event['id']} dropped after {event['attempts']} attempts")
                continue
            cmd = (
                list(self.cfg["notify_command"])
                + [self.cfg["notify_recipient"], "--from", self.cfg["notify_sender"], "--message", event["message"]]
            )
            event["attempts"] += 1
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=self.cfg["notify_timeout_s"], start_new_session=True,
                )
                event["receipt"] = ((proc.stdout or "") + (proc.stderr or "")).strip()[:200]
                if proc.returncode == 0:
                    event["delivered_at"] = now_iso()
                    log(f"event {event['id']} dispatched: {event['receipt']}")
                else:
                    log(f"event {event['id']} notify rc={proc.returncode}: {event['receipt']}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                event["receipt"] = str(exc)[:200]
                log(f"event {event['id']} notify failed: {event['receipt']}")
            if not event["delivered_at"] and event["attempts"] < self.cfg["event_max_attempts"]:
                still_pending.append(event)
        self.state["pending_events"] = still_pending

    # ---------- transport ----------

    def _endpoint_allowed(self, endpoint: str) -> bool:
        try:
            host, port_text = endpoint.rsplit(":", 1)
            address, port = ipaddress.ip_address(host), int(port_text)
        except ValueError:
            return False
        return address in ipaddress.ip_network(self.cfg["allowed_subnet"]) and 1 <= port <= 65535

    def resolve_transport(self, adb: Adb) -> str | None:
        """Paired TLS endpoint from the bedroom-phone machinery, else any
        identity-matched attached transport (TLS or USB). Fails closed."""
        advertised = None
        try:
            ws = json.loads(Path(self.cfg["wireless_status_json"]).read_text())
            ep = ws.get("endpoint")
            if ws.get("status") == "wireless_control_connected" and isinstance(ep, str):
                advertised = ep
        except (OSError, ValueError) as exc:
            log(f"wireless-status.json unreadable ({exc})")
        if advertised and self._endpoint_allowed(advertised):
            adb.connect(advertised)
        elif advertised:
            log(f"advertised endpoint {advertised} outside allowed subnet; not connecting")

        for candidate in adb.devices():
            if ":" in candidate and not self._endpoint_allowed(candidate):
                log(f"transport {candidate} outside allowed subnet; skipping")
                continue
            if self._identity_matches(adb, candidate):
                kind = "wireless" if ":" in candidate else "usb"
                log(f"transport resolved: {kind} (identity verified)")
                return candidate
            log(f"transport {candidate} failed identity check; skipping")
        return None

    def _identity_matches(self, adb: Adb, serial: str) -> bool:
        lines = adb.shell_lines(
            serial,
            "getprop ro.serialno; getprop ro.product.device; getprop ro.boot.hardware.sku",
        )
        if lines is None or len(lines) < 3:
            return False
        got = lines[0], lines[1], lines[2]
        want = self.identity["serial"], self.identity["product_device"], self.identity["hardware_sku"]
        return got == tuple(want)

    # ---------- poll ----------

    def _build_sample(self, adb: Adb, serial: str) -> dict | None:
        """Labeled property batch; promoted only after identity + boot checks."""
        lines = adb.shell_lines(
            serial,
            "getprop ro.serialno; getprop ro.product.device; getprop ro.boot.hardware.sku; "
            "getprop ro.build.fingerprint; getprop ro.build.version.incremental; getprop ro.build.id; "
            "getprop ro.build.version.security_patch; getprop ro.boot.slot_suffix; "
            "getprop sys.boot_completed; cat /proc/sys/kernel/random/boot_id",
        )
        if lines is None or len(lines) < 10:
            return None
        (g_serial, g_device, g_sku, fingerprint, incremental, build_id,
         patch, slot, boot_completed, boot_id) = [line.strip() for line in lines[:10]]
        if (g_serial, g_device, g_sku) != (
            self.identity["serial"], self.identity["product_device"], self.identity["hardware_sku"]
        ):
            log("identity mismatch inside build batch; sample rejected")
            return None
        if boot_completed != "1":
            log(f"boot not completed (sys.boot_completed={boot_completed!r}); sample not promoted")
            return {"boot_completed": False}
        if not FINGERPRINT_RE.match(fingerprint) or not incremental or not build_id:
            log("malformed/empty build identity; sample rejected")
            return None
        if not UUID_RE.match(boot_id):
            log(f"malformed boot_id; sample rejected")
            return None
        return {
            "boot_completed": True,
            "fingerprint": fingerprint,
            "incremental": incremental,
            "build_id": build_id,
            "security_patch": patch,
            "slot": slot,
            "boot_id": boot_id,
        }

    def _root_ok(self, adb: Adb, serial: str) -> bool:
        out = adb.shell(serial, "su -c id")
        ok = bool(out) and "uid=0" in out
        if not ok:
            log(f"root health: MISSING (su -c id -> {out!r})")
        return ok

    def _staged_marker(self, adb: Adb, serial: str) -> str | None:
        marker = adb.shell(
            serial,
            "su -c 'cat /data/misc/update_engine/prefs/update-completed-on-boot-id'",
        )
        if marker and UUID_RE.match(marker.strip()):
            return marker.strip()
        return None

    def _extras(self, adb: Adb, serial: str) -> dict:
        """Fleet-page fields: access watchdog + charge controller (read-only)."""
        out = adb.shell(
            serial,
            "su -c 'ps -A -o ARGS | grep -q \"[m]oto_bedroom_access/service.sh\" && echo WD=1 || echo WD=0; "
            "cat /data/adb/bedroom-charge/status.json 2>/dev/null | head -c 900'",
        ) or ""
        extra = {"access_watchdog_ok": None, "charge_daemon_ok": None, "charge": None}
        for line in out.splitlines():
            if line.strip() in ("WD=0", "WD=1"):
                extra["access_watchdog_ok"] = line.strip() == "WD=1"
                break
        if "{" in out:
            try:
                st = json.loads(out[out.find("{"):])
                if isinstance(st, dict):
                    pol = st.get("policy") or {}
                    ctl = st.get("control") or {}
                    extra["charge_daemon_ok"] = bool((st.get("supervision") or st.get("controller") or {}).get("daemonAlive"))
                    temp = st.get("tempC")
                    extra["charge"] = {
                        "battery_percent": st.get("batteryPercent"),
                        "state": ctl.get("state") or st.get("reason"),
                        "pause_reason": ctl.get("reason"),
                        "temperature_deci_c": int(round(float(temp) * 10)) if temp is not None else None,
                        "pause_at": pol.get("pauseAt"),
                        "resume_at": pol.get("resumeAt"),
                        "monthly_enabled": (st.get("cycle") or {}).get("enabled"),
                    }
            except ValueError:
                log("charge status json unparsable; extras omitted")
        return extra

    def poll(self, adb: Adb) -> None:
        events: list[tuple[str, str, str]] = []  # (kind, key, message) decided below
        transport = self.resolve_transport(adb)
        recovered_after_notice = False

        if transport is None:
            self.state["offline_streak"] += 1
            streak = self.state["offline_streak"]
            threshold = self.cfg["offline_streak_threshold"]
            log(f"device unreachable (offline streak {streak}/{threshold})")
            if streak >= threshold and not self.state["offline_notice_sent"]:
                hours = round(streak * 15 / 60, 1)
                events.append((
                    "offline", f"streak-{streak}",
                    f"Moto G Play unreachable for {streak} consecutive polls (~{hours}h); "
                    f"no build/OTA visibility. TLS advertisement absent and no identity-matched "
                    f"transport attached.",
                ))
                self.state["offline_notice_sent"] = True
            self.state["last_poll"] = {"at": now_iso(), "outcome": "unreachable"}
            self._apply_events(events)
            return

        recovered_after_notice = self.state["offline_notice_sent"]
        self.state["offline_streak"] = 0
        self.state["offline_notice_sent"] = False

        if adb.deadline.expired():
            log("run ceiling reached after transport resolution; stopping")
            self.state["last_poll"] = {"at": now_iso(), "outcome": "deadline"}
            self._apply_events(events)
            return

        sample = self._build_sample(adb, transport)
        if sample is None or not sample.get("boot_completed"):
            outcome = "booting" if sample else "unreadable"
            self.state["last_poll"] = {"at": now_iso(), "outcome": outcome}
            self._apply_events(events)
            return

        root_ok = self._root_ok(adb, transport)
        staged_marker = self._staged_marker(adb, transport) if root_ok else None
        staged = staged_marker is not None and staged_marker == sample["boot_id"]

        prev = self.state["last_good_build"]
        short = f"{sample['build_id']} inc {sample['incremental']} slot {sample['slot'] or '?'}"

        if prev is None:
            log(f"baseline recorded: {short}")
        elif sample["fingerprint"] != prev["fingerprint"]:
            prev_short = f"{prev['build_id']} inc {prev['incremental']} slot {prev['slot'] or '?'}"
            events.append((
                "new_build", sample["fingerprint"],
                f"Moto G Play NEW BUILD observed: {prev_short} -> {short} "
                f"(patch {prev.get('security_patch') or '?'} -> {sample['security_patch'] or '?'}). "
                f"Root {'present' if root_ok else 'MISSING'} at first observation.",
            ))
            if not root_ok and self.state["root_missing_notified_for"] != sample["fingerprint"]:
                events.append((
                    "root_missing_after_build", sample["fingerprint"],
                    f"Moto G Play: Path A missed the window, run Path B recovery "
                    f"(root unavailable on new build {short}).",
                ))
                self.state["root_missing_notified_for"] = sample["fingerprint"]
            self.state["staged_notified"] = None
        else:
            log(f"build unchanged: {short}")
            if root_ok:
                self.state["root_missing_notified_for"] = None
            elif (
                self.state["root_missing_notified_for"] == sample["fingerprint"]
                and not root_ok
            ):
                log("root still missing on current build (already notified)")

        if staged:
            key = {"boot_id": sample["boot_id"], "fingerprint": sample["fingerprint"]}
            if self.state["staged_notified"] != key:
                events.append((
                    "staged_ota", f"{sample['boot_id']}|{sample['fingerprint']}",
                    f"Moto G Play: OTA staged, reboot pending, Path A should catch it "
                    f"(running {short}, marker matches current boot id).",
                ))
                self.state["staged_notified"] = key
            else:
                log("staged marker still matches current boot (already notified)")
        else:
            if self.state["staged_notified"]:
                log("staged marker no longer matches current boot")
            self.state["staged_notified"] = None

        if prev is None:
            self.state["last_good_build"] = {**sample, "observed_at": now_iso()}
        elif sample["fingerprint"] != prev["fingerprint"]:
            self.state["last_good_build"] = {**sample, "observed_at": now_iso()}

        if recovered_after_notice:
            events.append((
                "recovery", f"recovery-{now_iso()}",
                f"Moto G Play back online after outage; watching build {short}.",
            ))

        extras = self._extras(adb, transport) if root_ok else {}
        self.state["last_poll"] = {"at": now_iso(), "outcome": "ok", "root": root_ok, "staged": staged, **extras}
        self._apply_events(events)

    def _apply_events(self, events: list[tuple[str, str, str]]) -> None:
        # Persist first (event + observation before dispatch), then notify.
        for kind, key, message in events:
            self.add_event(kind, key, message)
        self.save_state()
        self.dispatch_events()
        self.save_state()


def acquire_lock(state_path: Path) -> "int | None":
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd  # hold until process exit
    except OSError:
        os.close(fd)
        log("another poll holds the state lock; exiting")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run a single poll (default; timer mode)")
    parser.add_argument("--config", help="path to the JSON config (default: next to the script)")
    parser.add_argument("--state", help="path to the state file (default: ~/.local/state/moto-update-watch/state.json)")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    state_path = Path(args.state) if args.state else (
        Path.home() / ".local/state/moto-update-watch/state.json"
    )
    lock_fd = acquire_lock(state_path)
    if lock_fd is None:
        return 0
    os.umask(0o077)

    deadline = Deadline(cfg["run_ceiling_s"])
    watcher = Watcher(cfg, state_path)
    try:
        watcher.poll(Adb(cfg, deadline))
    except Exception as exc:  # keep a failed poll from wedging the timer
        log(f"poll failed: {exc!r}")
        watcher.state["last_poll"] = {"at": now_iso(), "outcome": f"error: {exc!r}"}
        watcher.save_state()
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
