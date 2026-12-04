from typing import Union, Optional, List

from .time_util import Timerange
from .segment import BaseSegment
from .video_segment import VideoEffect, Filter

from .metadata import VideoSceneEffectType, VideoCharacterEffectType, FilterType

class EffectSegment(BaseSegment):
    effect_inst: VideoEffect

    def __init__(self, effect_type: Union[VideoSceneEffectType, VideoCharacterEffectType],
                 target_timerange: Timerange, params: Optional[List[Optional[float]]] = None):
        self.effect_inst = VideoEffect(effect_type, params, apply_target_type=2)
        super().__init__(self.effect_inst.global_id, target_timerange)

class FilterSegment(BaseSegment):
    material: Filter

    def __init__(self, meta: FilterType, target_timerange: Timerange, intensity: float):
        self.material = Filter(meta.value, intensity)
        super().__init__(self.material.global_id, target_timerange)
