"""Command execution helpers.

Everything that touches the outside world goes through a ``Runner`` so that the
backend can be tested with canned tool output (``MockRunner``) and so that the
GUI can offer a safe dry-run mode (``DryRunRunner``).
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Optional, Sequence

log = logging.getLogger("drivesanitizer")


@dataclass
class CmdResult:
    argv: List[str]
    rc: int
    out: str = ""
    err: str = ""

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def text(self) -> str:
        return self.out + ("\n" + self.err if self.err else "")


def _env() -> dict:
    env = dict(os.environ)
    # Parsers below expect English, untranslated tool output.
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


class Runner:
    """Runs external programs. Blocking; call from a worker thread."""

    def run(self, argv: Sequence[str], *, timeout: Optional[float] = None,
            destructive: bool = False) -> CmdResult:
        argv = [str(a) for a in argv]
        log.debug("run%s: %s", " (DESTRUCTIVE)" if destructive else "", argv)
        try:
            p = subprocess.run(argv, capture_output=True, text=True,
                               errors="replace", timeout=timeout, env=_env())
            return CmdResult(argv, p.returncode, p.stdout, p.stderr)
        except FileNotFoundError:
            return CmdResult(argv, 127, "", f"{argv[0]}: command not found")
        except subprocess.TimeoutExpired as e:
            out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
            return CmdResult(argv, 124, out, "timed out")
        except OSError as e:
            return CmdResult(argv, 126, "", str(e))

    def have(self, tool: str) -> bool:
        return shutil.which(tool) is not None

    # Software overwrite/zero-fill are done in-process, not through ``run``;
    # dry-run runners turn this off so nothing is ever written.
    allow_raw_writes = True


class DryRunRunner(Runner):
    """Executes read-only commands for real, but only *logs* destructive ones."""

    allow_raw_writes = False

    def __init__(self) -> None:
        self.skipped: List[List[str]] = []

    def run(self, argv, *, timeout=None, destructive=False) -> CmdResult:
        argv = [str(a) for a in argv]
        if destructive:
            log.warning("DRY-RUN: would execute %s", argv)
            self.skipped.append(argv)
            return CmdResult(argv, 0, "dry-run: not executed", "")
        return super().run(argv, timeout=timeout, destructive=False)


class MockRunner(Runner):
    """Replays canned output. ``table`` entries match on an argv prefix."""

    allow_raw_writes = False   # a mock must never be able to write to a real device

    def __init__(self) -> None:
        self.table: List[tuple] = []
        self.calls: List[tuple] = []
        self.tools: Optional[set] = None  # None = every tool "installed"

    def add(self, prefix: str, out: str = "", rc: int = 0, err: str = "") -> "MockRunner":
        self.table.append((prefix, CmdResult([], rc, out, err)))
        return self

    def add_fn(self, prefix: str, fn: Callable[[List[str]], CmdResult]) -> "MockRunner":
        self.table.append((prefix, fn))
        return self

    def have(self, tool: str) -> bool:
        return True if self.tools is None else tool in self.tools

    def run(self, argv, *, timeout=None, destructive=False) -> CmdResult:
        argv = [str(a) for a in argv]
        self.calls.append((argv, destructive))
        joined = " ".join(argv)
        for prefix, res in self.table:
            if joined.startswith(prefix):
                if callable(res):
                    return res(argv)
                return CmdResult(argv, res.rc, res.out, res.err)
        return CmdResult(argv, 127, "", "mock: no canned response for: " + joined)

    def destructive_calls(self) -> List[List[str]]:
        return [a for a, d in self.calls if d]
