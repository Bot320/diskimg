"""Batch erase: planning, the runner, the prepare lock and report naming.

No test here opens a real block device: jobs either stub every device-touching stage or run with
a MockRunner (which never executes anything) and ``verify=False``.
"""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone

from drivesanitizer import batch, demo, drives, eraser, verify
from drivesanitizer.batch import BatchItem, BatchRunner, plan
from drivesanitizer.eraser import EraseError, Job, Options
from drivesanitizer.model import Drive, Method
from drivesanitizer.protect import Env
from drivesanitizer.util import CmdResult, MockRunner


def drv(name, serial="", transport="sata", **kw):
    return Drive(kname=name, path=f"/dev/{name}", model=f"Model {name}", serial=serial, size=10 ** 9,
                 transport=transport, **kw)


def meth(mid, kind, affects, label=None, **params):
    return Method(mid, label or mid, kind, "", dict(params), 5, list(affects))


# ---------------------------------------------------------------------------
class Planning(unittest.TestCase):
    def test_nvme_sanitize_covers_selected_sibling_and_reports_unselected_one(self):
        n1, n2, n3 = drv("nvme0n1", transport="nvme"), drv("nvme0n2", transport="nvme"), drv("nvme0n3", transport="nvme")
        san = meth("nvme-sanitize-crypto", "nvme-sanitize", [n1.path, n2.path, n3.path], ctrl="/dev/nvme0")
        fmt = meth("nvme-format-user", "nvme-format", [n2.path])
        sda = drv("sda")
        p = plan([BatchItem(n1, san), BatchItem(n2, fmt), BatchItem(sda, meth("sw", "software", [sda.path]))])
        self.assertEqual([i.path for i in p.runs], ["/dev/nvme0n1", "/dev/sda"])
        cov = p.item("/dev/nvme0n2")
        self.assertEqual(cov.status, batch.COVERED)
        self.assertEqual(cov.covered_by, "/dev/nvme0n1")
        self.assertIn("covered by /dev/nvme0n1", cov.note)
        self.assertIn("instead of", cov.note)                      # a different method had been chosen
        self.assertEqual(p.item("/dev/nvme0n1").extra, ["/dev/nvme0n3"])   # erased although not selected
        self.assertEqual(p.extra_affected, {"/dev/nvme0n3": "/dev/nvme0n1"})
        self.assertEqual(p.item("/dev/sda").extra, [])

    def test_later_method_overlapping_an_earlier_drive_is_not_run(self):
        n1, n2 = drv("nvme0n1", transport="nvme"), drv("nvme0n2", transport="nvme")
        fmt = meth("nvme-format-user", "nvme-format", [n1.path])
        san = meth("nvme-sanitize-crypto", "nvme-sanitize", [n1.path, n2.path])
        p = plan([BatchItem(n1, fmt), BatchItem(n2, san)])
        self.assertEqual([i.path for i in p.runs], ["/dev/nvme0n1"])
        c = p.item("/dev/nvme0n2")
        self.assertEqual(c.status, batch.CONFLICT)
        self.assertIn("NOT erased", c.note)
        self.assertEqual(p.extra_affected, {})

    def test_same_drive_twice_runs_once(self):
        a = drv("sda")
        m = meth("sw", "software", [a.path])
        p = plan([BatchItem(a, m), BatchItem(a, m)])
        self.assertEqual(len(p.runs), 1)
        self.assertEqual(p.items[1].status, batch.COVERED)

    def test_independent_drives_all_run(self):
        ds = [drv(n) for n in ("sda", "sdb", "sdc")]
        p = plan([BatchItem(d, meth("sw", "software", [d.path])) for d in ds])
        self.assertEqual(len(p.runs), 3)
        self.assertFalse(p.covered or p.conflicts or p.extra_affected)


