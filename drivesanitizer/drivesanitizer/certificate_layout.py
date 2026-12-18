"""Layout of the erase certificate: WHAT goes WHERE and in which style. No data, no drawing code.

This is the design layer. It is deliberately plain; a custom design will replace it later.

How to plug in a custom design
------------------------------
1. Copy ``default_layout()`` (or build a ``Layout`` by hand) and change:
   * ``background``: path to a full-page background drawn under the content on every page
     (``background_pages="first"`` for the first page only). Supported:
       - ``.png``  via cairo (always available)
       - ``.svg``  via librsvg's GObject bindings (``gi.require_version("Rsvg", "2.0")``)
       - ``.pdf``  via poppler-glib (``gi.require_version("Poppler", "0.18")``), first page of the file
     A template designed as an A4 PDF or SVG with empty areas works best; set ``margins`` and the
     ``content_top`` offset so the text flows inside those areas.
   * ``logo`` + ``logo_box``: a PNG/SVG/PDF drawn into a fixed box on the first page.
   * ``fonts`` / ``sizes`` / ``colours`` / ``margins``.
   * ``blocks``: the order and content of the sections. Each ``Block`` names data fields by path
     (``"drive.serial"``); see ``certificate.FIELD_HELP`` / the README for the full list.
2. Put it in ``/etc/drivesanitizer/certificate_layout.py`` (a Python file with a ``layout()`` function
   returning a ``Layout``; on the rescue ISO: ``iso/profile/airootfs/etc/drivesanitizer/``, next to the
   background / logo files it names), or point ``DRIVESANITIZER_CERT_LAYOUT`` at such a file; the GUI
   then uses it instead of the default. Or pass a layout to ``certificate.render_pdf(data, layout, path)``.
3. The integrity block prints ``integrity.sha256`` / ``.short`` / ``.json_name`` (computed when saving),
   and ``footer`` may use ``{tool} {tool_version} {id} {page} {pages}``.

Units are PDF points (1/72 inch); A4 is 595.28 x 841.89 pt.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

A4 = (595.28, 841.89)


@dataclass
class Block:
    kind: str                     # title | result | fields | table | list | paragraphs | hash | signatures | spacer
    title: str = ""
    fields: List[Tuple[str, str]] = field(default_factory=list)       # (label, data path) for "fields"
    source: str = ""              # data path of a list for "table" / "list" / "paragraphs"
    columns: List[Tuple[str, str, float]] = field(default_factory=list)  # (header, key, width share) for "table"
    item_fields: List[Tuple[str, str]] = field(default_factory=list)  # (label, key) per item for "list"
    keep_together: bool = False
    height: float = 0             # for "spacer"
    empty_text: str = ""          # shown when the source list is empty


@dataclass
class Layout:
    name: str = "default"
    page_size: Tuple[float, float] = A4
    margins: Tuple[float, float, float, float] = (50.0, 46.0, 54.0, 46.0)   # top, right, bottom, left
    content_top: float = 0.0      # extra space above the content on the first page (e.g. a letterhead)
    fonts: Dict[str, str] = field(default_factory=lambda: {
        "body": "DejaVu Sans", "heading": "DejaVu Sans", "mono": "DejaVu Sans Mono"})
    sizes: Dict[str, float] = field(default_factory=lambda: {
        "title": 19.0, "subtitle": 9.5, "heading": 10.5, "body": 8.4, "small": 7.0, "result": 13.0,
        "watermark": 46.0})
    colours: Dict[str, Tuple[float, float, float, float]] = field(default_factory=lambda: {
        "text": (0.10, 0.10, 0.12, 1), "muted": (0.38, 0.40, 0.45, 1), "accent": (0.11, 0.30, 0.60, 1),
        "rule": (0.80, 0.82, 0.86, 1), "ok": (0.08, 0.45, 0.20, 1), "warn": (0.65, 0.40, 0.0, 1),
        "bad": (0.70, 0.10, 0.10, 1), "watermark": (0.80, 0.05, 0.05, 0.22), "box": (0.95, 0.96, 0.98, 1)})
    label_width: float = 150.0    # width of the label column in "fields" blocks
    block_gap: float = 10.0
    background: Optional[str] = None
    background_pages: str = "all"     # all | first
    logo: Optional[str] = None
    logo_box: Tuple[float, float, float, float] = (440.0, 36.0, 110.0, 44.0)   # x, y, w, h
    footer: str = "{tool} {tool_version} · certificate {id} · page {page} of {pages}"
    blocks: List[Block] = field(default_factory=list)


def default_layout() -> Layout:
    """One clean, neutral layout (placeholder until the custom template arrives)."""
    return Layout(blocks=[
        Block("title", "Certificate of Data Erasure"),
        Block("result"),
        Block("fields", "Certificate", [
            ("Certificate ID", "certificate.id"),
            ("Issued", "certificate.issued_text"),
            ("Issued by", "certificate.tool_text"),
            ("Standard", "standard.text"),
        ]),
        Block("fields", "Drive", [
            ("Vendor / model", "drive.vendor_model"),
            ("Serial number", "drive.serial"),
            ("WWN", "drive.wwn"),
            ("Firmware", "drive.firmware"),
            ("Capacity", "drive.capacity_text"),
            ("Interface / type", "drive.type_text"),
            ("Logical sector size", "drive.logical_sector_text"),
            ("Device at erase time", "drive.device_path"),
            ("Asset tag / inventory no.", "operator.asset_tag"),
        ]),
        Block("fields", "Erase", [
            ("Method", "method.label"),
            ("Method type", "method.kind"),
            ("Devices erased by the command", "method.affects_text"),
            ("Started", "timing.started_text"),
            ("Finished", "timing.finished_text"),
            ("Duration", "timing.duration_text"),
            ("Drive's own report", "evidence.text"),
            ("Options", "options.text"),
        ]),
        Block("table", "Commands sent to the drive", source="commands",
              columns=[("Command", "argv", 0.70), ("Exit code", "rc", 0.12), ("Note", "note", 0.18)],
              empty_text="No command was sent (dry run / demo)."),
        Block("list", "Verification (read-back)", source="verification",
              item_fields=[("Device", "device"), ("Result", "result_text"), ("Read back", "read_text"),
                           ("Old-data fingerprints", "fingerprint_text"), ("Content check", "content_text"),
                           ("Leftover signatures", "wipefs"), ("Details", "details_text")],
              empty_text="Read-back verification was not performed."),
        Block("paragraphs", "Warnings", source="warnings"),
        Block("paragraphs", "What this certificate can and cannot show", source="caveats"),
        Block("fields", "Performed by", [
            ("Operator", "operator.name"),
            ("Organisation", "operator.organisation"),
            ("Customer / order reference", "operator.customer_reference"),
            ("Location", "operator.location"),
            ("Note", "operator.note"),
            ("Computer", "host.text"),
            ("Rescue system", "host.system_text"),
        ]),
        Block("hash", "Integrity of the machine-readable record", keep_together=True),
        Block("signatures", "Signatures", keep_together=True),
    ])
