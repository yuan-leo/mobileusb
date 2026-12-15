# Idle USB disconnect investigation

## Reproduced in software

In 2.1.0 (`80a31be`), an empty live mass-storage LUN caused `poll()` to
invoke the full synchronization path on every observation, **even with no
changed files**. This unloaded the gadget and presented it again. A host
that ejects at idle and re-ejects on insertion could see repeated removals
and insertions without any user action.

A controlled comparison used empty temporary directories, fake hardware
operations, and a host reporting ejected on each of 12 timer ticks:

| Observations | 2.1.0 | This branch |
| --- | ---: | ---: |
| Disconnects | 12 | 0 |
| Presentations | 12 | 0 |
| Probe, check, mount and unmount calls | 48 | 0 |

This demonstrates a code path, **not** that a specific printer issued the
eject or that this caused a physical reset. The timer interval starts after
the previous service finishes, so this is not a real-world elapsed-time test.
The Linux [mass-storage gadget documentation](https://docs.kernel.org/usb/mass-storage.html)
explains that eject closes the medium. It need not reset the USB connection.

## Other failure paths addressed

- Sync and USB control used independent queue files without one atomic gate.
  A queued presentation could be followed by an obsolete acknowledged detach.
  Both dashboard routes now take the controller lock and permit one command.
  CLI/service actions discard older browser commands. The controller rejects
  expired handoffs after waiting for storage and rechecks USB ownership.
- Recovery state now precedes detach and probing. A failed probe, read-only FAT
  check, verification or unmount cannot be bypassed with an unchecked Present.
  A directory-read error cannot masquerade as a deletion from incoming.
- A malformed request no longer poisons every subsequent poll. Unexpected
  directories at request paths are moved aside intact within the queue.
- The web process never reads live LUN files. Idle observations use a bounded
  wait and a scoped gadget lookup. An expired, interrupted or failed status
  read is not evidence that USB is safe to remove. The dashboard avoids
  overlapping requests. The five-minute direct-writer scan and USB heartbeat
  use timestamps under `/run/mobileusb`, not repeated microSD heartbeat writes.
- Regular polls do not change USB ownership. Explicit control actions and
  startup/shutdown still can. If kernel I/O itself stops responding, a timeout
  cannot repair the kernel, force a cache flush or guarantee process exit.

## Check without installing

From a checkout with Flask and Gunicorn available, on Linux:

```bash
MOBILEUSB_TESTING=1 PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 scripts/build_release.py --check
bash -n install.sh
node --check src/static/app.js
```

The standalone file can also be inspected without running the installer:

```bash
srcdir=$(mktemp -d)
bash mobileusb-upgrade.sh --extract "$srcdir"
cd "$srcdir"
MOBILEUSB_TESTING=1 PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The package is an **unreleased build**. The version file is unchanged to avoid
publishing a release; use the branch commit and installer SHA-256 to distinguish
it from the older 2.1.0 asset.

## Staged rollout and evidence

1. Keep the affected printer disconnected; never reproduce a crash during a
   print. Use a spare Pi/SD copy, a normal test computer and noncritical data.
   Preserve both the image (while offline) and incoming. The installer backs up
   programs and configuration only, and its initial sync changes data.
2. If available, inspect prior logs first. These are read-only checks on the Pi;
   replace `-b -1` with `-b` for the current boot. Previous boots may be absent
   on systems with volatile journals. Remove private names/paths before sharing.

   ```bash
   sudo journalctl --list-boots
   sudo journalctl -b -1 -u mobileusb.service -u mobileusb-refresh.service -u wireless-upload.service --no-pager -n 160
   sudo journalctl -b -1 -k --no-pager | grep -Ei 'dwc2|g_mass_storage|lun[0-9]|disconnect|reset|under.?voltage|throttl|oom|killed process|mmc|I/O error|FAT-fs|watchdog'
   ```

   Repeated unload/bind events near the failure support a connection-cycle
   hypothesis; a power, storage, kernel or memory fault requires separate
   investigation. Do not infer that a quiet log rules these out.
3. Only on the backed-up test setup, follow the README install procedure.
   Check the status page and service logs. Eject, leave the host idle beyond
   the previously observed failure window, and verify there is **no automatic
   reappearance**. Some hosts unmount without sending media eject; an unmount
   alone may still display as configured. The timer must not cycle either state.
4. Test one explicitly acknowledged sync with a disposable file. Expect one
   presentation and no retry. Verify the file, ejection, conflict handling,
   reboot behavior and stale-status behavior before considering normal use.
5. If any reset, power warning, I/O failure or recovery marker occurs, stop
   testing and keep the printer disconnected. Do not format or auto-repair.
   Inspect logs and preserve the offline image before recovery. Rollback
   instructions are in the README; a rollback is not a data restore and may
   reinstate the old automatic behavior.
