"""Headless GUI smoke test of the batch erase in --demo mode (GTK Broadway).

    cd drivesanitizer && PYTHONPATH=. python3 tests/test_gui_batch.py -v

Skips itself when gtk4-broadwayd or PyGObject is missing, so ``unittest discover`` stays green
on machines without them. Demo mode only: no real drive is ever looked at.
"""
import importlib.util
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
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, GLib, Gtk
        from drivesanitizer import demo, erased_registry, gui
        erased_registry.clear()                           # RAM-only session memory starts empty
        cls.Gtk, cls.GLib, cls.gui = Gtk, GLib, gui
        cls.env, cls.runner, cls.tmp = demo.build()
        cls.app = gui.App(cls.env, cls.runner, demo=True, dry_run=False, report_dir=cls.reports,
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

    def list_paths(self):
        out, i = [], 0
        while True:
            r = self.win.listbox.get_row_at_index(i)
            if r is None:
                return out
            out.append(r)
            i += 1

    def wait_list(self):
        self.assertTrue(self.wait(lambda: self.win.stack.get_visible_child_name() == "list"
                                  and len(self.win.row_checks) == 5 and not self.win._scanning, 15))

    def choose_software_for_sdd(self):
        w = self.win
        w.listbox.select_row(w.rows["/dev/sdd"])
        self.wait(lambda: False, 0.2)
        self.assertEqual(w.selected.path, "/dev/sdd")
        w.show_all_cb.set_active(True)
        idx = next(i for i, m in enumerate(w._method_list) if m.kind == "software")
        w.method_dd.set_selected(idx + 1)
        self.wait(lambda: False, 0.1)

    def confirm_batch(self, n, erased_before=()):
        w = self.win
        w.batch_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.BatchConfirmDialog), 3))
        dlg = self.dialogs(self.gui.BatchConfirmDialog)[0]
        txt = self.texts_of(dlg)
        for p in erased_before:
            self.assertIn(f"{p}: This drive was already erased at", txt)
        if not erased_before:
            self.assertNotIn("already erased", txt)
        self.assertEqual(dlg.get_titlebar().get_decoration_layout(), ":close")
        self.assertFalse(dlg.go.get_sensitive())
        self.wait(lambda: False, 3.3)                                    # the 3-second delay
        self.assertFalse(dlg.go.get_sensitive(), "count not typed yet")
        dlg.entry.set_text(str(n + 1))
        self.wait(lambda: False, 0.1)
        self.assertFalse(dlg.go.get_sensitive(), "wrong count must not enable Erase")
        dlg.entry.set_text(str(n))
        self.wait(lambda: False, 0.1)
        self.assertTrue(dlg.go.get_sensitive())
        dlg.go.emit("clicked")
        self.assertTrue(self.wait(lambda: w.stack.get_visible_child_name() == "progress", 3))

    # -- the flow, in order ------------------------------------------------
    def test_1_list_grouping_titlebar_and_checkboxes(self):
        w = self.win
        self.wait_list()
        self.assertEqual(w.header.get_decoration_layout(), ":close")
        self.assertTrue(w.get_resizable())
        self.assertEqual((w.erased, w.erased_chips), ({}, {}), "nothing erased yet in this session")
        self.assertEqual(w.group_headers, [("nvme", "NVMe"), ("sata", "SATA"), ("usb", "USB")])
        rows = self.list_paths()
        self.assertEqual([r.drive.path for r in rows],
                         ["/dev/nvme0n1", "/dev/sda", "/dev/sdb", "/dev/sdd", "/dev/sdc"])
        self.assertTrue(self.wait(lambda: rows[0].get_header() is not None, 2))
        heads = [(r.drive.path, r.get_header().gid) for r in rows if r.get_header() is not None]
        self.assertEqual(heads, [("/dev/nvme0n1", "nvme"), ("/dev/sda", "sata"), ("/dev/sdd", "usb")])
        # protected live stick and frozen disk cannot be ticked
        sdc = w.row_checks["/dev/sdc"]
        self.assertFalse(sdc.get_sensitive())
        self.assertIn("Protected", sdc.get_tooltip_text())
        sdc.set_active(True)
        self.assertNotIn("/dev/sdc", w.checked)
        self.assertFalse(w.row_checks["/dev/sdb"].get_sensitive())
        self.assertIn("Frozen", w.row_checks["/dev/sdb"].get_tooltip_text())
        self.assertFalse(w.row_checks["/dev/sdd"].get_sensitive())       # no method chosen yet
        self.assertFalse(w.batch_btn.get_sensitive())

    def test_2_select_and_survive_refresh(self):
        w = self.win
        self.wait_list()
        w.select_ready_btn.emit("clicked")
        self.assertEqual(w.checked, {"/dev/nvme0n1", "/dev/sda"})
        w.select_none_btn.emit("clicked")
        self.assertEqual(w.checked, set())
        w.group_buttons["sata"].emit("clicked")                          # per-group "Select ready"
        self.assertEqual(w.checked, {"/dev/sda"})
        w.select_ready_btn.emit("clicked")
        self.choose_software_for_sdd()
        self.assertTrue(w.row_checks["/dev/sdd"].get_sensitive(), "picking a method makes it checkable")
        w.row_checks["/dev/sdd"].set_active(True)
        self.assertEqual(w.checked, {"/dev/nvme0n1", "/dev/sda", "/dev/sdd"})
        self.assertIn("3 selected", w.batch_btn.get_label())
        w.refresh(force=True)
        self.assertTrue(self.wait(lambda: not w._scanning, 10))
        self.wait(lambda: False, 0.3)
        self.assertEqual(w.checked, {"/dev/nvme0n1", "/dev/sda", "/dev/sdd"})
        self.assertTrue(w.row_checks["/dev/sdd"].get_active())
        self.assertEqual(w.method_choice.get("/dev/sdd"), "software-zero")
        # the single-drive button still opens the single confirmation
        w.listbox.select_row(w.rows["/dev/sda"])
        self.wait(lambda: False, 0.2)
        w.erase_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.ConfirmDialog), 3))
        dlg = self.dialogs(self.gui.ConfirmDialog)[0]
        self.assertEqual(dlg.get_titlebar().get_decoration_layout(), ":close")
        self.assertIsNone(dlg.entry)
        dlg.close()
        self.assertTrue(self.wait(lambda: not self.dialogs(self.gui.ConfirmDialog), 3))

    def test_3_parallel_batch_runs_to_result(self):
        w = self.win
        self.confirm_batch(3)
        self.assertEqual(set(w.cards), {"/dev/nvme0n1", "/dev/sda", "/dev/sdd"})
        for path, card in w.cards.items():
            self.assertEqual(card.method_lbl.get_text(),
                             self.gui.method_text(card.method, path)[0])
            self.assertTrue(card.method_lbl.get_text())
        self.assertIn("Software overwrite", w.cards["/dev/sdd"].method_lbl.get_text())
        self.assertIn("Sanitize", w.cards["/dev/nvme0n1"].method_lbl.get_text())
        self.assertFalse(w.refresh_btn.get_sensitive())
        self.assertIn("0 of 3", w.p_count.get_text())
        w.close()                                                        # blocked while jobs run
        self.wait(lambda: False, 0.2)
        self.assertTrue(w.get_visible())
        self.assertIn("erase is running", w.p_msg.get_text())
        self.assertTrue(self.wait(lambda: w.stack.get_visible_child_name() == "result", 60))
        self.assertEqual(set(w.result_rows), {"/dev/nvme0n1", "/dev/sda", "/dev/sdd"})
        self.assertIn("3", w.r_head.get_text())
        self.assertIn("nothing was erased", w.r_head.get_text())
        self.assertEqual(w.again_btn.get_label(), "Erase more drives")
        self.assertTrue(w.batch.summary_file and os.path.exists(w.batch.summary_file))
        self.assertTrue(os.path.basename(w.batch.summary_file).startswith("batch_"))
        self.assertTrue(w.refresh_btn.get_sensitive())
        self.assertEqual(self.runner.destructive_calls(), [], "demo mode must never run a destructive command")
        # the list is refreshed right away and knows which drives were erased
        self.assertTrue(self.wait(lambda: set(w.erased) == {"/dev/nvme0n1", "/dev/sda", "/dev/sdd"}, 10),
                        sorted(w.erased))

    def test_4_one_at_a_time_and_cancel_all(self):
        w = self.win
        w.again_btn.emit("clicked")
        self.wait_list()
        self.assertEqual(w.checked, set(), "erased drives are not ticked again automatically")
        # session memory: ERASED chip + detail box on the erased drives only, marked as demo
        self.assertEqual(set(w.erased_chips), {"/dev/nvme0n1", "/dev/sda", "/dev/sdd"})
        for p, c in w.erased_chips.items():
            self.assertRegex(c.get_text(), r"^ERASED \d\d:\d\d \u00b7 DEMO$")
            self.assertIn("DEMO", c.get_tooltip_text())
        self.assertFalse(w.rows["/dev/sda"].drive.parts, "the demo drive now looks empty")
        row_txt = self.texts_of(w.rows["/dev/sda"])
        self.assertTrue(row_txt.startswith("CT1000MX500SSD1\n1.0 TB \u00b7 SATA SSD \u00b7 /dev/sda"), row_txt)
        w.listbox.select_row(w.rows["/dev/sdb"])
        self.wait(lambda: False, 0.2)
        self.assertNotIn("Erased earlier", self.texts_of(w.detail))
        w.listbox.select_row(w.rows["/dev/sda"])
        self.wait(lambda: False, 0.2)
        det = self.texts_of(w.detail)
        self.assertIn("Erased earlier in this session (DEMO)", det)
        self.assertIn("Sanitize: Crypto Scramble", det)
        self.assertIn("Report: ", det)
        self.assertTrue(w.row_checks["/dev/sda"].get_sensitive(), "an erased drive can be erased again")
        w.erase_btn.emit("clicked")                                      # single confirm warns too
        self.assertTrue(self.wait(lambda: self.dialogs(self.gui.ConfirmDialog), 3))
        dlg = self.dialogs(self.gui.ConfirmDialog)[0]
        self.assertIn("This drive was already erased at", self.texts_of(dlg))
        dlg.close()
        self.assertTrue(self.wait(lambda: not self.dialogs(self.gui.ConfirmDialog), 3))
        w.row_checks["/dev/sda"].set_active(True)
        w.row_checks["/dev/sdd"].set_active(True)                        # software method still remembered
        w.ser_rb.set_active(True)
        self.confirm_batch(2, erased_before=("/dev/sda", "/dev/sdd"))
        self.assertIn("one at a time", w.p_title.get_text())
        w.cancel_all_btn.emit("clicked")
        self.assertTrue(self.wait(lambda: w.stack.get_visible_child_name() == "result", 30))
        self.assertEqual(set(w.result_rows), {"/dev/sda", "/dev/sdd"})
        self.assertIn("2 cancelled", w.r_head.get_text())
        self.assertIn("before it started", w.batch.results["/dev/sdd"].error)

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
        texts = []

        def walk(w):
            if isinstance(w, self.Gtk.Label):
                texts.append(w.get_text())
            c = w.get_first_child()
            while c is not None:
                walk(c)
                c = c.get_next_sibling()
        walk(dlg)
        joined = "\n".join(texts)
        self.assertIn("Devices erased additionally", joined)
        self.assertIn("/dev/nvme0n3 is NOT selected but WILL BE ERASED", joined)
        self.assertIn("covered by /dev/nvme0n1", joined)
        self.assertEqual(dlg._need, "2")
        dlg.close()
        self.wait(lambda: False, 0.2)


if __name__ == "__main__":
    unittest.main()