# ---------------------------------------------------------------------------
class FakeJob(Job):
    """Fast job: real Job.run() flow (prepare lock, report writing) but nothing touches a device."""
    behaviour = {}            # path -> "ok" | "fail" | "crash" | "loop"
    log = []
    lock = threading.Lock()
    running = 0
    max_running = 0

    def prepare(self):
        self.affected = [Drive(kname=os.path.basename(p), path=p) for p in self.method.affects]

    def capture(self):          # never open a real device in a test
        return {}

    def zero(self):
        pass

    def erase(self):
        cls = FakeJob
        with cls.lock:
            cls.log.append(self.drive.path)
            cls.running += 1
            cls.max_running = max(cls.max_running, cls.running)
        try:
            how = cls.behaviour.get(self.drive.path, "ok")
            for i in range(5):
                self.stage("erase", i / 4, f"erasing {self.drive.path} {i}")
                if how == "loop":
                    self.check_cancel() if self.method.kind == "software" else None
                time.sleep(0.04)
            if how == "loop":
                for _ in range(200):
                    if self.method.kind == "software":
                        self.check_cancel()
                    time.sleep(0.01)
            if how == "fail":
                raise EraseError(f"drive {self.drive.path} said no")
            if how == "crash":
                raise RuntimeError("boom")
            self.evidence_ok = True
            self.evidence_text = "fake"
        finally:
            with cls.lock:
                cls.running -= 1

    def settle(self):
        pass

    def verify(self, fps):
        self.check_cancel()
        return [(d.path, verify.Verdict("verified", f"fake verified {d.path}", []), None)
                for d in self.affected]


