"""GTK4 user interface. All real work happens in the backend modules."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from . import __version__, drives as drives_mod, erased_registry as erased  # noqa: E402,F401
from .batch import (CANCELLED, CONFLICT, COVERED, OK, BatchItem, BatchRunner, JobResult,  # noqa: E402
                    Plan, is_hw_erase, plan)
from .demo import DemoJob  # noqa: E402
from .eraser import Job, Options, unfreeze  # noqa: E402
from .model import Drive, Method, human_size, human_time  # noqa: E402
from .protect import Env  # noqa: E402
from .util import Runner  # noqa: E402

log = logging.getLogger("drivesanitizer")

DECORATION = ":close"          # titlebars: close button only (no minimize / maximize)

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
.text-ok   { color: #15803d; font-weight: bold; }
.text-warn { color: #b45309; font-weight: bold; }
.text-bad  { color: #b91c1c; font-weight: bold; }
.stage-current { font-weight: bold; }
.stage-todo { opacity: 0.5; }
.demo-banner { background: #1d4ed8; color: white; padding: 4px 10px; font-weight: bold; }
.dry-banner  { background: #b45309; color: white; padding: 4px 10px; font-weight: bold; }
.group-header { padding: 10px 10px 4px 10px; border-bottom: 1px solid #d0d0d0; }
.group-title { font-weight: bold; font-size: 90%; letter-spacing: 1px; }
.jobcard { border: 1px solid #c9c9c9; border-radius: 8px; padding: 12px; }
.batchbar { padding: 8px 12px; border-top: 1px solid #d0d0d0; }
"""

STATE_CHIP = {
    "ready": ("READY", "chip-ok"), "protected": ("PROTECTED", "chip-bad"),
    "frozen": ("FROZEN", "chip-warn"), "locked": ("LOCKED", "chip-warn"),
    "unsupported": ("NO SECURE ERASE", "chip-mute"), "readonly": ("READ-ONLY", "chip-mute"),
    "sanitizing": ("BUSY SANITIZING", "chip-warn"),
}
LEVEL_STYLE = {"proven-empty": "ok", "verified": "ok", "unverified": "warn", "inconclusive": "warn",
               "failed": "bad"}
CATEGORY_STYLE = {"verified": "ok", "unverified": "warn", "inconclusive": "warn", "cancelled": "warn",
                  "not erased": "bad", "failed": "bad"}
ICON = {"ok": "✓  ", "warn": "⚠  ", "bad": "✗  "}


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
        b.append(label(("• " if len(lines) > 1 else "") + ln))
    return b


def clear(box: Gtk.Box) -> None:
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def close_only_headerbar(title: Optional[str] = None) -> Gtk.HeaderBar:
    hb = Gtk.HeaderBar()
    hb.set_decoration_layout(DECORATION)
    if title:
        hb.set_title_widget(Gtk.Label(label=title, css_classes=["row-title"]))
    return hb


def method_text(m: Method, drive_path: str, maxlen: int = 38) -> Tuple[str, str]:
    """Short text for the right edge of a drive line, and the full text for its tooltip."""
    text = m.label if len(m.label) <= maxlen else m.label[:maxlen - 1].rstrip() + "…"
    tip = m.label
    others = [p for p in m.affects if p != drive_path]
    if others:
        text += f"  +{len(others)} more drive" + ("s" if len(others) > 1 else "")
        tip += "\nAlso erases: " + ", ".join(others)
    return text, tip


def method_label(m: Method, drive_path: str) -> Gtk.Label:
    text, tip = method_text(m, drive_path)
    l = Gtk.Label(label=text, xalign=1, halign=Gtk.Align.END, valign=Gtk.Align.CENTER)
    l.add_css_class("sub")
    l.set_tooltip_text(tip)
    return l


def title_with_method(title: Gtk.Widget, m: Method, drive_path: str) -> Tuple[Gtk.Box, Gtk.Label]:
    """Title on the left (expands), method label right-aligned on the same line."""
    row = hbox(12)
    title.set_hexpand(True)
    row.append(title)
    ml = method_label(m, drive_path)
    row.append(ml)
    return row, ml


def eta_text(m: Method) -> str:
    return human_time(m.est_seconds) if m.est_seconds else "depends on the drive"


def report_details(box: Gtk.Box, rep: dict, style: str) -> None:
    """The body of a finished job's result (same for a single drive and a batch row)."""
    lines = [rep["evidence"]["text"]] if rep["evidence"]["text"] else []
    for v in rep["verification"]:
        lines += v["verdict"]["details"]
    box.append(box_with(style, "What was checked", lines or ["No further details."]))
    if rep["warnings"]:
        box.append(box_with("warn", "Warnings", rep["warnings"]))
    exp = Gtk.Expander(label="What this verification can and cannot show")
    exp.set_child(label("\n".join("• " + c for c in rep["caveats"])))
    box.append(exp)
    if rep.get("report_file"):
        box.append(label(f"Report saved to: {rep['report_file']}", "sub", selectable=True))
    if rep.get("dry_run"):
        box.append(box_with("warn", "Dry run / demo", ["No erase command was executed."]))


def erased_chip(e: "erased.Entry") -> Gtk.Label:
    demo = " \u00b7 DEMO" if e.demo else ""
    if e.verified:
        c = chip(f"ERASED {e.hhmm}{demo}", "chip-ok")
    else:
        c = chip(f"ERASED, NOT VERIFIED{demo}", "chip-mute")
    c.set_tooltip_text(f"Erased earlier in this session ({e.time_text}) with {e.method_label}: {e.headline}"
                       + (" (DEMO: nothing was really erased)" if e.demo else ""))
    return c


def erased_lines(e: "erased.Entry") -> List[str]:
    lines = [f"When: {e.time_text}", f"Method: {e.method_label or 'unknown'}",
             f"Result: {e.headline}" + ("" if e.verified else " (erased, not verified)")]
    if e.report_file:
        lines.append(f"Report: {e.report_file}")
    if e.demo:
        lines.insert(0, "DEMO: nothing was really erased; this only shows how the information looks.")
    return lines


def erased_warning(e: "erased.Entry") -> str:
    return (f"This drive was already erased at {e.hhmm} in this session"
            + ("" if e.verified else " (not verified)") + (" (demo)" if e.demo else "") + ".")


def error_title(err: str) -> str:
    return "Not erased" if "BLOCKED" in err or "no longer" in err else "The erase failed"


