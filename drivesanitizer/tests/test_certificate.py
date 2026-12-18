"""Erase certificate: data, PDF rendering, save-location rules, safe writing.

The end-to-end report comes from a real software-overwrite Job on a temp IMAGE FILE (never a
device); everything else uses hand-made reports and fake mount tables.
"""
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from drivesanitizer import certificate as C
from drivesanitizer import certsave, hostinfo
from drivesanitizer.certificate_layout import default_layout
from drivesanitizer.devio import MiB
from drivesanitizer.eraser import Job, Options
from drivesanitizer.model import Drive, Method
from drivesanitizer.protect import Env
from drivesanitizer.util import MockRunner

HAVE_CAIRO = C.available() == ""
PDFTOTEXT = shutil.which("pdftotext")


def pdf_text(path):
    return subprocess.run([PDFTOTEXT, "-layout", path, "-"], capture_output=True, text=True).stdout


def pdf_pages(path):
    if shutil.which("pdfinfo"):
        out = subprocess.run(["pdfinfo", path], capture_output=True, text=True).stdout
        for ln in out.splitlines():
            if ln.startswith("Pages:"):
                return int(ln.split()[1])
    with open(path, "rb") as f:
        return f.read().count(b"/Type /Page\n") or f.read().count(b"/Type /Page")


class ImageJob(Job):
    """Real Job flow on an image file: software overwrite + full read-back. prepare() is stubbed
    because an image file is not a block device lsblk would list."""

    def prepare(self):
        self.affected = [self.drive]


def real_report(tmp, verify=True):
    img = os.path.join(tmp, "disk.img")
    with open(img, "wb") as f:
        for i in range(8):
            f.write(os.urandom(MiB) if i % 2 else (b"Customer record 4711. " * 60000)[:MiB])
    d = Drive(kname="sdx", path=img, model="Test Disk 8M", vendor="ACME", serial="SER-0001", wwn="0x5000abcd",
              size=8 * MiB, transport="sata", rotational=True, logical_sector=512, info={"ata_firmware": "FW1"})
    m = Method("software-zero", "Software overwrite with zeros (1 pass)", "software", "", {"dev": img}, None,
               [img], purge=False)
    d.methods = [m]
    r = MockRunner()
    r.allow_raw_writes = True                   # writes go to the image file only (in-process)
    r.add("wipefs", "")                         # no signatures found
    job = ImageJob(d, m, Options(verify=verify), Env(runner=r, own_paths=[]), r, report_dir=tmp)
    return job.run(), d


def hand_report(level="verified", dry_run=False, evidence=True, path="/dev/sdb"):
    return {"tool": "DriveSanitizer", "version": "0.3.0", "started_utc": "2026-12-18T08:00:00+00:00",
            "finished_utc": "2026-12-18T08:05:30+00:00", "level": level, "headline": f"{level} headline",
            "drive": {"path": path, "model": "M", "serial": "SN123456", "wwn": "", "size_bytes": 10 ** 9,
                      "transport": "sata"},
            "method": {"id": "ata-sanitize-crypto", "label": "Sanitize: Crypto Scramble", "kind": "ata-sanitize",
                       "params": {}, "est_seconds": 30, "affects": [path], "purge": True},
            "options": {"verify": level != "unverified", "zero_fill": False, "thorough": False},
            "evidence": {"drive_reported_success": evidence, "text": "Drive reports: done."},
            "verification": [], "commands": [{"argv": ["hdparm", "--sanitize-crypto-scramble", path], "rc": 0,
                                              "destructive": True, "stderr": ""}],
            "warnings": [], "caveats": ["Read-back covers addressable sectors only."], "dry_run": dry_run,
            "host": {"hostname": "testhost", "dmi": {"sys_vendor": "ACME", "product_name": "Box"}}}


