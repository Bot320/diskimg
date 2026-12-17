"""Entry point:  python3 -m drivesanitizer [--demo | --dry-run | --list]"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import List, Optional

from . import __version__
from .protect import Env
from .util import DryRunRunner, Runner


def _print_list(drives, as_json: bool) -> None:
    if as_json:
        print(json.dumps([d.to_json() for d in drives], indent=2, default=str))
        return
    from .model import human_size, human_time
    for d in drives:
        rec = d.recommended
        print(f"{d.path:<16} {human_size(d.size):>9}  {d.kind_label:<12} {d.state.upper():<12} {d.title}")
        for r in d.protected:
            print(f"    BLOCKED: {r}")
        for b in d.busy:
            print(f"    in use:  {b.detail} (released automatically before erasing)")
        if rec:
            print(f"    recommended: {rec.label}  (~{human_time(rec.est_seconds)})")
        for m in d.methods:
            if m is not rec:
                print(f"    available:   {m.label}{'  [advanced]' if m.advanced else ''}")
        for m, why in d.unavailable:
            print(f"    unavailable: {m.label}: {why}")
        for n in d.notes:
            print(f"    note: {n}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="drivesanitizer",
                                 description="Securely erase NVMe / SATA / SAS / USB drives and verify the result.")
    ap.add_argument("--list", action="store_true", help="print detected drives and exit (no GUI)")
    ap.add_argument("--json", action="store_true", help="with --list: machine-readable output")
    ap.add_argument("--demo", action="store_true", help="GUI with five FAKE drives; nothing is touched")
    ap.add_argument("--dry-run", action="store_true",
                    help="inspect real drives but never execute a destructive command")
    ap.add_argument("--protect", action="append", default=[], metavar="ENTRY",
                    help="never erase this drive (/dev/sdX, serial:XXX, wwn:XXX, label:XXX); repeatable")
    ap.add_argument("--report-dir", help="where to save erase reports (default /var/log/drivesanitizer)")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=f"drivesanitizer {__version__}")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    if args.demo:
        from . import demo
        env, runner, _ = demo.build()
    else:
        runner = DryRunRunner() if args.dry_run else Runner()
        env = Env(runner=runner, extra_protect=args.protect)

    if args.list:
        from . import drives
        try:
            _print_list(drives.discover(env, runner), args.json)
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0

    try:
        from .gui import run
    except (ImportError, ValueError) as e:
        print("GTK 4 for Python is not available: " + str(e) + "\n"
              "Install python3-gi and gir1.2-gtk-4.0 (Debian/Ubuntu) or python-gobject and gtk4 (Arch).",
              file=sys.stderr)
        return 2
    return run(env, runner, demo=args.demo, dry_run=args.dry_run, report_dir=args.report_dir)


if __name__ == "__main__":
    sys.exit(main())
