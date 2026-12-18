"""'This PC' for the certificate save picker: every volume of every drive, mount / safely remove.

Why this exists: on the rescue ISO the app runs as root through sudo without the live user's D-Bus
session, so GTK's file chooser has no gvfs volume monitor and no portal: it shows only filesystems
that are already mounted and cannot mount anything. This module lists volumes straight from lsblk and
mounts them with udisksctl (root may use udisks2 over the system bus), falling back to mount(8).

No GTK here. Every command goes through a Runner so tests inject canned output; nothing in the
tests ever mounts or unmounts a real drive.
"""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .model import human_size
from .util import Runner

LSBLK_COLS = "NAME,KNAME,PATH,TYPE,FSTYPE,LABEL,PARTLABEL,SIZE,MOUNTPOINTS,RM,RO,TRAN,MODEL,VENDOR,PKNAME,FSAVAIL"
DATA_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "vfat", "exfat", "ntfs", "ntfs3", "f2fs", "jfs",
           "reiserfs", "hfsplus", "nilfs2", "msdos", "fat"}
ENCRYPTED_FS = {"crypto_LUKS", "BitLocker", "bitlocker"}
READONLY_MEDIA_FS = {"iso9660", "udf", "squashfs", "erofs", "cramfs"}
MEMBER_FS = {"LVM2_member", "linux_raid_member", "zfs_member", "ddf_raid_member", "isw_raid_member",
             "VMFS_volume_member", "bcache"}
SKIP_PREFIXES = ("loop", "ram", "zram", "nbd")

_LOCK = threading.Lock()
_MOUNTED_BY_US: Dict[str, str] = {}    # device -> mount point, for volumes this app mounted


@dataclass
class Volume:
    path: str                      # /dev/sdb1
    kname: str
    disk: str                      # physical disk path (/dev/sdb)
    disk_kname: str
    fstype: str = ""
    label: str = ""
    partlabel: str = ""
    size: int = 0
    mountpoints: List[str] = field(default_factory=list)
    fsavail: Optional[int] = None
    ro: bool = False
    removable: bool = False
    transport: str = ""
    whole_disk: bool = False       # filesystem directly on the disk (no partition table)
    usable: bool = True            # a normal data filesystem that can be opened
    reason: str = ""               # why not usable / why disabled (shown in the picker)

    @property
    def name(self) -> str:
        return self.label or self.partlabel or ("Local disk" if not self.removable else "USB drive")

    @property
    def mounted(self) -> bool:
        return bool(self.mountpoints)

    @property
    def mountpoint(self) -> str:
        return self.mountpoints[0] if self.mountpoints else ""

    @property
    def state(self) -> str:
        return "mounted" if self.mounted else "not mounted"

    @property
    def summary(self) -> str:
        parts = [human_size(self.size), self.fstype or "no filesystem"]
        if self.mounted and self.fsavail is not None:
            parts.append(f"{human_size(self.fsavail)} free")
        return " · ".join(parts)

    @property
    def mounted_by_us(self) -> bool:
        with _LOCK:
            return self.path in _MOUNTED_BY_US


@dataclass
class Disk:
    path: str
    kname: str
    model: str = ""
    vendor: str = ""
    size: int = 0
    transport: str = ""
    removable: bool = False
    volumes: List[Volume] = field(default_factory=list)

    @property
    def title(self) -> str:
        v, m = (self.vendor or "").strip(), (self.model or "").strip()
        if v and v.upper() != "ATA" and not m.lower().startswith(v.lower()):
            return f"{v} {m}".strip()
        return m or v or self.kname

    @property
    def transport_label(self) -> str:
        t = (self.transport or "").lower()
        if self.kname.startswith("nvme") or t == "nvme":
            return "NVMe"
        return {"sata": "SATA", "ata": "SATA", "usb": "USB", "sas": "SAS", "scsi": "SCSI", "virtio": "Virtual",
                "mmc": "SD card"}.get(t, t.upper() or "Disk")


def _b(v) -> bool:
    return v in (True, 1, "1", "true", "True")


