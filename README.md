# SSD WriteWatch

**Find out which Windows apps, drivers and browser extensions are writing the most data to your SSD.**

SSD WriteWatch is a free, open-source **SSD write monitor for Windows 10 and 11**. It runs quietly in the system tray, records how much data every process writes each day, and shows you a clean **Top 10 writers** list, so you can spot software that is causing excessive disk writes and unnecessary SSD wear.

<p align="center">
  <img src="docs/screenshot.png" width="750" style="margin:5px;" />
</p>

---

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

- **System SSD only.** On first start the app finds the physical disk behind your system drive (normally `C:`) and monitors only that disk. Other drives are never listed, recorded or shown.
- **Exact writes.** Windows' own write counter for that one disk, sampled every 5 seconds.
- **SMART as the health source.** Lifetime host writes and reads, life used, available spare, temperature, power-on time, power cycles, unsafe shutdowns, media errors, and NAND writes (write amplification) when the drive reports them. NVMe drives are read natively through Windows, so no extra software is needed. SATA SSDs use [smartmontools](https://www.smartmontools.org/) when installed, with Windows reliability counters as a last resort.
- **Endurance outlook.** An estimate of how long the drive lasts at your current write rate, based on SMART life used or the rated TBW you enter.
- **Daily trend from two sources.** Switch the chart between the Windows counter and SMART. SMART also captures writes made while the app was not running.
- **Reconciliation.** The **Check** tab compares the Windows counter, app-reported writes and SMART, and explains in plain language whether they agree.
- **Evidence-only app attribution.** Only the share of an app's open files that live on the SSD is counted. Apps proven to work on other drives are excluded, and apps with no evidence are never charged to the SSD.
- **Top 10 apps**, scaled so the estimates can never exceed the SSD's real write counter, with the app's own figure shown beside each.
- **Alerts:** per-app write alerts, plus SSD health alerts (critical warning, low spare, media errors, wear, overheating).
- **System tray app**, **CSV export**, **clear history**, dark and light mode.
- **Built to survive problems:** a launcher that installs and repairs dependencies, error dialogs instead of silent failures, a log file, single-instance protection, a database that repairs itself if damaged, a watchdog that restarts crashed monitoring threads, and a `--check` diagnostic mode.
- **Private and offline.** All data stays in a local SQLite file.

---

## Quick start

### Requirements

- Windows 10 or 11
- [Python 3.9+](https://www.python.org/downloads/) (tick "Add python.exe to PATH" during setup)

### Easiest way

1. Download or clone this repository.
2. Double-click **`Launch_SSD_Monitor_v5.bat`**.

The launcher installs the required packages on first run, asks for Administrator rights (so every process can be seen), and starts the app with no console window.

### Diagnose problems

Run **`Diagnose_SSD_Monitor.bat`**. It prints a checklist of everything the monitor needs.

### Manual way

```bash
pip install psutil pystray pillow customtkinter
pythonw ssd_write_monitor_v5.py
```

### Start with Windows

Press `Win + R`, type `shell:startup`, and put a shortcut to `Launch_SSD_Monitor_v5.bat` in the folder that opens. If you don't want a UAC prompt at every login, open the .bat in a text editor and set `RUN_AS_ADMIN=0`. Some protected system processes will then be hidden.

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

- **Finding your SSD:** the app asks Windows which physical disk hosts the system drive, then reads that disk's details (model, type, bus, size). Everything else is ignored. If the SSD also holds other partitions, they count as part of the SSD, because wear happens on the physical drive.
- **Exact writes:** every 5 seconds it reads the write counter of that one physical disk and stores the difference.
- **App attribution:** it reads each app's cumulative write counter (via [`psutil`](https://github.com/giampaolo/psutil)). For the busiest writers it counts how many of their open files are on the SSD versus elsewhere, and charges only the SSD's share. Apps with no files on the SSD are excluded, and apps that can't be inspected are listed as "no evidence" and not charged. Only aggregate totals are kept for "elsewhere", never per app and never per drive.
- **Scaling:** app counters include cached data and non-disk I/O such as pipes and network traffic, so they can far exceed what the SSD received. The Top 10 therefore shows each app's estimate scaled to the SSD's real counter (never scaled up), with the raw app figure beside it.
- **SMART:** a separate thread reads the drive every 5 minutes. NVMe drives are queried through the Windows storage API; SATA SSDs through smartctl.
- **Storage:** `C:\Users\<you>\ssd_write_monitor.db`, with a log in `ssd_writewatch.log`. Exact per-disk history from older versions is imported for your system SSD only. To reset, use **Clear history**.

**SMART access:** run the monitor as Administrator (the launcher does this). For a SATA system SSD, also run `winget install smartmontools`; the launcher offers this once.

**Diagnostics:** run `Diagnose_SSD_Monitor.bat` (or `python ssd_write_monitor_v5.py --check`) to see exactly what works on your PC: Python, packages, administrator rights, which disk C: maps to, the disk counter and each SMART source.

---

## Limitations

- **Per-app numbers are still estimates.** Windows reports each app's total writes, not which drive they went to, so the split comes from open-file evidence. Apps that write through briefly opened files, or that can't be inspected, show up as "no evidence". The disk counter, SMART and the trend chart are exact.
- **App counters over-count disk writes.** They include cached, overwritten and non-disk I/O, which is why browsers often rank first. Use the Check tab to see the ratio on your PC.
- **Short-lived processes can be missed** by the per-app view, though the disk counter still includes their writes (shown as "not accounted for by apps").
- **SMART needs Administrator rights.** Reading NVMe health this way depends on your drive and driver exposing it; if it doesn't, the app falls back to smartctl and then Windows reliability counters, and the Health tab says which source it used.
- **The endurance outlook is a rough estimate.** It needs at least 2% life used, or a rated TBW from your drive's spec sheet, and assumes your future writing matches the recent past.
- **Write amplification is only shown** when the drive reports NAND writes, which many don't.
- **Windows only.**

---

## FAQ

**Will this itself wear out my SSD?**
No. It writes a few kilobytes to its database every 30 seconds.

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

MIT. Add a `LICENSE` file to the repository root, which GitHub can generate for you when you create the repo.

---

<sub>Keywords: SSD write monitor, SSD wear, excessive SSD writes, disk write monitor Windows, per-process disk writes, SSD lifespan, TBW, NVIDIA driver SSD writes, AMD driver SSD writes, find what is writing to my SSD, Windows 10, Windows 11, Python, psutil, system tray.</sub>