class Runner_(unittest.TestCase):
    def setUp(self):
        FakeJob.behaviour, FakeJob.log, FakeJob.running, FakeJob.max_running = {}, [], 0, 0
        batch._reset_global_state_for_tests()
        self.dir = tempfile.mkdtemp(prefix="dsbatch-")
        self.runner = MockRunner()
        self.env = Env(runner=self.runner, own_paths=[])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _items(self, names, kind="software"):
        return [BatchItem(d, meth(f"m-{kind}", kind, [d.path], label=f"Label {kind}"))
                for d in (drv(n, serial=f"SER{n}") for n in names)]

    def _br(self, items, **kw):
        events = []
        kw.setdefault("progress", lambda *a: events.append(a))
        br = BatchRunner(plan(items), Options(verify=True), self.env, self.runner, job_cls=FakeJob,
                         report_dir=self.dir, **kw)
        return br, events

    def test_parallel_runs_everything_at_once_and_routes_progress(self):
        br, events = self._br(self._items(["sda", "sdb", "sdc"]))
        self.assertEqual(br.max_parallel, 3)
        br.run()
        self.assertTrue(br.wait(5))
        self.assertEqual(FakeJob.max_running, 3)
        self.assertEqual({r.status for r in br.results.values()}, {batch.OK})
        for path, stage, _frac, msg in events:
            if msg.startswith("erasing"):
                self.assertIn(path, msg)                     # every message reached its own card
        self.assertEqual({e[0] for e in events}, {"/dev/sda", "/dev/sdb", "/dev/sdc"})
        files = {r.report["report_file"] for r in br.results.values()}
        self.assertEqual(len(files), 3)
        self.assertTrue(all(os.path.exists(f) for f in files))

    def test_serial_runs_one_by_one_in_order(self):
        br, _ = self._br(self._items(["sdc", "sda", "sdb"]), max_parallel=1)
        br.run()
        self.assertEqual(FakeJob.max_running, 1)
        self.assertEqual(FakeJob.log, ["/dev/sdc", "/dev/sda", "/dev/sdb"])

    def test_one_failing_and_one_crashing_job_do_not_stop_the_others(self):
        FakeJob.behaviour = {"/dev/sda": "fail", "/dev/sdb": "crash"}
        for mp in (None, 1):
            FakeJob.log = []
            br, _ = self._br(self._items(["sda", "sdb", "sdc"]), max_parallel=mp)
            with self.assertLogs("drivesanitizer", "ERROR"):       # the crash is logged with a traceback
                br.run()
            r = br.results
            self.assertEqual(r["/dev/sda"].status, batch.ERROR)
            self.assertIn("said no", r["/dev/sda"].error)
            self.assertEqual(r["/dev/sdb"].status, batch.ERROR)
            self.assertIn("Unexpected error: boom", r["/dev/sdb"].error)
            self.assertEqual(r["/dev/sdc"].status, batch.OK)
            self.assertEqual(r["/dev/sdc"].level, "verified")
            self.assertEqual(len(FakeJob.log), 3)
            self.assertEqual(br.summary["headline"], "1 of 3 verified, 2 failed")

    def test_cancel_one_job(self):
        FakeJob.behaviour = {"/dev/sda": "loop", "/dev/sdb": "ok"}
        br, _ = self._br(self._items(["sda", "sdb"]))
        br.start()
        time.sleep(0.15)
        self.assertTrue(br.cancel("/dev/sda"))
        br.wait(5)
        self.assertEqual(br.results["/dev/sda"].status, batch.CANCELLED)
        self.assertEqual(br.results["/dev/sdb"].status, batch.OK)

    def test_cancel_all_skips_queued_jobs_and_keeps_hardware_erase_running(self):
        hw = BatchItem(drv("nvme0n1", transport="nvme"), meth("nvme-sanitize-crypto", "nvme-sanitize", ["/dev/nvme0n1"]))
        sw = self._items(["sda"])[0]
        FakeJob.behaviour = {"/dev/nvme0n1": "loop", "/dev/sda": "loop"}
        br, _ = self._br([hw, sw] + self._items(["sdb", "sdc"]))
        br.start()
        deadline = time.monotonic() + 3
        while br.stages.get("/dev/nvme0n1") != "erase" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(br.cancellable("/dev/nvme0n1"))
        keep = br.cancel_all()
        self.assertEqual(keep, ["/dev/nvme0n1"])
        br.wait(10)
        self.assertEqual(br.results["/dev/nvme0n1"].status, batch.OK)       # hardware erase completed
        self.assertEqual(br.results["/dev/sda"].status, batch.CANCELLED)

        # one at a time: queued jobs never start once "cancel all" was pressed
        FakeJob.log = []
        FakeJob.behaviour = {"/dev/sda": "loop"}
        br, _ = self._br(self._items(["sda", "sdb", "sdc"]), max_parallel=1)
        br.start()
        while "/dev/sda" not in FakeJob.log:
            time.sleep(0.01)
        self.assertEqual(br.cancel_all(), [])
        br.wait(5)
        self.assertEqual(FakeJob.log, ["/dev/sda"])
        self.assertEqual({r.status for r in br.results.values()}, {batch.CANCELLED})
        self.assertIn("before it started", br.results["/dev/sdc"].error)
        self.assertEqual(br.summary["headline"], "0 of 3 verified, 3 cancelled")

    def test_summary_report(self):
        n1, n2, n3 = drv("nvme0n1", "S1", "nvme"), drv("nvme0n2", "S1", "nvme"), drv("nvme0n3", "S1", "nvme")
        san = meth("nvme-sanitize-crypto", "nvme-sanitize", [n1.path, n2.path, n3.path], label="Sanitize: Crypto")
        items = [BatchItem(n1, san), BatchItem(n2, san)] + self._items(["sda", "sdb"])
        FakeJob.behaviour = {"/dev/sdb": "fail"}
        br, _ = self._br(items)
        br.run()
        s = br.summary
        self.assertTrue(br.summary_file.endswith(".txt") and os.path.basename(br.summary_file).startswith("batch_"))
        with open(br.summary_file[:-4] + ".json") as f:
            j = json.load(f)
        self.assertEqual(j["headline"], s["headline"])
        self.assertEqual(s["headline"], "3 of 4 verified, 1 failed")
        paths = [e["path"] for e in j["drives"]]
        self.assertEqual(sorted(paths), ["/dev/nvme0n1", "/dev/nvme0n2", "/dev/sda", "/dev/sdb"])
        self.assertEqual(paths[0], "/dev/sdb")                               # worst first
        cov = next(e for e in j["drives"] if e["path"] == "/dev/nvme0n2")
        self.assertEqual((cov["plan"], cov["covered_by"], cov["level"]), ("covered", "/dev/nvme0n1", "verified"))
        self.assertIn("nvme0n2", cov["headline"])                           # its own verdict from the owner's job
        first = next(e for e in j["drives"] if e["path"] == "/dev/nvme0n1")
        self.assertEqual(first["also_erased"], ["/dev/nvme0n3"])
        self.assertTrue(first["report_file"] and os.path.exists(first["report_file"]))
        self.assertEqual(first["serial"], "S1")
        self.assertEqual(first["method"]["label"], "Sanitize: Crypto")
        self.assertEqual(j["errors"], [{"path": "/dev/sdb", "error": "drive /dev/sdb said no"}])
        self.assertEqual([x["path"] for x in j["skipped"]], ["/dev/nvme0n2"])
        self.assertEqual(j["extra_affected"], {"/dev/nvme0n3": "/dev/nvme0n1"})
        with open(br.summary_file) as f:
            txt = f.read()
        for needle in ("3 of 4 verified, 1 failed", "/dev/nvme0n2", "covered by /dev/nvme0n1",
                       "serial S1", "Sanitize: Crypto", "said no", "/dev/nvme0n3", "Report :"):
            self.assertIn(needle, txt)

    def test_single_item_writes_no_batch_summary_by_default(self):
        br, _ = self._br(self._items(["sda"]))
        br.run()
        self.assertEqual(br.summary_file, "")
        self.assertEqual(br.summary["headline"], "Drive verified")
        self.assertFalse(any(f.startswith("batch_") for f in os.listdir(self.dir)))

    def test_bad_callback_does_not_kill_jobs(self):
        def bad(*_a):
            raise ValueError("ui bug")
        br, _ = self._br(self._items(["sda", "sdb"]), progress=bad, on_job_done=bad)
        with self.assertLogs("drivesanitizer", "ERROR"):
            br.run()
        self.assertEqual({r.status for r in br.results.values()}, {batch.OK})


