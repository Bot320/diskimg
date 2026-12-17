import json
import os
import random
import shutil
import tempfile
import unittest

from drivesanitizer import demo, drives, probe, protect, verify
from drivesanitizer.devio import MiB, RawDevice
from drivesanitizer.eraser import Job, Options, EraseError
from drivesanitizer.protect import Env
from drivesanitizer.util import MockRunner, DryRunRunner


class DemoMachine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env, cls.runner, cls.tmp = demo.build()
        cls.ds = {d.kname: d for d in drives.discover(cls.env, cls.runner)}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_live_medium_is_protected_and_never_probed(self):
        d = self.ds["sdc"]
        self.assertTrue(d.protected)
        self.assertEqual(d.state, "protected")
        self.assertEqual(d.methods, [])
        self.assertFalse(any("sdc" in " ".join(c[0]) for c in self.runner.calls if c[0][0] in ("hdparm", "nvme", "sg_opcodes")))

    def test_nvme_prefers_crypto_sanitize(self):
        d = self.ds["nvme0n1"]
        self.assertEqual(d.recommended.id, "nvme-sanitize-crypto")
        ids = [m.id for m in d.methods]
        self.assertEqual(ids[:4], ["nvme-sanitize-crypto", "nvme-sanitize-block", "nvme-format-crypto", "nvme-format-user"])
        self.assertTrue(d.busy)  # mounted at /mnt/games -> released automatically

    def test_sata_ssd_ranking(self):
        d = self.ds["sda"]
        self.assertEqual([m.id for m in d.methods if not m.advanced and m.kind != "software"],
                         ["ata-sanitize-crypto", "ata-sanitize-block", "ata-erase-enhanced", "ata-erase-normal"])
        self.assertEqual(d.recommended.id, "ata-sanitize-crypto")

    def test_frozen_hdd_is_not_silently_software_wiped(self):
        d = self.ds["sdb"]
        self.assertTrue(d.frozen)
        self.assertIsNone(d.recommended)
        self.assertEqual(d.state, "frozen")
        self.assertTrue(any("FROZEN" in why for _m, why in d.unavailable))

    def test_usb_ssd_without_passthrough_gets_no_auto_method(self):
        d = self.ds["sdd"]
        self.assertIsNone(d.recommended)
        self.assertEqual(d.state, "unsupported")
        sw = [m for m in d.methods if m.kind == "software"]
        self.assertTrue(sw and sw[0].advanced and not sw[0].recommended)

    def test_no_destructive_command_during_discovery(self):
        self.assertEqual(self.runner.destructive_calls(), [])


class Parsers(unittest.TestCase):
    def test_hdparm_identify(self):
        i = probe.parse_hdparm_identify(demo.HDPARM_SSD)
        self.assertTrue(i["ok"] and i["security_supported"] and i["enhanced"])
        self.assertFalse(i["frozen"] or i["locked"] or i["security_enabled"])
        self.assertTrue(i["sanitize_block"] and i["sanitize_crypto"] and not i["sanitize_overwrite"])
        self.assertEqual((i["erase_min"], i["enhanced_min"]), (4, 8))
        j = probe.parse_hdparm_identify(demo.HDPARM_HDD_FROZEN)
        self.assertTrue(j["frozen"] and not j["locked"])

    def test_sanitize_status(self):
        self.assertEqual(probe.parse_hdparm_sanitize_status("Last Sanitize Operation Completed Without Error")["state"], "ok")
        self.assertEqual(probe.parse_hdparm_sanitize_status("SD1 Sanitize Operation In Progress")["state"], "in-progress")
        self.assertEqual(probe.parse_hdparm_sanitize_status("Sanitize Operation Failed")["state"], "failed")

    def test_mountinfo(self):
        ms = protect.parse_mountinfo("36 35 98:0 / /mnt/my\\040disk rw - ext4 /dev/sda1 rw\n")
        self.assertEqual(ms[0].mountpoint, "/mnt/my disk")
        self.assertTrue(protect.is_system_mount("/run/live/medium"))
        self.assertTrue(protect.is_system_mount("/boot/efi"))
        self.assertFalse(protect.is_system_mount("/mnt/games"))


