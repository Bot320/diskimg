"""Where certificates may be saved, and saving them safely.

Location rule (allowlist): the folder must be on a real, writable block-device filesystem mounted
below /run/media, /media or /mnt (a USB stick or another drive, as the Files app mounts them).
Everything else is refused: on the rescue system "/", /tmp, /root, /home, /run, /var ... are all in
RAM (overlay / tmpfs on top of the squashfs image) and vanish at power-off. Also refused: read-only
mounts, network / virtual filesystems, and any folder on a drive that is being erased right now,
was erased in this session, or is the protected boot medium.

Writing: the final names are reserved with O_EXCL (never overwrite; a clash gets ``-2``, ``-3``...),
the content goes to a temp file in the same folder, is fsync'ed and renamed over the reservation, the
folder is fsync'ed, and the file is read back and compared by SHA-256. (The read-back sees the
filesystem's view after fsync; the page cache is dropped first where the OS allows it.)
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import threading
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ALLOWED_PREFIXES = ("/run/media/", "/media/", "/mnt/")
ALLOWED_EXACT = ("/media/", "/mnt/")      # a drive mounted right at /mnt or /media (manual mount)
RAM_FS = {"tmpfs", "ramfs", "rootfs", "overlay", "squashfs", "devtmpfs", "aufs", "zram", "proc", "sysfs",
          "cgroup", "cgroup2", "efivarfs", "iso9660", "udf"}
RAM_MSG = ("This folder is in RAM and disappears when the PC is switched off; choose a USB stick or another "
           "drive.")
MOUNT_HINT = ("To use a USB stick or another drive: plug it in and open it once in the Files app, which mounts "
              "it under /run/media/…; then choose a folder on it.")
_WRITE_LOCK = threading.Lock()


@dataclass
class MountEntry:
    mountpoint: str
    opts: Set[str]
    fstype: str
    source: str
    superopts: Set[str]
    major: int
    minor: int

    @property
    def readonly(self) -> bool:
        return "ro" in self.opts or "ro" in self.superopts


_OCT = re.compile(r"\\([0-7]{3})")


def _unescape(s: str) -> str:
    return _OCT.sub(lambda m: chr(int(m.group(1), 8)), s)


def parse_mountinfo(text: str) -> List[MountEntry]:
    out = []
    for line in text.splitlines():
        if " - " not in line:
            continue
        left, right = line.split(" - ", 1)
        lf, rf = left.split(), right.split()
        if len(lf) < 6 or len(rf) < 2:
            continue
        try:
            maj, mnr = (int(x) for x in lf[2].split(":"))
        except ValueError:
            continue
        out.append(MountEntry(_unescape(lf[4]), set(lf[5].split(",")), rf[0], _unescape(rf[1]),
                              set(rf[2].split(",")) if len(rf) > 2 else set(), maj, mnr))
    return out


def mount_for(path: str, mounts: Sequence[MountEntry]) -> Optional[MountEntry]:
    """The mount a path lives on (last matching = top-most for stacked mounts)."""
    best: Optional[MountEntry] = None
    for m in mounts:
        mp = m.mountpoint.rstrip("/") or "/"
        if path == mp or path.startswith(mp + "/") or mp == "/":
            if best is None or len(mp) >= len(best.mountpoint.rstrip("/") or "/"):
                best = m
    return best


def check_location(folder: str, mountinfo_text: Optional[str] = None, *,
                   disks_of: Optional[Callable[[MountEntry], Set[str]]] = None,
                   blocked: Optional[Dict[str, str]] = None,
                   allowed_prefixes: Iterable[str] = ALLOWED_PREFIXES,
                   allowed_exact: Iterable[str] = ALLOWED_EXACT) -> Optional[str]:
    """None if certificates may be saved in ``folder``, otherwise the reason (for the user).

    ``disks_of(mount)``: physical disk names (kname, e.g. 'sdb') under a mount.
    ``blocked``: {kname: reason} for disks that must not receive files (being erased, erased in this
    session, protected boot medium)."""
    if not folder or not os.path.isdir(folder):
        return f"The folder {folder or '(none)'} does not exist."
    real = os.path.realpath(folder)
    if mountinfo_text is None:
        try:
            with open("/proc/self/mountinfo") as f:
                mountinfo_text = f.read()
        except OSError as e:
            return f"Cannot tell where {real} is stored ({e})."
    m = mount_for(real, parse_mountinfo(mountinfo_text))
    if m is None:
        return f"Cannot tell where {real} is stored."
    src = m.source
    if (m.fstype in RAM_FS or m.fstype.startswith("fuse.") and "overlay" in m.fstype
            or src.startswith(("/dev/zram", "/dev/ram", "/dev/loop"))):
        return f"{RAM_MSG} ({real} is on {m.fstype} at {m.mountpoint}.)"
    prefixes = tuple(allowed_prefixes)
    exact = tuple(allowed_exact)
    mp = m.mountpoint.rstrip("/") + "/"
    if not any((mp.startswith(p) and mp != p) or mp == p and p in exact for p in prefixes):
        if any((real.rstrip("/") + "/").startswith(p) for p in prefixes):
            return (f"No drive is mounted at {real}; it is only an empty folder of the running system "
                    f"(the stick may have been unplugged). {MOUNT_HINT}")
        return (f"{real} belongs to the running system (mounted at {m.mountpoint}). On the rescue system that "
                f"is RAM and disappears when the PC is switched off. {MOUNT_HINT}")
    if not src.startswith("/dev/") or m.major == 0:
        return (f"{real} is not on a local drive ({m.fstype} from {src}). Choose a USB stick or another "
                "drive.")
    if m.readonly:
        return f"{m.mountpoint} is mounted read-only. Choose a writable drive."
    if disks_of is not None and blocked:
        for disk in sorted(disks_of(m)):
            if disk in blocked:
                return f"{real} is on {disk}, which {blocked[disk]}. Choose another drive."
    if not os.access(real, os.W_OK | os.X_OK):
        return f"You cannot write to {real} (permissions). Choose another folder."
    return None


# ---------------------------------------------------------------------------
class WriteError(Exception):
    pass


def _fsync_dir(d: str) -> None:
    try:
        fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _read_back(path: str) -> bytes:
    with open(path, "rb") as f:
        try:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except (AttributeError, OSError):
            pass
        return f.read()


def write_files(folder: str, base: str, files, exts: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
    """Write ``<stem><ext>`` files in ``folder``, never overwriting anything; all files of one call
    share the same stem (``base``, or ``base-2``, ``base-3``... on a clash).

    ``files`` is a list of (ext, bytes), or a function ``files(stem) -> [(ext, bytes)]`` (with
    ``exts`` given) for content that mentions its own final file names (the certificate PDF prints the
    name of its JSON record). Returns [(path, sha256)] after the read-back check."""
    base = re.sub(r"[^A-Za-z0-9_.+-]", "_", base)        # also keeps ':' etc. out (vfat)
    if callable(files):
        if not exts:
            raise ValueError("exts is required when files is a function")
        ext_list = list(exts)
    else:
        ext_list = [e for e, _c in files]
    with _WRITE_LOCK:
        i = 1
        while True:
            stem = base if i == 1 else f"{base}-{i}"
            finals = [os.path.join(folder, stem + ext) for ext in ext_list]
            made: List[str] = []
            try:
                for p in finals:
                    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                    os.close(fd)
                    made.append(p)
                break
            except FileExistsError:
                for p in made:
                    os.unlink(p)
                i += 1
                if i > 999:
                    raise WriteError("too many files with the same name")
    out = []
    try:
        contents = files(stem) if callable(files) else files
        if [e for e, _c in contents] != ext_list:
            raise ValueError("files(stem) must return the extensions given in exts, in that order")
        for p, (_ext, content) in zip(finals, contents):
            tmp = os.path.join(folder, f".{os.path.basename(p)}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
            with open(tmp, "wb") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)                            # replaces only our own empty reservation
            _fsync_dir(folder)
            want = hashlib.sha256(content).hexdigest()
            got = hashlib.sha256(_read_back(p)).hexdigest()
            if got != want:
                raise WriteError(f"{p} reads back differently from what was written (SHA-256 {got} != {want}). "
                                 "The drive may be faulty; save to another one.")
            out.append((p, want))
    except Exception:
        for p in finals:                                  # no half-written certificate is left behind
            if p not in [o for o, _h in out]:
                try:
                    if os.path.getsize(p) == 0:
                        os.unlink(p)
                except OSError:
                    pass
        raise
    return out
