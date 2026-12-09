"""
SSD WriteWatch v5 - system SSD only

Scope
- Finds the physical disk that hosts the system drive (normally C:) and monitors ONLY
  that disk. Other drives are never listed, recorded or shown.
- Exact writes: Windows' write counter for that one physical disk.
- SMART as the primary health source: lifetime host writes, life used, spare,
  temperature, power-on hours, unsafe shutdowns, media errors, NAND writes when the
  drive reports them. NVMe drives are read natively through Windows (no extra
  software); SATA SSDs use smartctl (smartmontools) when installed.
- App attribution is evidence-only: an app's writes count toward the SSD only for the
  share of its open files that live on the SSD. Apps proven to work elsewhere are
  excluded (only an aggregate "elsewhere" total is kept, never per-app, never per-drive).
  Apps with no evidence are "unverified" and are not charged to the SSD.

Install:   pip install psutil pystray pillow customtkinter
Run:       Launch_SSD_Monitor_v5.bat   (or: pythonw ssd_write_monitor_v5.py)
Diagnose:  python ssd_write_monitor_v5.py --check
"""
import csv
import datetime as dt
import json
import logging
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

APP_NAME = "SSD WriteWatch"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
DB_PATH = os.path.join(HOME, "ssd_write_monitor.db")
LOG_PATH = os.path.join(HOME, "ssd_writewatch.log")
SCHEMA_VERSION = "5"

SAMPLE_INTERVAL = 5             # seconds between samples
FLUSH_INTERVAL = 30             # seconds between database writes
VERIFY_INTERVAL = 60            # seconds between cheap "is C: still on the same disk" checks
SMART_INTERVAL = 300            # seconds between SMART reads
DEFAULT_ALERT_GB = 5.0          # per-app daily alert threshold (scaled estimate)
LOOKUP_MIN_DELTA = 64 * 1024    # inspect open files only for apps that wrote at least this much
LOOKUP_BUDGET_S = 2.5           # max seconds per sample spent inspecting open files
LOOKUP_TTL = 15                 # seconds an open-file reading counts as fresh
EVIDENCE_MAX_AGE = 120          # seconds a stale reading may still be reused
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

ACCENT = "#3b82f6"
WARM = "#f59e0b"
RED = "#dc2626"
GREEN = "#10b981"
CARD = ("#ffffff", "#262626")   # (light, dark)
MUTED = ("#6b7280", "#9ca3af")
INK = ("#111827", "#e5e7eb")
FONT = "Segoe UI"

FRIENDLY = {
    "msedge.exe": "Microsoft Edge", "chrome.exe": "Google Chrome",
    "firefox.exe": "Mozilla Firefox", "brave.exe": "Brave Browser", "opera.exe": "Opera",
    "searchindexer.exe": "Windows Search Indexer", "msmpeng.exe": "Windows Defender",
    "onedrive.exe": "OneDrive", "dropbox.exe": "Dropbox", "svchost.exe": "Windows Services",
    "system": "Windows System", "explorer.exe": "File Explorer", "code.exe": "VS Code",
    "teams.exe": "Microsoft Teams", "ms-teams.exe": "Microsoft Teams", "spotify.exe": "Spotify",
    "discord.exe": "Discord", "steam.exe": "Steam", "steamwebhelper.exe": "Steam (web helper)",
    "outlook.exe": "Outlook", "winword.exe": "Word", "excel.exe": "Excel",
    "python.exe": "Python", "pythonw.exe": "Python (windowless)",
}

log = logging.getLogger("writewatch")