def _i(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _mountpoints(n: dict) -> List[str]:
    mps = n.get("mountpoints")
    if mps is None and n.get("mountpoint"):
        mps = [n.get("mountpoint")]
    return [m for m in (mps or []) if m]


def classify(fstype: str, ro: bool) -> Tuple[bool, str]:
    """(usable, reason) for a filesystem type."""
    fs = fstype or ""
    if fs in ENCRYPTED_FS:
        return False, "Encrypted – cannot be opened here"
    if fs == "swap":
        return False, "Swap space (no files)"
    if fs in READONLY_MEDIA_FS:
        return False, "Read-only medium (CD/DVD image or live system)"
    if fs in MEMBER_FS:
        return False, "Part of an LVM / RAID set"
    if not fs:
        return False, "No filesystem (empty or unknown)"
    if fs not in DATA_FS:
        return False, f"Unsupported filesystem ({fs})"
    if ro:
        return False, "Write-protected device"
    return True, ""


def parse_lsblk(text: str) -> List[Disk]:
    try:
        nodes = json.loads(text).get("blockdevices", [])
    except (ValueError, AttributeError):
        return []
    disks: List[Disk] = []
    for n in nodes:
        path = n.get("path") or n.get("name") or ""
        kname = os.path.basename(n.get("kname") or path)
        typ = n.get("type") or ""
        if kname.startswith(SKIP_PREFIXES) or typ in ("loop", "rom") or _i(n.get("size")) <= 0:
            continue
        d = Disk(path=path, kname=kname, model=(n.get("model") or "").strip(), vendor=(n.get("vendor") or "").strip(),
                 size=_i(n.get("size")), transport=(n.get("tran") or "").lower(), removable=_b(n.get("rm")))
        ro_disk = _b(n.get("ro"))

        def add(node: dict, whole: bool = False) -> None:
            vp = node.get("path") or node.get("name") or ""
            fs = node.get("fstype") or ""
            ro = ro_disk or _b(node.get("ro"))
            ok, why = classify(fs, ro)
            d.volumes.append(Volume(
                path=vp, kname=os.path.basename(node.get("kname") or vp), disk=d.path, disk_kname=d.kname,
                fstype=fs, label=(node.get("label") or "").strip(), partlabel=(node.get("partlabel") or "").strip(),
                size=_i(node.get("size")), mountpoints=_mountpoints(node),
                fsavail=_i(node.get("fsavail")) if node.get("fsavail") is not None else None,
                ro=ro, removable=d.removable or d.transport == "usb", transport=d.transport,
                whole_disk=whole, usable=ok, reason=why))

        def walk(node: dict) -> None:
            for ch in node.get("children") or []:
                t = ch.get("type") or ""
                if t == "part" or t in ("crypt", "lvm", "dm") or t.startswith("raid") or t == "md":
                    if ch.get("fstype") or t == "part":
                        add(ch)
                walk(ch)
        if n.get("fstype"):
            add(n, whole=True)
        walk(n)
        disks.append(d)
    return disks


def list_volumes(runner: Runner) -> List[Disk]:
    r = runner.run(["lsblk", "-J", "-b", "-p", "-o", LSBLK_COLS])
    if not r.ok:
        raise RuntimeError("lsblk failed: " + (r.err or r.out).strip()[:200])
    return parse_lsblk(r.out)


def apply_blocked(disks: List[Disk], blocked: Dict[str, str],
                  check_mounted: Optional[Callable[[str], Optional[str]]] = None) -> None:
    """Disable volumes certificates must not go to: disk being erased / erased this session /
    protected boot medium (``blocked`` by disk kname), and volumes mounted somewhere the final
    location check refuses (e.g. the running system)."""
    for d in disks:
        why_disk = blocked.get(d.kname, "")
        for v in d.volumes:
            if not v.usable:
                continue
            if why_disk:
                v.usable, v.reason = False, f"This drive {why_disk}."
            elif v.mounted and check_mounted is not None:
                err = check_mounted(v.mountpoint)
                if err:
                    v.usable, v.reason = False, err


# ---------------------------------------------------------------------------
@dataclass
class MountResult:
    ok: bool
    mountpoint: str = ""
    readonly: bool = False
    message: str = ""
    by_us: bool = False


_MOUNTED_RE = re.compile(r"Mounted\s+(\S+)\s+at\s+(.+?)\.?\s*$", re.M)


def parse_udisks_mount(out: str) -> str:
    m = _MOUNTED_RE.search(out or "")
    return m.group(2).strip() if m else ""


def safe_name(label: str, fallback: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", label or "").strip("._-")
    return s[:48] or fallback


def udisks_mount_cmd(dev: str) -> List[str]:
    return ["udisksctl", "mount", "-b", dev, "--no-user-interaction"]


def is_readonly_mount(runner: Runner, mountpoint: str) -> bool:
    r = runner.run(["findmnt", "-n", "-o", "OPTIONS", "--mountpoint", mountpoint])
    opts = set((r.out or "").strip().split(","))
    return r.ok and "ro" in opts


def _ntfs_hint(err: str) -> str:
    low = err.lower()
    if any(k in low for k in ("unclean", "hibernat", "dirty", "fast restart", "fast startup", "windows cache")):
        return (" Windows left this NTFS volume in a hibernated / \"fast startup\" state. Start Windows and "
                "shut it down completely (hold Shift while clicking Shut down), or disable Fast Startup.")
    return ""


def mount(runner: Runner, vol: Volume, mnt_base: str = "/mnt") -> MountResult:
    """Mount a volume read-write: udisksctl first (mounts under /run/media/root/<label>), then
    mount(8) into <mnt_base>/<label>. Never asks for read-only; reports it if that is all we get."""
    if vol.mounted:
        return MountResult(True, vol.mountpoint, False, "already mounted", by_us=False)
    errors: List[str] = []
    mp = ""
    r = runner.run(udisks_mount_cmd(vol.path), timeout=60)
    if r.ok:
        mp = parse_udisks_mount(r.out)
        if not mp:
            errors.append(f"udisksctl did not say where it mounted {vol.path}: {r.out.strip()[:200]}")
    else:
        errors.append(("udisksctl: " + (r.err or r.out).strip()[:300]) if r.rc != 127 else "udisksctl is not installed")
    by_fallback = False
    if not mp:
        target = os.path.join(mnt_base, safe_name(vol.label or vol.partlabel, vol.kname))
        made = False
        try:
            if not os.path.isdir(target):
                os.makedirs(target)
                made = True
            r2 = runner.run(["mount", vol.path, target], timeout=60)
            if r2.ok:
                mp, by_fallback = target, True
            else:
                errors.append("mount: " + (r2.err or r2.out).strip()[:300])
        except OSError as e:
            errors.append(f"mount: cannot create {target}: {e}")
        if not mp and made:
            try:
                os.rmdir(target)
            except OSError:
                pass
    if not mp:
        text = "; ".join(errors)
        hint = _ntfs_hint(text) if vol.fstype.startswith("ntfs") else ""
        return MountResult(False, "", False, f"{vol.path} could not be opened. {text}{hint}")
    with _LOCK:
        _MOUNTED_BY_US[vol.path] = mp
    ro = is_readonly_mount(runner, mp)
    if ro:
        hint = _ntfs_hint(" ".join(errors) + " dirty") if vol.fstype.startswith("ntfs") else ""
        return MountResult(True, mp, True,
                           f"{vol.name} could only be opened read-only, so certificates cannot be saved on it."
                           + (hint or " The filesystem may need checking, or the device is write-protected."),
                           by_us=True)
    return MountResult(True, mp, False, f"Opened {vol.name} at {mp}" + (" (mount)" if by_fallback else ""),
                       by_us=True)


@dataclass
class RemoveResult:
    ok: bool
    message: str
    powered_off: bool = False


def safely_remove(runner: Runner, vol: Volume, mountpoint: str, power_off: bool = True,
                  mounted_here: Optional[bool] = None) -> RemoveResult:
    """sync, unmount (udisksctl, then umount), and power off a USB disk if it was mounted for this
    save (by this app, or by the file chooser while it was open: ``mounted_here``)."""
    runner.run(["sync"], timeout=120)
    with _LOCK:
        ours = _MOUNTED_BY_US.get(vol.path, "")
    here = bool(ours) if mounted_here is None else mounted_here
    r = runner.run(["udisksctl", "unmount", "-b", vol.path, "--no-user-interaction"], timeout=60)
    if not r.ok:
        r2 = runner.run(["umount", mountpoint or vol.path], timeout=60)
        if not r2.ok:
            err = (r2.err or r2.out or r.err or r.out).strip()[:300]
            busy = " A program (maybe a terminal or the Files app) still uses it; close it and try again." \
                if "busy" in err.lower() else ""
            return RemoveResult(False, f"{vol.name} could not be unmounted: {err}.{busy}")
    if ours and not ours.startswith("/run/media/"):
        try:
            os.rmdir(ours)                     # the folder our fallback mount(8) created
        except OSError:
            pass
    with _LOCK:
        _MOUNTED_BY_US.pop(vol.path, None)
    # other partitions of the same drive still open (e.g. a two-partition Ventoy stick)?
    try:
        others = [v for d in list_volumes(runner) if d.path == vol.disk for v in d.volumes
                  if v.path != vol.path and v.mounted]
        known = True
    except Exception:                          # noqa: BLE001 - cannot tell: do not switch the drive off
        others, known = [], False
    if others:
        names = ", ".join(f"{v.name} ({v.mountpoint})" for v in others)
        return RemoveResult(True, f"{vol.name} is unmounted, but other parts of this drive are still open: "
                                  f"{names}. Do not unplug it yet.")
    off = False
    if power_off and here and known and (vol.removable or vol.transport == "usb"):
        off = runner.run(["udisksctl", "power-off", "-b", vol.disk, "--no-user-interaction"], timeout=60).ok
    return RemoveResult(True, f"You can remove {vol.name} now.", off)


def volume_for_folder(disks: List[Disk], folder: str) -> Optional[Volume]:
    """The mounted volume a folder lives on (longest matching mount point)."""
    real = os.path.realpath(folder)
    best: Optional[Volume] = None
    for d in disks:
        for v in d.volumes:
            for mp in v.mountpoints:
                if real == mp or real.startswith(mp.rstrip("/") + "/"):
                    if best is None or len(mp) > len(best.mountpoint):
                        best = v
    return best


def forget_mounts_for_tests() -> None:
    with _LOCK:
        _MOUNTED_BY_US.clear()
