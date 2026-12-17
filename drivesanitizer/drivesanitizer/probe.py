"""Ask each drive what it can do, and rank the erase methods.

Ranking (first supported, non-advanced entry is preselected):

NVMe   1 Sanitize / Cryptographic Erase   2 Sanitize / Block Erase
       3 Format SES=2 (crypto erase)      4 Format SES=1 (user-data erase)
       advanced: Sanitize / Overwrite
SATA   1 Sanitize / Crypto Scramble       2 Sanitize / Block Erase
       3 Security Erase (enhanced)        4 Security Erase (normal)
       advanced: Sanitize / Overwrite
SCSI   1 Sanitize / Cryptographic Erase   2 Sanitize / Block Erase
       advanced: Sanitize / Overwrite
Last   Software overwrite - preselected ONLY for rotating disks with nothing
       better; for SSDs it is hidden under "advanced" because it cannot reach
       over-provisioned flash and must never be a silent fallback.
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Optional

from .model import Drive, Method, human_time
from .util import Runner

NVME_UNREPORTED = 0xFFFFFFFF


def parse_int(v, default: int = 0) -> int:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    try:
        return int(str(v).strip(), 0)
    except (ValueError, TypeError):
        return default


def _json(text: str) -> dict:
    try:
        d = json.loads(text)
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


# ---------------------------------------------------------------------------
# NVMe
# ---------------------------------------------------------------------------
def nvme_controller_of(kname: str) -> str:
    m = re.match(r"^(nvme\d+)n\d+$", kname)
    return f"/dev/{m.group(1)}" if m else ""


def nvme_sanitize_state(sstat: int) -> str:
    return {0: "never", 1: "ok", 2: "in-progress", 3: "failed", 4: "ok"}.get(sstat & 7, "unknown")


def _eta(log: dict, *keys: str) -> Optional[int]:
    for k in keys:
        if k in log:
            v = parse_int(log[k], NVME_UNREPORTED)
            if v not in (0, NVME_UNREPORTED):
                return v
    return None


def _unwrap(j: dict) -> dict:
    """nvme-cli versions differ: some nest the log under the device name."""
    if len(j) == 1:
        only = next(iter(j.values()))
        if isinstance(only, dict):
            return only
    return j


def sstat_value(v) -> Optional[int]:
    """SSTAT as an int, whether nvme-cli printed an int, a hex string, '(1) text' or an object."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, dict):
        for k in ("sstat", "raw", "value", "status", "code"):
            if k in v:
                r = sstat_value(v[k])
                if r is not None:
                    return r
        return None
    if isinstance(v, str):
        m = re.match(r"\s*\((\d+)\)", v)
        if m:
            return int(m.group(1))
        try:
            return int(v.strip(), 0)
        except ValueError:
            return None
    return None


_TEXT_STATES = (("in progress", "in-progress"), ("never been sanitized", "never"),
                ("failed", "failed"), ("completed successfully", "ok"))


def read_sanitize_log(runner: Runner, ctrl: str) -> Dict[str, object]:
    """Read the NVMe sanitize log: JSON first, then plain text, then the status sentences.

    Returns {'state': 'never'|'ok'|'in-progress'|'failed'|'unknown', 'sstat': int|None,
             'frac': 0..1, 'est': {...}, 'log': dict}.  'unknown' = could not be parsed;
    callers must never treat unknown as success.
    """
    r = runner.run(["nvme", "sanitize-log", ctrl, "-o", "json"])
    j = _unwrap(_json(r.out)) if r.ok else {}
    sstat = sstat_value(j.get("sstat")) if j else None
    sprog = parse_int(j.get("sprog"), -1) if j else -1
    if sstat is None:                                   # plain-text output fallback
        t = runner.run(["nvme", "sanitize-log", ctrl])
        txt = t.text if t.ok else ""
        m = re.search(r"\(SSTAT\)\s*:\s*(0x[0-9a-fA-F]+|\d+)", txt)
        if m:
            sstat = int(m.group(1), 0)
        m = re.search(r"\(SPROG\)\s*:\s*(0x[0-9a-fA-F]+|\d+)", txt)
        if m:
            sprog = int(m.group(1), 0)
        if sstat is None:                               # last resort: the status sentences
            low = txt.lower()
            for needle, st in _TEXT_STATES:
                if needle in low:
                    return {"state": st, "sstat": None, "frac": 0.0, "est": {}, "log": j}
    state = nvme_sanitize_state(sstat) if sstat is not None else "unknown"
    frac = min(1.0, max(0.0, sprog / 65536.0)) if sprog >= 0 else 0.0
    est = {"crypto": _eta(j, "etce", "time_crypto_erase", "est_crypto_erase_time"),
           "block": _eta(j, "etbe", "time_block_erase", "est_blk_erase_time", "est_block_erase_time"),
           "overwrite": _eta(j, "eto", "time_over_write", "est_ovrwrt_time", "est_overwrite_time")}
    return {"state": state, "sstat": sstat, "frac": frac, "est": est, "log": j}


