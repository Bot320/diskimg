"""Work out which physical disks must never be erased.

A disk is *hard protected* (the UI offers no way around it) when it:
  * backs a system mount (/, /usr, /boot, the live-ISO medium, ...), also when
    that mount is reached through LVM / dm-crypt / md / a loop-mounted image
    (squashfs root of a live ISO -> loop -> file on the boot medium -> disk),
  * hosts the swap file, or the application / interpreter itself,
  * is named by the kernel command line (root=, live-media=, archisodevice=,...),
  * is listed in /etc/drivesanitizer/protected.conf, $DRIVESANITIZER_PROTECT or
    ``--protect`` (for ISO builders who know exactly which stick they boot from).

Other mounted / swap / device-mapper users make a disk *busy*: the eraser will
release them (umount, swapoff, dmsetup remove) before touching the drive.

Heuristic *warnings* (disk looks like installer / live media) never block but
are shown prominently in the confirmation dialog.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set

from .util import Runner

PSEUDO_FS = {
    "proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "cgroup", "cgroup2", "securityfs",
    "debugfs", "tracefs", "configfs", "fusectl", "mqueue", "hugetlbfs", "pstore", "bpf",
    "autofs", "binfmt_misc", "ramfs", "rpc_pipefs", "nsfs", "efivarfs", "overlay", "aufs",
    "fuse.gvfsd-fuse", "fuse.portal", "9p", "drvfs", "virtiofs", "nfs", "nfs4", "cifs",
    "squashfs_dummy",
}
SYSTEM_EXACT = {"/", "/home", "/cdrom", "/isodevice"}
SYSTEM_PREFIXES = (
    "/boot", "/efi", "/usr", "/etc", "/var", "/opt", "/srv", "/nix",
    "/run/live", "/lib/live", "/run/archiso", "/run/initramfs", "/run/rootfsbase",
    "/cdrom", "/isodevice", "/mnt/live",
)
LIVE_LABEL_RE = re.compile(r"(live|install|archiso|arch_\d|ventoy|grml|tails|sysrescue|rescue|"
                           r"ubuntu \d|debian|fedora|clonezilla|gparted|medicat|windows ?pe|winpe)", re.I)
INSTALLER_FS = {"iso9660", "udf"}


def is_system_mount(mountpoint: str) -> bool:
    if mountpoint in SYSTEM_EXACT:
        return True
    return any(mountpoint == p or mountpoint.startswith(p + "/") for p in SYSTEM_PREFIXES)


@dataclass
class Busy:
    kind: str      # 'mount' | 'swap' | 'dm' | 'md'
    detail: str    # human readable
    target: str    # what to release: mountpoint / swap device / dm name / md path

    def to_json(self) -> dict:
        return {"kind": self.kind, "detail": self.detail, "target": self.target}


@dataclass
class Mount:
    mountpoint: str
    fstype: str
    source: str
    major: int
    minor: int


_OCT = re.compile(r"\\([0-7]{3})")


def _unescape(s: str) -> str:
    return _OCT.sub(lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo(text: str) -> List[Mount]:
    out: List[Mount] = []
    for line in text.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        lf = left.split()
        rf = right.split()
        if len(lf) < 5 or len(rf) < 2:
            continue
        try:
            maj, mnr = (int(x) for x in lf[2].split(":"))
        except ValueError:
            continue
        out.append(Mount(_unescape(lf[4]), rf[0], _unescape(rf[1]), maj, mnr))
    return out


class Env:
    """Where /proc, /sys and /dev live (a fake tree in tests) plus helpers."""

    def __init__(self, root: str = "/", runner: Optional[Runner] = None,
                 extra_protect: Iterable[str] = (), own_paths: Optional[List[str]] = None):
        self.root = root
        self.runner = runner or Runner()
        self.extra_protect = list(extra_protect)
        if own_paths is None:
            own_paths = [os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else "",
                         sys.executable or "", os.getcwd(),
                         os.path.dirname(os.path.abspath(__file__))]
        self.own_paths = [p for p in own_paths if p]

    # -- plumbing --------------------------------------------------------
    def p(self, rel: str) -> str:
        return os.path.join(self.root, rel.lstrip("/"))

    def read(self, rel: str) -> str:
        try:
            with open(self.p(rel), "r", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    # -- sysfs resolution ------------------------------------------------
    def _class_real(self, name: str) -> Optional[str]:
        path = self.p(f"sys/class/block/{name}")
        return os.path.realpath(path) if os.path.exists(path) else None

    def devno_to_name(self, major: int, minor: int) -> Optional[str]:
        path = self.p(f"sys/dev/block/{major}:{minor}")
        return os.path.basename(os.path.realpath(path)) if os.path.exists(path) else None

    def disks_for_path(self, path: str) -> Set[str]:
        """Physical disks holding a file (follows btrfs/overlay via findmnt)."""
        try:
            st = os.stat(path)
        except OSError:
            return set()
        major, minor = os.major(st.st_dev), os.minor(st.st_dev)
        if major != 0:
            name = self.devno_to_name(major, minor)
            return self.physical_disks(name) if name else set()
        r = self.runner.run(["findmnt", "-n", "-o", "SOURCE", "-T", path])
        src = re.sub(r"\[.*\]$", "", r.out.strip())
        if r.ok and src.startswith("/dev/"):
            return self.physical_disks(os.path.basename(os.path.realpath(self.p(src))))
        return set()

    def physical_disks(self, name: str, _seen: Optional[set] = None) -> Set[str]:
        """Resolve a block device name to the physical whole disk(s) beneath it."""
        seen = _seen if _seen is not None else set()
        if name in seen:
            return set()
        seen.add(name)
        real = self._class_real(name)
        if real is None:
            return {name}
        if os.path.exists(os.path.join(real, "partition")):
            real = os.path.dirname(real)
            name = os.path.basename(real)
            seen.add(name)
        slaves = os.path.join(real, "slaves")
        if os.path.isdir(slaves) and os.listdir(slaves):
            out: Set[str] = set()
            for s in os.listdir(slaves):
                out |= self.physical_disks(s, seen)
            return out
        backing = os.path.join(real, "loop", "backing_file")
        if os.path.exists(backing):
            try:
                with open(backing) as f:
                    path = f.read().strip().replace(" (deleted)", "")
            except OSError:
                path = ""
            if path:
                found = self.disks_for_path(path)
                if found:
                    return found
        return {name}

    def mount_disks(self, m: Mount) -> Set[str]:
        if m.source.startswith("/dev/"):
            name = os.path.basename(os.path.realpath(self.p(m.source)))
            return self.physical_disks(name)
        if m.major != 0:
            name = self.devno_to_name(m.major, m.minor)
            return self.physical_disks(name) if name else set()
        return set()

    def resolve_spec(self, spec: str) -> Set[str]:
        """Resolve /dev/x, UUID=, LABEL=, PARTUUID=, ... to physical disks."""
        spec = spec.strip().strip('"')
        for pre in ("live:", "block:", "cd:"):
            if spec.startswith(pre):
                spec = spec[len(pre):]
        kinds = {"UUID": "by-uuid", "LABEL": "by-label", "CDLABEL": "by-label",
                 "PARTUUID": "by-partuuid", "PARTLABEL": "by-partlabel"}
        path = None
        if spec.startswith("/dev/"):
            path = self.p(spec)
        elif "=" in spec:
            k, v = spec.split("=", 1)
            if k.upper() in kinds:
                v = v.replace(" ", r"\x20")
                path = self.p(f"dev/disk/{kinds[k.upper()]}/{v}")
        if path and os.path.exists(path):
            return self.physical_disks(os.path.basename(os.path.realpath(path)))
        return set()


# -- the main entry point -------------------------------------------------
def _add(lst: List[str], text: str) -> None:
    if text not in lst:
        lst.append(text)


def _config_entries(env: Env) -> List[str]:
    entries: List[str] = []
    for chunk in (os.environ.get("DRIVESANITIZER_PROTECT", ""),
                  env.read("etc/drivesanitizer/protected.conf"), ",".join(env.extra_protect)):
        for tok in re.split(r"[,\n]", chunk):
            tok = tok.split("#", 1)[0].strip()
            if tok:
                entries.append(tok)
    return entries


def compute(env: Env, drives: list) -> None:
    """Fill ``protected``, ``warnings`` and ``busy`` on each Drive (by kname)."""
    by_name: Dict[str, object] = {d.kname: d for d in drives}

    def hard(disk: str, why: str) -> None:
        d = by_name.get(disk)
        if d is not None:
            _add(d.protected, why)

    def busy(disk: str, b: Busy) -> None:
        d = by_name.get(disk)
        if d is not None and not any(x.kind == b.kind and x.target == b.target for x in d.busy):
            d.busy.append(b)

    # 1. mounts
    for m in parse_mountinfo(env.read("proc/self/mountinfo")):
        if m.fstype in PSEUDO_FS:
            continue
        for disk in env.mount_disks(m):
            if is_system_mount(m.mountpoint):
                hard(disk, f"Holds the running system ({m.mountpoint})")
            else:
                busy(disk, Busy("mount", f"mounted at {m.mountpoint}", m.mountpoint))

    # 2. swap
    for line in env.read("proc/swaps").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        path, kind = _unescape(parts[0]), parts[1]
        if kind == "partition":
            for disk in env.physical_disks(os.path.basename(os.path.realpath(env.p(path)))):
                busy(disk, Busy("swap", f"swap on {path}", path))
        else:
            for disk in env.disks_for_path(path):
                hard(disk, f"Holds the swap file {path}")

    # 3. the application itself
    for path in env.own_paths:
        for disk in env.disks_for_path(path):
            hard(disk, "This application is running from this disk")

    # 4. kernel command line (covers live media that is not (yet) mounted, toram, ventoy, ...)
    cmdline = env.read("proc/cmdline")
    keys = {"root": None, "live-media": None, "archisodevice": None, "archiso_device": None,
            "archisolabel": "LABEL", "archisosearchuuid": "UUID", "live-device": None,
            "bootdev": None, "rd.live.image": None}
    for tok in cmdline.split():
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        if k not in keys or not v:
            continue
        spec = f"{keys[k]}={v}" if keys[k] else v
        for disk in env.resolve_spec(spec):
            hard(disk, f"Named on the kernel command line ({k}={v})")
        if k == "root" and v.startswith("live:"):
            for disk in env.resolve_spec(v[5:]):
                hard(disk, "Live boot medium (root=live:...)")

    # 5. explicit configuration
    for entry in _config_entries(env):
        low = entry.lower()
        for d in drives:
            hit = False
            if entry.startswith("/dev/"):
                hit = os.path.realpath(env.p(entry)) == os.path.realpath(env.p(d.path))
            elif low.startswith("serial:"):
                hit = bool(d.serial) and d.serial.strip() == entry[7:].strip()
            elif low.startswith("wwn:"):
                hit = bool(d.wwn) and d.wwn.strip() == entry[4:].strip()
            elif low.startswith("label:"):
                hit = any(p.label == entry[6:] for p in d.parts)
            else:
                hit = entry in (d.kname, d.path, d.serial, d.wwn)
            if hit:
                _add(d.protected, f"Protected by configuration ({entry})")

    # 6. heuristics -> warnings only
    for d in drives:
        for p in d.parts:
            if p.fstype in INSTALLER_FS or (p.label and LIVE_LABEL_RE.search(p.label)):
                _add(d.warnings, f"Looks like installer / live boot media (partition {p.name}: "
                                 f"{p.fstype or 'unknown fs'}, label \"{p.label or ''}\")")
                break
