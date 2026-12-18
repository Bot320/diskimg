"""Erase certificate: data model (pure Python) and PDF rendering (cairo + Pango, imported lazily).

``build_certificate_data(report, drive, operator, host)`` turns a finished job's report into a flat,
documented dict (see ``FIELD_HELP``). ``canonical_json(data)`` is the exact byte string saved as the
machine-readable record next to the PDF; its SHA-256 is printed on the certificate, so any change to
the record is detectable (``sha256sum <file>``). It is not a digital signature.

``render_pdf(data, layout, path)`` draws the certificate with a ``certificate_layout.Layout``; the
design lives entirely in that layout (see the hooks documented there).

Only proven-empty / verified / unverified results get a certificate. Dry-run and demo results get
one with a large "NOT A VALID CERTIFICATE" watermark.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from . import __version__
from .certificate_layout import Block, Layout, default_layout
from .model import Drive, human_size, human_time

CERTIFIABLE = ("proven-empty", "verified", "unverified")
SCHEMA = "drivesanitizer-certificate/1"
OPERATOR_FIELDS = ("name", "organisation", "customer_reference", "asset_tag", "location", "witness", "note")

# Operator details typed in this session: RAM only, never written to disk except into certificates.
OPERATOR_DEFAULTS: Dict[str, str] = {}
ASSET_TAGS: Dict[str, str] = {}          # erased_registry.key_for(drive) -> asset tag

STATEMENT = {
    "proven-empty": "SUCCESSFUL – verified empty",
    "verified": "SUCCESSFUL – verified",
    "unverified": "COMPLETED – not verified",
}
EXPLANATION = {
    "proven-empty": "The drive confirmed the erase and every addressable sector was read back afterwards: "
                    "each one contains only a single repeated byte value. No user data can be present in the "
                    "addressable space.",
    "verified": "The drive confirmed the erase and every addressable sector was read back afterwards. The "
                "content is random-looking (typical after a cryptographic erase); none of the old data blocks "
                "sampled before the erase was found and nothing looks like old data.",
    "unverified": "The erase command completed and the drive confirmed it, but the read-back verification was "
                  "switched off, so the content was not checked by this tool.",
}


class NotCertifiable(Exception):
    """Failed, inconclusive, cancelled or missing results never get a certificate."""


def available() -> str:
    """'' if PDFs can be made here, otherwise what is missing."""
    try:
        import cairo  # noqa: F401
        import gi
        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import PangoCairo  # noqa: F401
    except (ImportError, ValueError) as e:
        return (f"Certificates need pycairo and PangoCairo ({e}). Install python-cairo "
                "(Arch) or python3-cairo (Debian/Ubuntu).")
    return ""


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------
def _parse_utc(s: str) -> Optional[datetime]:
    try:
        d = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _when_text(d: Optional[datetime]) -> str:
    if d is None:
        return ""
    return f"{d.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC  ({d.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')} local)"


def certificate_id(report: dict, drive_info: dict) -> str:
    """DS-<finish time UTC>-<serial / WWN tail>; the same job always gets the same ID."""
    fin = _parse_utc(report.get("finished_utc", "")) or datetime.now(timezone.utc)
    ident = drive_info.get("serial") or drive_info.get("wwn") or drive_info.get("kname") or "drive"
    tail = re.sub(r"[^A-Za-z0-9]", "", str(ident))[-10:] or "drive"
    return f"DS-{fin.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{tail.upper()}"


def _drive_block(report: dict, drive: Optional[Drive]) -> dict:
    r = dict(report.get("drive") or {})
    if drive is not None and (not r or r.get("path") != drive.path):
        # a drive that was erased by another drive's command (NVMe namespace): its own identity
        r = {"path": drive.path, "kname": drive.kname, "model": drive.model, "vendor": drive.vendor,
             "serial": drive.serial, "wwn": drive.wwn, "size_bytes": drive.size, "transport": drive.transport,
             "kind": drive.kind_label, "rotational": drive.rotational, "removable": drive.removable,
             "logical_sector_bytes": drive.logical_sector,
             "firmware": str(drive.info.get("ata_firmware") or drive.info.get("nvme_firmware") or "")}
    elif drive is not None:
        for k, v in (("vendor", drive.vendor), ("kname", drive.kname), ("kind", drive.kind_label),
                     ("rotational", drive.rotational), ("logical_sector_bytes", drive.logical_sector),
                     ("firmware", str(drive.info.get("ata_firmware") or drive.info.get("nvme_firmware") or ""))):
            r.setdefault(k, v)
    size = int(r.get("size_bytes") or 0)
    vendor, model = (r.get("vendor") or "").strip(), (r.get("model") or "").strip()
    media = "HDD (rotating)" if r.get("rotational") else "SSD / flash"
    lss = r.get("logical_sector_bytes")
    return {
        "vendor": vendor, "model": model,
        "vendor_model": (f"{vendor} {model}" if vendor and vendor.upper() not in ("ATA",) and
                         not model.lower().startswith(vendor.lower()) else model) or "unknown",
        "serial": r.get("serial") or "", "wwn": r.get("wwn") or "", "firmware": r.get("firmware") or "",
        "capacity_bytes": size, "capacity_text": f"{human_size(size)}  ({size:,} bytes)".replace(",", " "),
        "interface": r.get("transport") or "", "kind": r.get("kind") or "", "media": media,
        "type_text": f"{r.get('kind') or r.get('transport') or '?'} · {media}",
        "logical_sector_bytes": lss, "logical_sector_text": f"{lss} bytes" if lss else "",
        "device_path": r.get("path") or "", "kname": r.get("kname") or "",
    }


def _verification(report: dict, sector: int, device: str) -> List[dict]:
    """Read-back results of THIS device only (a job that erased several devices lists them all;
    the complete report stays available under source_report)."""
    out = []
    for v in report.get("verification") or []:
        if device and v.get("device") != device:
            continue
        verdict = v.get("verdict") or {}
        scan = v.get("scan") or {}
        fp = v.get("fingerprint") or {}
        scanned = int(scan.get("scanned") or 0)
        size = int(scan.get("size") or 0)
        errors = scan.get("read_errors") or []
        n_samples = int(fp.get("informative_samples") or 0)
        checked = int(scan.get("fp_checked") or 0)
        survivors = scan.get("survivors") or []
        n_surv = len(survivors) if isinstance(survivors, list) else int(survivors or 0)
        if scan:
            read_text = (f"{scanned:,} of {size:,} bytes".replace(",", " ")
                         + (f" ({scanned // max(sector, 1):,} sectors of {sector} bytes)".replace(",", " ")
                            if sector else "")
                         + (f"; {len(errors)} unreadable range(s)" if errors else "; no read errors"))
        else:
            read_text = "not recorded"
        if fp or checked:
            fp_text = (f"{n_samples} blocks sampled before the erase, {checked} compared afterwards, "
                       f"{n_surv} unchanged" + (" (OLD DATA FOUND)" if n_surv else ""))
        else:
            fp_text = "no pre-erase fingerprint (drive was blank or capture was skipped)"
        if scan:
            content = (f"uniform: {int(scan.get('uniform_bytes') or 0):,} bytes; varied: "
                       f"{int(scan.get('varied_bytes') or 0):,} bytes; blocks that look like old data: "
                       f"{int(scan.get('suspect_blocks') or 0)}").replace(",", " ")
        else:
            content = "not recorded"
        out.append({
            "device": v.get("device", ""), "level": verdict.get("level", ""),
            "headline": verdict.get("headline", ""), "details": list(verdict.get("details") or []),
            "bytes_scanned": scanned, "device_bytes": size,
            "sectors_scanned": scanned // sector if sector else None, "read_error_ranges": len(errors),
            "fingerprint_samples": n_samples, "fingerprint_compared": checked, "fingerprint_unchanged": n_surv,
            "suspect_blocks": int(scan.get("suspect_blocks") or 0) if scan else None,
            "wipefs": v.get("wipefs") or "not recorded",
            "result_text": f"{verdict.get('level', '')}: {verdict.get('headline', '')}",
            "read_text": read_text, "fingerprint_text": fp_text, "content_text": content,
            "details_text": "\n".join(verdict.get("details") or []),
        })
    return out


def _commands(report: dict) -> List[dict]:
    out = []
    for c in report.get("commands") or []:
        argv = c.get("argv") or []
        note = "destructive" if c.get("destructive") else ("failed" if c.get("rc") else "")
        if c.get("stderr"):
            note = (note + ": " if note else "") + str(c["stderr"])[:160]
        out.append({"argv": " ".join(str(a) for a in argv), "rc": c.get("rc"), "destructive": bool(c.get("destructive")),
                    "stderr": c.get("stderr", ""), "note": note})
    return out


def build_certificate_data(report: Optional[dict], drive: Optional[Drive] = None,
                           operator: Optional[Dict[str, str]] = None, host: Optional[dict] = None,
                           demo: bool = False, issued: Optional[datetime] = None) -> dict:
    """Everything printed on the certificate, as one JSON-serializable dict (see FIELD_HELP)."""
    if not report:
        raise NotCertifiable("No result (the job failed, was cancelled or did not run).")
    level = report.get("level", "")
    if level not in CERTIFIABLE:
        raise NotCertifiable(f"No certificate for a result of level “{level or 'unknown'}”.")
    if not (report.get("evidence") or {}).get("drive_reported_success", False):
        raise NotCertifiable("The drive did not confirm the erase.")
    issued = (issued or datetime.now(timezone.utc)).astimezone(timezone.utc)
    dinfo = _drive_block(report, drive)
    method = report.get("method") or {}
    started, finished = _parse_utc(report.get("started_utc", "")), _parse_utc(report.get("finished_utc", ""))
    dur = (finished - started).total_seconds() if started and finished else None
    opts = report.get("options") or {}
    purge = bool(method.get("purge", True))
    host = dict(host if host is not None else (report.get("host") or {}))
    dmi = host.get("dmi") or {}
    op = {k: str((operator or {}).get(k, "") or "").strip() for k in OPERATOR_FIELDS}
    dry = bool(report.get("dry_run"))
    watermark = ("DEMO – NOT A VALID CERTIFICATE" if demo else "DRY RUN – NOT A VALID CERTIFICATE") if dry else ""
    sector = int(dinfo.get("logical_sector_bytes") or 0)
    erased_by = ""
    rd = report.get("covered_by") or ""
    if not rd:
        p = (report.get("drive") or {}).get("path", "")
        rd = p if drive is not None and p and p != drive.path else ""
    if rd:
        erased_by = f"erased by the command started for {rd} (it erases every listed device)"
    cid = certificate_id(report, {**dinfo, "kname": dinfo.get("kname") or (drive.kname if drive else "")})
    data = {
        "schema": SCHEMA,
        "certificate": {
            "id": cid, "issued_utc": issued.isoformat(timespec="seconds"),
            "issued_text": _when_text(issued), "tool": "DriveSanitizer", "tool_version": __version__,
            "tool_text": f"DriveSanitizer {__version__} (erase run with {report.get('version', __version__)})",
            "valid": not dry, "watermark": watermark, "demo": bool(demo and dry), "dry_run": dry,
        },
        "result": {"level": level, "statement": STATEMENT[level], "headline": report.get("headline", ""),
                   "explanation": EXPLANATION[level] + (f" This drive was {erased_by}." if erased_by else "")},
        "standard": {"name": "NIST SP 800-88 Rev. 1", "category": "Purge" if purge else "Clear",
                     "text": f"NIST SP 800-88 Rev. 1 – {'Purge' if purge else 'Clear'}"
                             + ("" if purge else " (software overwrite: hidden / remapped flash is not reached)")},
        "drive": dinfo,
        "method": {"id": method.get("id", ""), "label": method.get("label", ""), "kind": method.get("kind", ""),
                   "purge": purge, "affects": list(method.get("affects") or []),
                   "affects_text": ", ".join(method.get("affects") or []) or dinfo["device_path"],
                   "erased_by": erased_by},
        "commands": _commands(report),
        "commands_scope": "destructive commands and any command that failed (complete list)",
        "timing": {"started_utc": report.get("started_utc", ""), "finished_utc": report.get("finished_utc", ""),
                   "started_text": _when_text(started), "finished_text": _when_text(finished),
                   "duration_seconds": round(dur, 1) if dur is not None else None,
                   "duration_text": human_time(dur) if dur is not None else ""},
        "evidence": {"drive_reported_success": True, "text": (report.get("evidence") or {}).get("text", "")},
        "verification": _verification(report, sector, dinfo["device_path"]),
        "verification_performed": bool(opts.get("verify")),
        "options": {"verify": bool(opts.get("verify")), "zero_fill": bool(opts.get("zero_fill")),
                    "thorough": bool(opts.get("thorough")),
                    "text": ", ".join([("read-back of every sector" if opts.get("verify") else "NO read-back"),
                                       ("zero-fill pass" if opts.get("zero_fill") else "no zero-fill"),
                                       ("thorough content check" if opts.get("thorough") else "standard content check")])},
        "warnings": list(report.get("warnings") or []),
        "caveats": list(report.get("caveats") or []) + [
            "The operator fields were typed in by the operator and are not verified by this tool.",
            "The SHA-256 below detects any change to the machine-readable record; it is not a digital signature."],
        "operator": op,
        "host": {**host, "dmi": dmi,
                 "text": " · ".join(x for x in (
                     " ".join(v for v in (dmi.get("sys_vendor", ""), dmi.get("product_name", "")) if v),
                     f"serial {dmi['product_serial']}" if dmi.get("product_serial") else "",
                     f"UUID {dmi['product_uuid']}" if dmi.get("product_uuid") else "",
                     f"host {host.get('hostname', '')}" if host.get("hostname") else "") if x) or "unknown",
                 "system_text": " · ".join(x for x in (
                     (f"{host.get('image_id')} {host.get('image_version')}".strip() if host.get("image_id") else ""),
                     host.get("os", ""), f"kernel {host.get('kernel', '')}" if host.get("kernel") else "",
                     "live system" if host.get("live_system") else "") if x)},
        "source_report": {"file": report.get("report_file", ""), "report": report},
    }
    return data


def canonical_json(data: dict) -> bytes:
    """The exact bytes of the saved record (sorted keys, no extra whitespace, UTF-8)."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def sha256_hex(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def file_base(data: dict) -> str:
    return "certificate_" + re.sub(r"[^A-Za-z0-9_.-]", "_", data["certificate"]["id"])