# ---------------------------------------------------------------------------
class PrepareConcurrency(unittest.TestCase):
    """Real Job.prepare() against the demo machine; erase stages stubbed."""

    class StubJob(Job):
        def capture(self):
            return {}

        def erase(self):
            self.evidence_ok, self.evidence_text = True, "stub"

        def settle(self):
            pass

        def zero(self):
            pass

        def verify(self, fps):
            return []

    def setUp(self):
        self.env, self.runner, self.tmp = demo.build()
        self.ds = {d.kname: d for d in drives.discover(self.env, self.runner)}
        self.reports = tempfile.mkdtemp(prefix="dsrep-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.reports, ignore_errors=True)

    def test_prepare_stage_is_serialized_across_jobs(self):
        state = {"in": 0, "max": 0}
        lk = threading.Lock()
        canned = json.dumps(demo.LSBLK)

        def slow_lsblk(argv):
            with lk:
                state["in"] += 1
                state["max"] = max(state["max"], state["in"])
            time.sleep(0.15)
            with lk:
                state["in"] -= 1
            return CmdResult(argv, 0, canned, "")

        self.runner.table.insert(0, ("lsblk", slow_lsblk))
        items = [BatchItem(self.ds[k], self.ds[k].recommended) for k in ("nvme0n1", "sda")]
        br = BatchRunner(plan(items), Options(verify=False), self.env, self.runner, job_cls=self.StubJob,
                         report_dir=self.reports)
        br.run()
        self.assertEqual({r.status for r in br.results.values()}, {batch.OK}, br.results)
        self.assertEqual(state["max"], 1, "two jobs ran drive discovery at the same time")

    def test_job_only_probes_its_own_drives(self):
        d = self.ds["sda"]
        self.runner.calls.clear()
        job = self.StubJob(d, d.recommended, Options(verify=False), self.env, self.runner, report_dir=self.reports)
        job.prepare()
        probes = [" ".join(a) for a, _ in self.runner.calls if a[0] in ("hdparm", "nvme", "sg_opcodes")]
        self.assertTrue(probes)
        self.assertTrue(all("/dev/sda" in p for p in probes), probes)

    def test_protection_recheck_still_covers_unprobed_drives(self):
        d = self.ds["sda"]
        m = meth("sneaky", "software", ["/dev/sda", "/dev/sdc"])    # sdc is the protected live stick
        d.methods = d.methods + [m]
        job = self.StubJob(d, m, Options(verify=False), self.env, self.runner, report_dir=self.reports)
        with self.assertRaises(EraseError) as cm:
            job.prepare()
        self.assertIn("BLOCKED", str(cm.exception))
        self.assertEqual(self.runner.destructive_calls(), [])

    def test_report_names_never_collide(self):
        same = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)
        ds = [drv("sdb", serial="000000000000"), drv("sdc", serial="000000000000"), drv("sdd"), drv("sde"),
              drv("sdd")]       # last one: same device again in the same second
        files = []
        for d in ds:
            j = Job(d, meth("sw", "software", [d.path]), Options(), self.env, self.runner, report_dir=self.reports)
            j.started = same
            files.append(j.write_report(j.build_report({}, [])))
        self.assertEqual(len(set(files)), 5, files)
        self.assertTrue(all(os.path.exists(f) and os.path.exists(f[:-4] + ".json") for f in files))
        self.assertTrue(files[-1].endswith("_sdd-2.txt"), files[-1])
        a = eraser.save_report("same", {}, "a", self.reports)
        b = eraser.save_report("same", {}, "b", self.reports)
        self.assertNotEqual(a, b)
        with open(a) as f:
            self.assertEqual(f.read(), "a")


