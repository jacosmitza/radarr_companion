# Radarr Companion (v2.0.4)

**A 100% local-first Windows 10/11 Pro utility extending Radarr v3 for multi-drive movie libraries, smart duplicate elimination, stranded intake triage, collection management, and spinning-HDD maintenance.**

> **Author:** Jaco Smit (@jacosmitza)  
> **Runtime:** Local-only Python HTTP server (`http://127.0.0.1:8085`) with an offline, zero-dependency semantic HTML5 dashboard styled to match Radarr v3's dark theme.  
> **User Manual:** [Download / View the PDF User Manual](Radarr_Companion_User_Manual.pdf)

---

## Why Radarr Companion?

Managing a large Radarr movie library spread across multiple internal and external hard drives — especially with manual downloads, Torrent Blackhole setups, or custom franchise folders (such as MCU / DCU) — often runs into gaps in Radarr's built-in tools. **Radarr Companion** fills those gaps safely without ever touching Radarr's SQLite database directly.

---

## Key Features

### 1. Multi-Drive Library Awareness & Selective Folder Controls
- **One-click Radarr Root Folder Sync** (`/api/v3/rootfolder`) plus browsable **Download / Intake** folders and a generic, browsable **Default Staging Folder**.
- **Selective Enable / Ignore Toggle:** Ignore special folders (e.g. *Waiting For*, *Missing*, *Downloading*) so they are skipped during scans and suppressed from offline alerts without removing them from your list.
- **Missing-on-Online-Drive Recovery:** Distinguishes between disconnected external drives and deleted folders on online drives, prompting you to recreate or ignore them.
- **Live Drive Storage Dock:** Compact SVG pie charts showing live used/free space across all mounted drives.
- **Automatic Periodic Disk Scan (Default: 5 min):** Background `rc_auto_scan` scheduler periodically scans all online drives every `X` minutes (configurable `1–1440` min in **Settings**, shown via the `Auto-Scan` status badge). Yields cleanly when local jobs, transfers, HDD defrag, Radarr file moves, or Sonarr Companion disk operations are active. Manual scans reset the countdown, and open browser tabs auto-load updated reports via `/api/scan_results`.

### 2. Smart Duplicate Elimination & Radarr DB Relocation
- Matches duplicates across all online drives using Radarr's TMDB IDs, established folder paths, title/year, and alternate titles.
- **Objective Quality Scoring (`pymediainfo`):** Evaluates resolution, video codec, bit depth, HDR10/Dolby Vision, bitrate, audio codecs/channels, source tags, and file size.
- **Safe Cross-Drive Swaps & Auto-Rename:** Uses a 100 MB free-space safety buffer, `.rc_tmp` size-verified copies, atomic replacement, and automatic renaming to match Radarr's `/api/v3/config/naming` convention.
- **Safe Quarantine:** Sends replaced files to the Windows Recycle Bin (`send2trash`) or a drive-local `_RadarrCompanion_Quarantine` folder, with a built-in Quarantine viewer and purger.

### 3. Stranded Intake Triage & Unmapped Folder Auto-Registration
- Detects stranded single-copy downloads and unmapped movies sitting in your staging folder.
- Automatically organises files into `Movie Title (Year)` folders, moves matching subtitles (`.srt`, `.sub`, `.idx`, `.ass`, `.ssa`, `.vtt`), quarantines leftover clutter (samples, `.nfo`, `.txt`), looks up unmapped movies via `/api/v3/movie/lookup`, registers them in Radarr (`searchForMovie: false`), and triggers `RescanMovie`.

