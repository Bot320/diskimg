# DriveSanitizer

GTK4 application that securely erases NVMe, SATA, SAS and USB drives, picks the best
method automatically, refuses to touch the disk it is running from, and verifies the result.

Only the app. No distro, no desktop. Drop the `drivesanitizer/` package into your ISO.

## Install layout and run

Copy this folder into the ISO, e.g. to `/opt/drivesanitizer/`, so that you have
`/opt/drivesanitizer/bin/drivesanitizer` (the launcher) next to `/opt/drivesanitizer/drivesanitizer/` (the package).
The launcher puts its own folder on `sys.path`, so it works from any directory and under `pkexec`.
(Alternatively install the package into site-packages and run `python3 -m drivesanitizer`.)

```
sudo /opt/drivesanitizer/bin/drivesanitizer                 # GUI (needs root; a live ISO is usually root already)
/opt/drivesanitizer/bin/drivesanitizer --demo               # GUI with 5 FAKE drives, touches nothing
sudo /opt/drivesanitizer/bin/drivesanitizer --dry-run       # real drives inspected, destructive commands only logged
sudo /opt/drivesanitizer/bin/drivesanitizer --list [--json] # headless: what was detected / what would be chosen
```
There is deliberately no command-line erase; erasing (also of several drives) is GUI only.
`drivesanitizer.desktop` is a starter entry; fix the path in `Exec=` (no shell expansion happens there).

**Reports** go to `/var/log/drivesanitizer/` by default. On a live ISO that is RAM and disappears at reboot:
pass `--report-dir /path/on/persistent/storage` (or set `DRIVESANITIZER_REPORT_DIR`) if you want to keep them.

## Dependencies for the ISO

| Debian/Ubuntu | Arch |
|---|---|
| `python3 python3-gi gir1.2-gtk-4.0` | `python python-gobject gtk4` |
| `nvme-cli hdparm sg3-utils` | `nvme-cli hdparm sg3_utils` |
| `util-linux` (lsblk, blockdev, wipefs, rtcwake, umount) `dmsetup mdadm` | same |

No libadwaita, no icon theme, no pip packages. Python >= 3.8.

## How a method is chosen (first supported one is preselected)

| Drive | Order |
|---|---|
| NVMe | Sanitize *crypto erase* > Sanitize *block erase* > Format SES=2 > Format SES=1 |
| SATA | Sanitize *crypto scramble* > Sanitize *block erase* > Security Erase enhanced > Security Erase |
| SAS / USB bridge with SCSI SANITIZE | Sanitize crypto > Sanitize block |
| Rotating disk, nothing better | Software zero overwrite |

Hidden under "Show all methods (advanced)": Sanitize *overwrite*, and, for SSDs, software overwrite.
A software overwrite is **never** selected automatically for an SSD (it cannot reach over-provisioned
flash). A frozen or locked drive is never silently downgraded; the UI offers **Unfreeze** (suspend 6 s).

## The drive list

Drives are grouped by how they are connected, always in this order: **NVMe**, **SATA**, **Other**
(SAS/SCSI, virtio, anything else; only shown when present), **USB**. Empty groups are hidden. Inside a
group drives are sorted by device name in natural order (`nvme2n1` before `nvme10n1`, `sdz` before
`sdaa`), protected drives last. The group headers are not rows: they cannot be selected or ticked.

## Erasing several drives at once (batch)

Every drive row has a tick box. It can only be ticked when the drive is *ready* (it has a recommended
method), or when you clicked the drive and deliberately picked a method for a drive without a
recommendation (e.g. the software overwrite for a USB SSD). Protected, read-only, frozen, locked and
busy-sanitizing drives cannot be ticked; the tooltip says why. The method picked in the detail pane is
remembered per device while the app runs, and ticks survive the 5-second refresh (a drive that
disappears or becomes protected is unticked). **Select all ready**, the per-group **Select ready**
and **Select none** sit above the list.

The bar at the bottom holds the options for every erase (verify, zero-fill, thorough check), also for
the single **Erase drive...** button, and the batch mode:

