"""Erase several drives in one go.

``plan()`` decides which selected drives get a job of their own and which are already erased by
another job's command (an NVMe Sanitize hits every namespace of the controller).
``BatchRunner`` runs one ``eraser.Job`` per planned item in worker threads, all at once or one at
a time, with per-job and batch-wide cancel. ``summarize()`` / ``write_summary()`` produce the batch
report ``batch_<UTC timestamp>.txt`` / ``.json`` next to the per-drive reports.

No GTK in here; callbacks are invoked from worker threads.
"""
from __future__ import annotations

import logging
import queue
import threading
import traceback
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set, Tuple, Type

from . import __version__, erased_registry, verify
from .eraser import EraseError, Job, Options, _safe_name, drive_info, render_text_report, save_report
from .model import Drive, Method, human_size
from .protect import Env
from .util import Runner

log = logging.getLogger("drivesanitizer")

# Item status after planning
RUN, COVERED, CONFLICT = "run", "covered", "conflict"
# Result status after running
OK, ERROR, CANCELLED, NOT_RUN = "done", "error", "cancelled", "not-run"
GOOD_LEVELS = ("proven-empty", "verified")
LEVEL_ORDER = ["failed", "inconclusive", "unverified", "verified", "proven-empty"]


class BatchItem:
    """One selected drive and the method chosen for it."""

    def __init__(self, drive: Drive, method: Method):
        self.drive, self.method = drive, method
        self.status = RUN
        self.covered_by = ""            # path of the item whose command also erases this drive
        self.note = ""                  # human readable explanation for covered / conflict
        self.extra: List[str] = []      # devices this command erases that were NOT selected

    @property
    def path(self) -> str:
        return self.drive.path

    def __repr__(self) -> str:
        return f"BatchItem({self.path}, {self.method.id}, {self.status})"


class Plan:
    def __init__(self, items: List[BatchItem]):
        self.items = items

    @property
    def runs(self) -> List[BatchItem]:
        return [i for i in self.items if i.status == RUN]

    @property
    def covered(self) -> List[BatchItem]:
        return [i for i in self.items if i.status == COVERED]

    @property
    def conflicts(self) -> List[BatchItem]:
        return [i for i in self.items if i.status == CONFLICT]

    @property
    def extra_affected(self) -> Dict[str, str]:
        """{device not selected but erased anyway: path of the selected drive whose command erases it}"""
        out: Dict[str, str] = {}
        for i in self.runs:
            for p in i.extra:
                out.setdefault(p, i.path)
        return out

    def item(self, path: str) -> Optional[BatchItem]:
        return next((i for i in self.items if i.path == path), None)


def _affects(it: BatchItem) -> List[str]:
    return list(it.method.affects) or [it.path]


def plan(items: List[BatchItem]) -> Plan:
    """Resolve overlaps, first item wins.

    * drive already erased by an earlier item's command      -> COVERED (no job of its own)
    * own command would also erase a drive an earlier item
      already handles (different method on the same device)  -> CONFLICT (not run, user is told)
    * otherwise                                              -> RUN; devices in ``method.affects``
      that were not selected are listed in ``item.extra`` so the UI can show them in red.
    """
    claimed: Dict[str, BatchItem] = {}
    selected = {i.path for i in items}
    for it in items:
        aff = _affects(it)
        owner = claimed.get(it.path)
        if owner is not None:
            it.status, it.covered_by = COVERED, owner.path
            if owner.path == it.path:
                it.note = "selected twice; erased once"
            else:
                it.note = f"covered by {owner.path}: “{owner.method.label}” also erases this drive"
                if owner.method.id != it.method.id or owner.method.kind != it.method.kind:
                    it.note += f" (instead of the chosen “{it.method.label}”)"
            continue
        hit = next((p for p in aff if p in claimed), None)
        if hit is not None:
            it.status, it.covered_by = CONFLICT, claimed[hit].path
            it.note = (f"NOT erased: “{it.method.label}” would also erase {hit}, which is already "
                       f"erased by the command for {claimed[hit].path}. Erase it on its own afterwards, "
                       "or pick a method that only affects this drive.")
            continue
        it.status = RUN
        it.extra = [p for p in aff if p != it.path and p not in selected]
        for p in aff + [it.path]:
            claimed.setdefault(p, it)
    return Plan(items)