### 4. Collections Manager (Native Radarr + Custom Collections)
- **Native & Custom Collections:** Manage Radarr's native TMDB collections alongside custom tag- or movie-based collections (e.g. *Marvel MCU Movies*, *DCU Movies*).
- **Custom-Tagged Exclusion:** Movies managed by Custom Collections are automatically excluded from general Native Collection scanning to prevent conflicting root-folder warnings.
- **One-Click `+ Create Folder` (Preset or Prompted Location):** Create a collection-named folder for any Native or Custom collection under a saved preset parent location or a browsed location, automatically register it in Radarr (`/api/v3/rootfolder`), add it to Library folders, and optionally move movies straight into it.
- **Two-Phase Bulk Move (Rust `rf_copy.exe` Engine):** Safely moves entire collections (or only misplaced movies via the *Not in Collection Root Only* filter) using concurrent double-buffered Rust I/O (`rf_copy.exe`, with automatic Native Win32 `CopyFileExW` fallback), live MB/s + ETA progress, Pause/Resume, and a 60s stall watchdog — updating Radarr v3 API strictly after disk moves finish.
- **Bulk Delete & Per-Movie Ignore:** Bulk delete with optional disk quarantine and Radarr Import Exclusion, plus per-movie *Ignore* rules remembered in `config.json`.

### 5. Library Maintenance (Spinning HDD Defragmentation)
- Detects physical drive media types via Windows PowerShell (`Get-PhysicalDisk`) and **strictly skips SSDs and unverified drives**.
- Supports scheduled or on-demand defragmentation using Sysinternals `contig64.exe` (file-level) with automatic fallback to Windows `defrag.exe` (drive-level).

### 6. Live Job Queue & Active-Job Shutdown Guard
- Unified FIFO action queue with `Queued` button states, live overall & per-file progress bars, and full activity history.
- **Corruption-Safe Session Guard:** Launching a second instance checks whether the existing session on port `8085` has active running jobs. If a job is in progress, it refuses silent termination (HTTP `409`) and prompts you to **Wait safely for completion (Recommended)**, **Force Close**, or **Cancel & keep existing**. Idle old sessions are replaced gracefully and open dashboard tabs auto-refresh.
- **Windows System Tray & Smart Tab Reuse:** On launch (and when minimised), the console log window hides to the Windows Notification Area with an amber **`R`** tray icon (`Open Dashboard`, `Show/Hide Log Window`, `Exit Radarr Companion`). Restarts focus and refresh your existing browser tab via `BroadcastChannel` + `visibilitychange` instead of spawning duplicates.
- **Modern Dark Web UI:** Enforces `color-scheme: dark`, `scrollbar-gutter: stable`, `tabular-nums`, keyboard `:focus-visible` outlines, skip navigation link, `aria-current="page"`, native `<dialog closedby="...">` modals, `prefers-reduced-motion`, and defensive HTTP security headers (`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`).

---

## Privacy & Security

- **100% Local-First:** Strictly bound to `127.0.0.1:8085`. Zero external CDNs, zero telemetry, zero analytics, and zero cloud uploads.
- **DPAPI-Encrypted API Keys:** Saved Radarr API keys in `config.json` are encrypted at rest using 64-bit Windows DPAPI (`CryptProtectData`), bound to your Windows user account.
- **API-Only Radarr Integration:** Communicates exclusively with your local Radarr v3 HTTP API using serialised writes (`RADARR_WRITE_LOCK`) and retry/backoff — never opens or locks `radarr.db`.
- **Path Boundary & File-Lock Guards:** Every move, import, or purge verifies configured root boundaries and checks for active file locks before touching disk.

---

## Quick Start

### Option A — Run from Python Source (Python 3.9+)
1. Install dependencies:
   ```powershell
   pip install pymediainfo send2trash
   ```
2. Double-click `start_radarr_companion.bat` or run:
   ```powershell
   python radarr_companion.py
   ```
   *(Optional flag: `--no-browser` starts the server without opening a browser tab.)*
3. Your browser opens `http://127.0.0.1:8085` automatically.
4. Open **Settings** → enter your Radarr URL and API Key → **Save & Test**.
5. Open **Library & Drives** → **Sync Root Folders from Radarr**, add your Download/Intake folder(s), and choose a Default Staging Folder.

