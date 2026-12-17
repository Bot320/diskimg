"""Evidence-based verification of an erase.

What this can and cannot prove
------------------------------
A read-back can only see the *user-addressable* sectors.  Flash controllers
also hold over-provisioned and remapped blocks that no read can reach; for
those, the only evidence is the drive's own report that its sanitize / erase
command completed (checked separately by the eraser).  So the result of this
module is never "100 %"; it is one of four precisely worded levels:

``proven-empty``  every addressable sector was read back and every 8 MiB chunk
                  is a single repeated byte (zeros / 0xFF).  No user data can
                  be present in the addressable space.
``verified``      every addressable sector was read; the content is not
                  uniform (typical after a crypto erase), but none of the
                  data-bearing blocks fingerprinted *before* the erase
                  survived and nothing in the content looks like old data
                  (no compressible / structured blocks).
``inconclusive``  some sectors could not be read, so they were not verified.
``failed``        old data was found, or structure that indicates old data.

The page cache is bypassed (O_DIRECT) so a stale cached copy can neither hide
a failed erase nor fake a successful one.
"""
from __future__ import annotations

import hashlib
import random
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .devio import MiB, RawDevice, aligned_buffer

BLOCK = 4096
CHUNK = 8 * MiB
STRIDE = 64 * 1024            # structure probe: one 4 KiB block per 64 KiB
COMPRESS_THRESHOLD = 0.90     # random data compresses to ~1.0, text/metadata to <0.8
MAX_LISTED = 25


class Cancelled(Exception):
    pass


ProgressFn = Callable[[float, float], None]   # (fraction 0..1, MB/s)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def is_uniform(b: bytes) -> bool:
    return len(b) == 0 or b.count(b[:1]) == len(b)


def is_periodic(b: bytes) -> bool:
    """True if the block is a short pattern repeated (a drive's fill pattern)."""
    for p in (2, 4, 8, 16, 32, 64, 128, 256, 512):
        if len(b) > p and b[p:] == b[:-p]:
            return True
    return False


def classify_block(b: bytes) -> str:
    """'uniform' | 'pattern' | 'random' | 'suspect'"""
    if is_uniform(b):
        return "uniform"
    if len(zlib.compress(b, 1)) / len(b) >= COMPRESS_THRESHOLD:
        return "random"       # high entropy: encrypted/compressed/garbage
    if is_periodic(b):
        return "pattern"
    return "suspect"          # compressible & not a fill pattern: looks like old data


def detection_probability(n_samples: int, surviving_fraction: float = 0.01) -> float:
    if n_samples <= 0:
        return 0.0
    return 1.0 - (1.0 - surviving_fraction) ** n_samples


# --------------------------------------------------------------------------
# pre-erase fingerprint
# --------------------------------------------------------------------------
@dataclass
class Fingerprint:
    size: int
    block: int
    samples: Dict[int, str] = field(default_factory=dict)   # offset -> sha256
    probed: int = 0
    seconds: float = 0.0

    def to_json(self) -> dict:
        return {"size": self.size, "block": self.block, "informative_samples": len(self.samples),
                "probed": self.probed, "seconds": round(self.seconds, 2)}


def capture_fingerprint(dev: RawDevice, *, target: int = 2048, max_probes: int = 16384,
                        budget: float = 30.0, rng: Optional[random.Random] = None,
                        cancel: Optional[threading.Event] = None) -> Fingerprint:
    """Hash data-bearing 4 KiB blocks at known-interesting and random places.

    Blocks that are already uniform (blank) carry no information and are not
    recorded.  Encrypted data *is* recorded: if an erase silently did nothing,
    the same ciphertext comes back and the hash matches.
    """
    rng = rng or random.SystemRandom()
    block = max(BLOCK, dev.sector)
    fp = Fingerprint(size=dev.size, block=block)
    nblocks = dev.size // block
    if nblocks == 0:
        return fp

    # Fixed places first: start of disk (MBR/GPT/bootloader) and end (backup GPT).
    fixed: List[int] = []
    for i in range(128):
        if i * 8 < nblocks:
            fixed.append(i * 8 * block)
        if nblocks - 1 - i * 8 >= 0:
            fixed.append((nblocks - 1 - i * 8) * block)
    seen = set()
    offsets: List[int] = []
    for o in fixed:
        if o not in seen:
            seen.add(o)
            offsets.append(o)
    # Then uniformly random blocks across the whole address space.
    n_random = min(max_probes, nblocks - len(offsets))
    if n_random > 0:
        if nblocks <= 4 * max_probes:
            rest = [i * block for i in range(nblocks) if i * block not in seen]
            rng.shuffle(rest)
            offsets += rest[:n_random]
        else:
            while n_random > 0:
                o = rng.randrange(nblocks) * block
                if o not in seen:
                    seen.add(o)
                    offsets.append(o)
                    n_random -= 1

    buf = aligned_buffer(block)
    t0 = time.monotonic()
    try:
        for o in offsets:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            if time.monotonic() - t0 > budget or len(fp.samples) >= target:
                break
            try:
                n = dev.read_into(buf, o, block)
            except OSError:
                continue
            fp.probed += 1
            data = bytes(buf[:n])
            if n == block and not is_uniform(data):
                fp.samples[o] = hashlib.sha256(data).hexdigest()
    finally:
        buf.close()
    fp.seconds = time.monotonic() - t0
    return fp