def probe_nvme(d: Drive, runner: Runner) -> None:
    d.family = "nvme"
    ctrl = d.ctrl_path or nvme_controller_of(d.kname)
    d.ctrl_path = ctrl
    r = runner.run(["nvme", "id-ctrl", ctrl, "-o", "json"])
    idc = _json(r.out) if r.ok else {}
    if not idc:
        d.notes.append(f"Could not query the NVMe controller ({(r.err or 'no output').strip()[:120]}). "
                       "Is nvme-cli installed and are you root?")
        return
    sanicap = parse_int(idc.get("sanicap"))
    fna = parse_int(idc.get("fna"))
    oacs = parse_int(idc.get("oacs"))
    ces, bes, ows = bool(sanicap & 1), bool(sanicap & 2), bool(sanicap & 4)
    fmt_supported = bool(oacs & 2)
    fmt_crypto = bool(fna & 4)
    d.info.update({"nvme_sanicap": hex(sanicap), "nvme_fna": hex(fna), "nvme_oacs": hex(oacs),
                   "nvme_firmware": idc.get("fr", ""), "nvme_namespaces": idc.get("nn")})

    ns = _json(runner.run(["nvme", "id-ns", d.path, "-o", "json"]).out)
    flbas = parse_int(ns.get("flbas"))
    lbaf = (flbas & 0xF) | (((flbas >> 5) & 3) << 4)
    dlfeat = parse_int(ns.get("dlfeat"))
    d.info["nvme_dlfeat"] = dlfeat
    d.info["nvme_reads_zero_after_deallocate"] = (dlfeat & 7) == 1

    est_ce = est_be = est_ow = None
    if sanicap & 7:
        sl = read_sanitize_log(runner, ctrl)
        d.info["nvme_sanitize_state"] = sl["state"]
        d.sanitize_in_progress = sl["state"] == "in-progress"
        if sl["state"] == "failed":
            d.notes.append("A previous sanitize operation failed; it will be cleared automatically.")
        elif sl["state"] == "unknown":
            d.notes.append("The sanitize status of this drive could not be read; progress and completion "
                           "reporting may be limited.")
        est_ce, est_be, est_ow = sl["est"]["crypto"], sl["est"]["block"], sl["est"]["overwrite"]

    everyone = [d.path] + d.siblings
    secure_all = [d.path] + d.siblings if fna & 3 else [d.path]
    if len(everyone) > 1:
        d.notes.append("This NVMe controller exposes several namespaces ("
                       + ", ".join(everyone) + "). Sanitize erases ALL of them.")
    if sanicap & 7:
        d.notes.append("Sanitize always applies to the whole controller, including any namespaces "
                       "that are not attached to this computer.")

    M: List[Method] = []
    if ces:
        M.append(Method("nvme-sanitize-crypto", "Sanitize: Cryptographic Erase", "nvme-sanitize",
                        "The drive destroys its internal media-encryption key, making every block "
                        "unreadable. Runs inside the drive, finishes in seconds and also covers hidden "
                        "flash. NIST SP 800-88 Purge.",
                        {"ctrl": ctrl, "sanact": 4}, est_ce or 10, list(everyone)))
    if bes:
        M.append(Method("nvme-sanitize-block", "Sanitize: Block Erase", "nvme-sanitize",
                        "The drive electrically erases every flash block, including over-provisioned "
                        "and remapped blocks. Survives power loss. NIST SP 800-88 Purge.",
                        {"ctrl": ctrl, "sanact": 2}, est_be, list(everyone)))
    if fmt_supported and fmt_crypto:
        M.append(Method("nvme-format-crypto", "Format: Cryptographic Erase (SES=2)", "nvme-format",
                        "NVM Format with cryptographic erase: replaces the media-encryption key.",
                        {"ns": d.path, "ses": 2, "lbaf": lbaf}, 30, list(secure_all)))
    if fmt_supported:
        M.append(Method("nvme-format-user", "Format: User Data Erase (SES=1)", "nvme-format",
                        "NVM Format with user-data erase: the drive erases all user data. "
                        "Does not necessarily reach hidden flash; Sanitize is preferred when present.",
                        {"ns": d.path, "ses": 1, "lbaf": lbaf}, est_be, list(secure_all)))
    if ows:
        M.append(Method("nvme-sanitize-overwrite", "Sanitize: Overwrite (1 pass)", "nvme-sanitize",
                        "Overwrites all media with a fixed pattern. Slow and causes full-drive wear on "
                        "SSDs; block/crypto erase is better when available.",
                        {"ctrl": ctrl, "sanact": 3}, est_ow, list(everyone), advanced=True))
    d.methods = M