class Protection(unittest.TestCase):
    def test_loop_mounted_squashfs_protects_backing_disk(self):
        env, runner, tmp = demo.build()
        try:
            # live root: squashfs on loop0, whose backing file lives on sdc (the USB stick)
            os.makedirs(f"{tmp}/sys/devices/virtual/block/loop0/loop")
            os.symlink("../../devices/virtual/block/loop0", f"{tmp}/sys/class/block/loop0")
            with open(f"{tmp}/sys/devices/virtual/block/loop0/loop/backing_file", "w") as f:
                f.write("/live/filesystem.squashfs\n")
            # a mountinfo with the root on loop0 and the stick *not* mounted at all
            with open(f"{tmp}/proc/self/mountinfo", "w") as f:
                f.write("24 1 7:0 / / ro - squashfs /dev/loop0 ro\n")
            real_find = env.disks_for_path
            env.disks_for_path = lambda p: {"sdd"} if p == "/live/filesystem.squashfs" else real_find(p)
            ds = {d.kname: d for d in drives.discover(env, runner)}
            self.assertTrue(ds["sdd"].protected, "disk hosting the squashfs must be protected")
            self.assertFalse(ds["sda"].protected)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cmdline_and_config_protection(self):
        env, runner, tmp = demo.build()
        try:
            os.makedirs(f"{tmp}/dev/disk/by-label")
            open(f"{tmp}/dev/sda", "w").close()          # stand-in device node
            os.symlink("../../sda", f"{tmp}/dev/disk/by-label/ARCH_202612")
            with open(f"{tmp}/proc/cmdline", "w") as f:
                f.write("archisolabel=ARCH_202612 root=/dev/nonexistent\n")
            env.extra_protect = ["serial:WD-WCC6Y1234567"]
            ds = {d.kname: d for d in drives.discover(env, runner)}
            self.assertTrue(ds["sda"].protected)
            self.assertTrue(ds["sdb"].protected)
            self.assertFalse(ds["sdd"].protected)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_job_refuses_protected_drive_even_if_gui_is_bypassed(self):
        env, runner, tmp = demo.build()
        try:
            ds = {d.kname: d for d in drives.discover(env, runner)}
            usb = ds["sdc"]
            fake = probe.software_method(usb)
            usb.methods = [fake]
            job = Job(usb, fake, Options(), env, runner)
            with self.assertRaises(EraseError) as cm:
                job.prepare()
            self.assertIn("BLOCKED", str(cm.exception))
            self.assertEqual(runner.destructive_calls(), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class NvmeSiblings(unittest.TestCase):
    def test_sanitize_dropped_when_sibling_namespace_is_protected(self):
        env, runner, tmp = demo.build()
        try:
            lsblk = json.loads(json.dumps(demo.LSBLK))
            ns2 = dict(lsblk["blockdevices"][0])
            ns2.update(name="/dev/nvme0n2", kname="/dev/nvme0n2", path="/dev/nvme0n2", children=[], **{"maj:min": "259:5"})
            lsblk["blockdevices"].append(ns2)
            runner.table.insert(0, ("lsblk", __import__("drivesanitizer.util", fromlist=["CmdResult"]).CmdResult([], 0, json.dumps(lsblk), "")))
            runner.add("nvme id-ns /dev/nvme0n2", json.dumps(demo.NVME_ID_NS))
            os.makedirs(f"{tmp}/sys/devices/pci0/block/nvme0n2")
            os.symlink("../../devices/pci0/block/nvme0n2", f"{tmp}/sys/class/block/nvme0n2")
            env.extra_protect = ["/dev/nvme0n2"]
            ds = {d.kname: d for d in drives.discover(env, runner)}
            d = ds["nvme0n1"]
            self.assertFalse(d.protected)
            self.assertFalse(any(m.kind == "nvme-sanitize" for m in d.methods))
            self.assertTrue(any("also erase" in why for _m, why in d.unavailable))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
class VerifyOnImages(unittest.TestCase):
    SIZE = 24 * MiB

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dsv-", dir=os.environ.get("DS_TMP", None))
        self.img = os.path.join(self.dir, "disk.img")
        rnd = random.Random(1)
        with open(self.img, "wb") as f:                      # "used" disk: text + random data
            for i in range(self.SIZE // MiB):
                if i % 2:
                    f.write(os.urandom(MiB))
                else:
                    f.write((b"Confidential customer record 4711. " * 40000)[:MiB])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _fp(self):
        with RawDevice(self.img) as d:
            return verify.capture_fingerprint(d, target=500, budget=10)

    def _scan(self, fp):
        with RawDevice(self.img) as d:
            return verify.full_scan(d, fp, chunk=MiB)

    def test_unerased_drive_fails(self):
        fp = self._fp()
        self.assertGreater(len(fp.samples), 50)
        v = verify.judge(self._scan(fp), fp)
        self.assertEqual(v.level, "failed")

    def test_zeroed_drive_is_proven_empty(self):
        fp = self._fp()
        with open(self.img, "r+b") as f:
            f.write(b"\0" * self.SIZE)
        v = verify.judge(self._scan(fp), fp)
        self.assertEqual(v.level, "proven-empty", v.lines)

    def test_crypto_erase_style_random_is_verified_not_proven(self):
        fp = self._fp()
        with open(self.img, "r+b") as f:
            f.write(os.urandom(self.SIZE))
        v = verify.judge(self._scan(fp), fp)
        self.assertEqual(v.level, "verified", v.lines)

    def test_partial_erase_is_caught(self):
        fp = self._fp()
        with open(self.img, "r+b") as f:               # erase only the first third
            f.write(b"\0" * (self.SIZE // 3))
            f.seek(self.SIZE // 3)
            f.write(os.urandom(MiB))                    # ... and scramble one MiB; the rest is untouched
        v = verify.judge(self._scan(fp), fp)
        self.assertEqual(v.level, "failed")

    def test_cleartext_leftover_without_fingerprint_is_caught_by_content_check(self):
        with open(self.img, "r+b") as f:
            f.write(os.urandom(self.SIZE))
            f.seek(10 * MiB)
            f.write((b"Confidential customer record 4711. " * 40000)[:MiB])
        with RawDevice(self.img) as d:
            scan = verify.full_scan(d, None, chunk=MiB)
        self.assertEqual(verify.judge(scan, None).level, "failed")

    def test_pattern_fill_is_not_flagged(self):
        with open(self.img, "r+b") as f:
            f.write((b"\xde\xad\xbe\xef" * (MiB // 4) + b"") * (self.SIZE // MiB))
        with RawDevice(self.img) as d:
            scan = verify.full_scan(d, None, chunk=MiB)
        self.assertEqual(scan.suspect_blocks, 0)

    def test_blank_drive_has_nothing_to_fingerprint(self):
        with open(self.img, "r+b") as f:
            f.write(b"\0" * self.SIZE)
        fp = self._fp()
        self.assertEqual(len(fp.samples), 0)

    def test_detection_probability(self):
        self.assertGreater(verify.detection_probability(2048, 0.01), 0.9999)
        self.assertEqual(verify.detection_probability(0), 0.0)


class SanitizeLogShapes(unittest.TestCase):
    """nvme-cli prints the sanitize log differently across versions; none may read as success by accident."""

    def _read(self, json_out="", text_out="", json_rc=0, text_rc=0):
        r = MockRunner()
        r.add("nvme sanitize-log /dev/nvme0 -o json", json_out, rc=json_rc)
        r.add("nvme sanitize-log /dev/nvme0", text_out, rc=text_rc)
        return probe.read_sanitize_log(r, "/dev/nvme0")

    def test_flat_int(self):
        s = self._read('{"sprog": 65535, "sstat": 257}')
        self.assertEqual((s["state"], s["sstat"]), ("ok", 257))

    def test_wrapped_under_device_name(self):
        s = self._read('{"nvme0": {"sprog": 32768, "sstat": 258}}')
        self.assertEqual(s["state"], "in-progress")
        self.assertAlmostEqual(s["frac"], 0.5, places=2)

    def test_sstat_as_object_with_text_status(self):
        s = self._read('{"sprog": 65535, "sstat": {"status": "(1) Most Recent Sanitize Command Completed Successfully.", "global_erased": 1}}')
        self.assertEqual(s["state"], "ok")

    def test_sstat_as_hex_string(self):
        self.assertEqual(self._read('{"sstat": "0x103"}')["state"], "failed")

    def test_plain_text_fallback(self):
        txt = ("Sanitize Progress                     (SPROG)  :  65535\n"
               "Sanitize Status                       (SSTAT)  :  0x101\n")
        self.assertEqual(self._read("{}", txt)["state"], "ok")

    def test_status_sentence_fallback(self):
        self.assertEqual(self._read("", "Most Recent Sanitize Command Failed.\n")["state"], "failed")
        self.assertEqual(self._read("", "NVM Subsystem has never been sanitized.\n")["state"], "never")

    def test_unparseable_is_unknown_never_ok(self):
        s = self._read("{}", "garbage")
        self.assertEqual(s["state"], "unknown")

    def test_hdparm_failure_sentences(self):
        f = probe.parse_hdparm_sanitize_status
        self.assertEqual(f("SD0 Sanitize Idle\nLast Sanitize Command completed unsuccessfully")["state"], "failed")
        self.assertEqual(f("SD3 Sanitize Operation Failed")["state"], "failed")
        self.assertEqual(f("SD2 Sanitize operation In Process\nProgress: 0x8000 (50%)")["state"], "in-progress")
        self.assertEqual(f("SD2 Sanitize operation In Process\nProgress: 0x8000 (50%)")["percent"], 50.0)
        self.assertEqual(f("SD1 Sanitize Frozen")["state"], "frozen")
        self.assertEqual(f("SD0 Sanitize Idle\nLast Sanitize Operation Completed Without Error")["state"], "ok")


class NvmeJobNeverFakesSuccess(unittest.TestCase):
    def _job(self, sanlog_out, text_out=""):
        from drivesanitizer.model import Drive
        r = MockRunner()
        r.allow_raw_writes = True            # let the poll loop behave as on a real run
        r.add("nvme sanitize-log /dev/nvme0 -o json", sanlog_out)
        r.add("nvme sanitize-log /dev/nvme0", text_out)
        r.add("nvme sanitize /dev/nvme0", "")
        d = Drive(kname="nvme0n1", path="/dev/nvme0n1", model="X", serial="S1", size=1)
        m = probe.Method("nvme-sanitize-crypto", "x", "nvme-sanitize", "", {"ctrl": "/dev/nvme0", "sanact": 4})
        return Job(d, m, Options(), Env(runner=r, own_paths=[]), r), r

    def test_failed_state_aborts(self):
        job, _ = self._job('{"sstat": 3}')
        with self.assertRaises(EraseError):
            job._nvme_sanitize()                      # 'failed' -> exit-failure issued, then the new run reports failed

    def test_ok_state_is_success(self):
        job, r = self._job('{"sstat": 257, "sprog": 65535}')
        job._nvme_sanitize()
        self.assertTrue(job.evidence_ok)
        self.assertIn(["nvme", "sanitize", "/dev/nvme0", "-a", "4"], r.destructive_calls())


class DryRun(unittest.TestCase):
    def test_dry_run_runner_never_executes_destructive(self):
        r = DryRunRunner()
        res = r.run(["definitely-not-a-real-binary", "--wipe"], destructive=True)
        self.assertTrue(res.ok)
        self.assertEqual(len(r.skipped), 1)
        self.assertFalse(r.allow_raw_writes)


if __name__ == "__main__":
    unittest.main()
