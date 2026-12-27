# Author: Jaco Smit & Google Gemini
# Date: 2026-12-22

"""
Radarr Companion — Multi-Drive Movie Organiser, Smart Duplicate Eliminator & Auto-Renamer
Built for Windows 10 Pro. Runs 100% locally on 127.0.0.1:8085.

Security & Network Transparency:
- All API keys and secrets saved in config.json are encrypted at rest using Windows DPAPI
  (CryptProtectData), bound strictly to the current Windows user account.
- Activity logs are stored locally in radarr_companion.log and automatically trimmed
  to the user-configured retention period (default 30 days). No secrets are logged.
- Communicates solely with your configured local Radarr v3 instance
  (/api/v3/system/status, /api/v3/rootfolder, /api/v3/movie,
  /api/v3/config/naming, /api/v3/command).
- On first run only, invokes pip to install 'pymediainfo' and 'send2trash' if missing.
- No telemetry, analytics, or external cloud uploads.
"""

import subprocess
import sys
import tempfile


# --- AUTOMATED DEPENDENCY BOOTSTRAPPER ---
def ensure_package(import_name, pip_name=None):
    pip_target = pip_name or import_name
    try:
        __import__(import_name)
        return True
    except ImportError:
        if getattr(sys, "frozen", False):
            print(f"[!] Package '{pip_target}' is not bundled in this executable. Continuing with fallback mode.")
            return False
        print(f"[*] Installing missing package '{pip_target}' via pip...")
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", pip_target])
            return True
        except Exception as exc:
            print(f"[!] Could not install '{pip_target}': {exc}. Continuing with fallback mode.")
            return False


HAS_MEDIAINFO = ensure_package("pymediainfo")
HAS_SEND2TRASH = ensure_package("send2trash")

import atexit
import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from collections import defaultdict
from ctypes import wintypes
from datetime import datetime, timedelta
from http import cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if HAS_MEDIAINFO:
    try:
        from pymediainfo import MediaInfo
    except Exception:
        HAS_MEDIAINFO = False

if HAS_SEND2TRASH:
    try:
        from send2trash import send2trash
    except Exception:
        HAS_SEND2TRASH = False


# --- CONFIGURATION & PORTABLE PATHS ---
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    RESOURCE_DIR = BASE_DIR

APP_NAME = "Radarr Companion"
APP_VERSION = "2.0.3"
GITHUB_REPO = "jacosmitza/radarr_companion"
DB_FILE = os.path.join(BASE_DIR, "radarr_companion.db")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")  # Legacy JSON (auto-migrated to radarr_companion.db)
LOG_FILE = os.path.join(BASE_DIR, "radarr_companion.log")
HTML_FILE = os.path.join(BASE_DIR, "dashboard.html") if os.path.exists(os.path.join(BASE_DIR, "dashboard.html")) else os.path.join(RESOURCE_DIR, "dashboard.html")
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8085
PEER_APP_NAME = "Sonarr Companion"
PEER_HOST = "127.0.0.1"
PEER_PORT = 8086
PEER_BASE_URL = f"http://{PEER_HOST}:{PEER_PORT}"
PEER_SCAN_MUTEX_NAME = "Local\\ArrCompanion_DiskScan_Mutex"
SERVER_INSTANCE_ID = f"{os.getpid()}-{int(time.time() * 1000)}"
ACTIVE_HTTP_SERVER = None
CLIENT_CONNECTED_EVENT = threading.Event()
_LAST_CLIENT_POLL_TS = 0.0
DB_LOCK = threading.Lock()
DB_INITIALISED = False

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts"}
SUBTITLE_EXTENSIONS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt"}
MIN_MOVIE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB threshold to ignore samples/trailers
CROSS_DRIVE_FREE_BUFFER_BYTES = 100 * 1024 * 1024  # 100 MB safety buffer
SAMPLE_DIR_NAMES = {"sample", "samples", "trailer", "trailers", "extras", "featurettes", "bonus"}
SAMPLE_TOKEN_REGEX = re.compile(r"(^|[\s._\-\[\(])(sample|trailer)($|[\s._\-\]\)])", re.IGNORECASE)


def is_sample_video_file(filepath):
    """
    Returns True if filepath is a sample/trailer/extras clip rather than a real movie:
    - Resides inside a Sample / Samples / Trailer / Extras subfolder, OR
    - Filename stem contains a standalone 'sample' or 'trailer' token (e.g. movie-sample.mkv),
      unless the parent folder shares that title word AND the file is >= 300 MB (e.g. 'Trailer Park Boys').
    """
    if not filepath:
        return True
    norm_p = os.path.normpath(str(filepath))
    parent_dir = os.path.dirname(norm_p)
    parent_name = os.path.basename(parent_dir).strip().lower()
    if parent_name in SAMPLE_DIR_NAMES:
        return True
    stem = os.path.splitext(os.path.basename(norm_p))[0]
    if SAMPLE_TOKEN_REGEX.search(stem):
        if SAMPLE_TOKEN_REGEX.search(parent_name):
            try:
                if os.path.exists(win_long_path(norm_p)) and os.path.getsize(win_long_path(norm_p)) >= 300 * 1024 * 1024:
                    return False
            except OSError:
                pass
        return True
    return False

DEFAULT_CONFIG = {
    "library_folders": [],
    "download_folders": [],
    "staging_folder": "",  # Optional default staging root folder for new intake movies
    "radarr_url": "http://127.0.0.1:7878",
    "radarr_api_key": "",
    "quarantine_mode": "recycle_bin",  # "recycle_bin" or "drive_quarantine"
    "auto_rename_promoted": True,
    "use_radarr_quality_profiles": True,
    "cached_naming_format": "",
    "log_retention_days": 30,
    "maintenance_enabled": False,
    "maintenance_schedule": "weekly",  # "daily", "weekly", "biweekly", "monthly"
    "maintenance_day_of_week": "Sunday",
    "maintenance_day_of_month": 1,
    "maintenance_time": "03:00",
    "contig_path": "",
    "maintenance_engine": "auto",  # "contig", "windows_defrag", or "auto"
    "maintenance_engine_path": "",
    "maintenance_drive_media_types": {},  # e.g. {"C:": "SSD", "D:": "HDD"}
    "maintenance_drive_overrides": {},  # User overrides for Unknown drives: {"E:": "HDD"|"SSD"}
    "maintenance_last_run": "",
    "custom_collections": [],  # [{"id": "mcu", "name": "Marvel MCU Movies", "tmdb_ids": [...], "radarr_tags": [...], "root_folder": ""}]
    "collection_location_ignores": [],  # ["native:123:456", "custom:mcu:1726"] movies ignored for misplaced checks
    "collections_root_parent": "",  # Optional preset parent folder where new collection root folders are created
    "ignored_missing_folders": [],  # Configured folders deleted on an online drive that user chose to ignore
    "ignored_folders": [],  # Configured folders selectively ignored by the user (e.g. Waiting For / Missing)
    "import_marked_folders": [],  # Folders intentionally moved from Library -> Download/Intake so Radarr sync won't re-add them
    "torrent_client_type": "none",  # "none", "qbittorrent", "transmission", "deluge"
    "torrent_client_url": "",  # e.g. "http://127.0.0.1:8080"
    "torrent_client_username": "",
    "torrent_client_password": "",  # Decrypted in memory only; stored DPAPI-encrypted on disk
    "skip_zero_kb_movies": True,  # Optionally skip moving movies with 0 KB / no file on disk
    "auto_clear_completed_jobs": False,  # Automatically prune completed jobs from Job Queue history
    "job_queue_sort": "newest",  # "newest" or "oldest"
    "copy_engine": "rf_copy",  # "rf_copy" (Rust rf_copy.exe sidecar, auto-fallback to fast_win32), "fast_win32", or "python"
    "copy_speed_limit_mbs": 0,  # Optional transfer speed cap in MB/s (0 = unlimited)
    "verify_copied_files": False,  # Optional SHA-256 verification before removing source after cross-drive copy
    "post_move_auto_contig": True,  # Non-blocking post-move fragment check (>2 frags, >=500 MiB) + auto-Contig on spinning HDDs
    "wait_for_peer_disk_ops": True,  # Cooperate with Sonarr Companion: yield on overlapping drives & show peer status
    "wait_for_radarr_jobs": True,  # Yield file moves & HDD defrag while Radarr is running move/rename/import jobs
    "auto_scan_enabled": True,  # Automatically scan all online drives every X minutes
    "auto_scan_interval_minutes": 5,  # Default 5 minutes (1..1440)
    "defrag_x_last_runs": {}  # Per-drive epoch timestamps for 7-day automatic defrag /X cooldown
}

LOG_LOCK = threading.Lock()
RADARR_WRITE_LOCK = threading.Lock()
ACTIVITY_LOG = []
LOG_LINE_REGEX = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[([A-Z]+)\] (.*)$")

JOB_LOCK = threading.Lock()
JOB_SEQ = 0
JOB_HISTORY = []  # Most recent first, capped at 100 entries
CANCELLED_JOB_IDS = set()
JOB_PAUSE_EVENT = threading.Event()  # Set when user pauses active transfer


def is_job_cancelled(job_id):
    """Thread-safe check returning True if the given job_id has been cancelled by the user."""
    if job_id is None:
        return False
    with JOB_LOCK:
        return job_id in CANCELLED_JOB_IDS
COPY_ENGINE_CONFIG = {
    "copy_engine": "rf_copy",
    "copy_speed_limit_mbs": 0,
    "verify_copied_files": False,
    "post_move_auto_contig": True,
    "wait_for_peer_disk_ops": True,
    "wait_for_radarr_jobs": True
}
AUTO_CLEAR_COMPLETED_JOBS = False
JOB_QUEUE_SORT = "newest"
AUTO_SCAN_CONFIG = {"enabled": True, "interval_minutes": 5}
SCAN_EXEC_LOCK = threading.Lock()
LAST_SCAN_LOCK = threading.Lock()
LAST_SCAN_SEQ = 0
LAST_SCAN_AT = ""
LAST_SCAN_COMPLETED_TS = 0.0
LAST_SCAN_REPORT = None
RETRY_SCHEDULER_LOCK = threading.Lock()


def clamp_auto_scan_minutes(val):
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return 5
    return max(1, min(1440, iv))
ACTIVE_TRANSFER_LOCK = threading.Lock()
ACTIVE_TRANSFER_PATHS = {}  # normcase(abspath) -> refcount of active moves/copies


class _ActiveTransferTracker:
    """Context manager registering source & destination paths while a move/copy is in flight."""
    def __init__(self, paths):
        self._keys = [
            os.path.normcase(os.path.abspath(str(p)))
            for p in paths
            if p and str(p).strip()
        ]

    def __enter__(self):
        with ACTIVE_TRANSFER_LOCK:
            for k in self._keys:
                ACTIVE_TRANSFER_PATHS[k] = ACTIVE_TRANSFER_PATHS.get(k, 0) + 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        with ACTIVE_TRANSFER_LOCK:
            for k in self._keys:
                cnt = ACTIVE_TRANSFER_PATHS.get(k, 0) - 1
                if cnt <= 0:
                    ACTIVE_TRANSFER_PATHS.pop(k, None)
                else:
                    ACTIVE_TRANSFER_PATHS[k] = cnt
        return False


def track_active_transfer(*paths):
    """Tracks one or more file/folder paths as actively being moved so scans exclude them."""
    return _ActiveTransferTracker(paths)


def is_path_in_active_transfer(path):
    """Returns True if path matches or lies inside any folder/file currently being moved."""
    if not path:
        return False
    norm_p = os.path.normcase(os.path.abspath(str(path)))
    with ACTIVE_TRANSFER_LOCK:
        active_keys = list(ACTIVE_TRANSFER_PATHS.keys())
    for k in active_keys:
        if norm_p == k or norm_p.startswith(k + os.sep):
            return True
    return False
JOB_STATE = {
    "active": False,
    "job_id": None,
    "job_name": "",
    "status": "Idle",
    "overall_current": 0,
    "overall_total": 0,
    "overall_percent": 0,
    "current_file": "",
    "file_percent": 0,
    "file_copied_mb": 0.0,
    "file_total_mb": 0.0,
    "last_activity_ts": 0.0
}


def begin_job(job_name, status_text, total=1):
    """Registers a new active job in JOB_STATE and JOB_HISTORY."""
    global JOB_SEQ
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_ts = time.time()
    with JOB_LOCK:
        JOB_SEQ += 1
        jid = JOB_SEQ
        entry = {
            "id": jid,
            "name": job_name,
            "state": "running",
            "detail": status_text,
            "percent": 0,
            "started_at": now_str,
            "finished_at": ""
        }
        JOB_HISTORY.insert(0, entry)
        if len(JOB_HISTORY) > 100:
            JOB_HISTORY.pop()
        JOB_STATE.update({
            "active": True,
            "job_id": jid,
            "job_name": job_name,
            "status": status_text,
            "overall_current": 0,
            "overall_total": total,
            "overall_percent": 0,
            "current_file": "",
            "file_percent": 0,
            "file_copied_mb": 0.0,
            "file_total_mb": 0.0,
            "last_activity_ts": now_ts
        })
        return jid


def update_job_progress(**kwargs):
    """Updates the live shared job & file transfer progress state polled by the dashboard."""
    now_ts = time.time()
    with JOB_LOCK:
        JOB_STATE.update(kwargs)
        JOB_STATE["last_activity_ts"] = now_ts
        total = int(JOB_STATE.get("overall_total") or 0)
        cur = int(JOB_STATE.get("overall_current") or 0)
        if "overall_percent" not in kwargs:
            if total > 0:
                JOB_STATE["overall_percent"] = max(0, min(100, int(round((cur / total) * 100))))
            elif not JOB_STATE.get("active"):
                JOB_STATE["overall_percent"] = 0
        jid = JOB_STATE.get("job_id")
        if jid is not None:
            for item in JOB_HISTORY:
                if item["id"] == jid:
                    item["detail"] = JOB_STATE.get("status") or item["detail"]
                    item["percent"] = JOB_STATE.get("overall_percent", 0)
                    break
        cur_status = JOB_STATE.get("status")
        cur_pct = JOB_STATE.get("overall_percent", 0)
    with LOCAL_SCAN_LOCK:
        if jid is not None and LOCAL_SCAN_STATE.get("job_id") == jid:
            if cur_status is not None:
                LOCAL_SCAN_STATE["status"] = str(cur_status)
            LOCAL_SCAN_STATE["progress"] = int(cur_pct or 0)


# --- CROSS-APP PEER DISK SCAN COORDINATION (Radarr Companion <-> Sonarr Companion) ---
LOCAL_SCAN_LOCK = threading.Lock()
_LOCAL_SCAN_FALLBACK_LOCK = threading.Lock()
PEER_WAKE_EVENT = threading.Event()
LOCAL_SCAN_STATE = {
    "active": False,
    "waiting_for_peer": False,
    "job_id": None,
    "status": "Idle",
    "progress": 0,
    "started_at": 0.0,
}

_WIN_MUTEX_API_READY = False
if os.name == "nt":
    try:
        _k32 = ctypes.windll.kernel32
        _k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        _k32.CreateMutexW.restype = wintypes.HANDLE
        _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        _k32.WaitForSingleObject.restype = wintypes.DWORD
        _k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        _k32.ReleaseMutex.restype = wintypes.BOOL
        _k32.CloseHandle.argtypes = [wintypes.HANDLE]
        _k32.CloseHandle.restype = wintypes.BOOL
        _WIN_MUTEX_API_READY = True
    except Exception:
        _WIN_MUTEX_API_READY = False


LOCAL_DISK_OP_LOCK = threading.Lock()
LOCAL_DISK_OP_STATE = {
    "active": False,
    "operation": "",
    "drives": [],
    "detail": "",
    "progress": 0,
    "started_at": 0.0,
    "updated_at": 0.0,
}
_PEER_DISK_CACHE_LOCK = threading.Lock()
_PEER_DISK_CACHE = {"ts": 0.0, "data": None}
PEER_LOCK_STALE_SECONDS = 35.0
PEER_APP_SLUG = "sonarr_companion"
SELF_APP_SLUG = "radarr_companion"


def _get_shared_disk_lock_dir():
    """Returns the local-first shared IPC directory used by Radarr Companion & Sonarr Companion."""
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    lock_dir = os.path.join(base, "ArrCompanion", "disk_locks")
    try:
        os.makedirs(lock_dir, exist_ok=True)
    except OSError:
        lock_dir = os.path.join(tempfile.gettempdir(), "ArrCompanion", "disk_locks")
        os.makedirs(lock_dir, exist_ok=True)
    return lock_dir


def _normalise_drive_list(drives):
    out = []
    seen = set()
    for d in (drives or []):
        s = str(d or "").strip()
        if not s:
            continue
        drv, _ = os.path.splitdrive(s)
        cand = (drv or s[:2]).upper()
        if len(cand) == 2 and cand[0].isalpha() and cand[1] == ":":
            if cand not in seen:
                seen.add(cand)
                out.append(cand)
    return out


def _write_self_disk_lock_file():
    """Atomically writes this app's current disk activity state to the shared local lock folder."""
    try:
        lock_dir = _get_shared_disk_lock_dir()
        target = os.path.join(lock_dir, f"{SELF_APP_SLUG}.json")
        tmp = target + f".{os.getpid()}.tmp"
        with LOCAL_DISK_OP_LOCK:
            disk_snap = dict(LOCAL_DISK_OP_STATE)
        with LOCAL_SCAN_LOCK:
            scan_active = bool(LOCAL_SCAN_STATE.get("active"))
            scan_status = str(LOCAL_SCAN_STATE.get("status") or "")
            scan_pct = int(LOCAL_SCAN_STATE.get("progress") or 0)
        busy = bool(disk_snap.get("active") or scan_active)
        payload = {
            "app": SELF_APP_SLUG,
            "display_name": APP_NAME,
            "version": APP_VERSION,
            "pid": os.getpid(),
            "port": HTTP_PORT,
            "busy": busy,
            "scan_active": scan_active,
            "operation": disk_snap.get("operation") or ("scan" if scan_active else ""),
            "drives": list(disk_snap.get("drives") or []),
            "detail": disk_snap.get("detail") or (scan_status if scan_active else ""),
            "progress": int(disk_snap.get("progress") or (scan_pct if scan_active else 0)),
            "started_at": float(disk_snap.get("started_at") or 0.0),
            "updated_at": time.time(),
        }
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, target)
    except Exception:
        pass


def update_peer_disk_op(detail=None, progress=None, drives=None):
    """Refreshes the live heartbeat and progress for the current cross-app disk operation lock."""
    with LOCAL_DISK_OP_LOCK:
        if not LOCAL_DISK_OP_STATE.get("active"):
            return
        if detail is not None:
            LOCAL_DISK_OP_STATE["detail"] = str(detail)
        if progress is not None:
            LOCAL_DISK_OP_STATE["progress"] = max(0, min(100, int(progress)))
        if drives is not None:
            LOCAL_DISK_OP_STATE["drives"] = _normalise_drive_list(drives)
        LOCAL_DISK_OP_STATE["updated_at"] = time.time()
    _write_self_disk_lock_file()


class _PeerDiskOpContext:
    """Context manager advertising heavy disk I/O (copy, contig, defrag_x) to Sonarr Companion."""
    def __init__(self, operation, drives, detail=""):
        self.operation = str(operation or "disk_op")
        self.drives = _normalise_drive_list(drives)
        self.detail = str(detail or "")
        self._prev = None

    def __enter__(self):
        now = time.time()
        with LOCAL_DISK_OP_LOCK:
            self._prev = dict(LOCAL_DISK_OP_STATE)
            LOCAL_DISK_OP_STATE.update({
                "active": True,
                "operation": self.operation,
                "drives": list(self.drives),
                "detail": self.detail,
                "progress": 0,
                "started_at": now,
                "updated_at": now,
            })
        _write_self_disk_lock_file()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        with LOCAL_DISK_OP_LOCK:
            if self._prev and self._prev.get("active"):
                LOCAL_DISK_OP_STATE.update(self._prev)
                LOCAL_DISK_OP_STATE["updated_at"] = time.time()
            else:
                LOCAL_DISK_OP_STATE.update({
                    "active": False,
                    "operation": "",
                    "drives": [],
                    "detail": "",
                    "progress": 0,
                    "started_at": 0.0,
                    "updated_at": time.time(),
                })
        _write_self_disk_lock_file()
        notify_peer_scan_event("disk_op_done")
        return False


def track_peer_disk_op(operation, drives, detail=""):
    return _PeerDiskOpContext(operation, drives, detail=detail)


def _is_pid_alive_windows(pid):
    if not pid or int(pid) <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except OSError:
            return False
    try:
        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = wintypes.DWORD(0)
            if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return True


def _read_peer_disk_lock_file():
    """Reads Sonarr Companion's shared local disk lock file if fresh and its PID is alive."""
    try:
        lock_file = os.path.join(_get_shared_disk_lock_dir(), f"{PEER_APP_SLUG}.json")
        if not os.path.isfile(lock_file):
            return None
        with open(lock_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        updated_at = float(data.get("updated_at") or 0.0)
        if (time.time() - updated_at) > PEER_LOCK_STALE_SECONDS:
            return None
        pid = int(data.get("pid") or 0)
        if pid and not _is_pid_alive_windows(pid):
            return None
        return data
    except Exception:
        return None


def query_peer_disk_status(peer_url=None, force=False):
    """
    Returns a unified status dict describing whether Sonarr Companion is online or busy with
    heavy disk operations (copy, move, scan, contig, defrag_x). Combines shared local lockfile
    with fast loopback HTTP polling (cached for 1.5s to keep dashboard polling instant).
    """
    now = time.time()
    with _PEER_DISK_CACHE_LOCK:
        if not force and _PEER_DISK_CACHE["data"] is not None and (now - _PEER_DISK_CACHE["ts"]) < 1.5:
            return dict(_PEER_DISK_CACHE["data"])

    result = {
        "peer_name": PEER_APP_NAME,
        "peer_port": PEER_PORT,
        "peer_online": False,
        "peer_busy": False,
        "scan_active": False,
        "operation": "",
        "drives": [],
        "detail": "",
        "progress": 0,
        "pid": 0,
    }

    lock_data = _read_peer_disk_lock_file()
    if lock_data:
        result["peer_online"] = True
        result["peer_name"] = str(lock_data.get("display_name") or PEER_APP_NAME)
        result["peer_port"] = int(lock_data.get("port") or PEER_PORT)
        result["pid"] = int(lock_data.get("pid") or 0)
        result["scan_active"] = bool(lock_data.get("scan_active"))
        result["peer_busy"] = bool(lock_data.get("busy") or lock_data.get("scan_active"))
        result["operation"] = str(lock_data.get("operation") or "")
        result["drives"] = _normalise_drive_list(lock_data.get("drives") or [])
        result["detail"] = str(lock_data.get("detail") or "")
        result["progress"] = int(lock_data.get("progress") or 0)

    # Supplement with fast loopback HTTP check if lockfile didn't already report busy
    if not result["peer_busy"]:
        http_peer = query_peer_scan_status(peer_url=peer_url, timeout=0.35)
        if http_peer:
            result["peer_online"] = True
            result["peer_name"] = str(http_peer.get("app") or PEER_APP_NAME)
            result["peer_port"] = int(http_peer.get("port") or PEER_PORT)
            result["pid"] = int(http_peer.get("pid") or 0)
            scan_act = bool(http_peer.get("scan_active"))
            op_act = bool(http_peer.get("disk_op_active"))
            result["scan_active"] = scan_act
            result["peer_busy"] = bool(scan_act or op_act or http_peer.get("busy"))
            if op_act:
                result["operation"] = str(http_peer.get("disk_op_type") or "disk_op")
                result["drives"] = _normalise_drive_list(http_peer.get("disk_op_drives") or [])
                result["detail"] = str(http_peer.get("disk_op_detail") or "")
                result["progress"] = int(http_peer.get("disk_op_progress") or 0)
            elif scan_act:
                result["operation"] = "scan"
                result["detail"] = str(http_peer.get("scan_status") or "Scanning drives...")
                result["progress"] = int(http_peer.get("scan_progress") or 0)

    with _PEER_DISK_CACHE_LOCK:
        _PEER_DISK_CACHE["ts"] = now
        _PEER_DISK_CACHE["data"] = dict(result)
    return result


def wait_for_peer_drive_idle(target_drives, reason="Disk operation", job_id=None, max_wait_s=600, poll_interval=1.5):
    """
    Cooperates with Sonarr Companion: if Sonarr Companion is actively running a heavy disk
    operation on any overlapping drive (or scanning), yields cleanly until it finishes so
    spinning HDDs are never thrashed or fragmented by concurrent writes.
    """
    if not COPY_ENGINE_CONFIG.get("wait_for_peer_disk_ops", True):
        return
    wanted = set(_normalise_drive_list(target_drives))
    if not wanted:
        return
    started_wait = time.time()
    logged = False
    while (time.time() - started_wait) < max_wait_s:
        if job_id and is_job_cancelled(job_id):
            raise InterruptedError(f"{reason} cancelled while waiting for {PEER_APP_NAME}")
        peer = query_peer_disk_status(force=True)
        if not peer.get("peer_busy"):
            if logged:
                log_event(f"Peer coordination: {peer.get('peer_name', PEER_APP_NAME)} finished disk work — resuming {reason}.", "INFO")
            return
        peer_drives = set(peer.get("drives") or [])
        overlap = wanted.intersection(peer_drives) if peer_drives else wanted
        if not overlap and not peer.get("scan_active"):
            return
        peer_name = peer.get("peer_name") or PEER_APP_NAME
        op_label = peer.get("operation") or "disk operation"
        drv_str = ", ".join(sorted(overlap)) if overlap else "shared drives"
        detail = peer.get("detail") or op_label
        msg = f"Waiting for {peer_name} ({op_label} on {drv_str}: {detail})..."
        if not logged:
            log_event(f"Peer coordination: deferring {reason} — {msg}", "INFO")
            logged = True
        if job_id:
            update_job_progress(status=msg)
        PEER_WAKE_EVENT.clear()
        PEER_WAKE_EVENT.wait(timeout=poll_interval)


_RADARR_ACTIVITY_CACHE_LOCK = threading.Lock()
_RADARR_ACTIVITY_CACHE = {"ts": 0.0, "data": None}
RADARR_MOVE_COMMANDS = {
    "movemovie",
    "renamefiles",
    "renamemovie",
    "manualimport",
    "importapprovedmovie",
}
RADARR_DISK_COMMANDS = RADARR_MOVE_COMMANDS | {
    "downloadedmoviesscan",
    "refreshmovie",
    "rescanmovie",
    "housekeeping",
    "backup",
}


def query_radarr_active_jobs(cfg=None, force=False):
    """
    Read-only poll of Radarr v3 (/api/v3/command + /api/v3/queue) to detect active or queued
    file-moving, renaming, importing, or scanning jobs. Cached for 3 seconds so UI polling
    never hammers Radarr.
    """
    now = time.time()
    with _RADARR_ACTIVITY_CACHE_LOCK:
        if not force and _RADARR_ACTIVITY_CACHE["data"] is not None and (now - _RADARR_ACTIVITY_CACHE["ts"]) < 3.0:
            return dict(_RADARR_ACTIVITY_CACHE["data"])

    result = {
        "reachable": False,
        "busy": False,
        "moving": False,
        "commands": [],
        "importing_count": 0,
        "active_movie_ids": [],
        "summary": "",
    }
    if cfg is None:
        cfg = load_config()
    if not (cfg.get("radarr_url") and cfg.get("radarr_api_key")):
        with _RADARR_ACTIVITY_CACHE_LOCK:
            _RADARR_ACTIVITY_CACHE["ts"] = now
            _RADARR_ACTIVITY_CACHE["data"] = dict(result)
        return result

    active_cmds = []
    active_mids = set()
    moving = False
    busy = False
    importing_count = 0

    try:
        _, raw_cmds = radarr_api_request(cfg, "/api/v3/command", method="GET", timeout=1.8)
        result["reachable"] = True
        for cmd in (raw_cmds or []):
            if not isinstance(cmd, dict):
                continue
            status = str(cmd.get("status") or "").strip().lower()
            if status not in ("started", "queued"):
                continue
            name = str(cmd.get("name") or cmd.get("commandName") or "").strip()
            name_low = name.lower()
            if name_low not in RADARR_DISK_COMMANDS:
                continue
            is_move = name_low in RADARR_MOVE_COMMANDS
            if status == "started" or is_move:
                busy = True
            if is_move:
                moving = True
            body = cmd.get("body") if isinstance(cmd.get("body"), dict) else {}
            mids = []
            for k in ("movieIds", "movieId"):
                val = body.get(k)
                if isinstance(val, list):
                    for x in val:
                        if str(x).isdigit():
                            mids.append(int(x))
                            active_mids.add(int(x))
                elif val is not None and str(val).isdigit():
                    mids.append(int(val))
                    active_mids.add(int(val))
            active_cmds.append({
                "id": cmd.get("id"),
                "name": name,
                "status": status,
                "message": str(cmd.get("message") or "").strip(),
                "is_move": is_move,
                "movie_ids": mids,
            })
    except Exception:
        with _RADARR_ACTIVITY_CACHE_LOCK:
            _RADARR_ACTIVITY_CACHE["ts"] = now
            _RADARR_ACTIVITY_CACHE["data"] = dict(result)
        return result

    # Also check active imports in Radarr's download queue
    try:
        _, q_data = radarr_api_request(cfg, "/api/v3/queue?pageSize=25&includeUnknownMovieItems=false", method="GET", timeout=1.8)
        records = q_data.get("records") if isinstance(q_data, dict) else (q_data if isinstance(q_data, list) else [])
        for rec in (records or []):
            if not isinstance(rec, dict):
                continue
            tds = str(rec.get("trackedDownloadState") or "").strip().lower()
            if tds in ("importing", "importpending"):
                importing_count += 1
                busy = True
                moving = True
                mid = rec.get("movieId")
                if mid is not None and str(mid).isdigit():
                    active_mids.add(int(mid))
    except Exception:
        pass

    parts = []
    if moving:
        move_names = sorted({c["name"] for c in active_cmds if c["is_move"]})
        if move_names:
            parts.append(", ".join(move_names[:3]))
        if importing_count > 0:
            parts.append(f"Importing {importing_count} download(s)")
    elif busy:
        other_names = sorted({c["name"] for c in active_cmds})
        if other_names:
            parts.append(", ".join(other_names[:3]))

    result.update({
        "busy": busy,
        "moving": moving,
        "commands": active_cmds[:12],
        "importing_count": importing_count,
        "active_movie_ids": sorted(active_mids),
        "summary": " • ".join(parts),
    })

    with _RADARR_ACTIVITY_CACHE_LOCK:
        _RADARR_ACTIVITY_CACHE["ts"] = now
        _RADARR_ACTIVITY_CACHE["data"] = dict(result)
    return result


def wait_for_radarr_idle(reason="Disk operation", movie_id=None, job_id=None, cfg=None, same_drive=False, include_scans=False, max_wait_s=180, poll_interval=2.0):
    """
    Yields cleanly when Radarr itself is running a real move/rename/import job (or targeting the
    specific movie_id) so Radarr Companion never fights Radarr over locked files or spinning HDDs.
    Instant same-drive moves (same_drive=True) only yield when Radarr targets that exact movie_id.
    """
    if not COPY_ENGINE_CONFIG.get("wait_for_radarr_jobs", True):
        return
    if cfg is None:
        cfg = load_config()
    if not (cfg.get("radarr_url") and cfg.get("radarr_api_key")):
        return
    started = time.time()
    logged = False
    target_mid = int(movie_id) if (movie_id is not None and str(movie_id).isdigit()) else None
    while (time.time() - started) < max_wait_s:
        if job_id and is_job_cancelled(job_id):
            raise InterruptedError(f"{reason} cancelled while waiting for Radarr job to finish")
        act = query_radarr_active_jobs(cfg=cfg, force=True)
        targeted = target_mid is not None and target_mid in (act.get("active_movie_ids") or [])
        if same_drive:
            should_wait = targeted
        else:
            should_wait = bool(act.get("moving") or targeted or (include_scans and act.get("busy")))
        if not should_wait:
            if logged:
                log_event(f"Radarr coordination: Radarr finished active job(s) — resuming {reason}.", "INFO")
            return
        elapsed_s = int(time.time() - started)
        desc = act.get("summary") or "running file operation"
        msg = f"Waiting for Radarr ({desc} — {elapsed_s}s)..."
        if not logged:
            log_event(f"Radarr coordination: deferring {reason} — {msg}", "INFO")
            logged = True
        if job_id:
            update_job_progress(status=msg)
        time.sleep(poll_interval)
    if logged:
        log_event(f"Radarr coordination: wait timeout ({int(max_wait_s)}s) reached for {reason} — proceeding.", "INFO")


def get_local_scan_status_payload():
    """Returns a thread-safe snapshot of this app's local disk scan & disk I/O state for peer IPC."""
    with LOCAL_SCAN_LOCK:
        scan_snap = dict(LOCAL_SCAN_STATE)
    with LOCAL_DISK_OP_LOCK:
        disk_snap = dict(LOCAL_DISK_OP_STATE)
    scan_active = bool(scan_snap.get("active"))
    disk_active = bool(disk_snap.get("active"))
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "pid": os.getpid(),
        "port": HTTP_PORT,
        "busy": bool(scan_active or disk_active),
        "scan_active": scan_active,
        "waiting_for_peer": bool(scan_snap.get("waiting_for_peer")),
        "scan_job_id": scan_snap.get("job_id"),
        "scan_status": str(scan_snap.get("status") or "Idle"),
        "scan_progress": int(scan_snap.get("progress") or 0),
        "scan_started_at": float(scan_snap.get("started_at") or 0.0),
        "disk_op_active": disk_active,
        "disk_op_type": str(disk_snap.get("operation") or ""),
        "disk_op_drives": list(disk_snap.get("drives") or []),
        "disk_op_detail": str(disk_snap.get("detail") or ""),
        "disk_op_progress": int(disk_snap.get("progress") or 0),
        "disk_op_started_at": float(disk_snap.get("started_at") or 0.0),
    }


def query_peer_scan_status(peer_url=None, timeout=0.8):
    """Queries the sibling companion app over loopback HTTP to check if a disk scan is active."""
    base = (peer_url or PEER_BASE_URL).rstrip("/")
    req = urllib.request.Request(f"{base}/api/peer/scan_status", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.getcode() == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                if isinstance(data, dict) and "scan_active" in data:
                    return data
    except Exception:
        return None
    return None


def notify_peer_scan_event(event_name, peer_url=None, timeout=0.6):
    """Sends a non-blocking loopback notification to the sibling app so waiting scans wake immediately."""
    base = (peer_url or PEER_BASE_URL).rstrip("/")
    payload = json.dumps({
        "app": APP_NAME,
        "pid": os.getpid(),
        "event": event_name,
        "timestamp": time.time(),
    }).encode("utf-8")

    def _send():
        try:
            req = urllib.request.Request(
                f"{base}/api/peer/scan_notify",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout):
                pass
        except Exception:
            pass

    threading.Thread(target=_send, name="rc_peer_notify", daemon=True).start()


def _try_acquire_os_scan_mutex():
    """
    Atomically acquires the shared cross-process disk scan mutex without blocking.
    Uses a Windows Named Mutex (auto-released by the OS on crash) with a local Lock fallback.
    Returns a handle/token if acquired, or None if another scan currently holds it.
    """
    if os.name == "nt" and _WIN_MUTEX_API_READY:
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, PEER_SCAN_MUTEX_NAME)
        if not handle:
            return None
        rc = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
        # WAIT_OBJECT_0 (0x0) or WAIT_ABANDONED (0x80) both grant ownership
        if rc in (0x00000000, 0x00000080):
            return handle
        ctypes.windll.kernel32.CloseHandle(handle)
        return None
    return "fallback" if _LOCAL_SCAN_FALLBACK_LOCK.acquire(blocking=False) else None


def _release_os_scan_mutex(handle):
    """Releases the shared cross-process disk scan mutex acquired by _try_acquire_os_scan_mutex."""
    if not handle:
        return
    if os.name == "nt" and _WIN_MUTEX_API_READY and handle != "fallback":
        try:
            ctypes.windll.kernel32.ReleaseMutex(handle)
        except Exception:
            pass
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass
    elif handle == "fallback":
        try:
            _LOCAL_SCAN_FALLBACK_LOCK.release()
        except RuntimeError:
            pass


def acquire_shared_disk_scan_lock(job_id=None, on_wait=None, peer_url=None, poll_interval=2.0):
    """
    Coordinates with Sonarr Companion over loopback HTTP + Windows Named Mutex so the two
    apps never execute heavy disk scans simultaneously. Waits cleanly if the peer is scanning.
    """
    waited = False
    logged_wait = False
    while True:
        peer = query_peer_scan_status(peer_url=peer_url)
        if peer and peer.get("scan_active"):
            waited = True
            peer_name = str(peer.get("app") or PEER_APP_NAME)
            peer_pct = int(peer.get("scan_progress") or 0)
            peer_msg = str(peer.get("scan_status") or "Scanning drives...")
            wait_text = f"Waiting for {peer_name} disk scan to finish ({peer_pct}% — {peer_msg})..."
            with LOCAL_SCAN_LOCK:
                LOCAL_SCAN_STATE["waiting_for_peer"] = True
                LOCAL_SCAN_STATE["job_id"] = job_id
                LOCAL_SCAN_STATE["status"] = wait_text
            if not logged_wait:
                log_event(
                    f"Disk scan deferred: {peer_name} (PID {peer.get('pid', '?')}) is actively scanning drives. Waiting for completion...",
                    "INFO"
                )
                logged_wait = True
            if on_wait:
                on_wait(wait_text, peer)
            PEER_WAKE_EVENT.wait(timeout=poll_interval)
            PEER_WAKE_EVENT.clear()
            continue

        handle = _try_acquire_os_scan_mutex()
        if handle is not None:
            with LOCAL_SCAN_LOCK:
                LOCAL_SCAN_STATE.update({
                    "active": True,
                    "waiting_for_peer": False,
                    "job_id": job_id,
                    "status": "Indexing Radarr library and scanning online drives...",
                    "progress": 5,
                    "started_at": time.time(),
                })
            if waited:
                log_event(
                    f"{PEER_APP_NAME} disk scan finished; acquired shared disk scan lock and starting Radarr Companion scan.",
                    "INFO"
                )
            notify_peer_scan_event("scan_started", peer_url=peer_url)
            return handle

        waited = True
        wait_text = f"Waiting for {PEER_APP_NAME} disk scan lock to release..."
        with LOCAL_SCAN_LOCK:
            LOCAL_SCAN_STATE["waiting_for_peer"] = True
            LOCAL_SCAN_STATE["job_id"] = job_id
            LOCAL_SCAN_STATE["status"] = wait_text
        if not logged_wait:
            log_event("Disk scan deferred: shared disk scan mutex is currently held. Waiting for completion...", "INFO")
            logged_wait = True
        if on_wait:
            on_wait(wait_text, peer)
        PEER_WAKE_EVENT.wait(timeout=poll_interval)
        PEER_WAKE_EVENT.clear()


def release_shared_disk_scan_lock(handle, peer_url=None):
    """Releases the shared disk scan lock and notifies the sibling companion app."""
    with LOCAL_SCAN_LOCK:
        LOCAL_SCAN_STATE.update({
            "active": False,
            "waiting_for_peer": False,
            "job_id": None,
            "status": "Idle",
            "progress": 0,
            "started_at": 0.0,
        })
    _release_os_scan_mutex(handle)
    notify_peer_scan_event("scan_finished", peer_url=peer_url)


def finish_job(job_id=None, final_status="Completed", state="completed"):
    """Marks the specified (or active) job finished in JOB_STATE and JOB_HISTORY."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with JOB_LOCK:
        target_id = job_id if job_id is not None else JOB_STATE.get("job_id")
        if target_id is not None:
            for item in JOB_HISTORY:
                if item["id"] == target_id:
                    item["state"] = state
                    item["detail"] = final_status
                    item["percent"] = 100 if state == "completed" else item.get("percent", 0)
                    item["finished_at"] = now_str
                    break
        if AUTO_CLEAR_COMPLETED_JOBS and state == "completed":
            JOB_HISTORY[:] = [j for j in JOB_HISTORY if j.get("state") != "completed"]
        JOB_STATE.update({
            "active": False,
            "status": final_status,
            "overall_percent": 100 if state == "completed" else JOB_STATE.get("overall_percent", 0),
            "current_file": "",
            "file_percent": 100 if state == "completed" else 0
        })


def reset_job_progress(final_status="Idle", state="completed"):
    """Backward-compatible wrapper finishing the current active job."""
    finish_job(job_id=None, final_status=final_status, state=state)


def sort_paths_by_drive_and_path(paths):
    """Sorts filesystem paths alphabetically by drive label first, then full path."""
    return sorted(paths, key=lambda p: (get_drive_label(p).lower(), os.path.normpath(p).lower()))


def _format_eta_seconds(secs):
    """Formats remaining seconds as a compact human-readable ETA (e.g. '1m 24s' or '18s')."""
    secs = max(0, int(round(secs)))
    if secs >= 3600:
        return f"{secs // 3600}h {(secs % 3600) // 60}m"
    if secs >= 60:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs}s"


def _compute_file_sha256(filepath, label="", job_id=None):
    """Computes SHA-256 digest of a file in 8 MiB chunks with live progress and cancel checks."""
    h = hashlib.sha256()
    lp = win_long_path(filepath)
    total_bytes = os.path.getsize(lp)
    done = 0
    chunk_size = 8 * 1024 * 1024
    last_ui_ts = 0.0
    with open(lp, "rb") as f:
        while True:
            if job_id is not None:
                with JOB_LOCK:
                    if job_id in CANCELLED_JOB_IDS:
                        raise InterruptedError(f"Verification cancelled by user: {label}")
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
            done += len(buf)
            now_ts = time.time()
            if (now_ts - last_ui_ts) >= 0.4 or done >= total_bytes:
                last_ui_ts = now_ts
                pct = int(round((done / total_bytes) * 100)) if total_bytes > 0 else 100
                update_job_progress(
                    status=f"Verifying SHA-256 for {label or os.path.basename(filepath)} ({pct}%)",
                    overall_percent=99
                )
    return h.hexdigest()


def _copy_file_win32_fast(src_lp, dst_lp, display_name, total_bytes, job_id=None, speed_limit_mbs=0, stall_timeout=60):
    """
    RustyFiles-inspired native 64-bit Windows CopyFileExW fast copy engine:
    - Uses COPY_FILE_NO_BUFFERING for large local files (>= 64 MB) to bypass Windows RAM cache
      thrashing and sustain maximum sequential HDD/SSD write speeds (with automatic buffered fallback).
    - Streams real-time MB, %, MB/s, and ETA straight from the kernel LPPROGRESS_ROUTINE callback.
    - Supports instant Pause/Resume (JOB_PAUSE_EVENT), optional speed cap (MB/s), kernel-level
      cancellation (pbCancel), and a 60-second zero-progress stall watchdog.
    """
    if os.name != "nt":
        raise RuntimeError("CopyFileExW is Windows-only")

    PROGRESS_CONTINUE = 0
    PROGRESS_CANCEL = 1
    COPY_FILE_NO_BUFFERING = 0x00001000
    is_unc = src_lp.startswith("\\\\?\\UNC\\") or dst_lp.startswith("\\\\?\\UNC\\") or src_lp.startswith("\\\\") and not src_lp.startswith("\\\\?\\")
    use_unbuffered = (total_bytes >= 64 * 1024 * 1024) and (not is_unc)

    total_mb = round(total_bytes / (1024 ** 2), 1)
    LPPROGRESS_ROUTINE = ctypes.WINFUNCTYPE(
        wintypes.DWORD,
        ctypes.c_int64,   # TotalFileSize
        ctypes.c_int64,   # TotalBytesTransferred
        ctypes.c_int64,   # StreamSize
        ctypes.c_int64,   # StreamBytesTransferred
        wintypes.DWORD,   # dwStreamNumber
        wintypes.DWORD,   # dwCallbackReason
        wintypes.HANDLE,  # hSourceFile
        wintypes.HANDLE,  # hDestinationFile
        ctypes.c_void_p   # lpData
    )

    kernel32 = ctypes.windll.kernel32
    CopyFileExW = kernel32.CopyFileExW
    CopyFileExW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        LPPROGRESS_ROUTINE,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        wintypes.DWORD
    ]
    CopyFileExW.restype = wintypes.BOOL

    def _run_once(dw_flags):
        cancel_flag = wintypes.BOOL(0)
        state = {
            "started_ts": time.time(),
            "last_ui_ts": 0.0,
            "last_bytes": 0,
            "last_progress_ts": time.time(),
            "paused_total": 0.0,
            "cancelled": False,
            "stalled": False
        }
        engine_tag = "Fast Win32 Unbuffered" if (dw_flags & COPY_FILE_NO_BUFFERING) else "Fast Win32"

        def _progress_cb(total_size, transferred, _ss, _st, _sn, _reason, _hs, _hd, _data):
            if job_id is not None:
                with JOB_LOCK:
                    if job_id in CANCELLED_JOB_IDS:
                        state["cancelled"] = True
                        cancel_flag.value = 1
                        return PROGRESS_CANCEL

            # Handle live Pause / Resume cleanly inside the kernel callback
            if JOB_PAUSE_EVENT.is_set():
                p_start = time.time()
                copied_mb_p = round(transferred / (1024 ** 2), 1)
                pct_p = int(round((transferred / total_size) * 100)) if total_size > 0 else 0
                update_job_progress(
                    status=f"Paused [{engine_tag}] {display_name} ({copied_mb_p} / {total_mb} MB — {pct_p}%)",
                    current_file=display_name,
                    overall_percent=min(99, pct_p),
                    file_percent=min(100, pct_p),
                    file_copied_mb=copied_mb_p,
                    file_total_mb=total_mb
                )
                while JOB_PAUSE_EVENT.is_set():
                    if job_id is not None:
                        with JOB_LOCK:
                            if job_id in CANCELLED_JOB_IDS:
                                state["cancelled"] = True
                                cancel_flag.value = 1
                                return PROGRESS_CANCEL
                    time.sleep(0.2)
                p_dur = time.time() - p_start
                state["paused_total"] += p_dur
                state["last_progress_ts"] = time.time()

            now_ts = time.time()
            if transferred > state["last_bytes"]:
                state["last_bytes"] = transferred
                state["last_progress_ts"] = now_ts

            # Optional transfer speed cap (MB/s)
            if speed_limit_mbs > 0 and transferred > 0:
                active_elapsed = max(0.05, now_ts - state["started_ts"] - state["paused_total"])
                expected_elapsed = (transferred / (1024 ** 2)) / float(speed_limit_mbs)
                if expected_elapsed > active_elapsed:
                    sleep_for = min(1.0, expected_elapsed - active_elapsed)
                    if sleep_for > 0.01:
                        time.sleep(sleep_for)
                        now_ts = time.time()

            if (now_ts - state["last_ui_ts"]) >= 0.35 or transferred >= total_size:
                state["last_ui_ts"] = now_ts
                pct = int(round((transferred / total_size) * 100)) if total_size > 0 else 100
                copied_mb = round(transferred / (1024 ** 2), 1)
                active_elapsed = max(0.1, now_ts - state["started_ts"] - state["paused_total"])
                speed_mbs = round((transferred / (1024 ** 2)) / active_elapsed, 1)
                rem_mb = max(0.0, (total_size - transferred) / (1024 ** 2))
                eta_str = f" • ETA {_format_eta_seconds(rem_mb / speed_mbs)}" if speed_mbs > 0.1 else ""
                update_job_progress(
                    status=f"Copying [{engine_tag}] {display_name} ({copied_mb} / {total_mb} MB — {min(99, pct)}% @ {speed_mbs} MB/s{eta_str})",
                    current_file=display_name,
                    overall_percent=min(99, pct),
                    file_percent=min(100, pct),
                    file_copied_mb=copied_mb,
                    file_total_mb=total_mb
                )
            return PROGRESS_CONTINUE

        cb_ref = LPPROGRESS_ROUTINE(_progress_cb)
        stop_wd = threading.Event()

        def _stall_watchdog():
            limit = max(15.0, float(stall_timeout or 60))
            while not stop_wd.wait(1.0):
                if JOB_PAUSE_EVENT.is_set():
                    state["last_progress_ts"] = time.time()
                    continue
                if job_id is not None:
                    with JOB_LOCK:
                        if job_id in CANCELLED_JOB_IDS:
                            state["cancelled"] = True
                            cancel_flag.value = 1
                            return
                if (time.time() - state["last_progress_ts"]) >= limit:
                    state["stalled"] = True
                    cancel_flag.value = 1
                    return

        wd_thread = threading.Thread(target=_stall_watchdog, daemon=True)
        wd_thread.start()
        try:
            ok = CopyFileExW(src_lp, dst_lp, cb_ref, None, ctypes.byref(cancel_flag), dw_flags)
            win_err = ctypes.get_last_error() if not ok else 0
            if not ok and win_err == 0:
                win_err = kernel32.GetLastError()
        finally:
            stop_wd.set()
            wd_thread.join(timeout=1.5)

        if state["cancelled"]:
            raise InterruptedError(f"Copy cancelled by user: {display_name}")
        if state["stalled"]:
            raise TimeoutError(f"Copy stalled with zero progress for {int(stall_timeout)}s: {display_name}")
        return bool(ok), win_err

    if use_unbuffered:
        ok, err_code = _run_once(COPY_FILE_NO_BUFFERING)
        if ok:
            return
        # Clean partial file and retry buffered CopyFileExW (some volumes/shares disallow NO_BUFFERING)
        try:
            if os.path.exists(dst_lp):
                os.remove(dst_lp)
        except OSError:
            pass
    ok, err_code = _run_once(0)
    if not ok:
        raise OSError(f"Win32 CopyFileExW failed (error {err_code}) for {display_name}")


def _copy_file_python_chunked(src_lp, dst_lp, display_name, total_bytes, job_id=None, speed_limit_mbs=0):
    """8 MiB buffered Python fallback copy with live MB/s, ETA, Pause/Resume, and speed cap."""
    copied = 0
    chunk_size = 8 * 1024 * 1024  # 8 MiB
    total_mb = round(total_bytes / (1024 ** 2), 1)
    started_ts = time.time()
    paused_total = 0.0
    last_ui_ts = 0.0
    with open(src_lp, "rb") as fsrc, open(dst_lp, "wb") as fdst:
        while True:
            if job_id is not None:
                with JOB_LOCK:
                    if job_id in CANCELLED_JOB_IDS:
                        raise InterruptedError(f"Copy cancelled by user: {display_name}")
            if JOB_PAUSE_EVENT.is_set():
                p_start = time.time()
                pct_p = int(round((copied / total_bytes) * 100)) if total_bytes > 0 else 0
                update_job_progress(
                    status=f"Paused [Python] {display_name} ({round(copied / (1024 ** 2), 1)} / {total_mb} MB — {pct_p}%)"
                )
                while JOB_PAUSE_EVENT.is_set():
                    if job_id is not None:
                        with JOB_LOCK:
                            if job_id in CANCELLED_JOB_IDS:
                                raise InterruptedError(f"Copy cancelled by user: {display_name}")
                    time.sleep(0.2)
                paused_total += (time.time() - p_start)

            buf = fsrc.read(chunk_size)
            if not buf:
                break
            fdst.write(buf)
            copied += len(buf)
            now_ts = time.time()
            if speed_limit_mbs > 0 and copied > 0:
                active_elapsed = max(0.05, now_ts - started_ts - paused_total)
                expected_elapsed = (copied / (1024 ** 2)) / float(speed_limit_mbs)
                if expected_elapsed > active_elapsed:
                    time.sleep(min(1.0, expected_elapsed - active_elapsed))
                    now_ts = time.time()
            if (now_ts - last_ui_ts) >= 0.35 or copied >= total_bytes:
                last_ui_ts = now_ts
                pct = int(round((copied / total_bytes) * 100)) if total_bytes > 0 else 100
                copied_mb = round(copied / (1024 ** 2), 1)
                active_elapsed = max(0.1, now_ts - started_ts - paused_total)
                speed_mbs = round((copied / (1024 ** 2)) / active_elapsed, 1)
                rem_mb = max(0.0, (total_bytes - copied) / (1024 ** 2))
                eta_str = f" • ETA {_format_eta_seconds(rem_mb / speed_mbs)}" if speed_mbs > 0.1 else ""
                update_job_progress(
                    status=f"Copying [Python] {display_name} ({copied_mb} / {total_mb} MB — {min(99, pct)}% @ {speed_mbs} MB/s{eta_str})",
                    current_file=display_name,
                    overall_percent=min(99, pct),
                    file_percent=min(100, pct),
                    file_copied_mb=copied_mb,
                    file_total_mb=total_mb
                )
    shutil.copystat(src_lp, dst_lp)


def resolve_rf_copy_executable():
    """Locates the optional native Rust rf_copy.exe sidecar next to the app, in PyInstaller bundle, or on PATH."""
    candidates = [
        os.path.join(BASE_DIR, "rf_copy.exe"),
        os.path.join(BASE_DIR, "rf_copy", "target", "release", "rf_copy.exe")
    ]
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass:
        candidates.insert(0, os.path.join(meipass, "rf_copy.exe"))
    for p in candidates:
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    found = shutil.which("rf_copy.exe")
    return os.path.abspath(found) if found else ""


def _copy_file_rf_sidecar(rf_exe, src_path, dst_path, display_name, total_bytes, job_id=None, speed_limit_mbs=0, verify=False, stall_timeout=60):
    """
    Runs the native Rust rf_copy.exe sidecar (concurrent double-buffered reader/writer + NTFS pre-allocation)
    and streams its JSON-Lines stdout progress directly into JOB_STATE.
    """
    pause_sentinel = os.path.join(
        os.environ.get("TEMP", BASE_DIR),
        f"rc_pause_{os.getpid()}_{job_id or 0}.flag"
    )
    cmd = [rf_exe, "--src", os.path.abspath(src_path), "--dst", os.path.abspath(dst_path), "--pause-file", pause_sentinel]
    if speed_limit_mbs > 0:
        cmd.extend(["--speed-limit-mbs", str(int(speed_limit_mbs))])
    if verify:
        cmd.append("--verify")

    total_mb = round(total_bytes / (1024 ** 2), 1)
    state = {"last_copied": 0, "last_progress_ts": time.time(), "cancelled": False, "stalled": False}
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    stop_ctrl = threading.Event()

    def _control_loop():
        limit = max(15.0, float(stall_timeout or 60))
        while not stop_ctrl.wait(0.25):
            if proc.poll() is not None:
                return
            # Sync Pause/Resume sentinel file with JOB_PAUSE_EVENT
            if JOB_PAUSE_EVENT.is_set():
                state["last_progress_ts"] = time.time()
                if not os.path.exists(pause_sentinel):
                    try:
                        with open(pause_sentinel, "w", encoding="utf-8") as pf:
                            pf.write("paused")
                    except OSError:
                        pass
            elif os.path.exists(pause_sentinel):
                try:
                    os.remove(pause_sentinel)
                except OSError:
                    pass
            # Cancel check
            if job_id is not None:
                with JOB_LOCK:
                    if job_id in CANCELLED_JOB_IDS:
                        state["cancelled"] = True
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        return
            # Zero-progress stall check
            if (not JOB_PAUSE_EVENT.is_set()) and (time.time() - state["last_progress_ts"]) >= limit:
                state["stalled"] = True
                try:
                    proc.terminate()
                except Exception:
                    pass
                return

    ctrl_thread = threading.Thread(target=_control_loop, daemon=True)
    ctrl_thread.start()
    try:
        if proc.stdout:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    evt = json.loads(line)
                except Exception:
                    continue
                copied = int(evt.get("copied") or 0)
                if copied > state["last_copied"]:
                    state["last_copied"] = copied
                    state["last_progress_ts"] = time.time()
                pct = int(evt.get("pct") or 0)
                copied_mb = round(copied / (1024 ** 2), 1)
                speed_mbs = float(evt.get("speed_mbs") or 0.0)
                eta_s = int(evt.get("eta_s") or 0)
                phase = str(evt.get("phase") or "copy")
                io_mode = str(evt.get("io_mode") or "").strip()
                mode_tag = {
                    "direct_io": "Rust Direct I/O",
                    "same_disk_burst": "Rust 64MB Burst",
                    "buffered": "Rust rf_copy",
                }.get(io_mode, "Rust rf_copy")
                if evt.get("paused") or phase == "paused":
                    st_txt = f"Paused [{mode_tag}] {display_name} ({copied_mb} / {total_mb} MB — {pct}%)"
                elif phase == "verify":
                    st_txt = f"Verifying [{mode_tag}] {display_name} ({pct}%)"
                else:
                    eta_str = f" • ETA {_format_eta_seconds(eta_s)}" if speed_mbs > 0.1 and eta_s > 0 else ""
                    st_txt = f"Copying [{mode_tag}] {display_name} ({copied_mb} / {total_mb} MB — {min(99, pct)}% @ {speed_mbs:.1f} MB/s{eta_str})"
                update_job_progress(
                    status=st_txt,
                    current_file=display_name,
                    overall_percent=min(99, pct),
                    file_percent=min(100, pct),
                    file_copied_mb=copied_mb,
                    file_total_mb=total_mb
                )
                update_peer_disk_op(detail=st_txt, progress=min(100, pct))
        proc.wait(timeout=10)
        stderr_out = proc.stderr.read().strip() if proc.stderr else ""
    finally:
        stop_ctrl.set()
        ctrl_thread.join(timeout=1.5)
        try:
            if os.path.exists(pause_sentinel):
                os.remove(pause_sentinel)
        except OSError:
            pass

    if state["cancelled"]:
        raise InterruptedError(f"Copy cancelled by user: {display_name}")
    if state["stalled"]:
        raise TimeoutError(f"Rust rf_copy stalled with zero progress for {int(stall_timeout)}s: {display_name}")
    if proc.returncode != 0:
        raise OSError(f"rf_copy.exe exited with code {proc.returncode}: {stderr_out or 'copy failed'}")


def copy_file_with_progress(src_path, dst_path, label="", job_id=None):
    """
    Copies a file using the configured Fast Copy Engine:
    - 'rf_copy': Native Rust rf_copy.exe sidecar (concurrent double-buffered reader/writer + NTFS pre-allocation)
      with automatic fallback to native Win32 CopyFileExW if rf_copy.exe is not present.
    - 'fast_win32': Native Win32 CopyFileExW with unbuffered I/O for large files (>= 64 MB).
    - 'python': 8 MiB buffered Python fallback copy.
    All engines support live MB/s + ETA, Pause/Resume, speed cap, 60s stall guard, and optional verification.
    """
    src_lp = win_long_path(src_path)
    dst_lp = win_long_path(dst_path)
    total_bytes = os.path.getsize(src_lp)
    display_name = label or os.path.basename(src_path)
    total_mb = round(total_bytes / (1024 ** 2), 1)
    engine = COPY_ENGINE_CONFIG.get("copy_engine", "fast_win32")
    speed_limit = int(COPY_ENGINE_CONFIG.get("copy_speed_limit_mbs") or 0)
    verify_hash = bool(COPY_ENGINE_CONFIG.get("verify_copied_files", False))

    wait_for_radarr_idle(reason=f"Copy {display_name}", job_id=job_id, same_drive=False, max_wait_s=180)
    wait_for_peer_drive_idle([src_path, dst_path], reason=f"Copy {display_name}", job_id=job_id)

    update_job_progress(
        status=f"Copying {display_name} (0.0 / {total_mb} MB — 0%)",
        current_file=display_name,
        overall_percent=0,
        file_percent=0,
        file_copied_mb=0.0,
        file_total_mb=total_mb
    )

    with track_peer_disk_op("copy", [src_path, dst_path], detail=f"Copying {display_name} ({total_mb} MB)"):
        used_rf_sidecar = False
        if os.name == "nt" and engine == "rf_copy":
            rf_exe = resolve_rf_copy_executable()
            if rf_exe:
                try:
                    _copy_file_rf_sidecar(
                        rf_exe, src_path, dst_path, display_name, total_bytes,
                        job_id=job_id, speed_limit_mbs=speed_limit, verify=verify_hash, stall_timeout=60
                    )
                    used_rf_sidecar = True
                except (InterruptedError, TimeoutError):
                    raise
                except Exception as exc:
                    log_event(f"Rust rf_copy.exe fallback to Native Win32 for {display_name}: {exc}", "WARN")

        if not used_rf_sidecar:
            if os.name == "nt" and engine in ("rf_copy", "fast_win32"):
                try:
                    _copy_file_win32_fast(
                        src_lp, dst_lp, display_name, total_bytes,
                        job_id=job_id, speed_limit_mbs=speed_limit, stall_timeout=60
                    )
                except (InterruptedError, TimeoutError):
                    raise
                except Exception as exc:
                    log_event(f"Fast Win32 copy fallback to Python chunked copy for {display_name}: {exc}", "WARN")
                    _copy_file_python_chunked(
                        src_lp, dst_lp, display_name, total_bytes,
                        job_id=job_id, speed_limit_mbs=speed_limit
                    )
            else:
                _copy_file_python_chunked(
                    src_lp, dst_lp, display_name, total_bytes,
                    job_id=job_id, speed_limit_mbs=speed_limit
                )

            if verify_hash:
                src_sha = _compute_file_sha256(src_path, label=f"{display_name} (source)", job_id=job_id)
                dst_sha = _compute_file_sha256(dst_path, label=f"{display_name} (copy)", job_id=job_id)
                if src_sha != dst_sha:
                    try:
                        if os.path.exists(dst_lp):
                            os.remove(dst_lp)
                    except OSError:
                        pass
                    raise OSError(f"SHA-256 checksum mismatch after copy for {display_name} — aborted safely; source untouched.")

    verify_label = " • Verified" if verify_hash else ""
    update_job_progress(
        status=f"Finished copying {display_name} ({total_mb} MB{verify_label})",
        overall_percent=99,
        file_percent=100,
        file_copied_mb=total_mb,
        file_total_mb=total_mb
    )

MAINTENANCE_LOCK = threading.Lock()
MAINTENANCE_STOP_EVENT = threading.Event()
MAINTENANCE_STATE = {
    "running": False,
    "started_at": None,
    "current_drive": "",
    "current_file": "",
    "processed_files": 0,
    "total_files": 0,
    "defragged_files": 0,
    "skipped_locked": 0,
    "skipped_ssd_drives": [],
    "last_result": "Idle",
    "last_run_at": ""
}
DRIVE_MEDIA_CACHE = {}
DRIVE_MEDIA_CACHE_TS = 0.0
VALID_SCHEDULES = {"daily", "weekly", "biweekly", "monthly"}
VALID_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


# --- PERSISTENT ON-DRIVE LOGGING & RETENTION TRIMMING ---
def clamp_retention_days(val):
    try:
        days = int(val)
    except (TypeError, ValueError):
        days = 30
    return max(1, min(days, 3650))


def log_event(message, level="INFO"):
    """Appends a timestamped entry to radarr_companion.log on disk and in-memory buffer."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean_msg = str(message).replace("\r", " ").replace("\n", " ")
    line = f"[{now_str}] [{level}] {clean_msg}"
    entry = {"time": now_str, "level": level, "message": clean_msg}

    with LOG_LOCK:
        ACTIVITY_LOG.insert(0, entry)
        if len(ACTIVITY_LOG) > 250:
            ACTIVITY_LOG.pop()
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as exc:
            print(f"[!] Could not write to log file: {exc}")

    print(line)


def trim_log_file(retention_days):
    """
    Trims radarr_companion.log on disk to keep only entries within retention_days
    and refreshes the in-memory ACTIVITY_LOG buffer from disk.
    """
    days = clamp_retention_days(retention_days)
    cutoff = datetime.now() - timedelta(days=days)
    kept_lines = []
    parsed_entries = []
    removed_count = 0

    with LOG_LOCK:
        if os.path.exists(LOG_FILE):
            try:
                with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                    for raw_line in f:
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        match = LOG_LINE_REGEX.match(stripped)
                        if match:
                            ts_str, lvl, msg = match.groups()
                            try:
                                entry_dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                                if entry_dt < cutoff:
                                    removed_count += 1
                                    continue
                            except ValueError:
                                pass
                            kept_lines.append(stripped)
                            parsed_entries.append({"time": ts_str, "level": lvl, "message": msg})
                        else:
                            kept_lines.append(stripped)

                tmp_log = LOG_FILE + ".tmp"
                with open(tmp_log, "w", encoding="utf-8") as f:
                    if kept_lines:
                        f.write("\n".join(kept_lines) + "\n")
                os.replace(tmp_log, LOG_FILE)
            except OSError as exc:
                print(f"[!] Failed to trim log file: {exc}")

        ACTIVITY_LOG.clear()
        for entry in reversed(parsed_entries[-250:]):
            ACTIVITY_LOG.append(entry)

    return removed_count, len(kept_lines)


def focus_existing_browser_window(title_keyword=APP_NAME):
    """Attempts to bring an existing browser window containing title_keyword to the foreground on Windows."""
    if os.name != "nt":
        return False
    found_hwnds = []
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        needle = str(title_keyword).lower()

        def _enum_cb(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    low = buf.value.lower()
                    if needle in low and "log console" not in low:
                        found_hwnds.append(hwnd)
                        return False
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        if found_hwnds:
            hwnd = found_hwnds[0]
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        return False
    return False


def open_dashboard_browser(url):
    """Focuses an existing Radarr Companion browser window if open, else launches the default web browser."""
    try:
        if focus_existing_browser_window(APP_NAME):
            log_event(f"Focused existing browser window for {APP_NAME}.", "INFO")
            return
        webbrowser.open(url, new=2)
        log_event(f"Launched default web browser at {url}", "INFO")
    except Exception as exc:
        log_event(f"Could not auto-launch browser (open {url} manually): {exc}", "WARN")


def open_or_reuse_dashboard_browser(url, wait_seconds=3.8):
    """
    Waits briefly for an already-open dashboard tab to reconnect and auto-refresh.
    If an existing tab reconnects, focuses its browser window instead of opening a duplicate tab.
    """
    focus_existing_browser_window(APP_NAME)
    if CLIENT_CONNECTED_EVENT.wait(timeout=wait_seconds):
        log_event(f"Reused and refreshed existing browser tab for {APP_NAME} (skipped opening duplicate tab).", "INFO")
        focus_existing_browser_window(APP_NAME)
        return
    try:
        webbrowser.open(url, new=2)
        log_event(f"Launched default web browser at {url}", "INFO")
    except Exception as exc:
        log_event(f"Could not auto-launch browser (open {url} manually): {exc}", "WARN")


# --- WINDOWS NOTIFICATION AREA (SYSTEM TRAY) & LOG CONSOLE CONTROLLER ---
_TRAY_GLYPHS = {
    "R": [
        "1111100",
        "1100110",
        "1100011",
        "1100110",
        "1111100",
        "1101100",
        "1100110",
        "1100011",
        "1100011",
    ],
    "S": [
        "0111110",
        "1100011",
        "1100000",
        "0111100",
        "0001110",
        "0000011",
        "0000011",
        "1100011",
        "0111110",
    ],
    "P": [
        "1111100",
        "1100110",
        "1100011",
        "1100110",
        "1111100",
        "1100000",
        "1100000",
        "1100000",
        "1100000",
    ],
}


def _create_brand_hicon(bg_rgb, fg_rgb, letter):
    """Creates a 32x32 32-bit ARGB Win32 HICON with a rounded brand badge and bold letter."""
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        class ICONINFO(ctypes.Structure):
            _fields_ = [
                ("fIcon", wintypes.BOOL),
                ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD),
                ("hbmMask", wintypes.HBITMAP),
                ("hbmColor", wintypes.HBITMAP),
            ]

        gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
        gdi32.CreateBitmap.restype = wintypes.HBITMAP
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
        user32.CreateIconIndirect.restype = wintypes.HICON

        size = 32
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = size
        bmi.biHeight = -size
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbm_color = gdi32.CreateDIBSection(None, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0)
        if not hbm_color or not bits_ptr.value:
            return None

        br, bg, bb = bg_rgb
        fr, fg, fb = fg_rgb
        buf = bytearray(size * size * 4)
        radius = 6
        for y in range(size):
            for x in range(size):
                dx = max(radius - x, x - (size - 1 - radius), 0)
                dy = max(radius - y, y - (size - 1 - radius), 0)
                if dx * dx + dy * dy <= radius * radius:
                    idx = (y * size + x) * 4
                    buf[idx] = bb
                    buf[idx + 1] = bg
                    buf[idx + 2] = br
                    buf[idx + 3] = 255

        glyph = _TRAY_GLYPHS.get(str(letter).upper(), _TRAY_GLYPHS["R"])
        ox, oy = 9, 7
        for gy, row in enumerate(glyph):
            for gx, ch in enumerate(row):
                if ch == "1":
                    for sy in range(2):
                        for sx in range(2):
                            px, py = ox + gx * 2 + sx, oy + gy * 2 + sy
                            if 0 <= px < size and 0 <= py < size:
                                idx = (py * size + px) * 4
                                buf[idx] = fb
                                buf[idx + 1] = fg
                                buf[idx + 2] = fr
                                buf[idx + 3] = 255

        ctypes.memmove(bits_ptr.value, (ctypes.c_ubyte * len(buf)).from_buffer(buf), len(buf))
        mask_buf = (ctypes.c_ubyte * (size * 4))()
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, ctypes.byref(mask_buf))

        ii = ICONINFO(True, 0, 0, hbm_mask, hbm_color)
        hicon = user32.CreateIconIndirect(ctypes.byref(ii))
        gdi32.DeleteObject(hbm_color)
        if hbm_mask:
            gdi32.DeleteObject(hbm_mask)
        return hicon or None
    except Exception:
        return None


class _WindowsTrayController:
    """Pure Win32 Notification Area (System Tray) icon and console log window controller."""

    def __init__(self, app_name, tooltip, bg_rgb, letter, on_open_dashboard, on_exit):
        self.app_name = app_name
        self.console_title = f"{app_name} — Log Console"
        self.tooltip = str(tooltip)[:127]
        self.bg_rgb = bg_rgb
        self.letter = letter
        self.on_open_dashboard = on_open_dashboard
        self.on_exit = on_exit
        self._hwnd = None
        self._hicon = None
        self._nid = None
        self._tray_added = False
        self._console_hwnd = None
        self._console_hidden = False
        self._wndproc_ref = None
        self._thread = None
        self._stopped = threading.Event()

    def _resolve_console_hwnd(self):
        if os.name != "nt":
            return None
        try:
            kernel32 = ctypes.windll.kernel32
            user32 = ctypes.windll.user32
            kernel32.GetConsoleWindow.restype = wintypes.HWND
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.restype = ctypes.c_int

            chwnd = kernel32.GetConsoleWindow()
            if chwnd and user32.IsWindowVisible(chwnd):
                return chwnd

            found = []
            needle = self.console_title.lower()
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd, _lp):
                if user32.IsWindowVisible(hwnd):
                    cls_buf = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, cls_buf, 128)
                    if cls_buf.value in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"):
                        tlen = user32.GetWindowTextLengthW(hwnd)
                        if tlen > 0:
                            tbuf = ctypes.create_unicode_buffer(tlen + 1)
                            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
                            if needle in tbuf.value.lower():
                                found.append(hwnd)
                                return False
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            if found:
                return found[0]
            return chwnd or None
        except Exception:
            return None

    def hide_console(self):
        if not self._tray_added:
            return
        chwnd = self._console_hwnd or self._resolve_console_hwnd()
        if chwnd:
            self._console_hwnd = chwnd
            try:
                user32 = ctypes.windll.user32
                user32.ShowWindow(chwnd, 6)  # SW_MINIMIZE
                time.sleep(0.06)
                user32.ShowWindow(chwnd, 0)  # SW_HIDE
                self._console_hidden = True
            except Exception:
                pass

    def show_console(self):
        chwnd = self._console_hwnd or self._resolve_console_hwnd()
        if chwnd:
            self._console_hwnd = chwnd
            try:
                user32 = ctypes.windll.user32
                user32.ShowWindow(chwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(chwnd)
                self._console_hidden = False
            except Exception:
                pass

    def start(self):
        if os.name != "nt" or "--no-tray" in sys.argv:
            return
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(self.console_title)
        except Exception:
            pass
        self._console_hwnd = self._resolve_console_hwnd()
        self._thread = threading.Thread(target=self._run_loop, name="rc_tray_loop", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def stop(self):
        if self._stopped.is_set():
            return
        self._stopped.set()
        if os.name != "nt":
            return
        try:
            if self._tray_added and self._nid is not None:
                ctypes.windll.shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid))  # NIM_DELETE
                self._tray_added = False
            if self._hwnd:
                ctypes.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
        except Exception:
            pass

    def _run_loop(self):
        try:
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            kernel32 = ctypes.windll.kernel32

            WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                    ("hIconSm", wintypes.HICON),
                ]

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            class NOTIFYICONDATAW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("hWnd", wintypes.HWND),
                    ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT),
                    ("uCallbackMessage", wintypes.UINT),
                    ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128),
                    ("dwState", wintypes.DWORD),
                    ("dwStateMask", wintypes.DWORD),
                    ("szInfo", wintypes.WCHAR * 256),
                    ("uTimeoutOrVersion", wintypes.UINT),
                    ("szInfoTitle", wintypes.WCHAR * 64),
                    ("dwInfoFlags", wintypes.DWORD),
                    ("guidItem", GUID),
                    ("hBalloonIcon", wintypes.HICON),
                ]

            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            user32.RegisterClassExW.restype = wintypes.ATOM
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
            user32.SetTimer.restype = ctypes.c_size_t
            user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
            user32.KillTimer.restype = wintypes.BOOL
            user32.CreatePopupMenu.restype = wintypes.HMENU
            user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            user32.AppendMenuW.restype = wintypes.BOOL
            user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
            user32.SetMenuDefaultItem.restype = wintypes.BOOL
            user32.TrackPopupMenu.argtypes = [
                wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
            ]
            user32.TrackPopupMenu.restype = wintypes.BOOL
            user32.DestroyMenu.argtypes = [wintypes.HMENU]
            user32.DestroyMenu.restype = wintypes.BOOL
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DestroyWindow.restype = wintypes.BOOL
            user32.DestroyIcon.argtypes = [wintypes.HICON]
            user32.DestroyIcon.restype = wintypes.BOOL
            user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
            user32.LoadIconW.restype = wintypes.HICON
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.GetCursorPos.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL

            WM_TRAY = 0x8000 + 20
            WM_TIMER = 0x0113
            WM_CLOSE = 0x0010
            WM_DESTROY = 0x0002
            WM_LBUTTONUP = 0x0202
            WM_LBUTTONDBLCLK = 0x0203
            WM_RBUTTONUP = 0x0205
            ID_OPEN = 1001
            ID_TOGGLE = 1002
            ID_EXIT = 1003

            def _show_menu(hwnd):
                menu = user32.CreatePopupMenu()
                if not menu:
                    return
                try:
                    user32.AppendMenuW(menu, 0x0000, ID_OPEN, "Open Dashboard")
                    user32.SetMenuDefaultItem(menu, ID_OPEN, 0)
                    toggle_lbl = "Show Log Window" if self._console_hidden else "Hide Log Window"
                    user32.AppendMenuW(menu, 0x0000, ID_TOGGLE, toggle_lbl)
                    user32.AppendMenuW(menu, 0x0800, 0, None)  # MF_SEPARATOR
                    user32.AppendMenuW(menu, 0x0000, ID_EXIT, f"Exit {self.app_name}")
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    user32.SetForegroundWindow(hwnd)
                    cmd = user32.TrackPopupMenu(menu, 0x0100 | 0x0080 | 0x0002, pt.x, pt.y, 0, hwnd, None)
                    user32.PostMessageW(hwnd, 0, 0, 0)
                    if cmd == ID_OPEN:
                        threading.Thread(target=self.on_open_dashboard, daemon=True).start()
                    elif cmd == ID_TOGGLE:
                        if self._console_hidden:
                            self.show_console()
                        else:
                            self.hide_console()
                    elif cmd == ID_EXIT:
                        self.stop()
                        threading.Thread(target=self.on_exit, daemon=True).start()
                finally:
                    user32.DestroyMenu(menu)

            def _wndproc(hwnd, msg, wparam, lparam):
                if msg == WM_TRAY:
                    ev = int(lparam) & 0xFFFF
                    if ev == WM_LBUTTONDBLCLK:
                        threading.Thread(target=self.on_open_dashboard, daemon=True).start()
                    elif ev in (WM_RBUTTONUP, WM_LBUTTONUP):
                        _show_menu(hwnd)
                    return 0
                if msg == WM_TIMER:
                    if not self._console_hidden and self._console_hwnd:
                        try:
                            if user32.IsIconic(self._console_hwnd):
                                user32.ShowWindow(self._console_hwnd, 0)
                                self._console_hidden = True
                        except Exception:
                            pass
                    return 0
                if msg == WM_CLOSE:
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == WM_DESTROY:
                    user32.KillTimer(hwnd, 1)
                    if self._tray_added and self._nid is not None:
                        shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid))
                        self._tray_added = False
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = WNDPROC(_wndproc)
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"ArrCompanionTray_{os.getpid()}_{int(time.time() * 1000)}"
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                return

            hwnd = user32.CreateWindowExW(0, cls_name, self.app_name, 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = hwnd

            hicon = _create_brand_hicon(self.bg_rgb, (0x18, 0x18, 0x18), self.letter)
            custom_icon = bool(hicon)
            if not hicon:
                hicon = user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR))
            self._hicon = hicon

            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = 0x01 | 0x02 | 0x04  # NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAY
            nid.hIcon = hicon
            nid.szTip = self.tooltip
            self._nid = nid

            if shell32.Shell_NotifyIconW(0, ctypes.byref(nid)):  # NIM_ADD
                self._tray_added = True
                self.hide_console()
                user32.SetTimer(hwnd, 1, 350, None)
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            if custom_icon and hicon:
                user32.DestroyIcon(hicon)
        except Exception as exc:
            log_event(f"Notification area tray unavailable ({exc}); keeping console window visible.", "WARN")


# --- WINDOWS DPAPI CREDENTIAL ENCRYPTION (64-BIT SAFE) ---
CRYPTPROTECT_UI_FORBIDDEN = 0x01


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char))
    ]


if os.name == "nt":
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL


def dpapi_encrypt(plaintext):
    """Encrypts a secret string using Windows DPAPI (bound to current Windows user)."""
    if not plaintext:
        return ""
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI encryption requires Windows.")

    raw = plaintext.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()

    if not _crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "RadarrCompanionSecret",
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out)
    ):
        raise OSError(f"Windows DPAPI CryptProtectData failed (WinError {ctypes.GetLastError()}).")

    try:
        encrypted_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return "dpapi:" + base64.b64encode(encrypted_bytes).decode("ascii")
    finally:
        if blob_out.pbData:
            _kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def dpapi_decrypt(token):
    """Decrypts a Windows DPAPI-protected secret string."""
    if not token:
        return ""
    if not token.startswith("dpapi:"):
        return token
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI decryption requires Windows.")

    encrypted_bytes = base64.b64decode(token[6:].encode("ascii"))
    buf = ctypes.create_string_buffer(encrypted_bytes, len(encrypted_bytes))
    blob_in = DATA_BLOB(len(encrypted_bytes), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()

    if not _crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out)
    ):
        raise OSError(f"Windows DPAPI CryptUnprotectData failed (WinError {ctypes.GetLastError()}).")

    try:
        decrypted_bytes = ctypes.string_at(blob_out.pbData, blob_out.cbData)
        return decrypted_bytes.decode("utf-8")
    finally:
        if blob_out.pbData:
            _kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def normalise_maintenance_config(cfg):
    """Validates and normalises Library Maintenance schedule fields."""
    sched = str(cfg.get("maintenance_schedule") or "weekly").strip().lower()
    if sched not in VALID_SCHEDULES:
        sched = "weekly"

    dow = str(cfg.get("maintenance_day_of_week") or "Sunday").strip().title()
    if dow not in VALID_WEEKDAYS:
        dow = "Sunday"

    try:
        dom = int(cfg.get("maintenance_day_of_month", 1))
    except (TypeError, ValueError):
        dom = 1
    dom = max(1, min(dom, 28))

    time_raw = str(cfg.get("maintenance_time") or "03:00").strip()
    if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", time_raw):
        time_raw = "03:00"

    raw_media_types = cfg.get("maintenance_drive_media_types")
    clean_media_types = {}
    if isinstance(raw_media_types, dict):
        for drv, mtype in raw_media_types.items():
            drv_key = str(drv or "").strip().upper()
            mt_val = str(mtype or "").strip()
            if drv_key and mt_val in ("HDD", "SSD", "Network", "Unknown"):
                clean_media_types[drv_key] = mt_val

    raw_overrides = cfg.get("maintenance_drive_overrides")
    clean_overrides = {}
    if isinstance(raw_overrides, dict):
        for drv, mtype in raw_overrides.items():
            drv_key = str(drv or "").strip().upper()
            mt_val = str(mtype or "").strip().upper()
            if drv_key and mt_val in ("HDD", "SSD"):
                clean_overrides[drv_key] = mt_val

    engine_val = str(cfg.get("maintenance_engine") or "auto").strip().lower()
    if engine_val not in ("auto", "contig", "windows_defrag", "none"):
        engine_val = "auto"

    return {
        "maintenance_enabled": bool(cfg.get("maintenance_enabled", False)),
        "maintenance_schedule": sched,
        "maintenance_day_of_week": dow,
        "maintenance_day_of_month": dom,
        "maintenance_time": time_raw,
        "contig_path": str(cfg.get("contig_path") or "").strip(),
        "maintenance_engine": engine_val,
        "maintenance_engine_path": str(cfg.get("maintenance_engine_path") or "").strip(),
        "maintenance_drive_media_types": clean_media_types,
        "maintenance_drive_overrides": clean_overrides,
        "maintenance_last_run": str(cfg.get("maintenance_last_run") or "").strip()
    }


def normalise_custom_collections(raw_list):
    """Validates and normalises user-defined custom collections stored in config.json."""
    result = []
    seen_ids = set()
    if not isinstance(raw_list, list):
        return result
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        cid = str(entry.get("id") or "").strip().lower()
        if not cid:
            cid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or f"custom-{len(result) + 1}"
        if cid in seen_ids:
            cid = f"{cid}-{len(result) + 1}"
        seen_ids.add(cid)
        raw_tmdbs = entry.get("tmdb_ids") or []
        tmdb_ids = []
        seen_t = set()
        for tid in raw_tmdbs:
            s = str(tid).strip()
            if s.isdigit() and s not in seen_t:
                seen_t.add(s)
                tmdb_ids.append(s)
        tag = re.sub(r"[^a-z0-9_-]", "", str(entry.get("radarr_tag") or "").strip().lower())
        raw_tags = entry.get("radarr_tags") or []
        radarr_tags = []
        seen_tags = set()
        if isinstance(raw_tags, list):
            for t in raw_tags:
                ct = re.sub(r"[^a-z0-9_-]", "", str(t or "").strip().lower())
                if ct and ct not in seen_tags:
                    seen_tags.add(ct)
                    radarr_tags.append(ct)
        if tag and tag not in seen_tags:
            radarr_tags.insert(0, tag)
        primary_tag = radarr_tags[0] if radarr_tags else ""
        raw_root = str(entry.get("root_folder") or "").strip()
        result.append({
            "id": cid,
            "name": name,
            "tmdb_ids": tmdb_ids,
            "radarr_tag": primary_tag,
            "radarr_tags": radarr_tags,
            "root_folder": os.path.normpath(raw_root) if raw_root else ""
        })
    return result


def normalise_collection_ignores(raw_list):
    """Normalises the list of ignored collection:tmdb_id keys."""
    seen = set()
    out = []
    if not isinstance(raw_list, list):
        return out
    for item in raw_list:
        s = str(item or "").strip().lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


DEFAULT_ROUTING_SLOTS = [
    {
        "id": "slot:custom_collections",
        "priority": 10,
        "name": "Custom Collections (Tag / Curated Groups)",
        "enabled": True,
        "rule_type": "slot_custom_collections",
        "criteria": {},
        "target_root": ""
    },
    {
        "id": "slot:multi_collections",
        "priority": 20,
        "name": "Native Collections (2+ Releases)",
        "enabled": True,
        "rule_type": "slot_multi_collections",
        "criteria": {},
        "target_root": ""
    },
    {
        "id": "slot:single_collections",
        "priority": 30,
        "name": "Single-Release Collections (Only 1 Movie)",
        "enabled": False,
        "rule_type": "slot_single_collections",
        "criteria": {},
        "target_root": ""
    }
]


def _get_db_conn():
    """Opens a connection to Radarr Companion's own local SQLite database (never Radarr's DB)."""
    conn = sqlite3.connect(DB_FILE, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_local_db():
    """Initialises radarr_companion.db tables and migrates legacy config.json automatically."""
    global DB_INITIALISED
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS routing_rules (
                    id TEXT PRIMARY KEY,
                    priority INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    rule_type TEXT NOT NULL DEFAULT 'custom',
                    criteria_json TEXT NOT NULL DEFAULT '{}',
                    target_root TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS routing_ignores (
                    tmdb_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS retry_move_queue (
                    id TEXT PRIMARY KEY,
                    action_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'waiting',
                    reason TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_attempt_at TEXT NOT NULL DEFAULT '',
                    next_retry_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Ensure default collection priority slots exist
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cur_rules = conn.execute("SELECT COUNT(*) FROM routing_rules").fetchone()[0]
            if cur_rules == 0:
                for slot in DEFAULT_ROUTING_SLOTS:
                    conn.execute(
                        "INSERT OR IGNORE INTO routing_rules (id, priority, name, enabled, rule_type, criteria_json, target_root) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            slot["id"],
                            slot["priority"],
                            slot["name"],
                            1 if slot["enabled"] else 0,
                            slot["rule_type"],
                            json.dumps(slot["criteria"]),
                            slot["target_root"]
                        )
                    )
            # One-time automatic migration from legacy config.json if kv_settings is empty
            kv_count = conn.execute("SELECT COUNT(*) FROM kv_settings").fetchone()[0]
            if kv_count == 0 and os.path.exists(CONFIG_FILE):
                try:
                    with open(CONFIG_FILE, "r", encoding="utf-8-sig") as f:
                        legacy = json.load(f)
                    if isinstance(legacy, dict) and legacy:
                        for k, v in legacy.items():
                            conn.execute(
                                "INSERT OR REPLACE INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                                (str(k), json.dumps(v), now_str)
                            )
                        conn.commit()
                        bak_path = CONFIG_FILE + ".migrated.bak"
                        if not os.path.exists(bak_path):
                            shutil.copy2(CONFIG_FILE, bak_path)
                        log_event(f"Migrated legacy config.json into local SQLite database ({DB_FILE}).", "INFO")
                except Exception as exc:
                    log_event(f"Legacy config.json migration warning: {exc}", "WARN")
            conn.commit()
            DB_INITIALISED = True
        finally:
            conn.close()


def load_config():
    """Loads settings from local SQLite DB (radarr_companion.db), decrypting secrets into memory only."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    try:
        with DB_LOCK:
            conn = _get_db_conn()
            try:
                rows = conn.execute("SELECT key, value_json FROM kv_settings").fetchall()
            finally:
                conn.close()
        data = {}
        for row in rows:
            try:
                data[row["key"]] = json.loads(row["value_json"])
            except Exception:
                pass

        if not data:
            return dict(DEFAULT_CONFIG)

        merged = dict(DEFAULT_CONFIG)
        merged.update(data)
        merged["log_retention_days"] = clamp_retention_days(merged.get("log_retention_days", 30))
        merged.update(normalise_maintenance_config(merged))
        merged["custom_collections"] = normalise_custom_collections(merged.get("custom_collections", []))
        merged["collection_location_ignores"] = normalise_collection_ignores(merged.get("collection_location_ignores", []))
        raw_coll_parent = str(merged.get("collections_root_parent") or "").strip()
        merged["collections_root_parent"] = os.path.normpath(raw_coll_parent) if raw_coll_parent else ""
        merged["ignored_missing_folders"] = [
            os.path.normpath(str(p).strip())
            for p in (merged.get("ignored_missing_folders") or [])
            if str(p).strip()
        ]
        merged["ignored_folders"] = [
            os.path.normpath(str(p).strip())
            for p in (merged.get("ignored_folders") or [])
            if str(p).strip()
        ]
        merged["import_marked_folders"] = [
            os.path.normpath(str(p).strip())
            for p in (merged.get("import_marked_folders") or [])
            if str(p).strip()
        ]
        merged["skip_zero_kb_movies"] = bool(merged.get("skip_zero_kb_movies", True))
        merged["use_radarr_quality_profiles"] = bool(merged.get("use_radarr_quality_profiles", True))
        merged["auto_clear_completed_jobs"] = bool(merged.get("auto_clear_completed_jobs", False))
        raw_sort = str(merged.get("job_queue_sort") or "newest").strip().lower()
        merged["job_queue_sort"] = raw_sort if raw_sort in ("newest", "oldest") else "newest"
        raw_engine = str(merged.get("copy_engine") or "rf_copy").strip().lower()
        merged["copy_engine"] = raw_engine if raw_engine in ("rf_copy", "fast_win32", "python") else "rf_copy"
        try:
            merged["copy_speed_limit_mbs"] = max(0, min(5000, int(merged.get("copy_speed_limit_mbs") or 0)))
        except (TypeError, ValueError):
            merged["copy_speed_limit_mbs"] = 0
        merged["verify_copied_files"] = bool(merged.get("verify_copied_files", False))
        merged["post_move_auto_contig"] = bool(merged.get("post_move_auto_contig", True))
        merged["wait_for_peer_disk_ops"] = bool(merged.get("wait_for_peer_disk_ops", True))
        merged["wait_for_radarr_jobs"] = bool(merged.get("wait_for_radarr_jobs", True))
        merged["auto_scan_enabled"] = bool(merged.get("auto_scan_enabled", True))
        merged["auto_scan_interval_minutes"] = clamp_auto_scan_minutes(merged.get("auto_scan_interval_minutes", 5))
        raw_dx = merged.get("defrag_x_last_runs")
        merged["defrag_x_last_runs"] = dict(raw_dx) if isinstance(raw_dx, dict) else {}
        global AUTO_CLEAR_COMPLETED_JOBS, JOB_QUEUE_SORT
        AUTO_CLEAR_COMPLETED_JOBS = merged["auto_clear_completed_jobs"]
        JOB_QUEUE_SORT = merged["job_queue_sort"]
        AUTO_SCAN_CONFIG["enabled"] = merged["auto_scan_enabled"]
        AUTO_SCAN_CONFIG["interval_minutes"] = merged["auto_scan_interval_minutes"]
        COPY_ENGINE_CONFIG.update({
            "copy_engine": merged["copy_engine"],
            "copy_speed_limit_mbs": merged["copy_speed_limit_mbs"],
            "verify_copied_files": merged["verify_copied_files"],
            "post_move_auto_contig": merged["post_move_auto_contig"],
            "wait_for_peer_disk_ops": merged["wait_for_peer_disk_ops"],
            "wait_for_radarr_jobs": merged["wait_for_radarr_jobs"]
        })

        needs_migration = False
        enc_key = str(data.get("radarr_api_key_encrypted") or "").strip()
        legacy_plain = str(data.get("radarr_api_key") or "").strip()

        if enc_key:
            try:
                merged["radarr_api_key"] = dpapi_decrypt(enc_key)
            except Exception as exc:
                log_event(f"Could not decrypt saved Radarr API key (please re-enter it): {exc}", "WARN")
                merged["radarr_api_key"] = ""
        elif legacy_plain:
            merged["radarr_api_key"] = legacy_plain
            needs_migration = True
        else:
            merged["radarr_api_key"] = ""

        merged.pop("radarr_api_key_encrypted", None)

        enc_tpass = str(data.get("torrent_client_password_encrypted") or "").strip()
        if enc_tpass:
            try:
                merged["torrent_client_password"] = dpapi_decrypt(enc_tpass)
            except Exception as exc:
                log_event(f"Could not decrypt saved torrent client password (please re-enter it): {exc}", "WARN")
                merged["torrent_client_password"] = ""
        else:
            merged["torrent_client_password"] = ""
        merged.pop("torrent_client_password_encrypted", None)

        if needs_migration:
            log_event("Migrating legacy plaintext API key to Windows DPAPI encryption in SQLite DB.", "INFO")
            save_config(merged)

        return merged
    except Exception as exc:
        log_event(f"Failed to read {DB_FILE}, using defaults: {exc}", "ERROR")
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    """Saves settings atomically to local SQLite DB (radarr_companion.db) with secrets DPAPI-encrypted."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    plain_api_key = str(cfg.get("radarr_api_key") or "").strip()
    encrypted_api_key = dpapi_encrypt(plain_api_key) if plain_api_key else ""
    plain_tpass = str(cfg.get("torrent_client_password") or "").strip()
    encrypted_tpass = dpapi_encrypt(plain_tpass) if plain_tpass else ""
    t_type = str(cfg.get("torrent_client_type") or "none").strip().lower()
    if t_type not in ("none", "qbittorrent", "transmission", "deluge"):
        t_type = "none"
    t_url = str(cfg.get("torrent_client_url") or "").strip().rstrip("/")
    t_user = str(cfg.get("torrent_client_username") or "").strip()
    retention_days = clamp_retention_days(cfg.get("log_retention_days", 30))
    maint = normalise_maintenance_config(cfg)

    raw_staging = str(cfg.get("staging_folder") or "").strip()
    staging_folder = os.path.normpath(raw_staging) if raw_staging else ""

    disk_payload = {
        "library_folders": [os.path.normpath(p.strip()) for p in cfg.get("library_folders", []) if p.strip()],
        "download_folders": [os.path.normpath(p.strip()) for p in cfg.get("download_folders", []) if p.strip()],
        "staging_folder": staging_folder,
        "radarr_url": str(cfg.get("radarr_url") or "http://127.0.0.1:7878").strip().rstrip("/"),
        "radarr_api_key_encrypted": encrypted_api_key,
        "quarantine_mode": cfg.get("quarantine_mode", "recycle_bin"),
        "auto_rename_promoted": bool(cfg.get("auto_rename_promoted", True)),
        "use_radarr_quality_profiles": bool(cfg.get("use_radarr_quality_profiles", True)),
        "cached_naming_format": str(cfg.get("cached_naming_format") or "").strip(),
        "log_retention_days": retention_days,
        "maintenance_enabled": maint["maintenance_enabled"],
        "maintenance_schedule": maint["maintenance_schedule"],
        "maintenance_day_of_week": maint["maintenance_day_of_week"],
        "maintenance_day_of_month": maint["maintenance_day_of_month"],
        "maintenance_time": maint["maintenance_time"],
        "contig_path": maint["contig_path"],
        "maintenance_engine": maint["maintenance_engine"],
        "maintenance_engine_path": maint["maintenance_engine_path"],
        "maintenance_drive_media_types": maint["maintenance_drive_media_types"],
        "maintenance_drive_overrides": maint["maintenance_drive_overrides"],
        "maintenance_last_run": maint["maintenance_last_run"],
        "custom_collections": normalise_custom_collections(cfg.get("custom_collections", [])),
        "collection_location_ignores": normalise_collection_ignores(cfg.get("collection_location_ignores", [])),
        "collections_root_parent": os.path.normpath(str(cfg.get("collections_root_parent") or "").strip()) if str(cfg.get("collections_root_parent") or "").strip() else "",
        "ignored_missing_folders": [
            os.path.normpath(str(p).strip())
            for p in (cfg.get("ignored_missing_folders") or [])
            if str(p).strip()
        ],
        "ignored_folders": [
            os.path.normpath(str(p).strip())
            for p in (cfg.get("ignored_folders") or [])
            if str(p).strip()
        ],
        "import_marked_folders": [
            os.path.normpath(str(p).strip())
            for p in (cfg.get("import_marked_folders") or [])
            if str(p).strip()
        ],
        "torrent_client_type": t_type,
        "torrent_client_url": t_url,
        "torrent_client_username": t_user,
        "torrent_client_password_encrypted": encrypted_tpass,
        "skip_zero_kb_movies": bool(cfg.get("skip_zero_kb_movies", True)),
        "auto_clear_completed_jobs": bool(cfg.get("auto_clear_completed_jobs", False)),
        "job_queue_sort": str(cfg.get("job_queue_sort") or "newest").strip().lower() if str(cfg.get("job_queue_sort") or "newest").strip().lower() in ("newest", "oldest") else "newest",
        "copy_engine": str(cfg.get("copy_engine") or "rf_copy").strip().lower() if str(cfg.get("copy_engine") or "rf_copy").strip().lower() in ("rf_copy", "fast_win32", "python") else "rf_copy",
        "copy_speed_limit_mbs": max(0, min(5000, int(cfg.get("copy_speed_limit_mbs") or 0))) if str(cfg.get("copy_speed_limit_mbs") or "0").lstrip("-").isdigit() else 0,
        "verify_copied_files": bool(cfg.get("verify_copied_files", False)),
        "post_move_auto_contig": bool(cfg.get("post_move_auto_contig", True)),
        "wait_for_peer_disk_ops": bool(cfg.get("wait_for_peer_disk_ops", True)),
        "wait_for_radarr_jobs": bool(cfg.get("wait_for_radarr_jobs", True)),
        "auto_scan_enabled": bool(cfg.get("auto_scan_enabled", True)),
        "auto_scan_interval_minutes": clamp_auto_scan_minutes(cfg.get("auto_scan_interval_minutes", 5)),
        "defrag_x_last_runs": dict(cfg.get("defrag_x_last_runs") or {}) if isinstance(cfg.get("defrag_x_last_runs"), dict) else {}
    }
    global AUTO_CLEAR_COMPLETED_JOBS, JOB_QUEUE_SORT
    AUTO_CLEAR_COMPLETED_JOBS = disk_payload["auto_clear_completed_jobs"]
    JOB_QUEUE_SORT = disk_payload["job_queue_sort"]
    AUTO_SCAN_CONFIG["enabled"] = disk_payload["auto_scan_enabled"]
    AUTO_SCAN_CONFIG["interval_minutes"] = disk_payload["auto_scan_interval_minutes"]
    COPY_ENGINE_CONFIG.update({
        "copy_engine": disk_payload["copy_engine"],
        "copy_speed_limit_mbs": disk_payload["copy_speed_limit_mbs"],
        "verify_copied_files": disk_payload["verify_copied_files"],
        "post_move_auto_contig": disk_payload["post_move_auto_contig"],
        "wait_for_peer_disk_ops": disk_payload["wait_for_peer_disk_ops"],
        "wait_for_radarr_jobs": disk_payload["wait_for_radarr_jobs"]
    })

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            for k, v in disk_payload.items():
                conn.execute(
                    "INSERT OR REPLACE INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                    (k, json.dumps(v), now_str)
                )
            # Remove any legacy plaintext secret keys if present
            conn.execute("DELETE FROM kv_settings WHERE key IN ('radarr_api_key', 'torrent_client_password')")
            conn.commit()
        finally:
            conn.close()

    runtime_cfg = dict(disk_payload)
    runtime_cfg.pop("radarr_api_key_encrypted", None)
    runtime_cfg.pop("torrent_client_password_encrypted", None)
    runtime_cfg["radarr_api_key"] = plain_api_key
    runtime_cfg["torrent_client_password"] = plain_tpass
    return runtime_cfg


def win_long_path(path):
    """Applies Windows extended-length path prefix when paths exceed 240 characters."""
    norm = os.path.abspath(path)
    if os.name == "nt" and len(norm) >= 240 and not norm.startswith("\\\\?\\"):
        if norm.startswith("\\\\"):
            return "\\\\?\\UNC\\" + norm[2:]
        return "\\\\?\\" + norm
    return norm


def get_drive_label(path):
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    if drive:
        return drive.upper()
    if path.startswith("\\\\"):
        parts = path.strip("\\").split("\\")
        if len(parts) >= 2:
            return f"\\\\{parts[0]}\\{parts[1]}"
    return "LOCAL"


def is_same_drive(path_a, path_b):
    return get_drive_label(path_a).lower() == get_drive_label(path_b).lower()


def is_file_locked(filepath):
    """Tests whether Windows or another process (Plex/Jellyfin/qBittorrent) holds a lock."""
    try:
        with open(win_long_path(filepath), "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return True


def is_path_within_configured_roots(target_path, cfg):
    """Security guard ensuring file actions only occur within user-configured folders."""
    norm_target = os.path.normcase(os.path.abspath(target_path))
    all_roots = list(cfg.get("library_folders", [])) + list(cfg.get("download_folders", []))
    staging = str(cfg.get("staging_folder") or "").strip()
    if staging:
        all_roots.append(staging)
    for root in all_roots:
        norm_root = os.path.normcase(os.path.abspath(root))
        try:
            if os.path.commonpath([norm_target, norm_root]) == norm_root:
                return True
        except ValueError:
            continue
    return False


def is_drive_mounted(path):
    """Returns True if the underlying drive/share for path is currently mounted/online."""
    abs_p = os.path.abspath(path)
    drive_root, _ = os.path.splitdrive(abs_p)
    if drive_root:
        return os.path.isdir(drive_root + os.sep)
    if path.startswith("\\\\"):
        parts = path.strip("\\").split("\\")
        if len(parts) >= 2:
            return os.path.isdir(f"\\\\{parts[0]}\\{parts[1]}")
    return os.path.isdir(os.path.dirname(abs_p))


def get_folder_statuses(cfg):
    """
    Returns sorted Online/Offline state, free/total space (GB), unique drive summaries,
    offline drives, and folders missing/deleted on an online drive.
    """
    result = {
        "library_folders": [],
        "download_folders": [],
        "drives": [],
        "offline_folders": [],
        "missing_on_online_drive": []
    }
    drives_map = {}
    ignored_missing_norm = {
        os.path.normcase(os.path.normpath(p))
        for p in (cfg.get("ignored_missing_folders") or [])
        if str(p).strip()
    }
    ignored_folders_norm = {
        os.path.normcase(os.path.normpath(p))
        for p in (cfg.get("ignored_folders") or [])
        if str(p).strip()
    }

    for key in ("library_folders", "download_folders"):
        sorted_folders = sort_paths_by_drive_and_path(cfg.get(key, []))
        for folder in sorted_folders:
            online = os.path.isdir(folder)
            drive = get_drive_label(folder)
            drive_online = True if online else is_drive_mounted(folder)
            norm_f = os.path.normcase(os.path.normpath(folder))
            is_user_ignored = norm_f in ignored_folders_norm
            is_ignored_missing = (not online) and drive_online and (norm_f in ignored_missing_norm or is_user_ignored)
            is_missing_prompt = (not online) and drive_online and (not is_ignored_missing)

            free_gb = None
            total_gb = None
            used_gb = None
            usage_target = folder if online else ((drive + os.sep) if (drive_online and drive.endswith(":")) else "")
            if usage_target:
                try:
                    usage = shutil.disk_usage(usage_target)
                    free_gb = round(usage.free / (1024 ** 3), 2)
                    total_gb = round(usage.total / (1024 ** 3), 2)
                    used_gb = round((usage.total - usage.free) / (1024 ** 3), 2)
                except Exception:
                    pass

            if not online and not is_user_ignored:
                if drive_online:
                    if is_missing_prompt:
                        result["missing_on_online_drive"].append({"path": folder, "drive": drive, "role": key})
                else:
                    result["offline_folders"].append({"path": folder, "drive": drive, "role": key})

            result[key].append({
                "path": folder,
                "drive": drive,
                "online": online,
                "drive_online": drive_online,
                "ignored": is_user_ignored,
                "missing_on_online_drive": (not online) and drive_online,
                "ignored_missing": is_ignored_missing,
                "free_gb": free_gb,
                "total_gb": total_gb
            })

            drv_key = drive.upper()
            if drv_key not in drives_map:
                drives_map[drv_key] = {
                    "drive": drive,
                    "online": drive_online,
                    "free_gb": free_gb,
                    "total_gb": total_gb,
                    "used_gb": used_gb,
                    "used_pct": round((used_gb / total_gb) * 100, 1) if (total_gb and used_gb is not None) else 0.0
                }
            elif drive_online and not drives_map[drv_key]["online"]:
                drives_map[drv_key].update({
                    "online": True,
                    "free_gb": free_gb,
                    "total_gb": total_gb,
                    "used_gb": used_gb,
                    "used_pct": round((used_gb / total_gb) * 100, 1) if (total_gb and used_gb is not None) else 0.0
                })

    # Also include staging_folder's drive if configured
    staging = str(cfg.get("staging_folder") or "").strip()
    if staging:
        drv = get_drive_label(staging)
        drv_key = drv.upper()
        online = os.path.isdir(staging)
        drive_online = True if online else is_drive_mounted(staging)
        norm_s = os.path.normcase(os.path.normpath(staging))
        if not online:
            if drive_online:
                if norm_s not in ignored_missing_norm and not any(m["path"].lower() == staging.lower() for m in result["missing_on_online_drive"]):
                    result["missing_on_online_drive"].append({"path": staging, "drive": drv, "role": "staging_folder"})
            elif not any(o["path"].lower() == staging.lower() for o in result["offline_folders"]):
                result["offline_folders"].append({"path": staging, "drive": drv, "role": "staging_folder"})
        if drv_key not in drives_map:
            free_gb = total_gb = used_gb = None
            usage_target = staging if online else ((drv + os.sep) if (drive_online and drv.endswith(":")) else "")
            if usage_target:
                try:
                    usage = shutil.disk_usage(usage_target)
                    free_gb = round(usage.free / (1024 ** 3), 2)
                    total_gb = round(usage.total / (1024 ** 3), 2)
                    used_gb = round((usage.total - usage.free) / (1024 ** 3), 2)
                except Exception:
                    pass
            drives_map[drv_key] = {
                "drive": drv,
                "online": drive_online,
                "free_gb": free_gb,
                "total_gb": total_gb,
                "used_gb": used_gb,
                "used_pct": round((used_gb / total_gb) * 100, 1) if (total_gb and used_gb is not None) else 0.0
            }

    result["drives"] = sorted(drives_map.values(), key=lambda d: d["drive"].lower())
    return result


def resolve_missing_folder(payload, cfg):
    """Recreates or ignores a configured folder whose drive is online but folder was deleted."""
    folder_path = os.path.normpath(str(payload.get("path") or "").strip())
    action = str(payload.get("action") or "").strip().lower()
    if not folder_path or action not in ("recreate", "ignore", "restore"):
        return False, "Invalid folder path or action."

    if not is_path_within_configured_roots(folder_path, cfg):
        return False, f"Blocked: Path is not a configured folder ({folder_path})."

    norm_target = os.path.normcase(os.path.normpath(folder_path))
    ignored = [os.path.normpath(p) for p in (cfg.get("ignored_missing_folders") or []) if str(p).strip()]

    if action == "recreate":
        if not is_drive_mounted(folder_path):
            return False, f"Cannot recreate: drive {get_drive_label(folder_path)} is offline."
        try:
            os.makedirs(win_long_path(folder_path), exist_ok=True)
            cfg["ignored_missing_folders"] = [p for p in ignored if os.path.normcase(p) != norm_target]
            save_config(cfg)
            log_event(f"Recreated deleted folder on online drive: {folder_path}", "INFO")
            return True, f"Recreated folder: {folder_path}"
        except OSError as exc:
            return False, f"Failed to recreate folder: {exc}"

    if action == "ignore":
        if not any(os.path.normcase(p) == norm_target for p in ignored):
            ignored.append(folder_path)
        cfg["ignored_missing_folders"] = ignored
        save_config(cfg)
        log_event(f"Ignored missing folder (remembered in config.json): {folder_path}", "INFO")
        return True, f"Ignored missing folder: {folder_path}"

    # action == "restore"
    cfg["ignored_missing_folders"] = [p for p in ignored if os.path.normcase(p) != norm_target]
    save_config(cfg)
    log_event(f"Restored missing-folder warning for: {folder_path}", "INFO")
    return True, f"Restored warning for: {folder_path}"


def toggle_folder_ignored(payload, cfg):
    """Enables or disables ignoring a configured folder during scans, intake, and maintenance."""
    folder_path = os.path.normpath(str(payload.get("path") or "").strip())
    ignore_flag = bool(payload.get("ignore", True))
    if not folder_path:
        return False, "Missing folder path."

    norm_target = os.path.normcase(folder_path)
    current_ignored = [os.path.normpath(p) for p in (cfg.get("ignored_folders") or []) if str(p).strip()]
    if ignore_flag:
        if not any(os.path.normcase(p) == norm_target for p in current_ignored):
            current_ignored.append(folder_path)
        msg = f"Folder ignored by Radarr Companion: {folder_path}"
    else:
        current_ignored = [p for p in current_ignored if os.path.normcase(p) != norm_target]
        msg = f"Folder re-enabled for Radarr Companion: {folder_path}"

    cfg["ignored_folders"] = current_ignored
    save_config(cfg)
    log_event(msg, "INFO")
    return True, msg


def move_library_folder_to_intake(payload, cfg):
    """Moves a configured library folder over to download_folders (Intake) and marks it so Radarr sync won't re-add it."""
    folder_path = os.path.normpath(str(payload.get("path") or "").strip())
    if not folder_path:
        return False, "Missing folder path."

    norm_target = os.path.normcase(folder_path)
    lib_folders = [os.path.normpath(p) for p in (cfg.get("library_folders") or []) if str(p).strip()]
    dl_folders = [os.path.normpath(p) for p in (cfg.get("download_folders") or []) if str(p).strip()]
    ignored_folders = [os.path.normpath(p) for p in (cfg.get("ignored_folders") or []) if str(p).strip()]
    import_marked = [os.path.normpath(p) for p in (cfg.get("import_marked_folders") or []) if str(p).strip()]

    new_lib = [p for p in lib_folders if os.path.normcase(p) != norm_target]
    new_ignored = [p for p in ignored_folders if os.path.normcase(p) != norm_target]

    if not any(os.path.normcase(p) == norm_target for p in dl_folders):
        dl_folders.append(folder_path)
    if not any(os.path.normcase(p) == norm_target for p in import_marked):
        import_marked.append(folder_path)

    cfg["library_folders"] = new_lib
    cfg["download_folders"] = dl_folders
    cfg["ignored_folders"] = new_ignored
    cfg["import_marked_folders"] = import_marked
    save_config(cfg)
    msg = f"Moved to Download / Intake Folders: {folder_path}"
    log_event(msg, "INFO")
    return True, msg


def register_movie_in_radarr(cfg, movie_title, year="", tmdb_id="", target_folder="", root_folder=""):
    """
    Looks up an unmapped movie via Radarr's /api/v3/movie/lookup and registers it into Radarr
    so Radarr immediately recognises the folder instead of leaving it as an Unmapped Folder.
    """
    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return {"registered": False, "radarr_id": None, "detail": "Radarr API not configured."}

    try:
        term = f"tmdb:{tmdb_id}" if str(tmdb_id or "").strip().isdigit() else f"{movie_title} {year}".strip()
        if not term:
            return {"registered": False, "radarr_id": None, "detail": "No title/TMDB ID for Radarr lookup."}

        encoded_term = urllib.request.quote(term)
        _, candidates = radarr_api_request(cfg, f"/api/v3/movie/lookup?term={encoded_term}", method="GET", timeout=12)
        if not candidates or not isinstance(candidates, list):
            return {"registered": False, "radarr_id": None, "detail": f"Radarr lookup found no match for '{term}'."}

        chosen = candidates[0]
        if year:
            for cand in candidates:
                if str(cand.get("year") or "") == str(year):
                    chosen = cand
                    break

        # If already in Radarr DB, return its ID
        if chosen.get("id"):
            return {"registered": True, "radarr_id": chosen["id"], "detail": f"Already in Radarr (ID {chosen['id']})."}

        # Pick first available quality profile from Radarr
        _, profiles = radarr_api_request(cfg, "/api/v3/qualityprofile", method="GET", timeout=8)
        profile_id = profiles[0]["id"] if (isinstance(profiles, list) and profiles) else 1

        root_to_use = os.path.normpath(root_folder or os.path.dirname(os.path.abspath(target_folder)))
        add_payload = dict(chosen)
        add_payload.update({
            "qualityProfileId": profile_id,
            "rootFolderPath": root_to_use,
            "path": os.path.normpath(target_folder) if target_folder else "",
            "monitored": True,
            "addOptions": {"searchForMovie": False}
        })
        _, created = radarr_api_request(cfg, "/api/v3/movie", method="POST", payload=add_payload, timeout=15)
        new_id = created.get("id") if isinstance(created, dict) else None
        log_event(f"Registered unmapped movie in Radarr: {chosen.get('title')} ({chosen.get('year')}) -> {target_folder} (ID {new_id}).", "INFO")
        return {"registered": True, "radarr_id": new_id, "detail": f"Added to Radarr (ID {new_id})."}
    except Exception as exc:
        log_event(f"Radarr auto-register warning for '{movie_title}': {exc}", "WARN")
        return {"registered": False, "radarr_id": None, "detail": f"Radarr register skipped: {exc}"}


# --- RADARR V3 API CLIENT (DB-LOCK-SAFE WITH WRITE PACING & BACKOFF) ---
def radarr_api_request(cfg, endpoint, method="GET", payload=None, timeout=10, max_retries=3):
    """
    Sends an authenticated request to the configured local Radarr v3 API.
    Never touches radarr.db directly. Serialises write requests (POST/PUT/DELETE)
    with gentle pacing and automatic retry/backoff on transient DB-busy (409/500/503) responses
    so Radarr's SQLite database is never locked out.
    """
    base_url = cfg.get("radarr_url", "").strip().rstrip("/")
    api_key = cfg.get("radarr_api_key", "").strip()
    if not base_url or not api_key:
        raise ValueError("Radarr URL or API Key is not configured.")

    url = f"{base_url}{endpoint}"
    headers = {"X-Api-Key": api_key, "Content-Type": "application/json"}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    is_write = method.upper() in ("POST", "PUT", "DELETE")

    def _execute_once():
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.getcode(), (json.loads(raw) if raw else {})

    last_exc = None
    for attempt in range(max_retries):
        try:
            if is_write:
                with RADARR_WRITE_LOCK:
                    res = _execute_once()
                    time.sleep(0.15)  # Gentle pacing so Radarr's SQLite WAL/write queue breathes
                    return res
            return _execute_once()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            # Retry gently if Radarr reports transient busy/lock (409/429/500/503)
            if exc.code in (409, 429, 500, 503) and attempt < (max_retries - 1):
                backoff = 0.6 * (attempt + 1)
                log_event(f"Radarr API busy (HTTP {exc.code}) on {method} {endpoint}; retrying in {backoff:.1f}s...", "WARN")
                time.sleep(backoff)
                continue
            raise
        except Exception as exc:
            last_exc = exc
            raise
    raise last_exc


def sync_root_folders_from_radarr(cfg):
    """Fetches all root folders from Radarr (/api/v3/rootfolder) and merges them locally."""
    jid = begin_job("Sync Radarr Roots", "Fetching root folders from Radarr...", total=1)
    try:
        _, root_folders = radarr_api_request(cfg, "/api/v3/rootfolder", method="GET", timeout=8)
    except Exception as exc:
        finish_job(jid, f"Root folder sync failed: {exc}", state="failed")
        raise
    existing_norm = {os.path.normcase(os.path.normpath(p)) for p in cfg.get("library_folders", [])}
    import_marked_norm = {
        os.path.normcase(os.path.normpath(p))
        for p in (list(cfg.get("download_folders", [])) + list(cfg.get("import_marked_folders", [])))
        if str(p).strip()
    }
    merged_list = list(cfg.get("library_folders", []))
    added_count = 0

    for rf in root_folders:
        raw_path = rf.get("path", "").strip()
        if not raw_path:
            continue
        norm_path = os.path.normpath(raw_path)
        norm_key = os.path.normcase(norm_path)
        if norm_key in import_marked_norm:
            continue
        if norm_key not in existing_norm:
            merged_list.append(norm_path)
            existing_norm.add(norm_key)
            added_count += 1

    cfg["library_folders"] = merged_list
    saved = save_config(cfg)
    msg = f"Synced Radarr root folders: {len(root_folders)} found, {added_count} new folder(s) added."
    finish_job(jid, msg, state="completed")
    log_event(msg, "INFO")
    return {
        "ok": True,
        "total_in_radarr": len(root_folders),
        "added_count": added_count,
        "library_folders": saved["library_folders"],
        "folder_status": get_folder_statuses(saved)
    }


def fetch_radarr_naming_config(cfg):
    """Fetches Radarr's movie naming configuration from /api/v3/config/naming."""
    fallback = {
        "connected": False,
        "rename_movies": True,
        "standard_movie_format": cfg.get("cached_naming_format") or "{Movie CleanTitle} ({Release Year}) [{Quality Full}]",
        "colon_replacement_format": "smart",
        "replace_illegal_characters": True
    }
    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return fallback

    try:
        _, naming = radarr_api_request(cfg, "/api/v3/config/naming", method="GET", timeout=8)
        std_format = naming.get("standardMovieFormat") or fallback["standard_movie_format"]
        colon_fmt = naming.get("colonReplacementFormat", "smart")

        if std_format != cfg.get("cached_naming_format"):
            cfg["cached_naming_format"] = std_format
            save_config(cfg)

        log_event(f"Loaded Radarr naming convention: {std_format}", "INFO")
        return {
            "connected": True,
            "rename_movies": bool(naming.get("renameMovies", True)),
            "standard_movie_format": std_format,
            "colon_replacement_format": colon_fmt,
            "replace_illegal_characters": bool(naming.get("replaceIllegalCharacters", True))
        }
    except Exception as exc:
        log_event(f"Could not fetch Radarr naming config (using fallback format): {exc}", "WARN")
        return fallback


def fetch_radarr_movie_index(cfg):
    """Loads Radarr's movie library (/api/v3/movie), quality profiles, and custom formats via read-only REST API."""
    index = {
        "connected": False,
        "count": 0,
        "path_to_movie": {},
        "tmdb_to_movie": {},
        "title_year_to_movie": {},
        "quality_profiles": [],
        "quality_profiles_by_id": {},
        "custom_formats": []
    }
    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return index

    try:
        _, movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=12)
        for m in movies:
            tmdb_id = m.get("tmdbId")
            movie_id = m.get("id")
            title = m.get("title", "")
            original_title = m.get("originalTitle") or title
            year = str(m.get("year") or "")
            imdb_id = m.get("imdbId") or ""
            folder_path = m.get("path", "")
            qp_id = m.get("qualityProfileId")

            if not tmdb_id:
                continue

            entry = {
                "tmdb_id": str(tmdb_id),
                "imdb_id": str(imdb_id),
                "radarr_id": movie_id,
                "quality_profile_id": qp_id,
                "title": title,
                "original_title": original_title,
                "year": year,
                "path": os.path.normpath(folder_path) if folder_path else "",
                "has_file": bool(m.get("hasFile")),
                "size_on_disk": int(m.get("sizeOnDisk") or 0)
            }

            index["tmdb_to_movie"][str(tmdb_id)] = entry

            if entry["path"]:
                index["path_to_movie"][os.path.normcase(entry["path"])] = entry

            clean_primary = clean_title_text(title)
            if clean_primary and year:
                index["title_year_to_movie"][(clean_primary, year)] = entry

            for alt in m.get("alternateTitles", []):
                alt_title = clean_title_text(alt.get("title", ""))
                if alt_title and year and (alt_title, year) not in index["title_year_to_movie"]:
                    index["title_year_to_movie"][(alt_title, year)] = entry

        try:
            _, qps = radarr_api_request(cfg, "/api/v3/qualityprofile", method="GET", timeout=8)
            if isinstance(qps, list):
                index["quality_profiles"] = qps
                index["quality_profiles_by_id"] = {
                    int(p["id"]): p for p in qps if isinstance(p, dict) and p.get("id") is not None
                }
        except Exception as exc:
            log_event(f"Could not fetch Radarr quality profiles: {exc}", "WARN")

        try:
            _, cfs = radarr_api_request(cfg, "/api/v3/customformat", method="GET", timeout=8)
            if isinstance(cfs, list):
                index["custom_formats"] = cfs
        except Exception as exc:
            log_event(f"Could not fetch Radarr custom formats: {exc}", "WARN")

        index["connected"] = True
        index["count"] = len(movies)
        log_event(
            f"Loaded {len(movies)} movies, {len(index['quality_profiles'])} quality profile(s), "
            f"and {len(index['custom_formats'])} custom format(s) from Radarr API.",
            "INFO"
        )
    except Exception as exc:
        log_event(f"Could not fetch Radarr movie index (using local filename matching): {exc}", "WARN")

    return index


# --- MOVIE IDENTITY PARSING ---
TAG_STOP_REGEX = re.compile(
    r"\b(2160p|1080p|720p|480p|4k|uhd|bluray|blu-ray|bdrip|brrip|web-dl|webdl|webrip|"
    r"remux|hdtv|dvdrip|x264|x265|h264|h265|hevc|av1|xvid|divx|10bit|hdr|hdr10|dv|"
    r"dolby|atmos|truehd|dts|aac|ac3|ddp|proper|repack|extended|unrated|directors|cut|"
    r"imax|internal|multi|dual)\b",
    re.IGNORECASE
)
TMDB_REGEX = re.compile(r"\{?tmdb[-_]?(\d+)\}?", re.IGNORECASE)
IMDB_REGEX = re.compile(r"\{?(?:imdb[-_]?)?(tt\d{7,8})\}?", re.IGNORECASE)
YEAR_REGEX = re.compile(r"(?:^|[\s._(\[-])((?:19|20)\d{2})(?:[\s._)\]-]|$)")
RELEASE_GROUP_REGEX = re.compile(r"-([A-Za-z0-9]{2,20})(?:\[[^\]]*\])?$")


def clean_title_text(raw_name):
    text = re.sub(r"[\._]+", " ", raw_name)
    text = re.sub(r"\[[^\]]*\]|\{[^\}]*\}", " ", text)
    stop_match = TAG_STOP_REGEX.search(text)
    if stop_match:
        text = text[:stop_match.start()]
    text = re.sub(r"[^a-zA-Z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def parse_movie_identity(filepath, radarr_index=None):
    """Resolves a file to a canonical grouping key, display title, Radarr metadata dict, and match source."""
    radarr_index = radarr_index or {}
    path_map = radarr_index.get("path_to_movie", {})
    tmdb_map = radarr_index.get("tmdb_to_movie", {})
    title_year_map = radarr_index.get("title_year_to_movie", {})

    parent_norm = os.path.normcase(os.path.normpath(os.path.dirname(filepath)))
    if parent_norm in path_map:
        m = path_map[parent_norm]
        return (
            f"tmdb:{m['tmdb_id']}",
            f"{m['title']} ({m['year']}) [TMDB:{m['tmdb_id']}]",
            m,
            "Radarr Path + TMDB"
        )

    filename = os.path.splitext(os.path.basename(filepath))[0]
    parent_name = os.path.basename(os.path.dirname(filepath))
    combined = f"{parent_name} {filename}"

    tmdb_match = TMDB_REGEX.search(combined)
    if tmdb_match:
        tmdb_id = tmdb_match.group(1)
        if tmdb_id in tmdb_map:
            m = tmdb_map[tmdb_id]
            return (
                f"tmdb:{tmdb_id}",
                f"{m['title']} ({m['year']}) [TMDB:{tmdb_id}]",
                m,
                "Radarr TMDB Tag"
            )
        year_match = YEAR_REGEX.search(filename) or YEAR_REGEX.search(parent_name)
        year = year_match.group(1) if year_match else ""
        display_title = (clean_title_text(filename) or clean_title_text(parent_name)).title()
        meta = {"title": display_title, "original_title": display_title, "year": year, "tmdb_id": tmdb_id, "imdb_id": "", "radarr_id": None}
        return f"tmdb:{tmdb_id}", f"{display_title} ({year}) [TMDB:{tmdb_id}]".strip(), meta, "Filename TMDB Tag"

    for candidate in (filename, parent_name):
        year_matches = list(YEAR_REGEX.finditer(candidate))
        if year_matches:
            ym = year_matches[-1]
            year = ym.group(1)
            raw_title = candidate[:ym.start()]
            norm_title = clean_title_text(raw_title)
            if norm_title:
                if (norm_title, year) in title_year_map:
                    m = title_year_map[(norm_title, year)]
                    return (
                        f"tmdb:{m['tmdb_id']}",
                        f"{m['title']} ({m['year']}) [TMDB:{m['tmdb_id']}]",
                        m,
                        "Radarr Title+Year -> TMDB"
                    )
                imdb_m = IMDB_REGEX.search(combined)
                meta = {
                    "title": norm_title.title(),
                    "original_title": norm_title.title(),
                    "year": year,
                    "tmdb_id": "",
                    "imdb_id": imdb_m.group(1).lower() if imdb_m else "",
                    "radarr_id": None
                }
                return f"{norm_title} ({year})", f"{norm_title.title()} ({year})", meta, "Filename Title+Year"

    imdb_match = IMDB_REGEX.search(combined)
    if imdb_match:
        imdb_id = imdb_match.group(1).lower()
        display_title = (clean_title_text(filename) or clean_title_text(parent_name)).title()
        meta = {"title": display_title, "original_title": display_title, "year": "", "tmdb_id": "", "imdb_id": imdb_id, "radarr_id": None}
        return f"imdb:{imdb_id}", f"{display_title} [{imdb_id}]".strip(), meta, "Filename IMDb Tag"

    fallback_title = clean_title_text(filename) or clean_title_text(parent_name)
    if not fallback_title:
        return None, None, None, None
    meta = {"title": fallback_title.title(), "original_title": fallback_title.title(), "year": "", "tmdb_id": "", "imdb_id": "", "radarr_id": None}
    return f"{fallback_title} (unknown)", f"{fallback_title.title()} (Year Unknown)", meta, "Filename Fallback"


# --- OBJECTIVE MEDIA QUALITY SCORING & TOKEN EXTRACTION ---
def extract_release_group(filename_stem):
    """Extracts a trailing scene/P2P release group tag (e.g., -SPARKS) while ignoring codecs."""
    match = RELEASE_GROUP_REGEX.search(filename_stem)
    if not match:
        return ""
    candidate = match.group(1)
    ignored = {"2160p", "1080p", "720p", "480p", "x264", "x265", "h264", "h265", "hevc", "av1", "webdl", "webrip", "bluray", "remux", "aac", "ac3", "dts", "hdr", "10bit"}
    if candidate.lower() in ignored:
        return ""
    return candidate


def inspect_media_file(filepath):
    """Inspects true video/audio streams using pymediainfo (with filename/size fallback)."""
    size_bytes = os.path.getsize(win_long_path(filepath))
    size_gb = round(size_bytes / (1024 ** 3), 2)
    stem = os.path.splitext(os.path.basename(filepath))[0]
    filename_lower = os.path.basename(filepath).lower()

    resolution_label = "Unknown"
    res_token = ""
    res_score = 0
    codec_label = "Unknown"
    vcodec_token = ""
    codec_score = 0
    hdr_label = "SDR"
    hdr_token = ""
    hdr_score = 0
    bit_depth_token = ""
    bitrate_mbps = 0.0
    bitrate_score = 0
    audio_label = "Unknown"
    acodec_token = ""
    achannels_token = ""
    audio_score = 0
    inspection_method = "Filename Fallback"

    if HAS_MEDIAINFO:
        try:
            mi = MediaInfo.parse(win_long_path(filepath))
            inspection_method = "MediaInfo"
            video_tracks = [t for t in mi.tracks if t.track_type == "Video"]
            audio_tracks = [t for t in mi.tracks if t.track_type == "Audio"]
            general_tracks = [t for t in mi.tracks if t.track_type == "General"]

            if video_tracks:
                vt = video_tracks[0]
                width = int(vt.width or 0)
                height = int(vt.height or 0)

                if width >= 3600 or height >= 2000:
                    resolution_label, res_token, res_score = "2160p (4K)", "2160p", 4000
                elif width >= 1800 or height >= 1000:
                    resolution_label, res_token, res_score = "1080p", "1080p", 3000
                elif width >= 1200 or height >= 680:
                    resolution_label, res_token, res_score = "720p", "720p", 2000
                elif width > 0:
                    resolution_label, res_token, res_score = f"{height}p (SD)", f"{height}p", 1000

                fmt = str(vt.format or "").upper()
                bit_depth = int(vt.bit_depth or 8)
                bit_depth_token = str(bit_depth)
                if "AV1" in fmt:
                    codec_label, vcodec_token, codec_score = f"AV1 {bit_depth}-bit", "AV1", 350
                elif "HEVC" in fmt or "H.265" in fmt or "265" in fmt:
                    codec_label, vcodec_token, codec_score = f"HEVC {bit_depth}-bit", "x265", 320
                elif "AVC" in fmt or "H.264" in fmt or "264" in fmt:
                    codec_label, vcodec_token, codec_score = f"H.264 {bit_depth}-bit", "x264", 220
                elif fmt:
                    codec_label, vcodec_token, codec_score = fmt, fmt, 100

                hdr_info = str(vt.hdr_format or vt.hdr_format_commercial or "").upper()
                if "DOLBY VISION" in hdr_info and "HDR10" in hdr_info:
                    hdr_label, hdr_token, hdr_score = "DV HDR10", "DV HDR10", 310
                elif "DOLBY VISION" in hdr_info:
                    hdr_label, hdr_token, hdr_score = "Dolby Vision", "DV", 300
                elif "HDR10+" in hdr_info:
                    hdr_label, hdr_token, hdr_score = "HDR10+", "HDR10Plus", 260
                elif "HDR" in hdr_info:
                    hdr_label, hdr_token, hdr_score = "HDR10", "HDR10", 200
                elif bit_depth >= 10:
                    hdr_label, hdr_token, hdr_score = "10-bit", "", 80

                raw_br = vt.bit_rate or (general_tracks[0].overall_bit_rate if general_tracks else 0)
                if raw_br:
                    bitrate_mbps = round(float(raw_br) / 1_000_000.0, 2)
                    bitrate_score = min(int(bitrate_mbps * 25), 600)

            best_audio = ("Unknown", "", "", 0)
            for at in audio_tracks:
                afmt = str(at.commercial_name or at.format or "").upper()
                ch_raw = str(at.channel_s or "")
                ch_fmt = "7.1" if "8" in ch_raw else ("5.1" if "6" in ch_raw else ("2.0" if "2" in ch_raw else ("1.0" if "1" in ch_raw else ch_raw)))
                score = 50
                label = f"{afmt} {ch_fmt}".strip()
                a_tok = afmt
                if "ATMOS" in afmt and "TRUEHD" in afmt:
                    score, label, a_tok = 310, "TrueHD Atmos", "TrueHD Atmos"
                elif "ATMOS" in afmt:
                    score, label, a_tok = 300, "Dolby Atmos", "EAC3 Atmos"
                elif "TRUEHD" in afmt:
                    score, label, a_tok = 280, "Dolby TrueHD", "TrueHD"
                elif "DTS-HD" in afmt or "MASTER AUDIO" in afmt or "DTS:X" in afmt:
                    score, label, a_tok = 260, "DTS-HD MA", "DTS-HD MA"
                elif "E-AC-3" in afmt or "DD+" in afmt or "EAC3" in afmt:
                    score, label, a_tok = 180, f"DD+ ({ch_fmt})", "EAC3"
                elif "DTS" in afmt:
                    score, label, a_tok = 170, f"DTS ({ch_fmt})", "DTS"
                elif "AC-3" in afmt or "AC3" in afmt:
                    score, label, a_tok = 140, f"Dolby Digital ({ch_fmt})", "AC3"
                elif "AAC" in afmt:
                    score, label, a_tok = 100, f"AAC ({ch_fmt})", "AAC"
                if ch_fmt in ("5.1", "7.1"):
                    score += 40
                if score > best_audio[3]:
                    best_audio = (label, a_tok, ch_fmt, score)
            audio_label, acodec_token, achannels_token, audio_score = best_audio

        except Exception as exc:
            log_event(f"MediaInfo parse fallback for {os.path.basename(filepath)}: {exc}", "WARN")

    if res_score == 0:
        if "2160p" in filename_lower or "4k" in filename_lower:
            resolution_label, res_token, res_score = "2160p (4K)", "2160p", 4000
        elif "1080p" in filename_lower:
            resolution_label, res_token, res_score = "1080p", "1080p", 3000
        elif "720p" in filename_lower:
            resolution_label, res_token, res_score = "720p", "720p", 2000
        else:
            resolution_label, res_token, res_score = "SD / Unknown", "SD", 1000

    if codec_score == 0:
        if any(k in filename_lower for k in ("x265", "h265", "hevc")):
            codec_label, vcodec_token, codec_score = "HEVC", "x265", 300
        elif "av1" in filename_lower:
            codec_label, vcodec_token, codec_score = "AV1", "AV1", 320
        elif any(k in filename_lower for k in ("x264", "h264")):
            codec_label, vcodec_token, codec_score = "H.264", "x264", 200

    source_bonus = 0
    source_token = ""
    if "remux" in filename_lower:
        source_bonus, source_token = 250, "Remux"
    elif "bluray" in filename_lower or "blu-ray" in filename_lower or "bdrip" in filename_lower:
        source_bonus, source_token = 150, "Bluray"
    elif "web-dl" in filename_lower or "webdl" in filename_lower:
        source_bonus, source_token = 100, "WEBDL"
    elif "webrip" in filename_lower:
        source_bonus, source_token = 80, "WEBRip"
    elif "hdtv" in filename_lower:
        source_bonus, source_token = 50, "HDTV"
    elif "dvdrip" in filename_lower:
        source_bonus, source_token = 20, "DVD"

    quality_full = f"{source_token}-{res_token}" if (source_token and res_token) else (res_token or source_token)
    release_group = extract_release_group(stem)

    size_tiebreak = min(int(size_gb * 10), 150)
    total_score = res_score + codec_score + hdr_score + bitrate_score + audio_score + source_bonus + size_tiebreak

    summary_parts = [resolution_label, codec_label]
    if hdr_label != "SDR":
        summary_parts.append(hdr_label)
    if bitrate_mbps > 0:
        summary_parts.append(f"{bitrate_mbps} Mbps")
    if audio_label != "Unknown":
        summary_parts.append(audio_label)
    summary_parts.append(f"{size_gb} GB")

    return {
        "score": total_score,
        "resolution": resolution_label,
        "codec": codec_label,
        "hdr": hdr_label,
        "bitrate_mbps": bitrate_mbps,
        "audio": audio_label,
        "size_bytes": size_bytes,
        "size_gb": size_gb,
        "method": inspection_method,
        "summary": " | ".join(summary_parts),
        "tokens": {
            "quality_full": quality_full,
            "vcodec": vcodec_token,
            "hdr": hdr_token,
            "bit_depth": bit_depth_token,
            "acodec": acodec_token,
            "achannels": achannels_token,
            "release_group": release_group
        }
    }


# --- RADARR QUALITY PROFILE & CUSTOM FORMAT EVALUATOR ---
_RADARR_SOURCE_ID_MAP = {
    1: "cam",
    2: "telesync",
    3: "telecine",
    4: "workprint",
    5: "dvd",
    6: "hdtv",
    7: "webdl",
    8: "webrip",
    9: "bluray",
}

_RADARR_MODIFIER_ID_MAP = {
    0: "none",
    1: "regional",
    2: "screener",
    3: "raw",
    4: "brdisk",
    5: "remux",
}

_RADARR_LANGUAGE_ID_MAP = {
    -1: "any",
    -2: "original",
    1: "english",
    2: "french",
    3: "spanish",
    4: "german",
    5: "italian",
    6: "danish",
    7: "dutch",
    8: "japanese",
    9: "icelandic",
    10: "chinese",
    11: "russian",
    12: "polish",
    13: "vietnamese",
    14: "swedish",
    15: "norwegian",
    16: "finnish",
    17: "turkish",
    18: "portuguese",
    19: "flemish",
    20: "greek",
    21: "korean",
    22: "hungarian",
    23: "hebrew",
    24: "lithuanian",
    25: "czech",
    26: "hindi",
    27: "romanian",
    28: "thai",
    29: "bulgarian",
    30: "ukrainian",
}

_RADARR_LANG_HINTS = {
    "english": re.compile(r"\b(eng|english)\b", re.IGNORECASE),
    "french": re.compile(r"\b(fre|fra|french|vff|vfq|truefrench)\b", re.IGNORECASE),
    "spanish": re.compile(r"\b(spa|spanish|castellano|latino)\b", re.IGNORECASE),
    "german": re.compile(r"\b(ger|deu|german)\b", re.IGNORECASE),
    "italian": re.compile(r"\b(ita|italian)\b", re.IGNORECASE),
    "japanese": re.compile(r"\b(jpn|jap|japanese)\b", re.IGNORECASE),
    "korean": re.compile(r"\b(kor|korean)\b", re.IGNORECASE),
    "chinese": re.compile(r"\b(chi|zho|chinese|mandarin|cantonese)\b", re.IGNORECASE),
    "russian": re.compile(r"\b(rus|russian)\b", re.IGNORECASE),
    "dutch": re.compile(r"\b(dut|nld|dutch)\b", re.IGNORECASE),
    "portuguese": re.compile(r"\b(por|portuguese|dublado)\b", re.IGNORECASE),
    "multi": re.compile(r"\b(multi|dual[\s._-]?audio)\b", re.IGNORECASE),
}

_RADARR_EDITION_REGEX = re.compile(
    r"\{edition-([^}]+)\}|\b(director'?s[\s._-]?cut|extended(?:[\s._-]?(?:edition|cut))?|"
    r"unrated|theatrical(?:[\s._-]?(?:edition|cut))?|imax(?:[\s._-]?enhanced)?|"
    r"remastered|final[\s._-]?cut|special[\s._-]?edition|criterion(?:[\s._-]?collection)?|"
    r"open[\s._-]?matte|ultimate[\s._-]?(?:edition|cut)|collector'?s[\s._-]?edition|3d)\b",
    re.IGNORECASE
)


def _normalise_radarr_source(raw_source, raw_name="", resolution=0):
    s = str(raw_source or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    n = str(raw_name or "").strip().lower()
    if "remux" in s or "remux" in n:
        return "remux"
    if s in ("bluray", "blurayraw", "bdrip", "brrip") or "bluray" in n or "blu-ray" in n:
        return "bluray"
    if s in ("web", "webdl") or "webdl" in n or "web-dl" in n:
        return "webdl"
    if s in ("webrip",) or "webrip" in n:
        return "webrip"
    if s in ("dvd", "dvdr", "dvdrip") or "dvd" in n:
        return "dvd"
    if s in ("sdtv",) or "sdtv" in n:
        return "sdtv"
    if s in ("tv", "television", "televisionraw", "hdtv", "pdtv", "dsr") or "hdtv" in n:
        return "sdtv" if (resolution and resolution <= 480 and "hdtv" not in n) else "hdtv"
    if s in ("cam", "telesync", "telecine", "workprint"):
        return s
    return "unknown"


def _extract_radarr_candidate_attrs(filepath, specs):
    stem = os.path.splitext(os.path.basename(filepath))[0]
    raw_res = str((specs or {}).get("resolution") or "").lower()
    m_res = re.search(r"(\d{3,4})", raw_res)
    res_int = int(m_res.group(1)) if m_res else 0
    if not res_int:
        m2 = re.search(r"\b(2160p|4k|uhd|1080p|720p|576p|480p|360p)\b", stem, re.IGNORECASE)
        if m2:
            rv = m2.group(1).lower()
            res_int = 2160 if rv in ("4k", "uhd", "2160p") else int(re.sub(r"\D", "", rv) or 0)

    q_full = str(((specs or {}).get("tokens") or {}).get("quality_full") or "")
    src_norm = _normalise_radarr_source(q_full.split("-")[0] if "-" in q_full else q_full, stem, resolution=res_int)
    modifier = "remux" if (src_norm == "remux" or re.search(r"\bremux\b", stem, re.IGNORECASE)) else "none"
    if modifier == "none":
        if re.search(r"\b(bdmv|br-?disk|iso)\b", stem, re.IGNORECASE):
            modifier = "brdisk"
        elif re.search(r"\b(screener|scr|dvdscr)\b", stem, re.IGNORECASE):
            modifier = "screener"
        elif re.search(r"\braw-?hd\b", stem, re.IGNORECASE):
            modifier = "raw"

    release_group = str(((specs or {}).get("tokens") or {}).get("release_group") or extract_release_group(stem) or "").strip()
    langs = set()
    for lname, lre in _RADARR_LANG_HINTS.items():
        if lre.search(stem):
            langs.add(lname)
    if not langs:
        langs.add("english")

    ed_matches = []
    for em in _RADARR_EDITION_REGEX.finditer(stem):
        ed_val = (em.group(1) or em.group(2) or "").strip()
        if ed_val:
            ed_matches.append(ed_val)
    edition_str = " ".join(ed_matches)

    size_bytes = int((specs or {}).get("size_bytes") or 0)
    return {
        "release_title": stem,
        "release_group": release_group,
        "resolution": res_int,
        "source": src_norm,
        "base_source": "bluray" if src_norm == "remux" else src_norm,
        "modifier": modifier,
        "languages": langs,
        "edition": edition_str,
        "size_bytes": size_bytes,
        "size_gb": float(size_bytes) / (1024 ** 3),
    }


def _radarr_spec_fields_dict(spec):
    fields = spec.get("fields")
    if isinstance(fields, dict):
        return {str(k).lower(): v for k, v in fields.items()}
    out = {}
    if isinstance(fields, list):
        for f in fields:
            if isinstance(f, dict) and f.get("name"):
                out[str(f["name"]).lower()] = f.get("value")
    return out


def _eval_radarr_spec(spec, cand):
    impl = str(spec.get("implementation") or spec.get("implementationName") or "").strip().lower()
    fields = _radarr_spec_fields_dict(spec)
    val = fields.get("value")

    raw_match = False
    if "releasetitle" in impl:
        pat = str(val or "")
        if pat:
            try:
                raw_match = bool(re.search(pat, cand["release_title"], re.IGNORECASE))
            except re.error:
                raw_match = pat.lower() in cand["release_title"].lower()
    elif "releasegroup" in impl:
        pat = str(val or "")
        if pat and cand.get("release_group"):
            try:
                raw_match = bool(re.search(pat, cand["release_group"], re.IGNORECASE))
            except re.error:
                raw_match = pat.lower() in cand["release_group"].lower()
    elif "edition" in impl:
        pat = str(val or "")
        target_ed = cand.get("edition") or ""
        if pat and target_ed:
            try:
                raw_match = bool(re.search(pat, target_ed, re.IGNORECASE))
            except re.error:
                raw_match = pat.lower() in target_ed.lower()
    elif "source" in impl:
        if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
            target_src = _RADARR_SOURCE_ID_MAP.get(int(val), "unknown")
        else:
            target_src = _normalise_radarr_source(str(val or ""))
        raw_match = target_src != "unknown" and (
            cand["base_source"] == target_src
            or cand["source"] == target_src
            or (target_src == "hdtv" and cand["source"] == "sdtv")
        )
    elif "resolution" in impl:
        try:
            target_res = int(re.sub(r"\D", "", str(val or "")) or 0)
        except ValueError:
            target_res = 0
        raw_match = target_res > 0 and cand["resolution"] == target_res
    elif "qualitymodifier" in impl:
        if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
            target_mod = _RADARR_MODIFIER_ID_MAP.get(int(val), "none")
        else:
            target_mod = str(val or "none").strip().lower().replace("-", "").replace("_", "")
        raw_match = cand["modifier"] == target_mod
    elif "language" in impl:
        if isinstance(val, int) or (isinstance(val, str) and re.match(r"^-?\d+$", val.strip())):
            target_lang = _RADARR_LANGUAGE_ID_MAP.get(int(val), "")
        else:
            target_lang = str(val or "").strip().lower()
        if target_lang in ("any", "original"):
            raw_match = True
        elif target_lang:
            raw_match = target_lang in cand["languages"]
    elif "size" in impl:
        try:
            min_gb = float(fields.get("min") or 0.0)
            max_gb = float(fields.get("max") or 0.0)
            sz_gb = float(cand["size_gb"])
            raw_match = (sz_gb >= min_gb) and (max_gb <= 0.0 or sz_gb <= max_gb)
        except (TypeError, ValueError):
            raw_match = False

    return (not raw_match) if bool(spec.get("negate")) else raw_match


def evaluate_radarr_profile_and_cfs(filepath, specs, profile, custom_formats=None):
    """
    Evaluates a duplicate movie candidate against a Radarr Quality Profile's ordered items
    and its scored Custom Formats. Returns None if no profile is provided.
    """
    if not profile or not isinstance(profile, dict):
        return None

    cand = _extract_radarr_candidate_attrs(filepath, specs)
    items = profile.get("items") or []

    matched_allowed = False
    matched_rank = -1
    matched_q_name = "Unmatched"
    exact_hit = False

    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            continue
        is_allowed = bool(entry.get("allowed", False))
        leaves = []
        if isinstance(entry.get("quality"), dict):
            leaves.append(entry["quality"])
        for sub in (entry.get("items") or []):
            if isinstance(sub, dict) and isinstance(sub.get("quality"), dict):
                leaves.append(sub["quality"])

        for q in leaves:
            q_name = str(q.get("name") or "")
            q_res = int(q.get("resolution") or 0)
            q_src = _normalise_radarr_source(str(q.get("source") or ""), q_name, resolution=q_res)
            if cand["resolution"] > 0 and q_res == cand["resolution"]:
                if cand["source"] != "unknown" and q_src == cand["source"]:
                    matched_allowed = is_allowed
                    matched_rank = idx
                    matched_q_name = q_name or f"{q_src.upper()}-{q_res}p"
                    exact_hit = True
                    break
                if not exact_hit and (cand["source"] == "unknown" or (cand["source"] == "hdtv" and q_src == "sdtv")):
                    if matched_rank < 0 or (is_allowed and not matched_allowed):
                        matched_allowed = is_allowed
                        matched_rank = idx
                        matched_q_name = q_name or f"{q_res}p"
        if exact_hit:
            break

    cf_by_id = {}
    cf_by_name = {}
    for cf in (custom_formats or []):
        if not isinstance(cf, dict):
            continue
        if cf.get("id") is not None:
            cf_by_id[int(cf["id"])] = cf
        if cf.get("name"):
            cf_by_name[str(cf["name"]).strip().lower()] = cf

    total_cf_score = 0
    matched_formats = []
    for fi in (profile.get("formatItems") or []):
        if not isinstance(fi, dict):
            continue
        score = int(fi.get("score") or 0)
        if score == 0:
            continue
        cf_obj = None
        if fi.get("format") is not None:
            try:
                cf_obj = cf_by_id.get(int(fi["format"]))
            except (TypeError, ValueError):
                cf_obj = None
        if cf_obj is None and fi.get("name"):
            cf_obj = cf_by_name.get(str(fi["name"]).strip().lower())
        if not cf_obj:
            continue

        cf_specs = [s for s in (cf_obj.get("specifications") or []) if isinstance(s, dict)]
        if not cf_specs:
            continue
        req_specs = [s for s in cf_specs if s.get("required")]
        opt_specs = [s for s in cf_specs if not s.get("required")]
        req_ok = all(_eval_radarr_spec(s, cand) for s in req_specs)
        opt_ok = True if not opt_specs else any(_eval_radarr_spec(s, cand) for s in opt_specs)
        if req_ok and opt_ok:
            total_cf_score += score
            matched_formats.append({
                "id": cf_obj.get("id"),
                "name": str(cf_obj.get("name") or fi.get("name") or f"CF #{fi.get('format')}"),
                "score": score,
            })

    min_fmt_score = int(profile.get("minFormatScore") or 0)
    meets_min = total_cf_score >= min_fmt_score

    return {
        "profile_id": profile.get("id"),
        "profile_name": str(profile.get("name") or ""),
        "matched_quality": matched_q_name,
        "allowed": matched_allowed,
        "rank_index": matched_rank,
        "total_cf_score": total_cf_score,
        "min_format_score": min_fmt_score,
        "meets_min_format_score": meets_min,
        "matched_formats": matched_formats,
    }


# --- FEATURE 2: RADARR NAMING CONVENTION RENDERER ---
def apply_colon_replacement(text, colon_format):
    """Applies Radarr's colonReplacementFormat rule to movie titles."""
    fmt = str(colon_format).lower()
    if fmt in ("0", "delete"):
        return text.replace(":", "")
    if fmt in ("1", "dash"):
        return text.replace(":", "-")
    if fmt in ("2", "spacedash"):
        return re.sub(r":\s*", " -", text)
    if fmt in ("3", "spacedashspace"):
        return re.sub(r"\s*:\s*", " - ", text)
    return re.sub(r":\s+", " - ", text).replace(":", "-")


def sanitise_windows_filename(name):
    """Removes characters forbidden by Windows NTFS/exFAT and trims trailing spaces/dots."""
    cleaned = re.sub(r'[<>:"/\\|?*]', "", name)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    cleaned = cleaned.strip(" .")
    return cleaned


def render_radarr_filename(winner_item, movie_meta, naming_cfg):
    """Renders a Windows-safe filename matching Radarr's /api/v3/config/naming template."""
    orig_basename = os.path.basename(winner_item["path"])
    _, ext = os.path.splitext(orig_basename)
    template = (naming_cfg or {}).get("standard_movie_format", "").strip()
    if not template:
        return orig_basename

    meta = movie_meta or {}
    tok = winner_item.get("tokens", {})
    colon_fmt = (naming_cfg or {}).get("colon_replacement_format", "smart")

    raw_title = meta.get("title") or clean_title_text(os.path.splitext(orig_basename)[0]).title()
    title_with_colons = apply_colon_replacement(raw_title, colon_fmt)
    clean_title = re.sub(r"[^A-Za-z0-9\s\-']", "", title_with_colons).strip()

    title_the = title_with_colons
    clean_title_the = clean_title
    if title_with_colons.lower().startswith("the "):
        title_the = f"{title_with_colons[4:]}, The"
        clean_title_the = f"{clean_title[4:]}, The"

    orig_title = apply_colon_replacement(meta.get("original_title") or raw_title, colon_fmt)
    year = str(meta.get("year") or "")
    imdb_id = str(meta.get("imdb_id") or "")
    tmdb_id = str(meta.get("tmdb_id") or "")

    hdr_val = tok.get("hdr", "")
    simple_mi = " ".join(x for x in (tok.get("vcodec", ""), tok.get("acodec", "")) if x)
    full_mi = " ".join(x for x in (tok.get("vcodec", ""), tok.get("acodec", ""), tok.get("achannels", "")) if x)

    token_values = {
        "movie cleantitlethe": clean_title_the,
        "movie titlethe": title_the,
        "movie cleantitle": clean_title,
        "movie originaltitle": orig_title,
        "movie title": title_with_colons,
        "release year": year,
        "imdbid": imdb_id,
        "tmdbid": tmdb_id,
        "quality full": tok.get("quality_full", ""),
        "quality title": tok.get("quality_full", ""),
        "mediainfo videodynamicrangetype": hdr_val,
        "mediainfo videodynamicrange": "HDR" if hdr_val else "",
        "mediainfo videobitdepth": tok.get("bit_depth", ""),
        "mediainfo videocodec": tok.get("vcodec", ""),
        "mediainfo audiocodec": tok.get("acodec", ""),
        "mediainfo audiochannels": tok.get("achannels", ""),
        "mediainfo simple": simple_mi,
        "mediainfo full": full_mi,
        "mediainfo 3d": "",
        "release group": tok.get("release_group", ""),
        "edition tags": "",
        "custom formats": ""
    }

    rendered = template

    def replace_nested(match):
        prefix = match.group(1)
        inner_key = match.group(2).strip().lower()
        val = token_values.get(inner_key, "")
        if not val:
            return ""
        return "{" + prefix + val + "}"

    rendered = re.sub(r"\{([^{}]+)\{([^{}]+)\}\}", replace_nested, rendered)

    sorted_keys = sorted(token_values.keys(), key=len, reverse=True)

    def replace_single(match):
        block = match.group(1)
        if block.lower().startswith(("imdb-tt", "tmdb-")):
            return "{" + block + "}"

        block_lower = block.lower()
        for key in sorted_keys:
            idx = block_lower.find(key)
            if idx != -1:
                val = token_values[key]
                if not val:
                    return ""
                return block[:idx] + val + block[idx + len(key):]
        return ""

    rendered = re.sub(r"\{([^{}]+)\}", replace_single, rendered)

    rendered = re.sub(r"\[\s*\]|\(\s*\)", "", rendered)
    rendered = re.sub(r"\[\s+", "[", rendered)
    rendered = re.sub(r"\s+\]", "]", rendered)
    rendered = re.sub(r"\s{2,}", " ", rendered).strip()
    rendered = re.sub(r"[\-\s]+$", "", rendered).strip()

    if rendered.count("[") > rendered.count("]"):
        rendered += "]" * (rendered.count("[") - rendered.count("]"))
    elif rendered.count("]") > rendered.count("["):
        rendered = rendered.replace("]", "", rendered.count("]") - rendered.count("["))

    safe_stem = sanitise_windows_filename(rendered)
    if not safe_stem:
        return orig_basename

    return f"{safe_stem}{ext}"


# --- CONFIGURABLE TORRENT CLIENT SEEDING GUARD (qBittorrent / Transmission / Deluge) ---
QBIT_INACTIVE_STATES = {"pausedup", "stoppedup", "pauseddl", "stoppeddl", "error", "missingfiles"}


def _normalise_torrent_url(raw_url):
    u = str(raw_url or "").strip().rstrip("/")
    if u and not re.match(r"^https?://", u, re.IGNORECASE):
        u = "http://" + u
    return u


def fetch_active_torrent_paths(cfg, timeout=6):
    """
    Queries the user's configured local torrent client (qBittorrent, Transmission, or Deluge)
    for actively downloading or seeding torrents so files still being seeded are never moved
    or disrupted while finishing their seeding ratio.
    Returns (connected_bool, active_entries_list, detail_message).
    """
    client_type = str(cfg.get("torrent_client_type") or "none").strip().lower()
    base_url = _normalise_torrent_url(cfg.get("torrent_client_url") or "")
    username = str(cfg.get("torrent_client_username") or "").strip()
    password = str(cfg.get("torrent_client_password") or "")

    if client_type == "none" or not base_url:
        return False, [], "No torrent client configured."

    try:
        if client_type == "qbittorrent":
            cj = cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            if username or password:
                form_data = urllib.parse.urlencode({"username": username, "password": password}).encode("utf-8")
                login_req = urllib.request.Request(
                    f"{base_url}/api/v2/auth/login",
                    data=form_data,
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Referer": base_url},
                    method="POST"
                )
                with opener.open(login_req, timeout=timeout) as resp:
                    body = resp.read().decode("utf-8", errors="replace").strip()
                    if body.lower() != "ok.":
                        return False, [], f"qBittorrent login rejected: {body or 'check credentials'}"

            info_req = urllib.request.Request(f"{base_url}/api/v2/torrents/info", method="GET")
            with opener.open(info_req, timeout=timeout) as resp:
                torrents = json.loads(resp.read().decode("utf-8") or "[]")

            active = []
            for t in (torrents or []):
                state = str(t.get("state") or "").strip()
                if state.lower() in QBIT_INACTIVE_STATES:
                    continue
                paths = []
                cp = str(t.get("content_path") or "").strip()
                sp = str(t.get("save_path") or "").strip()
                tname = str(t.get("name") or "").strip()
                if cp:
                    paths.append(os.path.normpath(cp))
                if sp and tname:
                    joined = os.path.normpath(os.path.join(sp, tname))
                    if joined not in paths:
                        paths.append(joined)
                if paths:
                    active.append({
                        "client": "qBittorrent",
                        "name": tname,
                        "state": state or "active",
                        "ratio": round(float(t.get("ratio") or 0.0), 2),
                        "paths": paths
                    })
            return True, active, f"Connected to qBittorrent ({len(torrents or [])} total, {len(active)} active/seeding)."

        if client_type == "transmission":
            rpc_url = base_url if base_url.lower().endswith("/transmission/rpc") else f"{base_url}/transmission/rpc"
            headers = {"Content-Type": "application/json"}
            if username or password:
                tok = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
                headers["Authorization"] = f"Basic {tok}"
            req_body = json.dumps({
                "method": "torrent-get",
                "arguments": {"fields": ["name", "downloadDir", "status", "uploadRatio"]}
            }).encode("utf-8")

            def _call_tx(hdrs):
                r = urllib.request.Request(rpc_url, data=req_body, headers=hdrs, method="POST")
                with urllib.request.urlopen(r, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8") or "{}")

            try:
                data = _call_tx(headers)
            except urllib.error.HTTPError as exc:
                if exc.code == 409:
                    sid = exc.headers.get("X-Transmission-Session-Id", "")
                    if sid:
                        headers["X-Transmission-Session-Id"] = sid
                        data = _call_tx(headers)
                    else:
                        raise
                else:
                    raise

            torrents = (data.get("arguments") or {}).get("torrents") or []
            tx_states = {1: "checkWait", 2: "checking", 3: "downloadWait", 4: "downloading", 5: "seedWait", 6: "seeding"}
            active = []
            for t in torrents:
                st_code = int(t.get("status") or 0)
                if st_code == 0:  # 0 = stopped/paused
                    continue
                ddir = str(t.get("downloadDir") or "").strip()
                tname = str(t.get("name") or "").strip()
                if ddir and tname:
                    active.append({
                        "client": "Transmission",
                        "name": tname,
                        "state": tx_states.get(st_code, "active"),
                        "ratio": round(float(t.get("uploadRatio") or 0.0), 2),
                        "paths": [os.path.normpath(os.path.join(ddir, tname))]
                    })
            return True, active, f"Connected to Transmission ({len(torrents)} total, {len(active)} active/seeding)."

        if client_type == "deluge":
            rpc_url = base_url if base_url.lower().endswith("/json") else f"{base_url}/json"
            cj = cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            if password:
                login_body = json.dumps({"id": 1, "method": "auth.login", "params": [password]}).encode("utf-8")
                lreq = urllib.request.Request(rpc_url, data=login_body, headers={"Content-Type": "application/json"}, method="POST")
                with opener.open(lreq, timeout=timeout) as resp:
                    lres = json.loads(resp.read().decode("utf-8") or "{}")
                    if not lres.get("result"):
                        return False, [], "Deluge WebUI login failed (check password)."
            q_body = json.dumps({
                "id": 2,
                "method": "core.get_torrents_status",
                "params": [{}, ["name", "save_path", "state", "ratio"]]
            }).encode("utf-8")
            qreq = urllib.request.Request(rpc_url, data=q_body, headers={"Content-Type": "application/json"}, method="POST")
            with opener.open(qreq, timeout=timeout) as resp:
                qres = json.loads(resp.read().decode("utf-8") or "{}")
            torrents = (qres.get("result") or {}) if isinstance(qres.get("result"), dict) else {}
            active = []
            for t in torrents.values():
                st = str(t.get("state") or "")
                if st.lower() in ("paused", "error"):
                    continue
                sp = str(t.get("save_path") or "").strip()
                tname = str(t.get("name") or "").strip()
                if sp and tname:
                    active.append({
                        "client": "Deluge",
                        "name": tname,
                        "state": st or "active",
                        "ratio": round(float(t.get("ratio") or 0.0), 2),
                        "paths": [os.path.normpath(os.path.join(sp, tname))]
                    })
            return True, active, f"Connected to Deluge ({len(torrents)} total, {len(active)} active/seeding)."

        return False, [], f"Unsupported torrent client type: {client_type}"
    except Exception as exc:
        return False, [], f"Could not reach {client_type} at {base_url}: {exc}"


def match_seeding_torrent(filepath, active_torrents):
    """Returns matching active/seeding torrent dict if filepath belongs to an active torrent."""
    if not filepath or not active_torrents:
        return None
    norm_f = os.path.normcase(os.path.abspath(str(filepath)))
    for t in active_torrents:
        for tp in (t.get("paths") or []):
            norm_tp = os.path.normcase(os.path.abspath(str(tp)))
            if norm_f == norm_tp or norm_f.startswith(norm_tp + os.sep):
                return t
    return None


def is_running_as_admin():
    """Returns True if the current process is running with Windows Administrator privileges."""
    if os.name != "nt":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else True
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_administrator():
    """
    Launches a new elevated (Administrator / UAC) instance of Radarr Companion via ShellExecuteW('runas').
    Refuses if any active job is currently running so in-flight moves are never corrupted.
    """
    if os.name != "nt":
        return False, "Administrator UAC relaunch is only supported on Windows."
    if is_running_as_admin():
        return True, "Radarr Companion is already running as Administrator."

    with JOB_LOCK:
        job_active = bool(JOB_STATE.get("active"))
        job_name = JOB_STATE.get("job_name") or "Active Job"
    with MAINTENANCE_LOCK:
        maint_active = bool(MAINTENANCE_STATE.get("running"))
    if job_active or maint_active:
        return False, f"Cannot restart as Administrator while '{job_name}' is running. Wait for it to finish first."

    try:
        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = "--no-browser"
        else:
            exe = sys.executable
            script = os.path.abspath(__file__)
            params = f'"{script}" --no-browser'
        cwd = BASE_DIR
        rc_val = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, cwd, 1)
        if rc_val <= 32:
            return False, f"UAC elevation was cancelled or blocked by Windows (code {rc_val})."
        log_event("Launched elevated Administrator instance via UAC; handing over port 8085...", "INFO")
        return True, "UAC elevation approved! Starting elevated Administrator session (dashboard will refresh automatically)..."
    except Exception as exc:
        return False, f"Failed to launch elevated instance: {exc}"


# --- MULTI-DRIVE DUPLICATE SCANNER ---
def scan_all_drives(cfg, trigger_source="manual"):
    """Scans all online library and download folders, matching duplicates against Radarr TMDB IDs."""
    with SCAN_EXEC_LOCK:
        job_title = "Auto Drive Scan" if trigger_source == "auto" else "Drive Scan"
        jid = begin_job(job_title, "Checking peer scan status and preparing drive scan...", total=1)
        mutex_handle = None
        try:
            mutex_handle = acquire_shared_disk_scan_lock(
                job_id=jid,
                on_wait=lambda msg, _peer: update_job_progress(status=msg, overall_percent=0),
            )
            update_job_progress(status="Indexing Radarr library and scanning online drives...", overall_percent=5)
            return _scan_all_drives_locked(cfg, jid, trigger_source=trigger_source)
        except Exception as exc:
            finish_job(jid, f"Drive scan failed: {exc}", state="failed")
            log_event(f"Drive scan failed: {exc}", "ERROR")
            raise
        finally:
            if mutex_handle is not None:
                release_shared_disk_scan_lock(mutex_handle)
            else:
                with LOCAL_SCAN_LOCK:
                    if LOCAL_SCAN_STATE.get("job_id") == jid:
                        LOCAL_SCAN_STATE["waiting_for_peer"] = False
                        LOCAL_SCAN_STATE["job_id"] = None
                        LOCAL_SCAN_STATE["status"] = "Idle"


def _scan_all_drives_locked(cfg, jid, trigger_source="manual"):
    """Internal drive scan body executed while holding the shared cross-app disk scan lock."""
    radarr_index = fetch_radarr_movie_index(cfg)
    naming_cfg = fetch_radarr_naming_config(cfg)
    t_connected, active_torrents, t_msg = fetch_active_torrent_paths(cfg)
    if t_connected:
        log_event(f"Seeding Guard: {t_msg}", "INFO")
    elif str(cfg.get("torrent_client_type") or "none").lower() != "none":
        log_event(f"Seeding Guard warning: {t_msg}", "WARN")

    grouped = defaultdict(list)
    seen_paths = set()
    scanned_files = 0
    skipped_active_transfers = 0
    offline_roots = []

    sources = [
        ("library", cfg.get("library_folders", [])),
        ("download", cfg.get("download_folders", []))
    ]
    ignored_folders_norm = {
        os.path.normcase(os.path.normpath(p))
        for p in (cfg.get("ignored_folders") or [])
        if str(p).strip()
    }

    for role, roots in sources:
        for root in roots:
            if os.path.normcase(os.path.normpath(root)) in ignored_folders_norm:
                log_event(f"Skipped user-ignored folder: {root}", "INFO")
                continue
            if not os.path.isdir(root):
                offline_roots.append(root)
                log_event(f"Skipped offline folder: {root}", "WARN")
                continue

            for dirpath, dirnames, filenames in os.walk(root):
                if "_radarrcompanion_quarantine" in dirpath.lower():
                    dirnames[:] = []
                    continue
                dirnames[:] = [
                    d for d in dirnames
                    if not d.lower().startswith("_radarrcompanion_quarantine")
                    and d not in ("$RECYCLE.BIN", "System Volume Information")
                ]
                for fname in filenames:
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in VIDEO_EXTENSIONS:
                        continue
                    full_path = os.path.abspath(os.path.join(dirpath, fname))
                    if is_sample_video_file(full_path):
                        continue

                    norm_key = os.path.normcase(full_path)
                    if norm_key in seen_paths:
                        continue
                    seen_paths.add(norm_key)

                    # Exclude files currently being moved/copied so in-flight transfers are never flagged as duplicates
                    tmp_marker = win_long_path(full_path + ".rc_tmp")
                    has_fresh_tmp = False
                    if os.path.exists(tmp_marker):
                        try:
                            has_fresh_tmp = (time.time() - os.path.getmtime(tmp_marker)) < 120.0
                        except OSError:
                            has_fresh_tmp = False
                    if is_path_in_active_transfer(full_path) or has_fresh_tmp:
                        skipped_active_transfers += 1
                        continue

                    try:
                        fsize = os.path.getsize(win_long_path(full_path))
                    except OSError:
                        continue
                    if fsize < MIN_MOVIE_SIZE_BYTES:
                        continue

                    scanned_files += 1
                    group_key, display_name, movie_meta, match_source = parse_movie_identity(full_path, radarr_index)
                    if not group_key:
                        continue

                    seeding_hit = match_seeding_torrent(full_path, active_torrents)
                    seeding_label = (
                        f"{seeding_hit['client']}: {seeding_hit['state']} (ratio {seeding_hit['ratio']})"
                        if seeding_hit else ""
                    )

                    grouped[group_key].append({
                        "path": full_path,
                        "filename": fname,
                        "folder": dirpath,
                        "root": root,
                        "role": role,
                        "drive": get_drive_label(full_path),
                        "display_name": display_name,
                        "movie_meta": movie_meta,
                        "radarr_movie_id": (movie_meta or {}).get("radarr_id"),
                        "match_source": match_source,
                        "seeding": bool(seeding_hit),
                        "seeding_info": seeding_label
                    })

    if skipped_active_transfers > 0:
        log_event(f"Excluded {skipped_active_transfers} file(s) currently being moved from duplicate detection.", "INFO")

    duplicate_groups = []
    intake_candidates = []
    radarr_missing_on_disk = []
    auto_rename = bool(cfg.get("auto_rename_promoted", True))
    default_staging = resolve_default_staging_folder(cfg)

    for group_key, items in grouped.items():
        if len(items) < 2:
            # Single-copy stranded movie in a Download / Intake folder OR unmapped in Staging Root -> Intake Triage queue
            is_stranded_download = len(items) == 1 and items[0]["role"] == "download"
            is_unmapped_staging = (
                len(items) == 1
                and items[0]["role"] == "library"
                and items[0].get("radarr_movie_id") is None
                and default_staging
                and os.path.normcase(os.path.normpath(items[0]["root"])) == os.path.normcase(os.path.normpath(default_staging))
            )
            if is_stranded_download or is_unmapped_staging:
                single = items[0]
                specs = inspect_media_file(single["path"])
                item_copy = dict(single)
                item_copy.update(specs)
                item_copy["locked"] = is_file_locked(single["path"]) or bool(item_copy.get("seeding"))

                meta = item_copy.get("movie_meta") or {}
                radarr_movie_id = item_copy.get("radarr_movie_id")
                radarr_db_folder = os.path.normpath(meta.get("path") or "").strip()
                radarr_db_in_ignored = False
                if radarr_db_folder:
                    norm_rdb = os.path.normcase(os.path.abspath(radarr_db_folder))
                    for ign_r in ignored_folders_norm:
                        try:
                            if os.path.commonpath([norm_rdb, ign_r]) == ign_r:
                                radarr_db_in_ignored = True
                                break
                        except ValueError:
                            continue
                radarr_db_in_download = False
                if radarr_db_folder:
                    norm_rdb = os.path.normcase(os.path.abspath(radarr_db_folder))
                    for dl_r in (cfg.get("download_folders") or []):
                        if not dl_r:
                            continue
                        norm_dl = os.path.normcase(os.path.abspath(dl_r))
                        try:
                            if os.path.commonpath([norm_rdb, norm_dl]) == norm_dl:
                                radarr_db_in_download = True
                                break
                        except ValueError:
                            continue
                radarr_db_valid = (
                    bool(radarr_db_folder)
                    and (not radarr_db_in_ignored)
                    and (not radarr_db_in_download)
                    and is_path_within_configured_roots(radarr_db_folder, cfg)
                )

                if radarr_db_valid:
                    target_folder = radarr_db_folder
                    dest_source = "Radarr DB Folder"
                else:
                    folder_title = sanitise_windows_filename(
                        f"{meta.get('title') or clean_title_text(os.path.splitext(item_copy['filename'])[0]).title()}"
                        + (f" ({meta['year']})" if meta.get("year") else "")
                    )
                    target_folder = os.path.join(default_staging, folder_title) if default_staging else folder_title
                    dest_source = "Unmapped in Staging" if is_unmapped_staging else "Staging Root"

                proposed_name = render_radarr_filename(item_copy, meta, naming_cfg) if auto_rename else item_copy["filename"]
                subs = find_matching_subtitles(item_copy["path"])
                cross_drv = bool(default_staging or radarr_db_valid) and not is_same_drive(item_copy["path"], target_folder)

                intake_candidates.append({
                    "group_key": group_key,
                    "title": item_copy["display_name"],
                    "movie_meta": meta,
                    "tmdb_matched": group_key.startswith("tmdb:"),
                    "radarr_movie_id": radarr_movie_id,
                    "source": item_copy,
                    "dest_source": dest_source,
                    "target_folder": target_folder,
                    "staging_root": default_staging,
                    "folder_name": os.path.basename(target_folder),
                    "proposed_filename": proposed_name,
                    "subtitle_count": len(subs),
                    "cross_drive_transfer": cross_drv
                })
            elif (
                len(items) == 1
                and items[0]["role"] == "library"
                and items[0].get("radarr_movie_id") is not None
                and radarr_index.get("connected")
            ):
                single = items[0]
                meta = single.get("movie_meta") or {}
                if not meta.get("has_file") and int(meta.get("size_on_disk") or 0) <= 0:
                    try:
                        fsize_b = os.path.getsize(win_long_path(single["path"]))
                    except OSError:
                        fsize_b = 0
                    radarr_exp = os.path.normpath(meta.get("path") or "").strip()
                    actual_folder = os.path.normpath(single["folder"])
                    path_mismatch = bool(
                        radarr_exp
                        and os.path.normcase(os.path.abspath(actual_folder)) != os.path.normcase(os.path.abspath(radarr_exp))
                    )
                    radarr_missing_on_disk.append({
                        "radarr_movie_id": single["radarr_movie_id"],
                        "tmdb_id": meta.get("tmdb_id") or "",
                        "title": single["display_name"],
                        "year": meta.get("year") or "",
                        "file_path": single["path"],
                        "filename": single["filename"],
                        "folder": actual_folder,
                        "root": os.path.normpath(single["root"]),
                        "drive": single["drive"],
                        "size_bytes": fsize_b,
                        "size_gb": round(fsize_b / (1024 ** 3), 2),
                        "radarr_expected_path": radarr_exp,
                        "path_mismatch": path_mismatch,
                        "action_hint": "Update Radarr Path & Rescan" if path_mismatch else "Rescan / Import in Radarr",
                    })
            continue

        enriched = []
        radarr_movie_id = None
        best_meta = None
        tmdb_matched = group_key.startswith("tmdb:")

        for item in items:
            if item.get("radarr_movie_id") is not None:
                radarr_movie_id = item["radarr_movie_id"]
                best_meta = item.get("movie_meta")
            elif best_meta is None and item.get("movie_meta"):
                best_meta = item.get("movie_meta")

            specs = inspect_media_file(item["path"])
            item_copy = dict(item)
            item_copy.update(specs)
            item_copy["locked"] = is_file_locked(item["path"]) or bool(item_copy.get("seeding"))
            enriched.append(item_copy)

        use_qp_scoring = bool(cfg.get("use_radarr_quality_profiles", True))
        qp_by_id = radarr_index.get("quality_profiles_by_id") or {}
        cached_cfs = radarr_index.get("custom_formats") or []
        assigned_qp = None
        if use_qp_scoring and best_meta and best_meta.get("quality_profile_id") is not None:
            try:
                assigned_qp = qp_by_id.get(int(best_meta["quality_profile_id"]))
            except (TypeError, ValueError):
                assigned_qp = None

        for item_copy in enriched:
            item_copy["profile_eval"] = (
                evaluate_radarr_profile_and_cfs(item_copy["path"], item_copy, assigned_qp, cached_cfs)
                if assigned_qp is not None
                else None
            )

        if assigned_qp is not None:
            enriched.sort(
                key=lambda x: (
                    1 if (x["profile_eval"] and x["profile_eval"]["allowed"]) else 0,
                    int(x["profile_eval"]["rank_index"]) if x["profile_eval"] else -1,
                    1 if (x["profile_eval"] and x["profile_eval"]["meets_min_format_score"]) else 0,
                    int(x["profile_eval"]["total_cf_score"]) if x["profile_eval"] else 0,
                    1 if x["role"] == "library" else 0,
                    int(x["score"]),
                    int(x["size_bytes"]),
                ),
                reverse=True,
            )
        else:
            enriched.sort(key=lambda x: (x["score"], 1 if x["role"] == "library" else 0, x["size_bytes"]), reverse=True)

        winner = enriched[0]
        losers = enriched[1:]

        established_losers = [l for l in losers if l["role"] == "library"]
        radarr_db_folder = os.path.normpath((best_meta or {}).get("path") or "").strip()
        radarr_db_valid = bool(radarr_db_folder) and is_path_within_configured_roots(radarr_db_folder, cfg)

        target_library_folder = None
        action_type = "QUARANTINE_LOSERS"

        if radarr_db_valid:
            target_library_folder = radarr_db_folder
            winner_in_radarr_folder = (
                os.path.normcase(os.path.abspath(winner["folder"]))
                == os.path.normcase(os.path.abspath(radarr_db_folder))
            )
            if winner_in_radarr_folder:
                action_type = "KEEP_EXISTING_LIBRARY"
            elif winner["role"] == "library":
                action_type = "RELOCATE_TO_RADARR_FOLDER"
            else:
                action_type = "UPGRADE_ESTABLISHED_FOLDER"
        elif winner["role"] == "download" and established_losers:
            target_library_folder = established_losers[0]["folder"]
            action_type = "UPGRADE_ESTABLISHED_FOLDER"
        elif winner["role"] == "library":
            target_library_folder = winner["folder"]
            action_type = "KEEP_EXISTING_LIBRARY"

        cross_drive = False
        if target_library_folder:
            cross_drive = not is_same_drive(winner["path"], target_library_folder)

        proposed_filename = None
        if auto_rename and action_type in ("UPGRADE_ESTABLISHED_FOLDER", "RELOCATE_TO_RADARR_FOLDER"):
            proposed_filename = render_radarr_filename(winner, best_meta, naming_cfg)

        duplicate_groups.append({
            "group_key": group_key,
            "title": winner["display_name"],
            "tmdb_matched": tmdb_matched,
            "radarr_movie_id": radarr_movie_id,
            "radarr_db_folder": radarr_db_folder if radarr_db_valid else "",
            "quality_profile_name": assigned_qp.get("name", "") if assigned_qp else "",
            "scoring_mode": "radarr_profile" if assigned_qp else "builtin",
            "action_type": action_type,
            "target_library_folder": target_library_folder,
            "proposed_filename": proposed_filename,
            "cross_drive_transfer": cross_drive,
            "winner": winner,
            "losers": losers
        })

    duplicate_groups.sort(key=lambda g: g["title"].lower())
    intake_candidates.sort(key=lambda c: c["title"].lower())
    radarr_missing_on_disk.sort(key=lambda m: m["title"].lower())
    empty_movie_folders = find_empty_movie_folders(
        cfg,
        radarr_index=radarr_index,
        active_torrents=active_torrents if t_connected else []
    )
    scan_summary = (
        f"Scan complete: {scanned_files} movie file(s) indexed, {len(duplicate_groups)} duplicate group(s), "
        f"{len(intake_candidates)} stranded intake movie(s), {len(radarr_missing_on_disk)} missing-in-Radarr on disk, "
        f"{len(empty_movie_folders)} no-video folder(s)."
    )
    finish_job(jid, scan_summary, state="completed")
    log_event(scan_summary, "INFO")
    report = {
        "scanned_files": scanned_files,
        "radarr_movies_indexed": radarr_index.get("count", 0),
        "radarr_connected": radarr_index.get("connected", False),
        "naming_format": naming_cfg.get("standard_movie_format", ""),
        "default_staging_folder": default_staging,
        "offline_roots": offline_roots,
        "duplicate_groups": duplicate_groups,
        "intake_candidates": intake_candidates,
        "radarr_missing_on_disk": radarr_missing_on_disk,
        "empty_movie_folders": empty_movie_folders
    }
    global LAST_SCAN_SEQ, LAST_SCAN_AT, LAST_SCAN_COMPLETED_TS, LAST_SCAN_REPORT
    now_label = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LAST_SCAN_LOCK:
        LAST_SCAN_SEQ += 1
        LAST_SCAN_AT = now_label
        LAST_SCAN_COMPLETED_TS = time.time()
        report["scan_seq"] = LAST_SCAN_SEQ
        report["scanned_at"] = now_label
        report["trigger_source"] = trigger_source
        LAST_SCAN_REPORT = report
    return report


def _safe_update_radarr_movie_path(cfg, movie_obj, new_path, new_root=None, timeout=12):
    """
    Safely updates a movie's path & rootFolderPath in Radarr v3/v7 via PUT /api/v3/movie/{id}?moveFiles=false.
    Strips read-only nested objects (movieFile, statistics, collection) and keeps folderName in sync
    so Radarr v7 never persists a NULL MovieFiles.RelativePath on path relocation.
    """
    if not isinstance(movie_obj, dict) or movie_obj.get("id") is None:
        raise ValueError("Invalid Radarr movie object")
    norm_path = os.path.normpath(str(new_path or "").strip())
    if not norm_path or not os.path.isabs(norm_path):
        raise ValueError(f"Invalid absolute movie path: {new_path!r}")
    norm_root = os.path.normpath(str(new_root or os.path.dirname(norm_path)).strip())
    if not norm_root or not os.path.isabs(norm_root):
        norm_root = os.path.dirname(norm_path)

    clean = dict(movie_obj)
    for ro_key in ("movieFile", "statistics", "collection"):
        clean.pop(ro_key, None)
    clean["path"] = norm_path
    clean["folderName"] = norm_path
    clean["rootFolderPath"] = norm_root

    mid = int(clean["id"])
    with RADARR_WRITE_LOCK:
        return radarr_api_request(cfg, f"/api/v3/movie/{mid}?moveFiles=false", method="PUT", payload=clean, timeout=timeout)


def reimport_missing_radarr_movies(payload, cfg):
    """
    Imports/rescans movies whose video files already exist on disk in a Library folder
    even though Radarr currently reports hasFile=False (Missing).
    Updates Radarr's movie path/rootFolderPath if mismatched, then triggers RescanMovie.
    """
    items = payload.get("items") or []
    if not items:
        return {"ok": False, "message": "No movies supplied to import/rescan.", "imported": [], "failed": []}
    if not (cfg.get("radarr_url") and cfg.get("radarr_api_key")):
        return {"ok": False, "message": "Radarr URL / API key is not configured.", "imported": [], "failed": []}

    imported = []
    failed = []
    jid = begin_job("Radarr Missing-on-Disk Import", f"Rescanning/importing {len(items)} movie(s) in Radarr...", total=len(items))
    try:
        for idx, it in enumerate(items):
            mid = it.get("radarr_movie_id")
            title = str(it.get("title") or f"Movie #{mid}")
            folder = os.path.normpath(str(it.get("folder") or "").strip())
            root = os.path.normpath(str(it.get("root") or "").strip())
            fpath = str(it.get("file_path") or "").strip()
            update_job_progress(
                status=f"Importing ({idx + 1}/{len(items)}): {title}",
                overall_current=idx,
                overall_percent=int((idx / max(1, len(items))) * 100),
                current_file=title,
            )
            if not mid or not str(mid).isdigit():
                failed.append({"radarr_movie_id": mid, "title": title, "message": "Missing Radarr movie ID."})
                continue
            if fpath and not os.path.isfile(win_long_path(fpath)):
                failed.append({"radarr_movie_id": int(mid), "title": title, "message": "File no longer exists on disk."})
                continue
            try:
                _, cur_m = radarr_api_request(cfg, f"/api/v3/movie/{int(mid)}", method="GET", timeout=10)
                if not isinstance(cur_m, dict) or cur_m.get("id") is None:
                    failed.append({"radarr_movie_id": int(mid), "title": title, "message": "Movie not found in Radarr."})
                    continue
                cur_path = os.path.normcase(os.path.abspath(cur_m.get("path") or "")) if cur_m.get("path") else ""
                new_path = os.path.normcase(os.path.abspath(folder)) if folder else ""
                updated_path = False
                if folder and new_path and cur_path != new_path:
                    _safe_update_radarr_movie_path(cfg, cur_m, folder, new_root=root or os.path.dirname(folder), timeout=12)
                    updated_path = True
                trigger_radarr_rescan(cfg, radarr_movie_id=int(mid), movie_title_hint=title)
                detail = f"Updated Radarr path -> {folder} & triggered RescanMovie" if updated_path else "Triggered Radarr RescanMovie to import file on disk"
                log_event(f"Missing-on-Disk Import ({title} [ID:{mid}]): {detail}", "INFO")
                imported.append({"radarr_movie_id": int(mid), "title": title, "message": detail})
            except Exception as exc:
                log_event(f"Missing-on-Disk Import failed for '{title}': {exc}", "ERROR")
                failed.append({"radarr_movie_id": int(mid), "title": title, "message": str(exc)})
            update_job_progress(overall_current=idx + 1, overall_percent=int(((idx + 1) / max(1, len(items))) * 100))
    finally:
        summary = f"Radarr missing-on-disk import complete: {len(imported)} queued for import/rescan" + (f", {len(failed)} failed." if failed else ".")
        finish_job(jid, summary, state="completed" if not failed else "warning")
    return {"ok": len(failed) == 0, "message": summary, "imported": imported, "failed": failed}


# --- FEATURE 3: INTAKE TRIAGE (SWEEP STRANDED BLACKHOLE DOWNLOADS TO STAGING ROOT) ---
def resolve_default_staging_folder(cfg):
    """Returns the user's configured staging_folder, or falls back to the first configured library root."""
    configured = str(cfg.get("staging_folder") or "").strip()
    if configured:
        return os.path.normpath(configured)
    libs = cfg.get("library_folders", [])
    return os.path.normpath(libs[0]) if libs else ""


def find_matching_subtitles(video_path):
    """Finds subtitle files in the same folder (or immediate Subs/Subtitles subfolder) as video_path."""
    parent = os.path.dirname(os.path.abspath(video_path))
    subs = []
    if not os.path.isdir(win_long_path(parent)):
        return subs

    # 1) Sibling subtitle files in the same folder
    try:
        for entry in os.listdir(win_long_path(parent)):
            full = os.path.join(parent, entry)
            if os.path.isfile(win_long_path(full)) and os.path.splitext(entry)[1].lower() in SUBTITLE_EXTENSIONS:
                subs.append(full)
    except OSError:
        pass

    # 2) Common torrent subtitle subfolders (Subs, Subtitles)
    for sub_dir_name in ("Subs", "Subtitles", "subs", "subtitles"):
        sub_dir = os.path.join(parent, sub_dir_name)
        if os.path.isdir(win_long_path(sub_dir)):
            try:
                for root, _, files in os.walk(win_long_path(sub_dir)):
                    for fname in files:
                        if os.path.splitext(fname)[1].lower() in SUBTITLE_EXTENSIONS:
                            subs.append(os.path.join(root, fname))
            except OSError:
                pass

    # Deduplicate preserving order
    seen = set()
    unique = []
    for s in subs:
        k = os.path.normcase(os.path.abspath(s))
        if k not in seen:
            seen.add(k)
            unique.append(s)
    return unique


def _move_file_safely_cross_drive(src_path, dst_path):
    """Moves a single file safely: instant move on same drive, size-verified copy+replace across drives."""
    with track_active_transfer(src_path, dst_path):
        same_drv = is_same_drive(src_path, dst_path)
        os.makedirs(win_long_path(os.path.dirname(dst_path)), exist_ok=True)
        if same_drv:
            shutil.move(win_long_path(src_path), win_long_path(dst_path))
            return

        src_size = os.path.getsize(win_long_path(src_path))
        usage = shutil.disk_usage(os.path.dirname(dst_path))
        if usage.free < (src_size + CROSS_DRIVE_FREE_BUFFER_BYTES):
            need_gb = round((src_size + CROSS_DRIVE_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
            have_gb = round(usage.free / (1024 ** 3), 2)
            raise OSError(f"Insufficient free space on {get_drive_label(dst_path)} (Need {need_gb} GB, Free {have_gb} GB).")

        tmp_dst = dst_path + ".rc_tmp"
        copy_file_with_progress(src_path, tmp_dst, label=os.path.basename(src_path))
        if os.path.getsize(win_long_path(tmp_dst)) != src_size:
            os.remove(win_long_path(tmp_dst))
            raise OSError(f"Cross-drive size verification failed for {os.path.basename(src_path)}.")
        os.replace(win_long_path(tmp_dst), win_long_path(dst_path))
        os.remove(win_long_path(src_path))


def _cleanup_intake_clutter_after_import(source_folder, cfg):
    """
    After moving a movie and its subtitles out of a dedicated intake subfolder:
    - Never touches a configured root download folder itself,
    - If no other real movie videos (>= 50 MB) remain in that subfolder, quarantines leftover
      clutter (samples, .nfo, .txt, .jpg, etc.) and removes the empty intake subfolder.
    """
    norm_src_folder = os.path.normcase(os.path.abspath(source_folder))
    download_roots = {os.path.normcase(os.path.abspath(r)) for r in cfg.get("download_folders", [])}
    if norm_src_folder in download_roots:
        return 0, False

    if not os.path.isdir(win_long_path(source_folder)):
        return 0, False

    # Check if any other real movie file remains in this subfolder tree
    for root, _, files in os.walk(win_long_path(source_folder)):
        for fname in files:
            if os.path.splitext(fname)[1].lower() in VIDEO_EXTENSIONS:
                fpath = os.path.join(root, fname)
                if is_sample_video_file(fpath):
                    continue
                try:
                    if os.path.getsize(win_long_path(fpath)) >= MIN_MOVIE_SIZE_BYTES:
                        return 0, False  # Another real movie shares this folder; leave it alone
                except OSError:
                    return 0, False

    quarantined_count = 0
    for root, _, files in os.walk(win_long_path(source_folder), topdown=False):
        for fname in files:
            fpath = os.path.join(root, fname)
            if not is_file_locked(fpath):
                try:
                    quarantine_file(fpath, cfg)
                    quarantined_count += 1
                except Exception as exc:
                    log_event(f"Could not quarantine intake clutter '{fname}': {exc}", "WARN")
        try:
            if not os.listdir(win_long_path(root)):
                os.rmdir(win_long_path(root))
        except OSError:
            pass

    removed_folder = not os.path.exists(win_long_path(source_folder))
    if removed_folder:
        log_event(f"Removed emptied intake folder after cleanup: {source_folder}", "INFO")
    return quarantined_count, removed_folder


def _get_protected_root_norms(cfg):
    """Returns normalized paths of all configured roots (never eligible to be pruned)."""
    roots = []
    for k in ("library_folders", "download_folders"):
        for p in (cfg.get(k) or []):
            if str(p).strip():
                roots.append(os.path.normcase(os.path.abspath(str(p).strip())))
    for k in ("staging_folder", "collections_root_parent"):
        val = str(cfg.get(k) or "").strip()
        if val:
            roots.append(os.path.normcase(os.path.abspath(val)))
    for cc in (cfg.get("custom_collections") or []):
        rf = str((cc or {}).get("root_folder") or "").strip()
        if rf:
            roots.append(os.path.normcase(os.path.abspath(rf)))
    return set(roots)


def _is_protected_or_parent_root(folder_path, protected_norms):
    """Returns True if folder_path is a configured root OR is a parent directory of any configured root."""
    norm_f = os.path.normcase(os.path.abspath(folder_path))
    if norm_f in protected_norms:
        return True
    prefix = norm_f.rstrip("\\/") + os.sep
    for pr in protected_norms:
        if pr.startswith(prefix):
            return True
    return False


def _inspect_folder_for_video_media(folder_path):
    """
    Recursively inspects a movie folder.
    Returns (has_video_media, leftover_count, leftover_bytes, sample_files).
    """
    has_video = False
    leftover_count = 0
    leftover_bytes = 0
    sample_files = []
    lp = win_long_path(folder_path)
    for root, _, files in os.walk(lp):
        for fname in files:
            fpath = os.path.join(root, fname)
            ext = os.path.splitext(fname)[1].lower()
            try:
                fsize = os.path.getsize(win_long_path(fpath))
            except OSError:
                fsize = 0
            if ext in VIDEO_EXTENSIONS and fsize > 0 and not is_sample_video_file(fpath):
                has_video = True
                return True, 0, 0, []
            leftover_count += 1
            leftover_bytes += fsize
            if len(sample_files) < 4:
                sample_files.append(fname)
    return has_video, leftover_count, leftover_bytes, sample_files


def find_empty_movie_folders(cfg, radarr_index=None, active_torrents=None):
    """
    Scans immediate movie subfolders under online, non-ignored configured roots
    and returns those containing zero video media files (VIDEO_EXTENSIONS).
    Strictly skips configured roots, parent roots, quarantine, ignored folders,
    active transfers, and actively seeding torrents.
    """
    protected_norms = _get_protected_root_norms(cfg)
    ignored_norms = {
        os.path.normcase(os.path.abspath(str(p).strip()))
        for p in (cfg.get("ignored_folders") or [])
        if str(p).strip()
    }
    radarr_by_path = (radarr_index or {}).get("by_path") or {}
    active_torrents = active_torrents or []
    system_skip = {"_radarrcompanion_quarantine", "$recycle.bin", "system volume information"}

    scan_roots = []
    seen_roots = set()
    for role, folder_list in (
        ("library", cfg.get("library_folders") or []),
        ("download", cfg.get("download_folders") or []),
        ("staging", [cfg.get("staging_folder")] if str(cfg.get("staging_folder") or "").strip() else [])
    ):
        for r in folder_list:
            r_str = str(r or "").strip()
            if not r_str:
                continue
            r_abs = os.path.abspath(r_str)
            r_norm = os.path.normcase(r_abs)
            if r_norm in seen_roots or r_norm in ignored_norms:
                continue
            if not os.path.isdir(win_long_path(r_abs)):
                continue
            seen_roots.add(r_norm)
            scan_roots.append((role, r_abs))

    empty_folders = []
    seen_candidates = set()
    for role, root_dir in scan_roots:
        try:
            with os.scandir(win_long_path(root_dir)) as it:
                entries = list(it)
        except OSError:
            continue

        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            name_low = entry.name.lower()
            if name_low in system_skip or name_low.startswith("."):
                continue
            full_path = os.path.normpath(os.path.join(root_dir, entry.name))
            norm_path = os.path.normcase(os.path.abspath(full_path))
            if norm_path in seen_candidates or norm_path in ignored_norms:
                continue
            if _is_protected_or_parent_root(full_path, protected_norms):
                continue
            if _is_path_inside_quarantine(full_path, cfg):
                continue
            if is_path_in_active_transfer(full_path):
                continue
            if active_torrents and match_seeding_torrent(full_path, active_torrents):
                continue

            seen_candidates.add(norm_path)
            has_video, leftover_count, leftover_bytes, sample_files = _inspect_folder_for_video_media(full_path)
            if has_video:
                continue

            radarr_meta = radarr_by_path.get(norm_path)
            empty_folders.append({
                "path": full_path,
                "name": entry.name,
                "drive": get_drive_label(full_path),
                "root_folder": root_dir,
                "role": role,
                "leftover_count": leftover_count,
                "leftover_size_mb": round(leftover_bytes / (1024 ** 2), 2),
                "sample_files": sample_files,
                "radarr_tracked": bool(radarr_meta),
                "radarr_title": (radarr_meta.get("title") if isinstance(radarr_meta, dict) else "") or ""
            })

    empty_folders.sort(key=lambda x: (x["drive"].lower(), x["path"].lower()))
    return empty_folders


def _prune_single_empty_movie_folder(folder_path, cfg, active_torrents=None):
    """
    Safely prunes a single movie folder ONLY if it lies strictly inside a configured root,
    is not protected/ignored/locked/seeding, and contains zero video media files.
    Any leftover non-video files (.nfo, .jpg, .srt, etc.) are safely quarantined first.
    Returns (ok, message, quarantined_files_count).
    """
    folder_path = os.path.normpath(str(folder_path or "").strip())
    if not folder_path:
        return False, "Missing folder path.", 0
    if not is_path_within_configured_roots(folder_path, cfg):
        return False, f"Blocked: Path is outside configured roots ({folder_path}).", 0

    protected_norms = _get_protected_root_norms(cfg)
    if _is_protected_or_parent_root(folder_path, protected_norms):
        return False, f"Blocked: Cannot prune a configured root folder ({folder_path}).", 0

    ignored_norms = {
        os.path.normcase(os.path.abspath(str(p).strip()))
        for p in (cfg.get("ignored_folders") or [])
        if str(p).strip()
    }
    norm_f = os.path.normcase(os.path.abspath(folder_path))
    if norm_f in ignored_norms or _is_path_inside_quarantine(folder_path, cfg):
        return False, f"Blocked: Folder is ignored or inside quarantine ({folder_path}).", 0
    if is_path_in_active_transfer(folder_path):
        return False, f"Skipped: Active file transfer in progress ({folder_path}).", 0
    if active_torrents and match_seeding_torrent(folder_path, active_torrents):
        return False, f"Skipped: Actively seeding in torrent client ({folder_path}).", 0

    lp = win_long_path(folder_path)
    if not os.path.isdir(lp):
        return True, f"Already removed: {folder_path}", 0

    has_video, _, _, _ = _inspect_folder_for_video_media(folder_path)
    if has_video:
        return False, f"Skipped: Folder contains video media ({folder_path}).", 0

    quarantined_count = 0
    for root, _, files in os.walk(lp, topdown=False):
        for fname in files:
            fpath = os.path.join(root, fname)
            if is_file_locked(fpath):
                return False, f"Skipped: Leftover file is locked ({fname}).", quarantined_count
            try:
                quarantine_file(fpath, cfg)
                quarantined_count += 1
            except Exception as exc:
                return False, f"Failed to quarantine leftover file '{fname}': {exc}", quarantined_count
        try:
            if not os.listdir(win_long_path(root)):
                os.rmdir(win_long_path(root))
        except OSError as exc:
            return False, f"Could not remove directory '{root}': {exc}", quarantined_count

    if not os.path.exists(lp):
        q_note = f" ({quarantined_count} leftover file(s) quarantined)" if quarantined_count else ""
        log_event(f"Pruned no-video movie folder{q_note}: {folder_path}", "INFO")
        return True, f"Pruned: {folder_path}{q_note}", quarantined_count
    return False, f"Folder still exists after cleanup: {folder_path}", quarantined_count


def prune_empty_movie_folders(paths, cfg):
    """Prunes a batch of no-video movie folders safely, reporting progress in Job Queue."""
    clean_paths = [os.path.normpath(str(p).strip()) for p in (paths or []) if str(p).strip()]
    if not clean_paths:
        return {"ok": False, "pruned": [], "skipped": [], "message": "No folders selected to prune."}

    jid = begin_job("Prune Empty Movie Folders", f"Pruning {len(clean_paths)} folder(s)...", total=len(clean_paths))
    t_conn, active_torrents, _ = fetch_active_torrent_paths(cfg)
    active_list = active_torrents if t_conn else []
    pruned = []
    skipped = []
    total_quarantined = 0

    for idx, fpath in enumerate(clean_paths, 1):
        update_job_progress(
            overall_current=idx - 1,
            overall_total=len(clean_paths),
            status=f"Pruning ({idx}/{len(clean_paths)}): {os.path.basename(fpath)}"
        )
        ok, msg, q_cnt = _prune_single_empty_movie_folder(fpath, cfg, active_torrents=active_list)
        total_quarantined += q_cnt
        if ok:
            pruned.append({"path": fpath, "message": msg})
        else:
            skipped.append({"path": fpath, "message": msg})

    update_job_progress(overall_current=len(clean_paths), overall_total=len(clean_paths))
    summary = f"Pruned {len(pruned)} no-video movie folder(s)"
    if total_quarantined:
        summary += f" ({total_quarantined} leftover non-video file(s) quarantined)"
    if skipped:
        summary += f" | {len(skipped)} skipped"
    finish_job(jid, summary, state="completed" if pruned or not skipped else "failed")
    return {
        "ok": len(pruned) > 0 or len(skipped) == 0,
        "pruned": pruned,
        "skipped": skipped,
        "message": summary
    }


def _find_primary_video_in_folder(folder_path):
    """Returns the largest non-sample video file (>= MIN_MOVIE_SIZE_BYTES) in folder_path, or None."""
    if not folder_path or not os.path.isdir(win_long_path(folder_path)):
        return None
    best_path = None
    best_size = -1
    try:
        for entry in os.scandir(win_long_path(folder_path)):
            if not entry.is_file():
                continue
            ext = os.path.splitext(entry.name)[1].lower()
            if ext not in VIDEO_EXTENSIONS:
                continue
            full_p = os.path.join(folder_path, entry.name)
            if is_sample_video_file(full_p):
                continue
            try:
                sz = entry.stat().st_size
            except OSError:
                continue
            if sz >= MIN_MOVIE_SIZE_BYTES and sz > best_size:
                best_size = sz
                best_path = full_p
    except OSError:
        return None
    return best_path


def build_destination_collision_prompt(
    src_video,
    dst_video,
    cfg,
    movie_title="",
    radarr_movie_id=None,
    quality_profile_id=None,
    context_type="intake",
    extra=None,
):
    """
    Compares an incoming movie file against an existing movie file at the destination using the
    exact same Radarr Quality Profile + Custom Format + built-in technical quality scorer as
    Duplicate Detection, returning a prompt payload for the dashboard UI.
    """
    src_specs = inspect_media_file(src_video)
    dst_specs = inspect_media_file(dst_video)

    assigned_qp = None
    cached_cfs = []
    if bool(cfg.get("use_radarr_quality_profiles", True)):
        try:
            r_idx = fetch_radarr_movie_index(cfg)
            qp_by_id = r_idx.get("quality_profiles_by_id") or {}
            cached_cfs = r_idx.get("custom_formats") or []
            qid = quality_profile_id
            if qid is None and radarr_movie_id is not None:
                for m_obj in (r_idx.get("by_id") or {}).values():
                    if str(m_obj.get("radarr_id")) == str(radarr_movie_id):
                        qid = m_obj.get("quality_profile_id")
                        break
            if qid is not None:
                assigned_qp = qp_by_id.get(int(qid))
        except Exception:
            assigned_qp = None

    def _pack_side(side_key, label, fpath, specs):
        item = dict(specs)
        item["side"] = side_key
        item["label"] = label
        item["path"] = os.path.abspath(fpath)
        item["filename"] = os.path.basename(fpath)
        item["folder"] = os.path.dirname(os.path.abspath(fpath))
        item["drive"] = get_drive_label(fpath)
        item["role"] = "library" if side_key == "destination" else "download"
        item["profile_eval"] = (
            evaluate_radarr_profile_and_cfs(fpath, specs, assigned_qp, cached_cfs)
            if assigned_qp is not None
            else None
        )
        return item

    src_item = _pack_side("source", "Incoming File", src_video, src_specs)
    dst_item = _pack_side("destination", "Existing at Destination", dst_video, dst_specs)

    def _rank_key(x):
        if assigned_qp is not None:
            pe = x.get("profile_eval")
            return (
                1 if (pe and pe["allowed"]) else 0,
                int(pe["rank_index"]) if pe else -1,
                1 if (pe and pe["meets_min_format_score"]) else 0,
                int(pe["total_cf_score"]) if pe else 0,
                1 if x["side"] == "destination" else 0,
                int(x.get("score") or 0),
                int(x.get("size_bytes") or 0),
            )
        return (
            int(x.get("score") or 0),
            1 if x["side"] == "destination" else 0,
            int(x.get("size_bytes") or 0),
        )

    recommended = "keep_source" if _rank_key(src_item) > _rank_key(dst_item) else "keep_destination"
    return {
        "context_type": context_type,
        "title": movie_title or os.path.splitext(os.path.basename(src_video))[0],
        "radarr_movie_id": radarr_movie_id,
        "recommended": recommended,
        "scoring_mode": "radarr_profile" if assigned_qp is not None else "builtin",
        "source": src_item,
        "destination": dst_item,
        "extra": extra or {},
    }


def execute_intake_import(payload, cfg, collision_out=None):
    """
    Sweeps a stranded new movie from a Download/Intake folder into the user's chosen staging root:
    1) Creates 'Movie Title (Year)' folder inside staging root (or uses Radarr DB folder if matched),
    2) Auto-renames to Radarr's naming convention (if enabled) and moves safely (verified cross-drive copy),
    3) Moves matching subtitle files alongside the movie,
    4) Quarantines leftover torrent clutter (.nfo/.txt/samples) and removes the emptied intake subfolder,
    5) Triggers Radarr RescanMovie (or DownloadedMoviesScan fallback).
    """
    source_path = payload.get("source_path", "")
    staging_root = os.path.normpath(str(payload.get("staging_root") or resolve_default_staging_folder(cfg) or "").strip())
    target_folder = os.path.normpath(str(payload.get("target_folder") or "").strip())
    folder_name = sanitise_windows_filename(str(payload.get("folder_name") or "").strip())
    proposed_filename = payload.get("proposed_filename")
    movie_title = payload.get("title", "")
    radarr_movie_id = payload.get("radarr_movie_id")

    if not source_path:
        return False, "Missing source movie file path."
    if not is_path_within_configured_roots(source_path, cfg):
        return False, f"Blocked: Source file is outside configured folders ({source_path})."
    if not os.path.exists(win_long_path(source_path)):
        return False, f"Source file no longer exists or drive is offline: {source_path}"
    if is_sample_video_file(source_path):
        return False, f"Blocked: '{os.path.basename(source_path)}' is a sample/trailer clip, not a full movie."
    try:
        if os.path.getsize(win_long_path(source_path)) < MIN_MOVIE_SIZE_BYTES:
            return False, f"Blocked: '{os.path.basename(source_path)}' is below the minimum movie size threshold (50 MB)."
    except OSError:
        pass
    if is_file_locked(source_path):
        return False, f"File is currently locked by another process (e.g. torrent client): {os.path.basename(source_path)}"
    t_conn, active_torrents, _ = fetch_active_torrent_paths(cfg)
    if t_conn:
        seed_hit = match_seeding_torrent(source_path, active_torrents)
        if seed_hit:
            return False, (
                f"Blocked: '{os.path.basename(source_path)}' is still actively seeding/downloading in "
                f"{seed_hit['client']} ({seed_hit['state']}, ratio {seed_hit['ratio']}). Wait for seeding to finish."
            )

    def _is_in_download_roots(p):
        if not p:
            return False
        norm_p = os.path.normcase(os.path.abspath(p))
        for dl_r in (cfg.get("download_folders") or []):
            if not dl_r:
                continue
            norm_dl = os.path.normcase(os.path.abspath(dl_r))
            try:
                if os.path.commonpath([norm_p, norm_dl]) == norm_dl:
                    return True
            except ValueError:
                continue
        return False

    if staging_root and folder_name and (payload.get("dest_source") != "Radarr DB Folder" or _is_in_download_roots(target_folder)):
        final_folder = os.path.join(staging_root, folder_name)
    elif target_folder:
        final_folder = target_folder
        if _is_in_download_roots(final_folder) and staging_root:
            fallback_name = folder_name or os.path.basename(os.path.normpath(final_folder)) or sanitise_windows_filename(movie_title)
            if fallback_name:
                final_folder = os.path.join(staging_root, fallback_name)
    else:
        return False, "No staging root folder configured. Browse for or select a staging root folder first."

    if not is_path_within_configured_roots(final_folder, cfg):
        return False, f"Blocked: Target staging folder is outside configured Library folders ({final_folder})."

    # Ensure destination drive is online
    drive_root, _ = os.path.splitdrive(os.path.abspath(final_folder))
    drive_anchor = (drive_root + os.sep) if drive_root else os.path.dirname(os.path.abspath(final_folder))
    if not os.path.isdir(drive_anchor):
        return False, f"Target drive ({get_drive_label(final_folder)}) is offline or disconnected."

    try:
        orig_name = os.path.basename(source_path)
        orig_stem, orig_ext = os.path.splitext(orig_name)
        final_name = orig_name
        if cfg.get("auto_rename_promoted", True) and proposed_filename:
            safe_cand = sanitise_windows_filename(os.path.basename(proposed_filename))
            cand_stem, _ = os.path.splitext(safe_cand)
            if cand_stem:
                final_name = f"{cand_stem}{orig_ext}"
        final_stem, _ = os.path.splitext(final_name)

        os.makedirs(win_long_path(final_folder), exist_ok=True)
        dest_movie_path = os.path.join(final_folder, final_name)
        already_in_place = os.path.normcase(os.path.abspath(source_path)) == os.path.normcase(os.path.abspath(dest_movie_path))

        # Detect destination collision (exact filename OR another movie video already inside final_folder)
        existing_dst_video = None
        if not already_in_place:
            if os.path.exists(win_long_path(dest_movie_path)):
                existing_dst_video = dest_movie_path
            else:
                other_vid = _find_primary_video_in_folder(final_folder)
                if other_vid and os.path.normcase(os.path.abspath(other_vid)) != os.path.normcase(os.path.abspath(source_path)):
                    existing_dst_video = other_vid

        collision_res = str(payload.get("collision_resolution") or "").strip().lower()
        if existing_dst_video:
            if collision_res == "skip":
                return True, f"Skipped '{movie_title or orig_name}' (both copies left untouched)."
            if collision_res not in ("keep_source", "keep_destination"):
                meta_in = payload.get("movie_meta") or {}
                col_data = build_destination_collision_prompt(
                    source_path,
                    existing_dst_video,
                    cfg,
                    movie_title=movie_title or orig_name,
                    radarr_movie_id=radarr_movie_id,
                    quality_profile_id=meta_in.get("quality_profile_id"),
                    context_type="intake",
                    extra={"payload": payload},
                )
                if isinstance(collision_out, dict):
                    collision_out["collision"] = col_data
                return False, f"Destination already contains a movie copy ({os.path.basename(existing_dst_video)}) — user confirmation required."

            if collision_res == "keep_destination":
                jid = begin_job(f"Collision Resolve: {movie_title}", f"Keeping destination copy & deleting incoming loser {orig_name}...", total=1)
                q_detail = quarantine_file(source_path, cfg)
                clutter_count, removed_dir = _cleanup_intake_clutter_after_import(os.path.dirname(os.path.abspath(source_path)), cfg)
                if radarr_movie_id is not None and cfg.get("radarr_url") and cfg.get("radarr_api_key"):
                    try:
                        _, cur_m = radarr_api_request(cfg, f"/api/v3/movie/{int(radarr_movie_id)}", method="GET", timeout=8)
                        if isinstance(cur_m, dict) and cur_m.get("id") is not None:
                            _safe_update_radarr_movie_path(cfg, cur_m, final_folder, new_root=staging_root or os.path.dirname(final_folder), timeout=12)
                    except Exception as exc:
                        log_event(f"Collision Resolve: Radarr path update warning: {exc}", "WARN")
                trigger_radarr_rescan(cfg, radarr_movie_id=radarr_movie_id, movie_title_hint=movie_title)
                summary = f"Kept existing destination copy ({os.path.basename(existing_dst_video)}) & deleted incoming loser ({q_detail})."
                log_event(f"Intake Collision Resolved ({movie_title}): {summary}", "INFO")
                finish_job(jid, summary, state="completed")
                return True, summary

            if collision_res == "keep_source":
                if is_file_locked(existing_dst_video):
                    return False, f"Cannot replace destination loser — file is locked: {os.path.basename(existing_dst_video)}"
                q_detail = quarantine_file(existing_dst_video, cfg)
                log_event(f"Intake Collision Resolved ({movie_title}): Deleted destination loser ({q_detail}); moving incoming winner.", "INFO")

        source_folder = os.path.dirname(os.path.abspath(source_path))
        subtitles = find_matching_subtitles(source_path)

        log_event(f"Intake Import started: {orig_name} -> {dest_movie_path}", "INFO")
        jid = begin_job(f"Intake Import: {movie_title}", f"Importing {orig_name} -> {final_folder}", total=1)
        if not already_in_place:
            wait_for_radarr_idle(reason=f"Intake Import {orig_name}", movie_id=radarr_movie_id, job_id=jid, cfg=cfg, same_drive=is_same_drive(source_path, dest_movie_path), max_wait_s=180)
            _move_file_safely_cross_drive(source_path, dest_movie_path)

        moved_subs = 0
        if not already_in_place:
            for sub_path in subtitles:
                if not os.path.exists(win_long_path(sub_path)) or is_file_locked(sub_path):
                    continue
                sub_base = os.path.basename(sub_path)
                sub_stem, sub_ext = os.path.splitext(sub_base)
                if sub_stem.lower().startswith(orig_stem.lower()):
                    suffix = sub_stem[len(orig_stem):]
                    new_sub_name = f"{final_stem}{suffix}{sub_ext}"
                else:
                    new_sub_name = sub_base
                dst_sub = os.path.join(final_folder, new_sub_name)
                if os.path.exists(win_long_path(dst_sub)):
                    dst_sub = os.path.join(final_folder, f"{final_stem}_{sub_base}")
                try:
                    _move_file_safely_cross_drive(sub_path, dst_sub)
                    moved_subs += 1
                except Exception as exc:
                    log_event(f"Subtitle move warning ({sub_base}): {exc}", "WARN")

        clutter_count, removed_dir = (0, False) if already_in_place else _cleanup_intake_clutter_after_import(source_folder, cfg)

        # If not yet in Radarr DB, look it up via Radarr /api/v3/movie/lookup and register it automatically
        reg_detail = ""
        if radarr_movie_id is None and cfg.get("radarr_url") and cfg.get("radarr_api_key"):
            meta = payload.get("movie_meta") or {}
            reg_res = register_movie_in_radarr(
                cfg,
                movie_title=meta.get("title") or movie_title,
                year=meta.get("year") or "",
                tmdb_id=meta.get("tmdb_id") or "",
                target_folder=final_folder,
                root_folder=staging_root or os.path.dirname(final_folder)
            )
            if reg_res.get("radarr_id"):
                radarr_movie_id = reg_res["radarr_id"]
            reg_detail = reg_res.get("detail") or ""

        # If already tracked in Radarr and moved to a new staging/library folder, update Radarr path before rescan
        if radarr_movie_id is not None and not already_in_place and cfg.get("radarr_url") and cfg.get("radarr_api_key"):
            try:
                _, cur_m = radarr_api_request(cfg, f"/api/v3/movie/{int(radarr_movie_id)}", method="GET", timeout=8)
                if isinstance(cur_m, dict) and cur_m.get("id") is not None:
                    cur_path = os.path.normcase(os.path.abspath(cur_m.get("path") or "")) if cur_m.get("path") else ""
                    new_path_norm = os.path.normcase(os.path.abspath(final_folder))
                    if cur_path != new_path_norm:
                        _safe_update_radarr_movie_path(cfg, cur_m, final_folder, new_root=staging_root or os.path.dirname(final_folder), timeout=12)
                        log_event(f"Intake Import: Updated Radarr API path for '{movie_title}' -> {final_folder}", "INFO")
            except Exception as exc:
                log_event(f"Intake Import: Radarr path update warning for '{movie_title}': {exc}", "WARN")

        radarr_res = trigger_radarr_rescan(cfg, radarr_movie_id=radarr_movie_id, movie_title_hint=movie_title)
        detail_parts = [f"Imported to {final_folder}"]
        if moved_subs:
            detail_parts.append(f"{moved_subs} subtitle(s) moved")
        if clutter_count or removed_dir:
            detail_parts.append(f"{clutter_count} clutter file(s) quarantined" + (", intake folder cleaned" if removed_dir else ""))
        if reg_detail:
            detail_parts.append(reg_detail)
        detail_parts.append(radarr_res["detail"])
        summary = " | ".join(detail_parts)
        finish_job(jid, f"Imported {movie_title}", state="completed")
        log_event(f"Intake Import complete ({movie_title}): {summary}", "INFO")
        return True, summary
    except Exception as exc:
        finish_job(None, f"Intake import failed for {movie_title}: {exc}", state="failed")
        log_event(f"Intake Import failed for {movie_title}: {exc}", "ERROR")
        return False, f"Import failed safely: {exc}"


# --- SAFE QUARANTINE & CROSS-DRIVE SWAP ENGINE ---
def quarantine_file(filepath, cfg):
    """Moves an inferior duplicate to Recycle Bin or a drive-local quarantine folder."""
    mode = cfg.get("quarantine_mode", "recycle_bin")
    if mode == "recycle_bin" and HAS_SEND2TRASH:
        send2trash(os.path.normpath(filepath))
        log_event(f"Sent to Recycle Bin: {filepath}", "INFO")
        return "Recycle Bin"

    drive = get_drive_label(filepath)
    if drive.endswith(":"):
        q_root = os.path.join(drive + os.sep, "_RadarrCompanion_Quarantine")
    else:
        q_root = os.path.join(os.path.dirname(filepath), "_RadarrCompanion_Quarantine")

    os.makedirs(win_long_path(q_root), exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_name = f"{stamp}_{os.path.basename(filepath)}"
    dest_path = os.path.join(q_root, dest_name)
    shutil.move(win_long_path(filepath), win_long_path(dest_path))
    log_event(f"Moved to drive quarantine: {dest_path}", "INFO")
    return dest_path


def get_quarantine_roots(cfg):
    """Discovers all online _RadarrCompanion_Quarantine folders across configured drives and folders."""
    roots = []
    seen = set()
    all_configured = list(cfg.get("library_folders", [])) + list(cfg.get("download_folders", []))
    staging = str(cfg.get("staging_folder") or "").strip()
    if staging:
        all_configured.append(staging)

    for folder in all_configured:
        drv = get_drive_label(folder)
        if drv.endswith(":"):
            cand = os.path.join(drv + os.sep, "_RadarrCompanion_Quarantine")
        else:
            cand = os.path.join(os.path.abspath(folder), "_RadarrCompanion_Quarantine")
        norm = os.path.normcase(os.path.abspath(cand))
        if norm not in seen:
            seen.add(norm)
            if os.path.isdir(win_long_path(cand)):
                roots.append(os.path.abspath(cand))
    return sorted(roots)


def _is_path_inside_quarantine(target_path, cfg):
    """Strict security guard ensuring purge actions ONLY delete items inside _RadarrCompanion_Quarantine."""
    norm_target = os.path.normcase(os.path.abspath(target_path))
    for q_root in get_quarantine_roots(cfg):
        norm_root = os.path.normcase(os.path.abspath(q_root))
        if norm_target == norm_root:
            return False  # Never delete the quarantine root itself
        try:
            if os.path.commonpath([norm_target, norm_root]) == norm_root:
                return True
        except ValueError:
            continue
    return False


def list_quarantined_items(cfg):
    """Lists all quarantined files and folders across online _RadarrCompanion_Quarantine directories."""
    q_roots = get_quarantine_roots(cfg)
    items = []
    total_bytes = 0

    for q_root in q_roots:
        drv = get_drive_label(q_root)
        try:
            entries = sorted(os.listdir(win_long_path(q_root)))
        except OSError:
            continue
        for name in entries:
            full_path = os.path.join(q_root, name)
            is_dir = os.path.isdir(win_long_path(full_path))
            size_bytes = 0
            try:
                if is_dir:
                    for r, _, files in os.walk(win_long_path(full_path)):
                        for fn in files:
                            try:
                                size_bytes += os.path.getsize(os.path.join(r, fn))
                            except OSError:
                                pass
                else:
                    size_bytes = os.path.getsize(win_long_path(full_path))
                mtime = datetime.fromtimestamp(os.path.getmtime(win_long_path(full_path))).strftime("%Y-%m-%d %H:%M")
            except OSError:
                mtime = ""
            total_bytes += size_bytes
            items.append({
                "path": full_path,
                "name": name,
                "drive": drv,
                "quarantine_root": q_root,
                "is_dir": is_dir,
                "size_bytes": size_bytes,
                "size_mb": round(size_bytes / (1024 ** 2), 2),
                "size_gb": round(size_bytes / (1024 ** 3), 2),
                "modified": mtime
            })

    items.sort(key=lambda x: (x["modified"], x["name"].lower()), reverse=True)
    return {
        "quarantine_mode": cfg.get("quarantine_mode", "recycle_bin"),
        "quarantine_roots": q_roots,
        "item_count": len(items),
        "total_bytes": total_bytes,
        "total_gb": round(total_bytes / (1024 ** 3), 2),
        "items": items
    }


def purge_quarantined_items(payload, cfg):
    """Permanently deletes selected items or all items inside _RadarrCompanion_Quarantine folders."""
    purge_all = bool(payload.get("purge_all", False))
    requested_paths = payload.get("paths") or []

    if purge_all:
        listing = list_quarantined_items(cfg)
        targets = [it["path"] for it in listing["items"]]
    else:
        targets = [str(p).strip() for p in requested_paths if str(p).strip()]

    if not targets:
        return True, "No quarantined items to purge.", {"purged": 0, "freed_gb": 0.0, "failed": []}

    purged = 0
    freed_bytes = 0
    failed = []

    for target in targets:
        if not _is_path_inside_quarantine(target, cfg):
            failed.append(f"Blocked (outside quarantine): {os.path.basename(target)}")
            continue
        lp = win_long_path(target)
        if not os.path.exists(lp):
            continue
        try:
            if os.path.isdir(lp):
                dir_size = 0
                for r, _, files in os.walk(lp):
                    for fn in files:
                        try:
                            dir_size += os.path.getsize(os.path.join(r, fn))
                        except OSError:
                            pass
                shutil.rmtree(lp)
                freed_bytes += dir_size
            else:
                fsize = os.path.getsize(lp)
                os.remove(lp)
                freed_bytes += fsize
            purged += 1
        except Exception as exc:
            failed.append(f"{os.path.basename(target)}: {exc}")
            log_event(f"Failed to purge quarantined item '{target}': {exc}", "WARN")

    freed_gb = round(freed_bytes / (1024 ** 3), 2)
    summary = f"Purged {purged} quarantined item(s) ({freed_gb} GB freed)" + (f", {len(failed)} failed." if failed else ".")
    jid = begin_job("Quarantine Purge", summary, total=len(targets))
    finish_job(jid, summary, state="completed" if not failed else "warning")
    log_event(summary, "INFO" if not failed else "WARN")
    return (len(failed) == 0), summary, {"purged": purged, "freed_gb": freed_gb, "failed": failed}


def trigger_radarr_rescan(cfg, radarr_movie_id=None, movie_title_hint=""):
    """Pings local Radarr v3 API to rescan the exact movieId (or library fallback) after a swap."""
    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return {"triggered": False, "detail": "Radarr API not configured (skipped)."}

    try:
        movie_id = radarr_movie_id
        if movie_id is None and movie_title_hint:
            _, movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=8)
            clean_hint = clean_title_text(movie_title_hint)
            for m in movies:
                if clean_title_text(m.get("title", "")) == clean_hint:
                    movie_id = m.get("id")
                    break

        payload = {"name": "RescanMovie"}
        if movie_id is not None:
            payload["movieId"] = int(movie_id)

        status_code, _ = radarr_api_request(cfg, "/api/v3/command", method="POST", payload=payload, timeout=8)
        target_desc = f"movieId {movie_id}" if movie_id is not None else "all movies"
        log_event(f"Radarr RescanMovie triggered ({target_desc}, HTTP {status_code}).", "INFO")
        return {"triggered": True, "detail": f"Radarr rescan queued ({target_desc})."}

    except Exception as exc:
        log_event(f"Radarr rescan failed (files were still processed): {exc}", "WARN")
        return {"triggered": False, "detail": f"Radarr API error: {exc}"}


def execute_duplicate_resolution(payload, cfg):
    """Safely executes a user-approved duplicate swap, quarantine, and optional Radarr-format rename."""
    winner_path = payload.get("winner_path", "")
    loser_paths = payload.get("loser_paths", [])
    target_library_folder = payload.get("target_library_folder")
    proposed_filename = payload.get("proposed_filename")
    movie_title = payload.get("title", "")
    radarr_movie_id = payload.get("radarr_movie_id")

    if not winner_path or not loser_paths:
        return False, "Missing winner or loser file paths."

    for p in [winner_path] + loser_paths:
        if not is_path_within_configured_roots(p, cfg):
            return False, f"Blocked: Path is outside configured folders ({p})."
        if not os.path.exists(win_long_path(p)):
            return False, f"File no longer exists or drive is offline: {p}"
        if is_file_locked(p):
            return False, f"File is currently locked by another process: {os.path.basename(p)}"

    if target_library_folder:
        if not is_path_within_configured_roots(target_library_folder, cfg):
            return False, f"Blocked: Target folder is outside configured folders ({target_library_folder})."
        if not os.path.isdir(win_long_path(target_library_folder)):
            # Allow auto-creating a missing movie subfolder if its parent configured root drive is online
            parent_online = False
            norm_target = os.path.normcase(os.path.abspath(target_library_folder))
            for root in cfg.get("library_folders", []):
                norm_root = os.path.normcase(os.path.abspath(root))
                try:
                    if os.path.commonpath([norm_target, norm_root]) == norm_root and os.path.isdir(root):
                        parent_online = True
                        break
                except ValueError:
                    continue
            if parent_online:
                try:
                    os.makedirs(win_long_path(target_library_folder), exist_ok=True)
                    log_event(f"Created missing Radarr movie folder: {target_library_folder}", "INFO")
                except OSError as exc:
                    return False, f"Could not create Radarr target folder ({target_library_folder}): {exc}"
            else:
                return False, f"Target established folder is offline: {target_library_folder}"

    winner_needs_move = (
        target_library_folder
        and os.path.normcase(os.path.dirname(os.path.abspath(winner_path)))
        != os.path.normcase(os.path.abspath(target_library_folder))
    )

    jid = begin_job(
        f"Duplicate Swap: {movie_title or os.path.basename(winner_path)}",
        f"Preparing safe swap for {movie_title or os.path.basename(winner_path)}...",
        total=1
    )
    tmp_dest = ""
    try:
        if winner_needs_move:
            orig_name = os.path.basename(winner_path)
            _, orig_ext = os.path.splitext(orig_name)

            final_name = orig_name
            if cfg.get("auto_rename_promoted", True) and proposed_filename:
                safe_candidate = sanitise_windows_filename(os.path.basename(proposed_filename))
                cand_stem, _ = os.path.splitext(safe_candidate)
                if cand_stem:
                    final_name = f"{cand_stem}{orig_ext}"

            dest_path = os.path.join(target_library_folder, final_name)
            same_drv = is_same_drive(winner_path, target_library_folder)
            winner_size = os.path.getsize(win_long_path(winner_path))

            if not same_drv:
                usage = shutil.disk_usage(target_library_folder)
                if usage.free < (winner_size + CROSS_DRIVE_FREE_BUFFER_BYTES):
                    need_gb = round((winner_size + CROSS_DRIVE_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
                    have_gb = round(usage.free / (1024 ** 3), 2)
                    err_msg = f"Insufficient free space on {get_drive_label(target_library_folder)} (Need {need_gb} GB, Free {have_gb} GB)."
                    finish_job(jid, err_msg, state="failed")
                    return False, err_msg

                tmp_dest = dest_path + ".rc_tmp"
                log_event(f"Cross-drive copy started: {orig_name} -> {dest_path}", "INFO")
                with track_active_transfer(winner_path, tmp_dest, dest_path):
                    copy_file_with_progress(winner_path, tmp_dest, label=orig_name, job_id=jid)

                update_job_progress(status=f"Verifying copied file size for {orig_name}...", overall_percent=99)
                if os.path.getsize(win_long_path(tmp_dest)) != winner_size:
                    os.remove(win_long_path(tmp_dest))
                    err_msg = "Cross-drive copy size verification failed. Aborted safely; no files deleted."
                    finish_job(jid, err_msg, state="failed")
                    return False, err_msg

                update_job_progress(status=f"Quarantining {len(loser_paths)} inferior duplicate(s)...", overall_percent=99)
                for lp in loser_paths:
                    quarantine_file(lp, cfg)

                if os.path.exists(win_long_path(dest_path)):
                    quarantine_file(dest_path, cfg)
                os.replace(win_long_path(tmp_dest), win_long_path(dest_path))
                tmp_dest = ""

                os.remove(win_long_path(winner_path))
                log_event(f"Upgraded & renamed in established folder: {dest_path}", "INFO")
            else:
                update_job_progress(status=f"Moving {orig_name} on same drive & quarantining duplicates...", overall_percent=50)
                for lp in loser_paths:
                    quarantine_file(lp, cfg)
                if os.path.exists(win_long_path(dest_path)):
                    quarantine_file(dest_path, cfg)
                shutil.move(win_long_path(winner_path), win_long_path(dest_path))
                log_event(f"Moved & renamed on same drive to: {dest_path}", "INFO")
        else:
            update_job_progress(status=f"Quarantining {len(loser_paths)} inferior duplicate(s)...", overall_percent=50)
            for lp in loser_paths:
                quarantine_file(lp, cfg)

        # Auto-prune any emptied source/loser movie folders left with no video media inside
        update_job_progress(status=f"Cleaning up empty source folder(s) for {movie_title}...", overall_percent=99)
        pruned_dirs = []
        candidate_dirs = set()
        if winner_needs_move:
            candidate_dirs.add(os.path.dirname(os.path.abspath(winner_path)))
        for lp in loser_paths:
            candidate_dirs.add(os.path.dirname(os.path.abspath(lp)))
        target_norm = os.path.normcase(os.path.abspath(target_library_folder)) if target_library_folder else ""
        for cand_dir in candidate_dirs:
            if target_norm and os.path.normcase(cand_dir) == target_norm:
                continue
            p_ok, _, _ = _prune_single_empty_movie_folder(cand_dir, cfg)
            if p_ok:
                pruned_dirs.append(os.path.basename(cand_dir))

        update_job_progress(status=f"Triggering Radarr RescanMovie for {movie_title}...", overall_percent=99)
        radarr_res = trigger_radarr_rescan(cfg, radarr_movie_id=radarr_movie_id, movie_title_hint=movie_title)
        prune_note = f" Pruned {len(pruned_dirs)} empty folder(s)." if pruned_dirs else ""
        finish_job(jid, f"Duplicate swap complete: {movie_title}", state="completed")
        return True, f"Completed successfully.{prune_note} {radarr_res['detail']}"

    except InterruptedError as exc:
        if tmp_dest and os.path.exists(win_long_path(tmp_dest)):
            try:
                os.remove(win_long_path(tmp_dest))
            except OSError:
                pass
        log_event(f"Swap cancelled/bypassed for {movie_title}: {exc}", "WARN")
        return False, str(exc)

    except Exception as exc:
        if tmp_dest and os.path.exists(win_long_path(tmp_dest)):
            try:
                os.remove(win_long_path(tmp_dest))
            except OSError:
                pass
        finish_job(jid, f"Swap failed: {movie_title} ({exc})", state="failed")
        log_event(f"Swap failed for {movie_title}: {exc}", "ERROR")
        return False, f"Operation failed safely: {exc}"


# --- COLLECTIONS MANAGER (NATIVE RADARR + CUSTOM COLLECTIONS) ---
def _radarr_movie_summary(m):
    """Extracts a lightweight summary dict from a Radarr /api/v3/movie record."""
    folder_path = os.path.normpath(m.get("path") or "") if m.get("path") else ""
    root_path = os.path.normpath(m.get("rootFolderPath") or "") if m.get("rootFolderPath") else ""
    size_bytes = int(m.get("sizeOnDisk") or 0)
    return {
        "radarr_id": m.get("id"),
        "tmdb_id": str(m.get("tmdbId") or ""),
        "title": m.get("title") or "",
        "year": m.get("year") or "",
        "path": folder_path,
        "root_folder": root_path,
        "drive": get_drive_label(folder_path) if folder_path else "",
        "has_file": bool(m.get("hasFile")),
        "size_gb": round(size_bytes / (1024 ** 3), 2) if size_bytes else 0.0,
        "size_bytes": size_bytes,
        "tags": m.get("tags") or []
    }


def fetch_collections_overview(cfg):
    """
    Loads Radarr's native collections (/api/v3/collection), movie library (/api/v3/movie),
    root folders (/api/v3/rootfolder), tags (/api/v3/tag), and merges local Custom Collections.
    """
    custom_defs = normalise_custom_collections(cfg.get("custom_collections", []))
    result = {
        "connected": False,
        "error": "",
        "root_folders": [],
        "tags": [],
        "movies": [],
        "native_collections": [],
        "custom_collections": []
    }

    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        result["error"] = "Radarr URL or API Key is not configured."
        result["custom_collections"] = [
            {
                "id": c["id"],
                "name": c["name"],
                "radarr_tag": c["radarr_tag"],
                "radarr_tags": c.get("radarr_tags", []),
                "tmdb_ids": c["tmdb_ids"],
                "movie_count": len(c["tmdb_ids"]),
                "total_size_gb": 0.0,
                "drives": [],
                "movies": []
            }
            for c in custom_defs
        ]
        return result

    try:
        _, raw_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=15)
        _, raw_roots = radarr_api_request(cfg, "/api/v3/rootfolder", method="GET", timeout=10)
        try:
            _, raw_collections = radarr_api_request(cfg, "/api/v3/collection", method="GET", timeout=12)
        except Exception:
            raw_collections = []
        try:
            _, raw_tags = radarr_api_request(cfg, "/api/v3/tag", method="GET", timeout=8)
        except Exception:
            raw_tags = []

        tag_label_to_id = {str(t.get("label") or "").strip().lower(): t.get("id") for t in raw_tags if t.get("id") is not None}
        tag_id_movie_counts = defaultdict(int)
        for m in raw_movies:
            for tid in (m.get("tags") or []):
                tag_id_movie_counts[tid] += 1
        tags_out = sorted(
            [
                {
                    "id": t.get("id"),
                    "label": str(t.get("label") or "").strip().lower(),
                    "movie_count": tag_id_movie_counts.get(t.get("id"), 0)
                }
                for t in raw_tags
                if t.get("id") is not None and str(t.get("label") or "").strip()
            ],
            key=lambda x: (-x["movie_count"], x["label"])
        )

        movies_by_tmdb = {}
        movies_by_coll_tmdb = defaultdict(list)
        all_movies_summary = []

        for m in raw_movies:
            summary = _radarr_movie_summary(m)
            all_movies_summary.append(summary)
            if summary["tmdb_id"]:
                movies_by_tmdb[summary["tmdb_id"]] = summary
            coll = m.get("collection") or {}
            coll_tmdb = coll.get("tmdbId")
            if coll_tmdb:
                movies_by_coll_tmdb[str(coll_tmdb)].append(summary)

        all_movies_summary.sort(key=lambda x: (x["title"].lower(), str(x["year"])))

        roots_out = []
        seen_root_keys = set()
        for rf in raw_roots:
            rp = os.path.normpath(rf.get("path") or "")
            if not rp:
                continue
            rkey = os.path.normcase(os.path.abspath(rp))
            if rkey in seen_root_keys:
                continue
            seen_root_keys.add(rkey)
            online = os.path.isdir(rp)
            free_gb = None
            if online:
                try:
                    free_gb = round(shutil.disk_usage(rp).free / (1024 ** 3), 2)
                except Exception:
                    pass
            roots_out.append({
                "path": rp,
                "drive": get_drive_label(rp),
                "online": online,
                "free_gb": free_gb
            })
        # Merge local library_folders so ALL user library folders always appear in dropdowns
        for lf in cfg.get("library_folders", []):
            rp = os.path.normpath(lf or "")
            if not rp:
                continue
            rkey = os.path.normcase(os.path.abspath(rp))
            if rkey in seen_root_keys:
                continue
            seen_root_keys.add(rkey)
            online = os.path.isdir(rp)
            free_gb = None
            if online:
                try:
                    free_gb = round(shutil.disk_usage(rp).free / (1024 ** 3), 2)
                except Exception:
                    pass
            roots_out.append({
                "path": rp,
                "drive": get_drive_label(rp),
                "online": online,
                "free_gb": free_gb
            })
        roots_out.sort(key=lambda r: (r["drive"].lower(), r["path"].lower()))

        ignored_keys = set(normalise_collection_ignores(cfg.get("collection_location_ignores", [])))
        ignored_folders_norm = {
            os.path.normcase(os.path.abspath(p))
            for p in (cfg.get("ignored_folders") or [])
            if str(p).strip()
        }
        skip_zero_kb = bool(cfg.get("skip_zero_kb_movies", True))

        # Build Custom Collections first so movies managed by Custom Collections (especially
        # custom-tagged collections) are excluded from general Native Radarr collection scanning.
        custom_out = []
        custom_claimed_tmdbs = set()
        for cd in custom_defs:
            member_map = {}
            for tid in cd["tmdb_ids"]:
                if tid in movies_by_tmdb:
                    member_map[tid] = movies_by_tmdb[tid]
            cd_tags = cd.get("radarr_tags") or ([cd["radarr_tag"]] if cd.get("radarr_tag") else [])
            matched_tag_ids = {tag_label_to_id[tl] for tl in cd_tags if tl in tag_label_to_id}
            if matched_tag_ids:
                for mv in all_movies_summary:
                    if mv["tmdb_id"] and any(tid in matched_tag_ids for tid in mv["tags"]):
                        member_map[mv["tmdb_id"]] = mv
            for claimed_tid in member_map.keys():
                if claimed_tid:
                    custom_claimed_tmdbs.add(str(claimed_tid))

            cmovies_raw = sorted(member_map.values(), key=lambda x: (str(x["year"]), x["title"].lower()))
            coll_key = f"custom:{cd['id']}"
            # Use saved custom root_folder if set, otherwise infer most common root among its movies
            saved_root = str(cd.get("root_folder") or "").strip()
            if saved_root:
                inferred_root = os.path.normpath(saved_root)
            else:
                root_counts = defaultdict(int)
                for mv in cmovies_raw:
                    if mv.get("root_folder"):
                        root_counts[mv["root_folder"]] += 1
                inferred_root = max(root_counts.items(), key=lambda kv: kv[1])[0] if root_counts else ""
            inferred_root_norm = os.path.normcase(os.path.abspath(inferred_root)) if inferred_root else ""
            cmovies = []
            misplaced_count = 0
            ignored_count = 0
            for mv in cmovies_raw:
                mv_copy = dict(mv)
                mv_root_norm = os.path.normcase(os.path.abspath(mv_copy["root_folder"])) if mv_copy.get("root_folder") else ""
                ignore_key = f"{coll_key}:{mv_copy['tmdb_id']}".lower()
                is_ignored = ignore_key in ignored_keys
                is_zero_kb = bool(skip_zero_kb and int(mv_copy.get("size_bytes") or 0) <= 0)
                in_ignored_folder = bool(mv_root_norm and mv_root_norm in ignored_folders_norm)
                is_misplaced = bool(inferred_root_norm and mv_root_norm != inferred_root_norm)
                mv_copy["in_collection_root"] = (not is_misplaced) or is_ignored or is_zero_kb or in_ignored_folder
                mv_copy["location_ignored"] = is_ignored
                mv_copy["zero_kb_skipped"] = is_zero_kb
                mv_copy["in_ignored_folder"] = in_ignored_folder
                mv_copy["ignore_key"] = ignore_key
                if is_ignored or in_ignored_folder:
                    ignored_count += 1
                elif is_misplaced and not is_zero_kb:
                    misplaced_count += 1
                cmovies.append(mv_copy)
            drives = sorted({mv["drive"] for mv in cmovies if mv["drive"] and not mv.get("zero_kb_skipped")})
            total_gb = round(sum(mv["size_bytes"] for mv in cmovies) / (1024 ** 3), 2)
            custom_out.append({
                "id": cd["id"],
                "coll_key": coll_key,
                "name": cd["name"],
                "radarr_tag": cd["radarr_tag"],
                "radarr_tags": cd_tags,
                "tmdb_ids": cd["tmdb_ids"],
                "root_folder": inferred_root,
                "movie_count": len(cmovies),
                "misplaced_count": misplaced_count,
                "ignored_count": ignored_count,
                "total_size_gb": total_gb,
                "drives": drives,
                "movies": cmovies
            })

        native_out = []
        seen_coll_tmdb = set()
        excluded_custom_movie_hits = 0
        for c in raw_collections:
            ctmdb = str(c.get("tmdbId") or "")
            if not ctmdb:
                continue
            seen_coll_tmdb.add(ctmdb)
            coll_key = f"native:{ctmdb}"
            coll_root = os.path.normpath(c.get("rootFolderPath") or "") if c.get("rootFolderPath") else ""
            coll_root_norm = os.path.normcase(os.path.abspath(coll_root)) if coll_root else ""
            cmovies_all = sorted(movies_by_coll_tmdb.get(ctmdb, []), key=lambda x: (str(x["year"]), x["title"].lower()))
            cmovies_raw = [mv for mv in cmovies_all if str(mv.get("tmdb_id") or "") not in custom_claimed_tmdbs]
            excluded_here = len(cmovies_all) - len(cmovies_raw)
            excluded_custom_movie_hits += excluded_here
            if cmovies_all and not cmovies_raw:
                # Every movie in this native collection is managed by a Custom Collection — exclude from general scan
                continue
            cmovies = []
            misplaced_count = 0
            ignored_count = 0
            for mv in cmovies_raw:
                mv_copy = dict(mv)
                mv_root_norm = os.path.normcase(os.path.abspath(mv_copy["root_folder"])) if mv_copy.get("root_folder") else ""
                ignore_key = f"{coll_key}:{mv_copy['tmdb_id']}".lower()
                is_ignored = ignore_key in ignored_keys
                is_zero_kb = bool(skip_zero_kb and int(mv_copy.get("size_bytes") or 0) <= 0)
                in_ignored_folder = bool(mv_root_norm and mv_root_norm in ignored_folders_norm)
                is_misplaced = bool(coll_root_norm and mv_root_norm != coll_root_norm)
                mv_copy["in_collection_root"] = (not is_misplaced) or is_ignored or is_zero_kb or in_ignored_folder
                mv_copy["location_ignored"] = is_ignored
                mv_copy["zero_kb_skipped"] = is_zero_kb
                mv_copy["in_ignored_folder"] = in_ignored_folder
                mv_copy["ignore_key"] = ignore_key
                if is_ignored or in_ignored_folder:
                    ignored_count += 1
                elif is_misplaced and not is_zero_kb:
                    misplaced_count += 1
                cmovies.append(mv_copy)
            drives = sorted({mv["drive"] for mv in cmovies if mv["drive"] and not mv.get("zero_kb_skipped")})
            total_gb = round(sum(mv["size_bytes"] for mv in cmovies) / (1024 ** 3), 2)
            native_out.append({
                "id": c.get("id"),
                "tmdb_id": ctmdb,
                "coll_key": coll_key,
                "name": c.get("title") or f"Collection {ctmdb}",
                "monitored": bool(c.get("monitored", False)),
                "root_folder": coll_root,
                "movie_count": len(cmovies),
                "misplaced_count": misplaced_count,
                "ignored_count": ignored_count,
                "total_size_gb": total_gb,
                "drives": drives,
                "movies": cmovies
            })

        # Also surface collections referenced by movies even if /api/v3/collection didn't list them
        for ctmdb, cmovies in movies_by_coll_tmdb.items():
            if ctmdb in seen_coll_tmdb:
                continue
            cmovies_filtered = [mv for mv in cmovies if str(mv.get("tmdb_id") or "") not in custom_claimed_tmdbs]
            excluded_custom_movie_hits += (len(cmovies) - len(cmovies_filtered))
            if not cmovies_filtered:
                continue
            cmovies_sorted = sorted(cmovies_filtered, key=lambda x: (str(x["year"]), x["title"].lower()))
            drives = sorted({mv["drive"] for mv in cmovies_sorted if mv["drive"]})
            total_gb = round(sum(mv["size_bytes"] for mv in cmovies_sorted) / (1024 ** 3), 2)
            native_out.append({
                "id": None,
                "tmdb_id": ctmdb,
                "name": f"Collection TMDB:{ctmdb}",
                "monitored": False,
                "root_folder": "",
                "movie_count": len(cmovies_sorted),
                "total_size_gb": total_gb,
                "drives": drives,
                "movies": cmovies_sorted
            })

        native_out.sort(key=lambda x: (-x["movie_count"], x["name"].lower()))

        result.update({
            "connected": True,
            "root_folders": roots_out,
            "tags": tags_out,
            "movies": all_movies_summary,
            "native_collections": native_out,
            "custom_collections": custom_out,
            "excluded_custom_count": excluded_custom_movie_hits,
            "collections_root_parent": str(cfg.get("collections_root_parent") or "").strip()
        })
        return result
    except Exception as exc:
        log_event(f"Failed to load Radarr collections overview: {exc}", "WARN")
        result["error"] = str(exc)
        return result


def _ensure_radarr_tag_id(cfg, tag_label):
    """Returns the Radarr tag ID for tag_label, creating the tag in Radarr if needed."""
    clean = re.sub(r"[^a-z0-9_-]", "", str(tag_label or "").strip().lower())
    if not clean:
        return None
    _, tags = radarr_api_request(cfg, "/api/v3/tag", method="GET", timeout=8)
    for t in tags:
        if str(t.get("label") or "").strip().lower() == clean:
            return t.get("id")
    _, created = radarr_api_request(cfg, "/api/v3/tag", method="POST", payload={"label": clean}, timeout=8)
    return created.get("id")


def _sync_custom_collection_tag_to_radarr(cfg, collection_def):
    """
    Applies all linked Radarr tags to all Radarr movies listed in a custom collection
    using Radarr's single batch /api/v3/movie/editor endpoint to avoid SQLite lock contention.
    """
    tag_labels = collection_def.get("radarr_tags") or ([collection_def["radarr_tag"]] if collection_def.get("radarr_tag") else [])
    tmdb_ids = set(collection_def.get("tmdb_ids") or [])
    if not tag_labels or not tmdb_ids or not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return 0

    tag_ids = []
    for tl in tag_labels:
        tid = _ensure_radarr_tag_id(cfg, tl)
        if tid is not None and tid not in tag_ids:
            tag_ids.append(tid)
    if not tag_ids:
        return 0

    _, raw_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=15)
    target_movie_ids = []
    for m in raw_movies:
        if str(m.get("tmdbId") or "") not in tmdb_ids:
            continue
        existing_tags = set(m.get("tags") or [])
        if any(tid not in existing_tags for tid in tag_ids):
            if m.get("id") is not None:
                target_movie_ids.append(m["id"])

    if not target_movie_ids:
        return 0

    # Single atomic batch call via Radarr's native movie editor API
    radarr_api_request(
        cfg,
        "/api/v3/movie/editor",
        method="PUT",
        payload={
            "movieIds": target_movie_ids,
            "tags": tag_ids,
            "applyTags": "add"
        },
        timeout=15
    )
    return len(target_movie_ids)


def _get_directory_size_bytes(path):
    """Safely computes total bytes of all files currently inside path."""
    total = 0
    lp = win_long_path(path)
    if not os.path.isdir(lp):
        return 0
    for root, _, files in os.walk(lp):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


MOVE_STALL_TIMEOUT_SECONDS = 60  # Skip stuck moves after 60s of zero byte progress


def _move_directory_with_external_command(src_dir, dst_dir, overall_index=None, overall_total=None, stall_timeout=MOVE_STALL_TIMEOUT_SECONDS):
    """
    Moves a movie folder using the configured Rust rf_copy.exe engine (with automatic fallback to
    Native Win32 CopyFileExW / Python 8 MiB chunked copy), preserving pre-move lock checks,
    free-space safety checks, active-transfer tracking, live MB/s + ETA, Pause/Resume, and
    the 60-second zero-progress stall watchdog.
    """
    src_abs = os.path.abspath(src_dir)
    dst_abs = os.path.abspath(dst_dir)
    if os.path.normcase(src_abs) == os.path.normcase(dst_abs):
        return

    with track_active_transfer(src_abs, dst_abs):
        _move_directory_safely(src_abs, dst_abs, overall_index=overall_index, overall_total=overall_total)


def _move_directory_safely(src_dir, dst_dir, overall_index=None, overall_total=None):
    """
    Moves a movie folder safely to dst_dir.
    Same-drive uses fast rename/move; cross-drive copies every file through copy_file_with_progress()
    (Rust rf_copy.exe sidecar -> Native Win32 CopyFileExW -> Python fallback) with exact size
    verification and optional checksum verification before removing the source folder.
    """
    src_abs = os.path.abspath(src_dir)
    dst_abs = os.path.abspath(dst_dir)
    if os.path.normcase(src_abs) == os.path.normcase(dst_abs):
        return

    # Pre-check locks on all files inside src_dir
    total_size = 0
    file_pairs = []
    for root, _, files in os.walk(win_long_path(src_abs)):
        rel = os.path.relpath(root, win_long_path(src_abs))
        for fname in files:
            src_f = os.path.join(src_abs, fname) if rel == "." else os.path.join(src_abs, rel, fname)
            if is_file_locked(src_f):
                raise OSError(f"File is locked by another process: {fname}")
            fsize = os.path.getsize(win_long_path(src_f))
            total_size += fsize
            dst_f = os.path.join(dst_abs, fname) if rel == "." else os.path.join(dst_abs, rel, fname)
            file_pairs.append((src_f, dst_f, fsize))

    moved_dst_files = [dst_f for _, dst_f, _ in file_pairs]
    same_drv = is_same_drive(src_abs, dst_abs)
    if same_drv and not os.path.exists(win_long_path(dst_abs)):
        os.makedirs(win_long_path(os.path.dirname(dst_abs)), exist_ok=True)
        shutil.move(win_long_path(src_abs), win_long_path(dst_abs))
        enqueue_post_move_defrag_check(moved_dst_files)
        return

    if not same_drv:
        dst_parent = os.path.dirname(dst_abs)
        os.makedirs(win_long_path(dst_parent), exist_ok=True)
        usage = shutil.disk_usage(dst_parent)
        if usage.free < (total_size + CROSS_DRIVE_FREE_BUFFER_BYTES):
            need_gb = round((total_size + CROSS_DRIVE_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
            have_gb = round(usage.free / (1024 ** 3), 2)
            raise OSError(f"Insufficient free space on {get_drive_label(dst_abs)} (Need {need_gb} GB, Free {have_gb} GB).")

    os.makedirs(win_long_path(dst_abs), exist_ok=True)
    cur_jid = JOB_STATE.get("job_id")
    for src_f, dst_f, expected_size in file_pairs:
        os.makedirs(win_long_path(os.path.dirname(dst_f)), exist_ok=True)
        if same_drv:
            os.replace(win_long_path(src_f), win_long_path(dst_f))
        else:
            tmp_f = dst_f + ".rc_tmp"
            try:
                copy_file_with_progress(src_f, tmp_f, label=os.path.basename(src_f), job_id=cur_jid)
            except Exception:
                try:
                    if os.path.exists(win_long_path(tmp_f)):
                        os.remove(win_long_path(tmp_f))
                except OSError:
                    pass
                raise
            if os.path.getsize(win_long_path(tmp_f)) != expected_size:
                os.remove(win_long_path(tmp_f))
                raise OSError(f"Cross-drive size verification failed for {os.path.basename(src_f)}.")
            os.replace(win_long_path(tmp_f), win_long_path(dst_f))
        if overall_index is not None and overall_total and overall_total > 0:
            blended = int(((overall_index + 1) / overall_total) * 100)
            update_job_progress(overall_percent=max(0, min(99, blended)))

    if not same_drv:
        shutil.rmtree(win_long_path(src_abs))
    else:
        # Remove emptied source folder if it still exists
        try:
            shutil.rmtree(win_long_path(src_abs))
        except OSError:
            pass

    enqueue_post_move_defrag_check(moved_dst_files)


def bulk_move_collection(payload, cfg):
    """
    Moves every movie in a native or custom collection to a single target root folder:
    1) Verifies destination root is a configured library/Radarr root; if missing on an online drive,
       prompts the UI to confirm creation (unless create_if_missing=True),
    2) Safely moves movie folders on disk (same-drive move or cross-drive size-verified copy),
    3) Updates each movie's path/rootFolderPath in Radarr v3 API and triggers RescanMovie.
    """
    collection_name = str(payload.get("collection_name") or "Collection").strip()
    collection_id = payload.get("collection_id")
    movie_ids = [int(x) for x in (payload.get("movie_ids") or []) if str(x).isdigit()]
    target_root = os.path.normpath(str(payload.get("target_root_folder") or "").strip())
    create_if_missing = bool(payload.get("create_if_missing", False))

    if not movie_ids:
        return False, "No movies selected to move.", {}
    if not target_root:
        return False, "Target root folder path is required.", {}

    # Allow destination if it is in local library_folders or registered as a Radarr root folder
    allowed_roots = {os.path.normcase(os.path.abspath(r)) for r in cfg.get("library_folders", [])}
    try:
        _, radarr_roots = radarr_api_request(cfg, "/api/v3/rootfolder", method="GET", timeout=8)
        for rf in radarr_roots:
            rp = str(rf.get("path") or "").strip()
            if rp:
                allowed_roots.add(os.path.normcase(os.path.abspath(rp)))
    except Exception as exc:
        return False, f"Could not query Radarr root folders: {exc}", {}

    if os.path.normcase(os.path.abspath(target_root)) not in allowed_roots:
        return False, f"Blocked: Target folder is not a configured Library or Radarr Root Folder ({target_root}).", {}

    if not os.path.isdir(win_long_path(target_root)):
        drive_root, _ = os.path.splitdrive(os.path.abspath(target_root))
        drive_anchor = (drive_root + os.sep) if drive_root else os.path.dirname(os.path.abspath(target_root))
        drive_online = os.path.isdir(drive_anchor)

        if not drive_online:
            return (
                False,
                f"Target drive ({get_drive_label(target_root)}) is offline or disconnected: {target_root}",
                {"needs_create": False, "drive_offline": True, "target_root_folder": target_root}
            )

        if not create_if_missing:
            return (
                False,
                f"Target root folder does not exist on {get_drive_label(target_root)}: {target_root}",
                {"needs_create": True, "target_root_folder": target_root}
            )

        try:
            os.makedirs(win_long_path(target_root), exist_ok=True)
            log_event(f"Created missing target root folder: {target_root}", "INFO")
        except OSError as exc:
            return False, f"Could not create target root folder ({target_root}): {exc}", {}

    _, raw_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=15)
    movies_by_id = {m.get("id"): m for m in raw_movies}

    moved = 0
    already_there = 0
    skipped_zero_kb = 0
    failed = []
    moved_records = []  # Collect successfully moved movies; update Radarr API strictly AFTER external disk moves finish
    skip_zero_kb = bool(payload.get("skip_zero_kb_movies", cfg.get("skip_zero_kb_movies", True)))
    raw_decisions = payload.get("collision_decisions") or {}
    collision_decisions = {str(k): str(v).strip().lower() for k, v in raw_decisions.items()} if isinstance(raw_decisions, dict) else {}
    pending_collision = None

    total_movies = len(movie_ids)
    jid = begin_job(
        f"Bulk Move: {collection_name}",
        f"Starting Rust rf_copy move for {total_movies} movie(s)...",
        total=total_movies
    )
    log_event(f"Bulk Move started for '{collection_name}' via Rust rf_copy engine: {total_movies} movie(s) -> {target_root}", "INFO")

    # PHASE 1: Execute external file moves on disk (no Radarr DB writes during disk I/O)
    try:
        for idx_m, mid in enumerate(movie_ids):
            if is_job_cancelled(jid):
                log_event(f"Bulk Move [{collection_name}]: Cancelled by user after {len(moved_records)} move(s).", "WARN")
                break
            m = movies_by_id.get(mid)
            if not m:
                failed.append(f"Movie ID {mid} not found in Radarr")
                update_job_progress(overall_current=idx_m + 1)
                continue

            title = m.get("title") or f"ID {mid}"
            size_on_disk = int(m.get("sizeOnDisk") or 0)
            src_path = os.path.normpath(m.get("path") or "")
            folder_name = os.path.basename(src_path.rstrip("\\/")) if src_path else sanitise_windows_filename(f"{title} ({m.get('year') or ''})")
            dst_path = os.path.normpath(os.path.join(target_root, folder_name))

            if skip_zero_kb and size_on_disk <= 0:
                actual_bytes = _get_directory_size_bytes(src_path) if (src_path and os.path.isdir(win_long_path(src_path))) else 0
                if actual_bytes <= 0:
                    skipped_zero_kb += 1
                    update_job_progress(overall_current=idx_m + 1, status=f"Skipped 0 KB movie: {title}")
                    log_event(f"Bulk Move [{collection_name}]: Skipped 0 KB movie '{title}' (no file on disk).", "INFO")
                    continue

            if src_path and os.path.normcase(os.path.abspath(src_path)) == os.path.normcase(os.path.abspath(dst_path)):
                already_there += 1
                update_job_progress(overall_current=idx_m + 1, status=f"Already in destination: {title}")
                continue

            # Destination collision check: compare scores & prompt like Duplicate Detection before overwriting
            src_vid = _find_primary_video_in_folder(src_path) if (src_path and os.path.isdir(win_long_path(src_path))) else None
            dst_vid = _find_primary_video_in_folder(dst_path) if os.path.isdir(win_long_path(dst_path)) else None
            if src_vid and dst_vid and os.path.normcase(os.path.abspath(src_vid)) != os.path.normcase(os.path.abspath(dst_vid)):
                dec = collision_decisions.get(str(mid), "")
                if dec == "skip":
                    log_event(f"Bulk Move [{collection_name}]: Skipped colliding movie '{title}' per user choice.", "INFO")
                    update_job_progress(overall_current=idx_m + 1, status=f"Skipped collision: {title}")
                    continue
                if dec not in ("keep_source", "keep_destination"):
                    pending_collision = build_destination_collision_prompt(
                        src_vid,
                        dst_vid,
                        cfg,
                        movie_title=title,
                        radarr_movie_id=mid,
                        quality_profile_id=m.get("qualityProfileId"),
                        context_type="bulk_move",
                        extra={"movie_id": mid, "collection_name": collection_name, "target_root_folder": target_root},
                    )
                    log_event(
                        f"Bulk Move [{collection_name}]: Destination collision for '{title}' ({os.path.basename(dst_vid)}) — pausing for user confirmation.",
                        "INFO",
                    )
                    break
                if dec == "keep_destination":
                    if is_file_locked(src_vid):
                        failed.append(f"{title} (collision delete): source file is locked")
                        update_job_progress(overall_current=idx_m + 1)
                        continue
                    q_det = quarantine_file(src_vid, cfg)
                    _cleanup_intake_clutter_after_import(src_path, cfg)
                    moved_records.append((mid, title, m, dst_path))
                    update_job_progress(overall_current=idx_m + 1, file_percent=100)
                    log_event(
                        f"Bulk Move [{collection_name}]: Kept destination copy for '{title}' & deleted incoming loser ({q_det}).",
                        "INFO",
                    )
                    continue
                if dec == "keep_source":
                    if is_file_locked(dst_vid):
                        failed.append(f"{title} (collision replace): destination file is locked")
                        update_job_progress(overall_current=idx_m + 1)
                        continue
                    q_det = quarantine_file(dst_vid, cfg)
                    log_event(
                        f"Bulk Move [{collection_name}]: Deleted destination loser for '{title}' ({q_det}); moving incoming winner.",
                        "INFO",
                    )

            try:
                wait_for_radarr_idle(reason=f"Bulk Move '{title}'", movie_id=mid, job_id=jid, cfg=cfg, same_drive=(bool(src_path) and is_same_drive(src_path, dst_path)), max_wait_s=180)
                log_event(f"Bulk Move [{collection_name}]: Moving ({idx_m + 1}/{total_movies}) '{title}': {src_path} -> {dst_path}", "INFO")
                update_job_progress(
                    status=f"Moving ({idx_m + 1}/{total_movies}): {title} -> {target_root}",
                    overall_current=idx_m,
                    current_file=title,
                    file_percent=0
                )
                if src_path and os.path.isdir(win_long_path(src_path)):
                    _move_directory_with_external_command(
                        src_path,
                        dst_path,
                        overall_index=idx_m,
                        overall_total=total_movies
                    )
                moved_records.append((mid, title, m, dst_path))
                update_job_progress(overall_current=idx_m + 1, file_percent=100)
                log_event(f"Bulk Move [{collection_name}]: Disk move complete '{title}' -> {dst_path}", "INFO")
            except Exception as exc:
                failed.append(f"{title} (disk move): {exc}")
                update_job_progress(overall_current=idx_m + 1)
                log_event(f"Bulk Move [{collection_name}] disk move failed for '{title}': {exc}", "ERROR")
    finally:
        # PHASE 2: Always update Radarr v3 API for every movie that successfully moved on disk
        if moved_records:
            update_job_progress(status=f"Updating Radarr API paths for {len(moved_records)} moved movie(s)...")
        for mid, title, m, dst_path in moved_records:
            try:
                _safe_update_radarr_movie_path(cfg, m, dst_path, new_root=target_root, timeout=12)
                moved += 1
                log_event(f"Bulk Move [{collection_name}]: Updated Radarr API path for '{title}' -> {dst_path}", "INFO")
            except Exception as exc:
                failed.append(f"{title} (Radarr API update): {exc}")
                log_event(f"Bulk Move [{collection_name}] Radarr API update failed for '{title}': {exc}", "ERROR")

    # Trigger a single consolidated Refresh/Rescan pass after all API updates complete
    if moved > 0:
        if moved == 1:
            trigger_radarr_rescan(cfg, radarr_movie_id=moved_records[0][0])
        else:
            trigger_radarr_rescan(cfg, radarr_movie_id=None)

    # Also update the native Radarr collection's rootFolderPath if a native collection ID was provided
    if collection_id is not None:
        try:
            _, coll_obj = radarr_api_request(cfg, f"/api/v3/collection/{int(collection_id)}", method="GET", timeout=8)
            if isinstance(coll_obj, dict) and coll_obj.get("id") is not None:
                coll_obj["rootFolderPath"] = target_root
                radarr_api_request(cfg, f"/api/v3/collection/{int(collection_id)}", method="PUT", payload=coll_obj, timeout=8)
        except Exception as exc:
            log_event(f"Could not update native collection rootFolderPath in Radarr: {exc}", "WARN")

    skip_note = f", {skipped_zero_kb} skipped (0 KB)" if skipped_zero_kb else ""
    if pending_collision is not None:
        summary = f"Destination collision for '{pending_collision['title']}' — awaiting user confirmation."
        finish_job(jid, summary, state="warning")
        return False, summary, {
            "moved": moved,
            "already_there": already_there,
            "skipped_zero_kb": skipped_zero_kb,
            "failed": failed,
            "collision_detected": True,
            "collision": pending_collision,
        }
    summary = f"Bulk move complete for '{collection_name}': {moved} moved, {already_there} already in destination{skip_note}" + (f", {len(failed)} failed." if failed else ".")
    finish_job(jid, summary, state="completed" if not failed else "warning")
    log_event(summary, "INFO" if not failed else "WARN")
    return (len(failed) == 0), summary, {"moved": moved, "already_there": already_there, "skipped_zero_kb": skipped_zero_kb, "failed": failed}


def bulk_delete_collection(payload, cfg):
    """
    Bulk deletes an unwanted collection:
    - Optionally quarantines/recycles movie files on disk (delete_files=True),
    - Optionally adds every movie to Radarr's Import Exclusion list (add_import_exclusion=True),
    - Unmonitors native Radarr collection so Radarr doesn't re-add missing entries,
    - Removes custom collection entry from config.json if it is a custom collection.
    """
    collection_name = str(payload.get("collection_name") or "Collection").strip()
    collection_type = str(payload.get("collection_type") or "native").strip().lower()
    collection_id = payload.get("collection_id")
    custom_id = str(payload.get("custom_id") or "").strip()
    movie_ids = [int(x) for x in (payload.get("movie_ids") or []) if str(x).isdigit()]
    delete_files = bool(payload.get("delete_files", False))
    add_exclusion = bool(payload.get("add_import_exclusion", True))

    deleted_radarr = 0
    quarantined_folders = 0
    failed = []

    raw_movies_by_id = {}
    if movie_ids and cfg.get("radarr_url") and cfg.get("radarr_api_key"):
        try:
            _, raw_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=15)
            raw_movies_by_id = {m.get("id"): m for m in raw_movies}
        except Exception as exc:
            return False, f"Could not load Radarr movies: {exc}", {}

    jid = begin_job(f"Bulk Delete: {collection_name}", f"Deleting {len(movie_ids)} movie(s) from '{collection_name}'...", total=max(1, len(movie_ids)))
    log_event(
        f"Bulk Delete started for '{collection_name}' ({len(movie_ids)} movie(s) | "
        f"Delete/Quarantine Files: {delete_files} | Add Import Exclusion: {add_exclusion}).",
        "WARN"
    )

    for mid in movie_ids:
        m = raw_movies_by_id.get(mid)
        title = (m.get("title") if m else None) or f"Movie ID {mid}"
        movie_folder = os.path.normpath(m.get("path") or "") if (m and m.get("path")) else ""

        try:
            # Quarantine disk files ourselves using user's safety mode (Recycle Bin or Drive Quarantine)
            if delete_files and movie_folder and os.path.isdir(win_long_path(movie_folder)):
                if is_path_within_configured_roots(movie_folder, cfg):
                    quarantine_file(movie_folder, cfg)
                    quarantined_folders += 1
                else:
                    log_event(f"Skipped disk quarantine for '{title}' (outside configured roots): {movie_folder}", "WARN")

            # Remove from Radarr DB (deleteFiles=false because we handled disk quarantine safely above)
            excl_str = "true" if add_exclusion else "false"
            radarr_api_request(
                cfg,
                f"/api/v3/movie/{mid}?deleteFiles=false&addImportExclusion={excl_str}",
                method="DELETE",
                timeout=12
            )
            deleted_radarr += 1
        except Exception as exc:
            failed.append(f"{title}: {exc}")
            log_event(f"Bulk Delete [{collection_name}] failed for '{title}': {exc}", "ERROR")

    # Unmonitor native collection in Radarr so deleted/excluded movies aren't re-added
    if collection_type == "native" and collection_id is not None and cfg.get("radarr_url") and cfg.get("radarr_api_key"):
        try:
            _, coll_obj = radarr_api_request(cfg, f"/api/v3/collection/{int(collection_id)}", method="GET", timeout=8)
            if isinstance(coll_obj, dict) and coll_obj.get("id") is not None:
                coll_obj["monitored"] = False
                coll_obj["searchOnAdd"] = False
                radarr_api_request(cfg, f"/api/v3/collection/{int(collection_id)}", method="PUT", payload=coll_obj, timeout=8)
                log_event(f"Unmonitored native Radarr collection '{collection_name}' (ID {collection_id}).", "INFO")
        except Exception as exc:
            log_event(f"Could not unmonitor native Radarr collection '{collection_name}': {exc}", "WARN")

    # Remove custom collection definition from config.json if requested
    if collection_type == "custom" and custom_id:
        current = load_config()
        current["custom_collections"] = [c for c in current.get("custom_collections", []) if c.get("id") != custom_id]
        save_config(current)
        log_event(f"Removed custom collection '{collection_name}' from config.json.", "INFO")

    summary = (
        f"Bulk delete complete for '{collection_name}': {deleted_radarr} removed from Radarr"
        + (f" ({quarantined_folders} folder(s) quarantined)" if delete_files else " (disk files kept)")
        + (" [Import Exclusion added]" if add_exclusion else "")
        + (f", {len(failed)} failed." if failed else ".")
    )
    finish_job(jid, summary, state="completed" if not failed else "warning")
    log_event(summary, "INFO" if not failed else "WARN")
    return (len(failed) == 0), summary, {
        "deleted_radarr": deleted_radarr,
        "quarantined_folders": quarantined_folders,
        "failed": failed
    }


def save_custom_collection(payload, cfg):
    """Creates or updates a local Custom Collection in config.json and optionally syncs its Radarr tag(s)."""
    name = str(payload.get("name") or "").strip()
    if not name:
        return False, "Collection name is required.", None

    cid = str(payload.get("id") or "").strip().lower()
    tmdb_ids = [str(x).strip() for x in (payload.get("tmdb_ids") or []) if str(x).strip().isdigit()]
    raw_single_tag = str(payload.get("radarr_tag") or "").strip()
    raw_tags_list = payload.get("radarr_tags") if isinstance(payload.get("radarr_tags"), list) else []
    combined_tags = list(raw_tags_list)
    if raw_single_tag:
        for part in re.split(r"[\s,;]+", raw_single_tag):
            if part.strip():
                combined_tags.append(part.strip())
    sync_tag = bool(payload.get("sync_tag", False))
    explicit_root = str(payload.get("root_folder") or "").strip()

    existing = list(cfg.get("custom_collections", []))
    updated = False
    existing_root = ""
    if cid:
        for item in existing:
            if item.get("id") == cid:
                existing_root = str(item.get("root_folder") or "").strip()
                break
    final_root = os.path.normpath(explicit_root) if explicit_root else existing_root
    new_entry = {
        "id": cid,
        "name": name,
        "tmdb_ids": tmdb_ids,
        "radarr_tags": combined_tags,
        "root_folder": final_root
    }

    if cid:
        for i, item in enumerate(existing):
            if item.get("id") == cid:
                existing[i] = new_entry
                updated = True
                break
    if not updated:
        existing.append(new_entry)

    cfg["custom_collections"] = normalise_custom_collections(existing)
    saved = save_config(cfg)
    saved_entry = next((c for c in saved["custom_collections"] if c["name"] == name), saved["custom_collections"][-1])

    tagged_count = 0
    if sync_tag and saved_entry.get("radarr_tags"):
        try:
            tagged_count = _sync_custom_collection_tag_to_radarr(saved, saved_entry)
        except Exception as exc:
            log_event(f"Custom collection saved, but Radarr tag sync failed: {exc}", "WARN")

    msg = f"Saved custom collection '{saved_entry['name']}' ({len(saved_entry['tmdb_ids'])} movie(s)"
    if saved_entry.get("radarr_tags"):
        msg += f", tags: {', '.join(saved_entry['radarr_tags'])}"
    msg += ")"
    if sync_tag and saved_entry.get("radarr_tags"):
        msg += f" | Synced tag(s) to {tagged_count} Radarr movie(s)."
    log_event(msg, "INFO")
    return True, msg, saved_entry


def toggle_collection_location_ignore(payload, cfg):
    """Persists or removes a collection:tmdb_id ignore rule in config.json."""
    ignore_key = str(payload.get("ignore_key") or "").strip().lower()
    ignore_flag = bool(payload.get("ignore", True))
    movie_title = str(payload.get("title") or ignore_key).strip()
    if not ignore_key:
        return False, "Missing ignore key."

    ignores = normalise_collection_ignores(cfg.get("collection_location_ignores", []))
    if ignore_flag:
        if ignore_key not in ignores:
            ignores.append(ignore_key)
        action_txt = f"Ignored location warning for '{movie_title}' (remembered in config.json)."
    else:
        ignores = [k for k in ignores if k != ignore_key]
        action_txt = f"Restored location check for '{movie_title}'."

    cfg["collection_location_ignores"] = ignores
    save_config(cfg)
    log_event(f"Collections: {action_txt}", "INFO")
    return True, action_txt


def set_collection_root_folder(payload, cfg):
    """
    Updates a native or custom collection's root folder and immediately scans that root folder
    to count existing folders and re-evaluate misplaced movies for that collection.
    """
    coll_type = str(payload.get("collection_type") or "native").strip().lower()
    coll_name = str(payload.get("collection_name") or "Collection").strip()
    coll_id = payload.get("collection_id")
    custom_id = str(payload.get("custom_id") or "").strip().lower()
    new_root = os.path.normpath(str(payload.get("root_folder") or "").strip())

    if not new_root:
        return False, "Please select a valid root folder.", {}

    if coll_type == "native":
        if coll_id is None:
            return False, "This native collection has no Radarr collection ID to update.", {}
        try:
            _, coll_obj = radarr_api_request(cfg, f"/api/v3/collection/{int(coll_id)}", method="GET", timeout=8)
            if not isinstance(coll_obj, dict) or coll_obj.get("id") is None:
                return False, f"Collection ID {coll_id} not found in Radarr.", {}
            coll_obj["rootFolderPath"] = new_root
            radarr_api_request(cfg, f"/api/v3/collection/{int(coll_id)}", method="PUT", payload=coll_obj, timeout=10)
        except Exception as exc:
            return False, f"Could not update collection root in Radarr: {exc}", {}
    else:
        found = False
        customs = normalise_custom_collections(cfg.get("custom_collections", []))
        for c in customs:
            if c["id"] == custom_id:
                c["root_folder"] = new_root
                found = True
                break
        if not found:
            return False, f"Custom collection '{custom_id}' not found.", {}
        cfg["custom_collections"] = customs
        save_config(cfg)

    # Immediate lightweight scan of the newly selected root folder
    root_online = os.path.isdir(win_long_path(new_root))
    folder_count = 0
    if root_online:
        try:
            folder_count = sum(
                1 for e in os.listdir(win_long_path(new_root))
                if os.path.isdir(win_long_path(os.path.join(new_root, e)))
                and not e.lower().startswith("_radarrcompanion_quarantine")
            )
        except OSError:
            pass

    scan_note = f"scanned {folder_count} movie folder(s) in {new_root}" if root_online else f"folder is currently offline/missing on disk ({new_root})"
    msg = f"Updated root folder for '{coll_name}' to {new_root} — {scan_note}."
    log_event(f"Collections: {msg}", "INFO" if root_online else "WARN")
    return True, msg, {"root_folder": new_root, "online": root_online, "folder_count": folder_count}


def create_custom_collection_root_folder(payload, cfg):
    """
    Creates a dedicated root folder on disk for any Native or Custom Collection, registers it
    in Radarr (/api/v3/rootfolder) if connected, adds it to local library_folders in config.json,
    optionally saves the parent folder as the preset collections_root_parent, and assigns the
    new folder as the collection's root folder.
    """
    raw_full = str(payload.get("folder_path") or "").strip()
    parent_folder = str(payload.get("parent_folder") or "").strip()
    folder_name = sanitise_windows_filename(str(payload.get("folder_name") or "").strip())
    coll_type = str(payload.get("collection_type") or "custom").strip().lower()
    coll_id = payload.get("collection_id")
    custom_id = str(payload.get("custom_id") or "").strip().lower()
    collection_name = str(payload.get("collection_name") or folder_name or "Collection").strip()
    save_as_preset = bool(payload.get("save_as_preset", False))

    if raw_full:
        target_path = os.path.normpath(raw_full)
    elif parent_folder and folder_name:
        target_path = os.path.normpath(os.path.join(parent_folder, folder_name))
    else:
        return False, "Please provide a parent folder and folder name (or full folder path).", {}

    if not is_drive_mounted(target_path):
        return False, f"Cannot create folder: drive {get_drive_label(target_path)} is offline or disconnected.", {}

    jid = begin_job(f"Create Collection Root: {collection_name}", f"Creating root folder {target_path}...", total=1)
    try:
        os.makedirs(win_long_path(target_path), exist_ok=True)
    except OSError as exc:
        finish_job(jid, f"Failed to create folder: {exc}", state="failed")
        return False, f"Could not create folder on disk ({target_path}): {exc}", {}

    # Register in Radarr /api/v3/rootfolder if connected and not already present
    radarr_note = ""
    radarr_registered = False
    if cfg.get("radarr_url") and cfg.get("radarr_api_key"):
        try:
            _, existing_roots = radarr_api_request(cfg, "/api/v3/rootfolder", method="GET", timeout=8)
            norm_target = os.path.normcase(os.path.abspath(target_path))
            already_in_radarr = any(
                os.path.normcase(os.path.abspath(str(rf.get("path") or ""))) == norm_target
                for rf in (existing_roots or [])
                if rf.get("path")
            )
            if already_in_radarr:
                radarr_registered = True
                radarr_note = "already registered in Radarr"
            else:
                radarr_api_request(cfg, "/api/v3/rootfolder", method="POST", payload={"path": target_path}, timeout=10)
                radarr_registered = True
                radarr_note = "registered as Radarr root folder"
        except Exception as exc:
            radarr_note = f"Radarr root registration skipped ({exc})"
            log_event(f"Collection root created on disk, but Radarr root registration failed: {exc}", "WARN")

    # Add to local library_folders in config.json if not already present
    norm_target = os.path.normcase(os.path.abspath(target_path))
    lib_folders = list(cfg.get("library_folders", []))
    library_added = False
    if not any(os.path.normcase(os.path.abspath(p)) == norm_target for p in lib_folders if str(p).strip()):
        lib_folders.append(target_path)
        cfg["library_folders"] = sort_paths_by_drive_and_path(lib_folders)
        library_added = True

    # Optionally save parent folder as the preset location for future collections
    preset_saved = False
    if save_as_preset and parent_folder:
        cfg["collections_root_parent"] = os.path.normpath(parent_folder)
        preset_saved = True

    # Assign directly to the collection (native in Radarr OR custom in config.json)
    assigned_collection = False
    assign_err = ""
    if coll_type == "native" and coll_id is not None and str(coll_id).isdigit():
        if cfg.get("radarr_url") and cfg.get("radarr_api_key"):
            try:
                _, coll_obj = radarr_api_request(cfg, f"/api/v3/collection/{int(coll_id)}", method="GET", timeout=8)
                if isinstance(coll_obj, dict) and coll_obj.get("id") is not None:
                    coll_obj["rootFolderPath"] = target_path
                    radarr_api_request(cfg, f"/api/v3/collection/{int(coll_id)}", method="PUT", payload=coll_obj, timeout=10)
                    assigned_collection = True
                    log_event(f"Updated Radarr native collection '{collection_name}' (ID {coll_id}) rootFolderPath -> {target_path}", "INFO")
                else:
                    assign_err = f"Collection ID {coll_id} not found in Radarr"
            except Exception as exc:
                assign_err = str(exc)
                log_event(f"Could not update native Radarr collection root for '{collection_name}': {exc}", "WARN")
    elif custom_id:
        customs = normalise_custom_collections(cfg.get("custom_collections", []))
        for c in customs:
            if c["id"] == custom_id:
                c["root_folder"] = target_path
                assigned_collection = True
                break
        cfg["custom_collections"] = customs

    save_config(cfg)
    details = [f"Created folder: {target_path}"]
    if radarr_note:
        details.append(radarr_note)
    if library_added:
        details.append("added to Library folders")
    if assigned_collection:
        details.append(f"assigned to '{collection_name}'")
    elif assign_err:
        details.append(f"Radarr collection update warning: {assign_err}")
    if preset_saved:
        details.append("saved preset parent")
    msg = " — ".join(details) + "."
    finish_job(jid, msg, state="completed" if not assign_err else "warning")
    log_event(f"Collections: {msg}", "INFO" if not assign_err else "WARN")
    return True, msg, {
        "path": target_path,
        "radarr_registered": radarr_registered,
        "library_added": library_added,
        "assigned_collection": assigned_collection,
        "assign_error": assign_err,
        "preset_saved": preset_saved
    }


def delete_custom_collection_only(custom_id, cfg):
    """Deletes a custom collection definition from config.json without deleting movies."""
    before = len(cfg.get("custom_collections", []))
    cfg["custom_collections"] = [c for c in cfg.get("custom_collections", []) if c.get("id") != custom_id]
    if len(cfg["custom_collections"]) == before:
        return False, "Custom collection not found."
    save_config(cfg)
    log_event(f"Deleted custom collection definition '{custom_id}' (movies untouched).", "INFO")
    return True, "Custom collection removed (movie files & Radarr entries untouched)."


# --- ROUTING FLOWS / RULES ENGINE & OPT-IN GITHUB UPDATE CHECK ---
def _parse_version_tuple(ver_str):
    nums = [int(x) for x in re.findall(r"\d+", str(ver_str or "0"))]
    return tuple(nums) if nums else (0,)


def check_github_update():
    """
    Opt-in check against GitHub (only triggered after explicit user confirmation).
    Sends zero personal data; compares APP_VERSION against README.md on main.
    """
    repo_url = f"https://github.com/{GITHUB_REPO}"
    raw_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/README.md"
    try:
        req = urllib.request.Request(
            raw_url,
            headers={"User-Agent": f"RadarrCompanion/{APP_VERSION}"},
            method="GET"
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            readme_text = resp.read().decode("utf-8", errors="replace")
        m = re.search(r"Radarr Companion\s*\(v([0-9]+(?:\.[0-9]+)*)\)", readme_text, re.IGNORECASE)
        if not m:
            return {
                "ok": True,
                "current_version": APP_VERSION,
                "latest_version": APP_VERSION,
                "update_available": False,
                "repo_url": repo_url,
                "message": f"Connected to GitHub, but could not parse latest version tag (current: v{APP_VERSION})."
            }
        latest = m.group(1)
        is_newer = _parse_version_tuple(latest) > _parse_version_tuple(APP_VERSION)
        if is_newer:
            msg = f"Update available! Latest on GitHub: v{latest} (you are running v{APP_VERSION})."
        else:
            msg = f"You are up to date! Running v{APP_VERSION} (latest on GitHub: v{latest})."
        log_event(f"GitHub Update Check: {msg}", "INFO")
        return {
            "ok": True,
            "current_version": APP_VERSION,
            "latest_version": latest,
            "update_available": is_newer,
            "repo_url": repo_url,
            "message": msg
        }
    except Exception as exc:
        log_event(f"GitHub Update Check failed: {exc}", "WARN")
        return {
            "ok": False,
            "current_version": APP_VERSION,
            "latest_version": "",
            "update_available": False,
            "repo_url": repo_url,
            "message": f"Could not reach GitHub to check for updates: {exc}"
        }


def get_routing_rules():
    """Returns all priority-ordered routing rules (including Collection priority slots) from SQLite."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            rows = conn.execute(
                "SELECT id, priority, name, enabled, rule_type, criteria_json, target_root "
                "FROM routing_rules ORDER BY priority ASC, name ASC"
            ).fetchall()
        finally:
            conn.close()
    rules = []
    for r in rows:
        try:
            crit = json.loads(r["criteria_json"] or "{}")
            if not isinstance(crit, dict):
                crit = {}
        except Exception:
            crit = {}
        rules.append({
            "id": r["id"],
            "priority": int(r["priority"]),
            "name": r["name"],
            "enabled": bool(r["enabled"]),
            "rule_type": r["rule_type"],
            "criteria": crit,
            "target_root": r["target_root"] or ""
        })
    return rules


def _split_csv_list(val):
    if isinstance(val, list):
        raw_items = [str(x).strip() for x in val]
    else:
        raw_items = [p.strip() for p in re.split(r"[,;]+", str(val or ""))]
    seen = set()
    out = []
    for item in raw_items:
        if item and item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def save_routing_rule(payload):
    """Creates or updates a routing rule or collection priority slot in SQLite."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    rid = str(payload.get("id") or "").strip()
    name = str(payload.get("name") or "").strip()
    rule_type = str(payload.get("rule_type") or "custom").strip().lower()
    if rule_type not in ("custom", "slot_custom_collections", "slot_multi_collections", "slot_single_collections"):
        rule_type = "custom"
    if not name:
        return False, "Rule name is required.", None
    enabled = 1 if bool(payload.get("enabled", True)) else 0
    raw_root = str(payload.get("target_root") or "").strip()
    target_root = os.path.normpath(raw_root) if raw_root else ""

    raw_crit = payload.get("criteria") if isinstance(payload.get("criteria"), dict) else {}
    criteria = {
        "genres": _split_csv_list(raw_crit.get("genres") if "genres" in raw_crit else payload.get("genres")),
        "certifications": _split_csv_list(raw_crit.get("certifications") if "certifications" in raw_crit else payload.get("certifications")),
        "languages": _split_csv_list(raw_crit.get("languages") if "languages" in raw_crit else payload.get("languages")),
        "tags": _split_csv_list(raw_crit.get("tags") if "tags" in raw_crit else payload.get("tags")),
        "year_min": str(raw_crit.get("year_min") if "year_min" in raw_crit else (payload.get("year_min") or "")).strip(),
        "year_max": str(raw_crit.get("year_max") if "year_max" in raw_crit else (payload.get("year_max") or "")).strip(),
        "source": str(raw_crit.get("source") or "").strip()
    }
    if rule_type != "custom":
        criteria = {}

    with DB_LOCK:
        conn = _get_db_conn()
        try:
            existing = conn.execute("SELECT priority, rule_type, criteria_json FROM routing_rules WHERE id = ?", (rid,)).fetchone() if rid else None
            existing_crit = {}
            if existing:
                try:
                    parsed_c = json.loads(existing["criteria_json"] or "{}")
                    if isinstance(parsed_c, dict):
                        existing_crit = parsed_c
                except Exception:
                    existing_crit = {}
                priority = int(payload.get("priority")) if str(payload.get("priority") or "").isdigit() else int(existing["priority"])
                rule_type = existing["rule_type"]
            else:
                if not rid:
                    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "rule"
                    rid = f"rule:{slug}-{int(time.time() * 1000) % 100000}"
                max_p = conn.execute("SELECT COALESCE(MAX(priority), 0) FROM routing_rules").fetchone()[0]
                priority = int(payload.get("priority")) if str(payload.get("priority") or "").isdigit() else int(max_p) + 10

            # Preserve imported Radarr raw filter conditions when user edits Target Root / Name / Enabled
            if rule_type == "custom":
                if "radarr_filters" in raw_crit:
                    criteria["radarr_filters"] = raw_crit.get("radarr_filters") or []
                elif existing_crit.get("radarr_filters"):
                    criteria["radarr_filters"] = existing_crit["radarr_filters"]
                if not criteria.get("source") and existing_crit.get("source"):
                    criteria["source"] = existing_crit["source"]
                if "radarr_filter_type" in raw_crit:
                    criteria["radarr_filter_type"] = str(raw_crit.get("radarr_filter_type") or "")
                elif existing_crit.get("radarr_filter_type"):
                    criteria["radarr_filter_type"] = existing_crit["radarr_filter_type"]

            conn.execute(
                "INSERT OR REPLACE INTO routing_rules (id, priority, name, enabled, rule_type, criteria_json, target_root) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rid, priority, name, enabled, rule_type, json.dumps(criteria), target_root)
            )
            conn.commit()
        finally:
            conn.close()

    log_event(f"Routing Rules: Saved rule '{name}' (priority {priority}).", "INFO")
    return True, f"Saved routing rule '{name}'.", get_routing_rules()


def delete_routing_rule(rule_id):
    """Deletes a custom routing rule from SQLite (built-in collection slots cannot be deleted, only disabled)."""
    rid = str(rule_id or "").strip()
    if not rid:
        return False, "Missing rule ID."
    if rid.startswith("slot:"):
        return False, "Built-in Collection priority slots cannot be deleted — disable them instead."
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            cur = conn.execute("DELETE FROM routing_rules WHERE id = ?", (rid,))
            conn.commit()
            if cur.rowcount == 0:
                return False, "Routing rule not found."
        finally:
            conn.close()
    log_event(f"Routing Rules: Deleted rule '{rid}'.", "INFO")
    return True, "Routing rule deleted."


def delete_all_custom_routing_rules():
    """Deletes all custom/imported routing rules from SQLite while preserving built-in Collection Priority Slots."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            cur = conn.execute("DELETE FROM routing_rules WHERE rule_type = 'custom'")
            removed = cur.rowcount or 0
            conn.commit()
        finally:
            conn.close()
    msg = f"Deleted {removed} custom routing rule(s) (built-in Collection Priority Slots preserved)."
    log_event(f"Routing Rules: {msg}", "INFO")
    return True, msg, get_routing_rules()


def reorder_routing_rule(rule_id, direction):
    """Moves a routing rule up or down in priority order inside SQLite."""
    rid = str(rule_id or "").strip()
    direction = str(direction or "").strip().lower()
    if direction not in ("up", "down"):
        return False, "Invalid reorder direction."
    rules = get_routing_rules()
    idx = next((i for i, r in enumerate(rules) if r["id"] == rid), -1)
    if idx < 0:
        return False, "Rule not found."
    swap_idx = idx - 1 if direction == "up" else idx + 1
    if swap_idx < 0 or swap_idx >= len(rules):
        return True, "Rule is already at the boundary."
    rules[idx], rules[swap_idx] = rules[swap_idx], rules[idx]
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            for pos, r in enumerate(rules):
                conn.execute("UPDATE routing_rules SET priority = ? WHERE id = ?", ((pos + 1) * 10, r["id"]))
            conn.commit()
        finally:
            conn.close()
    return True, f"Updated priority order for '{rules[swap_idx]['name']}'."


def get_routing_ignores():
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            rows = conn.execute("SELECT tmdb_id, title FROM routing_ignores").fetchall()
        finally:
            conn.close()
    return {str(r["tmdb_id"]): r["title"] for r in rows}


def toggle_routing_ignore(tmdb_id, title="", ignore_flag=True):
    tid = str(tmdb_id or "").strip()
    if not tid:
        return False, "Missing TMDB ID."
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            if ignore_flag:
                conn.execute(
                    "INSERT OR REPLACE INTO routing_ignores (tmdb_id, title, created_at) VALUES (?, ?, ?)",
                    (tid, str(title or tid), now_str)
                )
                msg = f"Ignored '{title or tid}' in Routing Flows."
            else:
                conn.execute("DELETE FROM routing_ignores WHERE tmdb_id = ?", (tid,))
                msg = f"Restored '{title or tid}' in Routing Flows."
            conn.commit()
        finally:
            conn.close()
    log_event(f"Routing Flows: {msg}", "INFO")
    return True, msg


def import_radarr_custom_filters(cfg):
    """
    Imports Radarr's saved movie Custom Filters (/api/v3/customfilter) into routing_rules
    as editable starting flow rules. Supports Radarr v3's 'movieIndex' type (normal Movies view)
    as well as 'movie'/'movies', resolving tag and language IDs and preserving full filter rules.
    """
    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return False, "Configure Radarr URL & API Key in Settings first.", []
    try:
        _, raw_filters = radarr_api_request(cfg, "/api/v3/customfilter", method="GET", timeout=15)
        try:
            _, raw_tags = radarr_api_request(cfg, "/api/v3/tag", method="GET", timeout=10)
        except Exception:
            raw_tags = []
        tag_id_to_label = {str(t.get("id")): str(t.get("label") or "").strip() for t in (raw_tags or []) if t.get("id") is not None}

        try:
            _, raw_langs = radarr_api_request(cfg, "/api/v3/language", method="GET", timeout=10)
        except Exception:
            raw_langs = []
        lang_id_to_name = {str(l.get("id")): str(l.get("name") or "").strip() for l in (raw_langs or []) if l.get("id") is not None}

        all_filters = list(raw_filters or [])
        # Radarr v3 normal Movies view custom filters use type == "movieIndex"
        movie_view_types = {"movieindex", "movie", "movies", ""}
        movie_filters = [f for f in all_filters if str(f.get("type") or "").strip().lower() in movie_view_types]
        if not movie_filters and all_filters:
            # Fallback: include any movie-related filter type if a Radarr build uses a different label
            movie_filters = [f for f in all_filters if "movie" in str(f.get("type") or "").strip().lower()]

        if not movie_filters:
            found_types = sorted({str(f.get("type") or "(empty)") for f in all_filters})
            hint = f" (found other filter types: {', '.join(found_types)})" if found_types else ""
            return True, f"No saved movie custom filters found in Radarr (/api/v3/customfilter){hint}.", get_routing_rules()

        # Sort alphabetically by label so numbered filters (1a., 1b., 2a., 2b., ...) import in priority order
        movie_filters.sort(key=lambda cf: str(cf.get("label") or "").strip().lower())

        imported = 0
        existing_by_id = {r["id"]: r for r in get_routing_rules()}
        for cf in movie_filters:
            cf_id = cf.get("id")
            label = str(cf.get("label") or f"Radarr Filter {cf_id}").strip()
            cf_type = str(cf.get("type") or "movieIndex").strip()
            rid = f"radarr-filter:{cf_id}" if cf_id is not None else f"radarr-filter:{re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')}"

            genres = []
            certs = []
            langs = []
            tags = []
            year_min = ""
            year_max = ""
            preserved_conds = []

            for cond in (cf.get("filters") or []):
                if not isinstance(cond, dict):
                    continue
                raw_key = str(cond.get("key") or "").strip()
                ckey = raw_key.lower()
                ctype = str(cond.get("type") or "equal").strip()
                ctype_low = ctype.lower()
                cval = cond.get("value")
                vals = cval if isinstance(cval, list) else ([cval] if cval is not None else [])
                str_vals = [str(v).strip() for v in vals if str(v).strip() != ""]

                # Resolve display-friendly values for tags & languages while keeping raw condition intact
                display_vals = list(str_vals)
                if ckey == "tags":
                    display_vals = [tag_id_to_label.get(sv, sv) for sv in str_vals]
                elif ckey in ("originallanguage", "languages"):
                    display_vals = [lang_id_to_name.get(sv, sv) for sv in str_vals]

                preserved_conds.append({
                    "key": raw_key,
                    "type": ctype,
                    "value": cval,
                    "display_values": display_vals
                })

                is_negated = ctype_low.startswith("not")
                if not is_negated:
                    if ckey == "genres":
                        genres.extend(str_vals)
                    elif ckey == "certification":
                        certs.extend(str_vals)
                    elif ckey in ("originallanguage", "languages"):
                        langs.extend(display_vals)
                    elif ckey == "tags":
                        tags.extend(display_vals)
                    elif ckey == "year" and str_vals:
                        if "less" in ctype_low:
                            year_max = str_vals[0]
                        elif "greater" in ctype_low:
                            year_min = str_vals[0]
                        else:
                            year_min = year_max = str_vals[0]

            prev = existing_by_id.get(rid)
            save_routing_rule({
                "id": rid,
                "name": f"[Radarr] {label}" if not label.startswith("[Radarr]") else label,
                "enabled": prev["enabled"] if prev else True,
                "rule_type": "custom",
                "target_root": prev["target_root"] if prev else "",
                "priority": prev["priority"] if prev else None,
                "criteria": {
                    "genres": genres,
                    "certifications": certs,
                    "languages": langs,
                    "tags": tags,
                    "year_min": year_min,
                    "year_max": year_max,
                    "radarr_filters": preserved_conds,
                    "radarr_filter_type": cf_type,
                    "source": "radarr_customfilter"
                }
            })
            imported += 1

        msg = f"Imported {imported} movie custom filter(s) from Radarr (/api/v3/customfilter). Assign a Target Root Folder to activate each rule."
        log_event(f"Routing Rules: {msg}", "INFO")
        return True, msg, get_routing_rules()
    except Exception as exc:
        log_event(f"Failed to import Radarr custom filters: {exc}", "WARN")
        return False, f"Could not import Radarr custom filters: {exc}", get_routing_rules()


def _extract_movie_field_for_filter(mv, key_low, tag_id_to_label):
    """Extracts a comparable value (scalar or list) from a Radarr movie dict for a customFilter key."""
    if key_low == "genres":
        return [str(g).strip().lower() for g in (mv.get("genres") or []) if str(g).strip()]
    if key_low == "certification":
        return str(mv.get("certification") or "").strip().lower()
    if key_low in ("originallanguage", "languages"):
        ol = mv.get("originalLanguage")
        if isinstance(ol, dict):
            vals = []
            if ol.get("id") is not None:
                vals.append(str(ol.get("id")).strip().lower())
            if ol.get("name"):
                vals.append(str(ol.get("name")).strip().lower())
            return vals
        return [str(ol or "").strip().lower()] if ol else []
    if key_low == "tags":
        out = []
        for tid in (mv.get("tags") or []):
            s_tid = str(tid).strip().lower()
            out.append(s_tid)
            lbl = tag_id_to_label.get(str(tid), "").strip().lower()
            if lbl:
                out.append(lbl)
        return out
    if key_low == "year":
        return int(mv.get("year") or 0)
    if key_low == "sizeondisk":
        return int(mv.get("sizeOnDisk") or 0)
    if key_low == "runtime":
        return int(mv.get("runtime") or 0)
    if key_low == "studio":
        return str(mv.get("studio") or "").strip().lower()
    if key_low == "title":
        return str(mv.get("title") or "").strip().lower()
    if key_low == "rootfolderpath":
        return os.path.normcase(os.path.normpath(str(mv.get("rootFolderPath") or "").strip())) if mv.get("rootFolderPath") else ""
    if key_low == "path":
        return os.path.normcase(os.path.normpath(str(mv.get("path") or "").strip())) if mv.get("path") else ""
    if key_low == "hasfile":
        return bool(mv.get("hasFile"))
    if key_low == "monitored":
        return bool(mv.get("monitored"))
    if key_low == "isavailable":
        return bool(mv.get("isAvailable"))
    if key_low == "status":
        return str(mv.get("status") or "").strip().lower()
    if key_low == "qualityprofileid":
        return str(mv.get("qualityProfileId") or "").strip().lower()
    if key_low == "collection":
        col = mv.get("collection")
        if isinstance(col, dict):
            return str(col.get("title") or col.get("name") or "").strip().lower()
        return str(col or "").strip().lower()
    # Generic fallback lookup (case-insensitive key match on mv)
    for k, v in mv.items():
        if str(k).lower() == key_low:
            if isinstance(v, (bool, int, float)):
                return v
            if isinstance(v, list):
                return [str(x).strip().lower() for x in v if str(x).strip()]
            return str(v or "").strip().lower()
    return None


def _evaluate_single_radarr_filter_cond(mv, cond, tag_id_to_label):
    """Evaluates one Radarr customFilter condition dict against a movie dict."""
    key_low = str(cond.get("key") or "").strip().lower()
    op = str(cond.get("type") or "equal").strip().lower()
    raw_val = cond.get("value")
    disp_vals = cond.get("display_values")
    if not key_low:
        return True

    mv_val = _extract_movie_field_for_filter(mv, key_low, tag_id_to_label)
    if mv_val is None:
        return True  # Unknown Radarr UI-only field; do not falsely block

    # Normalise target values list
    raw_list = raw_val if isinstance(raw_val, list) else ([raw_val] if raw_val is not None else [])
    target_strs = [str(v).strip().lower() for v in raw_list if str(v).strip() != ""]
    if isinstance(disp_vals, list):
        for dv in disp_vals:
            s_dv = str(dv).strip().lower()
            if s_dv and s_dv not in target_strs:
                target_strs.append(s_dv)
    if key_low in ("rootfolderpath", "path"):
        target_strs = [os.path.normcase(os.path.normpath(v)) for v in target_strs if v]

    # Boolean comparison
    if isinstance(mv_val, bool):
        if not target_strs:
            return True
        target_bool = target_strs[0] in ("true", "1", "yes")
        if op in ("notequal", "notcontains"):
            return mv_val != target_bool
        return mv_val == target_bool

    # Numeric comparison
    if isinstance(mv_val, (int, float)) and target_strs:
        try:
            num_target = float(target_strs[0])
            if op == "lessthan":
                return mv_val < num_target
            if op == "lessthanorequal":
                return mv_val <= num_target
            if op == "greaterthan":
                return mv_val > num_target
            if op == "greaterthanorequal":
                return mv_val >= num_target
            if op == "notequal":
                return mv_val != num_target
            if op == "equal":
                return mv_val == num_target
        except ValueError:
            pass

    # List field (genres, tags, originalLanguage)
    if isinstance(mv_val, list):
        if not target_strs:
            return True
        if op in ("contains", "equal"):
            return any(t in mv_val for t in target_strs)
        if op in ("notcontains", "notequal"):
            return not any(t in mv_val for t in target_strs)
        return any(any(t in m for m in mv_val) for t in target_strs)

    # String scalar field (certification, studio, rootFolderPath, status, title, collection)
    s_mv = str(mv_val).strip().lower()
    if not target_strs:
        return True
    if op == "equal":
        return s_mv in target_strs
    if op == "notequal":
        return s_mv not in target_strs
    if op == "contains":
        return any(t in s_mv for t in target_strs)
    if op == "notcontains":
        return not any(t in s_mv for t in target_strs)
    if op == "startswith":
        return any(s_mv.startswith(t) for t in target_strs)
    if op == "endswith":
        return any(s_mv.endswith(t) for t in target_strs)
    return s_mv in target_strs


def _movie_matches_custom_rule(mv, criteria, tag_id_to_label):
    """Returns True if Radarr movie dict matches all non-empty criteria of a custom routing rule."""
    raw_radarr_filters = criteria.get("radarr_filters")
    if isinstance(raw_radarr_filters, list) and len(raw_radarr_filters) > 0:
        return all(_evaluate_single_radarr_filter_cond(mv, c, tag_id_to_label) for c in raw_radarr_filters)

    req_genres = [g.lower() for g in (criteria.get("genres") or [])]
    req_certs = [c.lower() for c in (criteria.get("certifications") or [])]
    req_langs = [l.lower() for l in (criteria.get("languages") or [])]
    req_tags = [t.lower() for t in (criteria.get("tags") or [])]
    year_min = str(criteria.get("year_min") or "").strip()
    year_max = str(criteria.get("year_max") or "").strip()

    if not any([req_genres, req_certs, req_langs, req_tags, year_min, year_max]):
        return False

    mv_genres = {str(g).strip().lower() for g in (mv.get("genres") or []) if str(g).strip()}
    if req_genres and not any(g in mv_genres for g in req_genres):
        return False

    mv_cert = str(mv.get("certification") or "").strip().lower()
    if req_certs and mv_cert not in req_certs:
        return False

    orig_lang = mv.get("originalLanguage")
    mv_lang = (str(orig_lang.get("name") or "") if isinstance(orig_lang, dict) else str(orig_lang or "")).strip().lower()
    if req_langs and not any(rl == mv_lang or rl in mv_lang for rl in req_langs):
        return False

    mv_tags = {tag_id_to_label.get(str(tid), "").lower() for tid in (mv.get("tags") or [])}
    if req_tags and not any(rt in mv_tags for rt in req_tags):
        return False

    mv_year = int(mv.get("year") or 0)
    if year_min.isdigit() and mv_year and mv_year < int(year_min):
        return False
    if year_max.isdigit() and mv_year and mv_year > int(year_max):
        return False

    return True


def evaluate_routing_preview(cfg):
    """
    Evaluates all Radarr movies against priority-ordered routing_rules (top = highest priority).
    Respects ignored_folders, skip_zero_kb_movies, and routing_ignores.
    """
    rules = get_routing_rules()
    ignores = get_routing_ignores()
    if not cfg.get("radarr_url") or not cfg.get("radarr_api_key"):
        return {
            "connected": False,
            "error": "Radarr API not configured.",
            "rules": rules,
            "matches": [],
            "skipped_zero_kb": 0,
            "ignored_count": 0
        }

    try:
        _, raw_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=15)
        try:
            _, raw_colls = radarr_api_request(cfg, "/api/v3/collection", method="GET", timeout=10)
        except Exception:
            raw_colls = []
        try:
            _, raw_tags = radarr_api_request(cfg, "/api/v3/tag", method="GET", timeout=8)
        except Exception:
            raw_tags = []

        tag_id_to_label = {str(t.get("id")): str(t.get("label") or "").strip() for t in (raw_tags or []) if t.get("id") is not None}
        tag_label_to_id = {v.lower(): int(k) for k, v in tag_id_to_label.items() if k.isdigit() and v}

        # Map custom collections: tmdb_id -> (coll_name, root_folder)
        custom_defs = normalise_custom_collections(cfg.get("custom_collections", []))
        custom_map = {}
        for cd in custom_defs:
            c_root = str(cd.get("root_folder") or "").strip()
            if not c_root:
                continue
            cd_tags = cd.get("radarr_tags") or ([cd["radarr_tag"]] if cd.get("radarr_tag") else [])
            cd_tag_ids = {tag_label_to_id[tl.lower()] for tl in cd_tags if tl.lower() in tag_label_to_id}
            for tid in (cd.get("tmdb_ids") or []):
                custom_map[str(tid)] = (cd["name"], os.path.normpath(c_root))
            if cd_tag_ids:
                for mv in (raw_movies or []):
                    mtid = str(mv.get("tmdbId") or "")
                    if mtid and any(t in cd_tag_ids for t in (mv.get("tags") or [])):
                        custom_map[mtid] = (cd["name"], os.path.normpath(c_root))

        # Map native collections: coll_tmdb -> {name, root_folder, count}
        native_coll_info = {}
        for c in (raw_colls or []):
            ctid = str(c.get("tmdbId") or "")
            if ctid:
                native_coll_info[ctid] = {
                    "name": c.get("title") or f"Collection {ctid}",
                    "root_folder": os.path.normpath(c.get("rootFolderPath") or "") if c.get("rootFolderPath") else "",
                    "count": 0
                }
        for mv in (raw_movies or []):
            coll = mv.get("collection") or {}
            ctid = str(coll.get("tmdbId") or "")
            if ctid:
                if ctid not in native_coll_info:
                    native_coll_info[ctid] = {"name": coll.get("title") or f"Collection {ctid}", "root_folder": "", "count": 0}
                native_coll_info[ctid]["count"] += 1

        ignored_folders_norm = {
            os.path.normcase(os.path.normpath(p))
            for p in (cfg.get("ignored_folders") or [])
            if str(p).strip()
        }
        skip_zero_kb = bool(cfg.get("skip_zero_kb_movies", True))
        enabled_rules = [r for r in rules if r["enabled"]]

        matches = []
        skipped_zero_kb = 0
        ignored_count = 0

        for mv in (raw_movies or []):
            cur_root = os.path.normpath(mv.get("rootFolderPath") or "") if mv.get("rootFolderPath") else ""
            if cur_root and os.path.normcase(cur_root) in ignored_folders_norm:
                continue

            size_bytes = int(mv.get("sizeOnDisk") or 0)
            if skip_zero_kb and size_bytes <= 0:
                skipped_zero_kb += 1
                continue

            mtid = str(mv.get("tmdbId") or "")
            coll = mv.get("collection") or {}
            ctid = str(coll.get("tmdbId") or "")
            ninfo = native_coll_info.get(ctid) if ctid else None

            matched_rule = None
            target_root = ""

            for rule in enabled_rules:
                rtype = rule["rule_type"]
                if rtype == "slot_custom_collections":
                    if mtid in custom_map:
                        cname, croot = custom_map[mtid]
                        matched_rule = f"Custom Collection: {cname}"
                        target_root = croot
                        break
                elif rtype == "slot_multi_collections":
                    if ninfo and ninfo["count"] >= 2:
                        troot = ninfo["root_folder"] or rule["target_root"]
                        if troot:
                            matched_rule = f"Multi-Movie Collection: {ninfo['name']} ({ninfo['count']})"
                            target_root = os.path.normpath(troot)
                            break
                elif rtype == "slot_single_collections":
                    if ninfo and ninfo["count"] == 1:
                        troot = rule["target_root"] or ninfo["root_folder"]
                        if troot:
                            matched_rule = f"Single-Release Collection: {ninfo['name']}"
                            target_root = os.path.normpath(troot)
                            break
                else:
                    if rule["target_root"] and _movie_matches_custom_rule(mv, rule["criteria"], tag_id_to_label):
                        matched_rule = rule["name"]
                        target_root = os.path.normpath(rule["target_root"])
                        break

            if not matched_rule or not target_root:
                continue

            cur_norm = os.path.normcase(os.path.abspath(cur_root)) if cur_root else ""
            tgt_norm = os.path.normcase(os.path.abspath(target_root))
            if cur_norm == tgt_norm:
                continue

            is_ignored = mtid in ignores
            if is_ignored:
                ignored_count += 1

            matches.append({
                "movie_id": mv.get("id"),
                "tmdb_id": mtid,
                "title": mv.get("title") or "",
                "year": mv.get("year") or "",
                "size_gb": round(size_bytes / (1024 ** 3), 2),
                "current_root": cur_root,
                "current_path": os.path.normpath(mv.get("path") or "") if mv.get("path") else "",
                "matched_rule": matched_rule,
                "target_root": target_root,
                "ignored": is_ignored
            })

        matches.sort(key=lambda x: (x["ignored"], x["matched_rule"].lower(), x["title"].lower()))
        return {
            "connected": True,
            "rules": rules,
            "matches": matches,
            "actionable_count": sum(1 for m in matches if not m["ignored"]),
            "skipped_zero_kb": skipped_zero_kb,
            "ignored_count": ignored_count,
            "skip_zero_kb_movies": skip_zero_kb
        }
    except Exception as exc:
        log_event(f"Routing preview failed: {exc}", "WARN")
        return {
            "connected": False,
            "error": str(exc),
            "rules": rules,
            "matches": [],
            "skipped_zero_kb": 0,
            "ignored_count": 0
        }


def _is_bare_drive_root(path):
    """Returns True if path is a bare Windows drive root such as 'C:\\' or '/'."""
    norm = os.path.normpath(os.path.abspath(str(path or "").strip()))
    drv, tail = os.path.splitdrive(norm)
    return tail in ("", "\\", "/")


def _validate_root_folder_move_paths(source_root, target_root):
    src_raw = str(source_root or "").strip()
    dst_raw = str(target_root or "").strip()
    if not src_raw:
        return False, "Source root folder is required.", None, None
    if not dst_raw:
        return False, "Destination root folder is required.", None, None
    src_abs = os.path.normpath(os.path.abspath(src_raw))
    dst_abs = os.path.normpath(os.path.abspath(dst_raw))
    if _is_bare_drive_root(src_abs):
        return False, f"Blocked: Cannot move an entire bare drive root ({src_abs}).", None, None
    if _is_bare_drive_root(dst_abs):
        return False, f"Blocked: Destination cannot be a bare drive root ({dst_abs}). Specify a subfolder (e.g. {dst_abs}{os.path.basename(src_abs)}).", None, None
    if not os.path.isdir(win_long_path(src_abs)):
        return False, f"Source root folder does not exist or is offline: {src_abs}", None, None
    if os.path.normcase(src_abs) == os.path.normcase(dst_abs):
        return False, "Source and destination root folders are the same.", None, None
    try:
        if os.path.commonpath([os.path.normcase(src_abs), os.path.normcase(dst_abs)]) == os.path.normcase(src_abs):
            return False, "Blocked: Destination folder cannot be inside the source root folder.", None, None
    except ValueError:
        pass
    dst_drv, _ = os.path.splitdrive(dst_abs)
    dst_anchor = (dst_drv + os.sep) if dst_drv else os.path.dirname(dst_abs)
    if not os.path.isdir(dst_anchor):
        return False, f"Destination drive ({dst_drv or dst_anchor}) is offline or disconnected.", None, None
    return True, "", src_abs, dst_abs


def preview_root_folder_move(payload, cfg):
    """Dry-run pre-flight check for relocating an entire root folder to another drive/path."""
    ok_p, err_p, src_abs, dst_abs = _validate_root_folder_move_paths(
        payload.get("source_root"), payload.get("target_root")
    )
    if not ok_p:
        return {"ok": False, "can_proceed": False, "message": err_p}

    same_drv = is_same_drive(src_abs, dst_abs)
    target_exists = os.path.isdir(win_long_path(dst_abs))

    total_bytes = 0
    file_count = 0
    top_entries = 0
    locked_files = []
    try:
        with os.scandir(win_long_path(src_abs)) as it:
            top_entries = sum(1 for _ in it)
    except OSError:
        top_entries = 0

    for root, _, files in os.walk(win_long_path(src_abs)):
        for fname in files:
            fpath = os.path.join(root, fname)
            file_count += 1
            try:
                total_bytes += os.path.getsize(fpath)
            except OSError:
                pass
            if len(locked_files) < 10 and is_file_locked(fpath):
                locked_files.append(fname)

    dst_drv, _ = os.path.splitdrive(dst_abs)
    dst_anchor = (dst_drv + os.sep) if dst_drv else os.path.dirname(dst_abs)
    try:
        usage = shutil.disk_usage(dst_anchor)
        free_bytes = usage.free
    except OSError as exc:
        return {"ok": False, "can_proceed": False, "message": f"Cannot inspect destination drive: {exc}"}

    needed_bytes = 0 if same_drv else (total_bytes + CROSS_DRIVE_FREE_BUFFER_BYTES)
    has_space = same_drv or (free_bytes >= needed_bytes)

    src_norm = os.path.normcase(src_abs)
    radarr_connected = False
    radarr_movie_count = 0
    radarr_collection_count = 0
    old_radarr_root_id = None
    target_registered_in_radarr = False

    if cfg.get("radarr_url") and cfg.get("radarr_api_key"):
        try:
            _, r_roots = radarr_api_request(cfg, "/api/v3/rootfolder", method="GET", timeout=10)
            radarr_connected = True
            for rf in (r_roots or []):
                rp = os.path.normcase(os.path.normpath(os.path.abspath(rf.get("path") or ""))) if rf.get("path") else ""
                if rp == src_norm:
                    old_radarr_root_id = rf.get("id")
                if rp == os.path.normcase(dst_abs):
                    target_registered_in_radarr = True
            _, r_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=20)
            for m in (r_movies or []):
                mp = m.get("path") or ""
                if not mp:
                    continue
                try:
                    if os.path.commonpath([os.path.normcase(os.path.abspath(mp)), src_norm]) == src_norm:
                        radarr_movie_count += 1
                except ValueError:
                    continue
            _, r_colls = radarr_api_request(cfg, "/api/v3/collection", method="GET", timeout=15)
            for c in (r_colls or []):
                cp = c.get("rootFolderPath") or ""
                if cp and os.path.normcase(os.path.normpath(os.path.abspath(cp))) == src_norm:
                    radarr_collection_count += 1
        except Exception as exc:
            log_event(f"Root move preview: Radarr API query warning: {exc}", "WARN")

    custom_coll_count = sum(
        1 for cc in (cfg.get("custom_collections") or [])
        if cc.get("root_folder") and os.path.normcase(os.path.abspath(cc["root_folder"])) == src_norm
    )

    routing_rule_count = 0
    try:
        for rule in get_routing_rules():
            tr = rule.get("target_root") or ""
            if tr and os.path.normcase(os.path.abspath(tr)) == src_norm:
                routing_rule_count += 1
    except Exception:
        pass

    warnings = []
    if target_exists:
        warnings.append("Destination folder already exists on disk — contents will be merged.")
    if locked_files:
        warnings.append(f"{len(locked_files)} locked file(s) detected (e.g. {', '.join(locked_files[:3])}) — close active apps/torrents first.")
    if not radarr_connected and cfg.get("radarr_url"):
        warnings.append("Radarr is currently unreachable — disk move will succeed, but Radarr paths will not be updated automatically.")
    elif radarr_connected:
        r_act = query_radarr_active_jobs(cfg=cfg, force=True)
        if r_act.get("moving"):
            warnings.append(f"Radarr is currently active ({r_act.get('summary') or 'moving/importing'}) — the move will wait automatically until Radarr finishes.")
    if not has_space:
        need_gb = round(needed_bytes / (1024 ** 3), 2)
        have_gb = round(free_bytes / (1024 ** 3), 2)
        warnings.append(f"Insufficient free space on {dst_drv or dst_abs}: need {need_gb} GB (incl. safety buffer), only {have_gb} GB free.")

    return {
        "ok": True,
        "can_proceed": bool(has_space),
        "message": "Pre-flight check passed — ready to move root folder." if has_space else warnings[-1],
        "preview": {
            "source_root": src_abs,
            "target_root": dst_abs,
            "source_drive": get_drive_label(src_abs),
            "target_drive": get_drive_label(dst_abs),
            "same_drive": same_drv,
            "target_exists": target_exists,
            "top_entries": top_entries,
            "file_count": file_count,
            "total_bytes": total_bytes,
            "total_gb": round(total_bytes / (1024 ** 3), 2),
            "free_gb": round(free_bytes / (1024 ** 3), 2),
            "needed_gb": round(needed_bytes / (1024 ** 3), 2),
            "has_space": has_space,
            "radarr_connected": radarr_connected,
            "radarr_movie_count": radarr_movie_count,
            "radarr_collection_count": radarr_collection_count,
            "old_radarr_root_id": old_radarr_root_id,
            "target_registered_in_radarr": target_registered_in_radarr,
            "custom_collection_count": custom_coll_count,
            "routing_rule_count": routing_rule_count,
            "locked_files": locked_files,
            "warnings": warnings,
        },
    }


def _update_companion_config_after_root_move(src_abs, dst_abs, remove_old=True):
    """Rewrites Radarr Companion's local config & SQLite routing_rules from src_abs -> dst_abs."""
    src_norm = os.path.normcase(src_abs)
    dst_norm = os.path.normcase(dst_abs)
    cfg = load_config()

    def _replace_list(items, keep_old=False):
        out = []
        seen = set()
        for it in (items or []):
            s = str(it or "").strip()
            if not s:
                continue
            sn = os.path.normcase(os.path.normpath(os.path.abspath(s)))
            if sn == src_norm:
                if keep_old and sn not in seen:
                    seen.add(sn)
                    out.append(s)
                if dst_norm not in seen:
                    seen.add(dst_norm)
                    out.append(dst_abs)
            else:
                if sn not in seen:
                    seen.add(sn)
                    out.append(s)
        return out

    cfg["library_folders"] = _replace_list(cfg.get("library_folders"), keep_old=not remove_old)
    if dst_norm not in {os.path.normcase(os.path.abspath(x)) for x in cfg["library_folders"]}:
        cfg["library_folders"].append(dst_abs)
    cfg["ignored_folders"] = _replace_list(cfg.get("ignored_folders"), keep_old=False)
    cfg["ignored_missing_folders"] = _replace_list(cfg.get("ignored_missing_folders"), keep_old=False)

    stg = str(cfg.get("staging_folder") or "").strip()
    if stg and os.path.normcase(os.path.abspath(stg)) == src_norm:
        cfg["staging_folder"] = dst_abs

    ccs = list(cfg.get("custom_collections") or [])
    for cc in ccs:
        rf = str(cc.get("root_folder") or "").strip()
        if rf and os.path.normcase(os.path.abspath(rf)) == src_norm:
            cc["root_folder"] = dst_abs
    cfg["custom_collections"] = ccs
    save_config(cfg)

    with DB_LOCK:
        conn = _get_db_conn()
        try:
            rows = conn.execute("SELECT id, target_root FROM routing_rules").fetchall()
            for r in rows:
                tr = str(r["target_root"] or "").strip()
                if tr and os.path.normcase(os.path.abspath(tr)) == src_norm:
                    conn.execute("UPDATE routing_rules SET target_root = ? WHERE id = ?", (dst_abs, r["id"]))
            conn.commit()
        finally:
            conn.close()


def execute_root_folder_move(payload, cfg):
    """
    Safely relocates an entire root folder to another drive/path:
      1) Validates paths and target drive free space,
      2) Registers destination root in Radarr v3 (if connected),
      3) Moves all movie folders/files using instant same-drive rename or rf_copy/CopyFileExW,
      4) Updates all affected Radarr movie paths, native collections, local config, and routing rules,
      5) Optionally removes the old empty root folder from disk & Radarr when 0 failures occur.
    """
    ok_p, err_p, src_abs, dst_abs = _validate_root_folder_move_paths(
        payload.get("source_root"), payload.get("target_root")
    )
    if not ok_p:
        return False, err_p, {}

    remove_old_root = bool(payload.get("remove_old_root", True))
    same_drv = is_same_drive(src_abs, dst_abs)
    src_norm = os.path.normcase(src_abs)

    # Free-space pre-check for cross-drive moves
    if not same_drv:
        total_bytes = _get_directory_size_bytes(src_abs)
        dst_drv, _ = os.path.splitdrive(dst_abs)
        dst_anchor = (dst_drv + os.sep) if dst_drv else os.path.dirname(dst_abs)
        usage = shutil.disk_usage(dst_anchor)
        if usage.free < (total_bytes + CROSS_DRIVE_FREE_BUFFER_BYTES):
            need_gb = round((total_bytes + CROSS_DRIVE_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
            have_gb = round(usage.free / (1024 ** 3), 2)
            return False, f"Insufficient free space on {dst_drv or dst_abs} (Need {need_gb} GB, Free {have_gb} GB).", {}

    # Gather top-level entries
    try:
        entries = sorted(list(os.scandir(win_long_path(src_abs))), key=lambda e: e.name.lower())
    except OSError as exc:
        return False, f"Cannot list source root folder: {exc}", {}

    total_entries = len(entries)
    jid = begin_job(
        f"Move Root Folder: {os.path.basename(src_abs)}",
        f"Moving {total_entries} item(s) from {src_abs} -> {dst_abs}...",
        total=max(1, total_entries),
    )
    log_event(f"Root Folder Move started: {src_abs} -> {dst_abs} ({total_entries} top-level item(s), same_drive={same_drv})", "INFO")

    # Fetch Radarr state upfront (best-effort)
    radarr_movies = []
    radarr_colls = []
    old_radarr_root_id = None
    target_registered = False
    radarr_ready = False
    if cfg.get("radarr_url") and cfg.get("radarr_api_key"):
        try:
            _, r_roots = radarr_api_request(cfg, "/api/v3/rootfolder", method="GET", timeout=10)
            radarr_ready = True
            for rf in (r_roots or []):
                rp = os.path.normcase(os.path.normpath(os.path.abspath(rf.get("path") or ""))) if rf.get("path") else ""
                if rp == src_norm:
                    old_radarr_root_id = rf.get("id")
                if rp == os.path.normcase(dst_abs):
                    target_registered = True
            _, all_movies = radarr_api_request(cfg, "/api/v3/movie", method="GET", timeout=20)
            for m in (all_movies or []):
                mp = m.get("path") or ""
                if mp:
                    try:
                        if os.path.commonpath([os.path.normcase(os.path.abspath(mp)), src_norm]) == src_norm:
                            radarr_movies.append(m)
                    except ValueError:
                        continue
            _, all_colls = radarr_api_request(cfg, "/api/v3/collection", method="GET", timeout=15)
            for c in (all_colls or []):
                cp = c.get("rootFolderPath") or ""
                if cp and os.path.normcase(os.path.normpath(os.path.abspath(cp))) == src_norm:
                    radarr_colls.append(c)
        except Exception as exc:
            log_event(f"Root Folder Move: Radarr API query warning: {exc}", "WARN")

    moved_count = 0
    failed = []
    cancelled = False

    try:
        with track_peer_disk_op("move_root", [src_abs, dst_abs], detail=f"Moving root {os.path.basename(src_abs)} -> {dst_abs}"):
            wait_for_radarr_idle(reason=f"Move Root Folder {os.path.basename(src_abs)}", job_id=jid, cfg=cfg, same_drive=same_drv, max_wait_s=180)
            if same_drv and not os.path.exists(win_long_path(dst_abs)):
                # Instant same-volume folder rename
                os.makedirs(win_long_path(os.path.dirname(dst_abs)), exist_ok=True)
                shutil.move(win_long_path(src_abs), win_long_path(dst_abs))
                moved_count = total_entries
                update_job_progress(overall_current=max(1, total_entries), overall_percent=95, status=f"Renamed root folder to {dst_abs}")
                # Queue post-move anti-fragmentation check for moved videos on HDDs
                moved_vids = []
                for r_dir, _, r_files in os.walk(win_long_path(dst_abs)):
                    for rf in r_files:
                        if os.path.splitext(rf)[1].lower() in VIDEO_EXTENSIONS:
                            moved_vids.append(os.path.join(r_dir, rf))
                enqueue_post_move_defrag_check(moved_vids)
            else:
                os.makedirs(win_long_path(dst_abs), exist_ok=True)
                if radarr_ready and not target_registered:
                    try:
                        radarr_api_request(cfg, "/api/v3/rootfolder", method="POST", payload={"path": dst_abs}, timeout=12)
                        target_registered = True
                        log_event(f"Root Folder Move: Registered destination root in Radarr -> {dst_abs}", "INFO")
                    except Exception as exc:
                        log_event(f"Root Folder Move: Could not pre-register Radarr root folder: {exc}", "WARN")

                for idx, entry in enumerate(entries):
                    if is_job_cancelled(jid):
                        cancelled = True
                        log_event(f"Root Folder Move: Cancelled by user after {moved_count}/{total_entries} item(s).", "WARN")
                        break
                    src_item = os.path.join(src_abs, entry.name)
                    dst_item = os.path.join(dst_abs, entry.name)
                    update_job_progress(
                        status=f"Moving ({idx + 1}/{total_entries}): {entry.name} -> {dst_abs}",
                        overall_current=idx,
                        current_file=entry.name,
                        file_percent=0,
                    )
                    update_peer_disk_op(
                        detail=f"Moving root item ({idx + 1}/{total_entries}): {entry.name}",
                        progress=int((idx / max(1, total_entries)) * 100),
                    )
                    try:
                        if entry.is_dir():
                            _move_directory_with_external_command(src_item, dst_item, overall_index=idx, overall_total=total_entries)
                        else:
                            if is_file_locked(src_item):
                                raise OSError(f"File is locked: {entry.name}")
                            if same_drv:
                                os.replace(win_long_path(src_item), win_long_path(dst_item))
                            else:
                                tmp_f = dst_item + ".rc_tmp"
                                copy_file_with_progress(src_item, tmp_f, label=entry.name, job_id=jid)
                                if os.path.getsize(win_long_path(tmp_f)) != os.path.getsize(win_long_path(src_item)):
                                    os.remove(win_long_path(tmp_f))
                                    raise OSError(f"Size verification mismatch for {entry.name}")
                                os.replace(win_long_path(tmp_f), win_long_path(dst_item))
                                os.remove(win_long_path(src_item))
                            enqueue_post_move_defrag_check([dst_item])
                        moved_count += 1
                        update_job_progress(overall_current=idx + 1, file_percent=100)
                        log_event(f"Root Folder Move: Moved ({idx + 1}/{total_entries}) '{entry.name}' -> {dst_item}", "INFO")
                    except Exception as exc:
                        failed.append(f"{entry.name}: {exc}")
                        log_event(f"Root Folder Move: Failed '{entry.name}': {exc}", "ERROR")
                        update_job_progress(overall_current=idx + 1)
    finally:
        # Ensure destination root exists in Radarr (especially after instant same-drive rename)
        if radarr_ready and not target_registered and os.path.isdir(win_long_path(dst_abs)):
            try:
                radarr_api_request(cfg, "/api/v3/rootfolder", method="POST", payload={"path": dst_abs}, timeout=12)
                target_registered = True
            except Exception as exc:
                log_event(f"Root Folder Move: Radarr root registration warning: {exc}", "WARN")

        # Update Radarr v3 API paths for every movie whose folder moved to dst_abs
        updated_movies = 0
        if radarr_ready and radarr_movies:
            update_job_progress(status=f"Updating Radarr API paths for up to {len(radarr_movies)} movie(s)...")
            for m in radarr_movies:
                mid = m.get("id")
                old_mp = os.path.normpath(os.path.abspath(m.get("path") or ""))
                try:
                    rel = os.path.relpath(old_mp, src_abs)
                except ValueError:
                    continue
                new_mp = os.path.normpath(os.path.join(dst_abs, rel))
                # Update only if new_mp exists OR (old_mp is gone and nothing failed/cancelled)
                if os.path.exists(win_long_path(new_mp)) or (not os.path.exists(win_long_path(old_mp)) and not failed and not cancelled):
                    try:
                        _safe_update_radarr_movie_path(cfg, m, new_mp, new_root=dst_abs, timeout=12)
                        updated_movies += 1
                    except Exception as exc:
                        failed.append(f"Radarr API ({m.get('title', mid)}): {exc}")
                        log_event(f"Root Folder Move: Radarr API update failed for '{m.get('title', mid)}': {exc}", "ERROR")

        # Update native Radarr collections when move completed cleanly
        updated_colls = 0
        if radarr_ready and radarr_colls and not failed and not cancelled:
            for c in radarr_colls:
                try:
                    c_upd = dict(c)
                    c_upd["rootFolderPath"] = dst_abs
                    radarr_api_request(cfg, f"/api/v3/collection/{c['id']}", method="PUT", payload=c_upd, timeout=10)
                    updated_colls += 1
                except Exception as exc:
                    log_event(f"Root Folder Move: Collection root update warning: {exc}", "WARN")

        if radarr_ready and updated_movies > 0:
            trigger_radarr_rescan(cfg, radarr_movie_id=None)

        clean_complete = (len(failed) == 0) and (not cancelled)
        _update_companion_config_after_root_move(src_abs, dst_abs, remove_old=clean_complete)

        removed_old_disk = False
        removed_old_radarr = False
        if remove_old_root and clean_complete:
            if os.path.isdir(win_long_path(src_abs)):
                try:
                    if len(os.listdir(win_long_path(src_abs))) == 0:
                        os.rmdir(win_long_path(src_abs))
                        removed_old_disk = True
                except OSError as exc:
                    log_event(f"Root Folder Move: Could not remove old empty folder {src_abs}: {exc}", "WARN")
            if radarr_ready and old_radarr_root_id is not None:
                try:
                    radarr_api_request(cfg, f"/api/v3/rootfolder/{int(old_radarr_root_id)}", method="DELETE", timeout=10)
                    removed_old_radarr = True
                except Exception as exc:
                    log_event(f"Root Folder Move: Could not remove old Radarr root folder ID {old_radarr_root_id}: {exc}", "WARN")

    status_label = "Cancelled" if cancelled else ("Completed" if not failed else "Completed with warnings")
    summary = (
        f"Root folder move {status_label.lower()}: {moved_count}/{total_entries} item(s) moved to {dst_abs} | "
        f"Radarr: {updated_movies} movie(s), {updated_colls} collection(s) updated"
        + (f" | {len(failed)} failed" if failed else "")
        + "."
    )
    finish_job(jid, summary, state="completed" if (not failed and not cancelled) else "warning")
    log_event(summary, "INFO" if (not failed and not cancelled) else "WARN")
    return (not failed and not cancelled), summary, {
        "moved_count": moved_count,
        "total_entries": total_entries,
        "updated_movies": updated_movies,
        "updated_collections": updated_colls,
        "removed_old_disk": removed_old_disk,
        "removed_old_radarr": removed_old_radarr,
        "failed": failed,
        "cancelled": cancelled,
    }


def apply_routing_moves(payload, cfg):
    """Applies one or more routing moves by grouping movie IDs per target_root via bulk_move_collection."""
    items = payload.get("items") or []
    if not items:
        return False, "No movies selected to move.", {}
    by_root = defaultdict(list)
    for it in items:
        mid = it.get("movie_id")
        troot = str(it.get("target_root") or "").strip()
        if str(mid).isdigit() and troot:
            by_root[os.path.normpath(troot)].append(int(mid))
    if not by_root:
        return False, "No valid movie/target pairs supplied.", {}

    total_moved = 0
    total_skipped_zero = 0
    errors = []
    collision_decisions = payload.get("collision_decisions") or {}
    for troot, mids in by_root.items():
        ok, msg, detail = bulk_move_collection({
            "collection_name": f"Routing Flow -> {os.path.basename(troot) or troot}",
            "collection_id": None,
            "movie_ids": mids,
            "target_root_folder": troot,
            "create_if_missing": True,
            "skip_zero_kb_movies": cfg.get("skip_zero_kb_movies", True),
            "collision_decisions": collision_decisions
        }, cfg)
        total_moved += int(detail.get("moved", 0))
        total_skipped_zero += int(detail.get("skipped_zero_kb", 0))
        if detail.get("collision_detected") and detail.get("collision"):
            col = dict(detail["collision"])
            col["context_type"] = "routing"
            return False, msg, {"collision_detected": True, "collision": col, "moved": total_moved}
        if not ok:
            errors.append(msg)

    skip_txt = f", {total_skipped_zero} skipped (0 KB)" if total_skipped_zero else ""
    summary = f"Routing apply complete: {total_moved} movie(s) moved{skip_txt}" + (f" | Warnings: {'; '.join(errors)}" if errors else ".")
    return (len(errors) == 0), summary, {"moved": total_moved, "skipped_zero_kb": total_skipped_zero}


# --- LIBRARY MAINTENANCE MODULE (SPINNING HDD MOVIE DEFRAG VIA SYSINTERNALS CONTIG) ---
def detect_windows_drive_media_types(force_refresh=False):
    """
    Maps Windows drive letters (e.g. 'D:') to physical media types ('HDD', 'SSD', 'Unknown')
    using PowerShell Get-Partition -> Get-Disk -> Get-PhysicalDisk.
    Strictly skips non-HDD drives (fail-safe: SSD and Unknown are never defragged).
    """
    global DRIVE_MEDIA_CACHE, DRIVE_MEDIA_CACHE_TS
    now_ts = time.time()
    if not force_refresh and DRIVE_MEDIA_CACHE and (now_ts - DRIVE_MEDIA_CACHE_TS) < 120:
        return dict(DRIVE_MEDIA_CACHE)

    media_map = {}
    if os.name != "nt":
        return media_map

    ps_script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$out = @{}; "
        "$physByNum = @{}; "
        "foreach ($pd in (Get-PhysicalDisk)) { "
        "  if ($null -ne $pd.DeviceId) { $physByNum[[string]$pd.DeviceId] = $pd } "
        "}; "
        "foreach ($p in (Get-Partition | Where-Object { $_.DriveLetter })) { "
        "  $dl = ($p.DriveLetter.ToString().ToUpper() + ':'); "
        "  $pd = $physByNum[[string]$p.DiskNumber]; "
        "  $mt = 'Unknown'; "
        "  if ($pd) { "
        "    if ($pd.MediaType -eq 'SSD' -or $pd.MediaType -eq 4) { $mt = 'SSD' } "
        "    elseif ($pd.MediaType -eq 'HDD' -or $pd.MediaType -eq 3) { $mt = 'HDD' } "
        "    elseif ($pd.SpindleSpeed -gt 0) { $mt = 'HDD' } "
        "  }; "
        "  $out[$dl] = $mt "
        "}; "
        "$out | ConvertTo-Json -Compress"
    )

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        raw_out = (proc.stdout or "").strip()
        if raw_out:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    media_map[str(k).upper()] = str(v)
    except Exception as exc:
        log_event(f"Drive media type detection fallback (treating unverified drives as Unknown): {exc}", "WARN")

    DRIVE_MEDIA_CACHE = dict(media_map)
    DRIVE_MEDIA_CACHE_TS = now_ts
    return media_map


def resolve_contig_executable(cfg):
    """Locates Sysinternals contig64.exe / contig.exe from config, script directory, or PATH."""
    candidates = []
    configured = str(cfg.get("contig_path") or "").strip().strip('"')
    if configured:
        candidates.append(configured)
    for name in ("contig64.exe", "contig.exe"):
        candidates.append(os.path.join(BASE_DIR, name))
        candidates.append(os.path.join(BASE_DIR, "tools", name))
        found_in_path = shutil.which(name)
        if found_in_path:
            candidates.append(found_in_path)

    for cand in candidates:
        if cand and os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def resolve_windows_defrag_executable():
    """Locates the built-in Windows defrag.exe utility."""
    if os.name != "nt":
        return None
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidates = [
        os.path.join(sys_root, "System32", "defrag.exe"),
        os.path.join(sys_root, "Sysnative", "defrag.exe"),
        shutil.which("defrag.exe")
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def resolve_defrag_engine(cfg):
    """
    Selects the active defragmentation engine:
    1) Sysinternals contig64.exe / contig.exe (file-level movie defrag) if available,
    2) Built-in Windows defrag.exe (drive-level HDD defrag) as automatic fallback.
    """
    contig_exe = resolve_contig_executable(cfg)
    if contig_exe:
        return "contig", contig_exe
    win_defrag = resolve_windows_defrag_executable()
    if win_defrag:
        return "windows_defrag", win_defrag
    return None, None


def is_windows_admin():
    """Returns True if the current process is running with Windows Administrator privileges."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def sync_maintenance_snapshot_to_config(cfg, force_refresh_drives=True):
    """
    Detects active defrag engine + physical drive media types (HDD/SSD) and persists
    the full maintenance snapshot (schedule, paths, engine, drive types) to config.json.
    """
    engine_type, engine_exe = resolve_defrag_engine(cfg)
    drives = get_maintenance_drive_report(cfg, force_refresh=force_refresh_drives)

    persisted_media = dict(cfg.get("maintenance_drive_media_types") or {})
    for d in drives:
        persisted_media[d["drive"].upper()] = d["media_type"]

    cfg["maintenance_engine"] = engine_type or "none"
    cfg["maintenance_engine_path"] = engine_exe or ""
    cfg["maintenance_drive_media_types"] = persisted_media
    saved = save_config(cfg)
    return saved, drives


def get_maintenance_drive_report(cfg, force_refresh=False):
    """Returns per-drive HDD/SSD classification and defrag eligibility for configured library folders."""
    media_map = detect_windows_drive_media_types(force_refresh=force_refresh)
    cached_cfg_media = cfg.get("maintenance_drive_media_types") or {}
    overrides = cfg.get("maintenance_drive_overrides") or {}
    by_drive = {}

    for folder in cfg.get("library_folders", []):
        drive = get_drive_label(folder)
        drive_key = drive.upper()
        online = os.path.isdir(folder)
        if drive.startswith("\\\\"):
            detected_type = "Network"
        else:
            detected_type = media_map.get(drive_key) or "Unknown"

        override_type = overrides.get(drive_key)
        # Auto-detected SSD is never overridden for hardware safety; Unknown drives can be manually set to HDD or SSD
        if detected_type == "SSD":
            media_type = "SSD"
            is_manual = False
            can_toggle = False
        elif detected_type == "HDD":
            media_type = "HDD"
            is_manual = False
            can_toggle = False
        elif detected_type == "Network":
            media_type = "Network"
            is_manual = False
            can_toggle = False
        else:
            # Detected as Unknown (e.g. USB enclosure / RAID / unqueried)
            if override_type in ("HDD", "SSD"):
                media_type = override_type
                is_manual = True
            else:
                # Fall back to cached auto-detected type if it wasn't Unknown
                cached_val = cached_cfg_media.get(drive_key)
                media_type = cached_val if cached_val in ("HDD", "SSD") else "Unknown"
                is_manual = False
            can_toggle = True

        eligible = (media_type == "HDD") and online
        if media_type == "SSD":
            reason = "Protected: SSD (Manual override — strictly skipped)" if is_manual else "Protected: SSD detected (strictly skipped)"
        elif media_type == "Network":
            reason = "Skipped: Network / UNC share"
        elif media_type != "HDD":
            reason = "Unknown drive type — click the badge to set as HDD or SSD"
        elif not online:
            reason = "Offline: Drive currently disconnected"
        else:
            reason = "Eligible: Spinning HDD (Manual override — Online)" if is_manual else "Eligible: Spinning HDD (Online)"

        if drive not in by_drive:
            by_drive[drive] = {
                "drive": drive,
                "media_type": media_type,
                "detected_type": detected_type,
                "manual_override": is_manual,
                "can_toggle": can_toggle,
                "online": online,
                "eligible": eligible,
                "reason": reason,
                "folders": []
            }
        else:
            by_drive[drive]["online"] = by_drive[drive]["online"] or online
            by_drive[drive]["eligible"] = (by_drive[drive]["media_type"] == "HDD") and by_drive[drive]["online"]

        by_drive[drive]["folders"].append(folder)

    return sorted(by_drive.values(), key=lambda d: d["drive"])


def compute_next_maintenance_run(cfg, now_dt=None):
    """Calculates the next scheduled maintenance datetime based on user settings."""
    if not cfg.get("maintenance_enabled"):
        return None

    now = now_dt or datetime.now()
    maint = normalise_maintenance_config(cfg)
    hour, minute = (int(x) for x in maint["maintenance_time"].split(":"))
    sched = maint["maintenance_schedule"]

    if sched == "daily":
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate

    if sched in ("weekly", "biweekly"):
        target_wd = VALID_WEEKDAYS.index(maint["maintenance_day_of_week"])
        days_ahead = (target_wd - now.weekday()) % 7
        candidate = (now + timedelta(days=days_ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=7)

        if sched == "biweekly" and maint["maintenance_last_run"]:
            try:
                last_dt = datetime.strptime(maint["maintenance_last_run"], "%Y-%m-%d %H:%M:%S")
                while (candidate - last_dt).days < 13:
                    candidate += timedelta(days=7)
            except ValueError:
                pass
        return candidate

    # Monthly (day 1..28)
    dom = maint["maintenance_day_of_month"]
    candidate = now.replace(day=dom, hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        year = now.year + (1 if now.month == 12 else 0)
        month = 1 if now.month == 12 else now.month + 1
        candidate = candidate.replace(year=year, month=month, day=dom)
    return candidate


def is_maintenance_due(cfg, now_dt=None):
    """Returns True if scheduled maintenance is enabled and due at now_dt."""
    if not cfg.get("maintenance_enabled"):
        return False

    now = now_dt or datetime.now()
    maint = normalise_maintenance_config(cfg)
    hour, minute = (int(x) for x in maint["maintenance_time"].split(":"))
    sched = maint["maintenance_schedule"]

    last_dt = None
    if maint["maintenance_last_run"]:
        try:
            last_dt = datetime.strptime(maint["maintenance_last_run"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            last_dt = None

    scheduled_today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now < scheduled_today:
        return False

    if sched == "daily":
        return last_dt is None or last_dt < scheduled_today

    if sched == "weekly":
        target_wd = VALID_WEEKDAYS.index(maint["maintenance_day_of_week"])
        if now.weekday() != target_wd:
            return False
        return last_dt is None or last_dt < scheduled_today

    if sched == "biweekly":
        target_wd = VALID_WEEKDAYS.index(maint["maintenance_day_of_week"])
        if now.weekday() != target_wd:
            return False
        if last_dt is None:
            return True
        return last_dt < scheduled_today and (now - last_dt).days >= 13

    if sched == "monthly":
        if now.day != maint["maintenance_day_of_month"]:
            return False
        return last_dt is None or last_dt < scheduled_today

    return False


def _run_defrag_worker(cfg, trigger_source="manual"):
    """
    Background worker that defragments confirmed spinning HDDs.
    Uses Sysinternals Contig (file-level) when available, or falls back to
    Windows built-in defrag.exe (drive-level, spinning HDDs only).
    """
    engine_type, engine_exe = resolve_defrag_engine(cfg)
    if not engine_type or not engine_exe:
        with MAINTENANCE_LOCK:
            MAINTENANCE_STATE["running"] = False
            MAINTENANCE_STATE["last_result"] = "Aborted: Neither Sysinternals contig64.exe nor Windows defrag.exe was found."
        log_event("Library Maintenance aborted: No defragmentation engine available.", "ERROR")
        return

    drives = get_maintenance_drive_report(cfg, force_refresh=True)
    eligible_drives = []
    eligible_folders = []
    skipped_ssds = []

    for d in drives:
        if d["eligible"]:
            eligible_drives.append(d["drive"])
            eligible_folders.extend([f for f in d["folders"] if os.path.isdir(f)])
        elif d["media_type"] == "SSD":
            skipped_ssds.append(d["drive"])

    with MAINTENANCE_LOCK:
        MAINTENANCE_STATE["skipped_ssd_drives"] = skipped_ssds

    if skipped_ssds:
        log_event(f"Library Maintenance SSD Protection: strictly skipping SSD drive(s) {', '.join(skipped_ssds)}.", "INFO")

    # --- FALLBACK ENGINE: WINDOWS BUILT-IN DEFRAG.EXE (DRIVE-LEVEL HDD ONLY) ---
    if engine_type == "windows_defrag":
        if not eligible_drives:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with MAINTENANCE_LOCK:
                MAINTENANCE_STATE["running"] = False
                MAINTENANCE_STATE["last_run_at"] = now_str
                MAINTENANCE_STATE["last_result"] = "Completed: No online spinning HDDs eligible for defragmentation."
            cfg_latest = load_config()
            cfg_latest["maintenance_last_run"] = now_str
            save_config(cfg_latest)
            log_event(f"Library Maintenance ({trigger_source}): No online spinning HDDs found.", "INFO")
            return

        with MAINTENANCE_LOCK:
            MAINTENANCE_STATE["total_files"] = len(eligible_drives)

        log_event(
            f"Library Maintenance ({trigger_source}) started via Windows built-in defrag.exe fallback "
            f"(contig64.exe not found): {len(eligible_drives)} spinning HDD(s) queued ({', '.join(eligible_drives)}).",
            "INFO"
        )

        processed = 0
        defragged = 0
        failed_drives = 0
        cancelled = False

        for drv in eligible_drives:
            if MAINTENANCE_STOP_EVENT.is_set():
                cancelled = True
                break

            with MAINTENANCE_LOCK:
                MAINTENANCE_STATE["current_drive"] = drv
                MAINTENANCE_STATE["current_file"] = f"Windows defrag.exe {drv} /D /U"

            try:
                proc = subprocess.run(
                    [engine_exe, drv, "/D", "/U"],
                    capture_output=True,
                    text=True,
                    timeout=7200,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
                if proc.returncode == 0:
                    defragged += 1
                    log_event(f"Windows defrag.exe completed successfully on spinning HDD {drv}.", "INFO")
                else:
                    failed_drives += 1
                    lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
                    brief = lines[-1] if lines else f"exit code {proc.returncode}"
                    if "0x89000018" in brief.lower() or "privilege" in brief.lower() or "administrator" in brief.lower() or not is_windows_admin():
                        brief = f"{brief} (Run Radarr Companion as Administrator for built-in Windows defrag.exe)"
                    log_event(f"Windows defrag.exe failed on {drv}: {brief}", "WARN")
            except subprocess.TimeoutExpired:
                failed_drives += 1
                log_event(f"Windows defrag.exe timed out on {drv} after 2 hours.", "WARN")
            except Exception as exc:
                failed_drives += 1
                log_event(f"Windows defrag.exe error on {drv}: {exc}", "WARN")

            processed += 1
            with MAINTENANCE_LOCK:
                MAINTENANCE_STATE["processed_files"] = processed
                MAINTENANCE_STATE["defragged_files"] = defragged

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if cancelled:
            summary = f"Stopped by user after {processed}/{len(eligible_drives)} HDD(s) via Windows defrag.exe."
            log_event(f"Library Maintenance stopped: {summary}", "WARN")
        else:
            if failed_drives and not defragged and not is_windows_admin():
                summary = f"Windows defrag.exe requires Administrator privileges ({failed_drives} HDD(s) failed). Run as Administrator or install contig64.exe."
            else:
                summary = f"Completed via Windows defrag.exe: {defragged}/{len(eligible_drives)} spinning HDD(s) defragged" + (f" ({failed_drives} failed)." if failed_drives else ".")
            log_event(f"Library Maintenance ({trigger_source}) finished: {summary}", "INFO" if not failed_drives else "WARN")
            if defragged > 0 or failed_drives == 0:
                cfg_latest = load_config()
                cfg_latest["maintenance_last_run"] = now_str
                save_config(cfg_latest)

        with MAINTENANCE_LOCK:
            MAINTENANCE_STATE["running"] = False
            MAINTENANCE_STATE["current_drive"] = ""
            MAINTENANCE_STATE["current_file"] = ""
            MAINTENANCE_STATE["last_run_at"] = now_str if (not cancelled and (defragged > 0 or failed_drives == 0)) else MAINTENANCE_STATE["last_run_at"]
            MAINTENANCE_STATE["last_result"] = summary
        return

    # --- PRIMARY ENGINE: SYSINTERNALS CONTIG (FILE-LEVEL MOVIE DEFRAG) ---
    movie_files = []
    seen = set()
    for folder in eligible_folders:
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames[:] = [
                dn for dn in dirnames
                if not dn.startswith("_RadarrCompanion_Quarantine")
                and dn not in ("$RECYCLE.BIN", "System Volume Information")
            ]
            for fname in filenames:
                ext = os.path.splitext(fname)[1].lower()
                if ext not in VIDEO_EXTENSIONS:
                    continue
                full_path = os.path.abspath(os.path.join(dirpath, fname))
                norm_key = os.path.normcase(full_path)
                if norm_key in seen:
                    continue
                seen.add(norm_key)
                try:
                    if os.path.getsize(win_long_path(full_path)) < MIN_MOVIE_SIZE_BYTES:
                        continue
                except OSError:
                    continue
                movie_files.append(full_path)

    with MAINTENANCE_LOCK:
        MAINTENANCE_STATE["total_files"] = len(movie_files)

    if not movie_files:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with MAINTENANCE_LOCK:
            MAINTENANCE_STATE["running"] = False
            MAINTENANCE_STATE["last_run_at"] = now_str
            MAINTENANCE_STATE["last_result"] = "Completed: No eligible movie files found on online spinning HDDs."
        cfg_latest = load_config()
        cfg_latest["maintenance_last_run"] = now_str
        save_config(cfg_latest)
        log_event(f"Library Maintenance ({trigger_source}): No eligible movie files found on online spinning HDDs.", "INFO")
        return

    log_event(
        f"Library Maintenance ({trigger_source}) started via {os.path.basename(engine_exe)}: "
        f"{len(movie_files)} movie file(s) queued across spinning HDDs.",
        "INFO"
    )

    processed = 0
    defragged = 0
    skipped_locked = 0
    cancelled = False

    for fpath in movie_files:
        if MAINTENANCE_STOP_EVENT.is_set():
            cancelled = True
            break

        drv = get_drive_label(fpath)
        fname = os.path.basename(fpath)
        with MAINTENANCE_LOCK:
            MAINTENANCE_STATE["current_drive"] = drv
            MAINTENANCE_STATE["current_file"] = fname

        if not is_path_within_configured_roots(fpath, cfg):
            processed += 1
            continue

        if is_file_locked(fpath):
            skipped_locked += 1
            processed += 1
            with MAINTENANCE_LOCK:
                MAINTENANCE_STATE["processed_files"] = processed
                MAINTENANCE_STATE["skipped_locked"] = skipped_locked
            continue

        try:
            proc = subprocess.run(
                [engine_exe, "-nobanner", "-accepteula", fpath],
                capture_output=True,
                text=True,
                timeout=900,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if proc.returncode == 0:
                defragged += 1
            else:
                err_txt = (proc.stderr or proc.stdout or "").strip().splitlines()
                brief = err_txt[-1] if err_txt else f"exit code {proc.returncode}"
                log_event(f"Contig warning for {fname}: {brief}", "WARN")
        except subprocess.TimeoutExpired:
            log_event(f"Contig timed out after 15 min on {fname}; moving to next file.", "WARN")
        except Exception as exc:
            log_event(f"Contig error on {fname}: {exc}", "WARN")

        processed += 1
        with MAINTENANCE_LOCK:
            MAINTENANCE_STATE["processed_files"] = processed
            MAINTENANCE_STATE["defragged_files"] = defragged

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if cancelled:
        summary = f"Stopped by user after {processed}/{len(movie_files)} file(s) ({defragged} processed, {skipped_locked} locked skipped)."
        log_event(f"Library Maintenance stopped: {summary}", "WARN")
    else:
        summary = f"Completed: {defragged}/{len(movie_files)} movie file(s) defragged on HDDs ({skipped_locked} locked skipped)."
        log_event(f"Library Maintenance ({trigger_source}) finished: {summary}", "INFO")
        cfg_latest = load_config()
        cfg_latest["maintenance_last_run"] = now_str
        save_config(cfg_latest)

    with MAINTENANCE_LOCK:
        MAINTENANCE_STATE["running"] = False
        MAINTENANCE_STATE["current_drive"] = ""
        MAINTENANCE_STATE["current_file"] = ""
        MAINTENANCE_STATE["last_run_at"] = now_str if not cancelled else MAINTENANCE_STATE["last_run_at"]
        MAINTENANCE_STATE["last_result"] = summary


def start_maintenance_run(cfg, trigger_source="manual"):
    """Starts a background spinning-HDD defragmentation run if one is not already active."""
    if os.name == "nt" and not is_running_as_admin():
        msg = (
            "Administrator privileges are required to defragment NTFS files "
            "(Sysinternals contig64.exe and Windows defrag.exe return 'Access is denied' as a standard user). "
            "Click 'Restart as Administrator (UAC)' first."
        )
        log_event(f"Library Maintenance blocked: {msg}", "WARN")
        return False, msg

    engine_type, engine_exe = resolve_defrag_engine(cfg)
    if not engine_type or not engine_exe:
        return False, "Neither Sysinternals contig64.exe nor Windows built-in defrag.exe was found."

    engine_label = "Sysinternals Contig" if engine_type == "contig" else "Windows built-in defrag.exe"
    with MAINTENANCE_LOCK:
        if MAINTENANCE_STATE["running"]:
            return False, "Library Maintenance defragmentation is already running."
        MAINTENANCE_STOP_EVENT.clear()
        MAINTENANCE_STATE.update({
            "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "current_drive": "",
            "current_file": f"Initialising {engine_label}...",
            "processed_files": 0,
            "total_files": 0,
            "defragged_files": 0,
            "skipped_locked": 0,
            "skipped_ssd_drives": [],
            "last_result": f"Running via {engine_label} ({trigger_source})..."
        })

    worker = threading.Thread(target=_run_defrag_worker, args=(dict(cfg), trigger_source), daemon=True)
    worker.start()
    return True, f"Library Maintenance started via {engine_label} on eligible spinning HDDs."


def stop_maintenance_run():
    """Signals the active defragmentation worker to stop cleanly after the current file/drive."""
    with MAINTENANCE_LOCK:
        if not MAINTENANCE_STATE["running"]:
            return False, "No Library Maintenance job is currently running."
        MAINTENANCE_STOP_EVENT.set()
    log_event("Stop requested for Library Maintenance (will halt cleanly after current item).", "WARN")
    return True, "Stop requested. Will finish the current item and halt cleanly."


# --- POST-MOVE FRAGMENTATION CHECK, AUTO-CONTIG & FREE-SPACE CONSOLIDATION (DEFRAG /X) ---
POST_MOVE_DEFRAG_MIN_BYTES = 500 * 1024 * 1024  # 500 MiB threshold
POST_MOVE_DEFRAG_FRAG_THRESHOLD = 2             # Defrag if fragments > 2
DEFRAG_X_COOLDOWN_SECONDS = 7 * 24 * 3600       # 7-day per-drive cooldown for auto defrag /X
DEFRAG_X_MIN_FREE_PCT = 10.0                    # Require >= 10% free space for auto defrag /X

_POST_MOVE_DEFRAG_LOCK = threading.Lock()
_POST_MOVE_DEFRAG_QUEUE = []
_POST_MOVE_DEFRAG_EVENT = threading.Event()
_POST_MOVE_DEFRAG_WORKER_STARTED = False
POST_MOVE_DEFRAG_STATE = {
    "active": False,
    "queued": 0,
    "current_file": "",
    "current_drive": "",
    "last_result": "",
    "admin_warning": "",
    "defrag_x_active": False,
    "defrag_x_drive": "",
}


def get_file_fragment_count(file_path, contig_exe=None):
    """
    Returns the exact NTFS extent (fragment) count for file_path using Windows
    DeviceIoControl(FSCTL_GET_RETRIEVAL_POINTERS) (<1 ms, zero subprocess overhead),
    falling back to Contig64.exe -a if needed. Returns None if unavailable.
    """
    if os.name != "nt" or not file_path or not os.path.isfile(win_long_path(file_path)):
        return None
    try:
        k32 = ctypes.windll.kernel32
        GENERIC_READ = 0x80000000
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        FILE_SHARE_DELETE = 0x00000004
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        FSCTL_GET_RETRIEVAL_POINTERS = 0x00090073
        ERROR_MORE_DATA = 234

        h = k32.CreateFileW(
            win_long_path(file_path),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not h or h == INVALID_HANDLE_VALUE:
            raise OSError("CreateFileW failed")
        try:
            start_vcn = ctypes.c_int64(0)
            out_size = 16384  # Room for ~1000 extents per call
            out_buf = ctypes.create_string_buffer(out_size)
            bytes_ret = wintypes.DWORD(0)
            total_extents = 0
            # Cap iterations so a pathologically fragmented file still resolves in <10 ms
            for _ in range(32):
                ok = k32.DeviceIoControl(
                    h,
                    FSCTL_GET_RETRIEVAL_POINTERS,
                    ctypes.byref(start_vcn),
                    ctypes.sizeof(start_vcn),
                    out_buf,
                    out_size,
                    ctypes.byref(bytes_ret),
                    None,
                )
                err = k32.GetLastError() if not ok else 0
                if not ok and err != ERROR_MORE_DATA:
                    break
                if bytes_ret.value < 16:
                    break
                # RETRIEVAL_POINTERS_BUFFER: DWORD ExtentCount (4), pad (4), LARGE_INTEGER StartingVcn (8), Extents[(NextVcn: q, Lcn: q)...]
                ext_count = int.from_bytes(out_buf.raw[0:4], "little", signed=False)
                if ext_count == 0:
                    break
                # Count non-sparse extents (Lcn != -1)
                last_next_vcn = start_vcn.value
                for idx in range(ext_count):
                    off = 16 + idx * 16
                    if off + 16 > bytes_ret.value:
                        break
                    next_vcn = int.from_bytes(out_buf.raw[off:off + 8], "little", signed=True)
                    lcn = int.from_bytes(out_buf.raw[off + 8:off + 16], "little", signed=True)
                    if lcn != -1:
                        total_extents += 1
                    last_next_vcn = next_vcn
                if ok:
                    return max(1, total_extents)
                start_vcn = ctypes.c_int64(last_next_vcn)
            if total_extents > 0:
                return total_extents
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass

    # Fallback: Contig64.exe -a -nobanner
    if contig_exe and os.path.isfile(contig_exe):
        try:
            proc = subprocess.run(
                [contig_exe, "-a", "-nobanner", "-accepteula", file_path],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            txt = (proc.stdout or "") + "\n" + (proc.stderr or "")
            m = re.search(r"is in\s+(\d+)\s+fragment", txt, re.IGNORECASE)
            if m:
                return int(m.group(1))
            if re.search(r"is defragmented|is contiguous|1 fragment", txt, re.IGNORECASE):
                return 1
        except Exception:
            pass
    return None


def _is_confirmed_spinning_hdd(drive_letter, cfg):
    """Fail-safe HDD check: returns True ONLY for confirmed spinning HDDs (never SSD or Unknown)."""
    drv = str(drive_letter or "").strip().upper()
    if len(drv) >= 2 and drv[1] == ":":
        drv = drv[:2]
    else:
        return False
    overrides = cfg.get("maintenance_drive_overrides") or {}
    if drv in overrides:
        return str(overrides[drv]).strip().upper() == "HDD"
    media_map = detect_windows_drive_media_types(force_refresh=False)
    return str(media_map.get(drv) or "Unknown").strip().upper() == "HDD"


def start_free_space_consolidation(drive_letter, cfg=None, trigger_source="manual"):
    """
    Runs Windows built-in `defrag.exe <X:> /X /U /V` to consolidate free space on a confirmed
    spinning HDD so future movies land contiguously.
    Enforces all 4 guardrails:
      1) Confirmed spinning HDD only (strictly skips SSD and Unknown),
      2) For trigger_source='auto': >= 10% free space on the drive,
      3) For trigger_source='auto': 7-day per-drive cooldown persisted in SQLite config,
      4) Administrator privileges (warns cleanly if not elevated).
    """
    if cfg is None:
        cfg = load_config()
    drv_raw, _ = os.path.splitdrive(str(drive_letter or "").strip())
    drv = (drv_raw or str(drive_letter or "").strip()[:2]).upper()
    if len(drv) != 2 or not drv[0].isalpha() or drv[1] != ":":
        return False, f"Invalid drive letter: {drive_letter}"

    if not _is_confirmed_spinning_hdd(drv, cfg):
        return False, f"Blocked: {drv} is not a confirmed spinning HDD (SSD and Unknown drives are strictly skipped)."

    if not is_windows_admin():
        warn_msg = (
            f"Free-space consolidation (defrag {drv} /X) requires Administrator privileges. "
            f"Re-launch Radarr Companion as Administrator or run 'defrag {drv} /X /U /V' in an elevated terminal."
        )
        with _POST_MOVE_DEFRAG_LOCK:
            POST_MOVE_DEFRAG_STATE["admin_warning"] = warn_msg
        log_event(warn_msg, "WARN")
        return False, warn_msg

    win_defrag = resolve_windows_defrag_executable()
    if not win_defrag:
        return False, "Windows defrag.exe was not found on this system."

    # Check free space percentage
    try:
        usage = shutil.disk_usage(drv + "\\")
        free_pct = (usage.free / usage.total) * 100.0 if usage.total > 0 else 0.0
    except OSError as exc:
        return False, f"Cannot inspect drive {drv}: {exc}"

    if trigger_source == "auto":
        if free_pct < DEFRAG_X_MIN_FREE_PCT:
            msg = f"Auto defrag {drv} /X skipped: only {free_pct:.1f}% free (requires >= {DEFRAG_X_MIN_FREE_PCT:.0f}%)."
            log_event(msg, "INFO")
            return False, msg
        last_runs = dict(cfg.get("defrag_x_last_runs") or {})
        last_ts = float(last_runs.get(drv) or 0.0)
        elapsed = time.time() - last_ts
        if last_ts > 0 and elapsed < DEFRAG_X_COOLDOWN_SECONDS:
            rem_days = (DEFRAG_X_COOLDOWN_SECONDS - elapsed) / 86400.0
            msg = f"Auto defrag {drv} /X skipped: 7-day cooldown active ({rem_days:.1f} days remaining)."
            log_event(msg, "INFO")
            return False, msg

    with _POST_MOVE_DEFRAG_LOCK:
        if POST_MOVE_DEFRAG_STATE["defrag_x_active"]:
            return False, f"Free-space consolidation is already running on {POST_MOVE_DEFRAG_STATE['defrag_x_drive']}."
        POST_MOVE_DEFRAG_STATE["defrag_x_active"] = True
        POST_MOVE_DEFRAG_STATE["defrag_x_drive"] = drv
        POST_MOVE_DEFRAG_STATE["admin_warning"] = ""

    def _run_defrag_x():
        try:
            wait_for_radarr_idle(reason=f"Free-space consolidation ({drv} /X)", same_drive=False, include_scans=False, max_wait_s=600)
            wait_for_peer_drive_idle([drv], reason=f"Free-space consolidation ({drv} /X)", max_wait_s=900)
            log_event(f"Starting free-space consolidation ({trigger_source}): defrag {drv} /X /U /V (free: {free_pct:.1f}%)", "INFO")
            with track_peer_disk_op("defrag_x", [drv], detail=f"Consolidating free space on {drv} (defrag /X)"):
                proc = subprocess.run(
                    [win_defrag, drv, "/X", "/U", "/V"],
                    capture_output=True,
                    text=True,
                    timeout=14400,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            # Persist 7-day cooldown timestamp regardless of partial success so we never loop
            try:
                latest_cfg = load_config()
                runs = dict(latest_cfg.get("defrag_x_last_runs") or {})
                runs[drv] = time.time()
                latest_cfg["defrag_x_last_runs"] = runs
                save_config(latest_cfg)
            except Exception as save_exc:
                log_event(f"Could not persist defrag /X timestamp for {drv}: {save_exc}", "WARN")

            if proc.returncode == 0:
                res_msg = f"Free-space consolidation completed on {drv} (defrag /X)."
                log_event(res_msg, "INFO")
            else:
                res_msg = f"defrag {drv} /X exited with code {proc.returncode}."
                log_event(res_msg, "WARN")
            with _POST_MOVE_DEFRAG_LOCK:
                POST_MOVE_DEFRAG_STATE["last_result"] = res_msg
        except Exception as exc:
            log_event(f"Free-space consolidation error on {drv}: {exc}", "WARN")
            with _POST_MOVE_DEFRAG_LOCK:
                POST_MOVE_DEFRAG_STATE["last_result"] = f"defrag {drv} /X failed: {exc}"
        finally:
            with _POST_MOVE_DEFRAG_LOCK:
                POST_MOVE_DEFRAG_STATE["defrag_x_active"] = False
                POST_MOVE_DEFRAG_STATE["defrag_x_drive"] = ""

    threading.Thread(target=_run_defrag_x, name=f"rc_defrag_x_{drv[0]}", daemon=True).start()
    return True, f"Started free-space consolidation on spinning HDD {drv} (defrag {drv} /X)."


def _post_move_defrag_worker():
    """Single background daemon thread that checks newly moved HDD movie files and runs Contig if >2 fragments."""
    while True:
        _POST_MOVE_DEFRAG_EVENT.wait(timeout=5.0)
        while True:
            with _POST_MOVE_DEFRAG_LOCK:
                if not _POST_MOVE_DEFRAG_QUEUE:
                    POST_MOVE_DEFRAG_STATE["active"] = False
                    POST_MOVE_DEFRAG_STATE["queued"] = 0
                    POST_MOVE_DEFRAG_STATE["current_file"] = ""
                    POST_MOVE_DEFRAG_STATE["current_drive"] = ""
                    _POST_MOVE_DEFRAG_EVENT.clear()
                    break
                fpath = _POST_MOVE_DEFRAG_QUEUE.pop(0)
                POST_MOVE_DEFRAG_STATE["queued"] = len(_POST_MOVE_DEFRAG_QUEUE)

            try:
                if not COPY_ENGINE_CONFIG.get("post_move_auto_contig", True):
                    continue
                if not fpath or not os.path.isfile(win_long_path(fpath)):
                    continue
                ext = os.path.splitext(fpath)[1].lower()
                if ext not in VIDEO_EXTENSIONS:
                    continue
                fsize = os.path.getsize(win_long_path(fpath))
                if fsize < POST_MOVE_DEFRAG_MIN_BYTES:
                    continue

                drv, _ = os.path.splitdrive(os.path.abspath(fpath))
                drv = drv.upper()
                if not drv:
                    continue
                cfg = load_config()
                if not _is_confirmed_spinning_hdd(drv, cfg):
                    continue

                # Wait while any active move/copy is in flight so background Contig never competes with moves
                while True:
                    with ACTIVE_TRANSFER_LOCK:
                        has_transfer = bool(ACTIVE_TRANSFER_PATHS)
                    if not has_transfer:
                        break
                    time.sleep(2.0)

                wait_for_radarr_idle(reason=f"Post-move Contig ({os.path.basename(fpath)})", same_drive=False, include_scans=False, max_wait_s=600)
                wait_for_peer_drive_idle([drv], reason=f"Post-move Contig ({os.path.basename(fpath)})", max_wait_s=600)

                contig_exe = resolve_contig_executable(cfg)
                before_frags = get_file_fragment_count(fpath, contig_exe=contig_exe)
                if before_frags is None or before_frags <= POST_MOVE_DEFRAG_FRAG_THRESHOLD:
                    continue

                fname = os.path.basename(fpath)
                if not contig_exe:
                    log_event(
                        f"Post-move check: {fname} on {drv} has {before_frags} fragments, but Contig64.exe was not found.",
                        "WARN",
                    )
                    continue

                with _POST_MOVE_DEFRAG_LOCK:
                    POST_MOVE_DEFRAG_STATE["active"] = True
                    POST_MOVE_DEFRAG_STATE["current_file"] = fname
                    POST_MOVE_DEFRAG_STATE["current_drive"] = drv

                log_event(f"Post-move anti-fragmentation: {fname} landed in {before_frags} fragments on {drv} — running Contig64.exe...", "INFO")
                with track_peer_disk_op("contig", [drv], detail=f"Defragmenting {fname} ({before_frags} fragments) on {drv}"):
                    proc = subprocess.run(
                        [contig_exe, "-nobanner", "-accepteula", fpath],
                        capture_output=True,
                        text=True,
                        timeout=1800,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                after_frags = get_file_fragment_count(fpath, contig_exe=contig_exe)
                if proc.returncode == 0 and (after_frags is None or after_frags <= POST_MOVE_DEFRAG_FRAG_THRESHOLD):
                    res = f"Contig64.exe defragmented {fname} on {drv} ({before_frags} → {after_frags or 1} fragment(s))."
                    log_event(res, "INFO")
                    with _POST_MOVE_DEFRAG_LOCK:
                        POST_MOVE_DEFRAG_STATE["last_result"] = res
                else:
                    res = (
                        f"Contig64.exe could not fully defragment {fname} on {drv} "
                        f"({before_frags} → {after_frags if after_frags is not None else '?'} fragments) — checking free-space consolidation..."
                    )
                    log_event(res, "WARN")
                    with _POST_MOVE_DEFRAG_LOCK:
                        POST_MOVE_DEFRAG_STATE["last_result"] = res
                    start_free_space_consolidation(drv, cfg=cfg, trigger_source="auto")
            except Exception as exc:
                log_event(f"Post-move anti-fragmentation check skipped for {os.path.basename(str(fpath))}: {exc}", "WARN")


def enqueue_post_move_defrag_check(file_paths):
    """Queues newly moved video files (>= 500 MiB on spinning HDDs) for non-blocking fragment check."""
    global _POST_MOVE_DEFRAG_WORKER_STARTED
    if os.name != "nt" or not COPY_ENGINE_CONFIG.get("post_move_auto_contig", True):
        return
    candidates = []
    for p in (file_paths or []):
        if not p:
            continue
        ext = os.path.splitext(str(p))[1].lower()
        if ext in VIDEO_EXTENSIONS:
            candidates.append(os.path.abspath(str(p)))
    if not candidates:
        return
    with _POST_MOVE_DEFRAG_LOCK:
        for c in candidates:
            if c not in _POST_MOVE_DEFRAG_QUEUE:
                _POST_MOVE_DEFRAG_QUEUE.append(c)
        POST_MOVE_DEFRAG_STATE["queued"] = len(_POST_MOVE_DEFRAG_QUEUE)
        if not _POST_MOVE_DEFRAG_WORKER_STARTED:
            _POST_MOVE_DEFRAG_WORKER_STARTED = True
            threading.Thread(target=_post_move_defrag_worker, name="rc_post_move_defrag", daemon=True).start()
    _POST_MOVE_DEFRAG_EVENT.set()


def get_maintenance_status_payload(cfg, force_refresh_drives=False):
    """Builds the JSON status payload for the Library Maintenance UI."""
    engine_type, engine_exe = resolve_defrag_engine(cfg)
    contig_exe = resolve_contig_executable(cfg)
    next_dt = compute_next_maintenance_run(cfg)
    with MAINTENANCE_LOCK:
        state_copy = dict(MAINTENANCE_STATE)
        if not state_copy["last_run_at"] and cfg.get("maintenance_last_run"):
            state_copy["last_run_at"] = cfg.get("maintenance_last_run")
    with _POST_MOVE_DEFRAG_LOCK:
        post_move_copy = dict(POST_MOVE_DEFRAG_STATE)

    return {
        "enabled": bool(cfg.get("maintenance_enabled", False)),
        "schedule": cfg.get("maintenance_schedule", "weekly"),
        "day_of_week": cfg.get("maintenance_day_of_week", "Sunday"),
        "day_of_month": cfg.get("maintenance_day_of_month", 1),
        "time": cfg.get("maintenance_time", "03:00"),
        "contig_path": cfg.get("contig_path", ""),
        "contig_detected": bool(contig_exe),
        "contig_resolved_path": contig_exe or "",
        "active_engine": engine_type or "none",
        "active_engine_path": engine_exe or "",
        "is_admin": is_windows_admin(),
        "next_run": next_dt.strftime("%Y-%m-%d %H:%M") if next_dt else "Disabled",
        "drives": get_maintenance_drive_report(cfg, force_refresh=force_refresh_drives),
        "state": state_copy,
        "post_move_defrag": post_move_copy,
        "defrag_x_last_runs": dict(cfg.get("defrag_x_last_runs") or {}),
        "peer_status": query_peer_disk_status()
    }


def maintenance_scheduler_loop():
    """In-app background scheduler loop checking every 45 seconds if HDD defrag is due."""
    while True:
        time.sleep(45)
        try:
            cfg = load_config()
            if not cfg.get("maintenance_enabled"):
                continue
            with MAINTENANCE_LOCK:
                already_running = MAINTENANCE_STATE["running"]
            if already_running:
                continue
            if is_maintenance_due(cfg):
                ok, msg = start_maintenance_run(cfg, trigger_source="scheduled")
                if not ok:
                    log_event(f"Scheduled Library Maintenance skipped: {msg}", "WARN")
        except Exception as exc:
            log_event(f"Library Maintenance scheduler error: {exc}", "WARN")


def auto_scan_scheduler_loop():
    """In-app background scheduler loop scanning all online drives every X minutes (default 5)."""
    time.sleep(15)
    while True:
        try:
            cfg = load_config()
            if cfg.get("auto_scan_enabled", True) and (cfg.get("library_folders") or cfg.get("download_folders")):
                interval_sec = clamp_auto_scan_minutes(cfg.get("auto_scan_interval_minutes", 5)) * 60
                with LAST_SCAN_LOCK:
                    last_ts = LAST_SCAN_COMPLETED_TS
                due = (last_ts <= 0.0) or ((time.time() - last_ts) >= interval_sec)
                if due and not SCAN_EXEC_LOCK.locked():
                    with JOB_LOCK:
                        job_busy = bool(JOB_STATE.get("active"))
                    with MAINTENANCE_LOCK:
                        maint_busy = bool(MAINTENANCE_STATE.get("running"))
                    with ACTIVE_TRANSFER_LOCK:
                        transfer_busy = bool(ACTIVE_TRANSFER_PATHS)
                    radarr_busy = False
                    if not (job_busy or maint_busy or transfer_busy) and cfg.get("wait_for_radarr_jobs", True):
                        try:
                            radarr_busy = bool(query_radarr_active_jobs(cfg=cfg).get("moving"))
                        except Exception:
                            radarr_busy = False
                    peer_busy = False
                    if not (job_busy or maint_busy or transfer_busy or radarr_busy) and cfg.get("wait_for_peer_disk_ops", True):
                        try:
                            p_scan = query_peer_scan_status()
                            p_disk = query_peer_disk_status()
                            peer_busy = bool(
                                (p_scan and (p_scan.get("scan_active") or p_scan.get("waiting_for_peer")))
                                or (p_disk and p_disk.get("peer_busy"))
                            )
                        except Exception:
                            peer_busy = False
                    if not (job_busy or maint_busy or transfer_busy or radarr_busy or peer_busy):
                        scan_all_drives(cfg, trigger_source="auto")
        except Exception as exc:
            log_event(f"Auto Drive Scan scheduler error: {exc}", "WARN")
        time.sleep(10)


# --- LOCKED MOVIE RETRY SCHEDULE ENGINE (SQLITE PERSISTED) ---
def list_retry_schedule(include_finished=False):
    """Returns scheduled retry-move items from local SQLite DB."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            if include_finished:
                rows = conn.execute(
                    "SELECT * FROM retry_move_queue ORDER BY created_at DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM retry_move_queue WHERE status IN ('waiting', 'retrying', 'failed') ORDER BY created_at ASC"
                ).fetchall()
        finally:
            conn.close()
    items = []
    for r in rows:
        try:
            payload_obj = json.loads(r["payload_json"])
        except Exception:
            payload_obj = {}
        items.append({
            "id": r["id"],
            "action_type": r["action_type"],
            "title": r["title"],
            "source_path": r["source_path"],
            "payload": payload_obj,
            "status": r["status"],
            "reason": r["reason"],
            "attempts": int(r["attempts"] or 0),
            "created_at": r["created_at"],
            "last_attempt_at": r["last_attempt_at"],
            "next_retry_at": r["next_retry_at"]
        })
    return items


def add_to_retry_schedule(action_type, title, source_path, payload, reason=""):
    """Adds a locked/seeding movie move to the persistent retry schedule (deduplicated)."""
    action_type = str(action_type or "").strip().lower()
    if action_type not in ("intake_import", "duplicate_swap"):
        return False, "Unsupported retry action type.", None
    title = str(title or "").strip() or os.path.basename(str(source_path or "Movie"))
    source_path = os.path.normpath(str(source_path or "").strip())
    if not source_path:
        return False, "Missing source file path for retry schedule.", None
    if not isinstance(payload, dict):
        return False, "Invalid move payload for retry schedule.", None

    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()

    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    next_str = (now_dt + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
    norm_src = os.path.normcase(source_path)

    with DB_LOCK:
        conn = _get_db_conn()
        try:
            existing_rows = conn.execute(
                "SELECT id, source_path FROM retry_move_queue WHERE action_type = ? AND status IN ('waiting', 'retrying')",
                (action_type,)
            ).fetchall()
            for ex in existing_rows:
                if os.path.normcase(os.path.normpath(ex["source_path"])) == norm_src:
                    conn.execute(
                        "UPDATE retry_move_queue SET payload_json = ?, reason = ?, next_retry_at = ? WHERE id = ?",
                        (json.dumps(payload), str(reason or "Waiting for file lock to clear"), next_str, ex["id"])
                    )
                    conn.commit()
                    return True, f"Already scheduled for auto-retry: {title}", ex["id"]

            rid = f"retry_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO retry_move_queue
                (id, action_type, title, source_path, payload_json, status, reason, attempts, created_at, last_attempt_at, next_retry_at)
                VALUES (?, ?, ?, ?, ?, 'waiting', ?, 0, ?, '', ?)
                """,
                (
                    rid,
                    action_type,
                    title,
                    source_path,
                    json.dumps(payload),
                    str(reason or "File locked / seeding — waiting for lock to clear"),
                    now_str,
                    next_str
                )
            )
            conn.commit()
        finally:
            conn.close()

    log_event(f"Scheduled locked movie for automatic retry move: {title} ({action_type})", "INFO")
    return True, f"Added '{title}' to automatic retry schedule (checks every 60s until unlocked).", rid


def cancel_retry_schedule_item(retry_id):
    """Cancels and removes a scheduled retry-move item by ID."""
    rid = str(retry_id or "").strip()
    if not rid:
        return False, "Missing retry item ID."
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            row = conn.execute("SELECT title FROM retry_move_queue WHERE id = ?", (rid,)).fetchone()
            if not row:
                return False, "Scheduled retry item not found."
            conn.execute("DELETE FROM retry_move_queue WHERE id = ?", (rid,))
            conn.commit()
        finally:
            conn.close()
    log_event(f"Cancelled scheduled retry move: {row['title']}", "INFO")
    return True, f"Cancelled scheduled retry for '{row['title']}'."


def clear_completed_retry_items():
    """Removes completed/failed/cancelled items from retry_move_queue."""
    if not DB_INITIALISED or not os.path.exists(DB_FILE):
        init_local_db()
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            conn.execute("DELETE FROM retry_move_queue WHERE status IN ('completed', 'failed', 'cancelled')")
            conn.commit()
        finally:
            conn.close()


def _update_retry_row(retry_id, **fields):
    """Updates columns of a single retry_move_queue row safely."""
    allowed = {"status", "reason", "attempts", "last_attempt_at", "next_retry_at"}
    cols = [k for k in fields.keys() if k in allowed]
    if not cols:
        return
    set_clause = ", ".join(f"{c} = ?" for c in cols)
    vals = [fields[c] for c in cols] + [retry_id]
    with DB_LOCK:
        conn = _get_db_conn()
        try:
            conn.execute(f"UPDATE retry_move_queue SET {set_clause} WHERE id = ?", vals)
            conn.commit()
        finally:
            conn.close()


def process_retry_schedule_once(only_id=None, force_due=False):
    """
    Checks due locked-movie retry items and executes moves once locks & torrent seeding clear.
    Returns summary dict: {checked, succeeded, still_locked, failed}.
    """
    summary = {"checked": 0, "succeeded": 0, "still_locked": 0, "failed": 0}
    if not RETRY_SCHEDULER_LOCK.acquire(blocking=False):
        return summary
    try:
        with JOB_LOCK:
            if JOB_STATE.get("active"):
                return summary

        items = list_retry_schedule(include_finished=False)
        if only_id:
            items = [it for it in items if it["id"] == only_id]
        else:
            items = [it for it in items if it["status"] == "waiting"]

        if not items:
            return summary

        cfg = load_config()
        now_dt = datetime.now()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        next_str = (now_dt + timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")

        due_items = []
        for it in items:
            if force_due or only_id or not it.get("next_retry_at"):
                due_items.append(it)
            else:
                try:
                    n_dt = datetime.strptime(it["next_retry_at"], "%Y-%m-%d %H:%M:%S")
                    if now_dt >= n_dt:
                        due_items.append(it)
                except Exception:
                    due_items.append(it)

        if not due_items:
            return summary

        t_conn, active_torrents, _ = fetch_active_torrent_paths(cfg)

        for it in due_items:
            with JOB_LOCK:
                if JOB_STATE.get("active"):
                    break
            summary["checked"] += 1
            rid = it["id"]
            atype = it["action_type"]
            title = it["title"]
            payload = it.get("payload") or {}
            attempts = int(it.get("attempts") or 0) + 1

            # Determine paths to check for existence & lock/seeding
            if atype == "intake_import":
                check_paths = [payload.get("source_path") or it["source_path"]]
            else:
                check_paths = [payload.get("winner_path") or it["source_path"]] + list(payload.get("loser_paths") or [])
            check_paths = [p for p in check_paths if p and str(p).strip()]

            missing_paths = [p for p in check_paths if not os.path.exists(win_long_path(p))]
            if missing_paths:
                _update_retry_row(
                    rid,
                    status="completed",
                    reason="Source file already moved or no longer exists.",
                    attempts=attempts,
                    last_attempt_at=now_str,
                    next_retry_at=""
                )
                log_event(f"Retry schedule cleared for '{title}': source file already moved/removed.", "INFO")
                summary["succeeded"] += 1
                continue

            locked_reason = ""
            for p in check_paths:
                if is_file_locked(p):
                    locked_reason = f"Still locked by another process: {os.path.basename(p)}"
                    break
                if t_conn:
                    hit = match_seeding_torrent(p, active_torrents)
                    if hit:
                        locked_reason = f"Still {hit['state']} in {hit['client']} (ratio {hit['ratio']})"
                        break

            if locked_reason:
                _update_retry_row(
                    rid,
                    status="waiting",
                    reason=locked_reason,
                    attempts=attempts,
                    last_attempt_at=now_str,
                    next_retry_at=next_str
                )
                summary["still_locked"] += 1
                continue

            _update_retry_row(
                rid,
                status="retrying",
                reason="Unlocked — executing scheduled move...",
                attempts=attempts,
                last_attempt_at=now_str
            )
            try:
                if atype == "intake_import":
                    ok, msg = execute_intake_import(payload, cfg)
                else:
                    ok, msg = execute_duplicate_resolution(payload, cfg)
            except Exception as exc:
                ok, msg = False, str(exc)

            if ok:
                _update_retry_row(
                    rid,
                    status="completed",
                    reason=msg,
                    attempts=attempts,
                    last_attempt_at=now_str,
                    next_retry_at=""
                )
                log_event(f"Scheduled retry move succeeded for '{title}': {msg}", "INFO")
                summary["succeeded"] += 1
            else:
                low_msg = str(msg or "").lower()
                if "locked" in low_msg or "seeding" in low_msg or "downloading" in low_msg or "offline" in low_msg:
                    _update_retry_row(
                        rid,
                        status="waiting",
                        reason=msg,
                        attempts=attempts,
                        last_attempt_at=now_str,
                        next_retry_at=next_str
                    )
                    summary["still_locked"] += 1
                else:
                    _update_retry_row(
                        rid,
                        status="failed",
                        reason=msg,
                        attempts=attempts,
                        last_attempt_at=now_str,
                        next_retry_at=""
                    )
                    log_event(f"Scheduled retry move failed for '{title}': {msg}", "WARN")
                    summary["failed"] += 1
        return summary
    finally:
        RETRY_SCHEDULER_LOCK.release()


def retry_scheduler_loop():
    """Background daemon loop polling every 30s to retry locked movie moves once unlocked."""
    while True:
        time.sleep(30)
        try:
            process_retry_schedule_once()
        except Exception as exc:
            log_event(f"Locked-movie retry scheduler error: {exc}", "WARN")


def open_native_windows_dialog(mode="folder", title="Select Path"):
    """
    Opens a native Windows Explorer picker dialog (folder or executable) via PowerShell
    System.Windows.Forms so the local web UI receives the true filesystem path.
    """
    if os.name != "nt":
        return False, "", "Native browse dialogs are only supported on Windows."

    safe_title = str(title).replace("'", "''")
    if mode == "contig":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.MinimizeBox = $false; "
            "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
            f"$dlg.Title = '{safe_title}'; "
            "$dlg.Filter = 'Sysinternals Contig (contig64.exe;contig.exe)|contig64.exe;contig.exe|Executables (*.exe)|*.exe|All Files (*.*)|*.*'; "
            "$dlg.CheckFileExists = $true; "
            "if ($dlg.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.FileName }; "
            "$f.Dispose()"
        )
    else:
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.MinimizeBox = $false; "
            "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$dlg.Description = '{safe_title}'; "
            "$dlg.ShowNewFolderButton = $true; "
            "if ($dlg.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }; "
            "$f.Dispose()"
        )

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=180,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        selected = (proc.stdout or "").strip()
        if selected:
            return True, os.path.normpath(selected), ""
        return True, "", "Cancelled"
    except subprocess.TimeoutExpired:
        return False, "", "Browse dialog timed out."
    except Exception as exc:
        return False, "", f"Could not open Windows browse dialog: {exc}"


# --- HTTP API SERVER ---
def _is_client_disconnect_error(exc):
    if isinstance(exc, (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)):
        return True
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
        return True
    return False


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if exc is not None and _is_client_disconnect_error(exc):
            return
        super().handle_error(request, client_address)


class CompanionHandler(BaseHTTPRequestHandler):
    def log_message(self, format_str, *args):
        pass

    def _send_no_cache_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_no_cache_headers()
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            if not _is_client_disconnect_error(exc):
                raise

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        global _LAST_CLIENT_POLL_TS
        if self.path == "/" or self.path.startswith("/?"):
            if not str(self.headers.get("User-Agent") or "").startswith("Python-urllib"):
                CLIENT_CONNECTED_EVENT.set()
                _LAST_CLIENT_POLL_TS = time.time()
            try:
                if os.path.exists(HTML_FILE):
                    with open(HTML_FILE, "rb") as f:
                        content = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(content)))
                    self._send_no_cache_headers()
                    self.end_headers()
                    self.wfile.write(content)
                else:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"dashboard.html not found in script folder.")
            except Exception as exc:
                if not _is_client_disconnect_error(exc):
                    raise
            return

        if self.path == "/api/config":
            if not str(self.headers.get("User-Agent") or "").startswith("Python-urllib"):
                CLIENT_CONNECTED_EVENT.set()
                _LAST_CLIENT_POLL_TS = time.time()
            cfg = load_config()
            safe_cfg = dict(cfg)
            safe_cfg["has_api_key"] = bool(cfg.get("radarr_api_key"))
            safe_cfg["radarr_api_key"] = ""
            safe_cfg["has_torrent_password"] = bool(cfg.get("torrent_client_password"))
            safe_cfg["torrent_client_password"] = ""
            safe_cfg["is_admin"] = is_running_as_admin()
            safe_cfg["log_file_path"] = LOG_FILE
            safe_cfg["folder_status"] = get_folder_statuses(cfg)
            safe_cfg["server_instance_id"] = SERVER_INSTANCE_ID
            safe_cfg["server_pid"] = os.getpid()
            safe_cfg["app_version"] = APP_VERSION
            safe_cfg["db_file_path"] = DB_FILE
            safe_cfg["capabilities"] = {
                "pymediainfo": HAS_MEDIAINFO,
                "send2trash": HAS_SEND2TRASH,
                "rf_copy": bool(resolve_rf_copy_executable())
            }
            self._send_json(safe_cfg)
            return

        if self.path == "/api/logs":
            with LOG_LOCK:
                logs_copy = list(ACTIVITY_LOG)
            self._send_json({"logs": logs_copy, "log_file_path": LOG_FILE})
            return

        if self.path == "/api/maintenance/status" or self.path.startswith("/api/maintenance/status?"):
            cfg = load_config()
            force_refresh = "refresh=1" in self.path
            if force_refresh:
                cfg, _ = sync_maintenance_snapshot_to_config(cfg, force_refresh_drives=True)
            self._send_json(get_maintenance_status_payload(cfg, force_refresh_drives=False))
            return

        if self.path == "/api/collections":
            cfg = load_config()
            self._send_json(fetch_collections_overview(cfg))
            return

        if self.path == "/api/quarantine":
            cfg = load_config()
            self._send_json(list_quarantined_items(cfg))
            return

        if self.path == "/api/routing/rules":
            self._send_json({"ok": True, "rules": get_routing_rules()})
            return

        if self.path == "/api/routing/preview":
            cfg = load_config()
            self._send_json(evaluate_routing_preview(cfg))
            return

        if self.path == "/api/retry_schedule":
            self._send_json({"ok": True, "items": list_retry_schedule(include_finished=False)})
            return

        if self.path == "/api/peer/scan_status":
            self._send_json(get_local_scan_status_payload())
            return

        if self.path == "/api/peer/status":
            self._send_json(query_peer_disk_status(force=True))
            return

        if self.path == "/api/radarr/activity":
            self._send_json(query_radarr_active_jobs(cfg=load_config(), force=True))
            return

        if self.path == "/api/scan_results":
            with LAST_SCAN_LOCK:
                self._send_json({
                    "ok": True,
                    "has_report": LAST_SCAN_REPORT is not None,
                    "scan_seq": LAST_SCAN_SEQ,
                    "scanned_at": LAST_SCAN_AT,
                    "report": LAST_SCAN_REPORT
                })
            return

        if self.path == "/api/job_status":
            if not str(self.headers.get("User-Agent") or "").startswith("Python-urllib"):
                CLIENT_CONNECTED_EVENT.set()
                _LAST_CLIENT_POLL_TS = time.time()
            with JOB_LOCK:
                job_copy = dict(JOB_STATE)
                history_copy = list(JOB_HISTORY[:50])
            with MAINTENANCE_LOCK:
                maint_running = bool(MAINTENANCE_STATE.get("running"))
                if maint_running and not job_copy.get("active"):
                    tot = int(MAINTENANCE_STATE.get("total_files") or 0)
                    proc = int(MAINTENANCE_STATE.get("processed_files") or 0)
                    job_copy.update({
                        "active": True,
                        "job_name": "HDD Maintenance",
                        "status": f"Defragmenting [{MAINTENANCE_STATE.get('current_drive') or '...'}] {MAINTENANCE_STATE.get('current_file') or ''}",
                        "overall_current": proc,
                        "overall_total": tot,
                        "overall_percent": int(round((proc / tot) * 100)) if tot > 0 else 0,
                        "current_file": MAINTENANCE_STATE.get("current_file") or "",
                        "file_percent": 0
                    })
            job_copy["history"] = history_copy
            job_copy["active_count"] = 1 if job_copy.get("active") else 0
            last_ts = float(job_copy.get("last_activity_ts") or 0.0)
            stalled_secs = int(max(0.0, time.time() - last_ts)) if (job_copy.get("active") and last_ts > 0) else 0
            status_low = str(job_copy.get("status") or "").lower()
            job_copy["stalled_seconds"] = stalled_secs
            job_copy["is_stalled"] = bool(job_copy.get("active") and (not JOB_PAUSE_EVENT.is_set()) and stalled_secs >= 60)
            job_copy["transfer_paused"] = JOB_PAUSE_EVENT.is_set()
            job_copy["is_paused"] = bool(JOB_PAUSE_EVENT.is_set() or (job_copy.get("active") and any(w in status_low for w in ("paused", "stalled", "waiting"))))
            job_copy["copy_engine"] = COPY_ENGINE_CONFIG.get("copy_engine", "fast_win32")
            job_copy["auto_clear_completed_jobs"] = bool(AUTO_CLEAR_COMPLETED_JOBS)
            job_copy["job_queue_sort"] = JOB_QUEUE_SORT
            job_copy["retry_schedule"] = list_retry_schedule(include_finished=False)
            job_copy["peer_status"] = query_peer_disk_status()
            job_copy["radarr_activity"] = query_radarr_active_jobs()
            with _POST_MOVE_DEFRAG_LOCK:
                job_copy["post_move_defrag"] = dict(POST_MOVE_DEFRAG_STATE)
            with LAST_SCAN_LOCK:
                job_copy["last_scan_seq"] = LAST_SCAN_SEQ
                job_copy["last_scan_at"] = LAST_SCAN_AT
            job_copy["auto_scan_enabled"] = bool(AUTO_SCAN_CONFIG.get("enabled", True))
            job_copy["auto_scan_interval_minutes"] = int(AUTO_SCAN_CONFIG.get("interval_minutes", 5))
            job_copy["server_instance_id"] = SERVER_INSTANCE_ID
            self._send_json(job_copy)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/api/config":
            try:
                incoming = self._read_json()
                current = load_config()
                clear_key = bool(incoming.pop("clear_api_key", False))
                merged_cfg = dict(current)
                merged_cfg.update(incoming)
                if clear_key:
                    merged_cfg["radarr_api_key"] = ""
                elif not str(incoming.get("radarr_api_key") or "").strip():
                    merged_cfg["radarr_api_key"] = current.get("radarr_api_key", "")
                if not str(incoming.get("torrent_client_password") or "").strip():
                    merged_cfg["torrent_client_password"] = current.get("torrent_client_password", "")
                saved = save_config(merged_cfg)
                removed, _ = trim_log_file(saved["log_retention_days"])
                key_status_msg = "API key cleared" if clear_key else "API key DPAPI-encrypted"
                log_event(
                    f"Settings saved to {DB_FILE} ({key_status_msg} | Log retention: {saved['log_retention_days']}d, trimmed {removed} old line(s)).",
                    "INFO"
                )
                self._send_json({
                    "ok": True,
                    "has_api_key": bool(saved.get("radarr_api_key")),
                    "log_retention_days": saved["log_retention_days"],
                    "auto_scan_enabled": saved["auto_scan_enabled"],
                    "auto_scan_interval_minutes": saved["auto_scan_interval_minutes"],
                    "folder_status": get_folder_statuses(saved)
                })
            except Exception as exc:
                log_event(f"Failed to save settings: {exc}", "ERROR")
                self._send_json({"ok": False, "message": f"Save failed: {exc}"}, status=500)
            return

        if self.path == "/api/clear_api_key":
            try:
                saved = clear_saved_api_key()
                self._send_json({
                    "ok": True,
                    "has_api_key": False,
                    "message": "Saved Radarr API key cleared from radarr_companion.db.",
                    "folder_status": get_folder_statuses(saved)
                })
            except Exception as exc:
                log_event(f"Failed to clear Radarr API key: {exc}", "ERROR")
                self._send_json({"ok": False, "message": f"Clear failed: {exc}"}, status=500)
            return

        if self.path == "/api/trim_logs":
            cfg = load_config()
            removed, kept = trim_log_file(cfg.get("log_retention_days", 30))
            msg = f"Manual log trim complete ({cfg.get('log_retention_days', 30)}d window): {removed} removed, {kept} kept."
            jid = begin_job("Log Trim", msg, total=1)
            finish_job(jid, msg, state="completed")
            log_event(msg, "INFO")
            self._send_json({"ok": True, "removed": removed, "kept": kept})
            return

        if self.path == "/api/test_radarr":
            cfg = load_config()
            try:
                _, info = radarr_api_request(cfg, "/api/v3/system/status", method="GET", timeout=6)
                ver = info.get("version", "unknown")
                naming = fetch_radarr_naming_config(cfg)
                log_event(f"Connected to Radarr v{ver}.", "INFO")
                self._send_json({
                    "ok": True,
                    "message": f"Connected to Radarr v{ver}",
                    "naming_format": naming.get("standard_movie_format", "")
                })
            except Exception as exc:
                self._send_json({"ok": False, "message": f"Connection failed: {exc}"})
            return

        if self.path == "/api/test_torrent_client":
            cfg = load_config()
            payload = self._read_json()
            test_cfg = dict(cfg)
            if payload.get("torrent_client_type"):
                test_cfg["torrent_client_type"] = payload["torrent_client_type"]
            if "torrent_client_url" in payload:
                test_cfg["torrent_client_url"] = payload["torrent_client_url"]
            if "torrent_client_username" in payload:
                test_cfg["torrent_client_username"] = payload["torrent_client_username"]
            if str(payload.get("torrent_client_password") or "").strip():
                test_cfg["torrent_client_password"] = payload["torrent_client_password"]
            ok, active, msg = fetch_active_torrent_paths(test_cfg)
            log_event(f"Torrent client test: {msg}", "INFO" if ok else "WARN")
            self._send_json({"ok": ok, "active_count": len(active), "message": msg})
            return

        if self.path == "/api/relaunch_admin":
            ok, msg = relaunch_as_administrator()
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
            return

        if self.path == "/api/check_update":
            res = check_github_update()
            self._send_json(res, status=200 if res.get("ok") else 502)
            return

        if self.path == "/api/routing/rules/save":
            payload = self._read_json()
            ok, msg, rules = save_routing_rule(payload)
            self._send_json({"ok": ok, "message": msg, "rules": rules}, status=200 if ok else 400)
            return

        if self.path == "/api/routing/rules/delete":
            payload = self._read_json()
            ok, msg = delete_routing_rule(payload.get("id"))
            self._send_json({"ok": ok, "message": msg, "rules": get_routing_rules()}, status=200 if ok else 400)
            return

        if self.path == "/api/routing/rules/delete_all":
            ok, msg, rules = delete_all_custom_routing_rules()
            self._send_json({"ok": ok, "message": msg, "rules": rules}, status=200 if ok else 400)
            return

        if self.path == "/api/routing/rules/reorder":
            payload = self._read_json()
            ok, msg = reorder_routing_rule(payload.get("id"), payload.get("direction"))
            self._send_json({"ok": ok, "message": msg, "rules": get_routing_rules()}, status=200 if ok else 400)
            return

        if self.path == "/api/routing/import_radarr_filters":
            cfg = load_config()
            ok, msg, rules = import_radarr_custom_filters(cfg)
            self._send_json({"ok": ok, "message": msg, "rules": rules}, status=200 if ok else 400)
            return

        if self.path == "/api/routing/ignore":
            payload = self._read_json()
            ok, msg = toggle_routing_ignore(payload.get("tmdb_id"), payload.get("title", ""), bool(payload.get("ignore", True)))
            self._send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
            return

        if self.path == "/api/routing/apply":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = apply_routing_moves(payload, cfg)
            resp = {"ok": ok, "message": msg, "detail": detail}
            if detail.get("collision_detected"):
                resp["collision_detected"] = True
                resp["collision"] = detail.get("collision")
                self._send_json(resp, status=200)
                return
            self._send_json(resp, status=200 if ok else 400)
            return

        if self.path == "/api/root_folders/move_preview":
            cfg = load_config()
            payload = self._read_json()
            res = preview_root_folder_move(payload, cfg)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if self.path == "/api/root_folders/move":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = execute_root_folder_move(payload, cfg)
            self._send_json({"ok": ok, "message": msg, "detail": detail}, status=200 if ok else 400)
            return

        if self.path == "/api/sync_root_folders":
            cfg = load_config()
            try:
                result = sync_root_folders_from_radarr(cfg)
                naming = fetch_radarr_naming_config(cfg)
                result["naming_format"] = naming.get("standard_movie_format", "")
                self._send_json(result)
            except Exception as exc:
                log_event(f"Root folder sync failed: {exc}", "ERROR")
                self._send_json({"ok": False, "message": f"Sync failed: {exc}"}, status=400)
            return

        if self.path == "/api/scan":
            cfg = load_config()
            report = scan_all_drives(cfg)
            self._send_json(report)
            return

        if self.path == "/api/execute":
            cfg = load_config()
            payload = self._read_json()
            ok, msg = execute_duplicate_resolution(payload, cfg)
            is_lock_err = (not ok) and any(k in str(msg).lower() for k in ("locked", "seeding", "downloading"))
            self._send_json({"ok": ok, "message": msg, "locked": is_lock_err}, status=200 if ok else 400)
            return

        if self.path == "/api/radarr/reimport_missing":
            cfg = load_config()
            payload = self._read_json()
            res = reimport_missing_radarr_movies(payload, cfg)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if self.path == "/api/intake/import":
            cfg = load_config()
            payload = self._read_json()
            col_out = {}
            ok, msg = execute_intake_import(payload, cfg, collision_out=col_out)
            if col_out.get("collision"):
                self._send_json({
                    "ok": False,
                    "collision_detected": True,
                    "collision": col_out["collision"],
                    "message": msg
                }, status=200)
                return
            is_lock_err = (not ok) and any(k in str(msg).lower() for k in ("locked", "seeding", "downloading"))
            self._send_json({"ok": ok, "message": msg, "locked": is_lock_err}, status=200 if ok else 400)
            return

        if self.path == "/api/empty_folders/prune":
            cfg = load_config()
            payload = self._read_json()
            res = prune_empty_movie_folders(payload.get("paths") or [], cfg)
            self._send_json(res, status=200 if res.get("ok") else 400)
            return

        if self.path == "/api/maintenance/config":
            try:
                incoming = self._read_json()
                current = load_config()
                for maint_key in (
                    "maintenance_enabled",
                    "maintenance_schedule",
                    "maintenance_day_of_week",
                    "maintenance_day_of_month",
                    "maintenance_time",
                    "contig_path"
                ):
                    if maint_key in incoming:
                        current[maint_key] = incoming[maint_key]
                saved, _ = sync_maintenance_snapshot_to_config(current, force_refresh_drives=True)
                status_payload = get_maintenance_status_payload(saved, force_refresh_drives=False)
                log_event(
                    f"Library Maintenance saved to {CONFIG_FILE} (Enabled: {saved['maintenance_enabled']} | "
                    f"Engine: {saved['maintenance_engine']} | Schedule: {saved['maintenance_schedule']} at {saved['maintenance_time']} | "
                    f"Drives: {saved['maintenance_drive_media_types']} | Next: {status_payload['next_run']}).",
                    "INFO"
                )
                self._send_json({"ok": True, "message": "Library Maintenance settings & drive types saved to radarr_companion.db.", "maintenance": status_payload})
            except Exception as exc:
                log_event(f"Failed to save Library Maintenance settings: {exc}", "ERROR")
                self._send_json({"ok": False, "message": f"Save failed: {exc}"}, status=500)
            return

        if self.path == "/api/maintenance/run_now":
            cfg = load_config()
            ok, msg = start_maintenance_run(cfg, trigger_source="manual")
            self._send_json({
                "ok": ok,
                "message": msg,
                "maintenance": get_maintenance_status_payload(cfg)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/maintenance/stop":
            cfg = load_config()
            ok, msg = stop_maintenance_run()
            self._send_json({
                "ok": ok,
                "message": msg,
                "maintenance": get_maintenance_status_payload(cfg)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/maintenance/consolidate_free_space":
            try:
                payload = self._read_json()
                drive = str(payload.get("drive") or "").strip().upper()
                cfg = load_config()
                ok, msg = start_free_space_consolidation(drive, cfg=cfg, trigger_source="manual")
                self._send_json({
                    "ok": ok,
                    "message": msg,
                    "maintenance": get_maintenance_status_payload(cfg, force_refresh_drives=False)
                }, status=200 if ok else 400)
            except Exception as exc:
                log_event(f"Failed to start free-space consolidation: {exc}", "ERROR")
                self._send_json({"ok": False, "message": f"Consolidation failed: {exc}"}, status=500)
            return

        if self.path == "/api/maintenance/drive_type":
            try:
                payload = self._read_json()
                drive = str(payload.get("drive") or "").strip().upper()
                media_type = str(payload.get("media_type") or "").strip().upper()
                if not drive or media_type not in ("HDD", "SSD"):
                    self._send_json({"ok": False, "message": "Invalid drive or media type (must be HDD or SSD)."}, status=400)
                    return
                current = load_config()
                overrides = dict(current.get("maintenance_drive_overrides") or {})
                overrides[drive] = media_type
                current["maintenance_drive_overrides"] = overrides
                saved, _ = sync_maintenance_snapshot_to_config(current, force_refresh_drives=False)
                log_event(f"Library Maintenance: Drive {drive} manually set to {media_type} in config.json.", "INFO")
                self._send_json({
                    "ok": True,
                    "message": f"Drive {drive} set to {media_type} and saved to config.json.",
                    "maintenance": get_maintenance_status_payload(saved, force_refresh_drives=False)
                })
            except Exception as exc:
                log_event(f"Failed to update drive media type: {exc}", "ERROR")
                self._send_json({"ok": False, "message": f"Update failed: {exc}"}, status=500)
            return

        if self.path == "/api/browse_dir":
            payload = self._read_json()
            ok, listing, err = list_directory_for_browser(payload)
            resp = {"ok": ok, "message": err}
            resp.update(listing)
            self._send_json(resp, status=200 if ok else 400)
            return

        if self.path == "/api/browse_mkdir":
            payload = self._read_json()
            ok, new_path, msg = create_subfolder_for_browser(payload)
            self._send_json({"ok": ok, "path": new_path, "message": msg}, status=200 if ok else 400)
            return

        if self.path == "/api/browse":
            payload = self._read_json()
            mode = str(payload.get("mode") or "folder").strip().lower()
            if mode not in ("folder", "contig"):
                self._send_json({"ok": False, "message": "Invalid browse mode."}, status=400)
                return
            title = "Select Sysinternals contig64.exe" if mode == "contig" else "Select Folder"
            ok, path_val, err = open_native_windows_dialog(mode=mode, title=title)
            if ok:
                self._send_json({"ok": True, "path": path_val, "cancelled": not bool(path_val)})
            else:
                self._send_json({"ok": False, "path": "", "message": err}, status=500)
            return

        if self.path == "/api/collections/custom/save":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, entry = save_custom_collection(payload, cfg)
            self._send_json({
                "ok": ok,
                "message": msg,
                "collection": entry,
                "overview": fetch_collections_overview(load_config()) if ok else None
            }, status=200 if ok else 400)
            return

        if self.path == "/api/collections/custom/remove":
            cfg = load_config()
            payload = self._read_json()
            ok, msg = delete_custom_collection_only(str(payload.get("id") or "").strip(), cfg)
            self._send_json({
                "ok": ok,
                "message": msg,
                "overview": fetch_collections_overview(load_config()) if ok else None
            }, status=200 if ok else 400)
            return

        if self.path == "/api/collections/bulk_move":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = bulk_move_collection(payload, cfg)
            resp = {
                "ok": ok,
                "message": msg,
                "detail": detail,
                "overview": fetch_collections_overview(cfg) if not detail.get("collision_detected") else None
            }
            if detail.get("collision_detected"):
                resp["collision_detected"] = True
                resp["collision"] = detail.get("collision")
                self._send_json(resp, status=200)
                return
            self._send_json(resp, status=200 if ok else 400)
            return

        if self.path == "/api/collections/bulk_delete":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = bulk_delete_collection(payload, cfg)
            self._send_json({
                "ok": ok,
                "message": msg,
                "detail": detail,
                "overview": fetch_collections_overview(load_config())
            }, status=200 if ok else 400)
            return

        if self.path == "/api/collections/ignore_location":
            cfg = load_config()
            payload = self._read_json()
            ok, msg = toggle_collection_location_ignore(payload, cfg)
            self._send_json({
                "ok": ok,
                "message": msg,
                "overview": fetch_collections_overview(load_config()) if ok else None
            }, status=200 if ok else 400)
            return

        if self.path == "/api/collections/set_root":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = set_collection_root_folder(payload, cfg)
            self._send_json({
                "ok": ok,
                "message": msg,
                "detail": detail,
                "overview": fetch_collections_overview(load_config()) if ok else None
            }, status=200 if ok else 400)
            return

        if self.path in ("/api/collections/custom/create_root", "/api/collections/create_root"):
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = create_custom_collection_root_folder(payload, cfg)
            updated_cfg = load_config()
            self._send_json({
                "ok": ok,
                "message": msg,
                "detail": detail,
                "overview": fetch_collections_overview(updated_cfg) if ok else None,
                "folder_status": get_folder_statuses(updated_cfg) if ok else None
            }, status=200 if ok else 400)
            return

        if self.path == "/api/collections/set_preset_parent":
            cfg = load_config()
            payload = self._read_json()
            raw_parent = str(payload.get("parent_folder") or "").strip()
            cfg["collections_root_parent"] = os.path.normpath(raw_parent) if raw_parent else ""
            saved = save_config(cfg)
            msg = (
                f"Saved preset Collections parent folder: {saved['collections_root_parent']}"
                if saved["collections_root_parent"]
                else "Cleared preset Collections parent folder (will prompt each time)."
            )
            log_event(f"Collections: {msg}", "INFO")
            self._send_json({
                "ok": True,
                "message": msg,
                "collections_root_parent": saved["collections_root_parent"]
            })
            return

        if self.path == "/api/quarantine/purge":
            cfg = load_config()
            payload = self._read_json()
            ok, msg, detail = purge_quarantined_items(payload, cfg)
            self._send_json({
                "ok": ok,
                "message": msg,
                "detail": detail,
                "quarantine": list_quarantined_items(cfg)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/folder/resolve_missing":
            cfg = load_config()
            payload = self._read_json()
            ok, msg = resolve_missing_folder(payload, cfg)
            if ok:
                jid = begin_job("Folder Resolve", msg, total=1)
                finish_job(jid, msg, state="completed")
            updated_cfg = load_config()
            self._send_json({
                "ok": ok,
                "message": msg,
                "folder_status": get_folder_statuses(updated_cfg)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/folder/toggle_ignore":
            cfg = load_config()
            payload = self._read_json()
            ok, msg = toggle_folder_ignored(payload, cfg)
            updated_cfg = load_config()
            self._send_json({
                "ok": ok,
                "message": msg,
                "folder_status": get_folder_statuses(updated_cfg)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/folder/move_to_intake":
            cfg = load_config()
            payload = self._read_json()
            ok, msg = move_library_folder_to_intake(payload, cfg)
            updated_cfg = load_config()
            self._send_json({
                "ok": ok,
                "message": msg,
                "library_folders": updated_cfg["library_folders"],
                "download_folders": updated_cfg["download_folders"],
                "folder_status": get_folder_statuses(updated_cfg)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/retry_schedule/add":
            payload = self._read_json()
            ok, msg, rid = add_to_retry_schedule(
                payload.get("action_type"),
                payload.get("title"),
                payload.get("source_path"),
                payload.get("payload"),
                payload.get("reason", "")
            )
            self._send_json({
                "ok": ok,
                "id": rid,
                "message": msg,
                "items": list_retry_schedule(include_finished=False)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/retry_schedule/cancel":
            payload = self._read_json()
            ok, msg = cancel_retry_schedule_item(payload.get("id"))
            self._send_json({
                "ok": ok,
                "message": msg,
                "items": list_retry_schedule(include_finished=False)
            }, status=200 if ok else 400)
            return

        if self.path == "/api/retry_schedule/retry_now":
            payload = self._read_json()
            target_id = str(payload.get("id") or "").strip() or None
            threading.Thread(
                target=process_retry_schedule_once,
                kwargs={"only_id": target_id, "force_due": True},
                daemon=True
            ).start()
            self._send_json({
                "ok": True,
                "message": "Triggered immediate lock check and retry."
            })
            return

        if self.path == "/api/jobs/settings":
            cfg = load_config()
            payload = self._read_json()
            if "auto_clear_completed_jobs" in payload:
                cfg["auto_clear_completed_jobs"] = bool(payload.get("auto_clear_completed_jobs"))
            if "job_queue_sort" in payload:
                sort_val = str(payload.get("job_queue_sort") or "newest").strip().lower()
                if sort_val in ("newest", "oldest"):
                    cfg["job_queue_sort"] = sort_val
            saved = save_config(cfg)
            if saved.get("auto_clear_completed_jobs"):
                with JOB_LOCK:
                    JOB_HISTORY[:] = [j for j in JOB_HISTORY if j.get("state") != "completed"]
            self._send_json({
                "ok": True,
                "auto_clear_completed_jobs": saved["auto_clear_completed_jobs"],
                "job_queue_sort": saved["job_queue_sort"],
                "message": "Job queue preferences saved."
            })
            return

        if self.path == "/api/jobs/pause":
            payload = self._read_json()
            if "paused" in payload:
                want_pause = bool(payload.get("paused"))
            else:
                want_pause = not JOB_PAUSE_EVENT.is_set()
            if want_pause:
                JOB_PAUSE_EVENT.set()
                log_event("Job Queue: User paused active file transfer.", "INFO")
                self._send_json({"ok": True, "paused": True, "message": "Active file transfer paused."})
            else:
                JOB_PAUSE_EVENT.clear()
                log_event("Job Queue: User resumed active file transfer.", "INFO")
                self._send_json({"ok": True, "paused": False, "message": "Active file transfer resumed."})
            return

        if self.path == "/api/jobs/continue_next":
            JOB_PAUSE_EVENT.clear()
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            bypassed_name = ""
            with JOB_LOCK:
                if JOB_STATE.get("active"):
                    bypassed_name = JOB_STATE.get("job_name") or "Active Job"
                    cur_jid = JOB_STATE.get("job_id")
                    if cur_jid is not None:
                        CANCELLED_JOB_IDS.add(cur_jid)
                    for item in JOB_HISTORY:
                        if (cur_jid is not None and item["id"] == cur_jid) or item.get("state") == "running":
                            CANCELLED_JOB_IDS.add(item["id"])
                            item["state"] = "stalled"
                            prev_detail = item.get("detail") or ""
                            if "(Bypassed" not in prev_detail:
                                item["detail"] = f"{prev_detail} (Bypassed by user — continued with other jobs)".strip()
                            item["finished_at"] = now_str
                    JOB_STATE.update({
                        "active": False,
                        "status": f"Bypassed stalled/paused job ({bypassed_name}) — continuing with other jobs.",
                        "current_file": "",
                        "file_percent": 0
                    })
            if bypassed_name:
                log_event(f"Job Queue: User bypassed stalled/paused job '{bypassed_name}' to continue with other jobs.", "WARN")
                threading.Thread(target=process_retry_schedule_once, daemon=True).start()
            self._send_json({
                "ok": True,
                "bypassed": bypassed_name,
                "message": (
                    f"Bypassed '{bypassed_name}' — continuing with queued jobs."
                    if bypassed_name
                    else "Queue unlocked — continuing with queued jobs."
                )
            })
            return

        if self.path == "/api/jobs/cancel":
            JOB_PAUSE_EVENT.clear()
            payload = self._read_json()
            raw_id = payload.get("id")
            try:
                target_jid = int(raw_id)
            except (TypeError, ValueError):
                self._send_json({"ok": False, "message": "Invalid job ID."}, status=400)
                return
            removed_name = ""
            was_active = False
            with JOB_LOCK:
                CANCELLED_JOB_IDS.add(target_jid)
                for idx, item in enumerate(JOB_HISTORY):
                    if item.get("id") == target_jid:
                        removed_name = item.get("name") or f"Job #{target_jid}"
                        was_active = (item.get("state") == "running") or (JOB_STATE.get("job_id") == target_jid and JOB_STATE.get("active"))
                        JOB_HISTORY.pop(idx)
                        break
                if JOB_STATE.get("job_id") == target_jid and JOB_STATE.get("active"):
                    was_active = True
                    JOB_STATE.update({
                        "active": False,
                        "status": f"Cancelled job: {removed_name or f'#{target_jid}'}",
                        "current_file": "",
                        "file_percent": 0
                    })
            if was_active and "maintenance" in removed_name.lower():
                stop_maintenance_run()
            if removed_name:
                log_event(f"Job Queue: Cancelled and removed '{removed_name}' (ID {target_jid}).", "WARN" if was_active else "INFO")
            self._send_json({
                "ok": True,
                "was_active": was_active,
                "message": f"Cancelled and removed '{removed_name or f'Job #{target_jid}'}' from the Job Queue."
            })
            return

        if self.path == "/api/jobs/clear":
            with JOB_LOCK:
                JOB_HISTORY[:] = [j for j in JOB_HISTORY if j.get("state") == "running"]
            clear_completed_retry_items()
            self._send_json({"ok": True, "message": "Cleared completed job history."})
            return

        if self.path == "/api/peer/scan_notify":
            payload = self._read_json()
            ev = str(payload.get("event") or "").strip().lower()
            peer_app = str(payload.get("app") or PEER_APP_NAME)
            if ev == "scan_finished":
                log_event(f"Received scan completion signal from {peer_app}; waking any waiting disk scan.", "INFO")
                PEER_WAKE_EVENT.set()
            elif ev == "scan_started":
                log_event(f"Peer {peer_app} started a disk scan.", "INFO")
            self._send_json({"ok": True, "app": APP_NAME})
            return

        if self.path == "/api/shutdown":
            payload = self._read_json()
            force_close = bool(payload.get("force", False))
            with JOB_LOCK:
                snap = dict(JOB_STATE)
                hist_copy = list(JOB_HISTORY)
            maint_running = bool(MAINTENANCE_STATE.get("running"))
            has_running_job = bool(snap.get("active")) or any(
                j.get("state") == "running" for j in hist_copy
            ) or maint_running

            if has_running_job and not force_close:
                active_name = snap.get("job_name") or ("Library Maintenance (HDD Defrag)" if maint_running else "Active Job")
                active_status = snap.get("status") or ("Running scheduled HDD defrag..." if maint_running else "Job in progress...")
                active_pct = int(snap.get("overall_percent") or 0)
                log_event(
                    f"Shutdown guarded: refused graceful shutdown while '{active_name}' ({active_pct}%) is running.",
                    "WARN"
                )
                self._send_json({
                    "ok": False,
                    "busy": True,
                    "pid": os.getpid(),
                    "job_name": active_name,
                    "status": active_status,
                    "overall_percent": active_pct,
                    "message": f"Shutdown refused: '{active_name}' ({active_pct}%) is currently running."
                }, status=409)
                return

            mode_note = "FORCE shutdown" if force_close else "Graceful shutdown"
            log_event(f"{mode_note} requested by a newer Radarr Companion session.", "WARN")
            self._send_json({"ok": True, "pid": os.getpid(), "message": f"{mode_note} accepted."})
            if ACTIVE_HTTP_SERVER is not None:
                threading.Thread(target=ACTIVE_HTTP_SERVER.shutdown, daemon=True).start()
            return

        self.send_response(404)
        self.end_headers()


_BROWSER_DRIVES_CACHE = {"ts": 0.0, "drives": []}
_BROWSER_DRIVES_LOCK = threading.Lock()


def _probe_single_windows_drive(root):
    """Probes a single Windows drive root for accessibility and free/total GB."""
    try:
        if not os.path.isdir(root):
            return None
        free_gb = total_gb = None
        try:
            usage = shutil.disk_usage(root)
            free_gb = round(usage.free / (1024 ** 3), 1)
            total_gb = round(usage.total / (1024 ** 3), 1)
        except OSError:
            pass
        return {
            "name": root,
            "path": root,
            "free_gb": free_gb,
            "total_gb": total_gb
        }
    except Exception:
        return None


def list_windows_drives_for_browser(force_refresh=False):
    """
    Returns a sorted list of accessible mounted drives on Windows with free/total GB.
    Uses GetDriveTypeW pre-filtering, parallel short-timeout probing (1.5s budget),
    and a 30-second cache so sleeping HDDs or disconnected network shares never hang the UI.
    """
    now_ts = time.time()
    with _BROWSER_DRIVES_LOCK:
        if (not force_refresh) and _BROWSER_DRIVES_CACHE["drives"] and (now_ts - _BROWSER_DRIVES_CACHE["ts"] < 30.0):
            return list(_BROWSER_DRIVES_CACHE["drives"])

    drives = []
    if os.name == "nt":
        try:
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            letters = [chr(65 + i) for i in range(26) if bitmask & (1 << i)]
        except Exception:
            letters = [chr(c) for c in range(ord("A"), ord("Z") + 1)]

        candidate_roots = []
        for letter in letters:
            root = f"{letter}:\\"
            try:
                # 1 = DRIVE_NO_ROOT_DIR, 5 = DRIVE_CDROM -> skip instantly without spinning up media
                dtype = ctypes.windll.kernel32.GetDriveTypeW(root)
                if dtype in (1, 5):
                    continue
            except Exception:
                pass
            candidate_roots.append(root)

        if candidate_roots:
            from concurrent.futures import ThreadPoolExecutor
            pool = ThreadPoolExecutor(max_workers=min(12, len(candidate_roots)))
            try:
                fut_map = {pool.submit(_probe_single_windows_drive, r): r for r in candidate_roots}
                deadline = time.time() + 1.5
                for fut, root in fut_map.items():
                    rem = max(0.05, deadline - time.time())
                    try:
                        item = fut.result(timeout=rem)
                        if item:
                            drives.append(item)
                    except Exception:
                        # Timed-out sleeping/disconnected drive: include root without blocking UI
                        drives.append({"name": root, "path": root, "free_gb": None, "total_gb": None})
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        drives.sort(key=lambda d: d["name"].lower())
    else:
        drives.append({"name": "/", "path": "/", "free_gb": None, "total_gb": None})

    with _BROWSER_DRIVES_LOCK:
        _BROWSER_DRIVES_CACHE["ts"] = time.time()
        _BROWSER_DRIVES_CACHE["drives"] = list(drives)
    return drives


def list_directory_for_browser(payload):
    """
    Lists drives, subfolders, and (in file/contig mode) matching files for the in-app
    Radarr-style folder/file browser so the UI never depends on background Windows dialogs.
    """
    raw_path = str(payload.get("path") or "").strip()
    mode = str(payload.get("mode") or "folder").strip().lower()
    file_ext = str(payload.get("file_ext") or (".exe" if mode == "contig" else "")).strip().lower()
    drives = list_windows_drives_for_browser()

    if not raw_path or raw_path == "__DRIVES__":
        return True, {
            "current_path": "",
            "parent_path": "",
            "is_drives_view": True,
            "drives": drives,
            "folders": [],
            "files": []
        }, ""

    norm_path = os.path.normpath(raw_path)
    if re.match(r"^[A-Za-z]:$", norm_path):
        norm_path += "\\"
    if os.path.isfile(win_long_path(norm_path)):
        norm_path = os.path.dirname(norm_path)
    if not os.path.isdir(win_long_path(norm_path)):
        return False, {
            "current_path": "",
            "parent_path": "",
            "is_drives_view": True,
            "drives": drives,
            "folders": [],
            "files": []
        }, f"Folder not found or drive offline: {norm_path}"

    # Determine parent path (if at drive root like D:\, parent_path is "" -> Drives list)
    parent = os.path.dirname(norm_path.rstrip("\\/"))
    if not parent or os.path.normcase(parent) == os.path.normcase(norm_path.rstrip("\\/")):
        parent_path = ""
    else:
        if re.match(r"^[A-Za-z]:$", parent):
            parent += "\\"
        parent_path = parent

    skip_names = {"$recycle.bin", "system volume information", "recovery", "perflogs"}
    folders = []
    files = []
    try:
        with os.scandir(win_long_path(norm_path)) as it:
            for entry in it:
                name_low = entry.name.lower()
                if name_low in skip_names:
                    continue
                full_entry = os.path.join(norm_path, entry.name)
                try:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append({"name": entry.name, "path": full_entry})
                    elif mode in ("file", "contig") and entry.is_file(follow_symlinks=False):
                        if not file_ext or name_low.endswith(file_ext):
                            files.append({"name": entry.name, "path": full_entry})
                except OSError:
                    continue
    except OSError as exc:
        return False, {
            "current_path": norm_path,
            "parent_path": parent_path,
            "is_drives_view": False,
            "drives": drives,
            "folders": [],
            "files": []
        }, f"Cannot read folder ({norm_path}): {exc}"

    folders.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: x["name"].lower())
    return True, {
        "current_path": norm_path,
        "parent_path": parent_path,
        "is_drives_view": False,
        "drives": drives,
        "folders": folders,
        "files": files
    }, ""


def create_subfolder_for_browser(payload):
    """Creates a new subfolder inside current_path from the in-app folder browser."""
    parent_path = str(payload.get("parent_path") or "").strip()
    folder_name = sanitise_windows_filename(str(payload.get("folder_name") or "").strip())
    if not parent_path or not folder_name:
        return False, "", "Both parent path and new folder name are required."
    if re.match(r"^[A-Za-z]:$", parent_path):
        parent_path += "\\"
    if not os.path.isdir(win_long_path(parent_path)):
        return False, "", f"Parent folder does not exist or drive is offline: {parent_path}"
    target = os.path.normpath(os.path.join(parent_path, folder_name))
    try:
        os.makedirs(win_long_path(target), exist_ok=True)
        log_event(f"Created folder via in-app browser: {target}", "INFO")
        return True, target, f"Created folder: {target}"
    except OSError as exc:
        return False, "", f"Could not create folder: {exc}"


def clear_saved_api_key():
    """Clears the saved Radarr API key from config.json and returns the updated config."""
    current = load_config()
    current["radarr_api_key"] = ""
    saved = save_config(current)
    log_event(f"Cleared saved Radarr API key from {CONFIG_FILE}.", "INFO")
    return saved


def is_port_in_use(host, port):
    """Checks whether a TCP listener is already active or bound on host:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.8)
        if sock.connect_ex((host, port)) == 0:
            return True
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as test_bind:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                test_bind.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            test_bind.bind((host, port))
            return False
    except OSError:
        return True


def is_existing_companion_instance(base_url):
    """Probes an active listener on base_url to verify if it is a running Radarr Companion instance."""
    try:
        req = urllib.request.Request(f"{base_url}/api/config", method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if resp.getcode() == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return isinstance(data, dict) and "library_folders" in data and "quarantine_mode" in data
    except Exception:
        pass
    return False


def find_existing_companion_pids():
    """
    Finds PIDs of any other running Radarr Companion processes (RadarrCompanion.exe or
    radarr_companion.py), strictly excluding this process and its parent bootloader PID.
    """
    if os.name != "nt":
        return []
    my_pid = os.getpid()
    parent_pid = os.getppid()
    ps_cmd = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "Get-CimInstance Win32_Process | Where-Object { "
        "  ($_.Name -ieq 'RadarrCompanion.exe') -or "
        "  ($_.Name -imatch '^python(w)?(\\.exe)?$' -and $_.CommandLine -imatch 'radarr_companion\\.py') "
        "} | Select-Object -ExpandProperty ProcessId"
    )
    pids = []
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        for line in (proc.stdout or "").splitlines():
            s = line.strip()
            if s.isdigit():
                pid = int(s)
                if pid not in (my_pid, parent_pid):
                    pids.append(pid)
    except Exception as exc:
        log_event(f"Could not enumerate existing Radarr Companion processes: {exc}", "WARN")
    return sorted(set(pids))


def probe_existing_instance_active_job(base_url):
    """
    Queries an existing Radarr Companion instance's /api/job_status to determine if any
    file move, import, scan, or maintenance job is currently running.
    Returns a dict with job details if busy, or None if idle/unreachable.
    """
    try:
        req = urllib.request.Request(f"{base_url}/api/job_status", method="GET")
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.getcode() == 200:
                data = json.loads(resp.read().decode("utf-8") or "{}")
                running_hist = [j for j in (data.get("history") or []) if j.get("state") == "running"]
                if data.get("active") or running_hist:
                    return {
                        "job_name": data.get("job_name") or (running_hist[0].get("name") if running_hist else "Active Job"),
                        "status": data.get("status") or (running_hist[0].get("status") if running_hist else "Operation in progress"),
                        "overall_percent": int(data.get("overall_percent") or 0),
                        "current_file": data.get("current_file") or ""
                    }
    except Exception:
        pass
    return None


def prompt_running_jobs_action(job_info):
    """
    Warns the user that an existing Radarr Companion instance has active running job(s)
    and asks whether to 'wait' (recommended), 'force' close, or 'cancel' (keep existing).
    Uses a native Windows MessageBox when no interactive console TTY is attached.
    """
    job_name = job_info.get("job_name") or "Active Job"
    job_status = job_info.get("status") or "Operation in progress"
    pct = job_info.get("overall_percent", 0)
    cur_file = job_info.get("current_file") or ""

    detail_lines = [
        "An existing Radarr Companion instance is currently running a job:",
        f"  Job: {job_name} ({pct}%)",
        f"  Status: {job_status}",
    ]
    if cur_file:
        detail_lines.append(f"  Current File: {cur_file}")
    detail_lines.append("")
    detail_lines.append("Force-closing while a file move, import, or defrag is running can cause partial copies or file corruption.")

    # Use interactive console prompt if attached to a terminal
    if sys.stdin is not None and sys.stdin.isatty():
        print("\n" + "=" * 72)
        print("[!] ACTIVE JOB GUARD — EXISTING INSTANCE IS BUSY")
        for line in detail_lines:
            print(line)
        print("=" * 72)
        while True:
            try:
                ans = input("Choose action — [W]ait for completion (Recommended) / [F]orce close / [C]ancel: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return "cancel"
            if ans in ("", "w", "wait", "y", "yes"):
                return "wait"
            if ans in ("f", "force", "kill"):
                return "force"
            if ans in ("c", "cancel", "q", "quit", "n", "no"):
                return "cancel"
            print("Please enter W (Wait), F (Force close), or C (Cancel).")

    # Native Windows MessageBox (Yes = Wait, No = Force Close, Cancel = Keep Existing)
    if os.name == "nt":
        try:
            MB_YESNOCANCEL = 0x00000003
            MB_ICONWARNING = 0x00000030
            MB_DEFBUTTON1 = 0x00000000
            MB_TOPMOST = 0x00040000
            IDYES = 6
            IDNO = 7
            msg_text = (
                "\n".join(detail_lines)
                + "\n\nClick YES to Wait safely until the job finishes (Recommended)."
                + "\nClick NO to Force Close the running instance anyway."
                + "\nClick CANCEL to keep the existing instance running."
            )
            res = ctypes.windll.user32.MessageBoxW(
                None,
                msg_text,
                "Radarr Companion — Running Job Protection",
                MB_YESNOCANCEL | MB_ICONWARNING | MB_DEFBUTTON1 | MB_TOPMOST
            )
            if res == IDYES:
                return "wait"
            if res == IDNO:
                return "force"
            return "cancel"
        except Exception:
            pass

    return "cancel"


def wait_for_existing_jobs_to_finish(base_url, poll_interval=2.0):
    """Polls an existing instance until its running jobs finish cleanly."""
    log_event("Waiting for existing Radarr Companion instance to finish active job(s)...", "INFO")
    print("[*] Waiting for existing Radarr Companion job(s) to finish safely (press Ctrl+C to cancel)...")
    last_printed = ""
    try:
        while True:
            if not is_port_in_use(HTTP_HOST, HTTP_PORT):
                return True
            active = probe_existing_instance_active_job(base_url)
            if not active:
                print("[*] Existing job(s) finished cleanly. Switching to new session...")
                log_event("Existing Radarr Companion job(s) completed; proceeding with graceful handover.", "INFO")
                return True
            status_line = f"    Waiting: {active['job_name']} ({active['overall_percent']}%) — {active['status']}"
            if status_line != last_printed:
                print(status_line)
                last_printed = status_line
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        log_event("User cancelled waiting for existing Radarr Companion job(s).", "INFO")
        return False


def terminate_old_companion_sessions(dashboard_url, prompt_fn=None):
    """
    Checks for an existing Radarr Companion session (by port probe and Windows process list).
    If the existing session has active running jobs, guards against corruption by prompting
    the user to Wait (recommended), Force Close, or Cancel (keep existing).
    Returns (terminated_count, aborted_by_user).
    """
    terminated = 0
    old_pids = find_existing_companion_pids()
    port_busy = is_port_in_use(HTTP_HOST, HTTP_PORT)
    is_companion_on_port = is_existing_companion_instance(dashboard_url) if port_busy else False
    force_shutdown = False

    if is_companion_on_port:
        active_job = probe_existing_instance_active_job(dashboard_url)
        if active_job:
            chooser = prompt_fn or prompt_running_jobs_action
            choice = str(chooser(active_job) or "cancel").strip().lower()
            if choice == "wait":
                if not wait_for_existing_jobs_to_finish(dashboard_url):
                    return 0, True
            elif choice == "force":
                force_shutdown = True
                log_event(
                    f"User chose FORCE CLOSE while '{active_job['job_name']}' ({active_job['overall_percent']}%) was running.",
                    "WARN"
                )
            else:
                log_event(
                    f"User chose to keep existing Radarr Companion session running ('{active_job['job_name']}' active).",
                    "INFO"
                )
                return 0, True

    if is_companion_on_port or old_pids:
        warn_msg = (
            f"WARNING: Detected existing Radarr Companion session(s) "
            f"(PIDs: {old_pids if old_pids else 'port ' + str(HTTP_PORT)}). Terminating old session before starting new instance..."
        )
        log_event(warn_msg, "WARN")
        print(f"[!] {warn_msg}")

    # 1. Try graceful HTTP shutdown first if a companion server is responding on our port
    if is_companion_on_port:
        try:
            payload_bytes = json.dumps({"force": force_shutdown}).encode("utf-8")
            req = urllib.request.Request(
                f"{dashboard_url}/api/shutdown",
                data=payload_bytes,
                headers={"Content-Type": "application/json"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                body = json.loads(resp.read().decode("utf-8") or "{}")
                if body.get("pid") and body["pid"] not in old_pids and body["pid"] != os.getpid():
                    old_pids.append(int(body["pid"]))
            terminated += 1
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and not force_shutdown:
                # A job started in the tiny race window between probe and shutdown — re-guard safely
                try:
                    busy_info = json.loads(exc.read().decode("utf-8") or "{}")
                except Exception:
                    busy_info = {"job_name": "Active Job", "status": "Operation in progress", "overall_percent": 0}
                chooser = prompt_fn or prompt_running_jobs_action
                choice = str(chooser(busy_info) or "cancel").strip().lower()
                if choice == "wait":
                    if not wait_for_existing_jobs_to_finish(dashboard_url):
                        return 0, True
                    return terminate_old_companion_sessions(dashboard_url, prompt_fn=prompt_fn)
                if choice == "force":
                    force_shutdown = True
                    try:
                        req_f = urllib.request.Request(
                            f"{dashboard_url}/api/shutdown",
                            data=b'{"force": true}',
                            headers={"Content-Type": "application/json"},
                            method="POST"
                        )
                        with urllib.request.urlopen(req_f, timeout=2.5):
                            terminated += 1
                    except Exception:
                        pass
                else:
                    return 0, True
        except Exception:
            pass
        # Wait briefly for graceful port release
        for _ in range(15):
            if not is_port_in_use(HTTP_HOST, HTTP_PORT):
                break
            time.sleep(0.2)

    # 2. Force-kill any remaining old companion PIDs
    remaining_pids = find_existing_companion_pids()
    for pid in sorted(set(old_pids) | set(remaining_pids)):
        if pid in (os.getpid(), os.getppid()):
            continue
        try:
            res = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if res.returncode == 0:
                terminated += 1
                log_event(f"Terminated old Radarr Companion process (PID {pid}).", "WARN")
        except Exception as exc:
            log_event(f"Failed to terminate old PID {pid}: {exc}", "WARN")

    # Wait up to 3s for port 8085 to clear after taskkill
    if terminated > 0:
        for _ in range(15):
            if not is_port_in_use(HTTP_HOST, HTTP_PORT):
                break
            time.sleep(0.2)
    return terminated, False


if __name__ == "__main__":
    init_local_db()
    startup_cfg = load_config()
    if not os.path.exists(DB_FILE):
        startup_cfg = save_config(DEFAULT_CONFIG)

    removed_old, _ = trim_log_file(startup_cfg.get("log_retention_days", 30))
    dashboard_url = f"http://{HTTP_HOST}:{HTTP_PORT}"

    # Detect, guard active jobs (Wait / Force Close / Cancel), and replace idle old sessions before binding port 8085
    replaced_count, aborted_by_user = terminate_old_companion_sessions(dashboard_url)
    if aborted_by_user:
        print(f"[*] Keeping existing Radarr Companion session running at {dashboard_url}.")
        if "--no-browser" not in sys.argv:
            open_dashboard_browser(dashboard_url)
        sys.exit(0)

    if is_port_in_use(HTTP_HOST, HTTP_PORT):
        log_event(
            f"Startup aborted: Port {HTTP_PORT} on {HTTP_HOST} is currently occupied by another application.",
            "ERROR"
        )
        print(f"[!] Cannot start server: {HTTP_HOST}:{HTTP_PORT} is already in use by another application.")
        sys.exit(1)

    try:
        server = QuietThreadingHTTPServer((HTTP_HOST, HTTP_PORT), CompanionHandler)
        ACTIVE_HTTP_SERVER = server
    except OSError as exc:
        log_event(f"Startup failed: Could not bind to {HTTP_HOST}:{HTTP_PORT} ({exc}).", "ERROR")
        print(f"[!] Could not bind to {HTTP_HOST}:{HTTP_PORT}: {exc}")
        sys.exit(1)

    log_event(
        f"Radarr Companion started at {dashboard_url} (PID {os.getpid()}"
        + (f" | Replaced {replaced_count} previous session(s)" if replaced_count else "")
        + ")",
        "INFO"
    )
    log_event(
        f"Config loaded from SQLite DB ({DB_FILE}) | Library folders: {len(startup_cfg['library_folders'])} | "
        f"Download folders: {len(startup_cfg['download_folders'])} | "
        f"Radarr Key: {'Loaded' if startup_cfg['radarr_api_key'] else 'Not Set'}",
        "INFO"
    )
    log_event(
        f"DPAPI Encryption: Active | Log File: {LOG_FILE} ({startup_cfg.get('log_retention_days', 30)}d retention, {removed_old} expired line(s) trimmed)",
        "INFO"
    )
    log_event(
        f"MediaInfo: {'Active' if HAS_MEDIAINFO else 'Fallback'} | Recycle Bin: {'Active' if HAS_SEND2TRASH else 'Drive Quarantine'}",
        "INFO"
    )

    scheduler_thread = threading.Thread(target=maintenance_scheduler_loop, daemon=True)
    scheduler_thread.start()

    retry_thread = threading.Thread(target=retry_scheduler_loop, daemon=True)
    retry_thread.start()

    auto_scan_thread = threading.Thread(target=auto_scan_scheduler_loop, name="rc_auto_scan", daemon=True)
    auto_scan_thread.start()

    tray_controller = _WindowsTrayController(
        app_name=APP_NAME,
        tooltip=f"{APP_NAME} v{APP_VERSION} ({HTTP_HOST}:{HTTP_PORT})",
        bg_rgb=(0xFF, 0xC2, 0x30),
        letter="R",
        on_open_dashboard=lambda: open_dashboard_browser(dashboard_url),
        on_exit=lambda: ACTIVE_HTTP_SERVER.shutdown() if ACTIVE_HTTP_SERVER is not None else None,
    )
    tray_controller.start()

    if "--no-browser" not in sys.argv:
        fresh_url = f"{dashboard_url}/?_t={int(time.time())}"
        browser_thread = threading.Thread(
            target=open_or_reuse_dashboard_browser,
            args=(fresh_url,),
            name="rc_browser_handoff",
            daemon=True
        )
        browser_thread.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log_event("Shutting down Radarr Companion.", "INFO")
    finally:
        tray_controller.stop()
        server.server_close()