# ---------------------------------------------------------------------------
# ATA (SATA)
# ---------------------------------------------------------------------------
def parse_hdparm_identify(text: str) -> Dict[str, object]:
    info: Dict[str, object] = {"ok": ("ATA device" in text) or ("Model Number" in text)}
    for key, rx in (("model", r"Model Number:\s*(.+)"), ("serial", r"Serial Number:\s*(.+)"),
                    ("firmware", r"Firmware Revision:\s*(.+)"),
                    ("rotation", r"Nominal Media Rotation Rate:\s*(.+)")):
        m = re.search(rx, text)
        info[key] = m.group(1).strip() if m else ""

    # "Security:" section = the indented lines that follow it.
    block: List[str] = []
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if ln.strip() == "Security:" or ln.startswith("Security:"):
            for nxt in lines[i + 1:]:
                if nxt and not nxt[0].isspace():
                    break
                block.append(re.sub(r"\s+", " ", nxt.strip()))
            break
    norm = [b for b in block if b]
    joined = " | ".join(norm)
    info["security_supported"] = "supported" in norm
    info["security_enabled"] = ("enabled" in norm) and ("not enabled" not in norm)
    info["locked"] = ("locked" in norm) and ("not locked" not in norm)
    info["frozen"] = ("frozen" in norm) and ("not frozen" not in norm)
    info["enhanced"] = "supported: enhanced erase" in norm
    m = re.search(r"(\d+)min for SECURITY ERASE UNIT", joined)
    info["erase_min"] = int(m.group(1)) if m else None
    m = re.search(r"(\d+)min for ENHANCED SECURITY ERASE UNIT", joined)
    info["enhanced_min"] = int(m.group(1)) if m else None

    up = text.upper()
    info["sanitize_block"] = "BLOCK_ERASE_EXT" in up
    info["sanitize_crypto"] = "CRYPTO_SCRAMBLE_EXT" in up
    info["sanitize_overwrite"] = "OVERWRITE_EXT" in up
    info["sanitize_any"] = "SANITIZE FEATURE SET" in up or any(
        info[k] for k in ("sanitize_block", "sanitize_crypto", "sanitize_overwrite"))
    return info


def parse_hdparm_sanitize_status(text: str) -> Dict[str, object]:
    """Returns {'state': 'idle'|'in-progress'|'ok'|'failed'|'unknown', 'percent': float|None}."""
    low = text.lower()
    pct = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", low)
    if m:
        pct = float(m.group(1))
    # Strings as printed by hdparm 9.x: "SD0 Sanitize Idle", "SD1 Sanitize Frozen",
    # "SD2 Sanitize operation In Process", "SD3 Sanitize Operation Failed",
    # "Last Sanitize Operation Completed Without Error", "Last Sanitize Command completed unsuccessfully"
    if "in progress" in low or "in process" in low:
        state = "in-progress"
    elif "without error" in low:
        state = "ok"
    elif "unsuccessful" in low or "fail" in low or "error" in low:
        state = "failed"
    elif "frozen" in low:
        state = "frozen"
    elif "idle" in low:
        state = "idle"
    else:
        state = "unknown"
    return {"state": state, "percent": pct}