# ---------------------------------------------------------------------------
# Session-wide state shared by every batch (several batches may run at the same time)
# ---------------------------------------------------------------------------
_CTRL_GUARD = threading.Lock()
_CTRL_LOCKS: Dict[str, threading.Lock] = {}          # NVMe controller -> lock (global, all batches)
_USE_LOCK = threading.Lock()
_IN_USE: Dict[str, Tuple["BatchRunner", str]] = {}   # device path -> (runner, path of the job erasing it)


class DriveInUse(Exception):
    """A batch wanted a drive that another running / queued job already erases."""

    def __init__(self, paths: List[str]):
        super().__init__("already being erased by another job: " + ", ".join(paths))
        self.paths = paths


def ctrl_lock(ctrl: str) -> threading.Lock:
    """Namespaces of one NVMe controller never run commands at the same time, across all batches."""
    with _CTRL_GUARD:
        return _CTRL_LOCKS.setdefault(ctrl, threading.Lock())


def in_use() -> Dict[str, str]:
    """{device path: 'queued' | 'erasing'} for every drive a running or queued job will erase
    (including devices its command affects and drives it covers)."""
    with _USE_LOCK:
        snap = list(_IN_USE.items())
    out = {}
    for path, (br, owner) in snap:
        out[path] = "queued" if br.stages.get(owner, "queued") == "queued" else "erasing"
    return out


def busy_paths() -> Set[str]:
    with _USE_LOCK:
        return set(_IN_USE)


def blocked_items(items: List["BatchItem"]) -> List[Tuple["BatchItem", str]]:
    """Items that cannot start now because their drive (or a device their command erases) is
    already part of a running / queued job."""
    busy = in_use()
    out = []
    for it in items:
        hit = next((p for p in [it.path] + _affects(it) if p in busy), None)
        if hit is not None:
            out.append((it, f"{hit} is already being erased by another job"
                            if hit != it.path else "already being erased by another job"))
    return out


def _reset_global_state_for_tests() -> None:
    with _USE_LOCK:
        _IN_USE.clear()


def is_hw_erase(method: Method, stage: str) -> bool:
    """True while a hardware erase command is running: it cannot be interrupted."""
    return method.kind != "software" and stage in ("erase", "settle")


# ---------------------------------------------------------------------------
class JobResult:
    def __init__(self, path: str, status: str, report: Optional[dict] = None, error: str = ""):
        self.path, self.status, self.report, self.error = path, status, report, error

    @property
    def level(self) -> str:
        if self.report is not None:
            return self.report.get("level", "inconclusive")
        return "failed" if self.status == ERROR else self.status

    def __repr__(self) -> str:
        return f"JobResult({self.path}, {self.status}, {self.level}, {self.error!r})"


BatchProgressFn = Callable[[str, str, Optional[float], str], None]   # (path, stage, fraction, message)
JobDoneFn = Callable[[str, JobResult], None]
FinishedFn = Callable[["BatchRunner"], None]


