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
Each run writes `<timestamp>_<serial>.txt` and `.json` to `/var/log/drivesanitizer/`.

Honest limit of the content check: a failed erase that left *encrypted or already-compressed* data in a
region the random fingerprint did not sample looks like random data and would pass as "verified".

## Tests

```
python3 -m unittest discover -s tests -v
```
Backend logic runs against canned `nvme`/`hdparm`/`lsblk` output and a fake `/proc` + `/sys`;
verification runs against real image files.

## What has and has not been verified

**Verified for real** (on Linux, nvme-cli 3.3, hdparm 9.x, sg3_utils, GTK 4):
- unit tests of the decision logic, protection logic and parsers (fake `/proc` + `/sys`)
- verification and a full erase job with real O_DIRECT I/O on a loop block device (dry-run is correctly
  reported FAILED, a real zero overwrite is reported proven-empty)
- GUI end to end in `--demo` mode (select, protected drive blocked, 3-second confirm, progress, result, report)
- protection logic against a real `/proc` + `/sys`: the disks holding `/` and system mounts and the disk the
  app runs from were blocked
- command-line flags exist in the installed tools: `nvme sanitize -a/-n/-p`, `nvme format -s/-l/--force`,
  all `hdparm --sanitize-*` / `--security-*` / `--yes-i-know-what-i-am-doing`, `sg_sanitize --crypto/--block/--quick`
- hdparm's real status strings (`SD0..SD3`, "Completed Without Error", "completed unsuccessfully")
- nvme-cli JSON key names `sanicap fna oacs flbas dlfeat sprog sstat` exist in nvme-cli 3.3

**NOT verified, hand-modelled until run on real drives:**
- the exact *shape* of `nvme sanitize-log -o json` (flat int vs. nested object vs. wrapped under the device
  name). The parser accepts all of those plus the plain-text output, and reports "unknown" (never success)
  if none match, but it has not seen a real drive's output
- `nvme id-ctrl / id-ns -o json` values on real hardware, `hdparm -I` on a real SATA drive
- every destructive command actually running: `nvme sanitize/format`, `hdparm --sanitize-* / --security-erase`,
  `sg_sanitize`, and the unmount / swapoff / dm release path
- the SCSI capability probe (`sg_opcodes --opcode=0x48 --sa=...`) output format

Run it on a spare NVMe, a spare SATA SSD and a USB device first, and read the saved report.
