"""
SSD WriteWatch v3 - per-drive tracking (SSD and HDD are never mixed)

What it does
- Detects every physical drive, and whether it is an SSD, HDD or unknown.
- Tracks the REAL bytes written to each physical drive (exact, from Windows disk counters).
- Estimates which apps wrote to which drive, by looking at where each busy app
  keeps its open files (C:, D:, ...) and mapping those drive letters to drives.
- Shows one card per drive; click a card to see that drive's Top 10 and trend.
- Lives in the system tray, logs to SQLite (~/ssd_write_monitor.db).

Install:   pip install psutil pystray pillow customtkinter
Run:       pythonw ssd_write_monitor_v3.py   (or use Launch_SSD_Monitor_v3.bat)

Notes
- Run as Administrator to see ALL processes and their open files.
- Per-drive totals are exact. Per-app numbers are estimates: Windows only reports
  how much each app wrote in total, not to which drive, so the split is inferred
  from open-file locations (fallback: the drive the app's .exe lives on).
- Data from older versions (v1/v2) mixed all drives together and cannot be split,
  so it is not shown. It stays in the file until you use "Clear history".
"""
import csv
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog

import customtkinter as ctk
import psutil
import pystray
from PIL import Image, ImageDraw

SAMPLE_INTERVAL = 10            # seconds between samples
FLUSH_INTERVAL = 60             # seconds between DB writes
DETECT_INTERVAL = 300           # seconds between drive re-detection
DEFAULT_ALERT_GB = 5.0          # per-app, per-SSD daily alert threshold
LOOKUP_MIN_DELTA = 256 * 1024   # only inspect open files of apps that wrote this much
LOOKUP_MAX_PER_SAMPLE = 12      # cap on open-file inspections per sample
LOOKUP_CACHE_SECONDS = 60
DB_PATH = os.path.join(os.path.expanduser("~"), "ssd_write_monitor.db")

ACCENT = "#3b82f6"
WARM = "#f59e0b"
SSD_COLOR = "#10b981"
HDD_COLOR = "#6b7280"
UNK_COLOR = "#8b5cf6"
CARD = ("#ffffff", "#262626")   # (light, dark)
MUTED = ("#6b7280", "#9ca3af")
FONT = "Segoe UI"

FRIENDLY = {
    "msedge.exe": "Microsoft Edge",
    "chrome.exe": "Google Chrome",
    "firefox.exe": "Mozilla Firefox",
    "brave.exe": "Brave Browser",
    "opera.exe": "Opera",
    "searchindexer.exe": "Windows Search Indexer",
    "msmpeng.exe": "Windows Defender",
    "onedrive.exe": "OneDrive",
    "dropbox.exe": "Dropbox",
    "svchost.exe": "Windows Services",
    "system": "Windows System",
    "explorer.exe": "File Explorer",
    "code.exe": "VS Code",
    "teams.exe": "Microsoft Teams",
    "ms-teams.exe": "Microsoft Teams",
    "spotify.exe": "Spotify",
    "discord.exe": "Discord",
    "steam.exe": "Steam",
    "steamwebhelper.exe": "Steam (web helper)",
    "outlook.exe": "Outlook",
    "winword.exe": "Word",
    "excel.exe": "Excel",
    "python.exe": "Python",
    "pythonw.exe": "Python (windowless)",
}