* **Run at the same time** (default): one worker per drive. The *safety-check* stage of each job
  (fresh drive discovery, protection re-check, umount / swapoff / dmsetup remove / mdadm --stop) still
  runs strictly one job after another, so the second job sees the system after the first one released
  shared mounts / RAID / dm devices. While a job re-checks, it only sends probe commands
  (`hdparm -I`, `nvme id-ctrl`, ...) to the drives its own command erases, never to a drive another job
  is erasing. Namespaces of the same NVMe controller never run at the same time.
* **One drive at a time**: same, strictly sequential, in list order.

**Erase N selected drives...** opens a confirmation with a table of every drive (name, serial, size,
device, method, expected time), the usual warnings and things that will be released, a red box for
every device that is erased *in addition* to what you ticked, and, for two or more drives, a field
where you have to type the number of drives. Erase unlocks after 3 seconds with *Cancel* focused, as for
a single drive (one ticked drive gets exactly the single-drive confirmation).

**Overlaps.** An NVMe Sanitize erases every namespace of the controller (`method.affects`). The batch is
planned in list order and the first drive wins:
* a ticked drive that an earlier drive's command already erases gets no job of its own; it is shown as
  *covered by /dev/...* and its result is taken from that job's verification of this device;
* a drive whose own command would also erase a drive another job already handles (a different method on
  the same device) is **not erased** in this batch and the confirmation says so in red;
* a device erased by a command but not ticked is listed in the red box (and in the batch report).

The progress page has one card per drive (method on the right of the title, step, progress, message,
its own *Cancel*), an "x of N finished" counter and **Cancel all**. A hardware erase that is already
running inside a drive cannot be interrupted: *Cancel all* stops everything else, queued drives never
start, and the page says which drives keep running. One failing drive never stops the others. The window
cannot be closed, and Refresh / Unfreeze are disabled, while any job runs.

The result page shows a summary (e.g. "3 of 4 verified, 1 failed") and one expandable row per drive,
failures first, with the same details as a single erase.

**Erased earlier in this session.** Drives that were erased successfully while the app is running get
a green *ERASED hh:mm* chip (grey *ERASED, NOT VERIFIED* when read-back verification was skipped), an
"Erased earlier in this session" box with time, method, result and report path, and a non-blocking
"already erased" line in the confirmation; they can still be erased again. This is kept in RAM only
(never written to disk, gone when the app exits). Drives are recognized by WWN, else serial + model +
size, else device path + model + size (then only while the path stays the same). The info is dropped as
soon as the drive shows a partition or filesystem again or its model/size changed, and when a later
erase of it fails. Dry runs are never recorded; demo runs are, marked "DEMO". Failed, inconclusive and
cancelled jobs are never recorded; a drive that another drive's command erased counts with its own
verdict.

## Source-disk protection (cannot be overridden in the UI)

A disk is blocked if it is behind any of: `/`, `/usr`, `/boot`, `/home`, the live medium
(`/run/live`, `/lib/live`, `/run/archiso`, `/cdrom`, ...), a loop-mounted image (squashfs root ->
loop -> file -> disk), LVM / dm-crypt / md stacks beneath those, swap files, the directory the app and
Python run from, or any device named on the kernel command line (`root=`, `live-media=`,
`archisodevice=`, `archisolabel=`, UUID/LABEL/PARTUUID forms). NVMe sanitize hits **every namespace** of a
controller, so if any namespace is protected the sanitize methods are removed for its siblings.

The check runs again inside the erase job right before the first command, by device, serial and size.

For a stick you boot from with `toram` (so nothing is mounted), tell the app explicitly:
`--protect /dev/sdX`, `--protect serial:XXXX`, `--protect label:MYISO`, `$DRIVESANITIZER_PROTECT`, or
`/etc/drivesanitizer/protected.conf` (one entry per line). Installer-looking media (iso9660 / "live" labels)
also triggers a warning in the confirmation dialog.

Other mounts, swap, dm and md users of the target are released automatically (umount / swapoff /
dmsetup remove / mdadm --stop). Confirmation is a 3-second wait with *Cancel* focused.

## Verification: what it proves, and what it cannot

Read-back can only look at addressable sectors. Hidden flash can only be attested by the drive's own
report. So the result is one of four precisely worded levels; the app never claims "100 %".

