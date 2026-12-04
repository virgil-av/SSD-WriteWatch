# SSD WriteWatch

**Find out which Windows apps, drivers and browser extensions are writing the most data to your SSD.**

SSD WriteWatch is a free, open-source **SSD write monitor for Windows 10 and 11**. It runs quietly in the system tray, records how much data every process writes each day, and shows you a clean **Top 10 writers** list, so you can spot software that is causing excessive disk writes and unnecessary SSD wear.

<p align="center">
  <img src="docs/screenshot.png" width="750" style="margin:5px;" />
</p>


## Why this exists

Excessive background writes have been in the news. In November 2026, users reported that recent **NVIDIA GeForce drivers** (versions 621.14 and 621.24) were writing large amounts of data to SSDs while the PC was idle, with figures of up to roughly 30 GB per hour reported, traced to a log file. NVIDIA followed with hotfix 621.35 and then driver 621.40. Earlier, an **AMD Radeon** driver component (`atieclxx.exe`) was reported doing something similar, and a report on an **Adobe Acrobat Chrome extension** described over 300 GB of write activity in three days.

Reading about it is one thing. Knowing whether *your* machine is affected is another. Windows has no built-in daily history of per-app writes, and Task Manager only shows totals since each process started. SSD WriteWatch fills that gap.

Some context, so you don't panic: a high write figure does **not** mean your SSD is about to fail. Modern SSDs are rated for hundreds of terabytes written (TBW), and per-process counters are an indicator rather than an exact measure of flash wear (see [Limitations](#limitations)). The point is to find and fix pointless writes, not to alarm you.

News coverage:
[NVIDIA 621.35 hotfix](https://wccftech.com/nvidia-releases-gpu-hotfix-driver-621-35-fixes-excessive-ssd-writes/) ·
[NVIDIA 621.40 driver](https://www.techrepublic.com/article/news-nvidia-621-40-ssd-write-bug-fix/) ·
[AMD Radeon `atieclxx.exe`](https://wccftech.com/amd-radeon-driver-bug-degrades-ssd-health-atieclxx-excessive-writes/) ·
[Adobe Acrobat Chrome extension](https://wccftech.com/your-chrome-extensions-could-be-silently-wearing-out-your-ssd-adobe-acrobat-extension-implicated-in-over-300gb-of-write-activity-in-just-three-days/)

This project is not affiliated with NVIDIA, AMD, Adobe or Microsoft.

---

## Features

- **Per-process write tracking**: samples every process every 10 seconds and logs daily totals.
- **Top 10 writers**: ranked list with bars, for Today, the last 7 days or the last 30 days.
- **Physical disk writes**: the real system-wide total written to your drives, shown alongside the per-app numbers.
- **14-day trend chart**: spot the day something started misbehaving.
- **System tray app**: close or minimize the window and it keeps monitoring in the background.
- **Alerts**: a tray notification when any single app writes more than your threshold in a day (default 5 GB, configurable).
- **Readable names**: `msedge.exe` shows as "Microsoft Edge", `MsMpEng.exe` as "Windows Defender", and so on.
- **Export to CSV**: your full daily history, ready for Excel or your own analysis.
- **Clear history**: delete everything, or only data older than 7, 30 or 90 days.
- **Dark and light mode**.
- **Private and offline**: all data stays in a local SQLite file. Nothing is uploaded and no network access is needed after installation.

---

## Quick start

### Requirements

- Windows 10 or 11
- [Python 3.9+](https://www.python.org/downloads/) (tick "Add python.exe to PATH" during setup)

### Easiest way

1. Download or clone this repository.
2. Double-click **`Launch_SSD_Monitor_v2.bat`**.

The launcher installs the required packages on first run, asks for Administrator rights (so every process can be seen), and starts the app with no console window.

### Manual way

```bash
pip install psutil pystray pillow customtkinter
pythonw ssd_write_monitor_v2.py
```

### Start with Windows

Press `Win + R`, type `shell:startup`, and put a shortcut to `Launch_SSD_Monitor_v2.bat` in the folder that opens. If you don't want a UAC prompt at every login, open the .bat in a text editor and set `RUN_AS_ADMIN=0`. Some protected system processes will then be hidden.

---

## How to use it

1. Leave it running for a few hours or a day. The numbers become meaningful over time.
2. Open it from the tray icon and check the **Top 10 writers** list.
3. If something looks unusually high, investigate it:
   - Compare it against the **14-day chart** to see when it started.
   - Use [Process Monitor](https://learn.microsoft.com/sysinternals/downloads/procmon) from Microsoft Sysinternals to see exactly which files that process is writing.
   - Check [CrystalDiskInfo](https://crystalmark.info/en/software/crystaldiskinfo/) for your SSD's lifetime "Total Host Writes" and compare it with the drive's rated TBW.

**Tips for specific cases**

- **GPU drivers**: look for NVIDIA or AMD processes near the top, especially while the PC is idle. If you are affected, check the vendor's release notes for a fixed driver.
- **Browser extensions**: extensions run inside the browser, so their writes appear under `chrome.exe` or `msedge.exe`, not under the extension's name. If your browser is far ahead of everything else, try disabling extensions one by one and watching the numbers.
- **Browsers in general**: they write a lot of cache, history and session data. Being number one is common and often normal.

---

## How it works

A background thread uses [`psutil`](https://github.com/giampaolo/psutil) to read each process's cumulative `write_bytes` counter every 10 seconds and records the difference since the previous reading. Daily totals are saved to a SQLite database every minute. The window reads that database (plus any not-yet-saved data) to build the display.

- Database location: `C:\Users\<you>\ssd_write_monitor.db`
- Sampling interval and save interval: constants at the top of `ssd_write_monitor_v2.py`
- Alert threshold and theme: saved in the same database

To reset everything, use **Clear history** in the app, or quit it and delete the database file.

---

## Limitations

- **Process counters are not NAND wear.** Windows' per-process write counter includes all file I/O a process issues, including writes that land in the cache and some pipe or network I/O. Treat the Top 10 as a strong pointer to the culprit, and the **Physical disk writes** figure as the true total. Even that figure does not include write amplification inside the SSD.
- **Short-lived processes can be missed.** A process that starts and exits between two 10-second samples won't be counted.
- **Administrator rights are needed to see everything.** Without them, protected and system processes are skipped.
- **Windows only.** It is built for Windows 10 and 11.
- **Measures, doesn't fix.** It tells you who is writing. What to do about it is up to you.

---

## FAQ

**Will this itself wear out my SSD?**
No. It writes a few kilobytes to its database once a minute.

**Does it send any data anywhere?**
No. Everything stays on your machine.

**Can I run it alongside Task Manager or Resource Monitor?**
Yes. They don't interfere with each other.

**Where do I change the alert threshold?**
In the Settings card inside the app.

---

## Contributing

Issues and pull requests are welcome. Ideas that would be useful:

- A per-app history view (click an app to see its daily writes)
- Per-drive breakdowns
- Linux and macOS support
- A packaged `.exe` release

---

## License

Copyright (c) 2026 Avram Virgil

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

---

<sub>Keywords: SSD write monitor, SSD wear, excessive SSD writes, disk write monitor Windows, per-process disk writes, SSD lifespan, TBW, NVIDIA driver SSD writes, AMD driver SSD writes, find what is writing to my SSD, Windows 10, Windows 11, Python, psutil, system tray.</sub>