# --------------------------------------------------------------------------
# full read-back
# --------------------------------------------------------------------------
@dataclass
class ScanResult:
    size: int = 0
    scanned: int = 0
    uniform_bytes: int = 0
    uniform_values: Dict[int, int] = field(default_factory=dict)  # byte value -> bytes
    varied_bytes: int = 0
    random_blocks: int = 0
    pattern_blocks: int = 0
    suspect_blocks: int = 0
    suspect_offsets: List[int] = field(default_factory=list)
    survivors: List[int] = field(default_factory=list)
    fp_checked: int = 0
    read_errors: List[tuple] = field(default_factory=list)   # (offset, length)
    seconds: float = 0.0
    stride: int = STRIDE

    def to_json(self) -> dict:
        d = dict(self.__dict__)
        d["uniform_values"] = {f"0x{k:02x}": v for k, v in self.uniform_values.items()}
        d["suspect_offsets"] = self.suspect_offsets[:MAX_LISTED]
        d["survivors"] = self.survivors[:MAX_LISTED]
        d["read_errors"] = self.read_errors[:MAX_LISTED]
        d["seconds"] = round(self.seconds, 1)
        return d


def _read_chunk(dev: RawDevice, buf, off: int, n: int, res: ScanResult) -> int:
    """Read one chunk; on I/O error fall back to per-sector reads and record bad ranges."""
    try:
        got = dev.read_into(buf, off, n)
        if got == n:
            return got
        res.read_errors.append((off + got, n - got))
        return got
    except OSError:
        pass
    step = max(dev.sector, BLOCK)
    small = aligned_buffer(step)
    errors = 0
    pos = 0
    try:
        while pos < n:
            length = min(step, n - pos)
            if errors > 256:
                res.read_errors.append((off + pos, n - pos))
                break
            try:
                r = dev.read_into(small, off + pos, length)
                buf[pos:pos + r] = small[:r]
                if r < length:
                    res.read_errors.append((off + pos + r, length - r))
            except OSError:
                errors += 1
                res.read_errors.append((off + pos, length))
                buf[pos:pos + length] = b"\x00" * length
            pos += length
    finally:
        small.close()
    return n