class BatchRunner:
    def __init__(self, the_plan: Plan, options: Options, env: Env, runner: Runner, *,
                 job_cls: Type[Job] = Job, report_dir: Optional[str] = None,
                 max_parallel: Optional[int] = None, progress: Optional[BatchProgressFn] = None,
                 on_job_done: Optional[JobDoneFn] = None, on_finished: Optional[FinishedFn] = None,
                 write_summary: Optional[bool] = None, demo: bool = False):
        self.plan, self.options, self.env, self.runner = the_plan, options, env, runner
        self.report_dir = report_dir
        self._progress_cb, self._done_cb, self._finished_cb = progress, on_job_done, on_finished
        runs = the_plan.runs
        self.max_parallel = len(runs) if not max_parallel or max_parallel <= 0 else min(max_parallel, len(runs))
        self.write_summary = len(the_plan.items) > 1 if write_summary is None else write_summary
        self.demo = demo              # demo reports are dry runs; record them (marked demo) anyway
        self._lock = threading.Lock()
        self.cancel_all_flag = threading.Event()
        self.jobs: Dict[str, Job] = {}
        self.stages: Dict[str, str] = {}
        self.results: Dict[str, JobResult] = {}
        self.started = datetime.now(timezone.utc)
        self.finished_at: Optional[datetime] = None
        self.summary: Optional[dict] = None
        self.summary_file = ""
        self._threads: List[threading.Thread] = []
        self._done = threading.Event()
        self.started_flag = False
        self.covered_reports: Dict[str, dict] = {}     # covered drive -> its own report (written at the end)
        self.number = 0                   # set by JobManager
        self._claimed: Dict[str, str] = {}    # device path -> owner job path (in the global registry)
        for it in runs:
            job = job_cls(it.drive, it.method, options, env, runner,
                          progress=self._make_progress(it.path), cancel=threading.Event(),
                          report_dir=report_dir)
            self.jobs[it.path] = job
            self.stages[it.path] = "queued"

    # -- callbacks -----------------------------------------------------
    def _make_progress(self, path: str):
        def cb(stage: str, frac: Optional[float], msg: str) -> None:
            with self._lock:
                if self.stages.get(path) not in ("finished",):
                    self.stages[path] = stage
            if self._progress_cb:
                try:
                    self._progress_cb(path, stage, frac, msg)
                except Exception:                       # noqa: BLE001 - a UI bug must not kill a job
                    log.exception("progress callback failed")
        return cb

    def _emit(self, path: str, stage: str, frac: Optional[float], msg: str) -> None:
        self._make_progress(path)(stage, frac, msg)

    # -- control -------------------------------------------------------
    def _wanted(self) -> Dict[str, str]:
        want: Dict[str, str] = {}
        for it in self.plan.runs:
            for p in [it.path] + _affects(it):
                want.setdefault(p, it.path)
        for it in self.plan.covered:
            if it.covered_by in self.jobs:
                want.setdefault(it.path, it.covered_by)
        return want

    def claim(self) -> None:
        """Register every drive this batch will erase, all or nothing. Raises DriveInUse."""
        want = self._wanted()
        with _USE_LOCK:
            taken = sorted(p for p in want if p in _IN_USE and _IN_USE[p][0] is not self)
            if taken:
                raise DriveInUse(taken)
            for p, owner in want.items():
                _IN_USE[p] = (self, owner)
            self._claimed = want

    def _release(self, owner: Optional[str] = None) -> None:
        with _USE_LOCK:
            for p, o in list(self._claimed.items()):
                if owner is None or o == owner:
                    if _IN_USE.get(p, (None,))[0] is self:
                        del _IN_USE[p]
                    del self._claimed[p]

    def start(self) -> "BatchRunner":
        """Claims the drives (raises DriveInUse if another job has one of them) and starts."""
        self.claim()
        self.started_flag = True
        q: "queue.Queue[BatchItem]" = queue.Queue()
        for it in self.plan.runs:
            q.put(it)
        for n in range(self.max_parallel):
            t = threading.Thread(target=self._worker, args=(q,), name=f"erase-worker-{n}", daemon=True)
            self._threads.append(t)
        self._workers_left = len(self._threads)
        if not self._threads:
            threading.Thread(target=self._finish, daemon=True).start()
        for t in self._threads:
            t.start()
        return self

    def run(self) -> "BatchRunner":
        """Blocking variant of start()."""
        self.start()
        self.wait()
        return self

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._done.wait(timeout)

    @property
    def running(self) -> bool:
        return not self._done.is_set()

    def cancellable(self, path: str) -> bool:
        job = self.jobs.get(path)
        with self._lock:
            st = self.stages.get(path, "")
        if job is None or path in self.results or st in ("report", "done", "finished"):
            return False
        return not is_hw_erase(job.method, st)

    def cancel(self, path: str) -> bool:
        """Cancel one job. Returns False if it cannot be interrupted right now (hardware erase)."""
        if not self.cancellable(path):
            return False
        self.jobs[path].cancel.set()
        return True

    def cancel_all(self) -> List[str]:
        """Cancel everything that can be cancelled; queued jobs never start.
        Returns the paths that keep running (a hardware erase in progress)."""
        self.cancel_all_flag.set()
        keep = []
        for path in self.jobs:
            if path in self.results:
                continue
            if not self.cancel(path):
                with self._lock:
                    st = self.stages.get(path, "")
                if st not in ("report", "done", "finished"):
                    keep.append(path)
        return keep

    # -- workers -------------------------------------------------------
    def _worker(self, q: "queue.Queue[BatchItem]") -> None:
        while True:
            try:
                it = q.get_nowait()
            except queue.Empty:
                break
            self._run_one(it)
        with self._lock:
            self._workers_left -= 1
            last = self._workers_left == 0
        if last:
            self._finish()

    def _run_one(self, it: BatchItem) -> None:
        job = self.jobs[it.path]
        if self.cancel_all_flag.is_set() or job.cancel.is_set():
            self._emit(it.path, "cancelled", None, "Cancelled before it started; nothing was changed.")
            self._record(it.path, JobResult(it.path, CANCELLED, error="cancelled before it started"))
            return
        ctrl = it.drive.ctrl_path or str(it.method.params.get("ctrl") or "")
        lock = ctrl_lock(ctrl) if ctrl else None
        if lock is not None and not lock.acquire(blocking=False):
            self._emit(it.path, "queued", None, f"Waiting: another namespace on {ctrl} is being erased...")
            lock.acquire()
        try:
            if self.cancel_all_flag.is_set() or job.cancel.is_set():
                self._emit(it.path, "cancelled", None, "Cancelled before it started; nothing was changed.")
                res = JobResult(it.path, CANCELLED, error="cancelled before it started")
            else:
                try:
                    res = JobResult(it.path, OK, report=job.run())
                except verify.Cancelled:
                    res = JobResult(it.path, CANCELLED, error="cancelled")
                except EraseError as e:
                    res = JobResult(it.path, ERROR, error=str(e))
                except Exception as e:                  # noqa: BLE001 - one job must never stop the others
                    log.error("job for %s crashed:\n%s", it.path, traceback.format_exc())
                    res = JobResult(it.path, ERROR, error=f"Unexpected error: {e}")
        finally:
            if lock is not None:
                lock.release()
        self._record(it.path, res)

    def _record(self, path: str, res: JobResult) -> None:
        with self._lock:
            self.results[path] = res
            self.stages[path] = "finished"
        self._release(path)              # this drive (and what its command covered) is free again
        if self._done_cb:
            try:
                self._done_cb(path, res)
            except Exception:                           # noqa: BLE001
                log.exception("job-done callback failed")

    def _finish(self) -> None:
        self.finished_at = datetime.now(timezone.utc)
        self._release()
        try:
            self._write_covered_reports()
        except Exception:                               # noqa: BLE001
            log.exception("could not write the reports of covered drives")
        try:
            remember_erased(self)
        except Exception:                               # noqa: BLE001
            log.exception("could not update the erased-drives list")
        try:
            self.summary = summarize(self)
            if self.write_summary:
                self.summary_file = write_summary(self.summary, self.report_dir)
                self.summary["report_file"] = self.summary_file
        except Exception:                               # noqa: BLE001
            log.exception("could not write the batch summary")
        self._done.set()
        if self._finished_cb:
            try:
                self._finished_cb(self)
            except Exception:                           # noqa: BLE001
                log.exception("batch-finished callback failed")

    # -- results -------------------------------------------------------
    def result_for(self, it: BatchItem) -> JobResult:
        """Result of a planned item, including covered and conflicting ones."""
        if it.status == RUN:
            return self.results.get(it.path) or JobResult(it.path, NOT_RUN, error="did not run")
        if it.status == CONFLICT:
            return JobResult(it.path, NOT_RUN, error=it.note)
        owner = self.results.get(it.covered_by)
        if owner is None:
            return JobResult(it.path, NOT_RUN, error=it.note)
        if owner.report is None:
            return JobResult(it.path, owner.status, error=f"{it.covered_by}: {owner.error}")
        rep = self.covered_reports.get(it.path) or covered_report(owner.report, it)
        return JobResult(it.path, OK, report=rep)

    def _write_covered_reports(self) -> None:
        """A drive erased by another drive's command (NVMe namespace) gets a report file of its own,
        with its own identity, so its certificate can be rebuilt after an app restart."""
        for it in self.plan.covered:
            owner = self.results.get(it.covered_by)
            if owner is None or owner.report is None:
                continue
            rep = covered_report(owner.report, it)
            started = rep.get("started_utc", "").replace("-", "").replace(":", "")[:15] + "Z"
            name = _safe_name("_".join(x for x in (started, it.drive.kname, it.drive.serial) if x))
            rep["report_file"] = save_report(name, rep, render_text_report(rep), self.report_dir)
            self.covered_reports[it.path] = rep


