"""Runs one erase job: re-check safety, release the drive, erase, re-read, verify, report."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from . import __version__
from . import drives as drives_mod
from . import hostinfo, probe, protect, verify
from .devio import MiB, RawDevice, aligned_buffer
from .model import Drive, Method, human_size, human_time
from .protect import Busy, Env
from .util import CmdResult, Runner

ATA_TEMP_PASSWORD = "DriveSanitizer"   # only ever set for the duration of a Security Erase
STAGES = [("prepare", "Safety checks"), ("snapshot", "Record fingerprint"), ("erase", "Erase"),
          ("settle", "Re-read drive"), ("zero", "Zero fill"), ("verify", "Verify"), ("report", "Report")]

ProgressFn = Callable[[str, Optional[float], str], None]   # (stage, fraction|None, message)

# Several jobs may run at the same time (batch erase). Their "prepare" stage (fresh discovery,
# protection re-check, umount / swapoff / dmsetup remove / mdadm --stop) is serialized through this
# lock: the second job then sees the system *after* the first one released shared mounts, dm and md
# devices, instead of racing it (e.g. stopping an array that is already being stopped).
PREPARE_LOCK = threading.Lock()
# Version of the JSON report layout. The app reloads reports of this schema after a restart and
# rebuilds certificates from them, so the report must stay self-contained.
REPORT_SCHEMA = "drivesanitizer-report/1"


def drive_info(d: Drive) -> dict:
    """Everything about a drive's identity a report / certificate needs (no live objects)."""
    return {"path": d.path, "kname": d.kname, "model": d.model, "vendor": d.vendor, "serial": d.serial,
            "wwn": d.wwn, "size_bytes": d.size, "transport": d.transport, "kind": d.kind_label,
            "rotational": d.rotational, "removable": d.removable, "logical_sector_bytes": d.logical_sector,
            "firmware": str(d.info.get("ata_firmware") or d.info.get("nvme_firmware") or "")}
_REPORT_NAME_LOCK = threading.Lock()


class EraseError(Exception):
    pass


class Options:
    def __init__(self, verify: bool = True, zero_fill: bool = False, thorough: bool = False):
        self.verify = verify          # read back the whole drive afterwards
        self.zero_fill = zero_fill    # finish with a zero pass so the result is *provable*
        self.thorough = thorough      # probe every 4 KiB block for structure, not 1 per 64 KiB


# ---------------------------------------------------------------------------
def unfreeze(runner: Runner) -> CmdResult:
    """Suspend to RAM and wake after a few seconds; most BIOSes do not re-freeze on resume."""
    if runner.have("rtcwake"):
        r = runner.run(["rtcwake", "-m", "mem", "-s", "6"], timeout=90, destructive=True)
    else:
        r = CmdResult(["rtcwake"], 127, "", "rtcwake is not installed")
    time.sleep(2)
    return r


def _worst(levels: List[str]) -> str:
    order = ["failed", "inconclusive", "unverified", "verified", "proven-empty"]
    return min(levels, key=order.index)