def full_scan(dev: RawDevice, fp: Optional[Fingerprint] = None, *, chunk: int = CHUNK,
              stride: int = STRIDE, progress: Optional[ProgressFn] = None,
              cancel: Optional[threading.Event] = None) -> ScanResult:
    """Read *every* addressable sector and classify its content."""
    chunk = max(chunk, dev.sector)
    chunk -= chunk % max(dev.sector, BLOCK)
    res = ScanResult(size=dev.size, stride=stride)
    index: Dict[int, List[tuple]] = {}
    if fp is not None:
        for o, h in fp.samples.items():
            index.setdefault(o // chunk, []).append((o, h))

    buf = aligned_buffer(chunk)
    t0 = time.monotonic()
    last_report = t0
    off = 0
    try:
        while off < dev.size:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            n = min(chunk, dev.size - off)
            got = _read_chunk(dev, buf, off, n, res)
            res.scanned += got
            data = bytes(buf[:got])

            # exact fingerprint comparison
            for o, h in index.get(off // chunk, ()):
                s = o - off
                if s + fp.block <= got:
                    res.fp_checked += 1
                    if hashlib.sha256(data[s:s + fp.block]).hexdigest() == h:
                        res.survivors.append(o)

            if got and is_uniform(data):
                res.uniform_bytes += got
                v = data[0]
                res.uniform_values[v] = res.uniform_values.get(v, 0) + got
            elif got:
                res.varied_bytes += got
                for j in range(0, got - BLOCK + 1, stride):
                    kind = classify_block(data[j:j + BLOCK])
                    if kind == "random":
                        res.random_blocks += 1
                    elif kind == "pattern":
                        res.pattern_blocks += 1
                    elif kind == "suspect":
                        res.suspect_blocks += 1
                        if len(res.suspect_offsets) < MAX_LISTED:
                            res.suspect_offsets.append(off + j)
                    # 'uniform' sub-blocks inside a varied chunk are simply blank space
            off += n

            now = time.monotonic()
            if progress is not None and now - last_report >= 0.4:
                last_report = now
                progress(off / dev.size, res.scanned / max(now - t0, 1e-6) / MiB)
    finally:
        buf.close()
    res.seconds = time.monotonic() - t0
    if progress is not None:
        progress(1.0, res.scanned / max(res.seconds, 1e-6) / MiB)
    return res


# --------------------------------------------------------------------------
# verdict
# --------------------------------------------------------------------------
LEVELS = ("proven-empty", "verified", "inconclusive", "failed")


@dataclass
class Verdict:
    level: str
    headline: str
    lines: List[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.level in ("proven-empty", "verified")

    def to_json(self) -> dict:
        return {"level": self.level, "headline": self.headline, "details": self.lines}


def _gib(n: int) -> str:
    return f"{n / (1024 ** 3):.2f} GiB"


def judge(scan: ScanResult, fp: Optional[Fingerprint]) -> Verdict:
    lines: List[str] = [f"Read back {_gib(scan.scanned)} of {_gib(scan.size)} addressable space "
                        f"in {scan.seconds:.0f} s (direct I/O, page cache bypassed)."]
    if scan.read_errors:
        bad = sum(l for _, l in scan.read_errors)
        lines.append(f"{len(scan.read_errors)} unreadable range(s), {bad} bytes could not be checked "
                     f"(first at byte {scan.read_errors[0][0]}).")
        return Verdict("inconclusive", "Not fully verifiable: some sectors could not be read", lines)

    if scan.survivors:
        lines.append(f"{len(scan.survivors)} block(s) that held data BEFORE the erase are still "
                     f"identical (e.g. at byte {scan.survivors[0]}).")
        return Verdict("failed", "FAILED: old data is still on the drive", lines)

    if scan.suspect_blocks:
        lines.append(f"{scan.suspect_blocks} block(s) contain compressible, non-pattern content that "
                     f"looks like old data (e.g. at byte {scan.suspect_offsets[0]}).")
        return Verdict("failed", "FAILED: recognisable old data found", lines)

    n = len(fp.samples) if fp is not None else 0
    if scan.varied_bytes == 0:
        vals = ", ".join(f"0x{v:02X}" for v in sorted(scan.uniform_values))
        lines.append(f"Every sector reads back as a constant byte ({vals}); no user data can be "
                     f"present in the addressable space.")
        if n:
            lines.append(f"{n} data-bearing blocks sampled before the erase are all gone.")
        return Verdict("proven-empty", "Verified empty: every sector reads back as a constant value", lines)

    lines.append(f"{_gib(scan.uniform_bytes)} reads as constant bytes; the rest "
                 f"({_gib(scan.varied_bytes)}) is high-entropy / fill-pattern data.")
    if n:
        p = detection_probability(n, 0.01)
        lines.append(f"{scan.fp_checked} of {n} data-bearing blocks recorded before the erase were "
                     f"re-read: none survived. If 1 % of the data had survived, this check would "
                     f"have caught it with probability {p * 100:.2f} %.")
    else:
        lines.append("No data-bearing blocks were found when sampling before the erase "
                     "(drive was already blank or unreadable), so only content checks apply.")
    lines.append("Content is not recognisable as old data (no structure, no compressible blocks "
                 f"in {scan.random_blocks + scan.pattern_blocks} probed blocks).")
    return Verdict("verified", "Verified: no old data found in the addressable space", lines)