def covered_report(owner_rep: dict, it: "BatchItem") -> dict:
    """The owner job's report as it applies to a drive its command also erased."""
    rep = dict(device_view(owner_rep, it.path))
    rep["drive"] = drive_info(it.drive)
    rep["covered_by"] = it.covered_by
    rep["report_file"] = ""
    return rep


def device_view(rep: dict, path: str) -> dict:
    """The job report as it applies to one of the devices it erased: that device's own verdict.
    If the drive did not confirm the erase, the job's 'failed' stands for every device."""
    if not (rep.get("evidence") or {}).get("drive_reported_success", True):
        return rep
    v = next((x for x in rep.get("verification", []) if x.get("device") == path), None)
    if v is None:
        return rep
    return dict(rep, level=v["verdict"]["level"], headline=v["verdict"]["headline"])


class JobManager:
    """Every batch of the session (running, queued, finished) for the Jobs view."""

    def __init__(self) -> None:
        self.batches: List[BatchRunner] = []
        self._n = 0

    def add(self, br: BatchRunner) -> BatchRunner:
        if not br.number:
            self._n += 1
            br.number = self._n
        self.batches.append(br)
        return br

    def start(self, br: BatchRunner) -> BatchRunner:
        """Claim + start; on DriveInUse nothing is added and nothing runs. The batch number is set
        before the workers start, so progress callbacks can rely on it."""
        br.number = self._n + 1
        try:
            br.start()
        except DriveInUse:
            br.number = 0
            raise
        self._n = br.number
        return self.add(br)

    def active_jobs(self) -> int:
        """Jobs running or still queued, over all batches."""
        return sum(1 for br in self.batches for p in br.jobs if p not in br.results)

    def any_active(self) -> bool:
        return any(br.running for br in self.batches)

    def clear_finished(self) -> List[BatchRunner]:
        gone = [br for br in self.batches if not br.running]
        self.batches = [br for br in self.batches if br.running]
        return gone


