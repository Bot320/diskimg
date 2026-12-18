"""Fake machine for ``--demo`` and for the tests.

Six pretend drives and a pretend /proc + /sys tree, so the GUI and the whole
decision logic can be exercised without touching a single real disk.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from typing import Tuple

from .eraser import Job
from .protect import Env
from .util import CmdResult, MockRunner
from . import verify

GB = 1000 ** 3

LSBLK = {"blockdevices": [
    {"name": "/dev/nvme0n1", "kname": "/dev/nvme0n1", "path": "/dev/nvme0n1", "type": "disk",
     "size": 2000 * GB, "model": "Samsung SSD 990 PRO 2TB", "vendor": None, "serial": "S7KHNJ0X123456A",
     "tran": "nvme", "rota": False, "rm": False, "ro": False, "maj:min": "259:0", "fstype": None,
     "label": None, "log-sec": 512, "wwn": "eui.0025385b21404321",
     "children": [{"name": "/dev/nvme0n1p1", "kname": "/dev/nvme0n1p1", "path": "/dev/nvme0n1p1",
                   "type": "part", "size": 2000 * GB, "fstype": "ntfs", "label": "Games"}]},
    {"name": "/dev/sda", "kname": "/dev/sda", "path": "/dev/sda", "type": "disk", "size": 1000 * GB,
     "model": "CT1000MX500SSD1", "vendor": "ATA", "serial": "2145E5A1B2C3", "tran": "sata",
     "rota": False, "rm": False, "ro": False, "maj:min": "8:0", "log-sec": 512, "wwn": "0x500a0751e5a1b2c3",
     "children": [{"name": "/dev/sda1", "kname": "/dev/sda1", "path": "/dev/sda1", "type": "part",
                   "size": 1000 * GB, "fstype": "ext4", "label": "backup"}]},
    {"name": "/dev/sdb", "kname": "/dev/sdb", "path": "/dev/sdb", "type": "disk", "size": 1000 * GB,
     "model": "WDC WD10EZEX-08WN4A0", "vendor": "ATA", "serial": "WD-WCC6Y1234567", "tran": "sata",
     "rota": True, "rm": False, "ro": False, "maj:min": "8:16", "log-sec": 512, "wwn": "0x50014ee2b1234567"},
    {"name": "/dev/sde", "kname": "/dev/sde", "path": "/dev/sde", "type": "disk", "size": 2000 * GB,
     "model": "ST2000DM008-2FR102", "vendor": "ATA", "serial": "ZFL1ABCD", "tran": "sata",
     "rota": True, "rm": False, "ro": False, "maj:min": "8:64", "log-sec": 512, "wwn": "0x5000c500a1b2c3d4"},
    {"name": "/dev/sdc", "kname": "/dev/sdc", "path": "/dev/sdc", "type": "disk", "size": 32 * GB,
     "model": "Ultra Fit", "vendor": "SanDisk", "serial": "4C530001234567890123", "tran": "usb",
     "rota": False, "rm": True, "ro": False, "maj:min": "8:32", "log-sec": 512,
     "children": [{"name": "/dev/sdc1", "kname": "/dev/sdc1", "path": "/dev/sdc1", "type": "part",
                   "size": 32 * GB, "fstype": "vfat", "label": "LIVE-ISO"}]},
    {"name": "/dev/sdd", "kname": "/dev/sdd", "path": "/dev/sdd", "type": "disk", "size": 500 * GB,
     "model": "Portable SSD T7", "vendor": "Samsung", "serial": "S5SSNJ0T000111", "tran": "usb",
     "rota": False, "rm": False, "ro": False, "maj:min": "8:48", "log-sec": 512},
]}

HDPARM_SSD = """
/dev/sda:

ATA device, with non-removable media
\tModel Number:       CT1000MX500SSD1
\tSerial Number:      2145E5A1B2C3
\tFirmware Revision:  M3CR033
Configuration:
\tLogical  Sector size:                   512 bytes
\tNominal Media Rotation Rate: Solid State Device
Commands/features:
\tEnabled\tSupported:
\t   *\tSMART feature set
\t    \tSecurity Mode feature set
\t   *\tData Set Management TRIM supported (limit 8 blocks)
\t   *\tSANITIZE feature set
\t   *\tCRYPTO_SCRAMBLE_EXT command
\t   *\tBLOCK_ERASE_EXT command
\t   *\tSANITIZE_ANTIFREEZE_LOCK_EXT command
Security:
\tMaster password revision code = 65534
\t\tsupported
\tnot\tenabled
\tnot\tlocked
\tnot\tfrozen
\tnot\texpired: security count
\t\tsupported: enhanced erase
\t4min for SECURITY ERASE UNIT. 8min for ENHANCED SECURITY ERASE UNIT.
Logical Unit WWN Device Identifier: 500a0751e5a1b2c3
Checksum: correct
"""

HDPARM_HDD_FROZEN = """
/dev/sdb:

ATA device, with non-removable media
\tModel Number:       WDC WD10EZEX-08WN4A0
\tSerial Number:      WD-WCC6Y1234567
\tNominal Media Rotation Rate: 7200
Commands/features:
\tEnabled\tSupported:
\t    \tSecurity Mode feature set
Security:
\tMaster password revision code = 65534
\t\tsupported
\tnot\tenabled
\tnot\tlocked
\t\tfrozen
\tnot\texpired: security count
\t\tsupported: enhanced erase
\t168min for SECURITY ERASE UNIT. 168min for ENHANCED SECURITY ERASE UNIT.
Checksum: correct
"""

HDPARM_HDD_READY = """
/dev/sde:

ATA device, with non-removable media
\tModel Number:       ST2000DM008-2FR102
\tSerial Number:      ZFL1ABCD
\tFirmware Revision:  0001
\tNominal Media Rotation Rate: 7200
Commands/features:
\tEnabled\tSupported:
\t    \tSecurity Mode feature set
Security:
\tMaster password revision code = 65534
\t\tsupported
\tnot\tenabled
\tnot\tlocked
\tnot\tfrozen
\tnot\texpired: security count
\t\tsupported: enhanced erase
\t214min for SECURITY ERASE UNIT. 214min for ENHANCED SECURITY ERASE UNIT.
Checksum: correct
"""

NVME_ID_CTRL = {"vid": 5197, "mn": "Samsung SSD 990 PRO 2TB", "sn": "S7KHNJ0X123456A", "fr": "4B2QJXD7",
                "oacs": 0x17, "sanicap": 0x3, "fna": 0x4, "nn": 1}
NVME_ID_NS = {"nsze": 3907029168, "flbas": 0, "dlfeat": 9}
NVME_SANLOG = {"sprog": 65535, "sstat": 0x101, "scdw10": 0, "eto": 4294967295, "etbe": 120, "etce": 8}

MOUNTINFO = (
    "24 1 0:21 / / rw - ext4 /dev/sdz9 rw\n"
    "40 24 8:33 / /run/live/medium ro - vfat /dev/sdc1 ro\n"
    "41 24 0:5 / /dev tmpfs devtmpfs rw\n"
    "42 24 259:1 / /mnt/games rw - ntfs /dev/nvme0n1p1 rw\n")


def build_fake_root(tmp: str) -> str:
    """Create a miniature /proc and /sys under ``tmp`` that matches the demo drives."""
    def w(rel: str, text: str) -> None:
        p = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    def block(disk: str, part: str = "", devno: str = "") -> None:
        base = f"sys/devices/pci0/block/{disk}"
        os.makedirs(os.path.join(tmp, base, part), exist_ok=True) if part else os.makedirs(
            os.path.join(tmp, base), exist_ok=True)
        os.makedirs(os.path.join(tmp, "sys/class/block"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "sys/dev/block"), exist_ok=True)
        name = part or disk
        target = f"../../devices/pci0/block/{disk}" + (f"/{part}" if part else "")
        link = os.path.join(tmp, "sys/class/block", name)
        if not os.path.lexists(link):
            os.symlink(target, link)
        if part:
            w(f"{base}/{part}/partition", "1\n")
        if devno:
            dl = os.path.join(tmp, "sys/dev/block", devno)
            if not os.path.lexists(dl):
                os.symlink(f"../../devices/pci0/block/{disk}" + (f"/{part}" if part else ""), dl)

    for disk in ("nvme0n1", "sda", "sdb", "sdc", "sdd", "sde", "sdz"):
        block(disk)
    block("sdc", "sdc1", "8:33")
    block("sdz", "sdz9", "8:249")
    block("nvme0n1", "nvme0n1p1", "259:1")
    block("sda", "sda1", "8:1")
    w("proc/self/mountinfo", MOUNTINFO)
    w("proc/swaps", "Filename\tType\tSize\tUsed\tPriority\n")
    w("proc/cmdline", "BOOT_IMAGE=/vmlinuz boot=live quiet\n")
    return tmp


def build() -> Tuple[Env, MockRunner, str]:
    tmp = tempfile.mkdtemp(prefix="drivesanitizer-demo-")
    build_fake_root(tmp)
    r = MockRunner()
    r.add("lsblk", json.dumps(LSBLK))
    r.add("hdparm -I /dev/sda", HDPARM_SSD)
    r.add("hdparm -I /dev/sdb", HDPARM_HDD_FROZEN)
    r.add("hdparm -I /dev/sde", HDPARM_HDD_READY)
    r.add("hdparm --sanitize-status /dev/sda",
          "\n/dev/sda:\nSanitize status:\n    State:    SD0 Sanitize Idle\n    "
          "Last Sanitize Operation Completed Without Error\n")
    r.add("nvme id-ctrl /dev/nvme0", json.dumps(NVME_ID_CTRL))
    r.add("nvme id-ns /dev/nvme0n1", json.dumps(NVME_ID_NS))
    r.add("nvme sanitize-log /dev/nvme0", json.dumps(NVME_SANLOG))
    r.add("hdparm -I", "", rc=5, err="HDIO_DRIVE_CMD failed")        # USB bridges: no ATA passthrough
    r.add("sg_opcodes", "", rc=2, err="invalid opcode")
    env = Env(root=tmp, runner=r, own_paths=[])
    _add_volume_fakes(env, r)
    return env, r, tmp


# -- 'This PC' picker in demo mode: a fake USB stick that "mounts" into the demo's temp folder ----------
_DEMO_MOUNTS: dict = {}          # env.root -> {device: mount point}


def media_root(env: Env) -> str:
    return os.path.join(env.root, "demo-media")


def is_demo_media(env: Env, folder: str) -> bool:
    root = os.path.realpath(media_root(env))
    return os.path.realpath(folder).startswith(root + "/")


def demo_mountinfo(env: Env) -> str:
    lines = ["22 1 0:21 / / rw - overlay airootfs rw"]
    for i, (dev, mp) in enumerate(sorted(_DEMO_MOUNTS.get(env.root, {}).items())):
        lines.append(f"{90 + i} 22 8:{81 + i} / {mp} rw,relatime - vfat {dev} rw")
    return "\n".join(lines) + "\n"


def _volume_lsblk(env: Env) -> str:
    m = _DEMO_MOUNTS.get(env.root, {})

    def mp(dev, default=None):
        return [m[dev]] if dev in m else ([default] if default else [])
    devs = [
        {"name": "/dev/nvme0n1", "kname": "/dev/nvme0n1", "path": "/dev/nvme0n1", "type": "disk", "size": 2000 * GB,
         "model": "Samsung SSD 990 PRO 2TB", "tran": "nvme", "rm": False, "ro": False, "mountpoints": [None],
         "children": [{"name": "/dev/nvme0n1p1", "kname": "/dev/nvme0n1p1", "path": "/dev/nvme0n1p1",
                       "type": "part", "fstype": "ntfs", "label": "Games", "size": 2000 * GB,
                       "mountpoints": ["/mnt/games"], "fsavail": 300 * GB}]},
        {"name": "/dev/sdc", "kname": "/dev/sdc", "path": "/dev/sdc", "type": "disk", "size": 32 * GB,
         "model": "Ultra Fit", "vendor": "SanDisk", "tran": "usb", "rm": True, "ro": False, "mountpoints": [None],
         "children": [{"name": "/dev/sdc1", "kname": "/dev/sdc1", "path": "/dev/sdc1", "type": "part",
                       "fstype": "vfat", "label": "LIVE-ISO", "size": 32 * GB, "mountpoints": ["/run/live/medium"]}]},
        {"name": "/dev/sdf", "kname": "/dev/sdf", "path": "/dev/sdf", "type": "disk", "size": 16 * GB,
         "model": "DataTraveler", "vendor": "Kingston", "tran": "usb", "rm": True, "ro": False, "mountpoints": [None],
         "children": [{"name": "/dev/sdf1", "kname": "/dev/sdf1", "path": "/dev/sdf1", "type": "part",
                       "fstype": "vfat", "label": "DEMO-STICK", "size": 16 * GB, "mountpoints": mp("/dev/sdf1"),
                       "fsavail": 15 * GB if "/dev/sdf1" in m else None}]},
        {"name": "/dev/sdg", "kname": "/dev/sdg", "path": "/dev/sdg", "type": "disk", "size": 64 * GB,
         "model": "Extreme", "vendor": "SanDisk", "tran": "usb", "rm": True, "ro": False, "mountpoints": [None],
         "children": [{"name": "/dev/sdg1", "kname": "/dev/sdg1", "path": "/dev/sdg1", "type": "part",
                       "fstype": "crypto_LUKS", "size": 64 * GB, "mountpoints": [None]}]},
    ]
    return json.dumps({"blockdevices": devs})


def _add_volume_fakes(env: Env, r: MockRunner) -> None:
    from . import volumes
    os.makedirs(media_root(env), exist_ok=True)
    mounts = _DEMO_MOUNTS.setdefault(env.root, {})

    def mount(argv):
        dev = argv[3]
        label = {"/dev/sdf1": "DEMO-STICK"}.get(dev)
        if label is None:
            return CmdResult(argv, 1, "", f"Error mounting {dev}: demo: this volume cannot be opened")
        target = os.path.join(media_root(env), label)
        os.makedirs(target, exist_ok=True)
        mounts[dev] = target
        return CmdResult(argv, 0, f"Mounted {dev} at {target}\n", "")

    def unmount(argv):
        mounts.pop(argv[3], None)
        return CmdResult(argv, 0, f"Unmounted {argv[3]}.\n", "")
    # inserted first: the volume listing uses other lsblk columns than drive discovery
    r.table.insert(0, ("lsblk -J -b -p -o " + volumes.LSBLK_COLS,
                       lambda argv: CmdResult(argv, 0, _volume_lsblk(env), "")))
    r.add_fn("udisksctl mount -b", mount)
    r.add_fn("udisksctl unmount -b", unmount)
    r.add("udisksctl power-off", "")
    r.add("findmnt -n -o OPTIONS", "rw,relatime\n")
    r.add("sync", "")


_WIPE_LOCK = threading.Lock()


def pretend_wiped(env: Env, runner: MockRunner, path: str) -> None:
    """Make the FAKE machine look as if ``path`` had been erased: drop its partitions from the canned
    lsblk output and its mounts from the fake mountinfo. Only the demo's temp dir and in-memory mock
    are changed (the module-level LSBLK stays as it is)."""
    with _WIPE_LOCK:
        for i, (prefix, res) in enumerate(runner.table):
            if prefix == "lsblk" and not callable(res):
                data = json.loads(res.out)
                parts = []
                for dev in data.get("blockdevices", []):
                    if dev.get("path") == path:
                        parts = [c.get("path") for c in dev.get("children") or []]
                        dev["children"] = []
                        dev["fstype"] = dev["label"] = None
                runner.table[i] = (prefix, CmdResult([], res.rc, json.dumps(data), res.err))
                break
        else:
            return
        mi = env.p("proc/self/mountinfo")
        try:
            with open(mi) as f:
                lines = f.readlines()
            # write + rename: a refresh running at the same time must never read a half-written file
            # (an empty mountinfo would briefly make the protected live stick look unprotected)
            with open(mi + ".new", "w") as f:
                f.writelines(ln for ln in lines if not any(f" {p} " in ln for p in parts if p))
            os.replace(mi + ".new", mi)
        except OSError:
            pass


class DemoJob(Job):
    """Walks through the real stages with sleeps; touches nothing, verifies nothing."""

    pace = 1.0          # >1 = slower (tests use it to keep a batch running while starting another)

    def _nap(self, t: float) -> None:
        time.sleep(t * self.pace)

    def prepare(self) -> None:
        self._nap(0.6)
        self.affected = [self.drive]

    def capture(self):
        self._nap(1.0)
        return {}

    def erase(self) -> None:
        for i in range(21):
            self.check_cancel()
            self.stage("erase", i / 20, f"DEMO: pretending to erase... {i * 5}%")
            self._nap(0.15)
        self.evidence_ok = True
        self.evidence_text = "DEMO: no drive was contacted."
        if isinstance(self.runner, MockRunner):      # the fake drive now looks empty
            pretend_wiped(self.env, self.runner, self.drive.path)

    def settle(self) -> None:
        self._nap(0.5)

    def zero(self) -> None:          # never touch a device in demo mode
        self._nap(0.5)

    def verify(self, fps):
        for i in range(21):
            self.check_cancel()
            self.stage("verify", i / 20, f"DEMO: pretending to read back every sector... {i * 5}%")
            self._nap(0.1)
        self.wipefs[self.drive.path] = "DEMO: not checked"
        v = verify.Verdict("verified", "DEMO: nothing was erased and nothing was verified",
                           ["This is demo mode: no real drive was touched."])
        return [(self.drive.path, v, None)]

    def build_report(self, fps, verdicts):
        rep = super().build_report(fps, verdicts)
        rep["dry_run"] = True
        rep["demo"] = True
        rep["headline"] = "DEMO: nothing was erased"
        return rep
