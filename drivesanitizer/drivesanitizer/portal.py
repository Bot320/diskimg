"""Folder picking through the desktop's file chooser portal, from a root GUI.

On the rescue ISO the GUI runs as root (``rescue-root-app --session``), which keeps the address of
the live user's session bus. xdg-desktop-portal refuses requests from a root process in the user's
session ("Portal operation not allowed: Unable to open /proc/PID/root"; verified in the VM), so the
request is made by ``portal_pick.py`` running as the session user: the user gets the Nautilus file
chooser ("Other Locations", mounts drives on a click via gvfs / udisks) and we get the chosen path.

If there is no session bus, no session user or no portal, the GUI uses its own 'This PC' picker.
"""
from __future__ import annotations

import json
import logging
import os
import pwd
import subprocess
import sys
from typing import List, Optional

log = logging.getLogger("drivesanitizer")
HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portal_pick.py")
SESSION_VARS = ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "DISPLAY",
                "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE", "XKB_DEFAULT_LAYOUT", "LANG")


def session_user() -> Optional[str]:
    """The desktop user whose session we are shown in (sudo's SUDO_UID, else the owner of
    XDG_RUNTIME_DIR). None if we already are that user or there is none."""
    uid = None
    if os.environ.get("SUDO_UID", "").isdigit():
        uid = int(os.environ["SUDO_UID"])
    elif os.environ.get("XDG_RUNTIME_DIR"):
        try:
            uid = os.stat(os.environ["XDG_RUNTIME_DIR"]).st_uid
        except OSError:
            uid = None
    if uid is None or uid == 0:
        return None
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


def helper_command(args: List[str]) -> Optional[List[str]]:
    """How to run portal_pick.py in the user's session, or None if that is not possible."""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS") or not os.path.isfile(HELPER):
        return None
    env = [f"{k}={os.environ[k]}" for k in SESSION_VARS if os.environ.get(k)]
    py = [sys.executable or "python3", "-I", HELPER] + args
    if os.geteuid() != 0:
        return ["env"] + env + py                   # already a normal user (development, other desktops)
    user = session_user()
    if not user:
        return None
    try:
        home = pwd.getpwnam(user).pw_dir
    except KeyError:
        home = "/"
    return ["runuser", "-u", user, "--", "env", f"HOME={home}"] + env + py


def usable() -> bool:
    """Worth trying at all (no process is started)."""
    return (not os.environ.get("DRIVESANITIZER_NO_PORTAL") and os.environ.get("GDK_BACKEND") != "broadway"
            and helper_command([]) is not None)


def run_helper(args: List[str], timeout: Optional[float] = None) -> dict:
    if not usable():
        return {"error": "no desktop session with a file chooser portal"}
    cmd = helper_command(args)
    if cmd is None:
        return {"error": "no desktop session to show a file chooser in"}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd="/")
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": str(e)}
    for line in reversed(r.stdout.splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {"error": (r.stderr or r.stdout or f"exit code {r.returncode}").strip()[-300:]}


def pick_folder(title: str) -> dict:
    """Blocking (run it in a thread): {"path": ...} | {"cancelled": True} | {"error": ...}."""
    return run_helper(["--title", title])
