"""Enumerate whole disks and combine protection + probing into Drive objects."""
from __future__ import annotations

import json
import os
import re
from typing import Dict, Iterable, List, Optional, Tuple

from . import probe, protect
from .model import Drive, PartInfo
from .protect import Busy, Env
from .util import Runner

LSBLK_COLS = "NAME,KNAME,PATH,TYPE,SIZE,MODEL,VENDOR,SERIAL,TRAN,ROTA,RM,RO,MAJ:MIN,FSTYPE,LABEL,LOG-SEC,WWN"
SKIP_PREFIXES = ("loop", "ram", "zram", "sr", "fd", "nbd", "md", "dm-", "zd")


def _b(v) -> bool:
    return v in (True, 1, "1", "true", "True")


def _i(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def transport_of(kname: str, tran: str) -> str:
    tran = (tran or "").lower()
    if kname.startswith("nvme") or tran == "nvme":
        return "nvme"
    if tran in ("sata", "ata"):
        return "sata"
    if tran == "usb":
        return "usb"
    if tran in ("sas", "scsi", "fc", "iscsi", "spi"):
        return "scsi"
    if kname.startswith("vd") or tran == "virtio":
        return "virtio"
    return "other"


def _walk(node: dict, drive: Drive, holders: List[Busy]) -> None:
    for ch in node.get("children") or []:
        _walk(ch, drive, holders)              # deepest first
        t = (ch.get("type") or "")
        name = ch.get("path") or ch.get("name") or ""
        if t == "part":
            drive.parts.append(PartInfo(os.path.basename(name), name, t, ch.get("fstype") or "",
                                        ch.get("label") or "", _i(ch.get("size"))))
        elif t in ("crypt", "lvm", "dm"):
            holders.append(Busy("dm", f"device-mapper device {os.path.basename(name)} is active",
                                os.path.basename(name)))
        elif t.startswith("raid") or t == "md":
            holders.append(Busy("md", f"RAID array {os.path.basename(name)} is active", name))


def list_disks(runner: Runner) -> List[Drive]:
    r = runner.run(["lsblk", "-J", "-b", "-p", "-o", LSBLK_COLS])
    if not r.ok:
        raise RuntimeError("lsblk failed: " + (r.err or r.out).strip()[:200])
    try:
        nodes = json.loads(r.out).get("blockdevices", [])
    except ValueError as e:
        raise RuntimeError(f"lsblk returned unparsable output: {e}")
    drives: List[Drive] = []
    for n in nodes:
        path = n.get("path") or n.get("name") or ""
        kname = os.path.basename(n.get("kname") or path)
        if n.get("type") != "disk" or kname.startswith(SKIP_PREFIXES):
            continue
        size = _i(n.get("size"))
        if size <= 0:
            continue        # empty card-reader slot etc.
        d = Drive(kname=kname, path=path or f"/dev/{kname}",
                  model=(n.get("model") or "").strip(), vendor=(n.get("vendor") or "").strip(),
                  serial=(n.get("serial") or "").strip(), wwn=(n.get("wwn") or "").strip(),
                  size=size, transport=transport_of(kname, n.get("tran") or ""),
                  rotational=_b(n.get("rota")), removable=_b(n.get("rm")), readonly=_b(n.get("ro")),
                  logical_sector=_i(n.get("log-sec"), 512), major_minor=n.get("maj:min") or "")
        holders: List[Busy] = []
        _walk(n, d, holders)
        d.busy.extend(holders)
        if n.get("fstype"):                      # filesystem directly on the whole disk
            d.parts.append(PartInfo(kname, d.path, "disk", n.get("fstype") or "", n.get("label") or "", size))
        drives.append(d)
    return drives


def discover(env: Optional[Env] = None, runner: Optional[Runner] = None,
             probe_only: Optional[Iterable[str]] = None,
             skip_probe: Optional[Iterable[str]] = None) -> List[Drive]:
    """All whole disks with protection, usage and erase methods filled in.

    ``probe_only``: device paths that may be sent probe commands (hdparm -I, nvme id-ctrl, ...).
    Every disk is still listed and run through the protection check; disks outside the set simply
    get no methods. An erase job uses this so that it never sends IDENTIFY to a drive another job is
    erasing at that moment (that command could block until the other erase has finished).
    ``skip_probe``: the opposite; device paths that must not be probed (the GUI's refresh passes
    every drive a running / queued job will erase).
    """
    runner = runner or (env.runner if env else Runner())
    env = env or Env(runner=runner)
    drives = list_disks(runner)

    # NVMe namespaces that share a controller (sanitize hits all of them)
    groups: Dict[str, List[Drive]] = {}
    for d in drives:
        c = probe.nvme_controller_of(d.kname)
        if c:
            d.ctrl_path = c
            groups.setdefault(c, []).append(d)
    for members in groups.values():
        for d in members:
            d.siblings = [o.path for o in members if o is not d]

    protect.compute(env, drives)
    by_path = {d.path: d for d in drives}
    allowed = None if probe_only is None else set(probe_only)
    skip = expand_skip(drives, skip_probe or ())
    for d in drives:
        if (allowed is None or d.path in allowed) and d.path not in skip:
            probe.probe(d, runner)
    for d in drives:
        probe.finalize(d, by_path)
    return sorted(drives, key=lambda d: (d.protected != [], d.path))


def expand_skip(drives: List[Drive], skip: Iterable[str]) -> set:
    """Busy paths plus every NVMe namespace on the same controller: NVMe probes (id-ctrl,
    sanitize-log) go to the controller, which may be in the middle of a format / sanitize."""
    skip = set(skip)
    ctrls = {d.ctrl_path for d in drives if d.path in skip and d.ctrl_path}
    ctrls |= {probe.nvme_controller_of(os.path.basename(p)) for p in skip} - {""}
    return skip | {d.path for d in drives if d.ctrl_path and d.ctrl_path in ctrls}


def find(drives: List[Drive], path: str) -> Optional[Drive]:
    return next((d for d in drives if d.path == path), None)


# -- grouping for the drive list -----------------------------------------------
# Fixed order top to bottom; "Other" (SAS/SCSI, virtio, ...) sits between SATA and USB.
GROUPS = [("nvme", "NVMe"), ("sata", "SATA"), ("other", "Other"), ("usb", "USB")]


def group_of(d: Drive) -> str:
    return d.transport if d.transport in ("nvme", "sata", "usb") else "other"


def natural_key(s: str) -> List[object]:
    """'nvme2n1' < 'nvme10n1', 'sda' < 'sdb' < 'sdaa'."""
    parts = re.split(r"(\d+)", s)
    key: List[object] = []
    for p in parts:
        if p.isdigit():
            key.append((1, int(p), ""))
        elif p:
            key.append((0, 0, p))
    return key


def _path_key(d: Drive) -> list:
    name = os.path.basename(d.path or d.kname)
    m = re.match(r"^(sd|vd|hd|xvd)([a-z]+)$", name)
    if m:          # sdz before sdaa, as the kernel hands them out
        return [(0, 0, m.group(1)), (1, len(m.group(2)), m.group(2))]
    return natural_key(name)


def grouped(drives: List[Drive]) -> List[Tuple[str, str, List[Drive]]]:
    """[(group id, header text, drives)] in display order; empty groups are left out.
    Within a group: by device path in natural order, protected drives last."""
    out = []
    for gid, title in GROUPS:
        members = [d for d in drives if group_of(d) == gid]
        if members:
            members.sort(key=lambda d: (bool(d.protected), _path_key(d)))
            out.append((gid, title, members))
    return out
