"""GTK4 user interface. All real work happens in the backend modules."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Set, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import __version__, drives as drives_mod, erased_registry as erased  # noqa: E402,F401
from . import batch as batch_mod  # noqa: E402
from .batch import (CANCELLED, CONFLICT, COVERED, OK, BatchItem, BatchRunner, DriveInUse,  # noqa: E402
                    JobManager, JobResult, Plan, is_hw_erase, plan)
from .demo import DemoJob  # noqa: E402
from . import eraser  # noqa: E402
from .eraser import Job, Options, unfreeze  # noqa: E402
from .model import Drive, Method, human_size, human_time  # noqa: E402
from . import certificate, certsave, portal, reports, volumes  # noqa: E402
from . import demo as demo_mod  # noqa: E402
from .protect import Env  # noqa: E402
from .protect import Mount as ProtectMount  # noqa: E402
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

CertEntry = Tuple[Optional[Drive], Optional[Drive], dict]   # (drive for the dialog, drive for the data, report)
BUSY_CHIP = {"erasing": ("ERASING", "chip-warn"), "queued": ("QUEUED", "chip-mute")}
CERTIFIABLE = ("proven-empty", "verified", "unverified")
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
                       + (" (DEMO: nothing was really erased)" if e.demo else "")
                       + (" \u2013 from an earlier run of this app" if e.earlier_run else ""))
    return c


def erased_lines(e: "erased.Entry") -> List[str]:
    lines = [f"When: {e.time_text}", f"Method: {e.method_label or 'unknown'}",
             f"Result: {e.headline}" + ("" if e.verified else " (erased, not verified)")]
    if e.report_file:
        lines.append(f"Report: {e.report_file}")
    if e.demo:
        lines.insert(0, "DEMO: nothing was really erased; this only shows how the information looks.")
    if e.earlier_run:
        lines.insert(0, "From an earlier run of this app (saved report); the drive still looks erased.")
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
                 erased_before: Optional[Dict[str, "erased.Entry"]] = None,
                 unavailable: Optional[List[Tuple[BatchItem, str]]] = None):
        super().__init__(title="Confirm erase")
        self.on_confirm = on_confirm
        n = len(the_plan.items)
        root = self._setup(parent, "Confirm erase", 860)
        head = f"Erase these {n} drives?" if n != 1 else "Erase this drive?"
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
        if unavailable:
            root.append(box_with("warn", "Not available: already being erased by another job",
                                 [f"{it.path} ({it.drive.title}): {why}" for it, why in unavailable]))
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
        root.append(label(f"ALL DATA ON THESE {n} DRIVES WILL BE DESTROYED. This cannot be undone."
                          if n != 1 else "ALL DATA ON THIS DRIVE WILL BE DESTROYED. This cannot be undone.",
                          "row-title"))
        if n >= 2:
            row = hbox(8)
            row.append(label(f"Type the number of drives ({n}) to confirm:", wrap=False))
            self.entry = Gtk.Entry(width_chars=4, max_length=4)
            self.entry.connect("changed", lambda *_: self._update_go())
            row.append(self.entry)
            root.append(row)
            self._need = str(n)
        self._buttons(root, f"Erase {n} drives" if n != 1 else "Erase drive")


# -- one card on the progress page ----------------------------------------------------------------
class JobCard:
    STAGE_ROWS = [("prepare", "Safety checks"), ("snapshot", "Record fingerprint of the old data"),
                  ("erase", "Erase"), ("zero", "Zero-fill pass"), ("verify", "Verify by reading every sector")]

    def __init__(self, item: BatchItem, opts: Options, single: bool, on_cancel: Callable[["JobCard"], None],
                 on_save: Optional[Callable[["JobCard"], None]] = None):
        d, m = item.drive, item.method
        self.item = item
        self.on_save = on_save
        self.result: Optional[JobResult] = None
        self.save_btn: Optional[Gtk.Button] = None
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
        self.result = res
        if self.stage_lbl is not None:
            self.stage_lbl.set_text("Finished" if res.status == OK else
                                    "Cancelled" if res.status == CANCELLED else "Failed")
        exp = Gtk.Expander(label="Result details")
        body = vbox(8)
        body.set_margin_top(6)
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
        self.box.append(exp)
        if res.report is not None and res.report.get("level") in CERTIFIABLE and self.on_save is not None:
            self.save_btn = Gtk.Button(label="Save certificate\u2026")
            self.save_btn.set_halign(Gtk.Align.START)
            self.save_btn.connect("clicked", lambda *_: self.on_save(self))
            self.box.append(self.save_btn)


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
        self._syncing = False
        self._filling = False
        self._method_list: List[Method] = []
        self.manager = JobManager()                   # every batch of this session
        self.busy: Dict[str, str] = {}                # path -> 'erasing' | 'queued' (snapshot)
        self.busy_chips: Dict[str, Gtk.Label] = {}
        self.state_chips: Dict[str, Gtk.Label] = {}
        self.cards: Dict[Tuple[int, str], JobCard] = {}
        self.sections: Dict[int, "BatchSection"] = {}
        self.unfreeze_btn: Optional[Gtk.Button] = None
        self.erase_btn: Optional[Gtk.Button] = None
        self._plock = threading.Lock()
        self._pending: Dict[Tuple[int, str], Tuple[str, Optional[float], str]] = {}
        self._pending_done: Dict[Tuple[int, str], JobResult] = {}
        self._pending_log: List[str] = []
        self._log_state: Dict[Tuple[int, str], Tuple[str, float]] = {}
        self._flush_id = 0
        self.last_message = ""
        self.last_cert_result: Optional[Tuple[Optional[List[Tuple[str, str]]], str]] = None
        # tests may replace the location check (fake mount layout); None = the real one
        self.cert_location_check: Optional[Callable[[str], Optional[str]]] = None
        # volumes for the 'This PC' fallback picker / safely remove: the real system, or demo fakes
        self.vol_runner: Runner = runner if demo else Runner()
        self.mnt_base = demo_mod.media_root(env) if demo else "/mnt"
        self.last_info_dialog: Optional["InfoDialog"] = None
        self.session_report_files: Set[str] = set()
        self.earlier: List["reports.SavedReport"] = []
        self.earlier_loading = False
        self._choosing = False                          # a file chooser / picker is open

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
        self.stack.add_titled(self._build_list_page(), "list", "Drives")
        self.jobs_page = self._build_jobs_page()
        self.stack.add_titled(self.jobs_page, "jobs", "Jobs")
        self.stack.set_visible_child_name("list")
        self.switcher = Gtk.StackSwitcher(stack=self.stack)
        self.header.set_title_widget(self.switcher)
        self.header.pack_end(self._build_erase_menu())

        self.connect("close-request", self._on_close)
        # reports of earlier runs (this boot): Jobs view + the session's erased info
        self.load_earlier(restore=True)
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

    @property
    def _job_running(self) -> bool:
        """Any job of any batch still running or queued."""
        return self.manager.any_active()

    def _poll(self) -> bool:
        # keeps running while jobs run: drives that are being erased are simply not probed
        if (self.stack.get_visible_child_name() == "list"
                and not self._scanning and not self._has_modal()):
            self.refresh(force=False)
        return True

    def _has_modal(self) -> bool:
        return any(w is not self and isinstance(w, Gtk.Window) and w.get_modal() and w.get_visible()
                   for w in Gtk.Window.list_toplevels())

    def refresh(self, force: bool = False) -> None:
        if self._scanning:
            return
        self._scanning = True
        if force:
            self.status_lbl.set_text("Scanning drives...")

        def work() -> None:
            # Never overlap a job's safety-check stage: that stage unmounts / stops md / removes dm
            # devices, and a refresh opening those devices (lsblk, hdparm, nvme) at that moment can
            # make the release fail with "device busy". Jobs take the same lock for that stage.
            lock = eraser.PREPARE_LOCK
            if force:
                while not lock.acquire(timeout=1.0):
                    pass                                # a job's safety check is running; wait for it
            elif not lock.acquire(blocking=False):
                GLib.idle_add(self._scan_skipped)       # try again at the next poll
                return
            try:
                busy = batch_mod.busy_paths()           # read under the lock: no job can start meanwhile
                ds = drives_mod.discover(self.env, self.runner, skip_probe=busy)
                busy = drives_mod.expand_skip(ds, busy)  # + namespaces sharing a busy NVMe controller
                err = ""
            except Exception as e:                     # noqa: BLE001
                ds, err, busy = [], f"{e}", set()
                log.exception("discover failed")
            finally:
                lock.release()
            GLib.idle_add(self._set_drives, ds, err, force, busy)

        threading.Thread(target=work, daemon=True).start()

    def _scan_skipped(self) -> bool:
        self._scanning = False
        return False

    # -- per-drive method choice and check boxes ------------------------------------------
    def effective_method(self, d: Drive) -> Optional[Method]:
        if d.path in self.method_choice:
            mid = self.method_choice[d.path]
            return next((m for m in d.methods if m.id == mid), None) if mid else None
        return d.recommended

    def checkable(self, d: Drive) -> Tuple[bool, str]:
        if d.path in self.busy:
            return False, ("Being erased by a running job (see Jobs)." if self.busy[d.path] == "erasing"
                           else "Queued in a running batch (see Jobs).")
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

    def _set_drives(self, ds: List[Drive], err: str, force: bool, skipped: Optional[Set[str]] = None) -> bool:
        self._scanning = False
        if err:
            self.status_lbl.set_text(f"Could not list drives: {err}")
            return False
        if skipped:
            # drives that a job is erasing were not probed: keep the last known entry for them
            old = {d.path: d for d in self.drives}
            ds = [old.get(d.path, d) if d.path in skipped else d for d in ds]
        self.busy = batch_mod.in_use()
        self.erased = {}
        for d in ds:
            if d.path in self.busy:
                continue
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
        self.erased_chips, self.busy_chips, self.state_chips = {}, {}, {}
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
        n_ready = sum(1 for d in ds if d.state == "ready" and d.path not in self.busy)
        txt = f"{len(ds)} drive(s) found, {n_ready} ready to erase" if ds else "No drives found."
        if self.busy:
            txt += f", {len(self.busy)} being erased"
        self.status_lbl.set_text(txt + (f"  \u2014  {self.last_message}" if self.last_message else ""))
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
        bc = chip("", "chip-warn")
        bc.set_visible(False)
        self.busy_chips[d.path] = bc
        self.state_chips[d.path] = c
        box.append(bc)
        box.append(c)
        r.set_child(box)
        self._apply_busy_chip(d.path)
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
        text = (f"Erase {n} selected drive{'s' if n != 1 else ''}\u2026" if n else "Erase selected drives\u2026")
        self.batch_btn.set_label(text)
        self.batch_btn.set_sensitive(n >= 1)
        if hasattr(self, "menu_erase_sel"):
            self.menu_erase_sel.set_label(text)
            self.menu_erase_sel.set_sensitive(n >= 1)
            nready = len(self._ready_items(include_busy=False))
            self.menu_erase_all.set_label(f"Erase all ready drives ({nready})\u2026")
            self.menu_erase_all.set_sensitive(nready >= 1)

    # -- jobs <-> list: ERASING / QUEUED state, updated in place (no list rebuild) -----------------
    def _apply_busy_chip(self, path: str) -> None:
        bc = self.busy_chips.get(path)
        if bc is None:
            return
        st = self.busy.get(path)
        sc = self.state_chips.get(path)
        if sc is not None:
            sc.set_visible(st is None)          # "READY" next to "ERASING" would be confusing
        if st is None:
            bc.set_visible(False)
            return
        text, css = BUSY_CHIP[st]
        bc.set_text(text)
        for c in ("chip-warn", "chip-mute"):
            bc.remove_css_class(c)
        bc.add_css_class(css)
        bc.set_tooltip_text("Part of a running batch; see Jobs.")
        bc.set_visible(True)

    def _sync_busy(self) -> None:
        new = batch_mod.in_use()
        if new == self.busy:
            return
        changed = set(new) ^ set(self.busy) | {p for p in new if self.busy.get(p) != new[p]}
        self.busy = new
        for p in changed:
            self._apply_busy_chip(p)
            d = drives_mod.find(self.drives, p)
            if d is not None:
                self._update_checkable(d)
        if self.selected is not None and self.selected.path in changed:
            self._show_detail(self.selected)
        if self.unfreeze_btn is not None:
            self.unfreeze_btn.set_sensitive(not self._job_running)
        self._update_batch_btn()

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
        self.erase_btn = None
        self.unfreeze_btn = None
        if d.path in self.busy:
            b = box_with("warn", "This drive is being erased right now" if self.busy[d.path] == "erasing"
                         else "This drive is queued in a running batch",
                         ["Progress, cancel and the result are on the Jobs page. It cannot be started again "
                          "until that job has finished."])
            jb = Gtk.Button(label="Show jobs")
            jb.set_halign(Gtk.Align.START)
            jb.connect("clicked", lambda *_: self.stack.set_visible_child_name("jobs"))
            b.append(jb)
            self.detail.append(b)
            return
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
            btn.set_tooltip_text("Not possible while any erase is running: the PC would be suspended.")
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
        self.erase_btn.set_sensitive(m is not None and d.path not in self.busy)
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
    def _ordered_drives(self) -> List[Drive]:
        return [d for _g, _t, ms in drives_mod.grouped(self.drives) for d in ms]

    def _ready_items(self, include_busy: bool = True) -> List[BatchItem]:
        return [BatchItem(d, self.effective_method(d)) for d in self._ordered_drives()
                if d.state == "ready" and self.effective_method(d) is not None
                and (include_busy or d.path not in self.busy)]

    def _on_erase_clicked(self) -> None:
        d, m = self.selected, self._current_method()
        if d is None or m is None or d.protected or d.path in self.busy:
            return
        self._confirm_and_start([BatchItem(d, m)], single_button=True)

    def _on_batch_clicked(self) -> None:
        items = [BatchItem(d, self.effective_method(d)) for d in self._ordered_drives()
                 if d.path in self.checked and self.checkable(d)[0]]
        if items:
            self._confirm_and_start(items)

    def _on_erase_all_ready(self) -> None:
        items = self._ready_items()
        if items:
            self._confirm_and_start(items)

    def _confirm_and_start(self, items: List[BatchItem], single_button: bool = False) -> None:
        """Every erase (single drive, ticked drives, all ready drives) goes through here; it may run
        while other batches are running. Drives already in a running/queued job are listed as
        unavailable and left out."""
        opts = self.options()
        mp = None if (single_button or self.par_rb.get_active()) else 1
        blocked = batch_mod.blocked_items(items)
        avail = [it for it in items if all(it is not b for b, _w in blocked)]
        if not avail:
            self._message("Nothing to start: " + "; ".join(f"{it.path} {why}" for it, why in blocked))
            return
        if len(avail) == 1 and not blocked:
            it = avail[0]
            ConfirmDialog(self, it.drive, it.method, opts, lambda: self._start(plan(avail), opts, mp),
                          self.demo, self.dry_run, erased_before=self.erased.get(it.path)).present()
            return
        p = plan(avail)
        BatchConfirmDialog(self, p, opts, mp is None, lambda: self._start(p, opts, mp),
                           self.demo, self.dry_run, erased_before=dict(self.erased),
                           unavailable=blocked).present()

    def _message(self, text: str) -> None:
        self.last_message = text
        self.status_lbl.set_text(text)
        self.p_msg.set_text(text)

    # ---------------------------------------------------------------- Erase menu (header bar)
    def _build_erase_menu(self) -> Gtk.Widget:
        self.erase_menu = Gtk.MenuButton(label="Erase")
        self.erase_menu.set_tooltip_text("Start new erases at any time, also while others are running")
        pop = Gtk.Popover()
        box = vbox(2)
        pad(box, 6)

        def item(text: str, fn: Callable[[], None]) -> Gtk.Button:
            b = Gtk.Button(label=text)
            b.add_css_class("flat")
            b.get_child().set_xalign(0) if isinstance(b.get_child(), Gtk.Label) else None

            def go(*_a) -> None:
                pop.popdown()
                fn()
            b.connect("clicked", go)
            box.append(b)
            return b

        self.menu_erase_sel = item("Erase selected drives…", self._on_batch_clicked)
        self.menu_erase_all = item("Erase all ready drives…", self._on_erase_all_ready)
        box.append(Gtk.Separator())
        self.menu_select_ready = item("Select all ready", lambda: self._select_ready(None))
        self.menu_select_none = item("Select none", self._select_none)
        box.append(Gtk.Separator())
        self.menu_show_jobs = item("Show jobs", lambda: self.stack.set_visible_child_name("jobs"))
        pop.set_child(box)
        self.erase_menu.set_popover(pop)
        self.erase_popover = pop
        pop.connect("show", lambda *_: self._update_batch_btn())
        return self.erase_menu

    # ---------------------------------------------------------------- Jobs page
    def _build_jobs_page(self) -> Gtk.Widget:
        page = vbox(10)
        pad(page, 20)
        head = hbox(12)
        t = label("Erase jobs of this session", "title-big", wrap=False)
        t.set_hexpand(True)
        head.append(t)
        self.jobs_count = label("", "row-title", wrap=False)
        head.append(self.jobs_count)
        self.clear_btn = Gtk.Button(label="Clear finished")
        self.clear_btn.connect("clicked", lambda *_: self._clear_finished())
        head.append(self.clear_btn)
        page.append(head)
        self.p_warn = box_with("warn", "Do not power off, unplug or close this window while erases run", [
            "Interrupting a hardware erase can leave the drive in an undefined state. You can keep using the "
            "Drives page and start more erases meanwhile."])
        page.append(self.p_warn)
        self.p_note = label("", "text-warn")
        self.p_note.set_visible(False)
        page.append(self.p_note)
        sc = Gtk.ScrolledWindow(vexpand=True)
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.jobs_box = vbox(18)
        self.jobs_empty = label("No erase has been started yet. Pick drives on the Drives page.", "sub")
        self.jobs_box.append(self.jobs_empty)
        # finished erases of earlier runs of the app (their reports are still on disk)
        self.earlier_exp = Gtk.Expander(label="Earlier erases (from saved reports)")
        self.earlier_box = vbox(6)
        self.earlier_box.set_margin_top(6)
        self.earlier_exp.set_child(self.earlier_box)
        self.jobs_box.append(self.earlier_exp)
        sc.set_child(self.jobs_box)
        page.append(sc)
        self.p_msg = label("", "sub")
        page.append(self.p_msg)
        exp = Gtk.Expander(label="Details")
        self.p_log = Gtk.TextView(editable=False, monospace=True)
        lsc = Gtk.ScrolledWindow(min_content_height=110)
        lsc.set_child(self.p_log)
        exp.set_child(lsc)
        page.append(exp)
        self._update_jobs_header()
        return page

    def _update_jobs_header(self) -> None:
        n = self.manager.active_jobs()
        jp = getattr(self, "jobs_page", None)
        page = self.stack.get_page(jp) if jp is not None else None
        if page is not None:
            page.set_title(f"Jobs ({n} running)" if n else "Jobs")
        self.jobs_count.set_text(f"{n} running" if n else "nothing running")
        self.p_warn.set_visible(n > 0)
        self.clear_btn.set_sensitive(any(c.finished for c in self.cards.values())
                                     or any(not br.running for br in self.manager.batches))

    def _start(self, p: Plan, opts: Options, max_parallel: Optional[int]) -> None:
        br = BatchRunner(p, opts, self.env, self.runner, job_cls=DemoJob if self.demo else Job,
                         report_dir=self.report_dir, max_parallel=max_parallel, demo=self.demo)
        br._progress_cb = lambda path, st, fr, msg: self._progress_cb(br.number, path, st, fr, msg)
        br._done_cb = lambda path, res: self._job_done_cb(br.number, path, res)
        br._finished_cb = lambda b: GLib.idle_add(self._finish_batch, b)
        try:
            self.manager.start(br)      # claims the drives; refused if one is already being erased
        except DriveInUse as e:
            self._message(f"Not started: {e}. Nothing was changed; refresh and try again.")
            return
        self.checked.difference_update({it.path for it in p.items})
        self._sync_checks()
        sec = BatchSection(self, br, opts)
        self.sections[br.number] = sec
        if self.jobs_empty.get_parent() is not None:
            self.jobs_box.remove(self.jobs_empty)
        self.jobs_box.prepend(sec.box)                # newest on top
        self._sync_busy()
        self._update_jobs_header()
        self.stack.set_visible_child_name("jobs")
        if not self._flush_id:
            self._flush_id = GLib.timeout_add(150, self._flush)

    # progress callbacks come from worker threads: only store, render in _flush on the main loop
    def _progress_cb(self, num: int, path: str, stage: str, frac: Optional[float], msg: str) -> None:
        now = time.monotonic()
        key = (num, path)
        with self._plock:
            self._pending[key] = (stage, frac, msg)
            last_stage, last_t = self._log_state.get(key, ("", 0.0))
            if msg and (stage != last_stage or now - last_t > 5):
                self._log_state[key] = (stage, now)
                self._pending_log.append(f"[{time.strftime('%H:%M:%S')}] #{num} {path}: {msg}")

    def _job_done_cb(self, num: int, path: str, res: JobResult) -> None:
        with self._plock:
            self._pending_done[(num, path)] = res
            what = res.report["headline"] if res.report else (res.error or res.status)
            self._pending_log.append(f"[{time.strftime('%H:%M:%S')}] #{num} {path}: finished: {what}")

    def _flush(self) -> bool:
        with self._plock:
            pending, self._pending = self._pending, {}
            done, self._pending_done = self._pending_done, {}
            logs, self._pending_log = self._pending_log, []
        for key, (stage, frac, msg) in pending.items():
            card = self.cards.get(key)
            if card is not None:
                card.update(stage, frac, msg)
        for key, res in done.items():
            card = self.cards.get(key)
            if card is not None:
                card.done(res)
        for sec in self.sections.values():
            sec.tick()
        if logs:
            buf = self.p_log.get_buffer()
            buf.insert(buf.get_end_iter(), "\n".join(logs) + "\n")
        self._sync_busy()
        self._update_jobs_header()
        if not self.manager.any_active():
            self._flush_id = 0
            return False
        return True

    def _on_close(self, *_a) -> bool:
        if self._job_running:
            self._message("An erase is running. Please wait until every job has finished before closing.")
            return True
        return False

    # ---------------------------------------------------------------- earlier erases (saved reports)
    def load_earlier(self, restore: bool = False) -> None:
        """Scan the report folders off the main thread (slow media, many files), then show them."""
        if self.earlier_loading:
            return
        self.earlier_loading = True
        dirs, demo, exclude = eraser.report_dirs(self.report_dir), self.demo, set(self.session_report_files)

        def work() -> None:
            n = 0
            try:
                found = reports.scan(dirs, demo=demo, exclude=exclude)
            except Exception:                           # noqa: BLE001 - a bad folder must not stop the app
                log.exception("scanning saved reports failed")
                found = []
            if restore:
                try:
                    n = reports.restore_erased(found, since=reports.boot_time())
                except Exception:                       # noqa: BLE001
                    log.exception("restoring the erased info failed")
            GLib.idle_add(done, found, n)

        def done(found: List["reports.SavedReport"], n: int) -> bool:
            self.earlier = found
            self.earlier_loading = False
            self._render_earlier()
            if n:
                log.info("restored the erased info of %d drive(s) from saved reports", n)
                self.refresh(force=True)                # show their ERASED chips
            return False
        threading.Thread(target=work, daemon=True).start()

    def _render_earlier(self) -> None:
        clear(self.earlier_box)
        self.earlier_checks: Dict[str, Gtk.CheckButton] = {}
        self.earlier_rows: Dict[str, Gtk.Widget] = {}
        n = len(self.earlier)
        self.earlier_exp.set_label(f"Earlier erases (from saved reports): {n}")
        top = hbox(8)
        dirs = [d for d in eraser.report_dirs(self.report_dir) if os.path.isdir(d)]
        info = label("Finished erases of earlier runs of this app, read from the report folders ("
                     + ", ".join(dirs) + "). Their certificates can still be saved.", "sub")
        info.set_hexpand(True)
        top.append(info)
        self.earlier_reload_btn = Gtk.Button(label="Reload")
        self.earlier_reload_btn.connect("clicked", lambda *_: self.load_earlier())
        top.append(self.earlier_reload_btn)
        self.earlier_save_btn = Gtk.Button(label="Save selected certificates\u2026")
        self.earlier_save_btn.connect("clicked", lambda *_: self._save_earlier(
            [sr for sr in self.earlier if sr.file in self.earlier_checks and self.earlier_checks[sr.file].get_active()]))
        top.append(self.earlier_save_btn)
        self.earlier_box.append(top)
        if not self.earlier:
            self.earlier_box.append(label("None found.", "sub"))
        for sr in self.earlier:
            row = hbox(10)
            row.set_margin_start(4)
            cb = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            cb.set_sensitive(sr.certifiable)
            cb.set_tooltip_text("Include in 'Save selected certificates'" if sr.certifiable
                                else "No certificate: the erase did not succeed")
            self.earlier_checks[sr.file] = cb
            row.append(cb)
            style = LEVEL_STYLE.get(sr.level, "warn")
            t = vbox(2)
            t.set_hexpand(True)
            t.append(label(ICON[style] + sr.title, f"text-{style}", wrap=False))
            t.append(label(f"serial {sr.drive.get('serial') or 'n/a'}  \u00b7  {sr.report.get('headline', '')}  "
                           f"\u00b7  finished {sr.finished.astimezone().strftime('%Y-%m-%d %H:%M')}"
                           + ("  \u00b7  DEMO" if sr.report.get("demo") else ""), "sub"))
            row.append(t)
            if sr.certifiable:
                b = Gtk.Button(label="Save certificate\u2026", valign=Gtk.Align.CENTER)
                b.connect("clicked", lambda *_a, sr=sr: self._save_earlier([sr]))
                row.append(b)
            self.earlier_box.append(row)
            self.earlier_rows[sr.file] = row

    def _save_earlier(self, items: List["reports.SavedReport"]) -> None:
        items = [sr for sr in items if sr.certifiable]
        if not items:
            self._message("Tick at least one earlier erase that succeeded.")
            return
        entries: List[CertEntry] = [(reports.drive_from_report(sr.report), None, sr.report) for sr in items]
        self._save_entries(entries, "certificates_earlier_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))

    def _finish_batch(self, br: BatchRunner) -> bool:
        for it in br.plan.items:                       # live results are not "earlier erases"
            rep = br.result_for(it).report
            if rep and rep.get("report_file"):
                self.session_report_files.add(rep["report_file"])
        if self._flush_id and not self.manager.any_active():
            GLib.source_remove(self._flush_id)
            self._flush_id = 0
        self._flush()
        sec = self.sections.get(br.number)
        if sec is not None:
            sec.finish()
        head = (br.summary or {}).get("headline", "finished")
        if self.demo:
            head = "DEMO, nothing was erased"
        self._message(f"Batch #{br.number} finished: {head}")
        self._update_jobs_header()
        self.refresh(force=True)          # the list shows the new "ERASED" info right away
        return False

    def _clear_finished(self) -> None:
        for key in [k for k, c in self.cards.items() if c.finished]:
            card = self.cards.pop(key)
            parent = card.box.get_parent()
            if parent is not None:
                parent.remove(card.box)
        for br in self.manager.clear_finished():
            sec = self.sections.pop(br.number, None)
            if sec is not None and sec.box.get_parent() is not None:
                self.jobs_box.remove(sec.box)
        if not self.sections and self.jobs_empty.get_parent() is None:
            self.jobs_box.prepend(self.jobs_empty)
        self.p_note.set_visible(False)
        self._update_jobs_header()

    # ---------------------------------------------------------------- certificates (filled in below)
    def _on_save_card(self, card: JobCard) -> None:
        sec = next((s for s in self.sections.values() if card in s.cards.values()), None)
        if sec is not None:
            self._save_certificates(sec.br, [card.item])

    def _save_certificates(self, br: BatchRunner, items: List[BatchItem]) -> None:
        entries: List[CertEntry] = []
        for it in items:
            r = br.result_for(it)
            if r.report is not None and r.report.get("level") in CERTIFIABLE:
                entries.append((it.drive, it.drive, r.report))
        self._save_entries(entries, f"certificates_batch{br.number}_{br.started.strftime('%Y%m%dT%H%M%SZ')}")

    def _save_entries(self, entries: List["CertEntry"], combined_name: str) -> None:
        """Operator dialog (once) -> choose a folder (Nautilus via the portal, or the built-in
        'This PC' picker) -> validate -> render + write off the main thread -> verified paths +
        'Safely remove'."""
        missing = certificate.available()
        if missing:
            self._message(missing)
            return
        if not entries:
            self._message("No certificate: only verified or completed erases get one.")
            return
        if self._choosing:
            self._message("A file chooser is already open; finish or close it first.")
            return

        def on_ok(op: Dict[str, str], tags: Dict[str, str]) -> None:
            self._choose_folder(lambda folder, ctx: self._write_certificates(
                folder, entries, op, tags, combined_name, ctx))

        OperatorDialog(self, [e[0] for e in entries], on_ok).present()

    def _mounted_now(self) -> Set[str]:
        try:
            return {v.path for d in volumes.list_volumes(self.vol_runner) for v in d.volumes if v.mounted}
        except Exception:                               # noqa: BLE001
            return set()

    def _choose_folder(self, callback: Callable[[str, dict], None]) -> None:
        """The desktop's file chooser (Nautilus on the rescue ISO: "Other Locations" lists every drive
        and mounts it on a click), shown by a helper running as the desktop user; if that is not
        possible, the built-in 'This PC' picker."""
        if self._choosing:
            return
        self._choosing = True
        ctx: dict = {"before": set()}                   # to tell later what was mounted for this save
        use_portal = portal.usable()
        if use_portal:
            self._message("Opening the file chooser\u2026 (Other Locations lists every drive; a click opens it)")

        def picker() -> None:
            pk = VolumePicker(self, lambda folder: callback(folder, ctx),
                              on_closed=lambda: setattr(self, "_choosing", False))
            pk.present()

        def work() -> None:
            ctx["before"] = self._mounted_now()        # lsblk: not on the main thread
            res = portal.pick_folder("Choose a folder on a USB stick or another drive for the certificates") \
                if use_portal else {"error": "no portal"}
            GLib.idle_add(done, res)

        def done(res: dict) -> bool:
            if res.get("path"):
                self._choosing = False
                callback(res["path"], ctx)
            elif res.get("cancelled"):
                self._choosing = False
                self._message("No folder chosen; nothing was saved.")
            else:
                if use_portal:
                    log.info("portal file chooser not usable (%s); using the built-in picker", res.get("error"))
                picker()
            return False
        threading.Thread(target=work, daemon=True).start()

    def _blocked_disks(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for d in self.drives:
            if d.path in self.busy:
                out[d.kname] = "is being erased right now"
            elif erased.was_erased(d) is not None:
                out[d.kname] = "was erased in this session (saving there would put data back on it)"
            elif d.protected:
                out[d.kname] = f"is a protected system / boot medium ({d.protected[0]})"
        return out

    def check_cert_location(self, folder: str) -> Optional[str]:
        if self.demo and demo_mod.is_demo_media(self.env, folder):
            return certsave.check_location(folder, demo_mod.demo_mountinfo(self.env),
                                           allowed_prefixes=(demo_mod.media_root(self.env) + "/",),
                                           allowed_exact=())
        blocked = self._blocked_disks()

        def disks_of(m: certsave.MountEntry) -> Set[str]:
            return self.env.mount_disks(ProtectMount(m.mountpoint, m.fstype, m.source, m.major, m.minor))
        return certsave.check_location(folder, disks_of=disks_of, blocked=blocked)

    def _location_check(self) -> Callable[[str], Optional[str]]:
        return self.cert_location_check or self.check_cert_location

    def _write_certificates(self, folder: str, entries: List["CertEntry"], op: Dict[str, str],
                            tags: Dict[str, str], combined_name: str, ctx: Optional[dict] = None) -> None:
        ctx = ctx or {"before": set()}
        err = self._location_check()(folder)            # the final gate, whatever chose the folder
        if err:
            self._cert_done(None, err, None, False)
            return
        self._message("Saving certificates…")
        demo = self.demo

        def work() -> None:
            try:
                layout = certificate.load_layout()
                saved: List[Tuple[str, str]] = []
                all_entries = []
                for drv, cert_drive, rep in entries:
                    key = drv.path if drv is not None else rep.get("drive", {}).get("path", "")
                    data = certificate.build_certificate_data(rep, cert_drive, {**op, "asset_tag": tags.get(key, "")},
                                                              demo=demo or bool(rep.get("demo")))
                    record = certificate.canonical_json(data)

                    def files(stem: str, data=data, record=record):
                        integ = certificate.integrity_for(data, stem + ".json")
                        all_entries.append((data, integ))
                        return [(".pdf", certificate.render_pdf_bytes([(data, integ)], layout)), (".json", record)]
                    saved += certsave.write_files(folder, certificate.file_base(data), files, exts=(".pdf", ".json"))
                if len(all_entries) > 1:
                    saved += certsave.write_files(folder, combined_name,
                                                  [(".pdf", certificate.render_pdf_bytes(all_entries, layout))])
                vol = None
                try:
                    vol = volumes.volume_for_folder(volumes.list_volumes(self.vol_runner), folder)
                except Exception:                       # noqa: BLE001
                    pass
                here = vol is not None and (vol.path not in ctx["before"] or vol.mounted_by_us)
                GLib.idle_add(self._cert_done, saved, "", vol, here)
            except Exception as e:                      # noqa: BLE001
                log.exception("saving certificates failed")
                GLib.idle_add(self._cert_done, None, f"Saving failed: {e}", None, False)

        threading.Thread(target=work, daemon=True).start()

    def _cert_done(self, saved: Optional[List[Tuple[str, str]]], err: str,
                   vol: Optional["volumes.Volume"], mounted_here: bool) -> bool:
        self.last_cert_result = (saved, err)
        if err:
            self._message(err)
            InfoDialog(self, "Certificate not saved", [err, certsave.MOUNT_HINT], "bad").present()
            return False
        lines = [f"{p}  (SHA-256 {h[:12]}…)" for p, h in saved]
        self._message(f"{len(saved)} file(s) saved and verified in {os.path.dirname(saved[0][0])}")
        dlg = InfoDialog(self, "Certificates saved and verified",
                         lines + ["Every file was read back after writing and matches what was written (SHA-256)."],
                         "ok")
        if vol is not None:
            dlg.add_safely_remove(self, vol, mounted_here)
        self.last_info_dialog = dlg
        dlg.present()
        return False


class OperatorDialog(Gtk.Window):
    """Who did the erase, for whom; remembered in RAM for this session only."""

    TEXTS = [("name", "Operator name"), ("organisation", "Organisation"),
             ("customer_reference", "Customer / order reference"), ("location", "Location"),
             ("witness", "Witness (optional)"), ("note", "Note")]

    def __init__(self, parent: Gtk.Window, drives: List[Drive], on_ok: Callable[[Dict[str, str], Dict[str, str]], None]):
        super().__init__(title="Certificate details")
        self.set_titlebar(close_only_headerbar("Certificate details"))
        self.set_modal(True)
        self.set_transient_for(parent)
        self.set_default_size(620, -1)
        self.on_ok = on_ok
        self.drives = drives
        root = vbox(10)
        pad(root, 18)
        self.set_child(root)
        root.append(label("These details are printed on the certificate" + ("s" if len(drives) > 1 else "")
                          + ". They are not checked by the tool and are kept in memory for this session only.", "sub"))
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        self.entries: Dict[str, Gtk.Entry] = {}
        for i, (key, text) in enumerate(self.TEXTS):
            grid.attach(label(text, "sub", wrap=False), 0, i, 1, 1)
            e = Gtk.Entry(hexpand=True)
            e.set_text(certificate.OPERATOR_DEFAULTS.get(key, ""))
            grid.attach(e, 1, i, 1, 1)
            self.entries[key] = e
        root.append(grid)
        root.append(label("Asset tag / inventory number per drive", "row-title"))
        ag = Gtk.Grid(column_spacing=12, row_spacing=6)
        self.asset_entries: Dict[str, Gtk.Entry] = {}
        for i, d in enumerate(drives):
            ag.attach(label(f"{d.path}  ·  {d.title}  ·  serial {d.serial or 'n/a'}", "sub", wrap=False), 0, i, 1, 1)
            e = Gtk.Entry(hexpand=True)
            e.set_text(certificate.ASSET_TAGS.get(erased.key_for(d), ""))
            ag.attach(e, 1, i, 1, 1)
            self.asset_entries[d.path] = e
        sc = Gtk.ScrolledWindow()
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sc.set_propagate_natural_height(True)
        sc.set_max_content_height(180)
        sc.set_child(ag)
        root.append(sc)
        root.append(box_with("warn", "Where to save", [
            "Choose a folder on a USB stick or another drive. The rescue system's own folders are in RAM and "
            "disappear at power-off; they are refused.", certsave.MOUNT_HINT]))
        btns = hbox(8)
        btns.set_halign(Gtk.Align.END)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        self.ok_btn = Gtk.Button(label="Choose folder and save…")
        self.ok_btn.add_css_class("suggested-action")
        self.ok_btn.connect("clicked", lambda *_: self._ok())
        btns.append(cancel)
        btns.append(self.ok_btn)
        root.append(btns)

    def _ok(self) -> None:
        op = {k: e.get_text().strip() for k, e in self.entries.items()}
        certificate.OPERATOR_DEFAULTS.update(op)
        tags = {}
        for d in self.drives:
            t = self.asset_entries[d.path].get_text().strip()
            tags[d.path] = t
            certificate.ASSET_TAGS[erased.key_for(d)] = t
        self.close()
        self.on_ok(op, tags)


class VolumePicker(Gtk.Window):
    """Fallback 'This PC' picker, used only when the desktop's file chooser portal is not reachable:
    every volume of every drive; a click mounts it (udisksctl / mount) and saves into its top folder."""

    def __init__(self, win: "MainWindow", on_pick: Callable[[str], None],
                 on_closed: Optional[Callable[[], None]] = None):
        super().__init__(title="This PC")
        self.on_closed = on_closed
        self.set_titlebar(close_only_headerbar("This PC – where should the certificates go?"))
        self.set_modal(True)
        self.set_transient_for(win)
        self.set_default_size(660, 580)
        self.win, self.on_pick = win, on_pick
        self.rows: Dict[str, Gtk.ListBoxRow] = {}
        self._sig = ""
        self._busy = False
        root = vbox(8)
        pad(root, 14)
        self.set_child(root)
        root.append(label("Click a drive to open it; the certificates are saved in its top folder. Drives that "
                          "cannot be used are greyed out with the reason.", "sub"))
        sc = Gtk.ScrolledWindow(vexpand=True)
        sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.connect("row-activated", lambda _lb, row: self.open_volume(row.volume))
        sc.set_child(self.listbox)
        root.append(sc)
        st = hbox(8)
        self.spinner = Gtk.Spinner()
        st.append(self.spinner)
        self.status = label("Looking for drives…", "sub")
        st.append(self.status)
        root.append(st)
        cancel = Gtk.Button(label="Cancel")
        cancel.set_halign(Gtk.Align.END)
        cancel.connect("clicked", lambda *_: self.close())
        root.append(cancel)
        # mounts done elsewhere (Files app, terminal) show up without reopening anything
        self._timer = GLib.timeout_add_seconds(3, lambda: (self.refresh(), True)[1])
        self.connect("notify::is-active", lambda *_: self.is_active() and self.refresh())
        self.connect("close-request", self._on_close)
        self.refresh()

    def _on_close(self, *_a) -> bool:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self.on_closed is not None:              # picked or cancelled: another save may open one again
            self.on_closed()
            self.on_closed = None
        return False

    def refresh(self) -> None:
        if self._busy:
            return
        blocked = self.win._blocked_disks()
        check = self.win._location_check()

        def work() -> None:
            try:
                disks = volumes.list_volumes(self.win.vol_runner)
                volumes.apply_blocked(disks, blocked, check_mounted=check)
                err = ""
            except Exception as e:                      # noqa: BLE001
                disks, err = [], str(e)
            GLib.idle_add(self._render, disks, err)
        threading.Thread(target=work, daemon=True).start()

    def _render(self, disks: List["volumes.Disk"], err: str) -> bool:
        if err:
            self.status.set_text(f"Could not list drives: {err}")
            return False
        sig = repr([(d.path, [(v.path, v.mountpoints, v.usable, v.reason, v.fsavail) for v in d.volumes])
                    for d in disks])
        if sig == self._sig:
            return False
        self._sig = sig
        row = self.listbox.get_row_at_index(0)
        while row is not None:
            self.listbox.remove(row)
            row = self.listbox.get_row_at_index(0)
        self.rows = {}
        for d in disks:
            if not d.volumes:
                continue
            head = Gtk.ListBoxRow(activatable=False, selectable=False)
            head.volume = None
            hb = hbox(8)
            pad(hb, 6)
            hb.append(label(f"{d.title}  ·  {human_size(d.size)}  ·  {d.transport_label}", "group-title", wrap=False))
            head.set_child(hb)
            self.listbox.append(head)
            for v in d.volumes:
                r = Gtk.ListBoxRow(activatable=v.usable)
                r.volume = v
                b = hbox(10)
                pad(b, 8)
                b.set_margin_start(22)
                t = vbox(2)
                t.set_hexpand(True)
                t.append(label(f"{v.name}  ({v.path})", "row-title", wrap=False))
                t.append(label(v.summary, "sub", wrap=False))
                if v.reason:
                    t.append(label(v.reason, "sub"))
                b.append(t)
                b.append(chip("MOUNTED" if v.mounted else "NOT MOUNTED", "chip-ok" if v.mounted else "chip-mute"))
                r.set_child(b)
                r.set_sensitive(v.usable)
                if v.reason:
                    r.set_tooltip_text(v.reason)
                self.listbox.append(r)
                self.rows[v.path] = r
        if not self._busy:
            self.status.set_text("Plug in a USB stick if it is not listed; it appears here by itself.")
        return False

    def open_volume(self, v: Optional["volumes.Volume"]) -> None:
        if v is None or not v.usable or self._busy:
            return
        if v.mounted:
            self._pick(v.mountpoint)
            return
        self._busy = True
        self.spinner.start()
        self.status.set_text(f"Opening {v.name}…")

        def work() -> None:
            res = volumes.mount(self.win.vol_runner, v, mnt_base=self.win.mnt_base)
            GLib.idle_add(self._opened, v, res)
        threading.Thread(target=work, daemon=True).start()

    def _opened(self, v: "volumes.Volume", res: "volumes.MountResult") -> bool:
        self._busy = False
        self.spinner.stop()
        if not res.ok or res.readonly:
            self.status.set_text(res.message)
            self.status.add_css_class("text-bad")
            self._sig = ""
            self.refresh()
            return False
        self._pick(res.mountpoint)
        return False

    def _pick(self, folder: str) -> None:
        self.close()
        self.on_pick(folder)


class ConfirmUnmount(Gtk.Window):
    def __init__(self, parent: Gtk.Window, vol: "volumes.Volume", on_yes: Callable[[], None]):
        super().__init__(title="Safely remove")
        self.set_titlebar(close_only_headerbar("Safely remove"))
        self.set_modal(True)
        self.set_transient_for(parent)
        root = vbox(10)
        pad(root, 18)
        self.set_child(root)
        root.append(box_with("warn", "You mounted this elsewhere", [
            f"{vol.name} ({vol.path}) was already open before the certificates were saved (in the Files app "
            "or a terminal). Unmount it anyway? Programs that still use it may lose data."]))
        b = hbox(8)
        b.set_halign(Gtk.Align.END)
        no = Gtk.Button(label="Cancel")
        no.connect("clicked", lambda *_: self.close())
        self.yes = Gtk.Button(label="Unmount")
        self.yes.add_css_class("destructive-action")
        self.yes.connect("clicked", lambda *_: (self.close(), on_yes()))
        b.append(no)
        b.append(self.yes)
        root.append(b)
        no.grab_focus()


class InfoDialog(Gtk.Window):
    def __init__(self, parent: Gtk.Window, title: str, lines: List[str], kind: str = "ok"):
        super().__init__(title=title)
        self.set_titlebar(close_only_headerbar(title))
        self.set_modal(True)
        self.set_transient_for(parent)
        self.set_default_size(640, -1)
        root = vbox(10)
        pad(root, 18)
        self.set_child(root)
        b = box_with(kind, title, [])
        for ln in lines:
            b.append(label(ln, selectable=True))
        root.append(b)
        self.extra = vbox(6)
        root.append(self.extra)
        ok = Gtk.Button(label="OK")
        ok.set_halign(Gtk.Align.END)
        ok.connect("clicked", lambda *_: self.close())
        root.append(ok)
        self.root_box = root
        self.remove_btn: Optional[Gtk.Button] = None
        self.remove_msg: Optional[Gtk.Label] = None

    def add_safely_remove(self, win: "MainWindow", vol: "volumes.Volume", mounted_here: bool) -> None:
        """'Safely remove drive': sync + unmount (+ power off a USB disk that was mounted for this save)."""
        self.remove_btn = Gtk.Button(label=f"Safely remove {vol.name}")
        self.remove_btn.set_halign(Gtk.Align.START)
        self.remove_msg = label("", "sub")
        self.mounted_here = mounted_here

        def go() -> None:
            self.remove_btn.set_sensitive(False)
            self.remove_msg.set_text("Writing everything to the drive and unmounting\u2026")

            def work() -> None:
                res = volumes.safely_remove(win.vol_runner, vol, vol.mountpoint, mounted_here=mounted_here)
                GLib.idle_add(done, res)
            threading.Thread(target=work, daemon=True).start()

        def done(res: "volumes.RemoveResult") -> bool:
            self.remove_result = res
            self.remove_msg.set_text(res.message + (" (the drive was switched off)" if res.powered_off else ""))
            self.remove_msg.remove_css_class("sub")
            self.remove_msg.add_css_class("text-ok" if res.ok else "text-bad")
            if not res.ok:
                self.remove_btn.set_sensitive(True)
            return False

        def clicked(*_a) -> None:
            if mounted_here:
                go()
            else:
                self.confirm = ConfirmUnmount(self, vol, go)
                self.confirm.present()
        self.remove_btn.connect("clicked", clicked)
        self.extra.append(self.remove_btn)
        self.extra.append(self.remove_msg)


class BatchSection:
    """One batch on the Jobs page: header, one card per drive, summary when finished."""

    def __init__(self, win: MainWindow, br: BatchRunner, opts: Options):
        self.win, self.br = win, br
        self.box = vbox(8)
        head = hbox(12)
        n = len(br.jobs)
        mode = "at the same time" if br.max_parallel > 1 else "one at a time"
        t = label(f"Batch #{br.number}  ·  started {br.started.astimezone().strftime('%H:%M:%S')}  "
                  f"·  {n} drive{'s' if n != 1 else ''}" + (f" ({mode})" if n > 1 else ""),
                  "row-title", wrap=False)
        t.set_hexpand(True)
        head.append(t)
        self.count = label("", "sub", wrap=False)
        head.append(self.count)
        self.cancel_all_btn = Gtk.Button(label="Cancel all" if n > 1 else "Cancel")
        self.cancel_all_btn.connect("clicked", lambda *_: self.cancel_all())
        head.append(self.cancel_all_btn)
        self.box.append(head)
        self.cards: Dict[str, JobCard] = {}
        for it in br.plan.runs:
            card = JobCard(it, opts, False, self.cancel_one, on_save=win._on_save_card)
            self.cards[it.path] = card
            win.cards[(br.number, it.path)] = card
            self.box.append(card.box)
        if br.plan.covered or br.plan.conflicts:
            self.box.append(box_with("warn", "Not run separately",
                                     [f"{it.path}: {it.note}" for it in br.plan.covered + br.plan.conflicts]))
        self.footer = vbox(6)
        self.box.append(self.footer)
        self.headline: Optional[Gtk.Label] = None
        self.save_all_btn: Optional[Gtk.Button] = None
        self.box.append(Gtk.Separator())
        self.tick()

    def tick(self) -> None:
        br = self.br
        self.count.set_text(f"{len(br.results)} of {len(br.jobs)} finished")
        for path, card in self.cards.items():
            card.pulse()
            card.set_cancellable(br.cancellable(path), is_hw_erase(card.method, br.stages.get(path, "")))
        if not any(br.cancellable(p) for p in self.cards):
            self.cancel_all_btn.set_sensitive(False)
        elif not br.cancel_all_flag.is_set():
            self.cancel_all_btn.set_sensitive(True)

    def cancel_one(self, card: JobCard) -> None:
        if self.br.cancel(card.path):
            card.mark_cancelling()
        else:
            card.msg.set_text("A hardware erase is running inside the drive and cannot be interrupted. "
                              "It will finish on its own.")

    def cancel_all(self) -> None:
        keep = self.br.cancel_all()
        for path, card in self.cards.items():
            if path not in keep and path not in self.br.results:
                card.mark_cancelling()
        self.cancel_all_btn.set_sensitive(False)
        self.cancel_all_btn.set_label("Cancelling...")
        if keep:
            self.win.p_note.set_text(f"Batch #{self.br.number}: still running: " + ", ".join(keep)
                                     + ". A hardware erase cannot be interrupted once it has started; it will "
                                       "finish (and be verified) on its own.")
            self.win.p_note.set_visible(True)

    def finish(self) -> None:
        br = self.br
        self.cancel_all_btn.set_visible(False)
        self.tick()
        s = br.summary or {}
        entries = s.get("drives", [])
        styles = [CATEGORY_STYLE.get(e["category"], "warn") for e in entries]
        worst = "bad" if "bad" in styles else "warn" if "warn" in styles else "ok"
        head = s.get("headline", "Finished")
        if self.win.demo:
            other: Dict[str, int] = {}
            for e in entries:
                if e["category"] != "verified":
                    other[e["category"]] = other.get(e["category"], 0) + 1
            head = f"DEMO: nothing was erased ({len(entries)} drive{'s' if len(entries) != 1 else ''} simulated" \
                + "".join(f", {k} {c}" for c, k in other.items()) + ")"
        elif s.get("dry_run"):
            head = f"DRY RUN, nothing was erased: {head}"
        self.headline = label(ICON[worst] + head, f"text-{worst}")
        self.footer.append(self.headline)
        if br.summary_file:
            self.footer.append(label(f"Batch report saved to: {br.summary_file}", "sub", selectable=True))
        certifiable = [it for it in br.plan.items
                       if br.result_for(it).report is not None
                       and br.result_for(it).report.get("level") in CERTIFIABLE]
        if len(certifiable) > 1:
            self.save_all_btn = Gtk.Button(label=f"Save all certificates ({len(certifiable)})…")
            self.save_all_btn.set_halign(Gtk.Align.START)
            self.save_all_btn.connect("clicked", lambda *_: self.win._save_certificates(br, certifiable))
            self.footer.append(self.save_all_btn)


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