# -- confirmation dialogs -----------------------------------------------------------------
class _ConfirmBase(Gtk.Window):
    """3-second delay with Cancel focused; optional typed confirmation."""

    def _setup(self, parent: Gtk.Window, title: str, width: int) -> Gtk.Box:
        self.set_titlebar(close_only_headerbar(title))
        self.set_modal(True)
        self.set_transient_for(parent)
        root = vbox(10)
        pad(root, 18)
        self.set_child(root)
        self.set_default_size(width, -1)
        root.set_size_request(width - 20, -1)    # keeps wrapped labels from collapsing to a narrow column
        self.entry: Optional[Gtk.Entry] = None
        self._need = ""
        return root

    def _buttons(self, root: Gtk.Box, go_text: str) -> None:
        self._go_text = go_text
        buttons = hbox(8)
        buttons.set_halign(Gtk.Align.END)
        self.cancel_btn = Gtk.Button(label="Cancel")
        self.cancel_btn.connect("clicked", lambda *_: self.close())
        self.go = Gtk.Button(label=f"{go_text} (3)")
        self.go.add_css_class("destructive-action")
        self.go.set_sensitive(False)
        self.go.connect("clicked", lambda *_: self._go())
        buttons.append(self.cancel_btn)
        buttons.append(self.go)
        root.append(buttons)
        self.cancel_btn.grab_focus()              # Enter/Space must not trigger the erase
        self._left = 3
        self._timer = GLib.timeout_add(1000, self._tick)
        self.connect("close-request", self._on_close)

    def _ready(self) -> bool:
        typed_ok = self.entry is None or self.entry.get_text().strip() == self._need
        return self._left <= 0 and typed_ok

    def _update_go(self) -> None:
        self.go.set_sensitive(self._ready())

    def _tick(self) -> bool:
        self._left -= 1
        if self._left > 0:
            self.go.set_label(f"{self._go_text} ({self._left})")
            return True
        self.go.set_label(self._go_text)
        self._timer = 0
        self._update_go()
        return False

    def _on_close(self, *_a) -> bool:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        return False

    def _go(self) -> None:
        if self._ready() and self.go.get_sensitive():
            self.close()
            self.on_confirm()


class ConfirmDialog(_ConfirmBase):
    """Single drive."""

    def __init__(self, parent: Gtk.Window, drive: Drive, method: Method, options: Options,
                 on_confirm: Callable[[], None], demo: bool, dry_run: bool,
                 erased_before: Optional["erased.Entry"] = None):
        super().__init__(title="Confirm erase")
        self.on_confirm = on_confirm
        root = self._setup(parent, "Confirm erase", 560)
        head = "Erase this drive?" if not (demo or dry_run) else "Erase this drive? (DEMO / DRY RUN: nothing will be changed)"
        root.append(label(head, "title-big"))

        grid = Gtk.Grid(column_spacing=14, row_spacing=4)
        rows = [("Drive", drive.title), ("Serial", drive.serial or "(none reported)"),
                ("Capacity", human_size(drive.size)), ("Device", drive.path), ("Method", method.label),
                ("Expected time", eta_text(method))]
        for i, (k, v) in enumerate(rows):
            grid.attach(label(k, "sub"), 0, i, 1, 1)
            grid.attach(label(v, "row-title", selectable=True), 1, i, 1, 1)
        root.append(grid)

        others = [p for p in method.affects if p != drive.path]
        if others:
            root.append(box_with("bad", "This command erases more than one device",
                                 [f"All of these will be erased: {drive.path}, " + ", ".join(others)]))
        check = list(drive.warnings) + ([erased_warning(erased_before)] if erased_before else [])
        if check:
            root.append(box_with("warn", "Please double-check", check))
        if drive.busy:
            root.append(box_with("warn", "Will be released automatically before erasing",
                                 [b.detail for b in drive.busy]))
        root.append(label("ALL DATA ON THIS DRIVE WILL BE DESTROYED. This cannot be undone.", "row-title"))
        self._buttons(root, "Erase drive")


class BatchConfirmDialog(_ConfirmBase):
    """Two or more drives: table, red box for extra devices, typed drive count."""

    def __init__(self, parent: Gtk.Window, the_plan: Plan, options: Options, parallel: bool,
                 on_confirm: Callable[[], None], demo: bool, dry_run: bool,
                 erased_before: Optional[Dict[str, "erased.Entry"]] = None):
        super().__init__(title="Confirm erase")
        self.on_confirm = on_confirm
        n = len(the_plan.items)
        root = self._setup(parent, "Confirm erase", 860)
        head = f"Erase these {n} drives?"
        if demo or dry_run:
            head += " (DEMO / DRY RUN: nothing will be changed)"
        root.append(label(head, "title-big"))

        grid = Gtk.Grid(column_spacing=14, row_spacing=4)
        cols = ["Drive", "Serial", "Size", "Device", "Method", "Expected time"]
        for c, t in enumerate(cols):
            grid.attach(label(t, "sub", wrap=False), c, 0, 1, 1)
        r = 1
        for it in the_plan.items:
            d, m = it.drive, it.method
            vals = [d.title, d.serial or "(none)", human_size(d.size), d.path, m.label,
                    eta_text(m) if it.status not in (COVERED, CONFLICT) else "—"]
            for c, v in enumerate(vals):
                l = label(v, "row-title" if c in (0, 3) else None, wrap=(c in (0, 4)), selectable=(c in (1, 3)))
                if c in (0, 4):
                    l.set_max_width_chars(26)
                grid.attach(l, c, r, 1, 1)
            r += 1
            if it.status in (COVERED, CONFLICT):
                note = label(("↳ " if it.status == COVERED else "✗ ") + it.note,
                             "sub" if it.status == COVERED else "text-bad")
                grid.attach(note, 0, r, len(cols), 1)
                r += 1
        sc = Gtk.ScrolledWindow()
        # no horizontal scrolling: the wrapped cells then get their real width for height-for-width
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sc.set_propagate_natural_height(True)
        sc.set_max_content_height(300)
        sc.set_child(grid)
        root.append(sc)
        self.table = grid

        multi = [f"{it.path} → " + ", ".join(it.method.affects)
                 for it in the_plan.runs if len(it.method.affects) > 1]
        extra = the_plan.extra_affected
        if extra or multi:
            lines = [f"{p} is NOT selected but WILL BE ERASED by the command for {by}" for p, by in extra.items()]
            lines += [f"One command erases all of: {x}" for x in multi]
            root.append(box_with("bad", "Devices erased additionally", lines))
        if the_plan.conflicts:
            root.append(box_with("bad", "Will NOT be erased in this batch",
                                 [f"{it.path}: {it.note}" for it in the_plan.conflicts]))
        warn = [f"{it.path}: {w}" for it in the_plan.items for w in it.drive.warnings]
        warn += [f"{it.path}: {erased_warning(erased_before[it.path])}" for it in the_plan.items
                 if erased_before and it.path in erased_before]
        if warn:
            root.append(box_with("warn", "Please double-check", warn))
        busy = [f"{it.path}: {b.detail}" for it in the_plan.runs for b in it.drive.busy]
        if busy:
            root.append(box_with("warn", "Will be released automatically before erasing", busy))
        opts = [("verify every sector afterwards" if options.verify else "NO read-back verification")]
        if options.zero_fill:
            opts.append("zero-fill pass")
        if options.thorough:
            opts.append("thorough content check")
        mode = "all drives at the same time" if parallel else "one drive at a time"
        root.append(label(f"Mode: {mode}. Options: {', '.join(opts)}.", "sub"))
        root.append(label(f"ALL DATA ON THESE {n} DRIVES WILL BE DESTROYED. This cannot be undone.", "row-title"))
        row = hbox(8)
        row.append(label(f"Type the number of drives ({n}) to confirm:", wrap=False))
        self.entry = Gtk.Entry(width_chars=4, max_length=4)
        self.entry.connect("changed", lambda *_: self._update_go())
        row.append(self.entry)
        root.append(row)
        self._need = str(n)
        self._buttons(root, f"Erase {n} drives")