| Result | Meaning |
|---|---|
| **proven-empty** | Every addressable sector was read back (O_DIRECT, page cache bypassed) and every chunk is one repeated byte. No user data can be there. |
| **verified** | Every sector read; content is high-entropy / pattern fill (normal after crypto erase). None of up to 2048 data-bearing blocks hashed *before* the erase survived (a failed erase would return identical data), and no block looks like old data. Tick *zero-fill* to turn this into proven-empty. |
| **inconclusive** | Some sectors were unreadable. |
| **failed** | Old data found, or the drive did not confirm completion (NVMe SSTAT / ATA sanitize status / command result). |

Also checked: the drive's own completion report and leftover filesystem/partition signatures (`wipefs`).
Each run writes `<timestamp>_<device>_<serial>.txt` and `.json` to `/var/log/drivesanitizer/` (a name
that already exists, e.g. two USB bridges reporting the same serial, gets `-2`, `-3`, ...; reports are
never overwritten). A batch of two or more drives also writes `batch_<UTC timestamp>.txt` / `.json`:
every drive with result level, headline, method, serial and its own report file, plus errors, drives that
were covered by another drive's command or not run, and devices erased although not ticked.

Honest limit of the content check: a failed erase that left *encrypted or already-compressed* data in a
region the random fingerprint did not sample looks like random data and would pass as "verified".

## Tests

```
python3 -m unittest discover -s tests -v
```
Backend logic runs against canned `nvme`/`hdparm`/`lsblk` output and a fake `/proc` + `/sys`;
verification runs against real image files.
`tests/test_gui_batch.py` drives the GUI headless in `--demo` mode through `gtk4-broadwayd` (it skips
itself when that or PyGObject is missing); run it on its own with `python3 tests/test_gui_batch.py -v`.

## What has and has not been verified

**Verified for real** (on Linux, nvme-cli 3.3, hdparm 9.x, sg3_utils, GTK 4):
- unit tests of the decision logic, protection logic and parsers (fake `/proc` + `/sys`)
- verification and a full erase job with real O_DIRECT I/O on a loop block device (dry-run is correctly
  reported FAILED, a real zero overwrite is reported proven-empty)
- GUI end to end in `--demo` mode (select, protected drive blocked, 3-second confirm, progress, result, report)
- batch erase in `--demo` mode under GTK Broadway (`tests/test_gui_batch.py`): grouping, tick boxes,
  typed count, three drives at once, one at a time with *Cancel all*, result rows, batch report
- batch backend with stub jobs, the real prepare stage against the fake machine, and a dry-run batch with
  real read-back verification of two image files at once
- protection logic against a real `/proc` + `/sys`: the disks holding `/` and system mounts and the disk the
  app runs from were blocked
- command-line flags exist in the installed tools: `nvme sanitize -a/-n/-p`, `nvme format -s/-l/--force`,
  all `hdparm --sanitize-*` / `--security-*` / `--yes-i-know-what-i-am-doing`, `sg_sanitize --crypto/--block/--quick`
- hdparm's real status strings (`SD0..SD3`, "Completed Without Error", "completed unsuccessfully")
- nvme-cli JSON key names `sanicap fna oacs flbas dlfeat sprog sstat` exist in nvme-cli 3.3

**NOT verified, hand-modelled until run on real drives:**
- batch erase on real hardware: several real erase commands at the same time, the serialized release of
  shared mounts / md / dm across jobs, and two namespaces of one NVMe controller in one batch
- the exact *shape* of `nvme sanitize-log -o json` (flat int vs. nested object vs. wrapped under the device
  name). The parser accepts all of those plus the plain-text output, and reports "unknown" (never success)
  if none match, but it has not seen a real drive's output
- `nvme id-ctrl / id-ns -o json` values on real hardware, `hdparm -I` on a real SATA drive
- every destructive command actually running: `nvme sanitize/format`, `hdparm --sanitize-* / --security-erase`,
  `sg_sanitize`, and the unmount / swapoff / dm release path
- the SCSI capability probe (`sg_opcodes --opcode=0x48 --sa=...`) output format

Run it on a spare NVMe, a spare SATA SSD and a USB device first, and read the saved report.
