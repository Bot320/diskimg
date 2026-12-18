"""Session memory of erased drives (RAM only)."""
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

from drivesanitizer import batch, erased_registry as reg, verify
from drivesanitizer.batch import BatchItem, BatchRunner, plan
from drivesanitizer.eraser import Job, Options
from drivesanitizer.model import Drive, Method, PartInfo
from drivesanitizer.protect import Env
from drivesanitizer.util import MockRunner


def drv(name="sda", serial="SER1", wwn="", model="Disk X", size=10 ** 9):
    return Drive(kname=name, path=f"/dev/{name}", model=model, serial=serial, wwn=wwn, size=size)


def rep(level="verified", dry_run=False, **kw):
    r = {"level": level, "headline": f"headline {level}", "report_file": "/tmp/r.txt", "dry_run": dry_run,
         "method": {"id": "m", "label": "Method from report"}}
    r.update(kw)
    return r


class Registry(unittest.TestCase):
    def setUp(self):
        reg.clear()

    tearDown = setUp

    def test_keys(self):
        self.assertEqual(reg.key_for(drv(wwn="0x5000ABC")), "wwn:0x5000abc")
        self.assertEqual(reg.key_for(drv(serial="S1")), "serial:S1|Disk X|1000000000")
        self.assertEqual(reg.key_for(drv(serial="")), "path:/dev/sda|Disk X|1000000000")

    def test_record_and_lookup_with_details(self):
        d = drv()
        when = datetime(2026, 12, 17, 9, 30, 5, tzinfo=timezone.utc)
        e = reg.record(d, rep("proven-empty"), Method("m1", "Sanitize: Crypto", "nvme-sanitize", ""), when)
        self.assertIsNotNone(e)
        got = reg.lookup(drv())                         # a fresh Drive object from a later discovery
        self.assertIs(got, e)
        self.assertEqual((got.method_label, got.level, got.headline, got.report_file, got.path),
                         ("Sanitize: Crypto", "proven-empty", "headline proven-empty", "/tmp/r.txt", "/dev/sda"))
        self.assertTrue(got.verified)
        self.assertEqual(got.when_utc, when)
        self.assertEqual(got.hhmm, when.astimezone().strftime("%H:%M"))
        self.assertIn("UTC", got.time_text)
        self.assertIsNone(reg.lookup(drv("sdb", serial="OTHER")))

    def test_same_drive_under_a_new_path_is_recognized_by_serial_or_wwn(self):
        reg.record(drv("sdb", serial="S9"), rep())
        self.assertIsNotNone(reg.lookup(drv("sdf", serial="S9")))
        reg.record(drv("sdc", serial="", wwn="wwn-1"), rep())
        self.assertIsNotNone(reg.lookup(drv("sdg", serial="", wwn="wwn-1")))

    def test_only_successful_levels_are_recorded(self):
        for lv in ("failed", "inconclusive", "cancelled", ""):
            self.assertIsNone(reg.record(drv(), rep(lv)))
        self.assertIsNone(reg.lookup(drv()))
        e = reg.record(drv(), rep("unverified"))
        self.assertFalse(e.verified)
        self.assertEqual(reg.lookup(drv()).level, "unverified")

    def test_dry_run_never_recorded_but_demo_is_marked(self):
        self.assertIsNone(reg.record(drv(), rep(dry_run=True)))
        self.assertIsNone(reg.lookup(drv()))
        e = reg.record(drv(), rep(dry_run=True), demo=True)
        self.assertTrue(e.demo)
        self.assertEqual(e.method_label, "Method from report")

    def test_partitions_or_changed_identity_invalidate(self):
        reg.record(drv(), rep())
        used = drv()
        used.parts.append(PartInfo("sda1", "/dev/sda1", "part", "ext4"))
        self.assertIsNone(reg.lookup(used))
        self.assertIsNone(reg.lookup(drv()), "entry must be dropped, not just hidden")
        reg.record(drv(wwn="w1"), rep())
        self.assertIsNone(reg.lookup(drv(wwn="w1", size=2 * 10 ** 9)))       # size changed
        self.assertIsNone(reg.lookup(drv(wwn="w1")))
        reg.record(drv(wwn="w2"), rep())
        self.assertIsNone(reg.lookup(drv(wwn="w2", model="Other")))          # model changed
        reg.record(drv(), rep())
        self.assertIsNotNone(reg.lookup(drv()), "erased and still without partitions keeps the info")

    def test_was_erased_survives_lookup_dropping_the_entry(self):
        reg.record(drv(), rep())
        used = drv()
        used.parts.append(PartInfo("sda1", "/dev/sda1", "part", "vfat"))     # re-formatted to save a file on it
        self.assertIsNone(reg.lookup(used))                                    # info dropped from the list ...
        self.assertIsNone(reg.lookup(drv()))
        self.assertIsNotNone(reg.was_erased(used))                            # ... but still erased this session
        self.assertIsNone(reg.was_erased(drv(size=2)), "different drive (size) is not matched")
        reg.clear()
        self.assertIsNone(reg.was_erased(used))

    def test_no_identity_needs_same_path(self):
        reg.record(drv("sdc", serial=""), rep())
        self.assertIsNone(reg.lookup(drv("sdd", serial="")))
        self.assertIsNotNone(reg.lookup(drv("sdc", serial="")))

    def test_generation_changes(self):
        g = reg.generation()
        reg.record(drv(), rep())
        self.assertGreater(reg.generation(), g)


