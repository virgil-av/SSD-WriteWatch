"""
SSD Write Monitor v2 - modern UI

Tracks per-process disk writes, logs them to SQLite, lives in the system tray.
Uses the SAME database as v1 (~/ssd_write_monitor.db), so your history carries
over. Do not run v1 and v2 at the same time (writes would be counted twice).

Install:   pip install psutil pystray pillow customtkinter
Run:       pythonw ssd_write_monitor_v2.py   (or use Launch_SSD_Monitor_v2.bat)

Notes:
- Run as Administrator to see ALL processes.
- Windows' per-process "write bytes" counts all file I/O a process issues
  (including cached writes), so it is a strong indicator, not an exact count of
  NAND wear. "Physical disk writes" is the real system-wide total.
"""
import csv
import datetime as dt
import os
import sqlite3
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
DEFAULT_ALERT_GB = 5.0          # default per-process daily alert threshold
DB_PATH = os.path.join(os.path.expanduser("~"), "ssd_write_monitor.db")

ACCENT = "#3b82f6"
WARM = "#f59e0b"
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


# ----------------------------------------------------------------- database
def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS proc_writes("
                "day TEXT, name TEXT, bytes INTEGER, PRIMARY KEY(day, name))")
    con.execute("CREATE TABLE IF NOT EXISTS disk_writes("
                "day TEXT PRIMARY KEY, bytes INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS settings("
                "key TEXT PRIMARY KEY, value TEXT)")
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


