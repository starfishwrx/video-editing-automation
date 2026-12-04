from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

@dataclass
class Clip:
    video: str
    source_start: float
    duration: float
    text: str = ""
    claim_text: str = ""
    temporary_shot_id: Optional[str] = None
    audio: Optional[str] = None
    audio_mode: str = "tts"
    voice: Any = None
    visual_requirements: Any = None
    evidence_tags: Any = None
    visual_tags: Any = None
    evidence_intervals: Any = None
    rationale: str = ""
    action_complete: Optional[bool] = None
    head_waste: float = 0.0
    tail_waste: float = 0.0
    transition: Optional[dict] = None
    stability: Optional[dict] = None
    tts_path: Optional[str] = None
    start_us: int = 0
    degraded: bool = False
    visual_missing: bool = False
    visual_missing_note: str = ""
    source_end: float = 0.0
    audio_duration_us: int = 0
    timing_certainty: str = ""
    video_speed: float = 1.0
    window_solution: Any = None
    solved_window: Any = None
    window_reason: str = ""
    visual_role: str = ""
    time_sensitive: bool = False
    speed_range_override: Any = None
    preferred_speed: float = 1.0
    playback_observation: Any = None
    continuity_group: Any = None
    guard_override: Any = None
    transition_in_handle_us: int = 0
    transition_out_handle_us: int = 0
    parent_index: int = -1
    raw_index: int = -1
    span_index: int = 0
    span_total: int = 1
    audio_clip_index: int = -1
    audio_clip_start_us: int = 0
    track_name: str = "Video_BRoll"
    video_duration: float = 0.0
    stable_start: Optional[float] = None
    runtime_audio_us: int = 0
    multi_shot: bool = False