class FakeJob(Job):
    outcome = {}                 # path -> level or "error"

    def prepare(self):
        self.affected = [Drive(kname=os.path.basename(p), path=p) for p in self.method.affects]

    def capture(self):          # never open a real device in a test
        return {}

    def zero(self):
        pass

    def erase(self):
        if self.outcome.get(self.drive.path) == "error":
            raise RuntimeError("boom")
        self.evidence_ok = self.outcome.get(self.drive.path) != "no-evidence"
        self.evidence_text = "fake"

    def settle(self):
        pass

    def verify(self, fps):
        lv = self.outcome.get(self.drive.path, "verified")
        return [(d.path, verify.Verdict("failed" if d.path == "/dev/nvme0n3" else lv, f"{lv} {d.path}", []), None)
                for d in self.affected]


class RunnerRecords(unittest.TestCase):
    def setUp(self):
        reg.clear()
        batch._reset_global_state_for_tests()
        self.dir = tempfile.mkdtemp(prefix="dserased-")

    def tearDown(self):
        reg.clear()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, items, runner, demo=False):
        br = BatchRunner(plan(items), Options(), Env(runner=runner, own_paths=[]), runner, job_cls=FakeJob,
                         report_dir=self.dir, demo=demo)
        with self.assertLogs("drivesanitizer", "ERROR") if any(
                FakeJob.outcome.get(i.path) == "error" for i in items) else _null():
            br.run()
        return br

    def _real_runner(self):
        r = MockRunner()
        r.allow_raw_writes = True        # reports are then not marked dry_run (nothing is executed anyway)
        return r

    def test_covered_drives_recorded_with_their_own_verdict_failures_not(self):
        n = [Drive(kname=f"nvme0n{i}", path=f"/dev/nvme0n{i}", model="N", serial=f"S{i}", size=1) for i in (1, 2, 3)]
        san = Method("nvme-sanitize-crypto", "Sanitize", "nvme-sanitize", "", {}, 5, [d.path for d in n])
        sda, sdb, sdc = drv("sda", "A"), drv("sdb", "B"), drv("sdc", "C")
        sw = lambda d: Method("sw", "Software", "software", "", {}, 5, [d.path])   # noqa: E731
        FakeJob.outcome = {"/dev/sda": "unverified", "/dev/sdb": "error", "/dev/sdc": "failed"}
        reg.record(sdb, rep())                                     # erased earlier, now the job errors
        self._run([BatchItem(n[0], san), BatchItem(n[1], san), BatchItem(n[2], san),
                   BatchItem(sda, sw(sda)), BatchItem(sdb, sw(sdb)), BatchItem(sdc, sw(sdc))], self._real_runner())
        self.assertEqual(reg.lookup(n[0]).level, "verified")
        self.assertEqual(reg.lookup(n[1]).level, "verified")        # covered by nvme0n1's command
        self.assertIsNone(reg.lookup(n[2]), "covered drive whose own verdict failed must not be recorded")
        self.assertFalse(reg.lookup(sda).verified)                  # unverified variant
        self.assertIsNone(reg.lookup(sdb), "an errored job drops the earlier entry")
        self.assertIsNone(reg.lookup(sdc))

    def test_unconfirmed_erase_records_nothing_not_even_covered_drives(self):
        n = [Drive(kname=f"nvme1n{i}", path=f"/dev/nvme1n{i}", model="N", serial=f"T{i}", size=1) for i in (1, 2)]
        san = Method("nvme-sanitize-crypto", "Sanitize", "nvme-sanitize", "", {}, 5, [d.path for d in n])
        FakeJob.outcome = {"/dev/nvme1n1": "no-evidence"}
        br = self._run([BatchItem(n[0], san), BatchItem(n[1], san)], self._real_runner())
        self.assertEqual(br.result_for(br.plan.items[1]).level, "failed")
        self.assertIsNone(reg.lookup(n[0]))
        self.assertIsNone(reg.lookup(n[1]))

    def test_dry_run_batch_not_recorded_demo_batch_recorded(self):
        FakeJob.outcome = {}
        a = drv("sda", "A")
        m = Method("sw", "Software", "software", "", {}, 5, [a.path])
        self._run([BatchItem(a, m)], MockRunner())                   # MockRunner -> dry_run report
        self.assertIsNone(reg.lookup(a))
        self._run([BatchItem(a, m)], MockRunner(), demo=True)
        self.assertTrue(reg.lookup(a).demo)

    def test_cancelled_before_start_keeps_entry(self):
        a = drv("sda", "A")
        reg.record(a, rep())
        m = Method("sw", "Software", "software", "", {}, 5, [a.path])
        br = BatchRunner(plan([BatchItem(a, m)]), Options(), Env(runner=MockRunner(), own_paths=[]), MockRunner(),
                         job_cls=FakeJob, report_dir=self.dir)
        br.cancel_all()
        br.run()
        self.assertEqual(br.results[a.path].status, batch.CANCELLED)
        self.assertIsNotNone(reg.lookup(a))


class _null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


if __name__ == "__main__":
    unittest.main()