# Every field a template can use (data path -> meaning). Lists are documented by their item keys.
FIELD_HELP: Dict[str, str] = {}


def _walk_help(d, prefix=""):
    for k, v in d.items():
        p = f"{prefix}{k}"
        if isinstance(v, dict) and k not in ("report", "dmi"):
            _walk_help(v, p + ".")
        elif isinstance(v, list) and v and isinstance(v[0], dict):
            FIELD_HELP[p + "[]"] = "list of: " + ", ".join(sorted(v[0].keys()))
        else:
            FIELD_HELP[p] = type(v).__name__


def field_paths(data: dict) -> Dict[str, str]:
    FIELD_HELP.clear()
    _walk_help(data)
    return dict(FIELD_HELP)


def get(data: dict, path: str):
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------
class _Pen:
    """Draws text blocks with Pango on a cairo context, page by page."""

    def __init__(self, layout: Layout, data: dict, integrity: dict, surface, cr):
        import gi
        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo
        self.Pango, self.PangoCairo = Pango, PangoCairo
        self.L, self.data, self.integrity, self.surface, self.cr = layout, data, integrity, surface, cr
        self.W, self.H = layout.page_size
        self.top, self.right, self.bottom, self.left = layout.margins
        self.width = self.W - self.left - self.right
        self.page = 0
        self.pages_total = 0
        self.y = 0.0

    # -- text primitives --------------------------------------------------
    def _layout(self, text: str, size: float, width: float, bold: bool = False, family: Optional[str] = None,
                markup: bool = False, align: str = "left"):
        lay = self.PangoCairo.create_layout(self.cr)
        self.PangoCairo.context_set_resolution(lay.get_context(), 72)      # 1 pt == 1 unit
        lay.context_changed()
        fd = self.Pango.FontDescription.from_string(
            f"{family or self.L.fonts['body']} {'Bold ' if bold else ''}{size}")
        lay.set_font_description(fd)
        lay.set_width(int(max(width, 10) * self.Pango.SCALE))
        lay.set_wrap(self.Pango.WrapMode.WORD_CHAR)
        if align == "center":
            lay.set_alignment(self.Pango.Alignment.CENTER)
        if markup:
            lay.set_markup(text, -1)
        else:
            lay.set_text(text, -1)
        return lay

    def measure(self, text: str, size: float, width: float, **kw) -> float:
        return self._layout(text, size, width, **kw).get_pixel_extents()[1].height

    def text(self, x: float, y: float, text: str, size: float, width: float, colour: str = "text", **kw) -> float:
        lay = self._layout(text, size, width, **kw)
        self.cr.set_source_rgba(*self.L.colours[colour])
        self.cr.move_to(x, y)
        self.PangoCairo.show_layout(self.cr, lay)
        return lay.get_pixel_extents()[1].height

    # -- pages ------------------------------------------------------------
    def new_page(self) -> None:
        if self.page > 0:
            self.finish_page()
            self.cr.show_page()
        self.page += 1
        if self.L.background and (self.L.background_pages == "all" or self.page == 1):
            draw_image(self.cr, self.L.background, 0, 0, self.W, self.H)
        if self.page == 1 and self.L.logo:
            draw_image(self.cr, self.L.logo, *self.L.logo_box)
        self.y = self.top + (self.L.content_top if self.page == 1 else 0)

    def finish_page(self) -> None:
        c = self.data["certificate"]
        foot = self.L.footer.format(tool=c["tool"], tool_version=c["tool_version"], id=c["id"],
                                    page=self.page, pages=self.pages_total or "?")
        if c.get("watermark"):
            foot = f"{c['watermark']}  \u00b7  {foot}"
        self.cr.set_source_rgba(*self.L.colours["rule"])
        self.cr.set_line_width(0.6)
        self.cr.move_to(self.left, self.H - self.bottom + 14)
        self.cr.line_to(self.W - self.right, self.H - self.bottom + 14)
        self.cr.stroke()
        self.text(self.left, self.H - self.bottom + 18, foot, self.L.sizes["small"], self.width, "muted")
        wm = c.get("watermark")
        if wm:
            self.cr.save()
            self.cr.translate(self.W / 2, self.H / 2)
            self.cr.rotate(-0.85)
            lay = self._layout(wm, self.L.sizes["watermark"], self.H, bold=True, align="center")
            ext = lay.get_pixel_extents()[1]
            self.cr.set_source_rgba(*self.L.colours["watermark"])
            self.cr.move_to(-self.H / 2, -ext.height / 2)
            self.PangoCairo.show_layout(self.cr, lay)
            self.cr.restore()

    def need(self, h: float) -> None:
        if self.y + h > self.H - self.bottom:
            self.new_page()

    # -- blocks -----------------------------------------------------------
    def heading(self, title: str) -> None:
        if not title:
            return
        h = self.measure(title, self.L.sizes["heading"], self.width, bold=True, family=self.L.fonts["heading"])
        self.need(h + 30)            # never leave a heading alone at the bottom of a page
        self.text(self.left, self.y, title, self.L.sizes["heading"], self.width, "accent", bold=True,
                  family=self.L.fonts["heading"])
        self.y += h + 2
        self.cr.set_source_rgba(*self.L.colours["rule"])
        self.cr.set_line_width(0.6)
        self.cr.move_to(self.left, self.y)
        self.cr.line_to(self.W - self.right, self.y)
        self.cr.stroke()
        self.y += 4

    def kv(self, label_: str, value: str, mono: bool = False) -> None:
        size = self.L.sizes["body"]
        lw = self.L.label_width
        vw = self.width - lw - 6
        h = max(self.measure(label_, size, lw), self.measure(value, size, vw, family=self.L.fonts["mono"] if mono else None))
        self.need(h + 2)
        self.text(self.left, self.y, label_, size, lw, "muted")
        self.text(self.left + lw + 6, self.y, value, size, vw, family=self.L.fonts["mono"] if mono else None)
        self.y += h + 2.5

    def block(self, b: Block) -> None:
        sz = self.L.sizes
        d = self.data
        if b.kind == "spacer":
            self.y += b.height
            return
        if b.kind == "title":
            self.need(60)
            self.y += self.text(self.left, self.y, b.title, sz["title"], self.width, "text", bold=True,
                                family=self.L.fonts["heading"]) + 2
            self.y += self.text(self.left, self.y, f"Certificate ID {d['certificate']['id']}  ·  issued "
                                f"{d['certificate']['issued_text']}", sz["subtitle"], self.width, "muted") + 8
            return
        if b.kind == "result":
            r = d["result"]
            colour = "ok" if r["level"] in ("proven-empty", "verified") else "warn"
            h1 = self.measure(r["statement"], sz["result"], self.width - 20, bold=True)
            h2 = self.measure(r["explanation"], sz["body"], self.width - 20)
            box_h = h1 + h2 + 22
            self.need(box_h)
            self.cr.set_source_rgba(*self.L.colours["box"])
            self.cr.rectangle(self.left, self.y, self.width, box_h)
            self.cr.fill()
            self.cr.set_source_rgba(*self.L.colours[colour])
            self.cr.rectangle(self.left, self.y, 4, box_h)
            self.cr.fill()
            self.text(self.left + 12, self.y + 8, r["statement"], sz["result"], self.width - 20, colour, bold=True)
            self.text(self.left + 12, self.y + 12 + h1, r["explanation"], sz["body"], self.width - 20)
            self.y += box_h + self.L.block_gap
            return
        self.heading(b.title)
        if b.kind == "fields":
            for lab, path in b.fields:
                v = get(d, path)
                if v in (None, ""):
                    v = "—"
                self.kv(lab, str(v))
        elif b.kind == "table":
            rows = get(d, b.source) or []
            if not rows:
                self.kv("", b.empty_text or "none")
            else:
                xs, x = [], self.left
                for _h, _k, share in b.columns:
                    xs.append((x, self.width * share - 6))
                    x += self.width * share
                hh = max(self.measure(h, sz["small"], w, bold=True) for (h, _k, _s), (_x, w) in zip(b.columns, xs))
                self.need(hh + 14)
                for (h, _k, _s), (x0, w) in zip(b.columns, xs):
                    self.text(x0, self.y, h, sz["small"], w, "muted", bold=True)
                self.y += hh + 2
                for row in rows:
                    cells = [str(row.get(k, "") if row.get(k) is not None else "") for _h, k, _s in b.columns]
                    h = max(self.measure(c, sz["small"], w, family=self.L.fonts["mono"])
                            for c, (_x, w) in zip(cells, xs))
                    self.need(h + 3)
                    for c, (x0, w) in zip(cells, xs):
                        self.text(x0, self.y, c, sz["small"], w, family=self.L.fonts["mono"])
                    self.y += h + 3
        elif b.kind == "list":
            items = get(d, b.source) or []
            if not items:
                self.kv("", b.empty_text or "none")
            for it in items:
                for lab, key in b.item_fields:
                    v = it.get(key)
                    if v not in (None, ""):
                        self.kv(lab, str(v))
                self.y += 4
        elif b.kind == "paragraphs":
            items = get(d, b.source) or []
            for p in items or [b.empty_text or "none"]:
                h = self.measure("• " + p, sz["body"], self.width)
                self.need(h + 2)
                self.y += self.text(self.left, self.y, "• " + p, sz["body"], self.width) + 2.5
        elif b.kind == "hash":
            ig = self.integrity
            lines = [("Record file", ig.get("json_name", "")),
                     ("SHA-256 (full)", ig.get("sha256", "")),
                     ("Short form", ig.get("short", "")),
                     ("Check it with", f"sha256sum {ig.get('json_name', '')}")]
            self.need(80 if b.keep_together else 20)
            for lab, v in lines:
                self.kv(lab, v, mono=True)
            self.y += self.text(self.left, self.y,
                                "The record file contains everything on this certificate in machine-readable form. "
                                "If its SHA-256 matches the value above, the record is unchanged since it was "
                                "saved. This detects changes; it is not a digital signature.",
                                sz["small"], self.width, "muted") + 2
        elif b.kind == "signatures":
            self.need(90 if b.keep_together else 20)
            col = (self.width - 30) / 2
            self.y += 34
            witness = d["operator"].get("witness")
            for i, (who, name) in enumerate((("Operator signature / date", d["operator"].get("name", "")),
                                             ("Witness signature / date" + ("" if witness else " (optional)"),
                                              witness))):
                x0 = self.left + i * (col + 30)
                self.cr.set_source_rgba(*self.L.colours["text"])
                self.cr.set_line_width(0.7)
                self.cr.move_to(x0, self.y)
                self.cr.line_to(x0 + col, self.y)
                self.cr.stroke()
                self.text(x0, self.y + 3, who + (f": {name}" if name else ""), sz["small"], col, "muted")
            self.y += 20
        self.y += self.L.block_gap


