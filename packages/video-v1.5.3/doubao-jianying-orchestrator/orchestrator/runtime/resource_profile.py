from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace

from .platform_env import is_jianying_running


@dataclass(frozen=True)
class ResourceProfile:
    name: str
    analysis_workers: int
    tts_concurrency: int
    staging_workers: int
    process_priority: str


PROFILES = {
    "performance": ResourceProfile("performance", 2, 3, 2, "normal"),
    "background_friendly": ResourceProfile("background_friendly", 1, 1, 1, "below_normal"),
    "gpu_balanced": ResourceProfile("gpu_balanced", 2, 2, 1, "below_normal"),
}

FRIENDLY_PROFILES = frozenset({"background_friendly", "gpu_balanced"})


def gpu_decode_available() -> bool:
    if os.environ.get("JY_GPU_DISABLE", "").strip() == "1":
        return False
    try:
        from .platform_env import find_ffmpeg
        from ..media.video_decode import gpu_decode_args
        ffmpeg, _ = find_ffmpeg()
        if not ffmpeg:
            return False
        return bool(gpu_decode_args(str(ffmpeg)))
    except Exception:
        return False


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(1, int(raw)) if raw else default
    except ValueError:
        return default


def choose_profile(manifest: dict) -> ResourceProfile:
    requested = os.environ.get("JY_EXECUTION_PROFILE", "").strip().lower()
    if requested not in PROFILES:
        requested = str((manifest or {}).get("execution_profile", "")).strip().lower()
    gpu = None
    if requested not in PROFILES:
        if is_jianying_running():
            gpu = gpu_decode_available()
            requested = "gpu_balanced" if gpu else "background_friendly"
        else:
            requested = "performance"
    profile = PROFILES[requested]
    changes: dict = {"tts_concurrency": _env_int("JY_TTS_CONCURRENCY", 3)}
    if requested != "background_friendly":
        if gpu is None:
            gpu = gpu_decode_available()
        if gpu:
            changes["analysis_workers"] = _env_int("JY_ANALYSIS_WORKERS", 4)
    return replace(profile, **changes)


def apply_process_priority(profile: ResourceProfile) -> bool:
    if profile.process_priority != "below_normal":
        return False
    try:
        if sys.platform.startswith("win"):
            import psutil  # type: ignore
            psutil.Process(os.getpid()).nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            return True
        if hasattr(os, "nice"):
            os.nice(5)
            return True
    except Exception:
        return False
    return False