def probe_ata(d: Drive, runner: Runner) -> bool:
    """Returns True if the drive answered ATA IDENTIFY through hdparm."""
    r = runner.run(["hdparm", "-I", d.path])
    info = parse_hdparm_identify(r.text) if r.out else {"ok": False}
    if not info.get("ok"):
        return False
    d.family = "ata"
    d.info.update({f"ata_{k}": v for k, v in info.items()})
    d.frozen = bool(info["frozen"])
    d.locked = bool(info["locked"])
    if info["rotation"] and "solid state" in str(info["rotation"]).lower():
        d.rotational = False

    st = parse_hdparm_sanitize_status(runner.run(["hdparm", "--sanitize-status", d.path]).text) \
        if info["sanitize_any"] else {"state": "idle"}
    d.sanitize_in_progress = st["state"] == "in-progress"

    M: List[Method] = []
    U: List = []

    def add(method: Method, unavailable_reason: str = "") -> None:
        (U.append((method, unavailable_reason)) if unavailable_reason else M.append(method))

    san_block_reason = "The drive is password-locked; it must be unlocked first." if d.locked else ""
    if info["sanitize_crypto"]:
        add(Method("ata-sanitize-crypto", "Sanitize: Crypto Scramble", "ata-sanitize",
                   "The drive replaces its internal encryption key so all data becomes unreadable. "
                   "Seconds, also covers hidden flash, and works even when the BIOS froze the drive. "
                   "NIST SP 800-88 Purge.",
                   {"dev": d.path, "action": "crypto-scramble"}, 30, [d.path]), san_block_reason)
    if info["sanitize_block"]:
        add(Method("ata-sanitize-block", "Sanitize: Block Erase", "ata-sanitize",
                   "Every flash block is erased by the drive, including over-provisioned and remapped "
                   "blocks. Works even when the drive is frozen. NIST SP 800-88 Purge.",
                   {"dev": d.path, "action": "block-erase"}, None, [d.path]), san_block_reason)

    sec_reason = ""
    if not info["security_supported"]:
        sec_reason = "The drive does not support the ATA Security feature set."
    elif d.locked:
        sec_reason = "The drive is password-locked; it must be unlocked first."
    elif d.frozen:
        sec_reason = ("The drive is FROZEN (the BIOS locked its security commands at boot). "
                      "Use \u201cUnfreeze\u201d (sleep/wake) or hot-plug the drive.")
    elif info["security_enabled"]:
        sec_reason = "An ATA security password is already set on this drive; its password is needed first."
    if info["security_supported"]:
        if info["enhanced"]:
            mins = info["enhanced_min"] or info["erase_min"]
            add(Method("ata-erase-enhanced", "Security Erase (enhanced)", "ata-secure-erase",
                       "ATA ENHANCED SECURITY ERASE: the drive writes a vendor pattern to all sectors "
                       "including remapped ones, or destroys its key if it is self-encrypting.",
                       {"dev": d.path, "enhanced": True}, mins * 60 if mins else None, [d.path]), sec_reason)
        mins = info["erase_min"]
        add(Method("ata-erase-normal", "Security Erase (normal)", "ata-secure-erase",
                   "ATA SECURITY ERASE UNIT: the drive overwrites all user-addressable sectors with zeros.",
                   {"dev": d.path, "enhanced": False}, mins * 60 if mins else None, [d.path]), sec_reason)
    if info["sanitize_overwrite"]:
        add(Method("ata-sanitize-overwrite", "Sanitize: Overwrite (1 pass)", "ata-sanitize",
                   "The drive overwrites all media with a fixed pattern. Slow; on SSDs block/crypto "
                   "erase is preferred.",
                   {"dev": d.path, "action": "overwrite"}, None, [d.path], advanced=True), san_block_reason)
    d.methods = M
    d.unavailable += U
    return True