# ---------------------------------------------------------------------------
def remember_erased(br: "BatchRunner") -> List[str]:
    """Session memory of erased drives (RAM only, see erased_registry).

    Recorded: proven-empty / verified / unverified results, also for drives covered by another
    job's command (with their own per-device verdict). A job that ran and ended failed /
    inconclusive / with an error drops an older entry for that drive. Cancelled jobs change nothing:
    a drive that was empty before a cancelled attempt is still empty. Dry runs are never recorded
    (demo runs are, marked as demo). Returns the paths that were recorded."""
    done = []
    for it in br.plan.items:
        r = br.result_for(it)
        if r.status == OK and r.report is not None:
            view = device_view(r.report, it.path)       # a job's level is the worst of all its devices
            if erased_registry.record(it.drive, view, it.method, demo=br.demo) is not None:
                done.append(it.path)
            elif view.get("level") in ("failed", "inconclusive"):
                erased_registry.forget(it.drive)
        elif r.status == ERROR:
            erased_registry.forget(it.drive)
    return done


def _category(r: JobResult) -> str:
    if r.status == OK and r.report is not None:
        lv = r.report.get("level", "inconclusive")
        return "verified" if lv in GOOD_LEVELS else lv
    if r.status == CANCELLED:
        return "cancelled"
    if r.status == NOT_RUN:
        return "not erased"
    return "failed"


CATEGORY_ORDER = ["failed", "not erased", "cancelled", "inconclusive", "unverified", "verified"]