class CertificateData(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="dscert-", dir=os.environ.get("DS_TMP", None))
        cls.report, cls.drive = real_report(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_real_job_report_gives_complete_certificate(self):
        self.assertEqual(self.report["level"], "proven-empty", self.report["headline"])
        data = C.build_certificate_data(self.report, self.drive,
                                        {"name": "Ann Operator", "organisation": "Org", "asset_tag": "INV-7"})
        must = ["certificate.id", "certificate.issued_utc", "certificate.tool_version", "result.statement",
                "standard.category", "drive.vendor", "drive.model", "drive.serial", "drive.wwn", "drive.firmware",
                "drive.capacity_bytes", "drive.interface", "drive.media", "drive.logical_sector_bytes",
                "drive.device_path", "method.label", "method.kind", "timing.started_utc", "timing.finished_utc",
                "timing.duration_text", "evidence.text", "operator.name", "operator.asset_tag", "host.hostname",
                "host.kernel"]
        for p in must:
            self.assertNotIn(C.get(data, p), (None, ""), p)
        self.assertEqual(data["result"]["statement"], "SUCCESSFUL – verified empty")
        self.assertEqual(data["standard"]["category"], "Clear")                  # software overwrite
        self.assertEqual(data["drive"]["firmware"], "FW1")
        self.assertTrue(data["certificate"]["valid"])
        self.assertEqual(data["certificate"]["watermark"], "")
        self.assertRegex(data["certificate"]["id"], r"^DS-\d{8}T\d{6}-SER0001$")
        v = data["verification"][0]
        self.assertEqual(v["bytes_scanned"], 8 * MiB)
        self.assertEqual(v["sectors_scanned"], 8 * MiB // 512)
        self.assertIn("no filesystem or partition signature", v["wipefs"])
        self.assertIn("unchanged", v["fingerprint_text"])
        self.assertTrue(any(c["destructive"] is False or c["destructive"] for c in data["commands"]))
        self.assertIn("not verified by this tool", " ".join(data["caveats"]))
        # canonical record + hash
        b = C.canonical_json(data)
        self.assertEqual(json.loads(b), json.loads(json.dumps(data, default=str)))
        self.assertEqual(C.integrity_for(data)["sha256"], hashlib.sha256(b).hexdigest())
        self.assertEqual(C.canonical_json(data), b, "canonical form is stable")
        # every field a template can use is listed
        paths = C.field_paths(data)
        self.assertIn("drive.serial", paths)
        self.assertIn("verification[]", paths)

    def test_same_job_same_id(self):
        a = C.build_certificate_data(self.report, self.drive)
        b = C.build_certificate_data(self.report, self.drive)
        self.assertEqual(a["certificate"]["id"], b["certificate"]["id"])

    def test_no_certificate_for_failed_inconclusive_cancelled_unconfirmed(self):
        for lv in ("failed", "inconclusive", "cancelled", ""):
            with self.assertRaises(C.NotCertifiable):
                C.build_certificate_data(hand_report(lv))
        with self.assertRaises(C.NotCertifiable):
            C.build_certificate_data(None)
        with self.assertRaises(C.NotCertifiable):
            C.build_certificate_data(hand_report(evidence=False))

    def test_unverified_and_watermarks(self):
        u = C.build_certificate_data(hand_report("unverified"))
        self.assertEqual(u["result"]["statement"], "COMPLETED – not verified")
        self.assertFalse(u["verification_performed"])
        demo = C.build_certificate_data(hand_report(dry_run=True), demo=True)
        self.assertEqual(demo["certificate"]["watermark"], "DEMO – NOT A VALID CERTIFICATE")
        self.assertFalse(demo["certificate"]["valid"])
        dry = C.build_certificate_data(hand_report(dry_run=True))
        self.assertTrue(dry["certificate"]["watermark"].startswith("DRY RUN"))

    def test_covered_drive_uses_its_own_identity(self):
        n2 = Drive(kname="nvme0n2", path="/dev/nvme0n2", model="NS2", serial="SER-NS2", size=5)
        data = C.build_certificate_data(hand_report(path="/dev/nvme0n1"), n2)
        self.assertEqual((data["drive"]["serial"], data["drive"]["device_path"]), ("SER-NS2", "/dev/nvme0n2"))
        self.assertIn("/dev/nvme0n1", data["result"]["explanation"])
        self.assertTrue(data["certificate"]["id"].endswith("SERNS2"))
        # only nvme0n2's own read-back is on its certificate, not the other namespaces' results
        rep = hand_report(path="/dev/nvme0n1")
        rep["verification"] = [
            {"device": "/dev/nvme0n1", "verdict": {"level": "failed", "headline": "OLD DATA n1", "details": []}},
            {"device": "/dev/nvme0n2", "verdict": {"level": "verified", "headline": "ok n2", "details": []}}]
        data = C.build_certificate_data(rep, n2)
        self.assertEqual([v["device"] for v in data["verification"]], ["/dev/nvme0n2"])
        self.assertNotIn("OLD DATA", json.dumps(data["verification"]))


@unittest.skipUnless(HAVE_CAIRO, "pycairo / PangoCairo not installed")
class RenderPdf(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dspdf-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("DRIVESANITIZER_CERT_LAYOUT", None)

    def test_valid_pdf_with_all_key_text(self):
        data = C.build_certificate_data(hand_report(), None, {"name": "Ann"})
        integ = C.integrity_for(data, "certificate_x.json")
        p = os.path.join(self.tmp, "c.pdf")
        pages = C.render_pdf(data, default_layout(), p, integ)
        with open(p, "rb") as f:
            self.assertEqual(f.read(5), b"%PDF-")
        self.assertGreaterEqual(pages, 1)
        self.assertEqual(pdf_pages(p), pages)
        if PDFTOTEXT:
            t = pdf_text(p)
            for needle in (data["certificate"]["id"], "SN123456", "SUCCESSFUL", "NIST SP 800-88", integ["sha256"],
                           "sha256sum certificate_x.json", "Operator signature", "Ann"):
                self.assertIn(needle, t.replace("\n", " ") if needle == integ["sha256"] else t, needle)
            self.assertNotIn("NOT A VALID", t)

    def test_demo_watermark_and_multi_certificate_pdf(self):
        a = C.build_certificate_data(hand_report(dry_run=True), demo=True)
        b = C.build_certificate_data(hand_report(dry_run=True, path="/dev/sdc"), demo=True)
        raw = C.render_pdf_bytes([(a, C.integrity_for(a)), (b, C.integrity_for(b))], default_layout())
        p = os.path.join(self.tmp, "two.pdf")
        with open(p, "wb") as f:
            f.write(raw)
        self.assertGreaterEqual(pdf_pages(p), 2)
        if PDFTOTEXT:
            self.assertIn("NOT A VALID", pdf_text(p))

    def test_background_and_logo_hooks(self):
        import cairo
        png = os.path.join(self.tmp, "bg.png")
        s = cairo.ImageSurface(cairo.FORMAT_ARGB32, 60, 80)
        cr = cairo.Context(s)
        cr.set_source_rgb(0.9, 0.95, 1)
        cr.paint()
        s.write_to_png(png)
        svg = os.path.join(self.tmp, "logo.svg")
        with open(svg, "w") as f:
            f.write('<svg xmlns="http://www.w3.org/2000/svg" width="100" height="40">'
                    '<rect width="100" height="40" fill="#336"/></svg>')
        data = C.build_certificate_data(hand_report())
        bgpdf = os.path.join(self.tmp, "bg.pdf")
        C.render_pdf(data, default_layout(), bgpdf)
        have = {"svg": importlib.util.find_spec("gi") is not None, "pdf": True}
        for bg, logo in ((png, None), (bgpdf, svg)):
            lay = default_layout()
            lay.background, lay.logo = bg, logo
            out = os.path.join(self.tmp, f"out-{os.path.basename(bg)}.pdf")
            try:
                C.render_pdf(data, lay, out)
            except ValueError as e:            # Rsvg / Poppler typelib missing on this machine
                if "Namespace" in str(e):
                    self.skipTest(str(e))
                raise
            self.assertGreater(os.path.getsize(out), 1000)
        self.assertTrue(have)

    def test_custom_layout_file(self):
        lf = os.path.join(self.tmp, "my_layout.py")
        with open(lf, "w") as f:
            f.write("from drivesanitizer.certificate_layout import Layout, Block\n"
                    "def layout():\n"
                    "    return Layout(name='custom', blocks=[Block('title', 'My Custom Title'), Block('result')])\n")
        os.environ["DRIVESANITIZER_CERT_LAYOUT"] = lf
        lay = C.load_layout()
        self.assertEqual(lay.name, "custom")
        p = os.path.join(self.tmp, "custom.pdf")
        C.render_pdf(C.build_certificate_data(hand_report()), lay, p)
        if PDFTOTEXT:
            self.assertIn("My Custom Title", pdf_text(p))


class Location(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="dsloc-")
        self.stick = os.path.join(self.base, "USBSTICK")
        os.makedirs(os.path.join(self.stick, "certs"))
        self.allowed = (self.base + "/",)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def mi(self, mountpoint, fstype="vfat", source="/dev/sdb1", opts="rw,relatime", devno="8:17", sup="rw"):
        return ("22 1 0:21 / / rw - overlay airootfs rw\n"
                f"99 22 {devno} / {mountpoint.replace(' ', chr(92) + '040')} {opts} - {fstype} {source} {sup}\n")

    def check(self, mountinfo, **kw):
        kw.setdefault("allowed_prefixes", self.allowed)
        return certsave.check_location(os.path.join(self.stick, "certs"), mountinfo, **kw)

    def test_ok_case(self):
        self.assertIsNone(self.check(self.mi(self.stick)))

    def test_ram_filesystems_refused(self):
        for fs, src, devno in (("tmpfs", "tmpfs", "0:40"), ("overlay", "airootfs", "0:30"),
                               ("squashfs", "/dev/loop0", "7:0"), ("ext4", "/dev/zram0", "252:0")):
            err = self.check(self.mi(self.stick, fs, src, devno=devno))
            self.assertIsNotNone(err, fs)
            self.assertIn("RAM", err)

    def test_system_root_refused(self):
        root_only = "22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
        err = certsave.check_location(os.path.join(self.stick, "certs"), root_only)
        self.assertIn("belongs to the running system", err)
        # a folder below /run/media etc. that is not itself on a mounted drive (stick unplugged)
        err = self.check(self.mi(self.base.rstrip("/")), allowed_prefixes=(self.base + "/",))
        self.assertIn("No drive is mounted", err)

    def test_drive_mounted_right_at_mnt_or_media(self):
        mnt = os.path.join(self.base, "mnt")
        os.makedirs(os.path.join(mnt, "certs"))
        kw = dict(allowed_prefixes=(mnt + "/",), allowed_exact=(mnt + "/",))
        ok = certsave.check_location(os.path.join(mnt, "certs"), self.mi(mnt), **kw)
        self.assertIsNone(ok, "mount /dev/sdb1 /mnt is a normal manual mount")
        only_root = "22 1 0:21 / / rw - overlay airootfs rw\n"           # nothing mounted at /mnt: live RAM
        self.assertIn("RAM", certsave.check_location(os.path.join(mnt, "certs"), only_root, **kw))
        # /run/media itself is never a drive (it is the parent of the automount folders)
        self.assertIn("/run/media/", certsave.ALLOWED_PREFIXES)
        self.assertNotIn("/run/media/", certsave.ALLOWED_EXACT)

    def test_read_only_refused(self):
        self.assertIn("read-only", self.check(self.mi(self.stick, opts="ro,relatime")))
        self.assertIn("read-only", self.check(self.mi(self.stick, sup="ro")))

    def test_network_or_virtual_refused(self):
        self.assertIn("not on a local drive", self.check(self.mi(self.stick, "nfs4", "server:/x", devno="0:50")))

    def test_erased_busy_or_protected_drive_refused(self):
        for why in ("was erased in this session", "is being erased right now", "is a protected system / boot medium"):
            err = self.check(self.mi(self.stick), disks_of=lambda m: {"sdb"}, blocked={"sdb": why})
            self.assertIn(why, err)
        self.assertIsNone(self.check(self.mi(self.stick), disks_of=lambda m: {"sdb"}, blocked={"sdc": "x"}))

    def test_missing_folder(self):
        self.assertIn("does not exist", certsave.check_location(os.path.join(self.base, "nope"), ""))

    def test_mount_option_parser_keeps_ro_flag_and_spaces(self):
        ms = certsave.parse_mountinfo("36 35 8:17 / /run/media/u/MY\\040STICK ro,nosuid - vfat /dev/sdb1 rw\n")
        self.assertEqual(ms[0].mountpoint, "/run/media/u/MY STICK")
        self.assertTrue(ms[0].readonly)


class SafeWrite(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="dswrite-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_atomic_readback_and_no_overwrite(self):
        out = certsave.write_files(self.d, "certificate_DS-1", [(".pdf", b"%PDF-1"), (".json", b"{}")])
        self.assertEqual([os.path.basename(p) for p, _h in out], ["certificate_DS-1.pdf", "certificate_DS-1.json"])
        self.assertEqual(out[1][1], hashlib.sha256(b"{}").hexdigest())
        with open(os.path.join(self.d, "certificate_DS-1.json"), "rb") as f:
            self.assertEqual(f.read(), b"{}")
        # a clash on ANY of the files moves BOTH to the same new suffix; nothing is overwritten
        with open(os.path.join(self.d, "certificate_DS-2.json"), "wb") as f:
            f.write(b"keep me")
        out2 = certsave.write_files(self.d, "certificate_DS-2", [(".pdf", b"x"), (".json", b"y")])
        self.assertEqual([os.path.basename(p) for p, _h in out2], ["certificate_DS-2-2.pdf", "certificate_DS-2-2.json"])
        with open(os.path.join(self.d, "certificate_DS-2.json"), "rb") as f:
            self.assertEqual(f.read(), b"keep me")
        out3 = certsave.write_files(self.d, "certificate_DS-1", [(".pdf", b"z"), (".json", b"z")])
        self.assertTrue(out3[0][0].endswith("certificate_DS-1-2.pdf"))
        self.assertFalse([f for f in os.listdir(self.d) if ".tmp-" in f], "no temp files left")

    def test_content_may_name_its_own_final_files(self):
        seen = []

        def files(stem):
            seen.append(stem)
            return [(".pdf", f"see {stem}.json".encode()), (".json", b"{}")]
        open(os.path.join(self.d, "c.pdf"), "w").close()
        out = certsave.write_files(self.d, "c", files, exts=(".pdf", ".json"))
        self.assertEqual(seen, ["c-2"])
        with open(out[0][0], "rb") as f:
            self.assertEqual(f.read(), b"see c-2.json")

    def test_failure_leaves_no_empty_reservations(self):
        def boom(stem):
            raise RuntimeError("render failed")
        with self.assertRaises(RuntimeError):
            certsave.write_files(self.d, "c", boom, exts=(".pdf", ".json"))
        self.assertEqual(os.listdir(self.d), [])

    def test_unsafe_characters_are_replaced(self):
        out = certsave.write_files(self.d, "a:b/c", [(".json", b"1")])
        self.assertEqual(os.path.basename(out[0][0]), "a_b_c.json")

    @unittest.skipUnless(HAVE_CAIRO, "pycairo / PangoCairo not installed")
    def test_printed_hash_matches_sha256sum_of_saved_record(self):
        data = C.build_certificate_data(hand_report(), None, {"name": "Ann"})
        record = C.canonical_json(data)
        holder = {}

        def files(stem):
            holder["integ"] = C.integrity_for(data, stem + ".json")
            return [(".pdf", C.render_pdf_bytes([(data, holder["integ"])])), (".json", record)]
        out = certsave.write_files(self.d, C.file_base(data), files, exts=(".pdf", ".json"))
        jpath = out[1][0]
        if shutil.which("sha256sum"):
            got = subprocess.run(["sha256sum", jpath], capture_output=True, text=True).stdout.split()[0]
        else:
            got = hashlib.sha256(open(jpath, "rb").read()).hexdigest()
        self.assertEqual(got, holder["integ"]["sha256"])
        self.assertEqual(holder["integ"]["json_name"], os.path.basename(jpath))
        if PDFTOTEXT:
            self.assertIn(got, pdf_text(out[0][0]))


class HostInfo(unittest.TestCase):
    def test_reads_image_version_and_tolerates_missing_dmi(self):
        root = tempfile.mkdtemp(prefix="dshost-")
        try:
            os.makedirs(os.path.join(root, "etc"))
            with open(os.path.join(root, "etc/os-release"), "w") as f:
                f.write('PRETTY_NAME="Arch Linux"\nIMAGE_ID=diskimg-rescue\nIMAGE_VERSION=2026.12.18\n')
            os.makedirs(os.path.join(root, "run/archiso"))
            h = hostinfo.host_info(root)
            self.assertEqual((h["os"], h["image_id"], h["image_version"], h["live_system"]),
                             ("Arch Linux", "diskimg-rescue", "2026.12.18", True))
            self.assertEqual(h["dmi"], {})
            self.assertTrue(h["hostname"])
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
