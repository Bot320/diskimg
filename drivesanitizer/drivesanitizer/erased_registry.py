"""Which drives were successfully erased earlier in *this* session.

RAM only: a module-level dict, never written to disk, gone when the app exits.

Whole disks have no filesystem UUID, so a drive is recognized by its identity:
  * ``wwn:<wwn>``                         when the drive reports a WWN,
  * ``serial:<serial>|<model>|<size>``    else when it reports a serial,
  * ``path:<path>|<model>|<size>``        else (only valid while path, model and size still match).
Model and size are re-checked on every lookup for all kinds of key.

An entry is dropped (not just hidden) as soon as the drive evidently holds data again (any partition
or filesystem shows up) or its model / size changed, so the app never claims "erased" for a drive
that has been used since.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Optional, Union

from .model import Drive, Method

RECORD_LEVELS = ("proven-empty", "verified", "unverified")

_LOCK = threading.Lock()
_ENTRIES: Dict[str, "Entry"] = {}
# Every drive recorded in this session, never dropped by lookup(): a drive that was erased and has
# since been partitioned/mounted again (e.g. to save a certificate on it) is still "erased in this
# session" for was_erased().
_SESSION: Dict[str, "Entry"] = {}
_GENERATION = 0          # bumped on every change, so the UI can tell that something changed


@dataclass
class Entry:
    key: str
    path: str               # device path at the time of the erase
    model: str
    size: int
    when_utc: datetime
    method_label: str
    level: str
    headline: str
    report_file: str
    demo: bool = False
    strict_path: bool = False   # keyed by path: only valid while the path still matches
    earlier_run: bool = False   # restored from a saved report of an earlier run of the app (same boot)

    @property
    def verified(self) -> bool:
        return self.level != "unverified"

    @property
    def when_local(self) -> datetime:
        return self.when_utc.astimezone()

    @property
    def hhmm(self) -> str:
        return self.when_local.strftime("%H:%M")

    @property
    def time_text(self) -> str:
        return (f"{self.when_local.strftime('%Y-%m-%d %H:%M:%S')} local "
                f"({self.when_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC)")


def key_for(d: Drive) -> str:
    wwn = (d.wwn or "").strip().lower()
    if wwn:
        return f"wwn:{wwn}"
    serial = (d.serial or "").strip()
    if serial:
        return f"serial:{serial}|{d.model}|{d.size}"
    return f"path:{d.path or d.kname}|{d.model}|{d.size}"


def _bump() -> None:
    global _GENERATION
    _GENERATION += 1


def generation() -> int:
    return _GENERATION


def record(d: Drive, report: dict, method: Union[Method, str, None] = None,
           when: Optional[datetime] = None, demo: bool = False, earlier_run: bool = False) -> Optional[Entry]:
    """Remember a successful erase. Returns the entry, or None if this report does not qualify
    (failed / inconclusive / anything but proven-empty, verified, unverified; or a dry run,
    unless ``demo`` is set: demo reports are dry runs too and are recorded marked as demo)."""
    level = report.get("level", "")
    if level not in RECORD_LEVELS:
        return None
    if report.get("dry_run") and not demo:
        return None
    if isinstance(method, Method):
        mlabel = method.label
    elif isinstance(method, str):
        mlabel = method
    else:
        m = report.get("method") or {}
        mlabel = m.get("label") or m.get("id") or ""
    key = key_for(d)
    e = Entry(key=key, path=d.path, model=d.model, size=d.size,
              when_utc=(when or datetime.now(timezone.utc)).astimezone(timezone.utc),
              method_label=mlabel, level=level, headline=report.get("headline", ""),
              report_file=report.get("report_file", ""), demo=demo, strict_path=key.startswith("path:"),
              earlier_run=earlier_run)
    with _LOCK:
        _ENTRIES[key] = e
        _SESSION[key] = e
        _bump()
    return e


def forget(d: Drive) -> None:
    with _LOCK:
        if _ENTRIES.pop(key_for(d), None) is not None:
            _bump()


def lookup(d: Drive) -> Optional[Entry]:
    """The entry for this drive if it is still believably erased; drops stale entries."""
    key = key_for(d)
    with _LOCK:
        e = _ENTRIES.get(key)
        if e is None:
            return None
        if e.model != d.model or e.size != d.size or d.parts:
            del _ENTRIES[key]           # changed or holds data again: never claim "erased"
            _bump()
            return None
        if e.strict_path and e.path != d.path:
            return None
        return e


def was_erased(d: Drive) -> Optional[Entry]:
    """Was this physical drive erased in this session? Identity only (WWN / serial / path + model +
    size); unlike lookup() it ignores partitions and never drops anything. Used to refuse saving
    certificates onto a drive that was just erased (and maybe re-formatted)."""
    with _LOCK:
        e = _SESSION.get(key_for(d))
    if e is None or e.model != d.model or e.size != d.size or (e.strict_path and e.path != d.path):
        return None
    return e


def clear() -> None:
    with _LOCK:
        _ENTRIES.clear()
        _SESSION.clear()
        _bump()