def fmt(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def friendly(exe):
    return FRIENDLY.get(exe.lower(), exe)


def shorten(s, n):
    return s if len(s) <= n else s[: n - 1] + "..."


# ----------------------------------------------------------------- database
def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS dev_proc_writes("
                "day TEXT, disk TEXT, name TEXT, bytes INTEGER, PRIMARY KEY(day, disk, name))")
    con.execute("CREATE TABLE IF NOT EXISTS dev_disk_writes("
                "day TEXT, disk TEXT, bytes INTEGER, PRIMARY KEY(day, disk))")
    con.execute("CREATE TABLE IF NOT EXISTS devices("
                "disk TEXT PRIMARY KEY, label TEXT, media TEXT, bus TEXT, size INTEGER, "
                "letters TEXT, last_seen TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    return con


def get_setting(con, key, default):
    row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    con = db_connect()
    con.execute("INSERT INTO settings VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
    con.commit()
    con.close()


# ------------------------------------------------------------ drive detection
PS_SCRIPT = r"""
$d = Get-PhysicalDisk | ForEach-Object {
  [PSCustomObject]@{ Id=[string]$_.DeviceId; Name=[string]$_.FriendlyName;
    Serial=[string]$_.SerialNumber; Media=[string]$_.MediaType; Bus=[string]$_.BusType;
    Spindle=[string]$_.SpindleSpeed; Size=[string]$_.Size } }
$p = Get-Partition | Where-Object { $_.DriveLetter } | ForEach-Object {
  [PSCustomObject]@{ L=[string]$_.DriveLetter; D=[string]$_.DiskNumber } }
@{ disks=@($d); parts=@($p) } | ConvertTo-Json -Compress -Depth 4
"""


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


def _as_list(x):
    if isinstance(x, dict):
        return [x]
    return [i for i in (x or []) if isinstance(i, dict)]


def build_devices(data):
    """Turn the PowerShell JSON into (devices, letter_map)."""
    devices, letter_map = {}, {}
    for d in _as_list(data.get("disks")):
        num = str(d.get("Id", "")).strip()
        name = (d.get("Name") or "Disk").strip()
        serial = (d.get("Serial") or "").strip()
        key = f"{name}|{serial}" if serial else f"{name}#{num}"
        size = str(d.get("Size", "")).strip()
        devices[key] = {
            "key": key, "num": num, "name": name,
            "media": classify(d.get("Media"), d.get("Bus"), d.get("Spindle")),
            "bus": (d.get("Bus") or "").strip(),
            "size": int(size) if size.isdigit() else 0,
            "letters": [],
        }
    by_num = {v["num"]: k for k, v in devices.items()}
    for p in _as_list(data.get("parts")):
        letter = (p.get("L") or "").strip().upper()
        key = by_num.get(str(p.get("D", "")).strip())
        if letter and key:
            if letter not in devices[key]["letters"]:
                devices[key]["letters"].append(letter)
            letter_map[letter] = key
    for v in devices.values():
        v["letters"].sort()
    return devices, letter_map


def detect_devices():
    """Returns (devices, letter_map, ok). ok=False means drive letters are unknown."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-Command", PS_SCRIPT],
            capture_output=True, text=True, timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        devices, letter_map = build_devices(json.loads(out.stdout))
        if devices:
            return devices, letter_map, bool(letter_map)
    except Exception:
        pass
    # Fallback: at least list the physical drives psutil can see
    devices = {}
    try:
        for pname in (psutil.disk_io_counters(perdisk=True) or {}):
            m = re.fullmatch(r"PhysicalDrive(\d+)", pname)
            if m:
                devices[pname] = {"key": pname, "num": m.group(1), "name": f"Disk {m.group(1)}",
                                  "media": "Unknown", "bus": "", "size": 0, "letters": []}
    except Exception:
        pass
    return devices, {}, False


# ------------------------------------------------------------------ sampler
class Sampler(threading.Thread):
    def __init__(self, on_alert, alert_gb):
        super().__init__(daemon=True)
        self.on_alert = on_alert
        self.alert_gb = alert_gb
        self.stop_flag = threading.Event()
        self.lock = threading.Lock()
        self.prev = {}                  # (pid, create_time) -> write_bytes
        self.prev_dev = {}              # PhysicalDriveN -> write_bytes
        self.acc = {}                   # (day, disk, name) -> bytes
        self.disk_acc = {}              # (day, disk) -> bytes
        self.alerted = set()
        self.first = True
        self.devices = {}               # disk key -> info
        self.letter_map = {}            # 'C' -> disk key
        self.num_to_key = {}            # '0' -> disk key
        self.detect_ok = False
        self.last_detect = 0.0
        self.lookup_cache = {}          # pid -> (time, create_time, frozenset(keys))
        self.sys_letter = os.environ.get("SystemDrive", "C:")[:1].upper()

    # ---- drives
    def detect(self, con):
        devices, letters, ok = detect_devices()
        self.last_detect = time.time()
        if not devices:
            return
        self.devices, self.letter_map, self.detect_ok = devices, letters, ok
        self.num_to_key = {d["num"]: k for k, d in devices.items()}
        today = dt.date.today().isoformat()
        for d in devices.values():
            con.execute(
                "INSERT INTO devices VALUES(?,?,?,?,?,?,?) ON CONFLICT(disk) DO UPDATE SET "
                "label=excluded.label, media=excluded.media, bus=excluded.bus, "
                "size=excluded.size, letters=excluded.letters, last_seen=excluded.last_seen",
                (d["key"], d["name"], d["media"], d["bus"], d["size"],
                 ",".join(d["letters"]), today))
        con.commit()

    @staticmethod
    def _letter(path):
        return path[0].upper() if path and len(path) > 1 and path[1] == ":" else None

    def disks_for(self, p, delta, now, allow_lookup):
        """Which drives did this process most likely write to? Returns (keys, did_lookup)."""
        pid, ct = p.info["pid"], p.info["create_time"]
        cached = self.lookup_cache.get(pid)
        if cached and cached[1] == ct and now - cached[0] < LOOKUP_CACHE_SECONDS:
            return cached[2], False
        keys, did = set(), False
        if allow_lookup and delta >= LOOKUP_MIN_DELTA and self.letter_map:
            did = True
            try:
                for f in p.open_files():
                    k = self.letter_map.get(self._letter(f.path) or "")
                    if k:
                        keys.add(k)
            except Exception:
                pass
        if not keys:                                    # fallback 1: where the .exe lives
            try:
                k = self.letter_map.get(self._letter(p.exe()) or "")
                if k:
                    keys.add(k)
            except Exception:
                pass
        if not keys:                                    # fallback 2: the system drive
            k = self.letter_map.get(self.sys_letter)
            if k:
                keys.add(k)
        if not keys and len(self.devices) == 1:         # single drive: no ambiguity
            keys.add(next(iter(self.devices)))
        keys = frozenset(keys)
        if did:
            self.lookup_cache[pid] = (now, ct, keys)
        return keys, did

    # ---- sampling
    def sample(self):
        day = dt.date.today().isoformat()
        now = time.time()
        seen, active = {}, []
        for p in psutil.process_iter(["pid", "name", "create_time"]):
            try:
                w = p.io_counters().write_bytes
                key = (p.info["pid"], p.info["create_time"])
            except (psutil.AccessDenied, psutil.NoSuchProcess, AttributeError):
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

        # exact per-drive totals
        try:
            counters = psutil.disk_io_counters(perdisk=True) or {}
        except Exception:
            counters = {}
        for pname, c in counters.items():
            m = re.fullmatch(r"PhysicalDrive(\d+)", pname)
            if not m:
                continue
            prev = self.prev_dev.get(pname)
            self.prev_dev[pname] = c.write_bytes
            key = self.num_to_key.get(m.group(1))
            if key and prev is not None and c.write_bytes > prev:
                with self.lock:
                    k = (day, key)
                    self.disk_acc[k] = self.disk_acc.get(k, 0) + (c.write_bytes - prev)

        # estimated per-app, per-drive attribution
        lookups = 0
        for p, name, delta in active:
            keys, did = self.disks_for(p, delta, now, lookups < LOOKUP_MAX_PER_SAMPLE)
            lookups += did
            if not keys:
                continue
            share, extra = divmod(delta, len(keys))
            with self.lock:
                for i, k in enumerate(sorted(keys)):
                    kk = (day, k, name)
                    self.acc[kk] = self.acc.get(kk, 0) + share + (extra if i == 0 else 0)
        self.lookup_cache = {pid: v for pid, v in self.lookup_cache.items()
                             if now - v[0] < LOOKUP_CACHE_SECONDS * 5}

    def pending(self):
        with self.lock:
            return dict(self.acc), dict(self.disk_acc)

    def clear_pending(self):
        with self.lock:
            self.acc.clear()
            self.disk_acc.clear()
            self.alerted.clear()

    def flush(self, con):
        with self.lock:
            acc, dacc = self.acc, self.disk_acc
            self.acc, self.disk_acc = {}, {}
        if not acc and not dacc:
            return
        try:
            for (day, disk, name), b in acc.items():
                con.execute("INSERT INTO dev_proc_writes VALUES(?,?,?,?) "
                            "ON CONFLICT(day,disk,name) DO UPDATE SET bytes=bytes+excluded.bytes",
                            (day, disk, name, b))
            for (day, disk), b in dacc.items():
                con.execute("INSERT INTO dev_disk_writes VALUES(?,?,?) "
                            "ON CONFLICT(day,disk) DO UPDATE SET bytes=bytes+excluded.bytes",
                            (day, disk, b))
            con.commit()
        except Exception:
            with self.lock:
                for k, b in acc.items():
                    self.acc[k] = self.acc.get(k, 0) + b
                for k, b in dacc.items():
                    self.disk_acc[k] = self.disk_acc.get(k, 0) + b
            return
        # alerts: SSDs only (HDD writes are not a wear concern)
        day = dt.date.today().isoformat()
        limit = self.alert_gb * 1024 ** 3
        ssds = {k: d for k, d in self.devices.items() if d["media"] == "SSD"}
        for disk, name, b in con.execute(
                "SELECT disk, name, bytes FROM dev_proc_writes WHERE day=?", (day,)):
            if disk in ssds and b > limit and (day, disk, name) not in self.alerted:
                self.alerted.add((day, disk, name))
                self.on_alert(f"{friendly(name)} has written about {fmt(b)} to "
                              f"{ssds[disk]['name']} today")

    def run(self):
        con = db_connect()
        try:
            self.detect(con)
        except Exception:
            pass
        last_flush = time.time()
        while not self.stop_flag.is_set():
            try:
                if time.time() - self.last_detect >= DETECT_INTERVAL:
                    self.detect(con)
                self.sample()
                if time.time() - last_flush >= FLUSH_INTERVAL:
                    self.flush(con)
                    last_flush = time.time()
            except Exception:
                pass
            self.stop_flag.wait(SAMPLE_INTERVAL)
        try:
            self.flush(con)
        finally:
            con.close()


# ---------------------------------------------------------------------- UI
class App(ctk.CTk):
    PERIODS = {"Today": 0, "7 days": 6, "30 days": 29}
    TREND_DAYS = 14
    MAX_CARDS = 4
    CLEAR_OPTIONS = {
        "Delete everything": None,
        "Older than 7 days": 7,
        "Older than 30 days": 30,
        "Older than 90 days": 90,
    }

    def __init__(self):
        con = db_connect()
        mode = get_setting(con, "theme", "dark")
        try:
            alert = float(get_setting(con, "alert_gb", DEFAULT_ALERT_GB))
        except ValueError:
            alert = DEFAULT_ALERT_GB
        con.close()

        ctk.set_appearance_mode(mode)
        ctk.set_default_color_theme("blue")
        super().__init__()
        self.title("SSD WriteWatch")
        self.geometry("1060x720")
        self.minsize(980, 680)

        self.icon = None
        self.trend = []
        self.sel = None
        self.card_sig = None
        self.dev_cards = {}
        self.sampler = Sampler(self.notify, alert)
        self.sampler.start()

        self.build_ui(mode, alert)
        self.protocol("WM_DELETE_WINDOW", self.hide)
        self.bind("<Unmap>", self.on_unmap)
        self.make_tray()
        self.after(1500, self.refresh)
        self.after(5000, self.tick)

    # ---- layout
    def build_ui(self, mode, alert):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        header.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(header, text="SSD WriteWatch",
                     font=ctk.CTkFont(family=FONT, size=26, weight="bold")
                     ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(header, text="Who is writing to each of your drives, and how much",
                     text_color=MUTED, font=ctk.CTkFont(family=FONT, size=13)
                     ).grid(row=1, column=0, sticky="w")
        self.period_var = ctk.StringVar(value="Today")
        ctk.CTkSegmentedButton(header, values=list(self.PERIODS), variable=self.period_var,
                               command=lambda _v: self.refresh(),
                               font=ctk.CTkFont(family=FONT, size=13)
                               ).grid(row=0, column=2, rowspan=2, sticky="e")

        # one card per physical drive (built dynamically)
        self.cards = ctk.CTkFrame(self, fg_color="transparent")
        self.cards.grid(row=1, column=0, sticky="ew", padx=20, pady=(4, 8))
        ctk.CTkLabel(self.cards, text="Detecting drives...", text_color=MUTED
                     ).grid(row=0, column=0, sticky="w", pady=20)

        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 8))
        main.grid_columnconfigure(0, weight=3, uniform="main")
        main.grid_columnconfigure(1, weight=2, uniform="main")
        main.grid_rowconfigure(0, weight=1)

        # top 10 list (for the selected drive)
        left = ctk.CTkFrame(main, corner_radius=14, fg_color=CARD)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.list_title = ctk.CTkLabel(left, text="Top 10 writers",
                                       font=ctk.CTkFont(family=FONT, size=16, weight="bold"))
        self.list_title.pack(anchor="w", padx=16, pady=(12, 6))
        ctk.CTkLabel(left, anchor="w", justify="left", wraplength=520, text_color=MUTED,
                     font=ctk.CTkFont(family=FONT, size=11),
                     text="Drive totals above are exact. Per-app numbers are estimates: each app's "
                          "writes are assigned to the drive(s) where it keeps its open files."
                     ).pack(side="bottom", anchor="w", padx=16, pady=(4, 10))
        self.empty_lbl = ctk.CTkLabel(left, text="Collecting data... check back in a minute.",
                                      text_color=MUTED)
        self.rows = []
        for i in range(10):
            f = ctk.CTkFrame(left, fg_color="transparent")
            f.grid_columnconfigure(2, weight=1)
            rank = ctk.CTkLabel(f, text=str(i + 1), width=26, text_color=MUTED,
                                font=ctk.CTkFont(family=FONT, size=13, weight="bold"))
            rank.grid(row=0, column=0, rowspan=2, padx=(0, 6))
            name = ctk.CTkLabel(f, text="", anchor="w", width=190,
                                font=ctk.CTkFont(family=FONT, size=13, weight="bold"))
            name.grid(row=0, column=1, sticky="w")
            exe = ctk.CTkLabel(f, text="", anchor="w", width=190, text_color=MUTED,
                               font=ctk.CTkFont(family=FONT, size=11))
            exe.grid(row=1, column=1, sticky="w")
            bar = ctk.CTkProgressBar(f, height=8, progress_color=ACCENT)
            bar.grid(row=0, column=2, rowspan=2, sticky="ew", padx=10)
            size = ctk.CTkLabel(f, text="", width=84, anchor="e",
                                font=ctk.CTkFont(family=FONT, size=13, weight="bold"))
            size.grid(row=0, column=3, rowspan=2)
            self.rows.append({"frame": f, "name": name, "exe": exe, "bar": bar, "size": size})

        # right column: chart + settings
        right = ctk.CTkFrame(main, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(0, weight=1)
        right.grid_columnconfigure(0, weight=1)

        chart_card = ctk.CTkFrame(right, corner_radius=14, fg_color=CARD)
        chart_card.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        self.chart_title = ctk.CTkLabel(chart_card, text="Writes, last 14 days",
                                        font=ctk.CTkFont(family=FONT, size=16, weight="bold"))
        self.chart_title.pack(anchor="w", padx=16, pady=(12, 0))
        self.chart = tk.Canvas(chart_card, highlightthickness=0, height=140)
        self.chart.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.chart.bind("<Configure>", lambda _e: self.draw_chart())

        settings = ctk.CTkFrame(right, corner_radius=14, fg_color=CARD)
        settings.grid(row=1, column=0, sticky="ew")
        ctk.CTkLabel(settings, text="Settings",
                     font=ctk.CTkFont(family=FONT, size=16, weight="bold")
                     ).grid(row=0, column=0, columnspan=4, sticky="w", padx=16, pady=(12, 6))
        ctk.CTkLabel(settings, text="SSD alert above", text_color=MUTED
                     ).grid(row=1, column=0, sticky="w", padx=(16, 6))
        self.alert_entry = ctk.CTkEntry(settings, width=50)
        self.alert_entry.insert(0, f"{alert:g}")
        self.alert_entry.grid(row=1, column=1)
        ctk.CTkLabel(settings, text="GB/day per app", text_color=MUTED
                     ).grid(row=1, column=2, sticky="w", padx=6)
        ctk.CTkButton(settings, text="Save", width=56, command=self.save_alert
                      ).grid(row=1, column=3, padx=(0, 16))
        self.theme_switch = ctk.CTkSwitch(settings, text="Dark mode", command=self.toggle_theme)
        if mode == "dark":
            self.theme_switch.select()
        self.theme_switch.grid(row=2, column=0, columnspan=2, sticky="w", padx=16, pady=(10, 6))
        ctk.CTkButton(settings, text="Export CSV", width=100, fg_color="transparent",
                      border_width=1, text_color=("#111827", "#e5e7eb"), command=self.export
                      ).grid(row=2, column=2, columnspan=2, sticky="e", padx=16, pady=(10, 6))
        self.clear_var = ctk.StringVar(value=list(self.CLEAR_OPTIONS)[0])
        ctk.CTkOptionMenu(settings, values=list(self.CLEAR_OPTIONS), variable=self.clear_var,
                          width=170).grid(row=3, column=0, columnspan=3, sticky="w",
                                          padx=(16, 6), pady=(0, 14))
        ctk.CTkButton(settings, text="Clear history", width=100, fg_color="#dc2626",
                      hover_color="#b91c1c", command=self.clear_history
                      ).grid(row=3, column=3, sticky="e", padx=(0, 16), pady=(0, 14))

        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 14))
        footer.grid_columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(footer, text="", text_color=MUTED, anchor="w",
                                   font=ctk.CTkFont(family=FONT, size=12))
        self.status.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(footer, text="Hide to tray", width=110, command=self.hide
                      ).grid(row=0, column=1, padx=6)
        ctk.CTkButton(footer, text="Quit", width=80, fg_color="#dc2626", hover_color="#b91c1c",
                      command=self.quit_app).grid(row=0, column=2)

    # ---- device cards
    @staticmethod
    def bind_click(widget, callback):
        widget.bind("<Button-1>", lambda _e: callback())
        for child in widget.winfo_children():
            App.bind_click(child, callback)

    @staticmethod
    def badge_info(dev):
        media = dev["media"]
        bus = (dev["bus"] or "").strip()
        bus = "" if bus.lower() in ("", "unknown", "unspecified") else bus
        color = {"SSD": SSD_COLOR, "HDD": HDD_COLOR}.get(media, UNK_COLOR)
        label = media if media in ("SSD", "HDD") else "Drive (type unknown)"
        return f"{bus} {label}".strip(), color

    def build_cards(self, devs):
        for w in self.cards.winfo_children():
            w.destroy()
        self.dev_cards = {}
        n = len(devs)
        for i in range(self.MAX_CARDS):
            self.cards.grid_columnconfigure(i, weight=1 if i < n else 0, uniform="cards")
        for i, d in enumerate(devs):
            card = ctk.CTkFrame(self.cards, corner_radius=14, fg_color=CARD,
                                border_width=2, border_color=CARD)
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            top = ctk.CTkFrame(card, fg_color="transparent")
            top.pack(fill="x", padx=14, pady=(10, 0))
            text, color = self.badge_info(d)
            ctk.CTkLabel(top, text=f" {text} ", fg_color=color, text_color="white",
                         corner_radius=6, height=20,
                         font=ctk.CTkFont(family=FONT, size=11, weight="bold")
                         ).pack(side="left")
            where = ", ".join(f"{l}:" for l in d["letters"]) or "no drive letter"
            size = f"  -  {fmt(d['size'])}" if d["size"] else ""
            gone = "  (not connected)" if not d["connected"] else ""
            ctk.CTkLabel(top, text=f"{where}{size}{gone}", text_color=MUTED,
                         font=ctk.CTkFont(family=FONT, size=12)).pack(side="left", padx=8)
            ctk.CTkLabel(card, text=shorten(d["label"], 32), anchor="w",
                         font=ctk.CTkFont(family=FONT, size=14, weight="bold")
                         ).pack(anchor="w", padx=14, pady=(4, 0))
            value = ctk.CTkLabel(card, text="-",
                                 font=ctk.CTkFont(family=FONT, size=22, weight="bold"))
            value.pack(anchor="w", padx=14)
            sub = ctk.CTkLabel(card, text="", text_color=MUTED,
                               font=ctk.CTkFont(family=FONT, size=12))
            sub.pack(anchor="w", padx=14, pady=(0, 10))
            self.bind_click(card, lambda k=d["disk"]: self.select(k))
            self.dev_cards[d["disk"]] = {"frame": card, "value": value, "sub": sub}

    def select(self, key):
        self.sel = key
        self.refresh()

    # ---- data
    def query(self, days):
        today = dt.date.today()
        start = (today - dt.timedelta(days=days)).isoformat()
        trend_start = (today - dt.timedelta(days=self.TREND_DAYS - 1)).isoformat()
        low = min(start, trend_start)

        con = db_connect()
        prows = con.execute("SELECT disk, name, SUM(bytes) FROM dev_proc_writes WHERE day>=? "
                            "GROUP BY disk, name", (start,)).fetchall()
        drows = con.execute("SELECT day, disk, bytes FROM dev_disk_writes WHERE day>=?",
                            (low,)).fetchall()
        tracked = {d: (c, f) for d, c, f in con.execute(
            "SELECT disk, COUNT(DISTINCT day), MIN(day) FROM dev_disk_writes GROUP BY disk")}
        devrows = con.execute("SELECT disk, label, media, bus, size, letters, last_seen "
                              "FROM devices").fetchall()
        con.close()

        procs, disk_days = {}, {}
        for disk, name, b in prows:
            procs.setdefault(disk, {})[name] = b
        for day, disk, b in drows:
            disk_days.setdefault(disk, {})[day] = b
        pend_p, pend_d = self.sampler.pending()
        for (day, disk, name), b in pend_p.items():
            if day >= start:
                d = procs.setdefault(disk, {})
                d[name] = d.get(name, 0) + b
        for (day, disk), b in pend_d.items():
            dd = disk_days.setdefault(disk, {})
            dd[day] = dd.get(day, 0) + b

        totals = {disk: sum(b for dy, b in dd.items() if dy >= start)
                  for disk, dd in disk_days.items()}
        trends = {}
        for disk, dd in disk_days.items():
            trends[disk] = [(today - dt.timedelta(days=i),
                             dd.get((today - dt.timedelta(days=i)).isoformat(), 0))
                            for i in range(self.TREND_DAYS - 1, -1, -1)]

        connected = self.sampler.devices
        cutoff = (today - dt.timedelta(days=30)).isoformat()
        devs = []
        for disk, label, media, bus, size, letters, last in devrows:
            live = connected.get(disk)
            if not live and (last or "") < cutoff:
                continue
            num = live["num"] if live else ""
            devs.append({
                "disk": disk, "label": label,
                "media": live["media"] if live else media,
                "bus": live["bus"] if live else (bus or ""),
                "size": live["size"] if live else (size or 0),
                "letters": live["letters"] if live else [x for x in (letters or "").split(",") if x],
                "connected": bool(live),
                "num": int(num) if str(num).isdigit() else 999,
            })
        devs.sort(key=lambda d: (not d["connected"], d["num"], d["label"]))
        return {"devs": devs[: self.MAX_CARDS], "procs": procs, "totals": totals,
                "trends": trends, "tracked": tracked}

    def default_selection(self, devs):
        sys_key = self.sampler.letter_map.get(self.sampler.sys_letter)
        keys = [d["disk"] for d in devs]
        return sys_key if sys_key in keys else keys[0]

    def refresh(self):
        days = self.PERIODS[self.period_var.get()]
        data = self.query(days)
        devs = data["devs"]
        if not devs:
            return
        keys = [d["disk"] for d in devs]
        if self.sel not in keys:
            self.sel = self.default_selection(devs)

        sig = tuple((d["disk"], d["label"], d["media"], d["bus"], tuple(d["letters"]),
                     d["connected"]) for d in devs)
        if sig != self.card_sig:
            self.build_cards(devs)
            self.card_sig = sig

        period = self.period_var.get().lower()
        for d in devs:
            c = self.dev_cards[d["disk"]]
            ranked = sorted(data["procs"].get(d["disk"], {}).items(),
                            key=lambda kv: kv[1], reverse=True)
            c["value"].configure(text=fmt(data["totals"].get(d["disk"], 0)))
            c["sub"].configure(text=f"written ({period})" +
                               (f"  -  top: {shorten(friendly(ranked[0][0]), 18)}" if ranked else ""))
            c["frame"].configure(border_color=ACCENT if d["disk"] == self.sel else CARD)

        dev = next(d for d in devs if d["disk"] == self.sel)
        where = ", ".join(f"{l}:" for l in dev["letters"])
        kind = dev["media"] if dev["media"] in ("SSD", "HDD") else "drive"
        self.list_title.configure(text=f"Top 10 writers on {shorten(dev['label'], 28)}"
                                       + (f" ({where})" if where else ""))
        self.chart_title.configure(text=f"{kind.upper() if kind != 'drive' else 'Drive'} writes, "
                                        f"last {self.TREND_DAYS} days")

        ranked = sorted(data["procs"].get(self.sel, {}).items(),
                        key=lambda kv: kv[1], reverse=True)[:10]
        maxb = ranked[0][1] if ranked else 1
        if ranked:
            self.empty_lbl.pack_forget()
        else:
            self.empty_lbl.pack(pady=30)
        for i, row in enumerate(self.rows):
            if i < len(ranked):
                name, b = ranked[i]
                fr = friendly(name)
                row["name"].configure(text=fr)
                row["exe"].configure(text=name if fr != name else "")
                row["size"].configure(text=fmt(b))
                row["bar"].set(b / maxb if maxb else 0)
                row["bar"].configure(progress_color=WARM if i == 0 else ACCENT)
                row["frame"].pack(fill="x", padx=14, pady=3)
            else:
                row["frame"].pack_forget()

        self.trend = data["trends"].get(self.sel) or [
            (dt.date.today() - dt.timedelta(days=i), 0)
            for i in range(self.TREND_DAYS - 1, -1, -1)]
        self.draw_chart()

        note = ""
        if not self.sampler.detect_ok:
            note = "  -  drive letters could not be detected, per-app split unavailable"
        self.status.configure(
            text=f"Updated {time.strftime('%H:%M:%S')}  -  sampling every {SAMPLE_INTERVAL}s{note}")

    def tick(self):
        if self.state() == "normal":
            self.refresh()
        self.after(5000, self.tick)

    # ---- chart
    def draw_chart(self):
        c = self.chart
        c.delete("all")
        dark = ctk.get_appearance_mode() == "Dark"
        c.configure(bg=CARD[1] if dark else CARD[0])
        w, h = c.winfo_width(), c.winfo_height()
        if w < 60 or h < 60 or not self.trend:
            return
        muted = MUTED[1] if dark else MUTED[0]
        pl, pr, pt, pb = 6, 6, 22, 20
        n = len(self.trend)
        slot = (w - pl - pr) / n
        bw = slot * 0.62
        maxv = max(v for _, v in self.trend) or 1
        max_i = max(range(n), key=lambda i: self.trend[i][1])
        for i, (d, v) in enumerate(self.trend):
            x0 = pl + i * slot + (slot - bw) / 2
            bh = (v / maxv) * (h - pt - pb)
            y1 = h - pb
            color = WARM if i == n - 1 else ACCENT
            if v > 0:
                c.create_rectangle(x0, y1 - max(bh, 2), x0 + bw, y1, fill=color, outline="")
            else:
                c.create_rectangle(x0, y1 - 2, x0 + bw, y1, fill=muted, outline="")
            c.create_text(x0 + bw / 2, y1 + 10, text=str(d.day), fill=muted, font=(FONT, 8))
            if v > 0 and (i == max_i or i == n - 1):
                c.create_text(x0 + bw / 2, y1 - bh - 8, text=fmt(v), fill=muted, font=(FONT, 8))

    # ---- actions
    def save_alert(self):
        try:
            val = float(self.alert_entry.get().replace(",", "."))
            if val <= 0:
                raise ValueError
        except ValueError:
            self.status.configure(text="Enter a positive number of GB for the alert threshold.")
            return
        self.sampler.alert_gb = val
        set_setting("alert_gb", val)
        self.status.configure(text=f"Alert threshold saved: {val:g} GB/day per app (SSDs only)")

    def toggle_theme(self):
        mode = "dark" if self.theme_switch.get() else "light"
        ctk.set_appearance_mode(mode)
        set_setting("theme", mode)
        self.after(150, self.draw_chart)

    def export(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")],
                                            initialfile="ssd_writes_history.csv")
        if not path:
            return
        con = db_connect()
        self.sampler.flush(con)
        rows = con.execute(
            "SELECT w.day, COALESCE(d.label, w.disk), COALESCE(d.media, ''), w.name, w.bytes "
            "FROM dev_proc_writes w LEFT JOIN devices d ON d.disk = w.disk "
            "ORDER BY w.day DESC, 2, w.bytes DESC").fetchall()
        con.close()
        with open(path, "w", newline="", encoding="utf-8") as f:
            wr = csv.writer(f)
            wr.writerow(["Day", "Drive", "Drive type", "Process", "Bytes written (estimate)",
                         "Human readable"])
            for day, drive, media, name, b in rows:
                wr.writerow([day, drive, media, name, b, fmt(b)])
        self.status.configure(text=f"Exported {len(rows)} rows to {path}")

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
                      text_color=("#111827", "#e5e7eb"), command=lambda: answer(False)
                      ).pack(side="left", padx=6)
        ctk.CTkButton(btns, text="Delete", width=100, fg_color="#dc2626",
                      hover_color="#b91c1c", command=lambda: answer(True)).pack(side="left", padx=6)
        dlg.protocol("WM_DELETE_WINDOW", lambda: answer(False))
        dlg.after(150, lambda: (dlg.lift(), dlg.focus_force(), dlg.grab_set()))
        self.wait_window(dlg)
        return result["ok"]

    def clear_history(self):
        days = self.CLEAR_OPTIONS[self.clear_var.get()]
        if days is None:
            msg = "Delete ALL stored write history for ALL drives? This cannot be undone."
        else:
            msg = f"Delete all history older than {days} days? This cannot be undone."
        if not self.confirm(msg):
            return
        tables = ("dev_proc_writes", "dev_disk_writes", "proc_writes", "disk_writes")  # last 2: legacy
        con = db_connect()
        try:
            if days is None:
                self.sampler.clear_pending()
                for t in tables:
                    try:
                        con.execute(f"DELETE FROM {t}")
                    except sqlite3.OperationalError:
                        pass
                live = list(self.sampler.devices)
                if live:
                    con.execute("DELETE FROM devices WHERE disk NOT IN (%s)"
                                % ",".join("?" * len(live)), live)
                else:
                    con.execute("DELETE FROM devices")
            else:
                cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
                for t in tables:
                    try:
                        con.execute(f"DELETE FROM {t} WHERE day < ?", (cutoff,))
                    except sqlite3.OperationalError:
                        pass
            con.commit()
            con.execute("VACUUM")
            done = "History cleared." if days is None else f"Deleted history older than {days} days."
        except sqlite3.Error as err:
            done = f"Could not clear history: {err}"
        finally:
            con.close()
        self.card_sig = None
        self.refresh()
        self.status.configure(text=done)

    # ---- tray
    def make_tray(self):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=ACCENT)
        d.rounded_rectangle((14, 36, 22, 52), radius=2, fill="white")
        d.rounded_rectangle((28, 24, 36, 52), radius=2, fill="white")
        d.rounded_rectangle((42, 12, 50, 52), radius=2, fill=WARM)
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda: self.after(0, self.show), default=True),
            pystray.MenuItem("Quit", lambda: self.after(0, self.quit_app)))
        self.icon = pystray.Icon("ssdmon", img, "SSD WriteWatch", menu)
        self.icon.run_detached()

    def notify(self, msg):
        if self.icon:
            try:
                self.icon.notify(msg, "High SSD writes")
            except Exception:
                pass

    def on_unmap(self, e):
        if e.widget is self and self.state() == "iconic":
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
        self.sampler.join(timeout=5)
        if self.icon:
            self.icon.stop()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
