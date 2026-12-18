"""'This PC' volumes (fallback picker), the portal helper, and reports that survive an app restart.

No real mount/unmount ever happens here: every command goes to a MockRunner; temp dirs stand in for
mount points.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone

from drivesanitizer import batch, certificate, certsave, erased_registry, portal, reports, volumes
from drivesanitizer.batch import BatchItem, BatchRunner, plan
from drivesanitizer.devio import MiB
from drivesanitizer.eraser import Job, Options
from drivesanitizer.model import Drive, Method, PartInfo
from drivesanitizer.protect import Env
from drivesanitizer.util import CmdResult, MockRunner

GB = 10 ** 9
LSBLK = {"blockdevices": [
    {"name": "/dev/loop0", "kname": "/dev/loop0", "path": "/dev/loop0", "type": "loop", "size": 10 ** 9,
     "fstype": "squashfs", "mountpoints": ["/run/archiso/airootfs"]},
    {"name": "/dev/nvme0n1", "kname": "/dev/nvme0n1", "path": "/dev/nvme0n1", "type": "disk", "size": 512 * GB,
     "model": "Samsung SSD 980", "vendor": None, "tran": "nvme", "rm": False, "ro": False, "mountpoints": [None],
     "children": [
         {"name": "/dev/nvme0n1p1", "kname": "/dev/nvme0n1p1", "path": "/dev/nvme0n1p1", "type": "part",
          "fstype": "vfat", "label": "SYSTEM", "size": 100 * 10 ** 6, "mountpoints": [None]},
         {"name": "/dev/nvme0n1p2", "kname": "/dev/nvme0n1p2", "path": "/dev/nvme0n1p2", "type": "part",
          "fstype": "ntfs", "label": "Windows", "size": 400 * GB, "mountpoints": [None]},
         {"name": "/dev/nvme0n1p3", "kname": "/dev/nvme0n1p3", "path": "/dev/nvme0n1p3", "type": "part",
          "fstype": "swap", "size": 8 * GB, "mountpoints": ["[SWAP]"]},
         {"name": "/dev/nvme0n1p4", "kname": "/dev/nvme0n1p4", "path": "/dev/nvme0n1p4", "type": "part",
          "fstype": "ext4", "label": "data", "size": 100 * GB, "mountpoints": ["/run/media/live/data"],
          "fsavail": 40 * GB}]},
    {"name": "/dev/sda", "kname": "/dev/sda", "path": "/dev/sda", "type": "disk", "size": 1000 * GB,
     "model": "CT1000MX500SSD1", "vendor": "ATA", "tran": "sata", "rm": False, "ro": False, "mountpoints": [None],
     "children": [{"name": "/dev/sda1", "kname": "/dev/sda1", "path": "/dev/sda1", "type": "part",
                   "fstype": "crypto_LUKS", "size": 1000 * GB, "mountpoints": [None],
                   "children": [{"name": "/dev/mapper/home", "kname": "/dev/dm-0", "path": "/dev/mapper/home",
                                 "type": "crypt", "fstype": "ext4", "label": "home", "size": 999 * GB,
                                 "mountpoints": [None]}]}]},
    {"name": "/dev/sdb", "kname": "/dev/sdb", "path": "/dev/sdb", "type": "disk", "size": 32 * GB,
     "model": "DataTraveler", "vendor": "Kingston", "tran": "usb", "rm": True, "ro": False, "mountpoints": [None],
     "children": [{"name": "/dev/sdb1", "kname": "/dev/sdb1", "path": "/dev/sdb1", "type": "part",
                   "fstype": "vfat", "label": "STICK", "size": 32 * GB, "mountpoints": [None]}]},
    {"name": "/dev/sdc", "kname": "/dev/sdc", "path": "/dev/sdc", "type": "disk", "size": 128 * GB,
     "model": "Extreme", "vendor": "SanDisk", "tran": "usb", "rm": True, "ro": False, "fstype": "exfat",
     "label": "WHOLE", "mountpoints": [None]},
    {"name": "/dev/sdd", "kname": "/dev/sdd", "path": "/dev/sdd", "type": "disk", "size": 4 * GB,
     "model": "Live", "tran": "usb", "rm": True, "ro": False, "mountpoints": [None],
     "children": [{"name": "/dev/sdd1", "kname": "/dev/sdd1", "path": "/dev/sdd1", "type": "part",
                   "fstype": "iso9660", "label": "RESCUE", "size": 2 * GB, "mountpoints": ["/run/archiso/bootmnt"]},
                  {"name": "/dev/sdd2", "kname": "/dev/sdd2", "path": "/dev/sdd2", "type": "part",
                   "fstype": None, "size": 2 * GB, "mountpoints": [None]}]},
    {"name": "/dev/sde", "kname": "/dev/sde", "path": "/dev/sde", "type": "disk", "size": 2 * GB,
     "model": "SD", "tran": "usb", "rm": True, "ro": True, "mountpoints": [None],
     "children": [{"name": "/dev/sde1", "kname": "/dev/sde1", "path": "/dev/sde1", "type": "part",
                   "fstype": "vfat", "label": "LOCKED", "size": 2 * GB, "mountpoints": [None]}]},
]}


def vols(disks):
    return {v.path: v for d in disks for v in d.volumes}


class ParseVolumes(unittest.TestCase):
    def setUp(self):
        self.disks = volumes.parse_lsblk(json.dumps(LSBLK))
        self.v = vols(self.disks)

    def test_disks_grouped_loop_skipped(self):
        self.assertEqual([d.path for d in self.disks], ["/dev/nvme0n1", "/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd", "/dev/sde"])
        self.assertEqual(self.disks[0].transport_label, "NVMe")
        self.assertEqual(self.disks[1].title, "CT1000MX500SSD1")            # vendor "ATA" is not shown
        self.assertEqual(self.disks[2].title, "Kingston DataTraveler")
        self.assertEqual(self.disks[2].transport_label, "USB")

    def test_data_volumes_mounted_and_not(self):
        data, stick = self.v["/dev/nvme0n1p4"], self.v["/dev/sdb1"]
        self.assertTrue(data.usable and data.mounted)
        self.assertEqual(data.mountpoint, "/run/media/live/data")
        self.assertIn("40.0 GB free", data.summary)
        self.assertTrue(stick.usable and not stick.mounted)
        self.assertEqual((stick.state, stick.name, stick.removable), ("not mounted", "STICK", True))
        self.assertTrue(self.v["/dev/nvme0n1p2"].usable, "NTFS is a normal data filesystem")
        whole = self.v["/dev/sdc"]
        self.assertTrue(whole.whole_disk and whole.usable)
        self.assertEqual(whole.fstype, "exfat")

    def test_unusable_volumes_have_reasons(self):
        self.assertIn("Encrypted", self.v["/dev/sda1"].reason)
        self.assertFalse(self.v["/dev/sda1"].usable)
        self.assertTrue(self.v["/dev/mapper/home"].usable, "an already unlocked LUKS volume can be used")
        self.assertIn("Swap", self.v["/dev/nvme0n1p3"].reason)
        self.assertIn("Read-only medium", self.v["/dev/sdd1"].reason)
        self.assertIn("No filesystem", self.v["/dev/sdd2"].reason)
        self.assertIn("Write-protected", self.v["/dev/sde1"].reason)
        self.assertEqual(volumes.classify("LVM2_member", False)[1], "Part of an LVM / RAID set")
        self.assertIn("Unsupported", volumes.classify("zfs", False)[1])

    def test_blocked_disks_and_refused_mounts_are_disabled(self):
        volumes.apply_blocked(self.disks, {"sdb": "was erased in this session"},
                              check_mounted=lambda mp: "in RAM" if mp.startswith("/run/media/live/data") else None)
        v = vols(self.disks)
        self.assertFalse(v["/dev/sdb1"].usable)
        self.assertEqual(v["/dev/sdb1"].reason, "This drive was erased in this session.")
        self.assertEqual(v["/dev/nvme0n1p4"].reason, "in RAM")
        self.assertTrue(v["/dev/sdc"].usable)

    def test_volume_for_folder(self):
        self.assertEqual(volumes.volume_for_folder(self.disks, "/run/media/live/data/certs").path, "/dev/nvme0n1p4")
        self.assertIsNone(volumes.volume_for_folder(self.disks, "/tmp"))


class Mounting(unittest.TestCase):
    def setUp(self):
        volumes.forget_mounts_for_tests()
        self.base = tempfile.mkdtemp(prefix="dsmnt-")
        self.disks = volumes.parse_lsblk(json.dumps(LSBLK))
        self.v = vols(self.disks)

    def tearDown(self):
        volumes.forget_mounts_for_tests()
        shutil.rmtree(self.base, ignore_errors=True)

    def test_udisks_mount_command_and_output_parsing(self):
        self.assertEqual(volumes.udisks_mount_cmd("/dev/sdb1"),
                         ["udisksctl", "mount", "-b", "/dev/sdb1", "--no-user-interaction"])
        self.assertEqual(volumes.parse_udisks_mount("Mounted /dev/sdb1 at /run/media/root/STICK\n"),
                         "/run/media/root/STICK")
        self.assertEqual(volumes.parse_udisks_mount("Mounted /dev/sdb1 at /run/media/root/MY STICK.\n"),
                         "/run/media/root/MY STICK")
        r = MockRunner()
        r.add("udisksctl mount -b /dev/sdb1", "Mounted /dev/sdb1 at /run/media/root/STICK\n")
        r.add("findmnt", "rw,nosuid,relatime\n")
        res = volumes.mount(r, self.v["/dev/sdb1"], self.base)
        self.assertTrue(res.ok and not res.readonly and res.by_us)
        self.assertEqual(res.mountpoint, "/run/media/root/STICK")
        self.assertTrue(self.v["/dev/sdb1"].mounted_by_us)

    def test_fallback_mount_into_mnt_when_udisks_is_missing(self):
        r = MockRunner()
        r.add("mount /dev/sdb1", "")
        r.add("findmnt", "rw\n")
        res = volumes.mount(r, self.v["/dev/sdb1"], self.base)      # udisksctl: no canned answer = rc 127
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.mountpoint, os.path.join(self.base, "STICK"))
        self.assertTrue(os.path.isdir(res.mountpoint))
        self.assertEqual(r.calls[1][0], ["mount", "/dev/sdb1", os.path.join(self.base, "STICK")])

    def test_failed_mount_removes_the_folder_it_made(self):
        r = MockRunner()
        r.add("udisksctl mount", "", rc=1, err="Error mounting /dev/sdb1: wrong fs type")
        r.add("mount /dev/sdb1", "", rc=32, err="mount: wrong fs type, bad option, bad superblock")
        res = volumes.mount(r, self.v["/dev/sdb1"], self.base)
        self.assertFalse(res.ok)
        self.assertIn("wrong fs type", res.message)
        self.assertEqual(os.listdir(self.base), [])

    def test_dirty_ntfs_reports_the_kernel_error_and_why(self):
        r = MockRunner()
        err = ("Error mounting /dev/nvme0n1p2 at /run/media/root/Windows: wrong fs type, bad option, bad superblock "
               "on /dev/nvme0n1p2, missing codepage or helper program, or other error. The disk contains an unclean "
               "file system (0, 0). Metadata kept in Windows cache, refused to mount.")
        r.add("udisksctl mount", "", rc=1, err=err)
        r.add("mount ", "", rc=32, err="mount: /mnt/Windows: volume is dirty and \"force\" flag is not set")
        res = volumes.mount(r, self.v["/dev/nvme0n1p2"], self.base)
        self.assertFalse(res.ok)
        self.assertIn("unclean file system", res.message)
        self.assertIn("volume is dirty", res.message)
        self.assertIn("Fast Startup", res.message)

    def test_read_only_result_is_refused_with_reason(self):
        r = MockRunner()
        r.add("udisksctl mount", "Mounted /dev/nvme0n1p2 at /run/media/root/Windows\n")
        r.add("findmnt", "ro,relatime\n")
        res = volumes.mount(r, self.v["/dev/nvme0n1p2"], self.base)
        self.assertTrue(res.ok and res.readonly)
        self.assertIn("read-only", res.message)
        self.assertIn("Windows", res.message)

    def test_safely_remove(self):
        r = MockRunner()
        r.add("sync", "")
        r.add("udisksctl unmount", "Unmounted /dev/sdb1.\n")
        r.add("udisksctl power-off", "")
        r.add("lsblk", json.dumps(LSBLK))                 # after unmounting: nothing else of sdb is open
        stick = self.v["/dev/sdb1"]
        res = volumes.safely_remove(r, stick, "/run/media/live/STICK", mounted_here=True)
        self.assertTrue(res.ok and res.powered_off)
        self.assertEqual(res.message, "You can remove STICK now.")
        argv = [c[0] for c in r.calls]
        self.assertEqual(argv[0], ["sync"])
        self.assertIn(["udisksctl", "unmount", "-b", "/dev/sdb1", "--no-user-interaction"], argv)
        self.assertIn(["udisksctl", "power-off", "-b", "/dev/sdb", "--no-user-interaction"], argv)
        # mounted by someone else: unmount only, never switch the drive off
        r2 = MockRunner()
        r2.add("sync", "")
        r2.add("udisksctl unmount", "")
        res = volumes.safely_remove(r2, stick, "/run/media/live/STICK", mounted_here=False)
        self.assertTrue(res.ok and not res.powered_off)
        self.assertFalse(any(c[0][:2] == ["udisksctl", "power-off"] for c in r2.calls))

    def test_other_partition_still_open_means_do_not_unplug(self):
        two = json.loads(json.dumps(LSBLK))
        sdb = next(d for d in two["blockdevices"] if d["name"] == "/dev/sdb")
        sdb["children"].append({"name": "/dev/sdb2", "kname": "/dev/sdb2", "path": "/dev/sdb2", "type": "part",
                                "fstype": "vfat", "label": "VTOYEFI", "size": 32 * 10 ** 6,
                                "mountpoints": ["/run/media/live/VTOYEFI"]})
        r = MockRunner()
        r.add("sync", "")
        r.add("udisksctl unmount", "")
        r.add("lsblk", json.dumps(two))
        res = volumes.safely_remove(r, self.v["/dev/sdb1"], "/run/media/live/STICK", mounted_here=True)
        self.assertTrue(res.ok)
        self.assertIn("Do not unplug it yet", res.message)
        self.assertIn("VTOYEFI", res.message)
        self.assertFalse(res.powered_off)
        self.assertFalse(any(c[0][:2] == ["udisksctl", "power-off"] for c in r.calls))
        # when the drive cannot be listed afterwards, it is not switched off either
        r2 = MockRunner()
        r2.add("sync", "")
        r2.add("udisksctl unmount", "")
        res = volumes.safely_remove(r2, self.v["/dev/sdb1"], "/run/media/live/STICK", mounted_here=True)
        self.assertTrue(res.ok and not res.powered_off)

    def test_safely_remove_falls_back_to_umount_and_explains_busy(self):
        r = MockRunner()
        r.add("udisksctl unmount", "", rc=1, err="Error unmounting: target is busy")
        r.add("umount", "", rc=32, err="umount: /run/media/live/STICK: target is busy.")
        res = volumes.safely_remove(r, self.v["/dev/sdb1"], "/run/media/live/STICK", mounted_here=True)
        self.assertFalse(res.ok)
        self.assertIn("still uses it", res.message)
        self.assertIn(["umount", "/run/media/live/STICK"], [c[0] for c in r.calls])

    def test_certsave_accepts_udisks_root_and_fallback_mount_points(self):
        for mp in ("/run/media/root/STICK", "/run/media/live/STICK", "/mnt/STICK"):
            p = tempfile.mkdtemp(dir=self.base)
            mi = f"22 1 0:21 / / rw - overlay airootfs rw\n99 22 8:17 / {p} rw,relatime - vfat /dev/sdb1 rw\n"
            # a temp dir plays the mount point; the real mount-point names must pass the prefix rule
            fake_prefix = (os.path.dirname(p) + "/",)
            self.assertIsNone(certsave.check_location(p, mi, allowed_prefixes=fake_prefix))
            mp_slash = mp.rstrip("/") + "/"
            self.assertTrue(any(mp_slash.startswith(x) and mp_slash != x for x in certsave.ALLOWED_PREFIXES), mp)


class PortalHelper(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        self.tmp = tempfile.mkdtemp(prefix="dsportal-")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        portal.HELPER = os.path.join(os.path.dirname(portal.__file__), "portal_pick.py")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_session_user_and_command_for_root(self):
        os.environ["SUDO_UID"] = str(os.getuid() if os.getuid() else 65534)
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/fake-bus"
        os.environ["XDG_CURRENT_DESKTOP"] = "rescue"
        import pwd
        expected = pwd.getpwuid(int(os.environ["SUDO_UID"])).pw_name
        self.assertEqual(portal.session_user(), expected)
        real = os.geteuid
        try:
            os.geteuid = lambda: 0                       # pretend to be the root GUI
            cmd = portal.helper_command(["--check"])
        finally:
            os.geteuid = real
        self.assertEqual(cmd[:4], ["runuser", "-u", expected, "--"])
        self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/fake-bus", cmd)
        self.assertIn("XDG_CURRENT_DESKTOP=rescue", cmd)
        self.assertEqual(cmd[-2:], [portal.HELPER, "--check"])
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS")
        self.assertIsNone(portal.helper_command([]), "no session bus: no portal, use the built-in picker")

    def test_not_used_under_broadway_or_when_disabled(self):
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/fake-bus"
        os.environ.pop("DRIVESANITIZER_NO_PORTAL", None)
        os.environ["GDK_BACKEND"] = "broadway"
        self.assertFalse(portal.usable())
        os.environ.pop("GDK_BACKEND")
        os.environ["DRIVESANITIZER_NO_PORTAL"] = "1"
        self.assertFalse(portal.usable())
        self.assertIn("error", portal.pick_folder("x"))

    def test_helper_answer_is_parsed(self):
        fake = os.path.join(self.tmp, "fake_pick.py")
        with open(fake, "w") as f:
            f.write("import sys, json\nprint('noise')\nprint(json.dumps({'path': '/run/media/live/STICK', "
                    "'args': sys.argv[1:]}))\n")
        portal.HELPER = fake
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/fake-bus"
        os.environ.pop("DRIVESANITIZER_NO_PORTAL", None)
        os.environ.pop("GDK_BACKEND", None)
        if os.geteuid() == 0:
            self.skipTest("runs the helper as another user when root")
        res = portal.pick_folder("Pick it")
        self.assertEqual(res["path"], "/run/media/live/STICK")
        self.assertEqual(res["args"], ["--title", "Pick it"])

    def test_helper_script_is_standalone(self):
        src = open(os.path.join(os.path.dirname(portal.__file__), "portal_pick.py")).read()
        self.assertNotIn("from .", src)
        self.assertNotIn("import drivesanitizer", src)


# ---------------------------------------------------------------------------
class ImageJob(Job):
    def prepare(self):
        self.affected = [self.drive]


class FakeNvmeJob(Job):
    def prepare(self):
        self.affected = [Drive(kname=os.path.basename(p), path=p) for p in self.method.affects]

    def capture(self):
        return {}

    def erase(self):
        self.evidence_ok, self.evidence_text = True, "fake"

    def settle(self):
        pass

    def verify(self, fps):
        from drivesanitizer import verify
        return [(d.path, verify.Verdict("verified", f"ok {d.path}", []), None) for d in self.affected]


def good(**kw):
    rep = {"schema": "drivesanitizer-report/1", "tool": "DriveSanitizer", "version": "0.3.1",
           "started_utc": "2026-12-18T07:00:00+00:00", "finished_utc": "2026-12-18T07:04:00+00:00",
           "level": "verified", "headline": "ok",
           "drive": {"path": "/dev/sdx", "kname": "sdx", "model": "M", "serial": "S1", "wwn": "", "size_bytes": 5},
           "method": {"id": "m", "label": "L", "kind": "software", "affects": ["/dev/sdx"], "purge": False},
           "options": {"verify": True}, "evidence": {"drive_reported_success": True, "text": "x"},
           "verification": [], "commands": [], "warnings": [], "caveats": [], "dry_run": False}
    rep.update(kw)
    return rep


class SavedReports(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="dsrep-")
        erased_registry.clear()
        batch._reset_global_state_for_tests()

    def tearDown(self):
        erased_registry.clear()
        shutil.rmtree(self.d, ignore_errors=True)

    def put(self, name, content):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        return p

    def test_scan_skips_everything_that_is_not_a_complete_report(self):
        ok = self.put("20261218T070000Z_sdx_S1.json", good())
        self.put("20261218T070000Z_sdx_S1.txt", "text")
        newer = self.put("20261218T080000Z_sdy_S2.json", good(finished_utc="2026-12-18T08:00:00+00:00",
                                                              drive=dict(good()["drive"], path="/dev/sdy", serial="S2")))
        self.put("broken.json", "{nope")
        self.put("old.json", good(schema="x/0"))
        self.put("nodrive.json", good(drive=None))
        self.put("batch_20261218T070000Z.json", good())
        self.put("certificate_DS-1.json", good())
        self.put("dry.json", good(dry_run=True, finished_utc="2026-12-18T09:00:00+00:00"))
        self.put("demo.json", good(dry_run=True, demo=True, finished_utc="2026-12-18T09:30:00+00:00"))
        self.put("dup.json", good())                     # same job as ok (copied): listed once
        found = reports.scan([self.d, "/nonexistent-dir"])
        self.assertEqual([os.path.basename(r.file) for r in found], [os.path.basename(newer), os.path.basename(ok)])
        self.assertEqual(found[1].report["report_file"], ok[:-5] + ".txt")
        demo = reports.scan([self.d], demo=True)
        self.assertEqual(os.path.basename(demo[0].file), "demo.json", "demo reports only in demo mode")
        listed = [r.file for r in reports.scan([self.d], exclude=[ok[:-5] + ".txt"])]
        self.assertNotIn(ok, listed, "reports of the running session are excluded")
        self.assertEqual(listed[0], newer)

    def test_certificate_after_restart_equals_the_live_one(self):
        img = os.path.join(self.d, "disk.img")
        with open(img, "wb") as f:
            f.write(os.urandom(4 * MiB))
        d = Drive(kname="sdx", path=img, model="Img", serial="IMG1", size=4 * MiB, transport="sata",
                  rotational=True, info={"ata_firmware": "F1"})
        m = Method("software-zero", "Software overwrite", "software", "", {}, None, [img], purge=False)
        d.methods = [m]
        r = MockRunner()
        r.allow_raw_writes = True                       # writes go to the image file only
        r.add("wipefs", "")
        br = BatchRunner(plan([BatchItem(d, m)]), Options(), Env(runner=r, own_paths=[]), r, job_cls=ImageJob,
                         report_dir=self.d).run()
        live_rep = br.result_for(br.plan.items[0]).report
        self.assertEqual(live_rep["level"], "proven-empty")
        self.assertEqual(live_rep["schema"], "drivesanitizer-report/1")
        when = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        op = {"name": "Ann", "asset_tag": "A1"}
        live = certificate.build_certificate_data(live_rep, d, op, issued=when)
        saved = reports.scan([self.d])
        self.assertEqual(len(saved), 1)
        again = certificate.build_certificate_data(saved[0].report, None, op, issued=when)
        self.assertEqual(certificate.canonical_json(live), certificate.canonical_json(again))
        self.assertEqual(certificate.integrity_for(live)["sha256"], certificate.integrity_for(again)["sha256"])

    def test_covered_namespace_gets_its_own_report_and_same_certificate(self):
        n1 = Drive(kname="nvme0n1", path="/dev/nvme0n1", model="N", serial="SN1", size=9, transport="nvme")
        n2 = Drive(kname="nvme0n2", path="/dev/nvme0n2", model="N", serial="SN2", size=9, transport="nvme")
        san = Method("nvme-sanitize-crypto", "Sanitize", "nvme-sanitize", "", {}, 5, [n1.path, n2.path])
        r = MockRunner()
        r.allow_raw_writes = True
        br = BatchRunner(plan([BatchItem(n1, san), BatchItem(n2, san)]), Options(), Env(runner=r, own_paths=[]), r,
                         job_cls=FakeNvmeJob, report_dir=self.d).run()
        live_rep = br.result_for(br.plan.items[1]).report
        self.assertEqual(live_rep["drive"]["serial"], "SN2")
        self.assertEqual(live_rep["covered_by"], "/dev/nvme0n1")
        self.assertTrue(live_rep["report_file"] and os.path.exists(live_rep["report_file"]))
        when = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        live = certificate.build_certificate_data(live_rep, n2, {}, issued=when)
        self.assertIn("/dev/nvme0n1", live["result"]["explanation"])
        saved = {r.drive["serial"]: r for r in reports.scan([self.d])}
        self.assertEqual(set(saved), {"SN1", "SN2"})
        again = certificate.build_certificate_data(saved["SN2"].report, None, {}, issued=when)
        self.assertEqual(certificate.canonical_json(live), certificate.canonical_json(again))

    def test_only_own_regular_files_are_trusted(self):
        real = self.put("real.json", good())
        os.symlink(real, os.path.join(self.d, "link.json"))
        os.mkdir(os.path.join(self.d, "dir.json"))
        self.assertEqual([os.path.basename(r.file) for r in reports.scan([self.d])], ["real.json"])
        if os.geteuid() == 0:
            return
        orig = os.geteuid
        try:
            os.geteuid = lambda: orig() + 1               # as if the file belonged to another user
            self.assertIsNone(reports.load(real), "a report planted by another user is ignored")
        finally:
            os.geteuid = orig

    def test_restore_only_reports_of_this_boot(self):
        self.put("a.json", good())                                              # finished 07:04 UTC
        saved = reports.scan([self.d])
        self.assertEqual(reports.restore_erased(saved, since=datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)), 0)
        self.assertEqual(reports.restore_erased(saved, since=datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)), 1)
        self.assertIsInstance(reports.boot_time(), (datetime, type(None)))

    def test_restore_erased_info_only_for_real_identified_successes(self):
        self.put("a.json", good())                                              # S1 verified
        self.put("b.json", good(drive=dict(good()["drive"], serial="", path="/dev/sdq")))    # no identity: skipped
        self.put("c.json", good(dry_run=True, drive=dict(good()["drive"], serial="DRY")))   # dry run: skipped
        self.put("d.json", good(drive=dict(good()["drive"], serial="S9"), level="unverified"))
        self.put("e.json", good(drive=dict(good()["drive"], serial="S9"), level="failed",
                                finished_utc="2026-12-18T09:00:00+00:00"))                  # later failure wins
        n = reports.restore_erased(reports.scan([self.d], demo=True))
        self.assertEqual(n, 2)
        d = Drive(kname="sdx", path="/dev/sdx", model="M", serial="S1", size=5)
        e = erased_registry.lookup(d)
        self.assertTrue(e is not None and e.earlier_run)
        self.assertIsNone(erased_registry.lookup(Drive(kname="sdx", path="/dev/sdx", model="M", serial="S9", size=5)),
                          "a later failed erase of the same drive cancels the earlier success")
        self.assertIsNone(erased_registry.was_erased(Drive(kname="sdq", path="/dev/sdq", model="M", serial="", size=5)))
        used = Drive(kname="sdx", path="/dev/sdx", model="M", serial="S1", size=5,
                     parts=[PartInfo("sdx1", "/dev/sdx1", "part", "ext4")])
        self.assertIsNone(erased_registry.lookup(used), "the usual invalidation still applies")


if __name__ == "__main__":
    unittest.main()