def draw_image(cr, path: str, x: float, y: float, w: float, h: float) -> None:
    """Background / logo hook: PNG (cairo), SVG (librsvg), PDF (poppler-glib, first page)."""
    ext = os.path.splitext(path)[1].lower()
    cr.save()
    try:
        if ext == ".png":
            import cairo
            img = cairo.ImageSurface.create_from_png(path)
            cr.translate(x, y)
            cr.scale(w / img.get_width(), h / img.get_height())
            cr.set_source_surface(img, 0, 0)
            cr.paint()
        elif ext == ".svg":
            import gi
            gi.require_version("Rsvg", "2.0")
            from gi.repository import Rsvg
            handle = Rsvg.Handle.new_from_file(path)
            vp = Rsvg.Rectangle()
            vp.x, vp.y, vp.width, vp.height = x, y, w, h
            handle.render_document(cr, vp)
        elif ext == ".pdf":
            import gi
            gi.require_version("Poppler", "0.18")
            from gi.repository import GLib, Poppler
            doc = Poppler.Document.new_from_file(GLib.filename_to_uri(os.path.abspath(path), None), None)
            page = doc.get_page(0)
            pw, ph = page.get_size()
            cr.translate(x, y)
            cr.scale(w / pw, h / ph)
            page.render(cr)
        else:
            raise ValueError(f"unsupported image type {ext} (use .png, .svg or .pdf)")
    finally:
        cr.restore()


