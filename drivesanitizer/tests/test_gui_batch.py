"""Headless GUI smoke test in --demo mode (GTK Broadway): batches, concurrent batches, Jobs view.

    cd drivesanitizer && PYTHONPATH=. python3 tests/test_gui_batch.py -v

Skips itself when gtk4-broadwayd or PyGObject is missing, so ``unittest discover`` stays green
on machines without them. Demo mode only: no real drive is ever looked at.
"""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BROADWAYD = shutil.which("gtk4-broadwayd")
HAVE_GI = importlib.util.find_spec("gi") is not None


def _start_broadway():
    rt = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    n = 40 + os.getpid() % 50
    while os.path.exists(f"{rt}/broadway{n + 1}.socket"):
        n += 1
    proc = subprocess.Popen([BROADWAYD, f":{n}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.monotonic()
    while not os.path.exists(f"{rt}/broadway{n + 1}.socket") and time.monotonic() - t0 < 5:
        time.sleep(0.05)
    time.sleep(0.2)
    return proc, n


def _ago(seconds):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _earlier_report(**kw):
    # finished in this boot (an "earlier run of the app"), so its erased info is restored too
    rep = {"schema": "drivesanitizer-report/1", "tool": "DriveSanitizer", "version": "0.3.1",
           "started_utc": _ago(400), "finished_utc": _ago(300),
           "level": "verified", "headline": "Verified: no old data found",
           "drive": {"path": "/dev/sdx", "kname": "sdx", "model": "Earlier Disk 500", "vendor": "", "serial": "EARLY123",
                     "wwn": "", "size_bytes": 500 * 10 ** 9, "transport": "sata", "kind": "SATA SSD",
                     "rotational": False, "removable": False, "logical_sector_bytes": 512, "firmware": "E1"},
           "method": {"id": "ata-sanitize-crypto", "label": "Sanitize: Crypto Scramble", "kind": "ata-sanitize",
                      "params": {}, "est_seconds": 30, "affects": ["/dev/sdx"], "purge": True},
           "options": {"verify": True, "zero_fill": False, "thorough": False},
           "evidence": {"drive_reported_success": True, "text": "Drive reports: done."},
           "verification": [], "commands": [], "warnings": [], "caveats": ["Read-back covers addressable sectors."],
           "dry_run": False, "host": {"hostname": "earlier"}}
    rep.update(kw)
    return rep


def _write_earlier_reports(d):
    import json as _j
    files = {}
    for name, rep in (("good", _earlier_report()),
                      ("demo", _earlier_report(dry_run=True, demo=True, finished_utc=_ago(200),
                                               drive=dict(_earlier_report()["drive"], serial="DEMO777"))),
                      ("dryrun", _earlier_report(dry_run=True, finished_utc=_ago(100))),
                      ("oldschema", _earlier_report(schema="something-else/9"))):
        p = os.path.join(d, f"20261218T0700{len(files):02d}Z_sdx_{name}.json")
        with open(p, "w") as f:
            _j.dump(rep, f)
        files[name] = p
    for name, text in (("malformed", "{not json"), ("batch", "{}")):
        p = os.path.join(d, ("batch_20261218T070000Z" if name == "batch" else "20261218T070099Z_bad") + ".json")
        with open(p, "w") as f:
            f.write(text)
        files[name] = p
    return files


@unittest.skipUnless(BROADWAYD and HAVE_GI, "gtk4-broadwayd or PyGObject not available")
class GuiBatchDemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # PyGObject's own asyncio glue warns on newer Pythons; not ours, keep the output readable
        warnings.filterwarnings("ignore", message=".*get_event_loop_policy", category=DeprecationWarning)
        cls.bw, n = _start_broadway()
        cls.addClassCleanup(cls._stop_broadway)          # runs even if the rest of setUpClass fails
        # must be set before Gtk is imported (drivesanitizer.gui imports it)
        os.environ.update(GDK_BACKEND="broadway", BROADWAY_DISPLAY=f":{n}")
        cls.reports = tempfile.mkdtemp(prefix="ds-gui-reports-")
        cls.earlier_files = _write_earlier_reports(cls.reports)    # "saved by an earlier run of the app"
        for k, v in (("DRIVESANITIZER_NO_PORTAL", "1"),              # never open the desktop's chooser
                     ("DRIVESANITIZER_REPORT_DIR", cls.reports)):    # the report folder, as on the ISO
            cls.addClassCleanup(os.environ.__setitem__, k, os.environ[k]) if k in os.environ else \
                cls.addClassCleanup(os.environ.pop, k, None)
            os.environ[k] = v
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, GLib, Gtk
        from drivesanitizer import batch, demo, erased_registry, gui
        erased_registry.clear()                           # RAM-only session memory starts empty
        batch._reset_global_state_for_tests()
        demo.DemoJob.pace = 2.0                           # slow enough to start a 2nd batch meanwhile
        cls.addClassCleanup(setattr, demo.DemoJob, "pace", 1.0)
        cls.Gtk, cls.GLib, cls.gui = Gtk, GLib, gui
        cls.env, cls.runner, cls.tmp = demo.build()
        cls.app = gui.App(cls.env, cls.runner, demo=True, dry_run=False, report_dir=None,
                          application_id=f"org.drivesanitizer.Test{os.getpid()}",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)
        cls.app.activate()
        cls.win = cls.app.win

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "win", None) is not None and not cls.win._job_running:
            cls.win.destroy()
            cls.wait(lambda: False, 0.2)

    @classmethod
    def _stop_broadway(cls):
        cls.bw.terminate()
        try:
            cls.bw.wait(5)
        except subprocess.TimeoutExpired:
            cls.bw.kill()
        shutil.rmtree(getattr(cls, "reports", ""), ignore_errors=True)
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    # -- helpers -----------------------------------------------------------
    @classmethod
    def wait(cls, pred, t=10.0):
        ctx = cls.GLib.MainContext.default()
        t0 = time.monotonic()
        while time.monotonic() - t0 < t:
            while ctx.pending():
                ctx.iteration(False)
            if pred():
                return True
            time.sleep(0.03)
        return False

    def texts_of(self, widget):
        out = []

        def walk(w):
            if isinstance(w, self.Gtk.Label):
                out.append(w.get_text())
            c = w.get_first_child()
            while c is not None:
                walk(c)
                c = c.get_next_sibling()
        walk(widget)
        return "\n".join(out)

    def dialogs(self, cls):
        return [w for w in self.Gtk.Window.list_toplevels() if isinstance(w, cls) and w.get_visible()]

    def list_rows(self):
        out, i = [], 0
        while True:
            r = self.win.listbox.get_row_at_index(i)
            if r is None:
                return out
            out.append(r)
            i += 1

    def wait_list(self, page=True):
        w = self.win
        if page:
            w.stack.set_visible_child_name("list")
        self.assertTrue(self.wait(lambda: len(w.row_checks) == 6 and not w._scanning, 15))

    def choose_software_for_sdd(self):
        w = self.win
        w.listbox.select_row(w.rows["/dev/sdd"])
        self.wait(lambda: False, 0.2)
        self.assertEqual(w.selected.path, "/dev/sdd")
        w.show_all_cb.set_active(True)
        idx = next(i for i, m in enumerate(w._method_list) if m.kind == "software")
        w.method_dd.set_selected(idx + 1)
        self.wait(lambda: False, 0.1)

    def open_batch_dialog(self, trigger):
        trigger()
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.BatchConfirmDialog), 3))
        return self.dialogs(self.gui.BatchConfirmDialog)[0]

    def confirm(self, dlg, n):
        self.assertEqual(dlg.get_titlebar().get_decoration_layout(), ":close")
        self.assertFalse(dlg.go.get_sensitive())
        self.wait(lambda: False, 3.3)                                    # the 3-second delay
        if n >= 2:
            self.assertFalse(dlg.go.get_sensitive(), "count not typed yet")
            dlg.entry.set_text(str(n + 1))
            self.wait(lambda: False, 0.1)
            self.assertFalse(dlg.go.get_sensitive(), "wrong count must not enable Erase")
            dlg.entry.set_text(str(n))
            self.wait(lambda: False, 0.1)
        self.assertTrue(dlg.go.get_sensitive())
        before = len(self.win.manager.batches)
        dlg.go.emit("clicked")
        self.assertTrue(self.wait(lambda: len(self.win.manager.batches) == before + 1, 3))
        return self.win.manager.batches[-1]

    def menu(self, button):
        w = self.win
        w.erase_menu.popup()
        self.wait(lambda: False, 0.2)
        button.emit("clicked")
        self.wait(lambda: False, 0.2)

    # -- the flow, in order ------------------------------------------------
    def test_1_list_grouping_titlebar_and_checkboxes(self):
        w = self.win
        self.wait_list()
        self.assertEqual(w.header.get_decoration_layout(), ":close")
        self.assertTrue(w.get_resizable())
        self.assertIsInstance(w.header.get_title_widget(), self.Gtk.StackSwitcher)
        self.assertEqual(w.stack.get_page(w.jobs_page).get_title(), "Jobs")
        self.assertEqual((w.erased, w.erased_chips, w.busy), ({}, {}, {}), "nothing erased / running yet")
        self.assertEqual(w.group_headers, [("nvme", "NVMe"), ("sata", "SATA"), ("usb", "USB")])
        rows = self.list_rows()
        self.assertEqual([r.drive.path for r in rows],
                         ["/dev/nvme0n1", "/dev/sda", "/dev/sdb", "/dev/sde", "/dev/sdd", "/dev/sdc"])
        self.assertTrue(self.wait(lambda: rows[0].get_header() is not None, 2))
        heads = [(r.drive.path, r.get_header().gid) for r in rows if r.get_header() is not None]
        self.assertEqual(heads, [("/dev/nvme0n1", "nvme"), ("/dev/sda", "sata"), ("/dev/sdd", "usb")])
        sdc = w.row_checks["/dev/sdc"]
        self.assertFalse(sdc.get_sensitive())
        self.assertIn("Protected", sdc.get_tooltip_text())
        sdc.set_active(True)
        self.assertNotIn("/dev/sdc", w.checked)
        self.assertFalse(w.row_checks["/dev/sdb"].get_sensitive())
        self.assertIn("Frozen", w.row_checks["/dev/sdb"].get_tooltip_text())
        self.assertFalse(w.row_checks["/dev/sdd"].get_sensitive())       # no method chosen yet
        self.assertFalse(w.batch_btn.get_sensitive())
        self.assertFalse(w.menu_erase_sel.get_sensitive())
        self.assertIn("(3)", w.menu_erase_all.get_label())

    def test_2_select_and_survive_refresh(self):
        w = self.win
        self.wait_list()
        w.select_ready_btn.emit("clicked")
        self.assertEqual(w.checked, {"/dev/nvme0n1", "/dev/sda", "/dev/sde"})
        self.menu(w.menu_select_none)
        self.assertEqual(w.checked, set())
        w.group_buttons["sata"].emit("clicked")                          # per-group "Select ready"
        self.assertEqual(w.checked, {"/dev/sda", "/dev/sde"})
        self.menu(w.menu_select_ready)
        self.choose_software_for_sdd()
        self.assertTrue(w.row_checks["/dev/sdd"].get_sensitive(), "picking a method makes it checkable")
        w.row_checks["/dev/sdd"].set_active(True)
        self.assertEqual(w.checked, {"/dev/nvme0n1", "/dev/sda", "/dev/sde", "/dev/sdd"})
        self.assertIn("4 selected", w.batch_btn.get_label())
        self.assertIn("4 selected", w.menu_erase_sel.get_label())
        w.refresh(force=True)
        self.assertTrue(self.wait(lambda: not w._scanning, 10))
        self.wait(lambda: False, 0.3)
        self.assertEqual(w.checked, {"/dev/nvme0n1", "/dev/sda", "/dev/sde", "/dev/sdd"})
        self.assertEqual(w.method_choice.get("/dev/sdd"), "software-zero")
        w.listbox.select_row(w.rows["/dev/sda"])                         # single-drive button
        self.wait(lambda: False, 0.2)
        w.erase_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.ConfirmDialog), 3))
        dlg = self.dialogs(self.gui.ConfirmDialog)[0]
        self.assertEqual(dlg.get_titlebar().get_decoration_layout(), ":close")
        self.assertIsNone(dlg.entry)
        dlg.close()
        self.assertTrue(self.wait(lambda: not self.dialogs(self.gui.ConfirmDialog), 3))

    def test_3_two_batches_at_the_same_time_list_stays_usable(self):
        w = self.win
        self.wait_list()
        w.select_none_btn.emit("clicked")
        w.row_checks["/dev/nvme0n1"].set_active(True)
        w.row_checks["/dev/sda"].set_active(True)
        b1 = self.confirm(self.open_batch_dialog(lambda: w.batch_btn.emit("clicked")), 2)
        self.assertEqual(w.stack.get_visible_child_name(), "jobs")
        self.assertEqual(set(w.cards), {(b1.number, "/dev/nvme0n1"), (b1.number, "/dev/sda")})
        for (_n, path), card in w.cards.items():
            self.assertEqual(card.method_lbl.get_text(), self.gui.method_text(card.method, path)[0])
        self.assertIn("Sanitize", w.cards[(b1.number, "/dev/nvme0n1")].method_lbl.get_text())
        self.assertTrue(self.wait(lambda: "running" in w.stack.get_page(w.jobs_page).get_title(), 2))

        # --- while batch 1 runs, the drive list stays usable and refreshable
        w.stack.set_visible_child_name("list")
        self.assertTrue(w.refresh_btn.get_sensitive())
        self.wait(lambda: not w._scanning, 5)
        mark = len(self.runner.calls)
        w.refresh(force=True)
        self.assertTrue(self.wait(lambda: not w._scanning, 15), "refresh must work while jobs run")
        probes = [" ".join(a) for a, _ in self.runner.calls[mark:] if a[0] in ("hdparm", "nvme", "sg_opcodes")]
        self.assertTrue(any("/dev/sde" in p for p in probes), "other drives are still probed")
        self.assertFalse([p for p in probes if "/dev/sda" in p or "nvme0" in p],
                         "a drive that is being erased must never be probed")
        for p in ("/dev/nvme0n1", "/dev/sda"):
            self.assertIn(w.busy.get(p), ("erasing", "queued"))
            self.assertTrue(w.busy_chips[p].get_visible())
            self.assertIn(w.busy_chips[p].get_text(), ("ERASING", "QUEUED"))
            self.assertFalse(w.row_checks[p].get_sensitive(), "a running drive cannot be ticked")
            w.row_checks[p].set_active(True)
            self.assertNotIn(p, w.checked)
        self.assertEqual(w.rows["/dev/sda"].drive.title, "CT1000MX500SSD1", "last known entry is kept")
        w.listbox.select_row(w.rows["/dev/sda"])
        self.wait(lambda: False, 0.2)
        self.assertIn("being erased right now", self.texts_of(w.detail))
        w.listbox.select_row(w.rows["/dev/sdb"])                         # frozen: Unfreeze must be off
        self.wait(lambda: False, 0.2)
        self.assertIsNotNone(w.unfreeze_btn)
        self.assertFalse(w.unfreeze_btn.get_sensitive())

        # --- "Erase all ready" lists the running drives as unavailable
        self.menu(w.menu_erase_all)
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.BatchConfirmDialog), 3))
        dlg = self.dialogs(self.gui.BatchConfirmDialog)[0]
        txt = self.texts_of(dlg)
        self.assertIn("Not available: already being erased by another job", txt)
        self.assertIn("/dev/nvme0n1 (Samsung SSD 990 PRO 2TB)", txt)
        self.assertIsNone(dlg.entry, "only one drive (sde) is left, no count to type")
        dlg.close()
        self.wait(lambda: not self.dialogs(self.gui.BatchConfirmDialog), 3)

        # --- a second batch with other drives, started from the Erase menu
        self.choose_software_for_sdd()
        w.row_checks["/dev/sde"].set_active(True)
        w.row_checks["/dev/sdd"].set_active(True)
        self.assertEqual(w.checked, {"/dev/sde", "/dev/sdd"})
        b2 = self.confirm(self.open_batch_dialog(lambda: self.menu(w.menu_erase_sel)), 2)
        self.assertTrue(b1.running and b2.running, "both batches run at the same time")
        self.assertEqual(w.manager.active_jobs(), 4)
        self.assertEqual(set(w.sections), {b1.number, b2.number})
        # starting a drive that is already being erased is refused (race-safe check in _start)
        from drivesanitizer.batch import BatchItem, plan
        d = w.rows["/dev/sde"].drive
        w._start(plan([BatchItem(d, d.recommended)]), w.options(), None)
        self.assertEqual(len(w.manager.batches), 2)
        self.assertIn("Not started", w.p_msg.get_text())
        w.close()                                                        # blocked while jobs run
        self.wait(lambda: False, 0.2)
        self.assertTrue(w.get_visible())
        self.assertIn("erase is running", w.p_msg.get_text())

        self.assertTrue(self.wait(lambda: not w.manager.any_active(), 90))
        for br in (b1, b2):
            sec = w.sections[br.number]
            self.assertIsNotNone(sec.headline)
            self.assertIn("DEMO: nothing was erased (2 drives simulated)", sec.headline.get_text())
            self.assertTrue(br.summary_file and os.path.exists(br.summary_file))
        for card in w.cards.values():
            self.assertTrue(card.finished and card.result is not None)
        self.assertEqual(w.stack.get_page(w.jobs_page).get_title(), "Jobs")
        self.assertTrue(self.wait(lambda: set(w.erased) == {"/dev/nvme0n1", "/dev/sda", "/dev/sde", "/dev/sdd"}
                                  and not w.busy, 15), sorted(w.erased))
        self.assertEqual(self.runner.destructive_calls(), [], "demo mode must never run a destructive command")
        self.assertTrue(w.unfreeze_btn is None or w.unfreeze_btn.get_sensitive())

    def test_3b_certificates_from_finished_jobs(self):
        from drivesanitizer import certificate, certsave
        if certificate.available():
            self.skipTest(certificate.available())
        w = self.win
        # drives erased in this session are refused as a certificate target, even once re-formatted
        blocked = w._blocked_disks()
        self.assertIn("erased in this session", blocked.get("sda", ""))
        self.assertIn("protected", blocked.get("sdc", ""))
        w.stack.set_visible_child_name("jobs")
        b1 = w.manager.batches[0]
        card = w.cards[(b1.number, "/dev/sda")]
        self.assertIsNotNone(card.save_btn, "finished, certifiable card offers 'Save certificate'")
        sec = w.sections[b1.number]
        self.assertIsNotNone(sec.save_all_btn)
        target = tempfile.mkdtemp(prefix="ds-gui-certs-")
        self.addCleanup(shutil.rmtree, target, True)
        w._choose_folder = lambda cb: cb(target, {"before": set()})       # instead of the file chooser
        self.addCleanup(delattr, w, "_choose_folder")

        # 1) the REAL location check refuses a temp folder (it is not a drive under /run/media etc.)
        card.save_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.OperatorDialog), 3))
        dlg = self.dialogs(self.gui.OperatorDialog)[0]
        self.assertEqual(set(dlg.entries), {"name", "organisation", "customer_reference", "location", "witness", "note"})
        self.assertEqual(set(dlg.asset_entries), {"/dev/sda"})
        self.assertEqual(dlg.get_titlebar().get_decoration_layout(), ":close")
        dlg.entries["name"].set_text("Ann Operator")
        dlg.entries["organisation"].set_text("ACME Recycling")
        dlg.asset_entries["/dev/sda"].set_text("INV-0042")
        w.last_cert_result = None
        dlg.ok_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: w.last_cert_result is not None, 10))
        saved, err = w.last_cert_result
        self.assertIsNone(saved)
        self.assertTrue(err)
        self.assertEqual(os.listdir(target), [], "a refused location gets no files")
        for dl in self.dialogs(self.gui.InfoDialog):
            dl.close()

        # 2) with a fake mount table that makes the temp folder a writable USB-stick partition
        parent = os.path.dirname(target) + "/"
        fake = f"22 1 0:21 / / rw - overlay airootfs rw\n99 22 8:17 / {target} rw,relatime - vfat /dev/sdx1 rw\n"
        w.cert_location_check = lambda f: certsave.check_location(f, fake, allowed_prefixes=(parent,))
        self.addCleanup(setattr, w, "cert_location_check", None)
        card.save_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.OperatorDialog), 3))
        dlg = self.dialogs(self.gui.OperatorDialog)[0]
        self.assertEqual(dlg.entries["name"].get_text(), "Ann Operator", "remembered for the session (RAM)")
        self.assertEqual(dlg.asset_entries["/dev/sda"].get_text(), "INV-0042")
        w.last_cert_result = None
        dlg.ok_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: w.last_cert_result is not None, 20))
        saved, err = w.last_cert_result
        self.assertEqual(err, "")
        names = sorted(os.path.basename(p) for p, _h in saved)
        self.assertEqual(len(names), 2)
        self.assertTrue(names[0].endswith(".json") and names[1].endswith(".pdf"))
        jpath = next(p for p, _h in saved if p.endswith(".json"))
        with open(jpath, "rb") as f:
            raw = f.read()
        rec = json.loads(raw)
        self.assertEqual(rec["operator"]["asset_tag"], "INV-0042")
        self.assertEqual(rec["drive"]["device_path"], "/dev/sda")
        self.assertTrue(rec["certificate"]["demo"] and not rec["certificate"]["valid"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), dict(saved)[jpath])
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.InfoDialog), 3))
        self.assertIn("verified", self.texts_of(self.dialogs(self.gui.InfoDialog)[0]))
        for dl in self.dialogs(self.gui.InfoDialog):
            dl.close()

        # 3) "Save all certificates" for the batch: one PDF + JSON per drive and a combined PDF
        sec.save_all_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.OperatorDialog), 3))
        dlg = self.dialogs(self.gui.OperatorDialog)[0]
        self.assertEqual(set(dlg.asset_entries), {"/dev/nvme0n1", "/dev/sda"})
        w.last_cert_result = None
        dlg.ok_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: w.last_cert_result is not None, 30))
        saved, err = w.last_cert_result
        self.assertEqual(err, "")
        names = [os.path.basename(p) for p, _h in saved]
        self.assertEqual(len(names), 5, names)
        self.assertTrue(any(n.startswith("certificates_batch") for n in names))
        self.assertTrue(any(n.endswith("-2.pdf") for n in names), "sda saved again: no overwrite, -2 suffix")
        for dl in self.dialogs(self.gui.InfoDialog):
            dl.close()

    def test_3c_fallback_this_pc_picker_mount_save_and_safely_remove(self):
        """Without a file chooser portal (here: Broadway) the built-in 'This PC' picker is used."""
        from drivesanitizer import certificate
        if certificate.available():
            self.skipTest(certificate.available())
        w = self.win
        b1 = w.manager.batches[0]
        card = w.cards[(b1.number, "/dev/nvme0n1")]
        card.save_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.OperatorDialog), 3))
        self.dialogs(self.gui.OperatorDialog)[0].ok_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.VolumePicker), 3), "the fallback picker opens")
        pk = self.dialogs(self.gui.VolumePicker)[0]
        self.assertEqual(pk.get_titlebar().get_decoration_layout(), ":close")
        self.assertTrue(self.wait(lambda: "/dev/sdf1" in pk.rows, 5))
        stick, luks, live = pk.rows["/dev/sdf1"], pk.rows["/dev/sdg1"], pk.rows["/dev/sdc1"]
        self.assertTrue(stick.get_sensitive())
        self.assertIn("NOT MOUNTED", self.texts_of(stick))
        self.assertIn("DEMO-STICK", self.texts_of(stick))
        self.assertFalse(luks.get_sensitive())
        self.assertIn("Encrypted", self.texts_of(luks))
        self.assertFalse(live.get_sensitive(), "the protected boot stick cannot be chosen")
        self.assertIn("protected", self.texts_of(live))
        mark = len(self.runner.calls)
        w.last_cert_result = None
        pk.listbox.emit("row-activated", stick)                        # click: mounts (fake udisksctl) + saves
        self.assertTrue(self.wait(lambda: w.last_cert_result is not None, 20))
        calls = [" ".join(a) for a, _d in self.runner.calls[mark:]]
        self.assertTrue(any(c.startswith("udisksctl mount -b /dev/sdf1") for c in calls), calls)
        saved, err = w.last_cert_result
        self.assertEqual(err, "")
        self.assertTrue(all("/demo-media/DEMO-STICK/" in p for p, _h in saved), saved)
        dlg = w.last_info_dialog
        self.assertTrue(self.wait(lambda: dlg.get_visible(), 3))
        self.assertIsNotNone(dlg.remove_btn)
        self.assertTrue(dlg.mounted_here, "mounted for this save: no extra question")
        dlg.remove_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: getattr(dlg, "remove_result", None) is not None, 10))
        self.assertTrue(dlg.remove_result.ok)
        self.assertIn("You can remove DEMO-STICK now", dlg.remove_msg.get_text())
        calls = [" ".join(a) for a, _d in self.runner.calls[mark:]]
        self.assertTrue(any(c.startswith("udisksctl unmount -b /dev/sdf1") for c in calls))
        self.assertTrue(any(c.startswith("udisksctl power-off -b /dev/sdf") for c in calls), "USB stick switched off")
        dlg.close()
        self.assertFalse(w._choosing, "after the picker closed, the next save may open a chooser again")

    def test_3d_earlier_erases_from_saved_reports(self):
        from drivesanitizer import certificate, erased_registry
        from drivesanitizer.model import Drive
        w = self.win
        self.assertTrue(self.wait(lambda: not w.earlier_loading, 10))
        files = {os.path.realpath(sr.file) for sr in w.earlier}
        ef = {k: os.path.realpath(v) for k, v in self.earlier_files.items()}
        self.assertIn(ef["good"], files)
        self.assertIn(ef["demo"], files, "demo reports are listed in demo mode")
        for bad in ("dryrun", "oldschema", "malformed", "batch"):
            self.assertNotIn(ef[bad], files, bad)
        self.assertIn("Earlier erases (from saved reports)", w.earlier_exp.get_label())
        self.assertIn(self.earlier_files["good"], w.earlier_rows)
        self.assertIn("Earlier Disk 500", self.texts_of(w.earlier_rows[self.earlier_files["good"]]))
        # live results of this session are not listed again
        live_files = {os.path.realpath(p) for p in w.session_report_files}
        w.earlier_reload_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: not w.earlier_loading, 10))
        self.assertFalse(live_files & {os.path.realpath(sr.file[:-5] + ".txt") for sr in w.earlier})
        # the erased info of the real (non dry-run) report was restored, marked as from an earlier run
        e = erased_registry.was_erased(Drive(kname="sdx", path="/dev/sdx", model="Earlier Disk 500",
                                             serial="EARLY123", size=500 * 10 ** 9))
        self.assertIsNotNone(e)
        self.assertTrue(e.earlier_run)
        self.assertIsNone(erased_registry.was_erased(Drive(kname="sdx", path="/dev/sdx", model="Earlier Disk 500",
                                                            serial="DEMO777", size=500 * 10 ** 9)))
        if certificate.available():
            return
        target = tempfile.mkdtemp(prefix="ds-gui-earlier-")
        self.addCleanup(shutil.rmtree, target, True)
        w._choose_folder = lambda cb: cb(target, {"before": set()})
        self.addCleanup(delattr, w, "_choose_folder")
        w.cert_location_check = lambda f: None
        self.addCleanup(setattr, w, "cert_location_check", None)
        w.earlier_checks[self.earlier_files["good"]].set_active(True)
        w.earlier_checks[self.earlier_files["demo"]].set_active(True)
        w.earlier_save_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.OperatorDialog), 3),
                        f"choosing={w._choosing} msg={w.p_msg.get_text()!r}")
        self.dialogs(self.gui.OperatorDialog)[0].ok_btn.emit("clicked")
        w.last_cert_result = None
        self.assertTrue(self.wait(lambda: w.last_cert_result is not None, 20))
        saved, err = w.last_cert_result
        self.assertEqual(err, "")
        names = sorted(os.path.basename(p) for p, _h in saved)
        self.assertEqual(len(names), 5, names)                 # 2 x (pdf + json) + combined pdf
        self.assertTrue(any(n.startswith("certificates_earlier_") for n in names))
        for dl in self.dialogs(self.gui.InfoDialog):
            dl.close()

    def test_4_erased_info_cancel_all_and_clear(self):
        w = self.win
        self.wait_list()
        self.assertEqual(set(w.erased_chips), {"/dev/nvme0n1", "/dev/sda", "/dev/sde", "/dev/sdd"})
        for c in w.erased_chips.values():
            self.assertRegex(c.get_text(), r"^ERASED \d\d:\d\d \u00b7 DEMO$")
        self.assertFalse(w.rows["/dev/sda"].drive.parts, "the demo drive now looks empty")
        w.listbox.select_row(w.rows["/dev/sda"])
        self.wait(lambda: False, 0.2)
        self.assertIn("Erased earlier in this session (DEMO)", self.texts_of(w.detail))
        self.assertTrue(w.row_checks["/dev/sda"].get_sensitive(), "an erased drive can be erased again")
        w.select_none_btn.emit("clicked")
        w.row_checks["/dev/sda"].set_active(True)
        w.row_checks["/dev/sdd"].set_active(True)
        w.ser_rb.set_active(True)
        dlg = self.open_batch_dialog(lambda: w.batch_btn.emit("clicked"))
        txt = self.texts_of(dlg)
        self.assertIn("/dev/sda: This drive was already erased at", txt)
        b3 = self.confirm(dlg, 2)
        self.assertEqual(b3.max_parallel, 1)
        w.sections[b3.number].cancel_all_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: not b3.running, 30))
        self.wait(lambda: False, 0.3)
        self.assertEqual({r.status for r in b3.results.values()}, {"cancelled"})
        self.assertIn("2 cancelled", w.sections[b3.number].headline.get_text())
        w.clear_btn.emit("clicked")
        self.assertEqual(w.sections, {})
        self.assertEqual(w.cards, {})
        self.assertEqual(w.manager.batches, [])

    def test_5_overlap_confirm_shows_red_box(self):
        from drivesanitizer.batch import BatchItem, plan
        from drivesanitizer.eraser import Options
        from drivesanitizer.model import Drive, Method
        ns = [Drive(kname=f"nvme0n{i}", path=f"/dev/nvme0n{i}", model="X", serial="S", size=10 ** 9,
                    transport="nvme") for i in (1, 2, 3)]
        san = Method("nvme-sanitize-crypto", "Sanitize: Cryptographic Erase", "nvme-sanitize", "", {}, 10,
                     [d.path for d in ns])
        p = plan([BatchItem(ns[0], san), BatchItem(ns[1], san)])
        dlg = self.gui.BatchConfirmDialog(self.win, p, Options(), True, lambda: None, True, False)
        dlg.present()
        self.wait(lambda: False, 0.3)
        joined = self.texts_of(dlg)
        self.assertIn("Devices erased additionally", joined)
        self.assertIn("/dev/nvme0n3 is NOT selected but WILL BE ERASED", joined)
        self.assertIn("covered by /dev/nvme0n1", joined)
        self.assertEqual(dlg._need, "2")
        dlg.close()
        self.wait(lambda: False, 0.2)


if __name__ == "__main__":
    unittest.main()