# ======================================================================= utils
def setup_logging():
    try:
        handler = RotatingFileHandler(LOG_PATH, maxBytes=500_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    except Exception:
        log.addHandler(logging.NullHandler())


def fmt(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def friendly(exe):
    return FRIENDLY.get(exe.lower(), exe)


def shorten(s, n):
    return s if len(s) <= n else s[: n - 1] + "..."


def time_text(seconds):
    m = int(seconds // 60)
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def fatal(message):
    """Report a startup problem where the user can see it (pythonw has no console)."""
    log.error("FATAL: %s", message)
    print(f"{APP_NAME}: {message}", file=sys.stderr)
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror(APP_NAME, f"{message}\n\nDetails are in:\n{LOG_PATH}")
        root.destroy()
    except Exception:
        pass
    sys.exit(1)


_MUTEX = None


def already_running():
    global _MUTEX
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes as w
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
        k32.CreateMutexW.restype = w.HANDLE
        _MUTEX = k32.CreateMutexW(None, False, "Local\\SSDWriteWatchSingleInstance")
        return ctypes.get_last_error() == 183
    except Exception:
        return False


# ================================================================== database
def _quarantine_db():
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        src = DB_PATH + suffix
        if os.path.exists(src):
            try:
                os.replace(src, f"{DB_PATH}.corrupt-{stamp}{suffix}")
            except OSError:
                log.exception("could not move corrupt database file %s", src)
    log.error("database was damaged; moved aside as *.corrupt-%s and starting fresh", stamp)


def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.execute("PRAGMA busy_timeout = 15000")
    con.execute("CREATE TABLE IF NOT EXISTS ssd_daily("
                "day TEXT PRIMARY KEY, disk_bytes INTEGER DEFAULT 0, verified INTEGER DEFAULT 0, "
                "unverified INTEGER DEFAULT 0, elsewhere INTEGER DEFAULT 0, seconds INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE IF NOT EXISTS ssd_app_daily("
                "day TEXT, name TEXT, bytes INTEGER, PRIMARY KEY(day, name))")
    con.execute("CREATE TABLE IF NOT EXISTS ssd_smart("
                "ts INTEGER PRIMARY KEY, host_bytes INTEGER, read_bytes INTEGER, nand_bytes INTEGER, "
                "poh INTEGER, temp INTEGER, used INTEGER, spare INTEGER, cycles INTEGER, "
                "unsafe INTEGER, media_errors INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    return con


def init_db():
    """Open the database, verify it, recover from corruption, enable WAL."""
    for attempt in (1, 2):
        con = None
        try:
            con = db_connect()
            ok = con.execute("PRAGMA quick_check").fetchone()
            if not ok or ok[0] != "ok":
                raise sqlite3.DatabaseError(f"quick_check failed: {ok}")
            try:
                con.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
            con.execute("INSERT INTO settings VALUES('schema', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (SCHEMA_VERSION,))
            con.execute("DELETE FROM ssd_smart WHERE ts < ?", (int(time.time()) - 800 * 86400,))
            con.commit()
            con.close()
            return
        except sqlite3.DatabaseError:
            log.exception("database check failed (attempt %d)", attempt)
            try:
                if con:
                    con.close()
            except Exception:
                pass
            if attempt == 2:
                raise
            _quarantine_db()


def get_setting(con, key, default):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    try:
        con = db_connect()
        con.execute("INSERT INTO settings VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        con.commit()
        con.close()
    except sqlite3.Error:
        log.exception("could not save setting %s", key)


def migrate_legacy(con, disk_key):
    """One-time import of the exact per-disk history from v3/v4 (this disk only)."""
    if get_setting(con, "migrated_v5", ""):
        return
    try:
        for day, b in con.execute("SELECT day, bytes FROM dev_disk_writes WHERE disk=?",
                                  (disk_key,)).fetchall():
            con.execute("INSERT OR IGNORE INTO ssd_daily(day, disk_bytes) VALUES(?,?)", (day, b))
    except sqlite3.OperationalError:
        pass
    try:
        for r in con.execute("SELECT ts, host_bytes, poh, temp, used FROM smart_samples "
                             "WHERE disk=?", (disk_key,)).fetchall():
            con.execute("INSERT OR IGNORE INTO ssd_smart(ts, host_bytes, poh, temp, used) "
                        "VALUES(?,?,?,?,?)", r)
    except sqlite3.OperationalError:
        pass
    con.execute("INSERT INTO settings VALUES('migrated_v5','1') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
    con.commit()


# ============================================================ Windows storage
_K32 = None


def _k32():
    global _K32
    if _K32 is None:
        import ctypes
        from ctypes import wintypes as w
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
        k.CreateFileW.restype = w.HANDLE
        k.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD,
                                      ctypes.POINTER(w.DWORD), w.LPVOID]
        k.DeviceIoControl.restype = w.BOOL
        k.CloseHandle.argtypes = [w.HANDLE]
        k.CloseHandle.restype = w.BOOL
        _K32 = k
    return _K32


def _open_device(path, access=0):
    import ctypes
    h = _k32().CreateFileW(path, access, 3, None, 3, 0, None)
    if h is None or h == ctypes.c_void_p(-1).value:
        return None
    return h


def ioctl_device_number(letter):
    """Physical disk number hosting a drive letter (IOCTL_STORAGE_GET_DEVICE_NUMBER)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes as w
        h = _open_device(f"\\\\.\\{letter}:")
        if h is None:
            return None
        try:
            buf = (w.DWORD * 3)()
            got = w.DWORD()
            ok = _k32().DeviceIoControl(h, 0x002D1080, None, 0, ctypes.byref(buf),
                                        ctypes.sizeof(buf), ctypes.byref(got), None)
            return int(buf[1]) if ok and buf[0] == 7 else None   # 7 = FILE_DEVICE_DISK
        finally:
            _k32().CloseHandle(h)
    except Exception:
        return None


def seek_penalty(num):
    """True = spinning disk, False = SSD, None = unknown."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes as w

        class Query(ctypes.Structure):
            _fields_ = [("PropertyId", w.DWORD), ("QueryType", w.DWORD),
                        ("Extra", ctypes.c_ubyte * 1)]

        class Descriptor(ctypes.Structure):
            _fields_ = [("Version", w.DWORD), ("Size", w.DWORD), ("Incurs", ctypes.c_ubyte)]

        h = _open_device(f"\\\\.\\PhysicalDrive{num}")
        if h is None:
            return None
        try:
            q, d, got = Query(7, 0), Descriptor(), w.DWORD()
            ok = _k32().DeviceIoControl(h, 0x002D1400, ctypes.byref(q), ctypes.sizeof(q),
                                        ctypes.byref(d), ctypes.sizeof(d), ctypes.byref(got), None)
            return bool(d.Incurs) if ok else None
        finally:
            _k32().CloseHandle(h)
    except Exception:
        return None


def letters_on_disk(psutil_mod, num, system_letter):
    """All drive letters that live on physical disk `num` (always includes the system drive)."""
    letters = {system_letter}
    try:
        parts = psutil_mod.disk_partitions(all=False)
    except Exception:
        parts = []
    for p in parts:
        mp = p.mountpoint or ""
        letter = mp[:1].upper()
        if letter.isalpha() and mp[1:2] == ":" and letter not in letters:
            if ioctl_device_number(letter) == num:
                letters.add(letter)
    return letters


PS_ONE_DISK = r"""
$d = Get-PhysicalDisk | Where-Object { $_.DeviceId -eq '%NUM%' } | Select-Object -First 1
if ($d) { [PSCustomObject]@{ Name=[string]$d.FriendlyName; Serial=[string]$d.SerialNumber;
  Media=[string]$d.MediaType; Bus=[string]$d.BusType; Spindle=[string]$d.SpindleSpeed;
  Size=[string]$d.Size; Health=[string]$d.HealthStatus } | ConvertTo-Json -Compress }
"""

PS_RELIABILITY = r"""
$d = Get-PhysicalDisk | Where-Object { $_.DeviceId -eq '%NUM%' } | Select-Object -First 1
$c = $d | Get-StorageReliabilityCounter -ErrorAction SilentlyContinue
if ($c) { [PSCustomObject]@{ Temp=$c.Temperature; Wear=$c.Wear; Poh=$c.PowerOnHours } |
  ConvertTo-Json -Compress }
"""


def run_powershell(script, timeout=45):
    out = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-Command", script],
        capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
    return out.stdout


def classify(media, bus, spindle):
    """Return 'SSD', 'HDD' or 'Unknown'."""
    m = (media or "").strip().lower()
    if m in ("ssd", "scm"):
        return "SSD"
    if m == "hdd":
        return "HDD"
    if (bus or "").strip().lower() == "nvme":
        return "SSD"
    try:
        s = int(str(spindle).strip())
    except (TypeError, ValueError):
        s = None
    if s == 0:
        return "SSD"
    if s and s < 4294967295:
        return "HDD"
    return "Unknown"


class DetectError(Exception):
    pass


def detect_system_drive(psutil_mod):
    """Identify the physical disk behind the system drive. Nothing else is examined."""
    letter = (os.environ.get("SystemDrive") or "C:")[:1].upper()
    num = ioctl_device_number(letter)
    if num is None:
        try:
            names = list((psutil_mod.disk_io_counters(perdisk=True) or {}).keys())
        except Exception:
            names = []
        phys = [int(m.group(1)) for n in names for m in [re.fullmatch(r"PhysicalDrive(\d+)", n)] if m]
        if len(phys) == 1:
            num = phys[0]
        else:
            raise DetectError(
                f"Could not map {letter}: to a physical disk (it may be a RAID, Storage Spaces or "
                "virtual volume). Run Diagnose_SSD_Monitor.bat for details.")
    info = {}
    try:
        raw = run_powershell(PS_ONE_DISK.replace("%NUM%", str(int(num)))).strip()
        info = json.loads(raw) if raw else {}
    except Exception as exc:
        log.warning("PowerShell disk query failed: %r", exc)
    name = (info.get("Name") or f"Disk {num}").strip()
    serial = (info.get("Serial") or "").strip()
    media = classify(info.get("Media"), info.get("Bus"), info.get("Spindle"))
    if media == "Unknown":
        sp = seek_penalty(num)
        if sp is not None:
            media = "HDD" if sp else "SSD"
    size = str(info.get("Size", "")).strip()
    return {
        "key": f"{name}|{serial}" if serial else f"{name}#{num}",
        "num": int(num), "name": name, "serial": serial, "media": media,
        "bus": (info.get("Bus") or "").strip(),
        "size": int(size) if size.isdigit() else 0,
        "letter": letter,
        "letters": sorted(letters_on_disk(psutil_mod, num, letter)),
        "windows_health": (info.get("Health") or "").strip(),
    }


# ===================================================================== SMART
def empty_info():
    return {"host_bytes": None, "read_bytes": None, "nand_bytes": None, "poh": None, "temp": None,
            "used": None, "spare": None, "spare_thr": None, "cycles": None, "unsafe": None,
            "media_errors": None, "crit_warn": None, "passed": None, "source": "", "note": "",
            "error": None}


def _u(raw, off, n):
    return int.from_bytes(raw[off:off + n], "little")


def parse_nvme_health(raw):
    """Decode the 512-byte NVMe SMART / Health Information log page."""
    if not raw or len(raw) < 200:
        return None
    kelvin = _u(raw, 1, 2)
    info = empty_info()
    info.update(
        crit_warn=raw[0], temp=(kelvin - 273) if kelvin else None, spare=raw[3], spare_thr=raw[4],
        used=raw[5], read_bytes=_u(raw, 32, 16) * 512000, host_bytes=_u(raw, 48, 16) * 512000,
        cycles=_u(raw, 112, 16), poh=_u(raw, 128, 16), unsafe=_u(raw, 144, 16),
        media_errors=_u(raw, 160, 16), passed=(raw[0] == 0),
        source="NVMe health log (Windows)")
    if not any((info["host_bytes"], info["poh"], info["temp"], info["cycles"])):
        return None                                           # all zeros: not a real reply
    return info


def read_nvme_native(num):
    """Read the NVMe health log straight from Windows. Needs Administrator rights."""
    if os.name != "nt":
        return None, "not Windows"
    try:
        import ctypes
        from ctypes import wintypes as w
        h = _open_device(f"\\\\.\\PhysicalDrive{num}", 0xC0000000)       # GENERIC_READ|WRITE
        if h is None:
            return None, "cannot open the drive (run as Administrator)"
        try:
            last = "no reply"
            for prop_id in (50, 49):          # StorageDevice/AdapterProtocolSpecificProperty
                spsd = 40                      # STORAGE_PROTOCOL_SPECIFIC_DATA (10 DWORDs)
                total = 8 + spsd + 512
                buf = (ctypes.c_ubyte * total)()
                struct.pack_into("<II", buf, 0, prop_id, 0)               # id, standard query
                struct.pack_into("<10I", buf, 8, 3, 2, 2, 0, spsd, 512, 0, 0, 0, 0)
                got = w.DWORD()
                ok = _k32().DeviceIoControl(h, 0x002D1400, buf, total, buf, total,
                                            ctypes.byref(got), None)
                if not ok:
                    last = f"query refused (Windows error {ctypes.get_last_error()})"
                    continue
                off = struct.unpack_from("<I", buf, 8 + 16)[0]            # ProtocolDataOffset
                start = 8 + off
                if start + 512 > total:
                    last = "unexpected reply size"
                    continue
                info = parse_nvme_health(bytes(buf[start:start + 512]))
                if info:
                    return info, None
                last = "empty reply"
            return None, last
        finally:
            _k32().CloseHandle(h)
    except Exception as exc:
        return None, f"{exc}"


def find_smartctl():
    for c in (os.path.join(APP_DIR, "smartctl.exe"), shutil.which("smartctl"),
              r"C:\Program Files\smartmontools\bin\smartctl.exe",
              r"C:\Program Files (x86)\smartmontools\bin\smartctl.exe"):
        if c and os.path.isfile(c):
            return c
    return None


def parse_smartctl(js):
    """Extract what we need from smartctl --json output (NVMe or ATA)."""
    info = empty_info()
    info["source"] = "smartctl"
    info["passed"] = (js.get("smart_status") or {}).get("passed")
    info["temp"] = (js.get("temperature") or {}).get("current")
    info["poh"] = (js.get("power_on_time") or {}).get("hours")
    nv = js.get("nvme_smart_health_information_log")
    if isinstance(nv, dict):
        if isinstance(nv.get("data_units_written"), int):
            info["host_bytes"] = nv["data_units_written"] * 512000
        if isinstance(nv.get("data_units_read"), int):
            info["read_bytes"] = nv["data_units_read"] * 512000
        info.update(used=nv.get("percentage_used"), spare=nv.get("available_spare"),
                    spare_thr=nv.get("available_spare_threshold"), cycles=nv.get("power_cycles"),
                    unsafe=nv.get("unsafe_shutdowns"), media_errors=nv.get("media_errors"),
                    crit_warn=nv.get("critical_warning"))
        if info["temp"] is None:
            info["temp"] = nv.get("temperature")
        if info["poh"] is None:
            info["poh"] = nv.get("power_on_hours")
    table = (js.get("ata_smart_attributes") or {}).get("table") or []
    if table:
        block = js.get("logical_block_size") or 512
        by_id = {a.get("id"): a for a in table if isinstance(a, dict)}

        def raw_of(aid):
            v = ((by_id.get(aid) or {}).get("raw") or {}).get("value")
            return v if isinstance(v, int) else None

        for aid in (241, 246, 225):                       # lifetime host writes
            a = by_id.get(aid) or {}
            raw = raw_of(aid)
            if raw:
                name = (a.get("name") or "").lower()
                if "32mib" in name:
                    mult = 32 * 2 ** 20
                elif "gib" in name:
                    mult = 2 ** 30
                elif name.endswith("_gb") or "_gb_" in name:
                    mult = 10 ** 9
                elif "mib" in name:
                    mult = 2 ** 20
                else:
                    mult = block
                info["host_bytes"] = raw * mult
                break
        raw = raw_of(242)
        if raw:
            info["read_bytes"] = raw * block
        for aid, a in by_id.items():                      # NAND/flash writes -> write amplification
            name = (a.get("name") or "").lower()
            raw = raw_of(aid)
            if raw and ("nand" in name or "flash" in name) and "write" in name:
                info["nand_bytes"] = raw * (2 ** 30 if ("gib" in name or "1gib" in name) else block)
                break
        for aid in (231, 233, 177, 202, 169):             # normalized value = % life remaining
            v = (by_id.get(aid) or {}).get("value")
            if isinstance(v, int) and 0 < v <= 100:
                info["used"] = 100 - v
                info["note"] = f"life used derived from attribute {aid} (approximate)"
                break
        info["cycles"] = raw_of(12) if info["cycles"] is None else info["cycles"]
        info["unsafe"] = raw_of(174) or raw_of(192) if info["unsafe"] is None else info["unsafe"]
        bad = (raw_of(5) or 0) + (raw_of(187) or 0)
        info["media_errors"] = bad if info["media_errors"] is None else info["media_errors"]
        if info["poh"] is None:
            info["poh"] = raw_of(9)
        if info["temp"] is None:
            t = raw_of(194) or raw_of(190)
            if t is not None:
                info["temp"] = t & 0xFF
    return info


def read_smartctl(smartctl, num):
    last_err = "no SMART data returned"
    for extra in ([], ["-d", "nvme"], ["-d", "sat"]):
        cmd = [smartctl, "-a", "-j", *extra, f"/dev/pd{num}"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=40,
                                 creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            last_err = "smartctl timed out"
            continue
        except OSError as exc:
            return None, f"cannot run smartctl: {exc}"
        try:
            js = json.loads(out.stdout or "{}")
        except ValueError:
            last_err = "unreadable smartctl output"
            continue
        info = parse_smartctl(js)
        if any(info[k] is not None for k in ("host_bytes", "poh", "temp", "used", "passed")):
            return info, None
        msgs = " ".join(m.get("string", "") for m in (js.get("smartctl") or {}).get("messages", [])
                        if isinstance(m, dict)).lower()
        if "permission" in msgs or "access" in msgs or "denied" in msgs:
            last_err = "access denied: run as Administrator"
        elif msgs:
            last_err = shorten(msgs, 120)
    return None, last_err


def read_windows_reliability(num):
    try:
        raw = run_powershell(PS_RELIABILITY.replace("%NUM%", str(int(num)))).strip()
        r = json.loads(raw) if raw else None
    except Exception:
        log.warning("Windows reliability counters unavailable", exc_info=True)
        return None
    if not isinstance(r, dict):
        return None
    info = empty_info()
    info.update(temp=r.get("Temp"), used=r.get("Wear"), poh=r.get("Poh"),
                source="Windows reliability counters",
                note="No host-write counter available from this source")
    return info


def read_health(drive):
    """Best available SMART reading. Returns an info dict (never raises)."""
    errors = []
    if (drive.get("bus") or "").lower() in ("nvme", ""):
        info, err = read_nvme_native(drive["num"])
        if info:
            return info
        errors.append(f"native NVMe: {err}")
    sc = find_smartctl()
    if sc:
        info, err = read_smartctl(sc, drive["num"])
        if info:
            return info
        errors.append(f"smartctl: {err}")
    else:
        errors.append("smartctl not installed (winget install smartmontools)")
    info = read_windows_reliability(drive["num"])
    if info:
        info["error"] = "; ".join(errors)
        return info
    info = empty_info()
    info["error"] = "; ".join(errors) or "no SMART source available"
    info["source"] = "none"
    return info


def health_state(info):
    """(text, level) with level in ok / bad / unknown."""
    if not info or all(info.get(k) is None for k in ("host_bytes", "temp", "used", "passed", "poh")):
        return "n/a", "unknown"
    problems = []
    if info.get("passed") is False:
        problems.append("SMART failing")
    if info.get("crit_warn"):
        problems.append("critical warning")
    sp, thr = info.get("spare"), info.get("spare_thr")
    if sp is not None and thr is not None and sp <= thr:
        problems.append("spare low")
    if (info.get("media_errors") or 0) > 0:
        problems.append("media errors")
    if (info.get("used") or 0) >= 90:
        problems.append("worn")
    if (info.get("temp") or 0) >= 70:
        problems.append("hot")
    return (("Attention: " + ", ".join(problems)), "bad") if problems else ("Healthy", "ok")


# ==================================================================== helpers
def calibration_factor(app_total, disk_total):
    """Scale factor (never above 1) that caps app-reported I/O at the real disk total."""
    if app_total <= 0 or disk_total <= 0:
        return 1.0
    return min(1.0, disk_total / app_total)


def smart_delta(points, start_ts):
    """Bytes written per SMART between a reference sample and the latest one."""
    if len(points) < 2:
        return None
    pre = [p for p in points if p[0] < start_ts]
    inside = [p for p in points if p[0] >= start_ts]
    if not inside:
        return None
    ref = pre[-1] if pre and start_ts - pre[-1][0] <= 1800 else inside[0]
    last = inside[-1]
    if last[0] == ref[0]:
        return None
    delta = last[1] - ref[1]
    return delta if delta >= 0 else None


def smart_daily_deltas(samples, today, ndays):
    """[(date, bytes or None)] for the last ndays, from SMART host-write samples (ts, bytes)."""
    first, last = {}, {}
    for ts, hb in samples:
        d = dt.date.fromtimestamp(ts)
        first.setdefault(d, (ts, hb))
        last[d] = (ts, hb)
    deltas, prev = {}, None
    for d in sorted(last):
        ref = prev if prev is not None else first[d]
        delta = last[d][1] - ref[1]
        deltas[d] = delta if delta >= 0 else None
        prev = last[d]
    return [(today - dt.timedelta(days=i), deltas.get(today - dt.timedelta(days=i)))
            for i in range(ndays - 1, -1, -1)]


def endurance_outlook(host_bytes, used, rated_bytes, per_day):
    """(years, basis) until rated endurance at the current write rate, or None."""
    if not per_day or per_day <= 0 or not host_bytes:
        return None
    if rated_bytes:
        total, basis = rated_bytes, "rated TBW"
    elif used and used >= 2:
        total, basis = host_bytes / (used / 100.0), "SMART life used"
    else:
        return None
    return max(0.0, total - host_bytes) / per_day / 365.25, basis


def reconcile_text(apps, disk, smart, coverage):
    """Plain-language comparison of the three write figures."""
    lines = []
    if disk <= 0:
        return ["Not enough disk-counter data yet. Leave the app running for a while."]
    if apps <= 0:
        lines.append("No app writes could be tied to the SSD yet.")
    else:
        ratio = apps / disk
        if ratio > 2.0:
            lines.append(
                f"Apps report {ratio:.1f}x more than the SSD actually received. Much of what apps "
                "count is cached or overwritten data, or not disk I/O at all (pipes and network "
                "traffic are counted too). The app figures are scaled down to the real disk total.")
        elif ratio < 0.5:
            lines.append(
                f"The SSD received {1 / ratio:.1f}x more than apps account for. The rest is "
                "typically file-system metadata, paging, short-lived programs, or apps that could "
                "not be inspected.")
        else:
            lines.append(f"App-reported writes and the disk counter are in the same range "
                         f"(ratio {ratio:.2f}), so they are comparable.")
    if smart is None:
        lines.append("SMART host-write delta is not available for this period yet.")
    else:
        sr = smart / disk
        if 0.8 <= sr <= 1.25:
            lines.append(f"The drive's own SMART counter agrees with the Windows counter "
                         f"(ratio {sr:.2f}).")
        else:
            lines.append(f"SMART differs from the Windows counter (ratio {sr:.2f}). SMART updates "
                         "in coarse steps and also counts writes made while this app was not "
                         "running, so compare over a longer period.")
    if coverage < 0.7:
        lines.append(f"Only {coverage:.0%} of app I/O could be placed on or off the SSD; the rest "
                     "had no evidence and is not charged to it.")
    return lines


# ================================================================ diagnostics
def run_check():
    """Console diagnostics: python ssd_write_monitor_v5.py --check"""
    setup_logging()
    problems = 0
    print(f"{APP_NAME} diagnostics\n" + "-" * 54)
    print(f"Python        : {sys.version.split()[0]}  ({sys.executable})")
    if sys.version_info < (3, 8):
        print("  PROBLEM: Python 3.8 or newer is required.")
        problems += 1
    psutil_mod = None
    for mod, pipname in (("psutil", "psutil"), ("pystray", "pystray"), ("PIL", "pillow"),
                         ("customtkinter", "customtkinter"), ("tkinter", None)):
        try:
            m = __import__(mod)
            if mod == "psutil":
                psutil_mod = m
            print(f"Module {mod:<13}: OK")
        except Exception as exc:
            hint = (f"  ->  py -m pip install {pipname}" if pipname
                    else "  ->  reinstall Python with the tcl/tk option ticked")
            print(f"Module {mod:<13}: MISSING ({exc}){hint}")
            problems += 1
    print(f"Administrator : {'yes' if is_admin() else 'NO (SMART and some process details limited)'}")
    try:
        init_db()
        print(f"Database      : OK ({DB_PATH})")
    except Exception as exc:
        print(f"Database      : PROBLEM ({exc})")
        problems += 1
    if psutil_mod is None:
        print("Cannot test the drive without psutil.")
    else:
        try:
            d = detect_system_drive(psutil_mod)
            print(f"System drive  : {d['letter']}:  ->  Disk {d['num']}: {d['name']}")
            print(f"Type          : {d['media']}  (bus: {d['bus'] or 'unknown'}, size {fmt(d['size'])})")
            print(f"Letters on it : {', '.join(x + ':' for x in d['letters'])}")
            try:
                c = (psutil_mod.disk_io_counters(perdisk=True) or {}).get(f"PhysicalDrive{d['num']}")
                print("Disk counter  : " + (f"OK (lifetime this boot: {fmt(c.write_bytes)} written)"
                                           if c else "MISSING (try: diskperf -y)"))
            except Exception as exc:
                print(f"Disk counter  : PROBLEM ({exc})")
            info, err = read_nvme_native(d["num"])
            print("SMART native  : " + (f"OK (host writes {fmt(info['host_bytes'])}, life used "
                                       f"{info['used']}%, {info['temp']} C)" if info else f"unavailable - {err}"))
            sc = find_smartctl()
            print(f"smartctl      : {sc or 'not installed (optional for NVMe, needed for SATA SMART)'}")
            if sc:
                info, err = read_smartctl(sc, d["num"])
                print("SMART smartctl: " + (f"OK (host writes "
                                           f"{fmt(info['host_bytes']) if info['host_bytes'] else 'n/a'})"
                                           if info else f"unavailable - {err}"))
            if d["media"] != "SSD":
                print(f"  NOTE: the system drive is reported as '{d['media']}', not an SSD.")
        except DetectError as exc:
            print(f"System drive  : PROBLEM - {exc}")
            problems += 1
        except Exception as exc:
            print(f"System drive  : PROBLEM ({exc!r})")
            problems += 1
    print("-" * 54)
    print("Result: " + ("READY" if not problems else f"{problems} problem(s) must be fixed"))
    print(f"Log file: {LOG_PATH}")
    return 1 if problems else 0


if "--check" in sys.argv:
    sys.exit(run_check())

# --------------------------------------------------- third-party / GUI imports
try:
    import psutil
    import pystray
    import customtkinter as ctk
    import tkinter as tk
    from tkinter import filedialog
    from PIL import Image, ImageDraw
    IMPORT_ERROR = None
except Exception as _exc:
    IMPORT_ERROR = _exc

if IMPORT_ERROR is not None:
    setup_logging()
    fatal(f"A required component is missing or broken: {IMPORT_ERROR}\n\n"
          "Fix: open Command Prompt and run\n"
          "py -m pip install psutil pystray pillow customtkinter\n"
          "(Launch_SSD_Monitor_v5.bat does this for you.)")


# ================================================================== sampler
class Sampler(threading.Thread):
    """Watches the system SSD only."""

    def __init__(self, on_alert, alert_gb):
        super().__init__(daemon=True, name="sampler")
        self.on_alert = on_alert
        self.alert_gb = alert_gb
        self.stop_flag = threading.Event()
        self.lock = threading.Lock()
        self.prev = {}
        self.prev_disk = None
        self.last_mono = None
        self.acc = {}                   # (day, app) -> verified bytes on the SSD
        self.daily = {}                 # day -> [disk, verified, unverified, elsewhere, seconds]
        self.alerted = set()
        self.first = True
        self.drive = None
        self.letters = set()
        self.detect_error = None
        self.last_detect = 0.0
        self.last_verify = 0.0
        self.evidence = {}              # pid -> (time, create_time, (ssd_files, other_files))
        self.smart_info = {}
        self.force_smart = False
        self.heartbeat = time.time()
        self.errors = 0
        self.last_error = ""
        self.denied = 0

    def adopt(self, old):
        with old.lock:
            self.acc, self.daily = dict(old.acc), {k: list(v) for k, v in old.daily.items()}
        self.drive, self.letters, self.detect_error = old.drive, old.letters, old.detect_error
        self.smart_info, self.alerted, self.errors = old.smart_info, old.alerted, old.errors

    def fail(self, stage):
        self.errors += 1
        self.last_error = f"{stage}: {sys.exc_info()[1]!r}"
        log.exception("sampler stage '%s' failed", stage)

    # ---- the system drive
    def detect(self, con):
        self.last_detect = self.last_verify = time.time()
        try:
            drive = detect_system_drive(psutil)
        except DetectError as exc:
            self.drive, self.detect_error = None, str(exc)
            log.error("system drive detection failed: %s", exc)
            return
        self.drive, self.letters, self.detect_error = drive, set(drive["letters"]), None
        self.prev_disk = None
        log.info("monitoring Disk %s (%s, %s) hosting %s", drive["num"], drive["name"],
                 drive["media"], ",".join(drive["letters"]))
        migrate_legacy(con, drive["key"])

    def verify(self, con):
        """Cheap check that the system drive is still on the same physical disk."""
        self.last_verify = time.time()
        if not self.drive:
            return
        num = ioctl_device_number(self.drive["letter"])
        if num is not None and num != self.drive["num"]:
            log.warning("system drive moved from Disk %s to Disk %s; re-detecting",
                        self.drive["num"], num)
            self.detect(con)
        else:
            self.letters = letters_on_disk(psutil, self.drive["num"], self.drive["letter"])

    # ---- evidence-only attribution
    @staticmethod
    def _letter(path):
        return path[0].upper() if path and len(path) > 1 and path[1] == ":" else None

    def evidence_for(self, p, delta, now, deadline):
        """(files on the SSD, files elsewhere) for a process, or None without evidence."""
        pid, ct = p.info["pid"], p.info["create_time"]
        cached = self.evidence.get(pid)
        usable = cached is not None and cached[1] == ct
        if usable and now - cached[0] < LOOKUP_TTL:
            return cached[2]
        if delta >= LOOKUP_MIN_DELTA and time.monotonic() < deadline:
            ssd = other = 0
            try:
                for f in p.open_files():
                    letter = self._letter(f.path)
                    if letter is None:
                        continue
                    if letter in self.letters:
                        ssd += 1
                    else:
                        other += 1
                ev = (ssd, other)
                self.evidence[pid] = (now, ct, ev)
                return ev
            except Exception:
                pass
        if usable and now - cached[0] < EVIDENCE_MAX_AGE:
            return cached[2]
        return None

    def _day(self, day):
        return self.daily.setdefault(day, [0, 0, 0, 0, 0.0])

    def attribute(self, day, name, delta, ev):
        """Charge only the SSD's share of an app's writes; never guess."""
        with self.lock:
            d = self._day(day)
            if ev is None or sum(ev) == 0:
                d[2] += delta                                   # unverified
                return
            ssd, other = ev
            if ssd == 0:
                d[3] += delta                                   # proven to be elsewhere
                return
            share = delta * ssd // (ssd + other)
            d[1] += share
            d[3] += delta - share
            k = (day, name)
            self.acc[k] = self.acc.get(k, 0) + share

    # ---- sampling
    def sample(self):
        if not self.drive:
            return
        day = dt.date.today().isoformat()
        now, mono = time.time(), time.monotonic()
        elapsed = min(60.0, mono - self.last_mono) if self.last_mono else 0.0
        self.last_mono = mono

        seen, active, denied = {}, [], 0
        for p in psutil.process_iter(["pid", "name", "create_time"]):
            try:
                w = p.io_counters().write_bytes
                key = (p.info["pid"], p.info["create_time"])
            except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess,
                    AttributeError, OSError):
                denied += 1
                continue
            seen[key] = w
            if key in self.prev:
                delta = w - self.prev[key]
            elif self.first:
                delta = 0
            else:
                delta = w
            if delta > 0:
                active.append((p, p.info["name"] or "unknown", delta))
        self.prev = seen
        self.first = False
        self.denied = denied

        with self.lock:
            self._day(day)[4] += elapsed
        try:
            c = (psutil.disk_io_counters(perdisk=True) or {}).get(f"PhysicalDrive{self.drive['num']}")
        except Exception:
            c = None
        if c is not None:
            if self.prev_disk is not None and c.write_bytes > self.prev_disk:
                with self.lock:
                    self._day(day)[0] += c.write_bytes - self.prev_disk
            self.prev_disk = c.write_bytes

        active.sort(key=lambda t: t[2], reverse=True)           # biggest writers first
        deadline = time.monotonic() + LOOKUP_BUDGET_S
        for p, name, delta in active:
            self.attribute(day, name, delta, self.evidence_for(p, delta, now, deadline))
        self.evidence = {pid: v for pid, v in self.evidence.items()
                         if now - v[0] < EVIDENCE_MAX_AGE * 3}

    def pending(self):
        with self.lock:
            return dict(self.acc), {k: list(v) for k, v in self.daily.items()}

    def clear_pending(self):
        with self.lock:
            self.acc.clear()
            self.daily.clear()
            self.alerted.clear()

    def flush(self, con):
        with self.lock:
            acc, daily = self.acc, self.daily
            self.acc, self.daily = {}, {}
        if not acc and not daily:
            return
        try:
            for day, v in daily.items():
                con.execute(
                    "INSERT INTO ssd_daily(day,disk_bytes,verified,unverified,elsewhere,seconds) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(day) DO UPDATE SET "
                    "disk_bytes=disk_bytes+excluded.disk_bytes, verified=verified+excluded.verified, "
                    "unverified=unverified+excluded.unverified, elsewhere=elsewhere+excluded.elsewhere, "
                    "seconds=seconds+excluded.seconds",
                    (day, v[0], v[1], v[2], v[3], int(v[4])))
            for (day, name), b in acc.items():
                con.execute("INSERT INTO ssd_app_daily VALUES(?,?,?) "
                            "ON CONFLICT(day,name) DO UPDATE SET bytes=bytes+excluded.bytes",
                            (day, name, b))
            con.commit()
        except Exception:
            try:
                con.rollback()
            except Exception:
                pass
            with self.lock:                                     # keep the data, retry later
                for k, b in acc.items():
                    self.acc[k] = self.acc.get(k, 0) + b
                for day, v in daily.items():
                    cur = self._day(day)
                    for i in range(5):
                        cur[i] += v[i]
            raise
        self.check_alerts(con)

    def check_alerts(self, con):
        if not self.drive or self.drive["media"] != "SSD":
            return
        day = dt.date.today().isoformat()
        row = con.execute("SELECT disk_bytes FROM ssd_daily WHERE day=?", (day,)).fetchone()
        disk = row[0] if row else 0
        rows = con.execute("SELECT name, bytes FROM ssd_app_daily WHERE day=?", (day,)).fetchall()
        total = sum(b for _n, b in rows)
        factor = calibration_factor(total, disk)
        limit = self.alert_gb * 1024 ** 3
        for name, b in rows:
            est = b * factor
            if est > limit and (day, name) not in self.alerted:
                self.alerted.add((day, name))
                self.on_alert(f"{friendly(name)} has written about {fmt(est)} to your SSD "
                              "today (estimate)")

    def run(self):
        con = None
        last_flush = time.time()
        while not self.stop_flag.is_set():
            self.heartbeat = time.time()
            try:
                if con is None:
                    con = db_connect()
            except Exception:
                self.fail("database open")
            if con is not None:
                try:
                    if not self.drive and time.time() - self.last_detect >= 30:
                        self.detect(con)                        # keep trying until found
                    elif self.drive and time.time() - self.last_verify >= VERIFY_INTERVAL:
                        self.verify(con)
                except Exception:
                    self.fail("drive detection")
            try:
                self.sample()
            except Exception:
                self.fail("sampling")
            if con is not None and time.time() - last_flush >= FLUSH_INTERVAL:
                try:
                    self.flush(con)
                    last_flush = time.time()
                except Exception:
                    self.fail("database write")
                    try:
                        con.close()
                    except Exception:
                        pass
                    con = None
            self.stop_flag.wait(SAMPLE_INTERVAL)
        try:
            if con is None:
                con = db_connect()
            self.flush(con)
        except Exception:
            log.exception("final flush failed")
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass


class HealthPoller(threading.Thread):
    """Reads SMART in its own thread so a slow read never stalls the sampler."""

    def __init__(self, sampler):
        super().__init__(daemon=True, name="health")
        self.sampler = sampler
        self.stop_flag = threading.Event()
        self.last = 0.0
        self.alerted = set()
        self.prev_media_errors = None

    def poll(self):
        s = self.sampler
        info = read_health(s.drive)
        info["ts"] = int(time.time())
        s.smart_info = info
        if any(info.get(k) is not None for k in ("host_bytes", "poh", "temp", "used")):
            con = db_connect()
            try:
                con.execute("INSERT OR REPLACE INTO ssd_smart VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (info["ts"], info["host_bytes"], info["read_bytes"], info["nand_bytes"],
                             info["poh"], info["temp"], info["used"], info["spare"], info["cycles"],
                             info["unsafe"], info["media_errors"]))
                con.commit()
            finally:
                con.close()
        state, level = health_state(info)
        key = (dt.date.today().isoformat(), state)
        if level == "bad" and key not in self.alerted:
            self.alerted.add(key)
            s.on_alert(f"SSD health: {state}")

    def run(self):
        while not self.stop_flag.is_set():
            try:
                s = self.sampler
                due = time.time() - self.last >= SMART_INTERVAL
                if s.drive and (due or s.force_smart):
                    s.force_smart = False
                    self.last = time.time()
                    self.poll()
            except Exception:
                log.exception("SMART poll failed")
            self.stop_flag.wait(5)


# ========================================================================= UI
class App(ctk.CTk):
    PERIODS = {"Today": 0, "7 days": 6, "30 days": 29}
    TREND_DAYS = 14
    CLEAR_OPTIONS = {"Delete everything": None, "Older than 7 days": 7,
                     "Older than 30 days": 30, "Older than 90 days": 90}

    def __init__(self):
        con = db_connect()
        mode = get_setting(con, "theme", "dark")
        try:
            alert = float(get_setting(con, "alert_gb", DEFAULT_ALERT_GB))
        except ValueError:
            alert = DEFAULT_ALERT_GB
        self.rated_tb = get_setting(con, "rated_tbw", "")
        con.close()

        ctk.set_appearance_mode(mode)
        ctk.set_default_color_theme("blue")
        super().__init__()
        self.title(APP_NAME)
        self.geometry("1120x780")
        self.minsize(1020, 730)

        self.icon = None
        self.trend_disk, self.trend_smart = [], []
        self.admin = is_admin()
        self.sampler = Sampler(self.notify, alert)
        self.sampler.start()
        self.poller = HealthPoller(self.sampler)
        self.poller.start()

        self.build_ui(mode, alert)
        self.protocol("WM_DELETE_WINDOW", self.hide)
        self.bind("<Unmap>", self.on_unmap)
        self.make_tray()
        self.after(2500, self.refresh)
        self.after(5000, self.tick)

    def report_callback_exception(self, exc, val, tb):
        log.error("UI callback error", exc_info=(exc, val, tb))
        try:
            self.status.configure(text=f"Internal error (logged): {val}", text_color=RED)
        except Exception:
            pass

    # ---- layout
    def make_card(self, parent, col, caption):
        card = ctk.CTkFrame(parent, corner_radius=14, fg_color=CARD)
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 8, 0))
        ctk.CTkLabel(card, text=caption.upper(), text_color=MUTED,
                     font=ctk.CTkFont(family=FONT, size=11, weight="bold")
                     ).pack(anchor="w", padx=16, pady=(12, 0))
        value = ctk.CTkLabel(card, text="-", font=ctk.CTkFont(family=FONT, size=22, weight="bold"))
        value.pack(anchor="w", padx=16)
        sub = ctk.CTkLabel(card, text="", text_color=MUTED, anchor="w", justify="left",
                           font=ctk.CTkFont(family=FONT, size=12))
        sub.pack(anchor="w", padx=16, pady=(0, 12))
        return value, sub

    def build_ui(self, mode, alert):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(14, 2))
        header.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(header, text=APP_NAME,
                     font=ctk.CTkFont(family=FONT, size=26, weight="bold")
                     ).grid(row=0, column=0, sticky="w")
        self.identity = ctk.CTkLabel(header, text="Detecting the system drive...", text_color=MUTED,
                                     anchor="w", font=ctk.CTkFont(family=FONT, size=13))
        self.identity.grid(row=1, column=0, columnspan=2, sticky="w")
        self.period_var = ctk.StringVar(value="Today")
        ctk.CTkSegmentedButton(header, values=list(self.PERIODS), variable=self.period_var,
                               command=lambda _v: self.refresh(),
                               font=ctk.CTkFont(family=FONT, size=13)
                               ).grid(row=0, column=2, rowspan=2, sticky="e")

        cards = ctk.CTkFrame(self, fg_color="transparent")
        cards.grid(row=2, column=0, sticky="ew", padx=20, pady=(8, 6))
        for i in range(4):
            cards.grid_columnconfigure(i, weight=1, uniform="cards")
        self.card_written = self.make_card(cards, 0, "Written (Windows counter)")
        self.card_smart = self.make_card(cards, 1, "Lifetime writes (SMART)")
        self.card_health = self.make_card(cards, 2, "Drive health")
        self.card_outlook = self.make_card(cards, 3, "Endurance outlook")

        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 6))
        main.grid_columnconfigure(0, weight=3, uniform="main")
        main.grid_columnconfigure(1, weight=2, uniform="main")
        main.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(main, corner_radius=14, fg_color=CARD)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        ctk.CTkLabel(left, text="Top 10 apps writing to this SSD",
                     font=ctk.CTkFont(family=FONT, size=16, weight="bold")
                     ).pack(anchor="w", padx=16, pady=(12, 6))
        ctk.CTkLabel(left, anchor="w", justify="left", wraplength=540, text_color=MUTED,
                     font=ctk.CTkFont(family=FONT, size=11),
                     text="Big number: estimate scaled to the SSD's real write counter. Small number: "
                          "what the app reports (includes cached and non-disk I/O). Only the share "
                          "of each app's files that live on this SSD is counted."
                     ).pack(side="bottom", anchor="w", padx=16, pady=(4, 10))
        self.empty_lbl = ctk.CTkLabel(left, text="Collecting data... check back in a minute.",
                                      text_color=MUTED)
        self.rows = []
        for i in range(10):
            f = ctk.CTkFrame(left, fg_color="transparent")
            f.grid_columnconfigure(2, weight=1)
            ctk.CTkLabel(f, text=str(i + 1), width=26, text_color=MUTED,
                         font=ctk.CTkFont(family=FONT, size=13, weight="bold")
                         ).grid(row=0, column=0, rowspan=2, padx=(0, 6))
            name = ctk.CTkLabel(f, text="", anchor="w", width=180,
                                font=ctk.CTkFont(family=FONT, size=13, weight="bold"))
            name.grid(row=0, column=1, sticky="w")
            exe = ctk.CTkLabel(f, text="", anchor="w", width=180, text_color=MUTED,
                               font=ctk.CTkFont(family=FONT, size=11))
            exe.grid(row=1, column=1, sticky="w")
            bar = ctk.CTkProgressBar(f, height=8, progress_color=ACCENT)
            bar.grid(row=0, column=2, rowspan=2, sticky="ew", padx=10)
            size = ctk.CTkLabel(f, text="", width=110, anchor="e",
                                font=ctk.CTkFont(family=FONT, size=13, weight="bold"))
            size.grid(row=0, column=3, sticky="e")
            raw = ctk.CTkLabel(f, text="", width=110, anchor="e", text_color=MUTED,
                               font=ctk.CTkFont(family=FONT, size=10))
            raw.grid(row=1, column=3, sticky="e")
            self.rows.append({"frame": f, "name": name, "exe": exe, "bar": bar,
                              "size": size, "raw": raw})

        self.tabs = ctk.CTkTabview(main, corner_radius=14, fg_color=CARD,
                                   segmented_button_selected_color=ACCENT)
        self.tabs.grid(row=0, column=1, sticky="nsew")
        for t in ("Trend", "Health", "Check", "Settings"):
            self.tabs.add(t)
        self.build_trend_tab(self.tabs.tab("Trend"))
        self.build_health_tab(self.tabs.tab("Health"))
        self.build_check_tab(self.tabs.tab("Check"))
        self.build_settings_tab(self.tabs.tab("Settings"), mode, alert)

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 12))
        footer.grid_columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(footer, text="", text_color=MUTED, anchor="w", justify="left",
                                   wraplength=860, font=ctk.CTkFont(family=FONT, size=12))
        self.status.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(footer, text="Hide to tray", width=110, command=self.hide
                      ).grid(row=0, column=1, padx=6)
        ctk.CTkButton(footer, text="Quit", width=80, fg_color=RED, hover_color="#b91c1c",
                      command=self.quit_app).grid(row=0, column=2)

    def build_trend_tab(self, tab):
        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.pack(fill="x")
        self.chart_title = ctk.CTkLabel(top, text="Daily writes", anchor="w",
                                        font=ctk.CTkFont(family=FONT, size=15, weight="bold"))
        self.chart_title.pack(side="left", padx=6, pady=(4, 0))
        self.trend_src = ctk.StringVar(value="Windows counter")
        ctk.CTkSegmentedButton(top, values=["Windows counter", "SMART"], variable=self.trend_src,
                               command=lambda _v: self.draw_chart(),
                               font=ctk.CTkFont(family=FONT, size=11)).pack(side="right", pady=(4, 0))
        self.chart = tk.Canvas(tab, highlightthickness=0, height=140)
        self.chart.pack(fill="both", expand=True, padx=4, pady=(6, 6))
        self.chart.bind("<Configure>", lambda _e: self.draw_chart())

    def _kv_rows(self, tab, spec, start_row=0):
        tab.grid_columnconfigure(1, weight=1)
        out = {}
        for i, (k, cap) in enumerate(spec):
            ctk.CTkLabel(tab, text=cap, text_color=MUTED, anchor="w",
                         font=ctk.CTkFont(family=FONT, size=12)
                         ).grid(row=start_row + i, column=0, sticky="w", padx=6, pady=1)
            v = ctk.CTkLabel(tab, text="-", anchor="e",
                             font=ctk.CTkFont(family=FONT, size=13, weight="bold"))
            v.grid(row=start_row + i, column=1, sticky="e", padx=6, pady=1)
            out[k] = v
        return out

    def build_health_tab(self, tab):
        self.health = self._kv_rows(tab, [
            ("source", "Source"), ("state", "Status"), ("temp", "Temperature"),
            ("poh", "Power-on time"), ("cycles", "Power cycles"), ("unsafe", "Unsafe shutdowns"),
            ("media", "Media / data errors"), ("spare", "Available spare"),
            ("used", "Life used"), ("life", "Lifetime host writes"),
            ("reads", "Lifetime host reads"), ("waf", "Write amplification")])
        self.health_note = ctk.CTkLabel(tab, text="", anchor="w", justify="left", wraplength=330,
                                        text_color=MUTED, font=ctk.CTkFont(family=FONT, size=11))
        self.health_note.grid(row=12, column=0, columnspan=2, sticky="w", padx=6, pady=(6, 0))

    def build_check_tab(self, tab):
        self.chk = self._kv_rows(tab, [
            ("disk", "Windows disk counter (exact)"), ("apps", "App-reported, on this SSD"),
            ("gap", "Not accounted for by apps"), ("smart", "SMART host writes"),
            ("elsewhere", "App I/O proven elsewhere"), ("unver", "App I/O, no evidence"),
            ("cov", "Evidence coverage"), ("time", "Time monitored")])
        self.verdict = ctk.CTkLabel(tab, text="", anchor="w", justify="left", wraplength=330,
                                    font=ctk.CTkFont(family=FONT, size=12))
        self.verdict.grid(row=8, column=0, columnspan=2, sticky="w", padx=6, pady=(10, 4))

    def build_settings_tab(self, tab, mode, alert):
        tab.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(tab, text="Alert above", text_color=MUTED
                     ).grid(row=0, column=0, sticky="w", padx=6, pady=(8, 4))
        self.alert_entry = ctk.CTkEntry(tab, width=50)
        self.alert_entry.insert(0, f"{alert:g}")
        self.alert_entry.grid(row=0, column=1, pady=(8, 4))
        ctk.CTkLabel(tab, text="GB/day per app", text_color=MUTED
                     ).grid(row=0, column=2, sticky="w", padx=6, pady=(8, 4))
        ctk.CTkLabel(tab, text="Rated endurance", text_color=MUTED
                     ).grid(row=1, column=0, sticky="w", padx=6, pady=4)
        self.tbw_entry = ctk.CTkEntry(tab, width=50, placeholder_text="auto")
        if self.rated_tb:
            self.tbw_entry.insert(0, self.rated_tb)
        self.tbw_entry.grid(row=1, column=1, pady=4)
        ctk.CTkLabel(tab, text="TBW (optional)", text_color=MUTED
                     ).grid(row=1, column=2, sticky="w", padx=6, pady=4)
        ctk.CTkButton(tab, text="Save", width=56, command=self.save_settings
                      ).grid(row=0, column=3, rowspan=2, sticky="e", padx=6)
        self.theme_switch = ctk.CTkSwitch(tab, text="Dark mode", command=self.toggle_theme)
        if mode == "dark":
            self.theme_switch.select()
        self.theme_switch.grid(row=2, column=0, columnspan=3, sticky="w", padx=6, pady=8)
        ctk.CTkButton(tab, text="Re-detect drive", width=130, command=self.redetect
                      ).grid(row=3, column=0, columnspan=2, sticky="w", padx=6, pady=3)
        ctk.CTkButton(tab, text="Read SMART now", width=130, command=self.read_smart_now
                      ).grid(row=3, column=2, columnspan=2, sticky="w", padx=6, pady=3)
        ctk.CTkButton(tab, text="Export CSV", width=130, fg_color="transparent", border_width=1,
                      text_color=INK, command=self.export
                      ).grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=3)
        ctk.CTkButton(tab, text="Open log file", width=130, fg_color="transparent",
                      border_width=1, text_color=INK, command=self.open_log
                      ).grid(row=4, column=2, columnspan=2, sticky="w", padx=6, pady=3)
        self.clear_var = ctk.StringVar(value=list(self.CLEAR_OPTIONS)[0])
        ctk.CTkOptionMenu(tab, values=list(self.CLEAR_OPTIONS), variable=self.clear_var,
                          width=150).grid(row=5, column=0, columnspan=3, sticky="w",
                                          padx=6, pady=(12, 3))
        ctk.CTkButton(tab, text="Clear history", width=100, fg_color=RED, hover_color="#b91c1c",
                      command=self.clear_history).grid(row=5, column=3, sticky="e", padx=6,
                                                       pady=(12, 3))
        ctk.CTkLabel(
            tab, anchor="w", justify="left", wraplength=330, font=ctk.CTkFont(family=FONT, size=11),
            text_color=MUTED if self.admin else RED,
            text="Running as Administrator: full process visibility and SMART access." if self.admin
            else "Not running as Administrator: SMART and some processes are unavailable. "
                 "Use Launch_SSD_Monitor_v5.bat to start elevated."
        ).grid(row=6, column=0, columnspan=4, sticky="w", padx=6, pady=(10, 0))

    # ---- data
    def query(self, days):
        today = dt.date.today()
        start = (today - dt.timedelta(days=days)).isoformat()
        start_ts = int(dt.datetime.combine(today - dt.timedelta(days=days), dt.time.min).timestamp())
        low = (today - dt.timedelta(days=max(days, self.TREND_DAYS - 1))).isoformat()
        smart_from = int(dt.datetime.combine(today - dt.timedelta(days=self.TREND_DAYS + 2),
                                             dt.time.min).timestamp())
        con = db_connect()
        try:
            apps = dict(con.execute("SELECT name, SUM(bytes) FROM ssd_app_daily WHERE day>=? "
                                    "GROUP BY name", (start,)).fetchall())
            daily = {r[0]: list(r[1:]) for r in con.execute(
                "SELECT day, disk_bytes, verified, unverified, elsewhere, seconds FROM ssd_daily "
                "WHERE day>=?", (low,))}
            tracked = con.execute("SELECT COUNT(*), MIN(day) FROM ssd_daily WHERE disk_bytes>0"
                                  ).fetchone()
            samples = con.execute("SELECT ts, host_bytes FROM ssd_smart WHERE host_bytes IS NOT NULL "
                                  "AND ts>=? ORDER BY ts", (min(smart_from, start_ts - 1800),)
                                  ).fetchall()
            row = con.execute("SELECT ts, host_bytes, read_bytes, nand_bytes, poh, temp, used, "
                              "spare, cycles, unsafe, media_errors FROM ssd_smart "
                              "ORDER BY ts DESC LIMIT 1").fetchone()
        finally:
            con.close()
        keys = ("ts", "host_bytes", "read_bytes", "nand_bytes", "poh", "temp", "used", "spare",
                "cycles", "unsafe", "media_errors")
        last_row = dict(zip(keys, row)) if row else {}

        pend_apps, pend_daily = self.sampler.pending()
        for (day, name), b in pend_apps.items():
            if day >= start:
                apps[name] = apps.get(name, 0) + b
        for day, v in pend_daily.items():
            cur = daily.setdefault(day, [0, 0, 0, 0, 0])
            for i in range(5):
                cur[i] += v[i]

        in_period = {d: v for d, v in daily.items() if d >= start}
        monitored = {d: v for d, v in in_period.items() if v[4] > 0}
        disk_total = sum(v[0] for v in in_period.values())
        disk_recon = sum(v[0] for v in monitored.values())
        unver = sum(v[2] for v in monitored.values())
        elsewhere = sum(v[3] for v in monitored.values())
        seconds = sum(v[4] for v in monitored.values())
        app_total = sum(apps.values())
        decided = app_total + elsewhere
        coverage = decided / (decided + unver) if decided + unver > 0 else 1.0
        disk_trend = [(today - dt.timedelta(days=i),
                       (daily.get((today - dt.timedelta(days=i)).isoformat()) or [0])[0])
                      for i in range(self.TREND_DAYS - 1, -1, -1)]
        smart_trend = smart_daily_deltas(samples, today, self.TREND_DAYS)
        past = [v for d, v in smart_trend[:-1] if v is not None]
        if past:
            per_day = sum(past) / len(past)
        else:
            gone = [v for d, v in disk_trend[:-1] if v > 0]
            per_day = sum(gone) / len(gone) if gone else None
        return {"apps": apps, "app_total": app_total, "factor": calibration_factor(app_total, disk_recon),
                "disk_total": disk_total, "disk_recon": disk_recon, "unver": unver,
                "elsewhere": elsewhere, "seconds": seconds, "coverage": coverage,
                "tracked": tracked, "disk_trend": disk_trend, "smart_trend": smart_trend,
                "smart_period": smart_delta(samples, start_ts), "last_row": last_row,
                "per_day": per_day}

    def refresh(self):
        try:
            self._refresh()
        except Exception as exc:
            log.exception("refresh failed")
            self.status.configure(text=f"Display error (logged to {os.path.basename(LOG_PATH)}): "
                                       f"{exc}", text_color=RED)

    def rated_bytes(self):
        try:
            v = float(self.rated_tb.replace(",", "."))
            return v * 10 ** 12 if v > 0 else None
        except (ValueError, AttributeError):
            return None

    def _refresh(self):
        s = self.sampler
        drive = s.drive
        if not drive:
            self.identity.configure(text=s.detect_error or "Detecting the system drive...",
                                    text_color=RED if s.detect_error else MUTED)
            self.status.configure(text="Waiting for the system drive to be identified...",
                                  text_color=MUTED)
            return
        days = self.PERIODS[self.period_var.get()]
        data = self.query(days)
        period = self.period_var.get().lower()

        where = ", ".join(f"{l}:" for l in drive["letters"])
        kind = drive["media"] if drive["media"] in ("SSD", "HDD") else "drive (type unknown)"
        bus = f"{drive['bus']} " if drive["bus"] and drive["bus"].lower() != "unknown" else ""
        warn = "" if drive["media"] == "SSD" else f"   -   WARNING: Windows reports this as {kind}"
        self.identity.configure(
            text=f"Monitoring only the system drive:  {drive['name']}  -  {bus}{kind}  -  {where}"
                 + (f"  -  {fmt(drive['size'])}" if drive["size"] else "") + f"  -  Disk {drive['num']}{warn}",
            text_color=RED if warn else MUTED)

        info = s.smart_info or data["last_row"] or {}
        smart_today = data["smart_period"]
        state, level = health_state(info)

        self.card_written[0].configure(text=fmt(data["disk_total"]))
        self.card_written[1].configure(
            text=f"{period}  -  monitored {time_text(data['seconds'])}")
        hb = info.get("host_bytes")
        self.card_smart[0].configure(text=fmt(hb) if hb else "n/a")
        self.card_smart[1].configure(
            text=(f"{period}: {fmt(smart_today)}" if smart_today is not None else
                  "SMART read pending" if not info else "no host-write counter"))
        self.card_health[0].configure(text=state.split(":")[0],
                                      text_color=RED if level == "bad" else
                                      GREEN if level == "ok" else MUTED)
        bits = []
        if info.get("temp") is not None:
            bits.append(f"{info['temp']} \u00b0C")
        if info.get("used") is not None:
            bits.append(f"{info['used']}% used")
        if isinstance(info.get("poh"), (int, float)):
            bits.append(f"{info['poh']:,} h")
        self.card_health[1].configure(text="  -  ".join(bits) or (info.get("error") or "")[:60])
        out = endurance_outlook(hb, info.get("used"), self.rated_bytes(), data["per_day"])
        if out:
            yrs, basis = out
            txt = ">100 years" if yrs > 100 else f"~{yrs:.0f} years" if yrs >= 2 else f"~{yrs:.1f} years"
            self.card_outlook[0].configure(text=txt)
            self.card_outlook[1].configure(
                text=f"at {fmt(data['per_day'])}/day  -  basis: {basis}")
        else:
            self.card_outlook[0].configure(text="n/a")
            self.card_outlook[1].configure(
                text="needs SMART life-used of 2%+ or a rated TBW (Settings)")

        f = data["factor"]
        ranked = sorted(data["apps"].items(), key=lambda kv: kv[1], reverse=True)[:10]
        maxb = ranked[0][1] * f if ranked else 1
        if ranked:
            self.empty_lbl.pack_forget()
        else:
            self.empty_lbl.pack(pady=30)
        for i, row in enumerate(self.rows):
            if i < len(ranked):
                name, raw = ranked[i]
                est = raw * f
                fr = friendly(name)
                row["name"].configure(text=fr)
                row["exe"].configure(text=name if fr != name else "")
                row["size"].configure(text="~" + fmt(est) if f < 0.995 else fmt(est))
                row["raw"].configure(text=f"app-reported {fmt(raw)}" if f < 0.995 else "")
                row["bar"].set(est / maxb if maxb else 0)
                row["bar"].configure(progress_color=WARM if i == 0 else ACCENT)
                row["frame"].pack(fill="x", padx=14, pady=2)
            else:
                row["frame"].pack_forget()

        self.trend_disk, self.trend_smart = data["disk_trend"], data["smart_trend"]
        self.draw_chart()
        self.update_health(info, state, level)
        self.update_check(data)

        notes = [f"Updated {time.strftime('%H:%M:%S')}", f"sampling every {SAMPLE_INTERVAL}s"]
        if s.denied and not self.admin:
            notes.append(f"{s.denied} processes unreadable (run as Administrator)")
        if s.errors:
            notes.append(f"{s.errors} internal error(s) logged")
        self.status.configure(text="  -  ".join(notes), text_color=MUTED)

    def update_health(self, info, state, level):
        h = self.health

        def put(key, text):
            h[key].configure(text=text)

        put("source", shorten(info.get("source") or "n/a", 26))
        h["state"].configure(text=shorten(state, 30),
                             text_color=RED if level == "bad" else GREEN if level == "ok" else INK)
        t = info.get("temp")
        put("temp", f"{t} \u00b0C" if t is not None else "n/a")
        poh = info.get("poh")
        put("poh", f"{poh:,} h ({poh / 24:,.0f} d)" if isinstance(poh, (int, float)) else "n/a")
        for key, fld in (("cycles", "cycles"), ("unsafe", "unsafe"), ("media", "media_errors")):
            v = info.get(fld)
            put(key, f"{v:,}" if isinstance(v, int) else "n/a")
        sp, thr = info.get("spare"), info.get("spare_thr")
        put("spare", f"{sp}%" + (f" (min {thr}%)" if thr is not None else "") if sp is not None else "n/a")
        put("used", f"{info['used']}%" if info.get("used") is not None else "n/a")
        put("life", fmt(info["host_bytes"]) if info.get("host_bytes") else "n/a")
        put("reads", fmt(info["read_bytes"]) if info.get("read_bytes") else "n/a")
        hb, nand = info.get("host_bytes"), info.get("nand_bytes")
        put("waf", f"{nand / hb:.2f}x" if hb and nand else "not reported")
        note = info.get("error") or info.get("note") or ""
        if not info:
            note = "SMART has not been read yet (first read happens shortly after start)."
        self.health_note.configure(text=note)

    def update_check(self, d):
        D, A = d["disk_recon"], d["app_total"]
        S = d["smart_period"]
        c = self.chk
        c["disk"].configure(text=fmt(D))
        c["apps"].configure(text=fmt(A))
        c["gap"].configure(text=fmt(max(0, D - A)) if D else "-")
        c["smart"].configure(text=fmt(S) if S is not None else "n/a")
        c["elsewhere"].configure(text=fmt(d["elsewhere"]))
        c["unver"].configure(text=fmt(d["unver"]))
        c["cov"].configure(text=f"{d['coverage']:.0%}")
        c["time"].configure(text=time_text(d["seconds"]))
        self.verdict.configure(text="\n\n".join(reconcile_text(A, D, S, d["coverage"])))

    def tick(self):
        try:
            s = self.sampler
            if not s.is_alive() and not s.stop_flag.is_set():
                log.error("sampler thread died; restarting")
                fresh = Sampler(self.notify, s.alert_gb)
                fresh.adopt(s)
                fresh.start()
                self.sampler = fresh
                self.poller.sampler = fresh
            if not self.poller.is_alive():
                log.error("health poller died; restarting")
                self.poller = HealthPoller(self.sampler)
                self.poller.start()
            if self.state() == "normal":
                self.refresh()
        except Exception:
            log.exception("watchdog tick failed")
        finally:
            self.after(5000, self.tick)

    # ---- chart
    def draw_chart(self):
        c = self.chart
        c.delete("all")
        use_smart = self.trend_src.get() == "SMART"
        series = self.trend_smart if use_smart else self.trend_disk
        self.chart_title.configure(text="Daily writes" + (" (SMART)" if use_smart else " (exact)"))
        dark = ctk.get_appearance_mode() == "Dark"
        c.configure(bg=CARD[1] if dark else CARD[0])
        w, h = c.winfo_width(), c.winfo_height()
        if w < 60 or h < 60 or not series:
            return
        muted = MUTED[1] if dark else MUTED[0]
        pl, pr, pt, pb = 6, 6, 22, 20
        n = len(series)
        slot = (w - pl - pr) / n
        bw = slot * 0.62
        vals = [v or 0 for _d, v in series]
        maxv = max(vals) or 1
        max_i = max(range(n), key=lambda i: vals[i])
        for i, (d, v) in enumerate(series):
            x0 = pl + i * slot + (slot - bw) / 2
            bh = (vals[i] / maxv) * (h - pt - pb)
            y1 = h - pb
            if v:
                c.create_rectangle(x0, y1 - max(bh, 2), x0 + bw, y1,
                                   fill=WARM if i == n - 1 else ACCENT, outline="")
            else:
                c.create_rectangle(x0, y1 - 2, x0 + bw, y1, fill=muted, outline="")
            c.create_text(x0 + bw / 2, y1 + 10, text=str(d.day), fill=muted, font=(FONT, 8))
            if v and (i == max_i or i == n - 1):
                c.create_text(x0 + bw / 2, y1 - bh - 8, text=fmt(v), fill=muted, font=(FONT, 8))

    # ---- actions
    def save_settings(self):
        try:
            val = float(self.alert_entry.get().replace(",", "."))
            if val <= 0:
                raise ValueError
        except ValueError:
            self.status.configure(text="Enter a positive number of GB for the alert threshold.",
                                  text_color=RED)
            return
        tbw = self.tbw_entry.get().strip()
        if tbw:
            try:
                if float(tbw.replace(",", ".")) <= 0:
                    raise ValueError
            except ValueError:
                self.status.configure(text="Rated endurance must be a positive number of TB.",
                                      text_color=RED)
                return
        self.sampler.alert_gb = val
        self.rated_tb = tbw
        set_setting("alert_gb", val)
        set_setting("rated_tbw", tbw)
        self.status.configure(text="Settings saved.", text_color=MUTED)
        self.refresh()

    def toggle_theme(self):
        mode = "dark" if self.theme_switch.get() else "light"
        ctk.set_appearance_mode(mode)
        set_setting("theme", mode)
        self.after(150, self.draw_chart)

    def redetect(self):
        self.sampler.drive = None
        self.sampler.last_detect = 0
        self.status.configure(text="Re-detecting the system drive...", text_color=MUTED)

    def read_smart_now(self):
        self.sampler.force_smart = True
        self.status.configure(text="Reading SMART now (can take a few seconds)...", text_color=MUTED)

    def open_log(self):
        try:
            os.startfile(LOG_PATH)
        except Exception as exc:
            self.status.configure(text=f"Could not open log: {exc}", text_color=RED)

    def export(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile="ssd_writes_by_app.csv")
        if not path:
            return
        try:
            con = db_connect()
            try:
                self.sampler.flush(con)
                apps = con.execute("SELECT day, name, bytes FROM ssd_app_daily "
                                   "ORDER BY day DESC, bytes DESC").fetchall()
                days = con.execute("SELECT day, disk_bytes, verified, unverified, elsewhere, seconds "
                                   "FROM ssd_daily ORDER BY day DESC").fetchall()
            finally:
                con.close()
            with open(path, "w", newline="", encoding="utf-8") as fh:
                wr = csv.writer(fh)
                wr.writerow(["Day", "Process", "App-reported bytes on SSD (not scaled)", "Human"])
                for day, name, b in apps:
                    wr.writerow([day, name, b, fmt(b)])
            summary = os.path.splitext(path)[0] + "_daily.csv"
            with open(summary, "w", newline="", encoding="utf-8") as fh:
                wr = csv.writer(fh)
                wr.writerow(["Day", "Windows disk counter bytes", "App bytes on SSD", "App bytes "
                             "no evidence", "App bytes elsewhere", "Seconds monitored"])
                wr.writerows(days)
            self.status.configure(text=f"Exported {len(apps)} app rows and {len(days)} daily rows "
                                       f"to {os.path.dirname(path)}", text_color=MUTED)
        except Exception as exc:
            log.exception("export failed")
            self.status.configure(text=f"Export failed: {exc}", text_color=RED)

    def confirm(self, message):
        dlg = ctk.CTkToplevel(self)
        dlg.title("Confirm")
        dlg.resizable(False, False)
        dlg.transient(self)
        w, h = 400, 170
        x = self.winfo_x() + (self.winfo_width() - w) // 2
        y = self.winfo_y() + (self.winfo_height() - h) // 2
        dlg.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
        result = {"ok": False}

        def answer(ok):
            result["ok"] = ok
            dlg.destroy()

        ctk.CTkLabel(dlg, text=message, wraplength=360, justify="left",
                     font=ctk.CTkFont(family=FONT, size=14)
                     ).pack(padx=20, pady=(22, 12), anchor="w")
        btns = ctk.CTkFrame(dlg, fg_color="transparent")
        btns.pack(side="bottom", pady=16)
        ctk.CTkButton(btns, text="Cancel", width=100, fg_color="transparent", border_width=1,
                      text_color=INK, command=lambda: answer(False)).pack(side="left", padx=6)
        ctk.CTkButton(btns, text="Delete", width=100, fg_color=RED, hover_color="#b91c1c",
                      command=lambda: answer(True)).pack(side="left", padx=6)
        dlg.protocol("WM_DELETE_WINDOW", lambda: answer(False))
        dlg.after(150, lambda: (dlg.lift(), dlg.focus_force(), dlg.grab_set()))
        self.wait_window(dlg)
        return result["ok"]

    def clear_history(self):
        days = self.CLEAR_OPTIONS[self.clear_var.get()]
        msg = ("Delete ALL stored history? This cannot be undone. (The drive's own lifetime "
               "counters are not affected.)" if days is None else
               f"Delete all history older than {days} days? This cannot be undone.")
        if not self.confirm(msg):
            return
        day_tables = ("ssd_daily", "ssd_app_daily", "app_writes", "dev_disk_writes",
                      "dev_proc_writes", "proc_writes", "disk_writes")     # last 4: legacy
        con = db_connect()
        try:
            if days is None:
                self.sampler.clear_pending()
                for t in day_tables + ("ssd_smart", "smart_samples", "devices"):
                    try:
                        con.execute(f"DELETE FROM {t}")
                    except sqlite3.OperationalError:
                        pass
            else:
                cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
                for t in day_tables:
                    try:
                        con.execute(f"DELETE FROM {t} WHERE day < ?", (cutoff,))
                    except sqlite3.OperationalError:
                        pass
                con.execute("DELETE FROM ssd_smart WHERE ts < ?", (int(time.time()) - days * 86400,))
            con.commit()
            con.execute("VACUUM")
            done, color = ("History cleared." if days is None
                           else f"Deleted history older than {days} days."), MUTED
        except sqlite3.Error as err:
            log.exception("clear history failed")
            done, color = f"Could not clear history: {err}", RED
        finally:
            con.close()
        self.refresh()
        self.status.configure(text=done, text_color=color)

    # ---- tray
    def make_tray(self):
        try:
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=ACCENT)
            d.rounded_rectangle((14, 36, 22, 52), radius=2, fill="white")
            d.rounded_rectangle((28, 24, 36, 52), radius=2, fill="white")
            d.rounded_rectangle((42, 12, 50, 52), radius=2, fill=WARM)
            menu = pystray.Menu(
                pystray.MenuItem("Open", lambda: self.after(0, self.show), default=True),
                pystray.MenuItem("Quit", lambda: self.after(0, self.quit_app)))
            self.icon = pystray.Icon("ssdmon", img, APP_NAME, menu)
            self.icon.run_detached()
        except Exception:
            log.exception("tray icon unavailable; closing the window will quit instead of hiding")
            self.icon = None
            self.protocol("WM_DELETE_WINDOW", self.quit_app)

    def notify(self, msg):
        if self.icon:
            try:
                self.icon.notify(msg, "SSD WriteWatch")
            except Exception:
                log.warning("tray notification failed", exc_info=True)

    def on_unmap(self, e):
        if self.icon and e.widget is self and self.state() == "iconic":
            self.after(0, self.hide)

    def hide(self):
        self.withdraw()

    def show(self):
        self.deiconify()
        self.lift()
        self.focus_force()
        self.refresh()

    def quit_app(self):
        self.sampler.stop_flag.set()
        self.poller.stop_flag.set()
        self.sampler.join(timeout=8)
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass
        self.destroy()


def main():
    setup_logging()
    log.info("starting %s v5 (python %s, admin=%s)", APP_NAME, sys.version.split()[0], is_admin())
    if sys.version_info < (3, 8):
        fatal("Python 3.8 or newer is required.")
    if already_running():
        try:
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo(APP_NAME, "SSD WriteWatch is already running.\n"
                                          "Look for its icon in the system tray.")
            root.destroy()
        except Exception:
            pass
        return
    try:
        init_db()
    except Exception as exc:
        fatal(f"The history database could not be opened or repaired:\n{exc}")
    try:
        app = App()
    except Exception as exc:
        log.exception("could not start the window")
        fatal(f"The window could not be created:\n{exc}")
    app.mainloop()


if __name__ == "__main__":
    main()
