"""Erase reports saved on disk: what survives closing and reopening the app.

Every finished job writes ``<time>_<device>_<serial>.json`` (+ .txt) into the report folder
(eraser.report_dirs(); on the rescue ISO /var/log/drivesanitizer, which is RAM but outlives the app
process). After a restart the Jobs view lists them as "Earlier erases" and can still make their
certificates: ``certificate.build_certificate_data(report, drive=None)`` needs nothing but the report.
Job cards and running state are not restored, only the reports.
"""
from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Set

from . import erased_registry
from .eraser import REPORT_SCHEMA
from .model import Drive

log = logging.getLogger("drivesanitizer")
CERTIFIABLE = ("proven-empty", "verified", "unverified")
MAX_BYTES = 4 * 1024 * 1024


@dataclass
class SavedReport:
    file: str                  # the .json file
    report: dict
    finished: datetime

    @property
    def drive(self) -> dict:
        return self.report.get("drive") or {}

    @property
    def level(self) -> str:
        return self.report.get("level", "")

    @property
    def certifiable(self) -> bool:
        return (self.level in CERTIFIABLE
                and bool((self.report.get("evidence") or {}).get("drive_reported_success")))

    @property
    def title(self) -> str:
        d = self.drive
        return f"{(d.get('model') or 'Unknown drive').strip()}  ({d.get('path', '?')})"


def _parse_time(s: str) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def load(path: str) -> Optional[SavedReport]:
    """One report file, or None if it is not a complete DriveSanitizer erase report.
    Only regular files owned by the user this app runs as are trusted: on a normal system the scan
    includes /tmp, where anybody could leave a fake "verified" report."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_size > MAX_BYTES:
            return None
        with open(path, encoding="utf-8") as f:
            rep = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(rep, dict) or rep.get("schema") != REPORT_SCHEMA or rep.get("tool") != "DriveSanitizer":
        return None
    if not isinstance(rep.get("drive"), dict) or not rep.get("level") or not isinstance(rep.get("method"), dict):
        return None
    fin = _parse_time(rep.get("finished_utc", ""))
    if fin is None:
        return None
    # the file was written before the app noted where; point at its own text report like a live job does
    txt = path[:-5] + ".txt"
    rep["report_file"] = txt if os.path.exists(txt) else path
    return SavedReport(path, rep, fin)


def scan(dirs: Iterable[str], demo: bool = False, exclude: Iterable[str] = ()) -> List[SavedReport]:
    """All erase reports in ``dirs``, newest first. Batch summaries, certificate records, malformed
    or unknown-schema files are skipped; dry-run reports too (demo reports only in demo mode)."""
    skip: Set[str] = {os.path.realpath(p) for p in exclude if p}
    seen: Set[tuple] = set()
    out: List[SavedReport] = []
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if not n.endswith(".json") or n.startswith(("batch_", "certificate")):
                continue
            p = os.path.join(d, n)
            if os.path.realpath(p) in skip or os.path.realpath(p[:-5] + ".txt") in skip:
                continue
            sr = load(p)
            if sr is None:
                continue
            if sr.report.get("dry_run") and not (demo and sr.report.get("demo")):
                continue
            key = (sr.report.get("started_utc"), sr.report.get("finished_utc"), sr.drive.get("path"),
                   sr.drive.get("serial"))
            if key in seen:
                continue
            seen.add(key)
            out.append(sr)
    out.sort(key=lambda r: r.finished, reverse=True)
    return out


def drive_from_report(rep: dict) -> Drive:
    d = rep.get("drive") or {}
    return Drive(kname=d.get("kname") or os.path.basename(d.get("path", "")), path=d.get("path", ""),
                 model=d.get("model", ""), vendor=d.get("vendor", ""), serial=d.get("serial", ""),
                 wwn=d.get("wwn", ""), size=int(d.get("size_bytes") or 0), transport=d.get("transport", ""),
                 rotational=bool(d.get("rotational")), logical_sector=int(d.get("logical_sector_bytes") or 512))


def boot_time() -> Optional[datetime]:
    """When this machine was booted (btime in /proc/stat)."""
    try:
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    return datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
    except (OSError, ValueError):
        pass
    return None


def restore_erased(saved: List[SavedReport], since: Optional[datetime] = None) -> int:
    """Put drives erased by an earlier run of the app (this boot) back into the session's erased
    info. Only real (not dry-run) proven-empty / verified / unverified results; only drives with a
    WWN or serial (a bare device path may belong to another drive by now); a later failed result
    for the same drive cancels an earlier success. The usual invalidation still applies on display
    (partitions appear, model / size change). ``since``: only reports finished after it (the GUI passes
    the boot time: on an installed system the report folder outlives reboots). Returns how many drives
    were restored."""
    n = 0
    for sr in sorted(saved, key=lambda r: r.finished):
        rep = sr.report
        if rep.get("dry_run") or (since is not None and sr.finished < since):
            continue
        d = drive_from_report(rep)
        if not (d.wwn or d.serial):
            continue
        if sr.level in erased_registry.RECORD_LEVELS and sr.certifiable:
            if erased_registry.record(d, rep, (rep.get("method") or {}).get("label", ""), when=sr.finished,
                                      earlier_run=True) is not None:
                n += 1
        elif sr.level in ("failed", "inconclusive"):
            erased_registry.forget(d)
    return n