def _render(entries: Sequence[Tuple[dict, dict]], layout: Layout, target) -> int:
    import cairo
    W, H = layout.page_size
    total_pages = 0
    counts = []
    # pass 1: count pages per certificate (for "page x of y")
    for data, integ in entries:
        rec = cairo.RecordingSurface(cairo.CONTENT_COLOR_ALPHA, None)
        cr = cairo.Context(rec)
        pen = _Pen(layout, data, integ, rec, cr)
        pen.new_page()
        for b in layout.blocks:
            pen.block(b)
        counts.append(pen.page)
    surf = cairo.PDFSurface(target, W, H)
    title = entries[0][0]["certificate"]["id"] if len(entries) == 1 else "Erase certificates"
    try:
        surf.set_metadata(cairo.PDF_METADATA_TITLE, f"Certificate of data erasure {title}")
        surf.set_metadata(cairo.PDF_METADATA_CREATOR, f"DriveSanitizer {__version__}")
    except AttributeError:            # old pycairo
        pass
    cr = cairo.Context(surf)
    for (data, integ), n in zip(entries, counts):
        if total_pages:
            cr.show_page()
        pen = _Pen(layout, data, integ, surf, cr)
        pen.pages_total = n
        pen.new_page()
        for b in layout.blocks:
            pen.block(b)
        pen.finish_page()
        total_pages += pen.page
    surf.finish()
    return total_pages