class Job:
    def __init__(self, drive: Drive, method: Method, options: Options, env: Env, runner: Runner,
                 progress: Optional[ProgressFn] = None, cancel: Optional[threading.Event] = None,
                 report_dir: Optional[str] = None):
        self.drive, self.method, self.options = drive, method, options
        self.env, self.runner = env, runner
        self._progress = progress or (lambda *a: None)
        self.cancel = cancel or threading.Event()
        self.report_dir = report_dir
        self.cmdlog: List[dict] = []
        self.warnings: List[str] = []
        self.evidence_ok = False
        self.evidence_text = ""
        self.affected: List[Drive] = []
        self.wipefs: Dict[str, str] = {}      # device -> what the leftover-signature check found
        self.started = datetime.now(timezone.utc)

    # -- small helpers ---------------------------------------------------
    def stage(self, name: str, frac: Optional[float] = None, msg: str = "") -> None:
        self._progress(name, frac, msg)

    def _run(self, argv, destructive: bool = False, timeout: Optional[float] = None) -> CmdResult:
        r = self.runner.run(argv, destructive=destructive, timeout=timeout)
        if destructive or not r.ok:
            self.cmdlog.append({"argv": [str(a) for a in argv], "rc": r.rc, "destructive": destructive,
                                "stderr": r.err.strip()[:300]})
        return r

    def _blocking(self, argv, est: Optional[int], destructive: bool = True) -> CmdResult:
        """Run a command that blocks for a long time; tick time-based progress meanwhile."""
        stop = threading.Event()
        t0 = time.monotonic()

        def tick() -> None:
            while not stop.wait(1.0):
                el = time.monotonic() - t0
                frac = min(0.97, el / est) if est else None
                self.stage("erase", frac, f"Drive is erasing... {human_time(el)} elapsed"
                           + (f" (about {human_time(est)} expected)" if est else ""))

        th = threading.Thread(target=tick, daemon=True)
        th.start()
        try:
            return self._run(argv, destructive=destructive)
        finally:
            stop.set()
            th.join(timeout=2)

    # -- main flow -------------------------------------------------------
    def run(self) -> dict:
        self.started = datetime.now(timezone.utc)      # a queued batch job may start much later
        if not PREPARE_LOCK.acquire(blocking=False):
            self.stage("prepare", None, "Waiting for another drive's safety checks to finish...")
            PREPARE_LOCK.acquire()
        try:
            self.check_cancel()           # cancelled while waiting: release nothing, touch nothing
            self.stage("prepare", None, "Re-checking that this drive is safe to erase...")
            self.prepare()
        finally:
            PREPARE_LOCK.release()
        fps: Dict[str, verify.Fingerprint] = {}
        if self.options.verify:
            self.stage("snapshot", None, "Recording what is on the drive before the erase...")
            fps = self.capture()
        self.check_cancel()
        self.stage("erase", None, "Starting erase. Do not power off or unplug the drive.")
        self.erase()
        self.stage("settle", None, "Letting the system re-read the drive...")
        self.settle()
        if self.options.zero_fill and self.method.kind != "software":
            self.stage("zero", 0.0, "Writing zeros so the result can be proven...")
            self.zero()
        verdicts: List[Tuple[str, verify.Verdict, Optional[verify.ScanResult]]] = []
        if self.options.verify:
            verdicts = self.verify(fps)
        report = self.build_report(fps, verdicts)
        self.stage("report", None, "Saving report...")
        report["report_file"] = self.write_report(report)
        self.stage("done", 1.0, report["headline"])
        return report

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise verify.Cancelled()

    # -- 1. prepare ------------------------------------------------------
    def _fresh(self) -> Dict[str, Drive]:
        # Every disk is listed and protection-checked as before; only the drives this command
        # touches are probed, so no IDENTIFY / id-ctrl goes to a drive another job is erasing.
        fresh = drives_mod.discover(self.env, self.runner,
                                    probe_only=set(self.method.affects) | {self.drive.path})
        return {d.path: d for d in fresh}

    def prepare(self) -> None:
        by_path = self._fresh()
        affected: List[Drive] = []
        for path in self.method.affects:
            cur = by_path.get(path)
            if cur is None:
                raise EraseError(f"{path} is no longer present. Aborting before anything was changed.")
            if cur.protected:
                raise EraseError(f"BLOCKED: {path} is protected and cannot be erased "
                                 f"({cur.protected[0]}). Nothing was changed.")
            if cur.readonly:
                raise EraseError(f"{path} is read-only.")
            if cur.sanitize_in_progress:
                raise EraseError(f"{path} is already running a sanitize operation. Wait for it to finish.")
            affected.append(cur)
        me = by_path.get(self.drive.path)
        if me is None:
            raise EraseError(f"{self.drive.path} is no longer present. Aborting before anything was changed.")
        if (me.serial, me.size, me.model) != (self.drive.serial, self.drive.size, self.drive.model):
            raise EraseError("The drive at this path is no longer the one you selected "
                             "(model/serial/size changed). Aborting; please refresh and select again.")
        if not any(m.id == self.method.id for m in me.methods):
            raise EraseError("This erase method is no longer available for the drive "
                             "(it may have become frozen or locked). Please refresh.")
        self.affected = affected
        self.release(affected)

    def release(self, affected: List[Drive]) -> None:
        order = {"mount": 0, "swap": 1, "dm": 2, "md": 3}
        todo = sorted((b for d in affected for b in d.busy), key=lambda b: order.get(b.kind, 9))
        for b in todo:
            self.stage("prepare", None, f"Releasing: {b.detail}")
            if b.kind == "mount":
                r = self._run(["umount", b.target], destructive=True)
            elif b.kind == "swap":
                r = self._run(["swapoff", b.target], destructive=True)
            elif b.kind == "dm":
                r = self._run(["dmsetup", "remove", "--retry", b.target], destructive=True)
            else:
                r = self._run(["mdadm", "--stop", b.target], destructive=True)
            if not r.ok and self.runner.allow_raw_writes:
                raise EraseError(f"Could not release \u201c{b.detail}\u201d: {r.err.strip() or r.out.strip()}. "
                                 "Close whatever is using the drive and try again.")
        if todo and self.runner.allow_raw_writes:
            again = drives_mod.list_disks(self.runner)
            protect.compute(self.env, again)
            names = {d.kname for d in affected}
            left = [b for d in again if d.kname in names for b in d.busy]
            if left:
                raise EraseError("The drive is still in use: " + "; ".join(b.detail for b in left))

    # -- 2. fingerprint --------------------------------------------------
    def capture(self) -> Dict[str, verify.Fingerprint]:
        out: Dict[str, verify.Fingerprint] = {}
        for d in self.affected:
            try:
                with RawDevice(d.path) as dev:
                    out[d.path] = verify.capture_fingerprint(dev, cancel=self.cancel)
            except OSError as e:
                self.warnings.append(f"Could not record a pre-erase fingerprint of {d.path}: {e}")
        return out

    # -- 3. erase --------------------------------------------------------
    def erase(self) -> None:
        kind = self.method.kind
        fn = {"nvme-sanitize": self._nvme_sanitize, "nvme-format": self._nvme_format,
              "ata-sanitize": self._ata_sanitize, "ata-secure-erase": self._ata_secure_erase,
              "scsi-sanitize": self._scsi_sanitize, "software": self._software}.get(kind)
        if fn is None:
            raise EraseError(f"Unknown method kind {kind}")
        fn()

    # NVMe ------------------------------------------------------------
    def _nvme_state(self, ctrl: str) -> dict:
        return probe.read_sanitize_log(self.runner, ctrl)

    def _nvme_sanitize(self) -> None:
        p = self.method.params
        ctrl, act = str(p["ctrl"]), int(p["sanact"])
        st = self._nvme_state(ctrl)
        if st["state"] == "in-progress":
            raise EraseError("A sanitize operation is already running on this controller.")
        if st["state"] == "failed":
            self.stage("erase", None, "Clearing a previous failed sanitize...")
            self._run(["nvme", "sanitize", ctrl, "-a", "1"], destructive=True)
        argv = ["nvme", "sanitize", ctrl, "-a", str(act)]
        if act == 3:
            argv += ["-n", "1", "-p", "0"]
        r = self._run(argv, destructive=True)
        if not r.ok:
            raise EraseError(f"nvme sanitize failed: {(r.err or r.out).strip()[:300]}")
        seen_progress = False
        t0 = time.monotonic()
        while True:
            time.sleep(0.5 if self.runner.allow_raw_writes else 0)
            st = self._nvme_state(ctrl)
            if st["state"] == "in-progress":
                seen_progress = True
                self.stage("erase", st["frac"], f"Drive is sanitizing: {st['frac'] * 100:.0f}% "
                                                f"({human_time(time.monotonic() - t0)} elapsed)")
                time.sleep(1.5)
                continue
            if st["state"] == "failed":
                raise EraseError("The drive reported that the sanitize operation FAILED.")
            if st["state"] == "ok" or not self.runner.allow_raw_writes:
                break
            # 'never' / 'unknown': the log may lag the command for a moment; allow a grace window,
            # then refuse to claim success rather than guess.
            if time.monotonic() - t0 > 20 and not seen_progress:
                raise EraseError(f"The drive never reported that the sanitize started or finished "
                                 f"(status: {st['state']}). Not treating this as a successful erase.")
            time.sleep(1.0)
        self.evidence_ok = True
        ss = st["sstat"]
        self.evidence_text = ("Drive reports: sanitize completed successfully"
                              + (f" (SSTAT=0x{ss:04x})." if ss is not None else "."))
        self.stage("erase", 1.0, "Drive reports the sanitize is complete.")

    def _nvme_format(self) -> None:
        p = self.method.params
        argv = ["nvme", "format", str(p["ns"]), "-s", str(p["ses"]), "-l", str(p["lbaf"])]
        r = self._blocking(argv + ["--force"], self.method.est_seconds)
        if not r.ok and any(w in r.text.lower() for w in ("unrecognized", "unknown option", "invalid option")):
            r = self._blocking(argv, self.method.est_seconds)
        if not r.ok:
            raise EraseError(f"nvme format failed: {(r.err or r.out).strip()[:300]}")
        self.evidence_ok = True
        self.evidence_text = "Drive reports: NVM Format command completed successfully."

    # ATA -------------------------------------------------------------
    def _ata_sanitize(self) -> None:
        p = self.method.params
        dev, action = str(p["dev"]), str(p["action"])
        flag = {"crypto-scramble": ["--sanitize-crypto-scramble"], "block-erase": ["--sanitize-block-erase"],
                "overwrite": ["--sanitize-overwrite", "0"]}[action]
        r = self._run(["hdparm", "--yes-i-know-what-i-am-doing"] + flag + [dev], destructive=True)
        if not r.ok:
            raise EraseError(f"hdparm sanitize failed: {(r.err or r.out).strip()[:300]}")
        t0 = time.monotonic()
        while True:
            time.sleep(1.0 if self.runner.allow_raw_writes else 0)
            st = probe.parse_hdparm_sanitize_status(self._run(["hdparm", "--sanitize-status", dev]).text)
            if st["state"] == "in-progress":
                pct = st["percent"]
                self.stage("erase", (pct / 100.0) if pct is not None else None,
                           f"Drive is sanitizing... {human_time(time.monotonic() - t0)} elapsed")
                time.sleep(2.0)
                continue
            if st["state"] == "failed":
                raise EraseError("The drive reported that the sanitize operation FAILED.")
            if not self.runner.allow_raw_writes or st["state"] == "ok":
                break
            raise EraseError("The drive did not confirm that the sanitize completed "
                             f"(status: {st['state']}).")
        self.evidence_ok = True
        self.evidence_text = "Drive reports: last sanitize operation completed without error."
        self.stage("erase", 1.0, "Drive reports the sanitize is complete.")

    def _ata_secure_erase(self) -> None:
        p = self.method.params
        dev, enh = str(p["dev"]), bool(p["enhanced"])
        r = self._run(["hdparm", "--user-master", "u", "--security-set-pass", ATA_TEMP_PASSWORD, dev],
                      destructive=True)
        if not r.ok:
            raise EraseError(f"Could not set the temporary ATA password: {(r.err or r.out).strip()[:300]}")
        try:
            argv = ["hdparm", "--user-master", "u",
                    "--security-erase-enhanced" if enh else "--security-erase", ATA_TEMP_PASSWORD, dev]
            r = self._blocking(argv, self.method.est_seconds)
            if not r.ok:
                raise EraseError(f"ATA Security Erase failed: {(r.err or r.out).strip()[:300]}")
            self.evidence_ok = True
            self.evidence_text = "Drive reports: ATA Security Erase command completed successfully."
        finally:
            self._ata_clear_password(dev)

    def _ata_clear_password(self, dev: str) -> None:
        """Never leave the drive locked with our temporary password."""
        info = probe.parse_hdparm_identify(self._run(["hdparm", "-I", dev]).text)
        if info.get("security_enabled"):
            self._run(["hdparm", "--user-master", "u", "--security-disable", ATA_TEMP_PASSWORD, dev],
                      destructive=True)
            info = probe.parse_hdparm_identify(self._run(["hdparm", "-I", dev]).text)
            if info.get("security_enabled") and self.runner.allow_raw_writes:
                self.warnings.append(
                    f"The drive still has the temporary ATA password \u201c{ATA_TEMP_PASSWORD}\u201d set. "
                    f"Run: hdparm --user-master u --security-disable {ATA_TEMP_PASSWORD} {dev}")
                self.evidence_ok = False
                self.evidence_text += " WARNING: temporary password could not be removed."

    # SCSI ------------------------------------------------------------
    def _scsi_sanitize(self) -> None:
        p = self.method.params
        act = {"crypto": ["--crypto"], "block": ["--block"], "overwrite": ["--overwrite", "--zero"]}[str(p["action"])]
        # Default sg_sanitize behaviour: SANITIZE with IMMED, then poll REQUEST SENSE until the
        # progress indication ends. (--wait would block on one very long SCSI command and can time out.)
        argv = ["sg_sanitize"] + act + ["--quick", str(p["dev"])]
        r = self._blocking(argv, self.method.est_seconds)
        if not r.ok:
            raise EraseError(f"sg_sanitize failed: {(r.err or r.out).strip()[:300]}")
        self.evidence_ok = True
        self.evidence_text = "Drive reports: SCSI SANITIZE completed (command returned success)."

    # software --------------------------------------------------------
    def _software(self) -> None:
        if not self.runner.allow_raw_writes:
            self.evidence_ok = True
            self.evidence_text = "DRY-RUN: no data was written."
            return
        n = len(self.affected)
        for i, d in enumerate(self.affected):
            with RawDevice(d.path, write=True) as dev:
                self._zero_device(dev, "erase", f"Overwriting {d.path}", i, n)
        self.evidence_ok = True
        self.evidence_text = ("Software overwrite finished. This cannot reach over-provisioned or "
                              "remapped flash on an SSD.")

    def _zero_device(self, dev: RawDevice, stage: str, label: str, idx: int = 0, n: int = 1) -> None:
        chunk = 8 * MiB
        buf = aligned_buffer(chunk)           # anonymous mmap is zero-filled
        t0 = time.monotonic()
        off = 0
        try:
            while off < dev.size:
                self.check_cancel()
                ln = min(chunk, dev.size - off)
                w = dev.write_from(buf, off, ln)
                if w <= 0:
                    raise EraseError(f"Write failed at byte {off}")
                off += w
                el = max(time.monotonic() - t0, 1e-6)
                self.stage(stage, (idx + off / dev.size) / n,
                           f"{label}: {human_size(off)} of {human_size(dev.size)}  ({off / el / MiB:.0f} MB/s)")
            dev.flush()
        finally:
            buf.close()

    def zero(self) -> None:
        if not self.runner.allow_raw_writes:
            return
        n = len(self.affected)
        for i, d in enumerate(self.affected):
            with RawDevice(d.path, write=True) as dev:
                self._zero_device(dev, "zero", f"Zero fill {d.path}", i, n)

    # -- 4. settle -------------------------------------------------------
    def settle(self) -> None:
        for d in self.affected:
            self._run(["blockdev", "--flushbufs", d.path])
            self._run(["blockdev", "--rereadpt", d.path])
        if self.method.kind.startswith("nvme"):
            ctrl = str(self.method.params.get("ctrl") or self.drive.ctrl_path)
            if ctrl:
                self._run(["nvme", "ns-rescan", ctrl])
        self._run(["udevadm", "settle", "--timeout=10"])
        if self.runner.allow_raw_writes:
            time.sleep(1)

    # -- 5. verify -------------------------------------------------------
    def verify(self, fps) -> List[Tuple[str, verify.Verdict, Optional[verify.ScanResult]]]:
        out = []
        n = len(self.affected)
        for i, d in enumerate(self.affected):
            self.check_cancel()
            stride = verify.BLOCK if self.options.thorough else verify.STRIDE

            def prog(frac: float, mbps: float, i=i, d=d) -> None:
                self.stage("verify", (i + frac) / n,
                           f"Reading back every sector of {d.path}: {frac * 100:.0f}%  ({mbps:.0f} MB/s)")

            try:
                with RawDevice(d.path) as dev:
                    scan = verify.full_scan(dev, fps.get(d.path), stride=stride, progress=prog,
                                            cancel=self.cancel)
            except OSError as e:
                out.append((d.path, verify.Verdict("inconclusive", f"Could not read {d.path}: {e}"), None))
                continue
            v = verify.judge(scan, fps.get(d.path))
            if v.passed:       # leftover filesystem / partition signatures also count as failure
                w = self._run(["wipefs", "--no-act", "--json", d.path])
                if w.ok and '"offset"' in w.out and '"type"' in w.out:
                    self.wipefs[d.path] = "signature found: " + w.out.strip()[:300]
                    v = verify.Verdict("failed", "FAILED: a filesystem/partition signature is still present",
                                       v.lines + [w.out.strip()[:300]])
                elif w.ok:
                    self.wipefs[d.path] = "no filesystem or partition signature found (wipefs)"
                else:
                    self.wipefs[d.path] = f"wipefs could not run (rc {w.rc}): {w.err.strip()[:120]}"
            else:
                self.wipefs[d.path] = "not checked (the read-back had already failed)"
            out.append((d.path, v, scan))
        return out

    # -- 6. report -------------------------------------------------------
    def build_report(self, fps, verdicts) -> dict:
        caveats = []
        if not self.method.purge:
            caveats.append("Software overwrite is NIST 800-88 'Clear', not 'Purge'. On SSDs hidden flash "
                           "(over-provisioning, remapped blocks) is out of reach.")
        caveats.append("Read-back verification covers user-addressable sectors only. Hidden flash can only "
                       "be attested by the drive's own completion report (see 'evidence').")
        if not self.evidence_ok:
            level = "failed"
            headline = "FAILED: the drive did not confirm that the erase completed"
        elif not self.options.verify:
            level = "unverified"
            headline = "Erase command completed; read-back verification was skipped"
        else:
            level = _worst([v.level for _, v, _ in verdicts]) if verdicts else "inconclusive"
            headline = next((v.headline for _, v, _ in verdicts if v.level == level), "Verification incomplete")
        return {
            "schema": REPORT_SCHEMA, "tool": "DriveSanitizer", "version": __version__,
            "started_utc": self.started.isoformat(timespec="seconds"),
            "finished_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "level": level, "headline": headline,
            "drive": drive_info(self.drive),
            "method": self.method.to_json(), "options": vars(self.options),
            "evidence": {"drive_reported_success": self.evidence_ok, "text": self.evidence_text},
            "verification": [{"device": p, "verdict": v.to_json(), "wipefs": self.wipefs.get(p, ""),
                              "fingerprint": fps[p].to_json() if p in fps else None,
                              "scan": s.to_json() if s else None} for p, v, s in verdicts],
            "commands": self.cmdlog, "warnings": self.warnings, "caveats": caveats,
            "host": hostinfo.host_info(),
            "dry_run": not self.runner.allow_raw_writes,
        }

    def _report_dirs(self) -> List[str]:
        return report_dirs(self.report_dir)

    def report_name(self) -> str:
        # Device name *and* serial: USB bridges often report identical (or no) serials.
        parts = [self.started.strftime('%Y%m%dT%H%M%SZ'), self.drive.kname or "drive"]
        if self.drive.serial:
            parts.append(self.drive.serial)
        return _safe_name("_".join(parts))

    def write_report(self, rep: dict) -> str:
        return save_report(self.report_name(), rep, render_text_report(rep), self.report_dir)