class GlobalStateAcrossBatches(unittest.TestCase):
    """Several batches at the same time: drive-in-use registry and NVMe controller locks are global."""

    def setUp(self):
        FakeJob.behaviour, FakeJob.log, FakeJob.running, FakeJob.max_running = {}, [], 0, 0
        batch._reset_global_state_for_tests()
        self.dir = tempfile.mkdtemp(prefix="dsglob-")
        self.runner = MockRunner()
        self.env = Env(runner=self.runner, own_paths=[])

    def tearDown(self):
        batch._reset_global_state_for_tests()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _br(self, items, **kw):
        return BatchRunner(plan(items), Options(verify=True), self.env, self.runner, job_cls=FakeJob,
                           report_dir=self.dir, **kw)

    def _sw(self, name):
        d = drv(name, serial=f"S{name}")
        return BatchItem(d, meth("sw", "software", [d.path]))

    def test_second_batch_with_a_running_drive_is_refused_without_claiming_anything(self):
        FakeJob.behaviour = {"/dev/sda": "loop"}
        b1 = self._br([self._sw("sda")]).start()
        self.assertEqual(batch.in_use(), {"/dev/sda": "erasing"} if b1.stages["/dev/sda"] != "queued"
                         else {"/dev/sda": "queued"})
        b2 = self._br([self._sw("sdb"), self._sw("sda")])
        self.assertEqual([it.path for it, _why in batch.blocked_items(b2.plan.items)], ["/dev/sda"])
        with self.assertRaises(batch.DriveInUse) as cm:
            b2.start()
        self.assertEqual(cm.exception.paths, ["/dev/sda"])
        self.assertNotIn("/dev/sdb", batch.in_use(), "a refused batch must not claim anything")
        self.assertFalse(b2.started_flag)
        b3 = self._br([self._sw("sdb")]).start()                 # other drives start while sda runs
        b3.wait(5)
        self.assertEqual(b3.results["/dev/sdb"].status, batch.OK)
        self.assertTrue(b1.running)
        b1.cancel_all()
        b1.wait(5)
        self.assertEqual(batch.in_use(), {})
        self._br([self._sw("sda")]).run()                         # free again once the first is done

    def test_affected_and_covered_drives_are_in_use_and_released_per_job(self):
        n1, n2, n3 = drv("nvme0n1", "1", "nvme"), drv("nvme0n2", "2", "nvme"), drv("nvme0n3", "3", "nvme")
        san = meth("nvme-sanitize-crypto", "nvme-sanitize", [n1.path, n2.path, n3.path])
        FakeJob.behaviour = {n1.path: "loop", "/dev/sdb": "ok"}
        b1 = self._br([BatchItem(n1, san), BatchItem(n2, san), self._sw("sdb")], max_parallel=1)
        b1.start()
        self.assertEqual(set(batch.in_use()), {n1.path, n2.path, n3.path, "/dev/sdb"})
        self.assertEqual(batch.in_use()["/dev/sdb"], "queued")
        # a format of nvme0n3 alone would hit a device the running sanitize erases
        blocked = batch.blocked_items([BatchItem(n3, meth("fmt", "nvme-format", [n3.path]))])
        self.assertEqual(len(blocked), 1)
        while "/dev/sdb" not in b1.results:
            time.sleep(0.02)
        b1.wait(5)
        self.assertEqual(batch.in_use(), {})

    def test_nvme_controller_lock_is_shared_between_batches(self):
        a = drv("nvme0n1", "A", "nvme", ctrl_path="/dev/nvme0")
        b = drv("nvme0n2", "B", "nvme", ctrl_path="/dev/nvme0")
        c = drv("nvme1n1", "C", "nvme", ctrl_path="/dev/nvme1")
        mk = lambda d: BatchItem(d, meth("fmt", "nvme-format", [d.path]))   # noqa: E731
        b1, b2, b3 = self._br([mk(a)]).start(), self._br([mk(b)]).start(), self._br([mk(c)]).start()
        for x in (b1, b2, b3):
            x.wait(5)
        starts = FakeJob.log
        self.assertEqual(sorted(starts), ["/dev/nvme0n1", "/dev/nvme0n2", "/dev/nvme1n1"])
        self.assertLessEqual(FakeJob.max_running, 2, "nvme0n1 and nvme0n2 must not overlap")
        self.assertIs(batch.ctrl_lock("/dev/nvme0"), batch.ctrl_lock("/dev/nvme0"))

    def test_job_manager_counts_and_clears(self):
        FakeJob.behaviour = {"/dev/sda": "loop"}
        m = batch.JobManager()
        b1 = m.start(self._br([self._sw("sda")]))
        b2 = m.start(self._br([self._sw("sdb")]))
        self.assertEqual((b1.number, b2.number), (1, 2))
        b2.wait(5)
        self.assertEqual(m.active_jobs(), 1)
        self.assertTrue(m.any_active())
        self.assertEqual(m.clear_finished(), [b2])
        self.assertEqual(m.batches, [b1])
        with self.assertRaises(batch.DriveInUse):
            m.start(self._br([self._sw("sda")]))
        self.assertEqual(len(m.batches), 1, "a refused batch is not added")
        b1.cancel_all()
        b1.wait(5)
        self.assertFalse(m.any_active())