### Option B — Build a Standalone Windows Executable (Optional)
```powershell
pip install pyinstaller
pyinstaller --clean --noconfirm RadarrCompanion.spec
```
> **Note:** `RadarrCompanion.spec` disables UPX (`upx=False`) and embeds PE version metadata (`version_info.txt`) for cleaner Windows AV/EDR behaviour. Never commit your local `config.json`, `radarr_companion.log`, or third-party Sysinternals binaries (`Contig64.exe`). All are excluded by `.gitignore`.

---

## Version History

- **v2.0.4 (2026-12-28)** — Upgraded **Rust `rf_copy` (v1.1.0)** with adaptive Direct Unbuffered 4 KiB-aligned I/O, NTFS pre-allocation, 64 MiB same-disk burst mode, automatic post-move fragmentation checks + background `Contig64.exe` defrag for spinning HDDs, and safe free-space consolidation (`defrag /X`). Added **bidirectional Radarr ↔ Sonarr Companion peer disk coordination**, **Move Root Folder to Another Drive** (preview + full Radarr API & SQLite migration), **Destination Collision Comparison & Winner Prompt** (using Quality Profiles, Custom Formats, and MediaInfo scores), **On Disk — Missing in Radarr** automatic detection & one-click re-import, **Smart Radarr Live Job Awareness**, **60-second Drive Storage auto-refresh**, automatic completed-card removal with status banners, quiet browser-disconnect handling (`QuietThreadingHTTPServer`), **Radarr v7 safe `PUT` hardening** (stripping read-only nested fields to prevent `RelativePath = NULL`), reentrant `RADARR_WRITE_LOCK` (`threading.RLock()`) deadlock fix, and GitHub Actions Node 24 workflow updates (`actions/checkout@v7`, `actions/upload-artifact@v6`).
- **v2.0.3 (2026-12-22)** — Added **Automatic Periodic Disk Scan** (default 5 min, configurable `1–1440` min in Settings with `#autoScanBadge`, busy-state yielding, and live `/api/scan_results` refresh), **Windows Notification Area (System Tray)** integration with auto-hide console log window, **smart browser tab reuse & focus**, and modern web best practices (`color-scheme: dark`, `scrollbar-gutter: stable`, `tabular-nums`, native `<dialog closedby>`, `prefers-reduced-motion`, and defensive HTTP headers). Replaced all `robocopy.exe` instances with a native **Rust `rf_copy.exe` sidecar** (concurrent double-buffered reader/writer threads + NTFS pre-allocation, inspired by `gelenmedya/rustyfiles` under MIT, built via GitHub Actions `Build rf_copy Windows Sidecar`) with seamless automatic fallback to **Native Win32 unbuffered `CopyFileExW`** and Python 8 MiB chunked copy; added live **MB/s + ETA**, **Pause / Resume**, optional **Speed Cap (MB/s)**, optional **checksum verification**, and fixed Job Queue 500ms continuous polling & Duplicate Swap `begin_job()` tracking.
- **v2.0.2 (2026-12-09)** — Fixed Radarr Movies-view Custom Filter import (`type: "movieIndex"`) with automatic tag & language ID resolution and full native condition evaluation (`genres`, `studio`, `sizeOnDisk`, `certification`, `originalLanguage`, etc.); added Routing Flows **Delete** / **Delete All Custom Rules** controls; added Job Queue stalled/paused **Continue With Other Jobs**, **Run Now**, and per-job **Cancel** buttons; added a **60-second zero-progress stall watchdog** to `robocopy.exe` folder moves so stuck moves skip cleanly to the next movie while active transfers never time out.
- **v2.0.1 (2026-12-02)** — Added **Locked Movie Approve Chain + SQLite Retry Schedule**, **Library → Import Folder 5-second auto-move & full-frame dialog**, **Empty / No-Video Movie Folder Pruning**, **Job Queue Oldest/Newest sort & Auto-clear completed option**, **Non-blocking `GetDriveTypeW` Folder Browser**, sample-clip exclusion in Stranded Intake, persisted Collections preset parent folder (with defensive config merging), and Skip 0 KB / ignored-folder guards in Collections Bulk Move.
- **v2.0 (2026-11-27)** — Major architecture & workflow milestone:
  - **Local SQLite Database (`radarr_companion.db`):** Transitioned local storage from `config.json` to an embedded WAL-mode SQLite database with automatic one-time migration (preserving `config.json.migrated.bak`) and DPAPI-encrypted secret storage.
  - **Routing Flows & Rules Engine:** Added a priority-ordered movie routing system with built-in **Collection Priority Slots** (*Custom Collections*, *Multi-Movie Native Collections*, and *Single-Release Collections*) that can be ranked above or below normal genre/rating/language/tag/year rules, plus one-click import of Radarr's saved Custom Filters (`/api/v3/customfilter`), dry-run preview, per-movie ignore, and queued Robocopy moves.
  - **Optional Skip 0 KB Movies (`skip_zero_kb_movies`):** Automatically skips moving missing/unreleased 0 KB movies during Collection Bulk Moves and Routing Flows (configurable in Settings).
  - **Opt-In GitHub Update Check:** Added a user-confirmed **Check Updates** dialog comparing the running version against `github.com/jacosmitza/radarr_companion` with zero background phoning home.
