"""Facts about the machine the erase ran on (for reports and certificates). Read-only, no commands."""
from __future__ import annotations

import os
import platform
import socket
from typing import Dict

DMI_FIELDS = ("sys_vendor", "product_name", "product_version", "product_serial", "product_uuid",
              "board_vendor", "board_name", "bios_vendor", "bios_version", "bios_date")


def _read(path: str) -> str:
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:              # product_serial / product_uuid are readable by root only
        return ""


def os_release(root: str = "/") -> Dict[str, str]:
    out: Dict[str, str] = {}
    for rel in ("etc/os-release", "usr/lib/os-release"):
        text = _read(os.path.join(root, rel))
        if text:
            for line in text.splitlines():
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"')
            break
    return out


def host_info(root: str = "/") -> Dict[str, object]:
    osr = os_release(root)
    dmi = {k: _read(os.path.join(root, "sys/class/dmi/id", k)) for k in DMI_FIELDS}
    live = os.path.isdir(os.path.join(root, "run/archiso"))
    return {
        "hostname": socket.gethostname(),
        "kernel": platform.release(),
        "machine": platform.machine(),
        "os": osr.get("PRETTY_NAME", ""),
        # mkarchiso appends IMAGE_ID / IMAGE_VERSION to os-release and writes /version
        "image_id": osr.get("IMAGE_ID", ""),
        "image_version": osr.get("IMAGE_VERSION", "") or _read(os.path.join(root, "version")),
        "live_system": live,
        "dmi": {k: v for k, v in dmi.items() if v},
    }
