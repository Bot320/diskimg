"""Data model shared by backend and GUI."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .protect import Busy


@dataclass
class PartInfo:
    name: str
    path: str
    type: str = "part"
    fstype: str = ""
    label: str = ""
    size: int = 0


@dataclass
class Method:
    """One way of erasing a drive, with everything needed to run and explain it."""
    id: str
    label: str
    kind: str                       # nvme-sanitize | nvme-format | ata-sanitize | ata-secure-erase | scsi-sanitize | software
    description: str
    params: Dict[str, object] = field(default_factory=dict)
    est_seconds: Optional[int] = None
    affects: List[str] = field(default_factory=list)   # device paths this command will erase
    advanced: bool = False          # hidden unless "show all methods" is ticked
    purge: bool = True              # NIST 800-88 "Purge" class (False = "Clear" only)
    recommended: bool = False
    reason: str = ""                # why it was preselected / why it is advanced

    def to_json(self) -> dict:
        return {"id": self.id, "label": self.label, "kind": self.kind, "params": dict(self.params),
                "est_seconds": self.est_seconds, "affects": self.affects, "purge": self.purge}


@dataclass
class Drive:
    kname: str
    path: str
    model: str = ""
    vendor: str = ""
    serial: str = ""
    wwn: str = ""
    size: int = 0
    transport: str = ""             # nvme | sata | usb | scsi | virtio | other
    rotational: bool = False
    removable: bool = False
    readonly: bool = False
    logical_sector: int = 512
    major_minor: str = ""
    parts: List[PartInfo] = field(default_factory=list)

    # protection / usage
    protected: List[str] = field(default_factory=list)     # hard blocks (reasons)
    warnings: List[str] = field(default_factory=list)      # soft warnings
    busy: List[Busy] = field(default_factory=list)         # things to release first

    # probing results
    family: str = ""                # nvme | ata | scsi | none
    ctrl_path: str = ""             # NVMe controller node (/dev/nvme0)
    siblings: List[str] = field(default_factory=list)      # other NVMe namespaces on same controller
    frozen: bool = False
    locked: bool = False
    sanitize_in_progress: bool = False
    info: Dict[str, object] = field(default_factory=dict)  # raw probe results for the report
    methods: List[Method] = field(default_factory=list)
    unavailable: List[Tuple[Method, str]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    # -- convenience -------------------------------------------------------
    @property
    def title(self) -> str:
        return (self.model or self.vendor or "Unknown drive").strip()

    @property
    def is_ssd(self) -> bool:
        return not self.rotational

    @property
    def kind_label(self) -> str:
        t = {"nvme": "NVMe SSD", "sata": "SATA", "usb": "USB", "scsi": "SAS/SCSI",
             "virtio": "Virtual", "other": "Disk"}.get(self.transport, "Disk")
        if self.transport in ("sata", "usb", "scsi", "other"):
            t += " HDD" if self.rotational else " SSD"
        return t

    @property
    def blocked(self) -> bool:
        return bool(self.protected)

    @property
    def recommended(self) -> Optional[Method]:
        for m in self.methods:
            if m.recommended:
                return m
        return None

    @property
    def state(self) -> str:
        if self.protected:
            return "protected"
        if self.readonly:
            return "readonly"
        if self.sanitize_in_progress:
            return "sanitizing"
        if self.recommended is None:
            return "frozen" if self.frozen else ("locked" if self.locked else "unsupported")
        return "ready"

    def short_id(self) -> str:
        """Last 4 characters of the serial, used for typed confirmation."""
        s = "".join(ch for ch in (self.serial or "") if ch.isalnum())
        return s[-4:].upper() if len(s) >= 4 else ""

    def to_json(self) -> dict:
        return {
            "path": self.path, "model": self.model, "serial": self.serial, "wwn": self.wwn,
            "size": self.size, "transport": self.transport, "rotational": self.rotational,
            "state": self.state, "protected": self.protected, "warnings": self.warnings,
            "busy": [b.to_json() for b in self.busy], "frozen": self.frozen, "locked": self.locked,
            "recommended": self.recommended.id if self.recommended else None,
            "methods": [m.to_json() for m in self.methods],
            "unavailable": [{"id": m.id, "reason": r} for m, r in self.unavailable],
            "notes": self.notes, "info": self.info,
        }


def human_size(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    f = float(n)
    for u in units:
        if f < 1000 or u == units[-1]:
            if u == "B":
                return f"{int(f)} B"
            return f"{f:.1f} {u}" if f < 100 else f"{f:.0f} {u}"
        f /= 1000
    return str(n)


def human_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    s = int(seconds)
    if s < 60:
        return f"{max(s, 1)} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min" if s < 30 else f"{m + 1} min"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"