def headline_for(entries: List[dict]) -> str:
    n = len(entries)
    counts: Dict[str, int] = {}
    for e in entries:
        counts[e["category"]] = counts.get(e["category"], 0) + 1
    good = counts.pop("verified", 0)
    if good == n:
        head = f"All {n} drives verified" if n > 1 else "Drive verified"
    else:
        head = f"{good} of {n} verified"
    rest = [f"{counts[c]} {c}" for c in CATEGORY_ORDER if counts.get(c)]
    return head + (", " + ", ".join(rest) if rest else "")


def sort_key(entry: dict) -> tuple:
    """Worst first: failures on top."""
    return (CATEGORY_ORDER.index(entry["category"]), entry["path"])


def summarize(br: BatchRunner) -> dict:
    entries = []
    for it in br.plan.items:
        r = br.result_for(it)
        rep = r.report or {}
        entries.append({
            "path": it.path, "model": it.drive.model, "serial": it.drive.serial, "size_bytes": it.drive.size,
            "transport": it.drive.transport,
            "method": {"id": it.method.id, "label": it.method.label, "affects": list(it.method.affects)},
            "plan": it.status, "covered_by": it.covered_by, "note": it.note, "also_erased": list(it.extra),
            "status": r.status, "level": r.level, "category": _category(r),
            "headline": rep.get("headline") or r.error or r.status,
            "error": r.error, "report_file": rep.get("report_file", ""),
            "dry_run": bool(rep.get("dry_run")),
        })
    entries.sort(key=sort_key)
    reports = [r.report for r in br.results.values() if r.report]
    dry = bool(reports) and all(r.get("dry_run") for r in reports)
    return {
        "tool": "DriveSanitizer", "kind": "batch", "version": __version__,
        "stamp": br.started.strftime("%Y%m%dT%H%M%SZ"),
        "started_utc": br.started.isoformat(timespec="seconds"),
        "finished_utc": (br.finished_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
        "headline": headline_for(entries),
        "options": vars(br.options), "max_parallel": br.max_parallel, "jobs": len(br.jobs),
        "drives": entries,
        "errors": [{"path": e["path"], "error": e["error"]} for e in entries if e["status"] == ERROR],
        "skipped": [{"path": e["path"], "reason": e["note"], "covered_by": e["covered_by"]}
                    for e in entries if e["plan"] in (COVERED, CONFLICT)],
        "extra_affected": br.plan.extra_affected,
        "dry_run": dry,
    }


def render_summary(s: dict) -> str:
    L = ["DriveSanitizer batch report", "=" * 27, "",
         f"Result    : {s['headline']}",
         f"Started   : {s['started_utc']}", f"Finished  : {s['finished_utc']}",
         f"Mode      : " + ("one drive at a time" if s["max_parallel"] == 1 else
                            f"up to {s['max_parallel']} drives at the same time"),
         "Options   : " + ", ".join(f"{k}={'yes' if v else 'no'}" for k, v in s["options"].items())]
    if s.get("dry_run"):
        L.append("*** DRY RUN / DEMO: nothing was actually erased ***")
    L += ["", "Drives (worst first):"]
    for e in s["drives"]:
        L += ["",
              f"  {e['path']}  [{e['level']}]  {e['headline']}",
              f"      Drive  : {e['model'] or '?'}  serial {e['serial'] or '-'}  {human_size(e['size_bytes'])}",
              f"      Method : {e['method']['label']}"]
        if e["note"]:
            L.append(f"      Note   : {e['note']}")
        if e["also_erased"]:
            L.append(f"      Also erased (not selected): {', '.join(e['also_erased'])}")
        if e["error"] and e["status"] != OK:
            L.append(f"      Error  : {e['error']}")
        L.append(f"      Report : {e['report_file'] or '-'}")
    if s["errors"]:
        L += ["", "Errors:"] + [f"  ! {x['path']}: {x['error']}" for x in s["errors"]]
    if s["skipped"]:
        L += ["", "Not run separately:"] + [f"  - {x['path']}: {x['reason']}" for x in s["skipped"]]
    if s["extra_affected"]:
        L += ["", "Erased although not selected:"] + [
            f"  - {p} (by the command for {by})" for p, by in s["extra_affected"].items()]
    return "\n".join(L) + "\n"


def write_summary(s: dict, report_dir: Optional[str] = None) -> str:
    return save_report(f"batch_{s['stamp']}", s, render_summary(s), report_dir)