# -- one card on the progress page ----------------------------------------------------------------
class JobCard:
    STAGE_ROWS = [("prepare", "Safety checks"), ("snapshot", "Record fingerprint of the old data"),
                  ("erase", "Erase"), ("zero", "Zero-fill pass"), ("verify", "Verify by reading every sector")]

    def __init__(self, item: BatchItem, opts: Options, single: bool, on_cancel: Callable[["JobCard"], None]):
        d, m = item.drive, item.method
        self.path, self.method, self.single = d.path, m, single
        self.finished = False
        self.cancel_requested = False
        self.pulsing = False
        self.cur = ""
        self.box = vbox(6)
        if not single:
            self.box.add_css_class("jobcard")
        t = label(f"Erasing {d.title}  ({d.path})" if single else f"{d.title}  ({d.path})",
                  "title-big" if single else "row-title", wrap=False)
        t.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_lbl = t
        row, self.method_lbl = title_with_method(t, m, d.path)
        self.box.append(row)
        if not single:
            self.box.append(label(f"{human_size(d.size)} · serial {d.serial or 'n/a'}", "sub", wrap=False))
        self.visible = [(k, s) for k, s in self.STAGE_ROWS
                        if (k not in ("snapshot", "verify") or opts.verify)
                        and (k != "zero" or (opts.zero_fill and m.kind != "software"))]
        self.stage_labels: Dict[str, Tuple[Gtk.Label, str]] = {}
        if single:
            sb = vbox(4)
            for k, s in self.visible:
                l = label("·  " + s, "stage-todo")
                self.stage_labels[k] = (l, s)
                sb.append(l)
            self.box.append(sb)
            self.stage_lbl = None
        else:
            self.stage_lbl = label("Waiting to start…", "row-title")
            self.box.append(self.stage_lbl)
        self.bar = Gtk.ProgressBar()
        self.box.append(self.bar)
        self.msg = label("Starting...")
        self.box.append(self.msg)
        self.cancel_btn = Gtk.Button(label="Cancel" if single else "Cancel this drive")
        self.cancel_btn.set_halign(Gtk.Align.START)
        self.cancel_btn.connect("clicked", lambda *_: on_cancel(self))
        self.box.append(self.cancel_btn)

    def update(self, stage: str, frac: Optional[float], msg: str) -> None:
        if self.finished:
            return
        key = {"settle": "erase", "report": "", "done": ""}.get(stage, stage)
        order = [k for k, _ in self.visible]
        if key in order and key != self.cur:
            self.cur = key
            if self.single:
                for k, (l, s) in self.stage_labels.items():
                    if order.index(k) < order.index(key):
                        l.set_text("✓  " + s)
                        l.remove_css_class("stage-todo")
                        l.remove_css_class("stage-current")
                    elif k == key:
                        l.set_text("▶  " + s)
                        l.remove_css_class("stage-todo")
                        l.add_css_class("stage-current")
            else:
                i = order.index(key)
                self.stage_lbl.set_text(f"Step {i + 1} of {len(order)}: {dict(self.visible)[key]}")
        if stage == "done" and self.single:
            for k, (l, s) in self.stage_labels.items():
                l.set_text("✓  " + s)
                l.remove_css_class("stage-todo")
                l.remove_css_class("stage-current")
        if stage == "report" and self.stage_lbl is not None:
            self.stage_lbl.set_text("Saving report…")
        if msg:
            self.msg.set_text(msg)
        if frac is None:
            self.pulsing = True
        else:
            self.pulsing = False
            self.bar.set_fraction(max(0.0, min(1.0, frac)))

    def pulse(self) -> None:
        if self.pulsing and not self.finished:
            self.bar.pulse()

    def set_cancellable(self, ok: bool, hw: bool) -> None:
        if self.finished or self.cancel_requested:
            return
        self.cancel_btn.set_sensitive(ok)
        self.cancel_btn.set_tooltip_text(
            "A hardware erase is running inside the drive and cannot be interrupted." if hw and not ok else None)

    def mark_cancelling(self) -> None:
        self.cancel_requested = True
        self.cancel_btn.set_sensitive(False)
        self.cancel_btn.set_label("Cancelling...")

    def done(self, res: JobResult) -> None:
        self.finished = True
        self.pulsing = False
        self.cancel_btn.set_visible(False)
        if res.status == OK and res.report:
            style = LEVEL_STYLE.get(res.report["level"], "warn")
            self.bar.set_fraction(1.0)
            text = res.report["headline"]
        elif res.status == CANCELLED:
            style, text = "warn", "Cancelled" + (" before it started; nothing was changed." if "before" in res.error
                                                  else ". The drive may be partly erased.")
        else:
            style, text = "bad", res.error or "Failed"
        self.msg.set_text(ICON[style] + text)
        self.msg.add_css_class(f"text-{style}")
        if self.stage_lbl is not None:
            self.stage_lbl.set_text("Finished" if res.status == OK else
                                    "Cancelled" if res.status == CANCELLED else "Failed")