def integrity_for(data: dict, json_name: Optional[str] = None) -> dict:
    h = sha256_hex(canonical_json(data))
    return {"sha256": h, "short": f"{h[:8]}…{h[-8:]}".upper(), "json_name": json_name or file_base(data) + ".json"}


def render_pdf_bytes(entries: Sequence[Tuple[dict, dict]], layout: Optional[Layout] = None) -> bytes:
    """One PDF with every (data, integrity) certificate, each starting on a new page."""
    buf = io.BytesIO()
    _render(entries, layout or load_layout(), buf)
    return buf.getvalue()


def render_pdf(data: dict, layout: Optional[Layout], path: str, integrity: Optional[dict] = None) -> int:
    """Draw one certificate to ``path``. Returns the number of pages."""
    with open(path, "wb") as f:
        return _render([(data, integrity or integrity_for(data))], layout or load_layout(), f)


CUSTOM_LAYOUT_FILE = "/etc/drivesanitizer/certificate_layout.py"


def load_layout() -> Layout:
    """The default layout, or a custom one (a .py file with a layout() function) from
    $DRIVESANITIZER_CERT_LAYOUT or, if that is not set, /etc/drivesanitizer/certificate_layout.py
    (sudo / pkexec drop most environment variables, so the file is the way to ship a design on an ISO)."""
    p = os.environ.get("DRIVESANITIZER_CERT_LAYOUT", "") or CUSTOM_LAYOUT_FILE
    if p and os.path.isfile(p):
        import importlib.util
        spec = importlib.util.spec_from_file_location("drivesanitizer_custom_layout", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)          # type: ignore[union-attr]
        return mod.layout()
    return default_layout()