# -- report files (shared by single jobs and batch summaries) -----------------
def report_dirs(report_dir: Optional[str] = None) -> List[str]:
    """Where reports go, in order of preference; the first writable one wins."""
    c = [report_dir] if report_dir else []
    c += [os.environ.get("DRIVESANITIZER_REPORT_DIR", ""), "/var/log/drivesanitizer",
          os.path.expanduser("~/drivesanitizer-reports"), tempfile.gettempdir()]
    return [x for x in c if x]


def _safe_name(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_.+" else "_" for ch in s).strip(".") or "report"


def save_report(name: str, rep: dict, text: str, report_dir: Optional[str] = None) -> str:
    """Write ``<name>.txt`` and ``<name>.json``; never overwrites an existing report
    (a clash, e.g. two jobs in the same second with the same serial, gets ``-2``, ``-3``...).
    Returns the path of the .txt file, or "" if no directory was writable."""
    for d in report_dirs(report_dir):
        try:
            os.makedirs(d, exist_ok=True)
            with _REPORT_NAME_LOCK:
                i = 1
                while True:
                    base = os.path.join(d, name if i == 1 else f"{name}-{i}")
                    if not os.path.exists(base + ".json"):
                        try:
                            fd = os.open(base + ".txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                            break
                        except FileExistsError:
                            pass
                    i += 1
            with os.fdopen(fd, "w") as f:
                f.write(text)
            with open(base + ".json", "w") as f:
                json.dump(rep, f, indent=2, default=str)
            return base + ".txt"
        except OSError:
            continue
    return ""


def render_text_report(rep: dict) -> str:
    d, m = rep["drive"], rep["method"]
    L = ["DriveSanitizer erase report", "=" * 28, "",
         f"Result    : {rep['headline']}  [{rep['level']}]",
         f"Drive     : {d['model']}  serial {d['serial'] or '-'}  {human_size(d['size_bytes'])}  ({d['path']})",
         f"Method    : {m['label'] if 'label' in m else m['id']}",
         f"Started   : {rep['started_utc']}", f"Finished  : {rep['finished_utc']}"]
    if rep.get("dry_run"):
        L.append("*** DRY RUN: nothing was actually erased ***")
    L += ["", "Evidence from the drive:", "  " + (rep["evidence"]["text"] or "none")]
    for v in rep["verification"]:
        L += ["", f"Verification of {v['device']}:  {v['verdict']['headline']}"]
        L += ["  - " + x for x in v["verdict"]["details"]]
    if rep["warnings"]:
        L += ["", "Warnings:"] + ["  ! " + w for w in rep["warnings"]]
    L += ["", "Limits of this verification:"] + ["  - " + c for c in rep["caveats"]]
    return "\n".join(L) + "\n"
