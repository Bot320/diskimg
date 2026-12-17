"""GTK4 user interface. All real work happens in the backend modules."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
import traceback
from typing import Callable, List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from . import __version__, drives as drives_mod, verify  # noqa: E402
from .demo import DemoJob  # noqa: E402
from .eraser import EraseError, Job, Options, unfreeze  # noqa: E402
from .model import Drive, Method, human_size, human_time  # noqa: E402
from .protect import Env  # noqa: E402
from .util import Runner  # noqa: E402

log = logging.getLogger("drivesanitizer")

CSS = b"""
.chip { padding: 2px 10px; border-radius: 10px; font-size: 80%; font-weight: bold; }
.chip-ok   { background: #d9f2e1; color: #14532d; }
.chip-bad  { background: #fbd5d5; color: #7f1d1d; }
.chip-warn { background: #fdebc8; color: #7a4a00; }
.chip-mute { background: #e5e7eb; color: #374151; }
.title-big { font-size: 150%; font-weight: bold; }
.row-title { font-weight: bold; }
.sub { opacity: 0.7; }
.box-bad  { background: #fde8e8; border: 1px solid #f0a8a8; border-radius: 8px; padding: 12px; }
.box-warn { background: #fff4dc; border: 1px solid #ecc96a; border-radius: 8px; padding: 12px; }
.box-ok   { background: #e3f5ea; border: 1px solid #8fd0a6; border-radius: 8px; padding: 12px; }
.box-bad label  { color: #7f1d1d; }
.box-warn label { color: #5c3b00; }
.box-ok label   { color: #14532d; }
.headline-ok   { color: #15803d; font-size: 170%; font-weight: bold; }
.headline-warn { color: #b45309; font-size: 170%; font-weight: bold; }
.headline-bad  { color: #b91c1c; font-size: 170%; font-weight: bold; }
.stage-current { font-weight: bold; }
.stage-todo { opacity: 0.5; }
.demo-banner { background: #1d4ed8; color: white; padding: 4px 10px; font-weight: bold; }
.dry-banner  { background: #b45309; color: white; padding: 4px 10px; font-weight: bold; }
"""

STATE_CHIP = {
    "ready": ("READY", "chip-ok"), "protected": ("PROTECTED", "chip-bad"),
    "frozen": ("FROZEN", "chip-warn"), "locked": ("LOCKED", "chip-warn"),
    "unsupported": ("NO SECURE ERASE", "chip-mute"), "readonly": ("READ-ONLY", "chip-mute"),
    "sanitizing": ("BUSY SANITIZING", "chip-warn"),
}
LEVEL_STYLE = {"proven-empty": "ok", "verified": "ok", "unverified": "warn", "inconclusive": "warn",
               "failed": "bad"}


# -- small widget helpers -------------------------------------------------------------
def label(text: str = "", css: Optional[str] = None, wrap: bool = True, selectable: bool = False) -> Gtk.Label:
    l = Gtk.Label(label=text, xalign=0, wrap=wrap, selectable=selectable)
    if wrap:
        l.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        l.set_max_width_chars(72)
    if css:
        for c in css.split():
            l.add_css_class(c)
    return l


def vbox(spacing: int = 8) -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


def hbox(spacing: int = 8) -> Gtk.Box:
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=spacing)


def pad(w: Gtk.Widget, n: int = 12) -> Gtk.Widget:
    for side in ("top", "bottom", "start", "end"):
        getattr(w, f"set_margin_{side}")(n)
    return w


def chip(text: str, css: str) -> Gtk.Label:
    c = Gtk.Label(label=text, valign=Gtk.Align.CENTER)
    c.add_css_class("chip")
    c.add_css_class(css)
    return c


def box_with(kind: str, title: str, lines: List[str]) -> Gtk.Box:
    b = vbox(4)
    b.add_css_class(f"box-{kind}")
    b.append(label(title, "row-title"))
    for ln in lines:
        b.append(label(("\u2022 " if len(lines) > 1 else "") + ln))
    return b


def clear(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


# -- confirmation dialog -------------------------------------------------------------------
class ConfirmDialog(Gtk.Window):
    def __init__(self, parent: Gtk.Window, drive: Drive, method: Method, options: Options,
                 on_confirm: Callable[[], None], demo: bool, dry_run: bool):
        super().__init__(title="Confirm erase", modal=True, transient_for=parent)
        self.on_confirm = on_confirm
        root = vbox(10)
        pad(root, 18)
        self.set_child(root)
        self.set_default_size(560, -1)
        root.set_size_request(540, -1)       # keeps wrapped labels from collapsing to a narrow column
        head = "Erase this drive?" if not (demo or dry_run) else "Erase this drive? (DEMO / DRY RUN: nothing will be changed)"
        root.append(label(head, "title-big"))

        grid = Gtk.Grid(column_spacing=14, row_spacing=4)
        rows = [("Drive", drive.title), ("Serial", drive.serial or "(none reported)"),
                ("Capacity", human_size(drive.size)), ("Device", drive.path), ("Method", method.label),
                ("Expected time", human_time(method.est_seconds) if method.est_seconds else "depends on the drive")]
        for i, (k, v) in enumerate(rows):
            grid.attach(label(k, "sub"), 0, i, 1, 1)
            grid.attach(label(v, "row-title", selectable=True), 1, i, 1, 1)
        root.append(grid)

        others = [p for p in method.affects if p != drive.path]
        if others:
            root.append(box_with("bad", "This command erases more than one device",
                                 [f"All of these will be erased: {drive.path}, " + ", ".join(others)]))
        if drive.warnings:
            root.append(box_with("warn", "Please double-check", drive.warnings))
        if drive.busy:
            root.append(box_with("warn", "Will be released automatically before erasing",
                                 [b.detail for b in drive.busy]))
        root.append(label("ALL DATA ON THIS DRIVE WILL BE DESTROYED. This cannot be undone.", "row-title"))
        buttons = hbox(8)
        buttons.set_halign(Gtk.Align.END)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        self.go = Gtk.Button(label="Erase drive (3)")
        self.go.add_css_class("destructive-action")
        self.go.set_sensitive(False)
        self.go.connect("clicked", lambda *_: self._go())
        buttons.append(cancel)
        buttons.append(self.go)
        root.append(buttons)
        cancel.grab_focus()                       # Enter/Space must not trigger the erase
        self._left = 3
        self._timer = GLib.timeout_add(1000, self._tick)
        self.connect("close-request", self._on_close)

    def _tick(self) -> bool:
        self._left -= 1
        if self._left > 0:
            self.go.set_label(f"Erase drive ({self._left})")
            return True
        self.go.set_label("Erase drive")
        self.go.set_sensitive(True)
        self._timer = 0
        return False

    def _on_close(self, *_a) -> bool:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        return False

    def _go(self) -> None:
        if self.go.get_sensitive():
            self.close()
            self.on_confirm()


# -- main window -------------------------------------------------------------------------------
class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, env: Env, runner: Runner, demo: bool, dry_run: bool,
                 report_dir: Optional[str]):
        super().__init__(application=app, title="DriveSanitizer")
        self.env, self.runner, self.demo, self.dry_run, self.report_dir = env, runner, demo, dry_run, report_dir
        self.set_default_size(1040, 680)
        self.drives: List[Drive] = []
        self.selected: Optional[Drive] = None
        self._sig = ""
        self._scanning = False
        self._job_running = False
        self._job: Optional[Job] = None
        self._pulse_id = 0
        self._method_list: List[Method] = []

        header = Gtk.HeaderBar()
        self.refresh_btn = Gtk.Button(label="Refresh")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh(force=True))
        header.pack_start(self.refresh_btn)
        self.set_titlebar(header)

        outer = vbox(0)
        self.set_child(outer)
        if demo:
            b = label("DEMO MODE: fake drives, nothing is ever touched", "demo-banner")
            outer.append(b)
        elif dry_run:
            b = label("DRY RUN: real drives are inspected but no erase command is executed", "dry-banner")
            outer.append(b)
        self.root_banner = vbox(0)
        outer.append(self.root_banner)
        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        outer.append(self.stack)
        self.stack.add_named(self._build_list_page(), "list")
        self.stack.add_named(self._build_progress_page(), "progress")
        self.stack.add_named(self._build_result_page(), "result")
        self.stack.set_visible_child_name("list")

        self.connect("close-request", self._on_close)
        if not demo and hasattr(os, "geteuid") and os.geteuid() != 0:
            self._show_root_banner()
        GLib.idle_add(lambda: (self.refresh(force=True), False)[1])
        GLib.timeout_add_seconds(5, self._poll)

    # -- root banner -------------------------------------------------------------------------
    def _show_root_banner(self) -> None:
        b = box_with("warn", "Not running as administrator",
                     ["Drives cannot be queried or erased without root rights."])
        if shutil.which("pkexec"):
            btn = Gtk.Button(label="Restart as administrator")
            btn.connect("clicked", lambda *_: self._restart_as_root())
            btn.set_halign(Gtk.Align.START)
            b.append(btn)
        pad(b, 8)
        self.root_banner.append(b)

    def _restart_as_root(self) -> None:
        # pkexec resets the environment and the working directory, so pass the display variables and
        # the package location explicitly instead of relying on `python -m` finding the package.
        pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        launcher = os.path.join(pkg_parent, "bin", "drivesanitizer")
        env = ["env", f"PYTHONPATH={pkg_parent}"] + [
            f"{k}={os.environ[k]}" for k in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "XAUTHORITY")
            if k in os.environ]
        cmd = [launcher] if os.path.exists(launcher) else [sys.executable, "-m", "drivesanitizer"]
        argv = ["pkexec"] + env + cmd + sys.argv[1:]
        try:
            os.execvp("pkexec", argv)
        except OSError as e:
            self.root_banner.append(label(f"Could not start pkexec: {e}"))

    # ---------------------------------------------------------------- list page
    def _build_list_page(self) -> Gtk.Widget:
        page = hbox(0)
        left = vbox(0)
        left.set_size_request(380, -1)
        self.status_lbl = label("Scanning drives...", "sub")
        pad(self.status_lbl, 10)
        left.append(self.status_lbl)
        sc = Gtk.ScrolledWindow(vexpand=True)
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.connect("row-selected", self._on_row_selected)
        sc.set_child(self.listbox)
        left.append(sc)
        page.append(left)
        page.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        self.detail_scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.detail_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.detail = vbox(12)
        pad(self.detail, 20)
        self.detail_scroll.set_child(self.detail)
        page.append(self.detail_scroll)
        return page

    def _poll(self) -> bool:
        if (self.stack.get_visible_child_name() == "list" and not self._job_running
                and not self._scanning and not self._has_modal()):
            self.refresh(force=False)
        return True

    def _has_modal(self) -> bool:
        return any(w is not self and isinstance(w, Gtk.Window) and w.get_modal()
                   for w in Gtk.Window.list_toplevels())

    def refresh(self, force: bool = False) -> None:
        if self._scanning or self._job_running:
            return
        self._scanning = True
        if force:
            self.status_lbl.set_text("Scanning drives...")

        def work() -> None:
            try:
                ds = drives_mod.discover(self.env, self.runner)
                err = ""
            except Exception as e:                     # noqa: BLE001
                ds, err = [], f"{e}"
                log.exception("discover failed")
            GLib.idle_add(self._set_drives, ds, err, force)

        threading.Thread(target=work, daemon=True).start()

    def _set_drives(self, ds: List[Drive], err: str, force: bool) -> bool:
        self._scanning = False
        if err:
            self.status_lbl.set_text(f"Could not list drives: {err}")
            return False
        sig = json.dumps([d.to_json() for d in ds], sort_keys=True, default=str)
        if sig == self._sig and not force:
            return False
        self._sig = sig
        keep = self.selected.path if self.selected else None
        self.drives = ds
        row = self.listbox.get_first_child()
        while row is not None:
            nxt = row.get_next_sibling()
            self.listbox.remove(row)
            row = nxt
        pick = None
        for d in ds:
            r = Gtk.ListBoxRow()
            r.drive = d
            box = hbox(10)
            pad(box, 10)
            txt = vbox(2)
            txt.set_hexpand(True)
            txt.append(label(d.title, "row-title", wrap=False))
            txt.append(label(f"{human_size(d.size)} \u00b7 {d.kind_label} \u00b7 {d.path}", "sub", wrap=False))
            box.append(txt)
            text, css = STATE_CHIP[d.state]
            box.append(chip(text, css))
            r.set_child(box)
            self.listbox.append(r)
            if d.path == keep or (pick is None and keep is None and d.state == "ready"):
                pick = r
        n_ready = sum(1 for d in ds if d.state == "ready")
        self.status_lbl.set_text(f"{len(ds)} drive(s) found, {n_ready} ready to erase" if ds
                                 else "No drives found.")
        if pick is None and ds:
            pick = self.listbox.get_row_at_index(0)
        if pick is not None:
            self.listbox.select_row(pick)
        else:
            self.selected = None
            self._show_detail(None)
        return False

    def _on_row_selected(self, _lb, row) -> None:
        self.selected = row.drive if row is not None else None
        self._show_detail(self.selected)

    # -- detail pane ------------------------------------------------------------------------------
    def _show_detail(self, d: Optional[Drive]) -> None:
        clear(self.detail)
        if d is None:
            self.detail.append(label("Select a drive on the left.", "sub"))
            return
        self.detail.append(label(d.title, "title-big"))
        self.detail.append(label(f"{human_size(d.size)} \u00b7 {d.kind_label} \u00b7 {d.path} \u00b7 "
                                 f"serial {d.serial or 'n/a'}", "sub", selectable=True))

        if d.protected:
            self.detail.append(box_with("bad", "This drive is protected and cannot be erased",
                                        d.protected + ["It is part of the system you are running right now."]))
            return
        if d.readonly:
            self.detail.append(box_with("warn", "This drive is read-only", ["The device is write-protected."]))
            return
        if d.sanitize_in_progress:
            self.detail.append(box_with("warn", "A sanitize operation is already running on this drive",
                                        ["Wait until it has finished, then press Refresh."]))
            return
        if d.warnings:
            self.detail.append(box_with("warn", "Warning", d.warnings))
        if d.busy:
            self.detail.append(box_with("warn", "This drive is in use",
                                        [b.detail + " (will be released automatically)" for b in d.busy]))
        for note in d.notes:
            self.detail.append(label(note, "sub"))

        if d.frozen and any("FROZEN" in r for _m, r in d.unavailable):
            fb = box_with("warn", "The drive is frozen by the BIOS",
                          ["Hardware Security Erase is blocked until the drive is unfrozen."
                           if d.recommended is None else
                           "Some erase commands are blocked while it is frozen."])
            btn = Gtk.Button(label="Unfreeze (sleep 6 s, screen goes dark)")
            btn.set_halign(Gtk.Align.START)
            btn.connect("clicked", lambda *_: self._unfreeze(btn))
            fb.append(btn)
            self.detail.append(fb)

        if d.recommended is None and not d.frozen and not d.locked:
            self.detail.append(box_with(
                "warn", "No secure-erase method is available for this drive",
                d.notes or ["This drive does not expose any secure-erase command."]))

        self.detail.append(label("Erase method", "row-title"))
        self.erase_btn = Gtk.Button(label="Erase drive\u2026")
        self.erase_btn.add_css_class("destructive-action")
        self.erase_btn.set_halign(Gtk.Align.START)
        self.erase_btn.connect("clicked", lambda *_: self._on_erase_clicked())
        self.show_all_cb = Gtk.CheckButton(label="Show all methods (advanced)")
        self.method_dd = Gtk.DropDown()
        self.method_desc = label("")
        self.method_reason = label("", "sub")
        self.detail.append(self.method_dd)
        self.detail.append(self.method_desc)
        self.detail.append(self.method_reason)
        self.detail.append(self.show_all_cb)
        self._fill_methods(d, show_all=False)
        self.show_all_cb.connect("toggled", lambda cb: self._fill_methods(d, cb.get_active()))
        self.method_dd.connect("notify::selected", lambda *_: self._method_changed())

        self.detail.append(label("Options", "row-title"))
        self.verify_cb = Gtk.CheckButton(label="Verify afterwards by reading back every sector (recommended)")
        self.verify_cb.set_active(True)
        self.zero_cb = Gtk.CheckButton(label="Finish with a zero-fill pass (extra full write; result becomes provable)")
        self.zero_cb.set_tooltip_text(
            "After a crypto erase many drives return random-looking data. Writing zeros afterwards lets "
            "the read-back prove that every sector is empty.")
        self.thorough_cb = Gtk.CheckButton(label="Thorough content check (slower: probes every 4 KiB block)")
        for cb in (self.verify_cb, self.zero_cb, self.thorough_cb):
            self.detail.append(cb)
        if d.unavailable:
            exp = Gtk.Expander(label=f"{len(d.unavailable)} method(s) not available for this drive")
            inner = vbox(4)
            for m, why in d.unavailable:
                inner.append(label(f"{m.label}: {why}", "sub"))
            exp.set_child(inner)
            self.detail.append(exp)

        self.detail.append(self.erase_btn)
        self._method_changed()

    def _fill_methods(self, d: Drive, show_all: bool) -> None:
        # Anything that is not the recommended method must be picked deliberately:
        # with no recommendation the drop-down starts empty and Erase stays disabled.
        # (GtkDropDown cannot show "nothing selected", so a placeholder entry sits at index 0.)
        self._method_list = [m for m in d.methods if show_all or not m.advanced]
        names = ["\u2014 choose a method \u2014"] + [
            m.label + ("   \u2605 recommended" if m.recommended else "") for m in self._method_list]
        self.method_dd.set_model(Gtk.StringList.new(names))
        idx = next((i for i, m in enumerate(self._method_list) if m.recommended), None)
        self.method_dd.set_selected(0 if idx is None else idx + 1)
        self._method_changed()

    def _current_method(self) -> Optional[Method]:
        i = self.method_dd.get_selected() - 1
        return self._method_list[i] if 0 <= i < len(self._method_list) else None

    def _method_changed(self) -> None:
        m = self._current_method()
        self.erase_btn.set_sensitive(m is not None)
        if m is None:
            self.method_desc.set_text("Choose a method." if self._method_list else "")
            self.method_reason.set_text("")
            return
        eta = f"  Estimated time: {human_time(m.est_seconds)}." if m.est_seconds else ""
        self.method_desc.set_text(m.description + eta)
        extra = ""
        if m.affects and len(m.affects) > 1:
            extra = f"  This erases ALL of: {', '.join(m.affects)}."
        if not m.purge:
            extra += "  Not a NIST 'Purge' method."
        self.method_reason.set_text((m.reason or ("Advanced option, not preselected." if m.advanced else "")) + extra)

    def _unfreeze(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)
        btn.set_label("Sleeping...")

        def work() -> None:
            r = unfreeze(self.runner)
            GLib.idle_add(self._after_unfreeze, r.ok, r.err)

        threading.Thread(target=work, daemon=True).start()

    def _after_unfreeze(self, ok: bool, err: str) -> bool:
        if not ok:
            self.status_lbl.set_text("Unfreeze failed: " + (err.strip() or "suspend not available")
                                     + ". Try hot-plugging the drive instead.")
        self.refresh(force=True)
        return False

    # -- start ------------------------------------------------------------------------------------------
    def _on_erase_clicked(self) -> None:
        d, m = self.selected, self._current_method()
        if d is None or m is None or d.protected:
            return
        opts = Options(verify=self.verify_cb.get_active(), zero_fill=self.zero_cb.get_active(),
                       thorough=self.thorough_cb.get_active())
        ConfirmDialog(self, d, m, opts, lambda: self._start_job(d, m, opts), self.demo, self.dry_run).present()

    # ---------------------------------------------------------------- progress page
    STAGE_ROWS = [("prepare", "Safety checks"), ("snapshot", "Record fingerprint of the old data"),
                  ("erase", "Erase"), ("zero", "Zero-fill pass"), ("verify", "Verify by reading every sector")]

    def _build_progress_page(self) -> Gtk.Widget:
        page = vbox(12)
        pad(page, 30)
        self.p_title = label("", "title-big")
        page.append(self.p_title)
        self.p_warn = box_with("warn", "Do not power off, unplug or close this window", [
            "Interrupting a hardware erase can leave the drive in an undefined state."])
        page.append(self.p_warn)
        self.stage_box = vbox(4)
        page.append(self.stage_box)
        self.p_bar = Gtk.ProgressBar()
        page.append(self.p_bar)
        self.p_msg = label("")
        page.append(self.p_msg)
        exp = Gtk.Expander(label="Details")
        self.p_log = Gtk.TextView(editable=False, monospace=True)
        sc = Gtk.ScrolledWindow(min_content_height=140)
        sc.set_child(self.p_log)
        exp.set_child(sc)
        page.append(exp)
        self.cancel_btn = Gtk.Button(label="Cancel")
        self.cancel_btn.set_halign(Gtk.Align.START)
        self.cancel_btn.connect("clicked", lambda *_: self._cancel())
        page.append(self.cancel_btn)
        return page

    def _start_job(self, d: Drive, m: Method, opts: Options) -> None:
        cls = DemoJob if self.demo else Job
        self._job = cls(d, m, opts, self.env, self.runner, progress=self._progress_cb,
                        report_dir=self.report_dir)
        self._job_running = True
        self._stage_labels = {}
        self._visible_stages = [(k, t) for k, t in self.STAGE_ROWS
                                if (k not in ("snapshot", "verify") or opts.verify)
                                and (k != "zero" or (opts.zero_fill and m.kind != "software"))]
        clear(self.stage_box)
        for k, t in self._visible_stages:
            l = label("\u00b7  " + t, "stage-todo")
            self._stage_labels[k] = (l, t)
            self.stage_box.append(l)
        self._cur_stage = ""
        self._last_log = ""
        self.p_title.set_text(f"Erasing {d.title}  ({d.path})")
        self.p_log.get_buffer().set_text("")
        self.p_bar.set_fraction(0)
        self.p_msg.set_text("Starting...")
        self.cancel_btn.set_sensitive(True)
        self.cancel_btn.set_label("Cancel")
        self.stack.set_visible_child_name("progress")
        threading.Thread(target=self._run_job, daemon=True).start()

    def _run_job(self) -> None:
        job = self._job
        try:
            rep = job.run()
            GLib.idle_add(self._finish, rep, None)
        except verify.Cancelled:
            GLib.idle_add(self._finish, None, "cancelled")
        except EraseError as e:
            GLib.idle_add(self._finish, None, str(e))
        except Exception as e:                       # noqa: BLE001
            log.error("job crashed:\n%s", traceback.format_exc())
            GLib.idle_add(self._finish, None, f"Unexpected error: {e}")

    def _progress_cb(self, stage: str, frac: Optional[float], msg: str) -> None:
        GLib.idle_add(self._on_progress, stage, frac, msg)

    def _on_progress(self, stage: str, frac: Optional[float], msg: str) -> bool:
        key = {"settle": "erase", "report": "", "done": ""}.get(stage, stage)
        if key and key in self._stage_labels and key != self._cur_stage:
            order = [k for k, _ in self._visible_stages]
            for k, (l, t) in self._stage_labels.items():
                if order.index(k) < order.index(key):
                    l.set_text("\u2713  " + t)
                    l.remove_css_class("stage-todo")
                    l.remove_css_class("stage-current")
                elif k == key:
                    l.set_text("\u25b6  " + t)
                    l.remove_css_class("stage-todo")
                    l.add_css_class("stage-current")
            self._cur_stage = key
        if stage == "done":
            for k, (l, t) in self._stage_labels.items():
                l.set_text("\u2713  " + t)
                l.remove_css_class("stage-todo")
                l.remove_css_class("stage-current")
        self.p_msg.set_text(msg)
        if frac is None:
            if not self._pulse_id:
                self._pulse_id = GLib.timeout_add(120, self._pulse)
        else:
            self._stop_pulse()
            self.p_bar.set_fraction(max(0.0, min(1.0, frac)))
        hw_erase = stage == "erase" and self._job and self._job.method.kind != "software"
        self.cancel_btn.set_sensitive(not hw_erase and stage not in ("report", "done"))
        if msg and (stage != getattr(self, "_log_stage", "") or time.monotonic() - getattr(self, "_log_t", 0) > 5):
            self._log_stage, self._log_t = stage, time.monotonic()
            buf = self.p_log.get_buffer()
            buf.insert(buf.get_end_iter(), f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        return False

    def _pulse(self) -> bool:
        if not self._pulse_id:
            return False
        self.p_bar.pulse()
        return True

    def _stop_pulse(self) -> None:
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = 0

    def _cancel(self) -> None:
        if self._job:
            self._job.cancel.set()
            self.cancel_btn.set_sensitive(False)
            self.cancel_btn.set_label("Cancelling...")

    def _on_close(self, *_a) -> bool:
        if self._job_running:
            self.p_msg.set_text("An erase is running. Please wait until it has finished before closing.")
            return True
        return False

    # ---------------------------------------------------------------- result page
    def _build_result_page(self) -> Gtk.Widget:
        page = vbox(12)
        pad(page, 30)
        self.r_head = label("", "headline-ok")
        page.append(self.r_head)
        self.r_body = vbox(10)
        page.append(self.r_body)
        btns = hbox(8)
        btns.set_halign(Gtk.Align.START)
        again = Gtk.Button(label="Erase another drive")
        again.add_css_class("suggested-action")
        again.connect("clicked", lambda *_: self._back_to_list())
        quit_btn = Gtk.Button(label="Quit")
        quit_btn.connect("clicked", lambda *_: self.close())
        btns.append(again)
        btns.append(quit_btn)
        page.append(btns)
        return page

    def _back_to_list(self) -> None:
        self.stack.set_visible_child_name("list")
        self.refresh(force=True)

    def _finish(self, rep: Optional[dict], err: Optional[str]) -> bool:
        self._job_running = False
        self._stop_pulse()
        clear(self.r_body)
        for c in ("headline-ok", "headline-warn", "headline-bad"):
            self.r_head.remove_css_class(c)
        if rep is None:
            if err == "cancelled":
                self.r_head.add_css_class("headline-warn")
                self.r_head.set_text("Cancelled")
                self.r_body.append(label("The job was cancelled. If it had already started erasing, the "
                                         "drive may be partly erased. Run the erase again to be sure."))
            else:
                self.r_head.add_css_class("headline-bad")
                self.r_head.set_text("Not erased" if "BLOCKED" in (err or "") or "no longer" in (err or "")
                                     else "The erase failed")
                self.r_body.append(box_with("bad", "What happened", [err or "Unknown error"]))
            self.stack.set_visible_child_name("result")
            return False
        style = LEVEL_STYLE.get(rep["level"], "warn")
        self.r_head.add_css_class(f"headline-{style}")
        self.r_head.set_text(("\u2713  " if style == "ok" else "\u26a0  " if style == "warn" else "\u2717  ")
                             + rep["headline"])
        d = rep["drive"]
        self.r_body.append(label(f"{d['model']} \u00b7 {human_size(d['size_bytes'])} \u00b7 {d['path']}", "sub"))
        lines = [rep["evidence"]["text"]] if rep["evidence"]["text"] else []
        for v in rep["verification"]:
            lines += v["verdict"]["details"]
        self.r_body.append(box_with(style, "What was checked", lines or ["No further details."]))
        if rep["warnings"]:
            self.r_body.append(box_with("warn", "Warnings", rep["warnings"]))
        exp = Gtk.Expander(label="What this verification can and cannot show")
        exp.set_child(label("\n".join("\u2022 " + c for c in rep["caveats"])))
        self.r_body.append(exp)
        if rep.get("report_file"):
            self.r_body.append(label(f"Report saved to: {rep['report_file']}", "sub", selectable=True))
        if rep.get("dry_run"):
            self.r_body.append(box_with("warn", "Dry run / demo", ["No erase command was executed."]))
        self.stack.set_visible_child_name("result")
        return False


class App(Gtk.Application):
    def __init__(self, env: Env, runner: Runner, demo: bool, dry_run: bool, report_dir: Optional[str]):
        super().__init__(application_id="org.drivesanitizer.App")
        self._args = (env, runner, demo, dry_run, report_dir)

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        prov = Gtk.CssProvider()
        try:
            prov.load_from_data(CSS)
        except TypeError:
            prov.load_from_data(CSS, len(CSS))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self) -> None:
        win = self.props.active_window or MainWindow(self, *self._args)
        win.present()


def run(env: Env, runner: Runner, demo: bool = False, dry_run: bool = False,
        report_dir: Optional[str] = None) -> int:
    return App(env, runner, demo, dry_run, report_dir).run([sys.argv[0]])