- **v1.6 (2026-11-27)** — Added **Configurable Torrent Client Seeding Protection** (qBittorrent WebUI API v2 on any custom port, Transmission RPC, and Deluge JSON-RPC, with DPAPI-encrypted password storage) so actively seeding intake/duplicate files are marked `SEEDING`, skipped by bulk actions, and protected until seeding finishes. Added **Windows Administrator Elevation Detection & One-Click UAC Relaunch** (`POST /api/relaunch_admin`) in Library Maintenance to prevent `Access is denied` errors when running `contig64.exe` / `defrag.exe` as a standard user.
- **v1.5 (2026-11-26)** — Replaced background Windows Explorer browse dialogs with an instant, Radarr-style **In-App Folder & File Browser** (`POST /api/browse_dir` + `POST /api/browse_mkdir`) featuring quick-jump drive buttons, free-space readouts, breadcrumb/path navigation, inline `+ New Folder` creation, and `.exe` file selection for Sysinternals `contig64.exe`.
- **v1.4 (2026-11-26)** — Made `+ Create Folder` immediately create the collection folder on disk, register it via Radarr `/api/v3/rootfolder`, assign it to the collection (`/api/v3/collection/{id}` or `config.json`), and immediately select the newly created path in that collection's root-folder dropdown (with trailing-slash-safe path matching). If no preset parent folder is set yet, it prompts via the Create Collection Folder dialog first.
- **v1.3 (2026-11-26)** — Added Active-Transfer Exclusion Guard (`track_active_transfer` + `.rc_tmp` sibling check) so files currently being moved by Collection Bulk Moves, Intake Imports, or Duplicate Swaps are never falsely detected as duplicate entries during a scan.
- **v1.2 (2026-11-26)** — Added Active-Job Shutdown Guard (`POST /api/shutdown` returns HTTP `409 Conflict` when a job or maintenance defrag is active unless `force: true`; launcher prompts user to **Wait (Recommended)**, **Force Close**, or **Cancel** via console or Windows dialog). Consolidated `Readme.txt` into `README.md` and removed the old `Readme.txt`.
- **v1.1 (2026-11-26)** — Added `+ Create Folder` button to every Native and Custom Collection card next to Bulk Move, persistent preset parent location (`collections_root_parent`), and one-click **Create & Move Movies**.
- **v1.0 (2026-11-26)** — First stable release rolling up `v0.1` through `v0.15`, with GitHub publication and PDF User Manual.
- **v0.15 (2026-11-26)** — Excluded custom-tagged collection movies from general Native Collection scanning; added dedicated Custom Collection root folder creator (`+ New Root` / `+ Create Root...`); preserved `root_folder` on custom collection edits.
- **v0.14 (2026-11-26)** — Added selective per-folder **Active / Ignore** toggle in Library & Drives (`ignored_folders`), expanded Library & Drives modal (`modal-xl`), and added automatic Radarr registration for unmapped movies sitting in the Staging Root.
- **v0.13 (2026-11-26)** — Stabilised Robocopy move progress percentages with a monotonic destination byte-monitor thread.
- **v0.12 (2026-11-26)** — Added startup detection and graceful replacement of existing Radarr Companion sessions plus `server_instance_id` heartbeat auto-refresh.
- **v0.11 (2026-11-26)** — Added FIFO action queuing with `Queued` button states and sequential execution.
- **v0.10 (2026-11-26)** — Added unified Job Queue & Activity History dialog and live top-bar Activity pill.
- **v0.9 (2026-11-26)** — Distinguished offline drives from missing folders on online drives with Recreate / Ignore prompts (`ignored_missing_folders`).
- **v0.8 (2026-11-26)** — Added per-movie **Ignore / Restore** location rules in Collections Manager and immediate root-folder scan on selection change.
- **v0.7 (2026-11-25)** — Added live Current Action progress panel, 100×100 px SVG Drive Storage pie charts, alphabetical drive+path sorting, hidden-by-default Activity Log, and "Donate" label.
- **v0.6 (2026-11-25)** — Radarr v3 dark-theme dashboard redesign, Quarantine viewer/purger, `.gitignore`, and initial documentation.
- **v0.5 (2026-11-25)** — Added *Not in Collection Root Only* filter, two-phase `robocopy.exe` bulk moves, and generic browsable Staging Folder.
- **v0.4 (2026-11-25)** — Hardened Radarr v3 API client (`RADARR_WRITE_LOCK`, retry/backoff), Stranded Intake Triage with subtitle move & clutter cleanup, and missing target root confirmation.
- **v0.3 (2026-11-25)** — Added Collections Manager (Native + Custom Collections, Bulk Move, Bulk Delete with quarantine + Import Exclusion, multi-tag picker, live search) and Radarr DB relocation on duplicate swaps.
- **v0.2 (2026-11-23)** — Semantic HTML5 conversion, Library Maintenance spinning-HDD defrag module with SSD protection, native Windows Browse dialogs, and PyInstaller support.
- **v0.1 (2026-11-23)** — Initial release: multi-drive duplicate scanner, TMDB matching, `pymediainfo` scoring, cross-drive safe swap & quarantine, Radarr naming auto-rename, DPAPI encryption, and retention-trimmed logging.