class RefreshSkipsBusyDrives(unittest.TestCase):
    def test_skip_probe_sends_nothing_to_busy_drives_but_keeps_protection(self):
        env, runner, tmp = demo.build()
        try:
            runner.calls.clear()
            ds = {d.kname: d for d in drives.discover(env, runner, skip_probe={"/dev/sda", "/dev/nvme0n1"})}
            probes = [" ".join(a) for a, _ in runner.calls if a[0] in ("hdparm", "nvme", "sg_opcodes")]
            self.assertFalse([p for p in probes if "/dev/sda" in p or "nvme0" in p], probes)
            self.assertTrue(any("/dev/sde" in p for p in probes))
            self.assertEqual(ds["sda"].methods, [])
            self.assertTrue(ds["sdc"].protected)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RefreshSkipsWholeNvmeController(unittest.TestCase):
    def test_busy_namespace_keeps_its_controller_unprobed(self):
        import json as _json
        from drivesanitizer.util import CmdResult
        env, runner, tmp = demo.build()
        try:
            lsblk = _json.loads(_json.dumps(demo.LSBLK))
            ns2 = dict(lsblk["blockdevices"][0])
            ns2.update(name="/dev/nvme0n2", kname="/dev/nvme0n2", path="/dev/nvme0n2", children=[],
                       **{"maj:min": "259:5"})
            lsblk["blockdevices"].append(ns2)
            runner.table.insert(0, ("lsblk", CmdResult([], 0, _json.dumps(lsblk), "")))
            runner.add("nvme id-ns /dev/nvme0n2", _json.dumps(demo.NVME_ID_NS))
            os.makedirs(f"{tmp}/sys/devices/pci0/block/nvme0n2")
            os.symlink("../../devices/pci0/block/nvme0n2", f"{tmp}/sys/class/block/nvme0n2")
            runner.calls.clear()
            ds = drives.discover(env, runner, skip_probe={"/dev/nvme0n1"})     # n1 is being formatted
            nv = [" ".join(a) for a, _ in runner.calls if a[0] == "nvme"]
            self.assertEqual(nv, [], "no nvme command may reach /dev/nvme0 while one namespace is erasing")
            self.assertEqual(drives.expand_skip(ds, {"/dev/nvme0n1"}), {"/dev/nvme0n1", "/dev/nvme0n2"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class DryRunBatchOnImages(unittest.TestCase):
    """Real Job capture/verify on two image files at once, DryRunRunner: nothing may be written."""

    class ImageJob(Job):
        def prepare(self):                      # image files are not block devices lsblk would list
            self.affected = [self.drive]

    def test_parallel_dry_run_reads_but_never_writes(self):
        from drivesanitizer.devio import MiB
        from drivesanitizer.util import DryRunRunner
        d = tempfile.mkdtemp(prefix="dsdry-", dir=os.environ.get("DS_TMP", None))
        try:
            items, before = [], {}
            for n in ("a", "b"):
                img = os.path.join(d, f"disk-{n}.img")
                with open(img, "wb") as f:
                    for i in range(8):
                        f.write(os.urandom(MiB) if i % 2 else (b"Customer record %s. " % n.encode() * 60000)[:MiB])
                with open(img, "rb") as f:
                    before[img] = f.read()
                dr = Drive(kname=f"img{n}", path=img, model="Image", serial=f"IMG{n}", size=8 * MiB)
                items.append(BatchItem(dr, meth("software-zero", "software", [img])))
            runner = DryRunRunner()
            br = BatchRunner(plan(items), Options(verify=True, zero_fill=True), Env(runner=runner, own_paths=[]),
                             runner, job_cls=self.ImageJob, report_dir=d)
            br.run()
            for img, data in before.items():
                with open(img, "rb") as f:
                    self.assertEqual(f.read(), data, "dry run changed an image")
                r = br.results[img]
                self.assertEqual(r.status, batch.OK, r)
                self.assertTrue(r.report["dry_run"])
                self.assertEqual(r.level, "failed")          # data is still there, and the report says so
            self.assertEqual(runner.skipped, [])
            self.assertIn("2 failed", br.summary["headline"])
            self.assertTrue(os.path.exists(br.summary_file))
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Grouping(unittest.TestCase):
    def test_groups_fixed_order_natural_sort_protected_last(self):
        ds = [drv("sdc", transport="usb"), drv("nvme10n1", transport="nvme"), drv("vda", transport="virtio"),
              drv("sdaa"), drv("nvme2n1", transport="nvme"), drv("sdb"), drv("sdz"),
              drv("nvme0n1", transport="nvme", protected=["system"]), drv("sde", transport="scsi"),
              drv("sda", transport="usb", protected=["live"]), drv("sdf", transport="usb")]
        g = drives.grouped(ds)
        self.assertEqual([t for _id, t, _m in g], ["NVMe", "SATA", "Other", "USB"])
        names = {gid: [d.kname for d in m] for gid, _t, m in g}
        self.assertEqual(names["nvme"], ["nvme2n1", "nvme10n1", "nvme0n1"])
        self.assertEqual(names["sata"], ["sdb", "sdz", "sdaa"])
        self.assertEqual(names["other"], ["sde", "vda"])
        self.assertEqual(names["usb"], ["sdc", "sdf", "sda"])

    def test_empty_groups_are_hidden_and_demo_is_grouped(self):
        env, runner, tmp = demo.build()
        try:
            g = drives.grouped(drives.discover(env, runner))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual([(gid, [d.kname for d in m]) for gid, _t, m in g],
                         [("nvme", ["nvme0n1"]), ("sata", ["sda", "sdb", "sde"]), ("usb", ["sdd", "sdc"])])


if __name__ == "__main__":
    unittest.main()
