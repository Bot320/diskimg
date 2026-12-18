# SPDX-License-Identifier: GPL-3.0-only
"""Runs INSIDE the rescue-ISO VM as root (started by vm_test.py sanitizer): DriveSanitizer on the real ISO.

Disks: /dev/vda = work disk (this script, the code under /mnt/app, results), /dev/vdb = 64 MiB target
filled with random data. Checks that the installed package starts, that the drive list works, that a
protected drive is refused, and that a real software overwrite of vdb is verified as proven-empty.
Results go to /mnt/result.txt."""
import json
import subprocess
import sys
from pathlib import Path

RESULT = Path("/mnt/result.txt")
lines = []
ok_all = True


def say(s):
    print(s, flush=True)
    lines.append(s)
    RESULT.write_text("\n".join(lines) + "\n")


def check(c, what):
    global ok_all
    ok_all &= bool(c)
    say(("ok    " if c else "FAIL  ") + what)
    return bool(c)


def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)


r = sh("drivesanitizer", "--version")
check(r.returncode == 0 and "drivesanitizer" in r.stdout, f"installed launcher runs: {r.stdout.strip()}")
sh("dd", "if=/dev/urandom", "of=/dev/vdb", "bs=1M", "count=64", "conv=fsync")

r = sh("drivesanitizer", "--list", "--json")
try:
    drives = {d["path"]: d for d in json.loads(r.stdout)}
except ValueError:
    drives = {}
    say(r.stdout + r.stderr)
check("/dev/vdb" in drives, f"--list sees the target: {sorted(drives)}")
check(not drives.get("/dev/vdb", {}).get("protected"), "target is not protected")

sys.path.insert(0, "/usr/lib/drivesanitizer")
from drivesanitizer import drives as D, eraser, probe  # noqa: E402
from drivesanitizer.protect import Env  # noqa: E402
from drivesanitizer.util import Runner  # noqa: E402

runner = Runner()
env = Env(runner=runner)
cur = D.find(D.discover(env, runner), "/dev/vdb")
sw = probe.software_method(cur)
sw.affects = [cur.path]
cur.methods.append(sw)
try:
    eraser.Job(cur, sw, eraser.Options(verify=True), Env(runner=runner, extra_protect=["/dev/vdb"]), runner).run()
    check(False, "a protected drive must be refused")
except eraser.EraseError as e:
    check("BLOCKED" in str(e), f"protected drive refused: {e}")
rep = eraser.Job(cur, sw, eraser.Options(verify=True), env, runner, report_dir="/tmp/ds-reports").run()
check(rep["level"] == "proven-empty", f"software overwrite verified: {rep['level']} - {rep['headline']}")
data = sh("sh", "-c", "head -c 67108864 /dev/vdb | tr -d '\\0' | wc -c").stdout.strip()
check(data == "0", f"vdb is all zeros ({data} non-zero bytes)")
from drivesanitizer import certificate as C  # noqa: E402
from drivesanitizer.certificate_layout import default_layout  # noqa: E402

check(C.available() == "", f"certificate support available: {C.available() or 'yes'}")
data = C.build_certificate_data(rep, cur, operator={"name": "VM Test"})
n = C.render_pdf(data, default_layout(), "/tmp/ds-cert.pdf")
raw = open("/tmp/ds-cert.pdf", "rb").read()
check(raw.startswith(b"%PDF") and n >= 1 and len(raw) > 5000, f"certificate PDF rendered: {n} page(s), {len(raw)} bytes")
say("VM TEST " + ("PASSED" if ok_all else "FAILED"))