---

## Credits & Third-Party Attribution

- **Fast Copy Architecture (`rf_copy.exe` & Unbuffered Win32 Copy Engine):** Inspired by the off-thread, high-performance Windows copy engine architecture of [**RustyFiles**](https://github.com/gelenmedya/rustyfiles) by `gelenmedya`, licensed under the **MIT License** (attribution notice included in `rf_copy/LICENSE-RUSTYFILES.txt`).
  - The optional native 64-bit Rust sidecar (`rf_copy.exe`) is built automatically on GitHub Actions (`Build rf_copy Windows Sidecar` workflow) and can be placed alongside `RadarrCompanion.exe` (or `SonarrCompanion.exe`) for concurrent double-buffered reader/writer pipelining and NTFS pre-allocation. When `rf_copy.exe` is not present, Radarr Companion automatically falls back to its built-in native Win32 unbuffered `CopyFileExW` engine.

## Code signing policy

- **Attribution:** Free code signing provided by [SignPath.io](https://signpath.io/), certificate by [SignPath Foundation](https://signpath.org/) *(when automated SignPath release signing is enabled)*.
- **Team Roles:** Committers, Reviewers, and Approvers: `@jacosmitza` (Jaco Smit).
- **Privacy Policy:** This program will not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it.

## Support & Disclaimer

- Support development: [Donate on Ko-fi](https://ko-fi.com/mrdiealotza)
- *This project is built for local-first execution and strict data minimisation. Always keep backups of critical media configurations.*