# ---------------------------------------------------------------------------
# SCSI / SAS / USB bridges that pass SANITIZE through
# ---------------------------------------------------------------------------
def probe_scsi(d: Drive, runner: Runner) -> bool:
    if not runner.have("sg_opcodes") or not runner.have("sg_sanitize"):
        return False
    supported: Dict[int, bool] = {}
    for sa in (3, 2, 1):
        r = runner.run(["sg_opcodes", "--opcode=0x48", f"--sa=0x{sa:x}", d.path])
        low = r.text.lower()
        supported[sa] = r.ok and "not supported" not in low and "does not support" not in low
    if not any(supported.values()):
        return False
    d.family = "scsi"
    M: List[Method] = []
    if supported[3]:
        M.append(Method("scsi-sanitize-crypto", "SCSI Sanitize: Cryptographic Erase", "scsi-sanitize",
                        "SCSI SANITIZE with cryptographic erase. NIST SP 800-88 Purge.",
                        {"dev": d.path, "action": "crypto"}, 30, [d.path]))
    if supported[2]:
        M.append(Method("scsi-sanitize-block", "SCSI Sanitize: Block Erase", "scsi-sanitize",
                        "SCSI SANITIZE with block erase. NIST SP 800-88 Purge.",
                        {"dev": d.path, "action": "block"}, None, [d.path]))
    if supported[1]:
        M.append(Method("scsi-sanitize-overwrite", "SCSI Sanitize: Overwrite", "scsi-sanitize",
                        "SCSI SANITIZE overwrite (zeros).",
                        {"dev": d.path, "action": "overwrite"}, None, [d.path], advanced=True))
    d.methods = M
    return True


# ---------------------------------------------------------------------------
# putting it together
# ---------------------------------------------------------------------------
def software_method(d: Drive) -> Method:
    return Method(
        "software-zero", "Software overwrite with zeros (1 pass)", "software",
        "Writes zeros to every addressable sector. Acceptable for hard disks (NIST 800-88 \u201cClear\u201d). "
        "NOT sufficient for SSDs: over-provisioned and remapped flash is unreachable from software.",
        {"dev": d.path, "pattern": "zero"}, None, [d.path], advanced=d.is_ssd, purge=False)


def probe(d: Drive, runner: Runner) -> None:
    """Fill d.methods / d.unavailable (does nothing for protected drives)."""
    d.methods, d.unavailable = [], []
    if d.protected:
        return
    if d.transport == "nvme" or d.kname.startswith("nvme"):
        probe_nvme(d, runner)
    else:
        if not probe_ata(d, runner) and not probe_scsi(d, runner):
            d.family = "none"
            d.notes.append(
                "This drive does not expose ATA or SCSI secure-erase commands to the system. "
                "This is typical for USB enclosures and virtual disks. Try connecting it directly "
                "via SATA/NVMe.")
    d.methods.append(software_method(d))


def finalize(d: Drive, by_path: Dict[str, Drive]) -> None:
    """Drop methods that would hit a protected sibling, then choose the recommendation."""
    keep: List[Method] = []
    for m in d.methods:
        bad = next(((p, by_path[p]) for p in m.affects
                    if p != d.path and p in by_path and by_path[p].protected), None)
        if bad:
            d.unavailable.append((m, f"It would also erase {bad[0]}, which is protected "
                                     f"({bad[1].protected[0]})."))
        else:
            keep.append(m)
    d.methods = keep
    for m in d.methods:
        m.recommended = False
        m.reason = ""
    hw = [m for m in d.methods if not m.advanced and m.kind != "software"]
    if hw:
        hw[0].recommended = True
        hw[0].reason = ("Preselected: the highest-ranked hardware erase this drive reports as supported "
                        f"(estimated time: {human_time(hw[0].est_seconds)}).")
    elif d.frozen or d.locked:
        d.notes.append("The drive's hardware erase is blocked right now (frozen or password-locked). "
                       "Fix that first rather than falling back to a software overwrite.")
    else:
        sw = next((m for m in d.methods if m.kind == "software"), None)
        if sw is not None and not d.is_ssd:
            sw.recommended = True
            sw.reason = ("No hardware erase command is available for this hard disk, so a software "
                         "overwrite is the best remaining option.")
        elif sw is not None:
            d.notes.append("No hardware secure-erase is available for this SSD. A software overwrite "
                           "exists under \u201cAdvanced\u201d but cannot reach hidden flash, so it is "
                           "never selected automatically.")
