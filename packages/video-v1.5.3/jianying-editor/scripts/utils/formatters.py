import difflib
import functools
import os
import re
import subprocess
from typing import Dict, List, Optional, Union

DRAFT_CONTENT_FILENAMES = ("draft_info.json", "draft_content.json")


def find_draft_content_path(draft_path: str) -> Optional[str]:
    for filename in DRAFT_CONTENT_FILENAMES:
        content_path = os.path.join(draft_path, filename)
        if os.path.exists(content_path):
            return content_path
    return None


def get_default_drafts_root() -> str:
    import sys as _sys

    for key in ("JY_DRAFTS_ROOT", "JY_PROJECTS_ROOT"):
        configured = os.getenv(key, "").strip()
        if configured:
            return configured

    candidates = []

    if _sys.platform == "darwin":
        home = os.path.expanduser("~")
        candidates.extend(
            [
                os.path.join(home, "Movies", "JianyingPro Drafts"),
                os.path.join(
                    home, "Movies", "JianyingPro", "User Data", "Projects", "com.lveditor.draft"
                ),
                os.path.join(
                    home,
                    "Library",
                    "Containers",
                    "com.lemon.lvpro",
                    "Data",
                    "Library",
                    "Application Support",
                    "JianyingPro",
                    "User Data",
                    "Projects",
                    "com.lveditor.draft",
                ),
                os.path.join(
                    home,
                    "Library",
                    "Application Support",
                    "JianyingPro",
                    "User Data",
                    "Projects",
                    "com.lveditor.draft",
                ),
            ]
        )
        fallback = os.path.join(home, "Movies", "JianyingPro Drafts")
    else:
        try:
            query = subprocess.run(
                ["reg", "query", r"HKCU\Software\Bytedance\JianyingPro\GlobalSettings\History",
                 "/v", "currentCustomDraftPath"],
                capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace",
            )
            for line in (query.stdout or "").splitlines():
                if "REG_SZ" in line:
                    custom = line.split("REG_SZ", 1)[1].strip()
                    if custom and os.path.exists(custom):
                        return custom
        except (OSError, subprocess.SubprocessError):
            pass
        local_app_data = os.environ.get("LOCALAPPDATA")
        user_profile = os.environ.get("USERPROFILE")

        if local_app_data:
            candidates.extend(
                [
                    os.path.join(
                        local_app_data, "JianyingPro", "User Data", "Projects", "com.lveditor.draft"
                    ),
                    os.path.join(
                        local_app_data, "CapCut", "User Data", "Projects", "com.lveditor.draft"
                    ),
                ]
            )

        if user_profile:
            candidates.append(
                os.path.join(
                    user_profile,
                    "AppData",
                    "Local",
                    "JianyingPro",
                    "User Data",
                    "Projects",
                    "com.lveditor.draft",
                )
            )

        fallback = os.path.join(
            "C:",
            os.sep,
            "Users",
            "Administrator",
            "AppData",
            "Local",
            "JianyingPro",
            "User Data",
            "Projects",
            "com.lveditor.draft",
        )

    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0] if candidates else fallback


def get_all_drafts(root_path: str = None) -> List[Dict]:
    root = root_path or get_default_drafts_root()
    drafts = []
    if not os.path.exists(root):
        return []

    for item in os.listdir(root):
        path = os.path.join(root, item)
        if os.path.isdir(path):
            if find_draft_content_path(path) or os.path.exists(
                os.path.join(path, "draft_meta_info.json")
            ):
                drafts.append({"name": item, "mtime": os.path.getmtime(path), "path": path})
    return sorted(drafts, key=lambda x: x["mtime"], reverse=True)


try:
    from pyJianYingDraft import tim
except ImportError:

    def tim(v):
        if isinstance(v, (int, float)):
            return int(v * 1000000)
        return 0


def safe_tim(inp: Union[str, int, float]) -> int:
    if isinstance(inp, int):
        return int(inp)
    if isinstance(inp, float):
        return int(inp * 1000000)

    if isinstance(inp, str) and ":" in inp:
        try:
            parts = inp.split(":")
            if len(parts) == 3:
                h, m, s = map(float, parts)
                return int((h * 3600 + m * 60 + s) * 1000000)
            elif len(parts) == 2:
                m, s = map(float, parts)
                return int((m * 60 + s) * 1000000)
        except Exception:
            pass
    if isinstance(inp, str):
        s = inp.strip()
        unit_pattern = re.compile(r"\s*(\d+(?:\.\d+)?)(ms|us|h|m|s)\s*", re.IGNORECASE)
        pos = 0
        total_us = 0.0
        unit_scale = {
            "h": 3600 * 1000000,
            "m": 60 * 1000000,
            "s": 1000000,
            "ms": 1000,
            "us": 1,
        }
        matches = list(unit_pattern.finditer(s))
        if matches:
            for match in matches:
                if match.start() != pos:
                    break
                value = float(match.group(1))
                unit = match.group(2).lower()
                total_us += value * unit_scale[unit]
                pos = match.end()
            if pos == len(s):
                return int(total_us)
        if s.replace(".", "", 1).isdigit():
            return int(float(s) * 1000000)
    return tim(inp)


def format_srt_time(us: int) -> str:
    ms = (us // 1000) % 1000
    s = (us // 1000000) % 60
    m = (us // 60000000) % 60
    h = us // 3600000000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"




@functools.lru_cache(maxsize=128)
def get_duration_ffprobe_cached(file_path: str) -> float:
    file_path = os.path.abspath(file_path)
    if not os.path.exists(file_path):
        return 0.0
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                file_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
        )
        return float(result.stdout.strip())
    except Exception as e:
        print(f"⚠️ ffprobe failed for {os.path.basename(file_path)}: {e}")
        return 0.0


def resolve_enum_with_synonyms(enum_cls, name: str, synonyms_dict: dict):
    if not name:
        return None

    if hasattr(enum_cls, name):
        return getattr(enum_cls, name)

    name_lower = name.lower()
    mapping = {k.lower(): k for k in enum_cls.__members__.keys()}

    if name_lower in mapping:
        real_key = mapping[name_lower]
        return getattr(enum_cls, real_key)

    for key, synonyms in synonyms_dict.items():
        if name_lower == key.lower():
            for candidate in synonyms:
                if candidate in mapping:
                    real_key = mapping[candidate]
                    print(f"ℹ️ Map EN->CN: '{name}' -> '{real_key}'")
                    return getattr(enum_cls, real_key)

        if key.lower() in mapping:
            for syn in synonyms:
                if syn in name_lower or name_lower in syn:
                    real_key = mapping[key.lower()]
                    print(f"ℹ️ Synonym Match: '{name}' -> '{real_key}'")
                    return getattr(enum_cls, real_key)

    matches = difflib.get_close_matches(name, enum_cls.__members__.keys(), n=1, cutoff=0.6)
    if matches:
        print(f"ℹ️ Fuzzy Match: '{name}' -> '{matches[0]}'")
        return getattr(enum_cls, matches[0])
    return None