# -- main window -------------------------------------------------------------------------------
class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, env: Env, runner: Runner, demo: bool, dry_run: bool,
                 report_dir: Optional[str]):
        super().__init__(application=app, title="DriveSanitizer")
        self.env, self.runner, self.demo, self.dry_run, self.report_dir = env, runner, demo, dry_run, report_dir
        self.set_default_size(1100, 720)       # fits 1280x800 / 1366x768 laptop screens
        self.drives: List[Drive] = []
        self.selected: Optional[Drive] = None
        self.checked: Set[str] = set()                 # paths ticked for the batch
        self.method_choice: Dict[str, str] = {}        # path -> method id ("" = deliberately none)
        self.row_checks: Dict[str, Gtk.CheckButton] = {}
        self.rows: Dict[str, Gtk.ListBoxRow] = {}
        self.erased: Dict[str, erased.Entry] = {}         # path -> erased earlier in this session
        self.erased_chips: Dict[str, Gtk.Label] = {}
        self.group_headers: List[Tuple[str, str]] = []
        self.group_buttons: Dict[str, Gtk.Button] = {}
        self._sig = ""
        self._scanning = False
        self._job_running = False
        self._syncing = False
        self._filling = False
        self._method_list: List[Method] = []
        self.batch: Optional[BatchRunner] = None
        self.cards: Dict[str, JobCard] = {}
        self.result_rows: Dict[str, Gtk.Widget] = {}
        self._plock = threading.Lock()
        self._pending: Dict[str, Tuple[str, Optional[float], str]] = {}
        self._pending_done: Dict[str, JobResult] = {}
        self._pending_log: List[str] = []
        self._log_state: Dict[str, Tuple[str, float]] = {}
        self._flush_id = 0

        self.header = close_only_headerbar()
        self.refresh_btn = Gtk.Button(label="Refresh")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh(force=True))
        self.header.pack_start(self.refresh_btn)
        self.set_titlebar(self.header)

        outer = vbox(0)
        self.set_child(outer)
        if demo:
            outer.append(label("DEMO MODE: fake drives, nothing is ever touched", "demo-banner"))
        elif dry_run:
            outer.append(label("DRY RUN: real drives are inspected but no erase command is executed", "dry-banner"))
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
        page = vbox(0)
        main = hbox(0)
        main.set_vexpand(True)
        left = vbox(0)
        left.set_size_request(400, -1)
        self.status_lbl = label("Scanning drives...", "sub")
        pad(self.status_lbl, 10)
        self.status_lbl.set_margin_bottom(4)
        left.append(self.status_lbl)
        sel = hbox(6)
        pad(sel, 10)
        sel.set_margin_top(0)
        self.select_ready_btn = Gtk.Button(label="Select all ready")
        self.select_ready_btn.set_tooltip_text("Tick every drive that is READY (recommended method)")
        self.select_ready_btn.connect("clicked", lambda *_: self._select_ready(None))
        self.select_none_btn = Gtk.Button(label="Select none")
        self.select_none_btn.connect("clicked", lambda *_: self._select_none())
        sel.append(self.select_ready_btn)
        sel.append(self.select_none_btn)
        left.append(sel)
        sc = Gtk.ScrolledWindow(vexpand=True)
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.listbox.connect("row-selected", self._on_row_selected)
        # Group headers (NVMe / SATA / Other / USB) are list-box headers, not rows: they can't be
        # selected, checked or reached with the keyboard.
        self.listbox.set_header_func(self._update_header)
        sc.set_child(self.listbox)
        left.append(sc)
        main.append(left)
        main.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        self.detail_scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.detail_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.detail = vbox(12)
        pad(self.detail, 20)
        self.detail_scroll.set_child(self.detail)
        main.append(self.detail_scroll)
        page.append(main)
        page.append(self._build_batch_bar())
        return page

    def _build_batch_bar(self) -> Gtk.Widget:
        bar = hbox(28)
        bar.add_css_class("batchbar")
        opts = vbox(2)
        opts.append(label("Options for every erase", "row-title", wrap=False))
        self.verify_cb = Gtk.CheckButton(label="Verify afterwards by reading back every sector (recommended)")
        self.verify_cb.set_active(True)
        self.zero_cb = Gtk.CheckButton(label="Finish with a zero-fill pass (extra full write; result becomes provable)")
        self.zero_cb.set_tooltip_text(
            "After a crypto erase many drives return random-looking data. Writing zeros afterwards lets "
            "the read-back prove that every sector is empty.")
        self.thorough_cb = Gtk.CheckButton(label="Thorough content check (slower: probes every 4 KiB block)")
        for cb in (self.verify_cb, self.zero_cb, self.thorough_cb):
            opts.append(cb)
        bar.append(opts)
        mode = vbox(2)
        mode.append(label("Several drives", "row-title", wrap=False))
        self.par_rb = Gtk.CheckButton(label="Run at the same time")
        self.ser_rb = Gtk.CheckButton(label="One drive at a time")
        self.ser_rb.set_group(self.par_rb)
        self.par_rb.set_active(True)
        self.par_rb.set_tooltip_text("Fastest. Each drive still gets its own safety check, one after the other.")
        self.ser_rb.set_tooltip_text("Gentler on power supplies, USB hubs and controllers.")
        mode.append(self.par_rb)
        mode.append(self.ser_rb)
        bar.append(mode)
        spacer = Gtk.Box(hexpand=True)
        bar.append(spacer)
        self.batch_btn = Gtk.Button(label="Erase selected drives…")
        self.batch_btn.add_css_class("destructive-action")
        self.batch_btn.set_valign(Gtk.Align.CENTER)
        self.batch_btn.set_sensitive(False)
        self.batch_btn.connect("clicked", lambda *_: self._on_batch_clicked())
        bar.append(self.batch_btn)
        return bar

    def options(self) -> Options:
        return Options(verify=self.verify_cb.get_active(), zero_fill=self.zero_cb.get_active(),
                       thorough=self.thorough_cb.get_active())

    def _poll(self) -> bool:
        if (self.stack.get_visible_child_name() == "list" and not self._job_running
                and not self._scanning and not self._has_modal()):
            self.refresh(force=False)
        return True

    def _has_modal(self) -> bool:
        return any(w is not self and isinstance(w, Gtk.Window) and w.get_modal() and w.get_visible()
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

    # -- per-drive method choice and check boxes ------------------------------------------
    def effective_method(self, d: Drive) -> Optional[Method]:
        if d.path in self.method_choice:
            mid = self.method_choice[d.path]
            return next((m for m in d.methods if m.id == mid), None) if mid else None
        return d.recommended

    def checkable(self, d: Drive) -> Tuple[bool, str]:
        st = d.state
        if st == "protected":
            return False, "Protected, cannot be erased: " + d.protected[0]
        if st == "readonly":
            return False, "The device is read-only."
        if st == "sanitizing":
            return False, "A sanitize operation is already running on this drive."
        if st == "frozen":
            return False, "Frozen by the BIOS: unfreeze it first (click the drive)."
        if st == "locked":
            return False, "Locked with an ATA password."
        if self.effective_method(d) is None:
            return False, ("No erase method chosen: click the drive and pick one." if d.methods
                           else "No erase method is available for this drive.")
        return True, "Include this drive in the batch erase"

    def _set_drives(self, ds: List[Drive], err: str, force: bool) -> bool:
        self._scanning = False
        if err:
            self.status_lbl.set_text(f"Could not list drives: {err}")
            return False
        self.erased = {}
        for d in ds:
            e = erased.lookup(d)              # also drops entries of drives that hold data again
            if e is not None:
                self.erased[d.path] = e
        sig = json.dumps([[d.to_json() for d in ds],
                          sorted((p, e.key, e.level, e.when_utc.isoformat()) for p, e in self.erased.items())],
                         sort_keys=True, default=str)
        if sig == self._sig and not force:
            return False
        self._sig = sig
        keep = self.selected.path if self.selected else None
        self.drives = ds
        present = {d.path for d in ds}
        self.method_choice = {p: m for p, m in self.method_choice.items() if p in present}
        # rows only: the list box's other children are the group header widgets
        row = self.listbox.get_row_at_index(0)
        while row is not None:
            self.listbox.remove(row)
            row = self.listbox.get_row_at_index(0)
        self.row_checks, self.rows, self.group_headers, self.group_buttons = {}, {}, [], {}
        self.erased_chips = {}
        pick = None
        first = None
        for gid, title, members in drives_mod.grouped(ds):
            self.group_headers.append((gid, title))
            for d in members:
                r = self._drive_row(d)
                r.group = (gid, title, members)
                self.listbox.append(r)
                first = first or r
                if d.path == keep or (pick is None and keep is None and d.state == "ready"):
                    pick = r
        self.checked = {p for p in self.checked if p in self.row_checks and self.row_checks[p].get_sensitive()}
        self._sync_checks()
        n_ready = sum(1 for d in ds if d.state == "ready")
        self.status_lbl.set_text(f"{len(ds)} drive(s) found, {n_ready} ready to erase" if ds
                                 else "No drives found.")
        pick = pick or first
        if pick is not None:
            self.listbox.select_row(pick)
        else:
            self.selected = None
            self._show_detail(None)
        self._update_batch_btn()
        return False

    def _update_header(self, row: Gtk.ListBoxRow, before: Optional[Gtk.ListBoxRow]) -> None:
        g = getattr(row, "group", None)
        if g is None or (before is not None and getattr(before, "group", (None,))[0] == g[0]):
            if row.get_header() is not None:
                row.set_header(None)
            return
        cur = row.get_header()
        if cur is None or getattr(cur, "gid", None) != g[0]:
            row.set_header(self._group_header(*g))

    def _group_header(self, gid: str, title: str, members: List[Drive]) -> Gtk.Widget:
        h = hbox(8)
        h.gid = gid
        h.add_css_class("group-header")
        h.append(label(title.upper(), "group-title", wrap=False))
        h.append(label(f"{len(members)}", "sub", wrap=False))
        spacer = Gtk.Box(hexpand=True)
        h.append(spacer)
        if any(d.state == "ready" for d in members):
            b = Gtk.Button(label="Select ready")
            b.add_css_class("flat")
            b.set_tooltip_text(f"Tick every READY {title} drive")
            b.connect("clicked", lambda *_, g=gid: self._select_ready(g))
            h.append(b)
            self.group_buttons[gid] = b
        return h

    def _drive_row(self, d: Drive) -> Gtk.ListBoxRow:
        r = Gtk.ListBoxRow()
        r.drive = d
        box = hbox(10)
        pad(box, 10)
        cb = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        ok, why = self.checkable(d)
        cb.set_sensitive(ok)
        cb.set_tooltip_text(why)
        cb.connect("toggled", self._on_check_toggled, d.path)
        self.row_checks[d.path] = cb
        box.append(cb)
        txt = vbox(2)
        txt.set_hexpand(True)
        txt.append(label(d.title, "row-title", wrap=False))
        txt.append(label(f"{human_size(d.size)} · {d.kind_label} · {d.path}", "sub", wrap=False))
        box.append(txt)
        text, css = STATE_CHIP[d.state]
        c = chip(text, css)
        if not ok:
            c.set_tooltip_text(why)
        e = self.erased.get(d.path)
        if e is not None:
            ec = erased_chip(e)
            self.erased_chips[d.path] = ec
            box.append(ec)
        box.append(c)
        r.set_child(box)
        self.rows[d.path] = r
        return r

    def _sync_checks(self) -> None:
        self._syncing = True
        try:
            for p, cb in self.row_checks.items():
                cb.set_active(p in self.checked)
        finally:
            self._syncing = False

    def _on_check_toggled(self, cb: Gtk.CheckButton, path: str) -> None:
        if self._syncing:
            return
        if cb.get_active() and cb.get_sensitive():
            self.checked.add(path)
        else:
            self.checked.discard(path)
        self._update_batch_btn()

    def _update_checkable(self, d: Drive) -> None:
        cb = self.row_checks.get(d.path)
        if cb is None:
            return
        ok, why = self.checkable(d)
        cb.set_sensitive(ok)
        cb.set_tooltip_text(why)
        if not ok and d.path in self.checked:
            self.checked.discard(d.path)
            self._sync_checks()
        self._update_batch_btn()

    def _select_ready(self, gid: Optional[str]) -> None:
        for d in self.drives:
            if d.state == "ready" and (gid is None or drives_mod.group_of(d) == gid) and self.checkable(d)[0]:
                self.checked.add(d.path)
        self._sync_checks()
        self._update_batch_btn()

    def _select_none(self) -> None:
        self.checked.clear()
        self._sync_checks()
        self._update_batch_btn()

    def _update_batch_btn(self) -> None:
        n = len(self.checked)
        self.batch_btn.set_label(f"Erase {n} selected drive{'s' if n != 1 else ''}…" if n
                                 else "Erase selected drives…")
        self.batch_btn.set_sensitive(n >= 1 and not self._job_running)

    def _on_row_selected(self, _lb, row) -> None:
        d = getattr(row, "drive", None) if row is not None else None
        self.selected = d
        self._show_detail(d)

    # -- detail pane ------------------------------------------------------------------------------
    def _show_detail(self, d: Optional[Drive]) -> None:
        clear(self.detail)
        if d is None:
            self.detail.append(label("Select a drive on the left.", "sub"))
            return
        self.detail.append(label(d.title, "title-big"))
        self.detail.append(label(f"{human_size(d.size)} · {d.kind_label} · {d.path} · "
                                 f"serial {d.serial or 'n/a'}", "sub", selectable=True))
        e = self.erased.get(d.path)
        if e is not None:
            self.detail.append(box_with("ok" if e.verified else "warn",
                                        "Erased earlier in this session" + (" (DEMO)" if e.demo else ""),
                                        erased_lines(e)))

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
            btn.set_sensitive(not self._job_running)
            btn.connect("clicked", lambda *_: self._unfreeze(btn))
            fb.append(btn)
            self.unfreeze_btn = btn
            self.detail.append(fb)

        if d.recommended is None and not d.frozen and not d.locked:
            self.detail.append(box_with(
                "warn", "No secure-erase method is available for this drive",
                d.notes or ["This drive does not expose any secure-erase command."]))

        self.detail.append(label("Erase method", "row-title"))
        self.erase_btn = Gtk.Button(label="Erase drive…")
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
        eff = self.effective_method(d)
        self.show_all_cb.set_active(bool(eff and eff.advanced))
        self._fill_methods(d, self.show_all_cb.get_active())
        self.show_all_cb.connect("toggled", lambda cb: self._on_show_all(d, cb.get_active()))
        self.method_dd.connect("notify::selected", lambda *_: self._method_changed(d, user=True))

        if d.unavailable:
            exp = Gtk.Expander(label=f"{len(d.unavailable)} method(s) not available for this drive")
            inner = vbox(4)
            for m, why in d.unavailable:
                inner.append(label(f"{m.label}: {why}", "sub"))
            exp.set_child(inner)
            self.detail.append(exp)

        self.detail.append(label("Verify / zero-fill / thorough options are in the bar at the bottom and "
                                 "apply to this drive as well as to batch erases.", "sub"))
        self.detail.append(self.erase_btn)
        self._method_changed(d, user=False)

    def _on_show_all(self, d: Drive, show_all: bool) -> None:
        eff = self.effective_method(d)
        if not show_all and eff is not None and eff.advanced:
            self.method_choice.pop(d.path, None)        # hidden advanced choice -> back to the recommendation
        self._fill_methods(d, show_all)
        self._method_changed(d, user=False)
        self._update_checkable(d)

    def _fill_methods(self, d: Drive, show_all: bool) -> None:
        # Anything that is not the recommended method must be picked deliberately:
        # with no recommendation the drop-down starts empty and Erase stays disabled.
        # (GtkDropDown cannot show "nothing selected", so a placeholder entry sits at index 0.)
        self._filling = True
        try:
            self._method_list = [m for m in d.methods if show_all or not m.advanced]
            names = ["— choose a method —"] + [
                m.label + ("   ★ recommended" if m.recommended else "") for m in self._method_list]
            self.method_dd.set_model(Gtk.StringList.new(names))
            eff = self.effective_method(d)
            idx = next((i for i, m in enumerate(self._method_list) if eff is not None and m.id == eff.id), None)
            self.method_dd.set_selected(0 if idx is None else idx + 1)
        finally:
            self._filling = False

    def _current_method(self) -> Optional[Method]:
        i = self.method_dd.get_selected() - 1
        return self._method_list[i] if 0 <= i < len(self._method_list) else None

    def _method_changed(self, d: Drive, user: bool) -> None:
        m = self._current_method()
        if user and not self._filling:
            if m is not None and m.recommended and d.path in self.method_choice:
                self.method_choice.pop(d.path)          # back to the default
            elif m is None or not m.recommended:
                self.method_choice[d.path] = m.id if m else ""
            self._update_checkable(d)
        self.erase_btn.set_sensitive(m is not None and not self._job_running)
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
        if self._job_running:            # suspending the machine during an erase must never happen
            return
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
        if d is None or m is None or d.protected or self._job_running:
            return
        opts = self.options()
        ConfirmDialog(self, d, m, opts, lambda: self._start([BatchItem(d, m)], opts, None),
                      self.demo, self.dry_run, erased_before=self.erased.get(d.path)).present()

    def _on_batch_clicked(self) -> None:
        if self._job_running:
            return
        items = []
        for d in (d for _g, _t, ms in drives_mod.grouped(self.drives) for d in ms):
            if d.path in self.checked and self.checkable(d)[0]:
                items.append(BatchItem(d, self.effective_method(d)))
        if not items:
            return
        opts = self.options()
        mp = None if self.par_rb.get_active() else 1
        if len(items) == 1:
            it = items[0]
            ConfirmDialog(self, it.drive, it.method, opts, lambda: self._start(items, opts, mp),
                          self.demo, self.dry_run, erased_before=self.erased.get(it.path)).present()
            return
        p = plan(items)
        BatchConfirmDialog(self, p, opts, mp is None, lambda: self._start(p.items, opts, mp, p),
                           self.demo, self.dry_run, erased_before=dict(self.erased)).present()

    # ---------------------------------------------------------------- progress page
    def _build_progress_page(self) -> Gtk.Widget:
        page = vbox(12)
        pad(page, 24)
        head = hbox(12)
        self.p_title = label("", "title-big", wrap=False)
        self.p_title.set_hexpand(True)
        head.append(self.p_title)
        self.p_count = label("", "row-title", wrap=False)
        head.append(self.p_count)
        self.cancel_all_btn = Gtk.Button(label="Cancel all")
        self.cancel_all_btn.connect("clicked", lambda *_: self._cancel_all())
        head.append(self.cancel_all_btn)
        self.p_head = head
        page.append(head)
        self.p_warn = box_with("warn", "Do not power off, unplug or close this window", [
            "Interrupting a hardware erase can leave the drive in an undefined state."])
        page.append(self.p_warn)
        self.p_note = label("", "text-warn")
        self.p_note.set_visible(False)
        page.append(self.p_note)
        sc = Gtk.ScrolledWindow(vexpand=True)
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.cards_box = vbox(10)
        sc.set_child(self.cards_box)
        page.append(sc)
        self.p_msg = label("", "sub")
        page.append(self.p_msg)
        exp = Gtk.Expander(label="Details")
        self.p_log = Gtk.TextView(editable=False, monospace=True)
        lsc = Gtk.ScrolledWindow(min_content_height=120)
        lsc.set_child(self.p_log)
        exp.set_child(lsc)
        page.append(exp)
        return page

    def _start(self, items: List[BatchItem], opts: Options, max_parallel: Optional[int],
               the_plan: Optional[Plan] = None) -> None:
        if self._job_running:
            return
        p = the_plan or plan(items)
        single = len(p.items) == 1
        self.batch = BatchRunner(p, opts, self.env, self.runner, job_cls=DemoJob if self.demo else Job,
                                 report_dir=self.report_dir, max_parallel=max_parallel,
                                 progress=self._progress_cb, on_job_done=self._job_done_cb,
                                 on_finished=lambda br: GLib.idle_add(self._finish_batch, br),
                                 demo=self.demo)
        self._job_running = True
        self.checked.clear()                         # erased drives must be ticked again deliberately
        self._sync_checks()
        self._update_batch_btn()
        self.refresh_btn.set_sensitive(False)
        btn = getattr(self, "unfreeze_btn", None)
        if btn is not None:
            btn.set_sensitive(False)
        with self._plock:
            self._pending.clear()
            self._pending_done.clear()
            self._pending_log.clear()
            self._log_state.clear()
        clear(self.cards_box)
        self.cards = {}
        n = len(p.runs)
        for it in p.runs:
            card = JobCard(it, opts, single, self._cancel_one)
            self.cards[it.path] = card
            self.cards_box.append(card.box)
        if p.covered or p.conflicts:
            self.cards_box.append(box_with("warn", "Not run separately",
                                           [f"{it.path}: {it.note}" for it in p.covered + p.conflicts]))
        self.p_head.set_visible(not single)
        if single:
            self.p_title.set_text("")
        else:
            mode = "at the same time" if self.batch.max_parallel > 1 else "one at a time"
            self.p_title.set_text(f"Erasing {n} drive{'s' if n != 1 else ''} ({mode})")
        self.p_count.set_text(f"0 of {n} finished")
        self.cancel_all_btn.set_sensitive(True)
        self.cancel_all_btn.set_label("Cancel all")
        self.p_note.set_visible(False)
        self.p_msg.set_text("")
        self.p_log.get_buffer().set_text("")
        self.stack.set_visible_child_name("progress")
        self._flush_id = GLib.timeout_add(150, self._flush)
        self.batch.start()

    # progress callbacks come from worker threads: only store, render in _flush on the main loop
    def _progress_cb(self, path: str, stage: str, frac: Optional[float], msg: str) -> None:
        now = time.monotonic()
        with self._plock:
            self._pending[path] = (stage, frac, msg)
            last_stage, last_t = self._log_state.get(path, ("", 0.0))
            if msg and (stage != last_stage or now - last_t > 5):
                self._log_state[path] = (stage, now)
                self._pending_log.append(f"[{time.strftime('%H:%M:%S')}] {path}: {msg}")

    def _job_done_cb(self, path: str, res: JobResult) -> None:
        with self._plock:
            self._pending_done[path] = res
            what = res.report["headline"] if res.report else (res.error or res.status)
            self._pending_log.append(f"[{time.strftime('%H:%M:%S')}] {path}: finished: {what}")

    def _flush(self) -> bool:
        with self._plock:
            pending, self._pending = self._pending, {}
            done, self._pending_done = self._pending_done, {}
            logs, self._pending_log = self._pending_log, []
        for path, (stage, frac, msg) in pending.items():
            card = self.cards.get(path)
            if card is not None:
                card.update(stage, frac, msg)
        for path, res in done.items():
            card = self.cards.get(path)
            if card is not None:
                card.done(res)
        br = self.batch
        if br is not None:
            for path, card in self.cards.items():
                card.pulse()
                st = br.stages.get(path, "")
                card.set_cancellable(br.cancellable(path), is_hw_erase(card.method, st))
            n = len(self.cards)
            self.p_count.set_text(f"{len(br.results)} of {n} finished")
            if not any(br.cancellable(p) for p in self.cards):
                self.cancel_all_btn.set_sensitive(False)
            elif not br.cancel_all_flag.is_set():
                self.cancel_all_btn.set_sensitive(True)
        if logs:
            buf = self.p_log.get_buffer()
            buf.insert(buf.get_end_iter(), "\n".join(logs) + "\n")
        if br is None or not br.running:
            self._flush_id = 0
            return False
        return True

    def _cancel_one(self, card: JobCard) -> None:
        if self.batch is None:
            return
        if self.batch.cancel(card.path):
            card.mark_cancelling()
        else:
            card.msg.set_text("A hardware erase is running inside the drive and cannot be interrupted. "
                              "It will finish on its own.")

    def _cancel_all(self) -> None:
        if self.batch is None:
            return
        keep = self.batch.cancel_all()
        for path, card in self.cards.items():
            if path not in keep and path not in self.batch.results:
                card.mark_cancelling()
        self.cancel_all_btn.set_sensitive(False)
        self.cancel_all_btn.set_label("Cancelling...")
        if keep:
            self.p_note.set_text("Still running: " + ", ".join(keep) + ". A hardware erase cannot be "
                                 "interrupted once it has started; it will finish (and be verified) on its own.")
            self.p_note.set_visible(True)

    def _on_close(self, *_a) -> bool:
        if self._job_running:
            self.p_msg.set_text("An erase is running. Please wait until it has finished before closing.")
            return True
        return False

    # ---------------------------------------------------------------- result page
    def _build_result_page(self) -> Gtk.Widget:
        sc = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        page = vbox(12)
        pad(page, 30)
        sc.set_child(page)
        self.r_head = label("", "headline-ok")
        page.append(self.r_head)
        self.r_body = vbox(10)
        page.append(self.r_body)
        btns = hbox(8)
        btns.set_halign(Gtk.Align.START)
        self.again_btn = Gtk.Button(label="Erase another drive")
        self.again_btn.add_css_class("suggested-action")
        self.again_btn.connect("clicked", lambda *_: self._back_to_list())
        quit_btn = Gtk.Button(label="Quit")
        quit_btn.connect("clicked", lambda *_: self.close())
        btns.append(self.again_btn)
        btns.append(quit_btn)
        page.append(btns)
        return sc

    def _back_to_list(self) -> None:
        self.stack.set_visible_child_name("list")
        self.refresh(force=True)

    def _set_head(self, style: str, text: str) -> None:
        for c in ("headline-ok", "headline-warn", "headline-bad"):
            self.r_head.remove_css_class(c)
        self.r_head.add_css_class(f"headline-{style}")
        self.r_head.set_text(text)

    def _finish_batch(self, br: BatchRunner) -> bool:
        if self._flush_id:
            GLib.source_remove(self._flush_id)
            self._flush_id = 0
        self._flush()
        self._job_running = False
        self.refresh_btn.set_sensitive(True)
        self._update_batch_btn()
        clear(self.r_body)
        self.result_rows = {}
        items = br.plan.items
        if len(items) == 1:
            self._result_single(items[0], br.result_for(items[0]))
        else:
            self._result_batch(br)
        self.stack.set_visible_child_name("result")
        self.refresh(force=True)          # the list shows the new "ERASED" info right away
        return False

    def _result_single(self, it: BatchItem, res: JobResult) -> None:
        """Looks like the single-drive result always did."""
        self.again_btn.set_label("Erase another drive")
        rep = res.report
        if rep is None:
            if res.status == CANCELLED:
                self._set_head("warn", "Cancelled")
                self.r_body.append(label("The job was cancelled. If it had already started erasing, the "
                                         "drive may be partly erased. Run the erase again to be sure."))
            else:
                self._set_head("bad", error_title(res.error))
                self.r_body.append(box_with("bad", "What happened", [res.error or "Unknown error"]))
            self.result_rows[it.path] = self.r_body
            return
        style = LEVEL_STYLE.get(rep["level"], "warn")
        self._set_head(style, ICON[style] + rep["headline"])
        d = rep["drive"]
        row, _ml = title_with_method(label(f"{d['model']} · {human_size(d['size_bytes'])} · {d['path']}",
                                           "sub", wrap=False), it.method, it.path)
        self.r_body.append(row)
        report_details(self.r_body, rep, style)
        self.result_rows[it.path] = self.r_body

    def _result_batch(self, br: BatchRunner) -> None:
        self.again_btn.set_label("Erase more drives")
        s = br.summary or {}
        entries = s.get("drives", [])
        styles = [CATEGORY_STYLE.get(e["category"], "warn") for e in entries]
        worst = "bad" if "bad" in styles else "warn" if "warn" in styles else "ok"
        head = s.get("headline", "Finished")
        if self.demo:          # "verified" would read as if something had been erased
            other: Dict[str, int] = {}
            for e in entries:
                if e["category"] != "verified":
                    other[e["category"]] = other.get(e["category"], 0) + 1
            head = f"DEMO: nothing was erased ({len(entries)} drives simulated" + "".join(
                f", {k} {c}" for c, k in other.items()) + ")"
        elif s.get("dry_run"):
            head = f"DRY RUN, nothing was erased: {head}"
        self._set_head(worst, ICON[worst] + head)
        if s.get("dry_run"):
            self.r_body.append(box_with("warn", "Dry run / demo", ["No erase command was executed on any drive."]))
        by_path = {it.path: it for it in br.plan.items}
        for e in entries:                                          # worst first (summary order)
            it = by_path[e["path"]]
            res = br.result_for(it)
            style = CATEGORY_STYLE.get(e["category"], "warn")
            head = hbox(12)
            t = label(f"{ICON[style]}{it.drive.title}  ({it.path})", f"text-{style}", wrap=False)
            t.set_ellipsize(Pango.EllipsizeMode.END)
            row, _ml = title_with_method(t, it.method, it.path)
            head.append(row)
            row.set_hexpand(True)
            exp = Gtk.Expander()
            exp.set_label_widget(head)
            body = vbox(8)
            body.set_margin_start(24)
            body.set_margin_top(6)
            body.append(label(e["headline"], "row-title"))
            body.append(label(f"{human_size(it.drive.size)} · serial {it.drive.serial or 'n/a'}", "sub"))
            if it.note:
                body.append(label(it.note, "sub"))
            if res.report is not None:
                report_details(body, res.report, LEVEL_STYLE.get(res.report["level"], "warn"))
            elif res.status == CANCELLED:
                body.append(box_with("warn", "Cancelled", [
                    "Nothing was changed." if "before" in res.error else
                    "If it had already started erasing, the drive may be partly erased. Run the erase again."]))
            else:
                body.append(box_with("bad", error_title(res.error), [res.error or "Unknown error"]))
            exp.set_child(body)
            exp.set_expanded(style == "bad")
            self.r_body.append(exp)
            self.result_rows[it.path] = exp
        if br.summary_file:
            self.r_body.append(label(f"Batch report saved to: {br.summary_file}", "sub", selectable=True))


class App(Gtk.Application):
    def __init__(self, env: Env, runner: Runner, demo: bool, dry_run: bool, report_dir: Optional[str],
                 application_id: str = "org.drivesanitizer.App", flags: int = 0):
        super().__init__(application_id=application_id, flags=flags)
        self._args = (env, runner, demo, dry_run, report_dir)
        self.win: Optional[MainWindow] = None

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        settings = Gtk.Settings.get_default()
        if settings is not None:          # also covers any window that has no own header bar
            settings.set_property("gtk-decoration-layout", DECORATION)
        prov = Gtk.CssProvider()
        try:
            prov.load_from_data(CSS)
        except TypeError:
            prov.load_from_data(CSS, len(CSS))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def do_activate(self) -> None:
        win = self.props.active_window or MainWindow(self, *self._args)
        self.win = win
        win.present()


def run(env: Env, runner: Runner, demo: bool = False, dry_run: bool = False,
        report_dir: Optional[str] = None) -> int:
    return App(env, runner, demo, dry_run, report_dir).run([sys.argv[0]])