# ------------------------------------------------------------------ sampler
class Sampler(threading.Thread):
    def __init__(self, on_alert, alert_gb):
        super().__init__(daemon=True)
        self.on_alert = on_alert
        self.alert_gb = alert_gb
        self.stop_flag = threading.Event()
        self.lock = threading.Lock()
        self.prev = {}
        self.acc = {}
        self.disk_acc = {}
        self.prev_disk = None
        self.alerted = set()
        self.first = True

    def sample(self):
        day = dt.date.today().isoformat()
        seen = {}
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
                k = (day, p.info["name"] or "unknown")
                with self.lock:
                    self.acc[k] = self.acc.get(k, 0) + delta
        self.prev = seen
        self.first = False

        dio = psutil.disk_io_counters()
        if dio:
            if self.prev_disk is not None:
                d = dio.write_bytes - self.prev_disk
                if d > 0:
                    with self.lock:
                        self.disk_acc[day] = self.disk_acc.get(day, 0) + d
            self.prev_disk = dio.write_bytes

    def pending(self):
        with self.lock:
            return dict(self.acc), dict(self.disk_acc)

    def clear_pending(self):
        """Forget unsaved data (used when the whole history is cleared)."""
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
            for (day, name), b in acc.items():
                con.execute("INSERT INTO proc_writes VALUES(?,?,?) "
                            "ON CONFLICT(day,name) DO UPDATE SET bytes=bytes+excluded.bytes",
                            (day, name, b))
            for day, b in dacc.items():
                con.execute("INSERT INTO disk_writes VALUES(?,?) "
                            "ON CONFLICT(day) DO UPDATE SET bytes=bytes+excluded.bytes",
                            (day, b))
            con.commit()
        except Exception:
            with self.lock:                      # put data back, retry next time
                for k, b in acc.items():
                    self.acc[k] = self.acc.get(k, 0) + b
                for k, b in dacc.items():
                    self.disk_acc[k] = self.disk_acc.get(k, 0) + b
            return
        day = dt.date.today().isoformat()
        limit = self.alert_gb * 1024 ** 3
        for name, b in con.execute("SELECT name, bytes FROM proc_writes WHERE day=?", (day,)):
            if b > limit and (day, name) not in self.alerted:
                self.alerted.add((day, name))
                self.on_alert(f"{friendly(name)} has written {fmt(b)} today")

    def run(self):
        con = db_connect()
        last_flush = time.time()
        while not self.stop_flag.is_set():
            try:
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
        self.title("SSD Write Monitor")
        self.geometry("1040x700")
        self.minsize(960, 660)

        self.icon = None
        self.trend = []
        self.sampler = Sampler(self.notify, alert)
        self.sampler.start()

        self.build_ui(mode, alert)
        self.protocol("WM_DELETE_WINDOW", self.hide)
        self.bind("<Unmap>", self.on_unmap)
        self.make_tray()
        self.refresh()
        self.after(5000, self.tick)

    # ---- layout
    def make_card(self, parent, col, caption):
        card = ctk.CTkFrame(parent, corner_radius=14, fg_color=CARD)
        card.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 8, 0))
        ctk.CTkLabel(card, text=caption.upper(), text_color=MUTED,
                     font=ctk.CTkFont(family=FONT, size=11, weight="bold")
                     ).pack(anchor="w", padx=16, pady=(12, 0))
        value = ctk.CTkLabel(card, text="-", font=ctk.CTkFont(family=FONT, size=24, weight="bold"))
        value.pack(anchor="w", padx=16)
        sub = ctk.CTkLabel(card, text="", text_color=MUTED, font=ctk.CTkFont(family=FONT, size=12))
        sub.pack(anchor="w", padx=16, pady=(0, 12))
        return value, sub

    def build_ui(self, mode, alert):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        # header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        header.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(header, text="SSD Write Monitor",
                     font=ctk.CTkFont(family=FONT, size=26, weight="bold")
                     ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(header, text="Who is writing to your drive, and how much",
                     text_color=MUTED, font=ctk.CTkFont(family=FONT, size=13)
                     ).grid(row=1, column=0, sticky="w")
        self.period_var = ctk.StringVar(value="Today")
        ctk.CTkSegmentedButton(header, values=list(self.PERIODS), variable=self.period_var,
                               command=lambda _v: self.refresh(),
                               font=ctk.CTkFont(family=FONT, size=13)
                               ).grid(row=0, column=2, rowspan=2, sticky="e")

        # summary cards
        cards = ctk.CTkFrame(self, fg_color="transparent")
        cards.grid(row=1, column=0, sticky="ew", padx=20, pady=(4, 8))
        for i in range(3):
            cards.grid_columnconfigure(i, weight=1, uniform="cards")
        self.card_disk = self.make_card(cards, 0, "Physical disk writes")
        self.card_top = self.make_card(cards, 1, "Top writer")
        self.card_track = self.make_card(cards, 2, "History tracked")

        # main area
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 8))
        main.grid_columnconfigure(0, weight=3, uniform="main")
        main.grid_columnconfigure(1, weight=2, uniform="main")
        main.grid_rowconfigure(0, weight=1)

        # top 10 list
        left = ctk.CTkFrame(main, corner_radius=14, fg_color=CARD)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        ctk.CTkLabel(left, text="Top 10 writers",
                     font=ctk.CTkFont(family=FONT, size=16, weight="bold")
                     ).pack(anchor="w", padx=16, pady=(12, 6))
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

        # right column
        right = ctk.CTkFrame(main, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(0, weight=1)
        right.grid_columnconfigure(0, weight=1)

        chart_card = ctk.CTkFrame(right, corner_radius=14, fg_color=CARD)
        chart_card.grid(row=0, column=0, sticky="nsew", pady=(0, 8))
        ctk.CTkLabel(chart_card, text="Disk writes, last 14 days",
                     font=ctk.CTkFont(family=FONT, size=16, weight="bold")
                     ).pack(anchor="w", padx=16, pady=(12, 0))
        self.chart = tk.Canvas(chart_card, highlightthickness=0, height=150)
        self.chart.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.chart.bind("<Configure>", lambda _e: self.draw_chart())

        settings = ctk.CTkFrame(right, corner_radius=14, fg_color=CARD)
        settings.grid(row=1, column=0, sticky="ew")
        ctk.CTkLabel(settings, text="Settings",
                     font=ctk.CTkFont(family=FONT, size=16, weight="bold")
                     ).grid(row=0, column=0, columnspan=4, sticky="w", padx=16, pady=(12, 6))
        ctk.CTkLabel(settings, text="Alert above", text_color=MUTED
                     ).grid(row=1, column=0, sticky="w", padx=(16, 6))
        self.alert_entry = ctk.CTkEntry(settings, width=60)
        self.alert_entry.insert(0, f"{alert:g}")
        self.alert_entry.grid(row=1, column=1)
        ctk.CTkLabel(settings, text="GB/day per app", text_color=MUTED
                     ).grid(row=1, column=2, sticky="w", padx=6)
        ctk.CTkButton(settings, text="Save", width=60, command=self.save_alert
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

        # footer
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 14))
        footer.grid_columnconfigure(0, weight=1)
        self.status = ctk.CTkLabel(footer, text="", text_color=MUTED,
                                   font=ctk.CTkFont(family=FONT, size=12))
        self.status.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(footer, text="Hide to tray", width=110, command=self.hide
                      ).grid(row=0, column=1, padx=6)
        ctk.CTkButton(footer, text="Quit", width=80, fg_color="#dc2626", hover_color="#b91c1c",
                      command=self.quit_app).grid(row=0, column=2)

    # ---- data
    def query(self, days):
        today = dt.date.today()
        start = (today - dt.timedelta(days=days)).isoformat()
        trend_start = (today - dt.timedelta(days=self.TREND_DAYS - 1)).isoformat()
        low = min(start, trend_start)

        con = db_connect()
        procs = dict(con.execute("SELECT name, SUM(bytes) FROM proc_writes WHERE day>=? "
                                 "GROUP BY name", (start,)).fetchall())
        disk_days = dict(con.execute("SELECT day, bytes FROM disk_writes WHERE day>=?",
                                     (low,)).fetchall())
        tracked, first = con.execute("SELECT COUNT(DISTINCT day), MIN(day) FROM proc_writes"
                                     ).fetchone()
        con.close()

        pend_p, pend_d = self.sampler.pending()
        for (day, name), b in pend_p.items():
            if day >= start:
                procs[name] = procs.get(name, 0) + b
        for day, b in pend_d.items():
            disk_days[day] = disk_days.get(day, 0) + b

        disk_total = sum(b for d, b in disk_days.items() if d >= start)
        trend = []
        for i in range(self.TREND_DAYS - 1, -1, -1):
            d = today - dt.timedelta(days=i)
            trend.append((d, disk_days.get(d.isoformat(), 0)))
        ranked = sorted(procs.items(), key=lambda kv: kv[1], reverse=True)
        return ranked, disk_total, trend, tracked, first

    def refresh(self):
        days = self.PERIODS[self.period_var.get()]
        ranked, disk_total, trend, tracked, first = self.query(days)
        self.trend = trend

        # cards
        self.card_disk[0].configure(text=fmt(disk_total))
        self.card_disk[1].configure(text=f"written ({self.period_var.get().lower()})")
        if ranked:
            name, b = ranked[0]
            total = sum(v for _, v in ranked) or 1
            self.card_top[0].configure(text=friendly(name))
            self.card_top[1].configure(text=f"{fmt(b)}  -  {b / total:.0%} of app writes")
        else:
            self.card_top[0].configure(text="-")
            self.card_top[1].configure(text="no data yet")
        self.card_track[0].configure(text=f"{tracked or 0} day{'s' if tracked != 1 else ''}")
        self.card_track[1].configure(text=f"since {first}" if first else "just started")

        # rows
        top = ranked[:10]
        maxb = top[0][1] if top else 1
        if top:
            self.empty_lbl.pack_forget()
        else:
            self.empty_lbl.pack(pady=30)
        for i, row in enumerate(self.rows):
            if i < len(top):
                name, b = top[i]
                fr = friendly(name)
                row["name"].configure(text=fr)
                row["exe"].configure(text=name if fr != name else "")
                row["size"].configure(text=fmt(b))
                row["bar"].set(b / maxb if maxb else 0)
                row["bar"].configure(progress_color=WARM if i == 0 else ACCENT)
                row["frame"].pack(fill="x", padx=14, pady=3)
            else:
                row["frame"].pack_forget()

        self.draw_chart()
        self.status.configure(
            text=f"Updated {time.strftime('%H:%M:%S')}  -  sampling every {SAMPLE_INTERVAL}s  -  "
                 f"data: {DB_PATH}")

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
            c.create_text(x0 + bw / 2, y1 + 10, text=str(d.day), fill=muted,
                          font=(FONT, 8))
            if v > 0 and (i == max_i or i == n - 1):
                c.create_text(x0 + bw / 2, y1 - bh - 8, text=fmt(v), fill=muted,
                              font=(FONT, 8))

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
        self.status.configure(text=f"Alert threshold saved: {val:g} GB/day per app")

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
        self.sampler.flush(db_connect())
        con = db_connect()
        rows = con.execute("SELECT day, name, bytes FROM proc_writes "
                           "ORDER BY day DESC, bytes DESC").fetchall()
        con.close()
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Day", "Process", "Bytes written", "Human readable"])
            for day, name, b in rows:
                w.writerow([day, name, b, fmt(b)])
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
        choice = self.clear_var.get()
        days = self.CLEAR_OPTIONS[choice]
        if days is None:
            msg = "Delete ALL stored write history? This cannot be undone."
        else:
            msg = f"Delete all history older than {days} days? This cannot be undone."
        if not self.confirm(msg):
            return
        con = db_connect()
        try:
            if days is None:
                self.sampler.clear_pending()
                con.execute("DELETE FROM proc_writes")
                con.execute("DELETE FROM disk_writes")
            else:
                cutoff = (dt.date.today() - dt.timedelta(days=days)).isoformat()
                con.execute("DELETE FROM proc_writes WHERE day < ?", (cutoff,))
                con.execute("DELETE FROM disk_writes WHERE day < ?", (cutoff,))
            con.commit()
            con.execute("VACUUM")                 # shrink the database file
            done = "History cleared." if days is None else f"Deleted history older than {days} days."
        except sqlite3.Error as err:
            done = f"Could not clear history: {err}"
        finally:
            con.close()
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
        self.icon = pystray.Icon("ssdmon", img, "SSD Write Monitor", menu)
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
