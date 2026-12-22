from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sys
from pathlib import Path

from .platform_env import jianying_installation_report


PROFILE_VERSION = 1
CRITICAL_MEMORY_LIMIT = 256 * 1024 * 1024


def _memory_bytes() -> tuple[int, int]:
    if sys.platform.startswith("win"):
        try:
            import ctypes

            class MemoryStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
            return int(status.ullTotalPhys), int(status.ullAvailPhys)
        except Exception:
            return 0, 0
    try:
        page = os.sysconf("SC_PAGE_SIZE")
        return int(page * os.sysconf("SC_PHYS_PAGES")), int(page * os.sysconf("SC_AVPHYS_PAGES"))
    except (AttributeError, OSError, ValueError):
        return 0, 0


def host_fingerprint(storage_path: Path | None = None) -> dict:
    total_memory, available_memory = _memory_bytes()
    install = jianying_installation_report()
    root = Path(storage_path or Path.home()).resolve()
    disk = shutil.disk_usage(root)
    stable = {
        "platform": sys.platform,
        "machine": platform.machine(),
        "cpu": platform.processor() or os.environ.get("PROCESSOR_IDENTIFIER", "unknown"),
        "cpu_count": os.cpu_count() or 0,
        "memory_total_bytes": total_memory,
        "jianying_version": install.get("version"),
        "jianying_executable": install.get("executable"),
        "storage_anchor": str(root.anchor or root),
    }
    stable_hash = hashlib.sha256(json.dumps(stable, sort_keys=True).encode("utf-8")).hexdigest()
    return {**stable, "fingerprint": stable_hash, "memory_available_bytes": available_memory,
            "disk_free_bytes": disk.free, "disk_total_bytes": disk.total}


def default_profile_path() -> Path:
    override = os.environ.get("JY_CAPACITY_PROFILE", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        return base / "Doubao" / "jianying-orchestrator" / "host_capacity.json"
    return Path.home() / ".doubao-jianying" / "host_capacity.json"


def load_profile(path: Path | None = None) -> dict | None:
    target = Path(path or default_profile_path())
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def profile_state(profile: dict | None, *, storage_path: Path) -> tuple[str, dict]:
    current = host_fingerprint(storage_path)
    if current["memory_available_bytes"] and current["memory_available_bytes"] < CRITICAL_MEMORY_LIMIT:
        return "resource_pressure", current
    if not profile:
        return "missing", current
    saved = profile.get("host", {})
    if profile.get("schema") != PROFILE_VERSION or saved.get("fingerprint") != current["fingerprint"]:
        return "stale", current
    saved_free = int(saved.get("disk_free_bytes", 0) or 0)
    current_free = int(current.get("disk_free_bytes", 0) or 0)
    if saved_free and current_free < min(saved_free * 0.6, saved_free - 5 * 1024 ** 3):
        return "stale", current
    return "ready", current
