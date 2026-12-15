#!/usr/bin/python3
"""Privileged, fixed-path USB controller. Web server never runs as root."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
from queue import Empty, Queue
import stat
import subprocess
import sys
from threading import Thread
import time
from common import SafetyError, StorageBusy, atomic_json, fsync_dir, load_config, lock, read_json, scan, signature
from reconcile import reconcile

UDC_ROOT = Path("/sys/class/udc")
REQUEST_NAMES = ("control.json", "refresh.json")
REQUEST_TTL = 120
IDLE_READ_TIMEOUT = 3
STAMP_TTL = 35
SCAN_INTERVAL = 300


def run(*args, check=True, timeout=120):
    proc = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    if check and proc.returncode:
        raise SafetyError("Command failed: " + " ".join(args) + "\n" + proc.stdout[-6000:])
    return proc


def module_loaded():
    return Path("/sys/module/g_mass_storage").is_dir()


def lun_paths():
    # Linux registers the gadget and the UDC below the same controller.
    # Never recurse through unrelated devices in sysfs on every status read.
    found = set()
    for udc in UDC_ROOT.glob("*"):
        root = udc.resolve().parent.parent
        for path in root.glob("gadget*/lun[0-9]*/file"):
            if (path.parent / "ro").is_file():
                found.add(path)
    return sorted(found)


def usb_state(cfg):
    states, details = {}, {}
    for udc in UDC_ROOT.glob("*"):
        state_path = udc / "state"
        state = state_path.read_text().strip() if state_path.exists() else "unknown"
        states[udc.name] = state
        def attr(name, default="unknown"):
            p = udc / name
            try:
                return p.read_text().strip() if p.exists() else default
            except OSError:
                return default
        details[udc.name] = {
            "state": state,
            "speed": attr("current_speed", "UNKNOWN"),
            "function": attr("function", ""),
        }
    loaded = module_loaded()
    luns = lun_paths() if loaded else []
    media = {str(p): p.read_text().strip() for p in luns}
    if loaded != module_loaded():
        raise SafetyError("USB function changed during status read; try again")
    # Missing, unreadable or ambiguous LUNs are never evidence of handoff.
    ejected = (len(states) == 1 and len(luns) == 1 and luns[0].parent.name == "lun0"
               and media[str(luns[0])] == "")
    return {"module_loaded": loaded, "udc": states, "udc_details": details,
            "lun_files": media, "host_ejected": ejected}


def idle_usb_state(cfg):
    # Some sysfs attributes take kernel locks. Never wait indefinitely for one
    # while holding the controller lock, and never read them from web workers.
    # The one-shot service runs only one observation, never a retry loop.
    result = Queue(maxsize=1)

    def observe():
        try:
            result.put(usb_state(cfg))
        except Exception as error:
            result.put(error)

    Thread(target=observe, daemon=True).start()
    try:
        live = result.get(timeout=IDLE_READ_TIMEOUT)
    except Empty:
        raise SafetyError("USB status timed out; no reconnect attempted") from None
    if isinstance(live, Exception):
        raise live
    return live


def stamp_path(cfg, name):
    # The installed service uses /run (tmpfs), not the microSD card.
    return Path(cfg.get("runtime", cfg["state"])) / name


def stamp_is_fresh(path, ttl):
    try:
        age = time.time() - path.stat().st_mtime
        return 0 <= age < ttl
    except FileNotFoundError:
        return False


def status_write(cfg, **updates):
    path = Path(cfg["state"]) / "status.json"
    value = read_json(path, {})
    candidate = dict(value, **updates)
    if candidate != value:
        candidate["updated"] = time.time()
        atomic_json(path, candidate)
        if candidate.get("phase") != value.get("phase"):
            print("MobileUSB phase:", candidate.get("phase"), flush=True)
    if "usb" in updates:
        stamp = stamp_path(cfg, "usb.stamp")
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
    return candidate


def assert_our_image(cfg):
    image = Path(cfg["image"])
    if not image.is_file() or image.is_symlink():
        raise SafetyError("Backing image is missing or is a symbolic link")
    if module_loaded():
        p = Path("/sys/module/g_mass_storage/parameters/file")
        if not p.exists() or p.read_text().strip() != cfg["image"]:
            raise SafetyError("Another mass-storage image is active; refusing to replace it")
    for p in Path("/sys/kernel/config/usb_gadget").glob("*/UDC"):
        if p.read_text().strip():
            raise SafetyError("A ConfigFS gadget is active; it must be retired before this upgrade")


def ensure_not_local(cfg):
    mounts = run("findmnt", "-rn", "--mountpoint", cfg["mount"], check=False)
    if mounts.returncode == 0:
        raise SafetyError("The USB image is already mounted locally; leaving it disconnected")
    if mounts.returncode != 1 or mounts.stdout.strip():
        raise SafetyError("Cannot confirm that the USB mount point is unused")
    if run("losetup", "-j", cfg["image"]).stdout.strip():
        raise SafetyError("The image has an existing loop mapping; inspect it before continuing")


def present(cfg):
    assert_our_image(cfg)
    ensure_not_local(cfg)
    if (Path(cfg["state"]) / "recovery-required.json").exists():
        raise SafetyError("A previous sync failed. Use an explicit checked refresh before reconnecting")
    if module_loaded():
        # One explicit Present can restore an ejected LUN. Never cycle active
        # media, and never retry a host's immediate second eject.
        current = usb_state(cfg)
        if current["host_ejected"]:
            disconnect(cfg)
        elif list(current["lun_files"].values()) != [cfg["image"]]:
            raise SafetyError("Cannot confirm the active USB backing image")
    if not module_loaded():
        if not any(UDC_ROOT.glob("*")):
            raise SafetyError("No USB device controller. Check the dwc2 peripheral configuration")
        run("modprobe", "g_mass_storage", "file=" + cfg["image"], "removable=1", "ro=0", "stall=0", "nofua=0")
    live = usb_state(cfg)
    if not live["module_loaded"]:
        raise SafetyError("USB module did not load")
    phase = "ready" if list(live.get("lun_files", {}).values()) == [cfg["image"]] else "media-unknown"
    status_write(cfg, phase="ejected" if live["host_ejected"] else phase, usb=live, error=None)


def disconnect(cfg):
    assert_our_image(cfg)
    if module_loaded():
        run("modprobe", "-r", "g_mass_storage")
    if module_loaded():
        raise SafetyError("g_mass_storage did not unload; refusing to access the image")
    os.sync()


def fresh_request(value):
    stamp = value.get("time")
    now = time.time()
    return (isinstance(stamp, (int, float)) and now - REQUEST_TTL <= stamp <= now
            and value.get("boot_id") == Path("/proc/sys/kernel/random/boot_id").read_text().strip())


def sync_once(cfg, acknowledged=False, boot=False, request_value=None):
    marker = Path(cfg["state"]) / "recovery-required.json"
    start = time.monotonic()
    with lock(Path(cfg["state"]) / "data.lock", timeout=600):
        assert_our_image(cfg)
        usb = usb_state(cfg)
        if ((request_value is not None and not fresh_request(request_value))
                or (acknowledged and time.monotonic() - start > REQUEST_TTL)):
            raise SafetyError("Handoff expired while waiting for storage. Eject and confirm again.")
        if usb["module_loaded"] and (boot or (not usb["host_ejected"] and not acknowledged)):
            raise SafetyError("USB host may still own the writable disk. Eject/unmount it first; no sync was performed")
        # Persist before *any* detach or probe. Timeouts, exceptions and power
        # loss must all require a checked refresh, not an unchecked Present.
        atomic_json(marker, {"time": time.time(), "reason": "Sync in progress; retry explicitly if interrupted"})
        status_write(cfg, phase="syncing", error=None)
        disconnect(cfg)
        status_write(cfg, phase="syncing", error=None, usb=usb_state(cfg))
        ensure_not_local(cfg)
        probe = run("blkid", "-p", "-s", "TYPE", "-o", "value", cfg["image"], check=False)
        if probe.returncode or probe.stdout.strip() != "vfat":
            raise SafetyError("This upgrade requires the existing unpartitioned FAT32 image. It will not format or convert it")
        # Read-only check: do not silently repair a damaged target filesystem.
        chk = run("fsck.fat", "-n", cfg["image"], check=False, timeout=600)
        if chk.returncode:
            atomic_json(marker, {"time": time.time(), "reason": chk.stdout[-6000:]})
            raise SafetyError("FAT check reported errors. Image left offline, without automatic repair:\n" + chk.stdout[-5000:])
        mounted = False
        manifest = Path(cfg["state"]) / "manifest.json"
        try:
            Path(cfg["mount"]).mkdir(parents=True, exist_ok=True)
            run("mount", "-t", "vfat", "-o", "loop,rw,nosuid,nodev,noexec,utf8,umask=022", cfg["image"], cfg["mount"])
            mounted = True
            report = reconcile(cfg["incoming"], cfg["mount"], manifest, owner=(cfg["uid"], cfg["gid"]))
            fs = os.statvfs(cfg["mount"])
            free = fs.f_bavail * fs.f_frsize
            total = fs.f_blocks * fs.f_frsize
            os.sync()
            run("umount", cfg["mount"], timeout=600)
            mounted = False
            ensure_not_local(cfg)
            os.replace(str(manifest) + ".candidate", manifest)
            fsync_dir(manifest.parent)
            (Path(cfg["requests"]) / "pending").unlink(missing_ok=True)
            status_write(cfg, phase="offline", last_sync=time.time(), report=report,
                         usb_free=free, usb_capacity=total, pending=False, error=None)
            marker.unlink()
            fsync_dir(marker.parent)
        finally:
            if mounted:
                # Never rebind on failure, including failure to unmount.
                run("umount", cfg["mount"], check=False, timeout=600)
        present(cfg)


def discard(path):
    try:
        path.unlink(missing_ok=True)
    except IsADirectoryError:
        # Preserve unexpected contents without letting a directory permanently
        # block the timer or critical service-stop path.
        path.rename(path.with_name(f".invalid-{path.name}-{time.time_ns()}"))


def discard_requests(cfg):
    for name in REQUEST_NAMES:
        discard(Path(cfg["requests"]) / name)


def take_request(path):
    """Consume even malformed requests; a broken file must not wedge the timer."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return None
            value = json.loads(f.read(4097))
        if isinstance(value, dict) and fresh_request(value):
            return value
    except (ValueError, OverflowError, RecursionError, OSError):
        return None
    finally:
        discard(path)
    return None


