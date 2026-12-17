"""Raw block-device I/O that bypasses the page cache (Linux only).

Verification must read what is *on the drive*, not what the kernel cached
before the erase, so reads use O_DIRECT into page-aligned buffers.  When the
target does not support O_DIRECT (e.g. a file on tmpfs, used in tests) we fall
back to buffered I/O and drop the cache with posix_fadvise instead.
"""
from __future__ import annotations

import errno
import fcntl
import mmap
import os
import struct
from typing import Optional

BLKSSZGET = 0x1268        # logical sector size
BLKGETSIZE64 = 0x80081272  # size in bytes
BLKFLSBUF = 0x1261

MiB = 1024 * 1024


def device_size(path: str) -> int:
    """Size in bytes of a block device or regular file."""
    fd = os.open(path, os.O_RDONLY)
    try:
        return os.lseek(fd, 0, os.SEEK_END)
    finally:
        os.close(fd)


def logical_sector_size(path: str) -> int:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            buf = fcntl.ioctl(fd, BLKSSZGET, struct.pack("I", 0))
            return max(512, struct.unpack("I", buf)[0])
        finally:
            os.close(fd)
    except OSError:
        return 512


def aligned_buffer(size: int) -> mmap.mmap:
    """Page-aligned anonymous buffer (required for O_DIRECT)."""
    return mmap.mmap(-1, size)


class RawDevice:
    """Sector-aligned read/write access to a block device or image file."""

    def __init__(self, path: str, write: bool = False, direct: bool = True):
        self.path = path
        self.write_mode = write
        self.direct = False
        flags = os.O_RDWR if write else os.O_RDONLY
        fd = -1
        if direct and hasattr(os, "O_DIRECT"):
            try:
                fd = os.open(path, flags | os.O_DIRECT)
                self.direct = True
            except OSError as e:
                if e.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
                    raise
        if fd < 0:
            fd = os.open(path, flags)
        self.fd = fd
        self.size = os.lseek(fd, 0, os.SEEK_END)
        self.sector = logical_sector_size(path)

    # -- reading ---------------------------------------------------------
    def read_into(self, buf: mmap.mmap, offset: int, length: int) -> int:
        """Read ``length`` bytes at ``offset`` into ``buf``; returns bytes read."""
        view = memoryview(buf)[:length]
        got = os.preadv(self.fd, [view], offset)
        if not self.direct and hasattr(os, "posix_fadvise"):
            try:
                os.posix_fadvise(self.fd, offset, length, os.POSIX_FADV_DONTNEED)
            except OSError:
                pass
        return got

    def read_block(self, offset: int, length: int) -> bytes:
        buf = aligned_buffer(max(length, self.sector))
        try:
            n = self.read_into(buf, offset, length)
            return bytes(buf[:n])
        finally:
            buf.close()

    # -- writing ---------------------------------------------------------
    def write_from(self, buf: mmap.mmap, offset: int, length: int) -> int:
        view = memoryview(buf)[:length]
        return os.pwritev(self.fd, [view], offset)

    def flush(self) -> None:
        try:
            os.fsync(self.fd)
        except OSError:
            pass
        try:
            fcntl.ioctl(self.fd, BLKFLSBUF, 0)
        except OSError:
            pass  # not a block device

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> "RawDevice":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