def poll(cfg):
    # main holds the same control.lock as both web POST routes. Multiple
    # requests left by an old version cannot safely be ordered: discard both.
    queue = Path(cfg["requests"])
    requests = [queue / name for name in REQUEST_NAMES if os.path.lexists(queue / name)]
    if len(requests) > 1:
        discard_requests(cfg)
        status_write(cfg, error="Conflicting USB requests discarded. Eject and confirm again.")
        return
    if requests:
        path = requests[0]
        value = take_request(path)
        if value is not None:
            if path.name == "refresh.json":
                if value.get("host_ejected") is True:
                    sync_once(cfg, acknowledged=True, request_value=value)
                    return
            elif value.get("action") == "disconnect":
                if value.get("target_safe") is not True:
                    status_write(cfg, error="USB disconnect request lacked the required target-safe acknowledgement.")
                    return
                with lock(Path(cfg["state"]) / "data.lock", timeout=600):
                    if not fresh_request(value):
                        raise SafetyError("Disconnect expired while waiting for storage; confirm again.")
                    disconnect(cfg)
                    status_write(cfg, phase="offline", usb=usb_state(cfg), error=None)
                return
            elif value.get("action") == "present":
                present(cfg)
                return
        status_write(cfg, error="Stale or invalid USB request ignored. Eject and confirm again.")
        return

    if (Path(cfg["state"]) / "recovery-required.json").exists():
        return
    usb = idle_usb_state(cfg)
    # A printer can eject media at idle and again on each insertion. A timer
    # tick with no validated command must NEVER change the USB connection.
    changed = (queue / "pending").exists()
    # Browser writes signal immediately. Budget the heavier metadata walk for
    # out-of-band writers separately from the ten-second USB status cadence.
    stamp = stamp_path(cfg, "scan.stamp")
    if not changed and not stamp_is_fresh(stamp, SCAN_INTERVAL):
        try:
            with lock(Path(cfg["state"]) / "data.lock", timeout=1, shared=True):
                manifest = read_json(Path(cfg["state"]) / "manifest.json", {})
                changed = signature(scan(cfg["incoming"], content=False)) != manifest.get("incoming_signature")
                stamp.parent.mkdir(parents=True, exist_ok=True)
                stamp.touch()
        except StorageBusy:
            return
    elif not changed:
        changed = read_json(Path(cfg["state"]) / "status.json", {}).get("pending", False)
    states = list((usb.get("udc") or {}).values())
    attached = any(v not in ("", "not attached", "unknown") for v in states)
    if not usb["module_loaded"]:
        phase = "offline"
    elif usb["host_ejected"]:
        phase = "ejected"
    elif list(usb.get("lun_files", {}).values()) != [cfg["image"]]:
        phase = "media-unknown"
    elif changed and attached:
        phase = "waiting-for-eject"
    elif changed:
        phase = "changes-queued"
    else:
        phase = "ready"
    status_write(cfg, phase=phase, pending=changed, usb=usb)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["boot", "auto", "refresh", "present", "stop", "status"])
    parser.add_argument("--host-ejected", action="store_true",
                        help="Explicitly assert the host has unmounted/flushed and stopped using the USB disk")
    args = parser.parse_args()
    cfg = load_config()
    if args.action == "status":
        print(json.dumps(read_json(Path(cfg["state"]) / "status.json", {}), indent=2))
        return 0
    if os.geteuid() != 0:
        parser.error("Run this command through sudo")
    try:
        with lock(Path(cfg["state"]) / "control.lock", timeout=600 if args.action == "stop" else 1):
            try:
                if args.action != "auto":
                    # A CLI or service action supersedes any queued handoff. Never
                    # replay a browser acknowledgement against a new presentation.
                    discard_requests(cfg)
                if args.action == "auto":
                    poll(cfg)
                elif args.action == "boot":
                    if (Path(cfg["state"]) / "recovery-required.json").exists():
                        raise SafetyError("Previous sync needs recovery; run mobileusb-refresh --host-ejected after inspection")
                    sync_once(cfg, boot=True)
                elif args.action == "refresh":
                    sync_once(cfg, acknowledged=args.host_ejected)
                elif args.action == "present":
                    present(cfg)
                elif args.action == "stop":
                    with lock(Path(cfg["state"]) / "data.lock", timeout=600):
                        disconnect(cfg)
                        status_write(cfg, phase="offline", usb=usb_state(cfg))
            except Exception as error:
                # Only the lock owner can replace the current status snapshot.
                status_write(cfg, phase="error", error=str(error))
                raise
        return 0
    except Exception as e:
        text = str(e)
        if args.action == "auto" and isinstance(e, StorageBusy):
            return 0
        print(text, file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
