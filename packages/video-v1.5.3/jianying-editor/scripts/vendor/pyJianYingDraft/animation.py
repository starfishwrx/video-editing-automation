import uuid

from typing import Union, Optional
from typing import Literal, Dict, List, Any

from .time_util import Timerange

from .metadata import AnimationMeta
from .metadata import IntroType, OutroType, GroupAnimationType
from .metadata import TextIntro, TextOutro, TextLoopAnim

class Animation:
    name: str
    effect_id: str
    animation_type: str
    resource_id: str

    start: int
    duration: int

    is_video_animation: bool

    def __init__(self, animation_meta: AnimationMeta, start: int, duration: int):
        self.name = animation_meta.title
        self.effect_id = animation_meta.effect_id
        self.resource_id = animation_meta.resource_id

        self.start = start
        self.duration = duration

    def export_json(self) -> Dict[str, Any]:
        return {
            "anim_adjust_params": None,
            "platform": "all",
            "panel": "video" if self.is_video_animation else "",
            "material_type": "video" if self.is_video_animation else "sticker",

            "name": self.name,
            "id": self.effect_id,
            "type": self.animation_type,
            "resource_id": self.resource_id,

            "start": self.start,
            "duration": self.duration,
        }

class VideoAnimation(Animation):
    animation_type: Literal["in", "out", "group"]

    def __init__(self, animation_type: Union[IntroType, OutroType, GroupAnimationType],
                 start: int, duration: int):
        super().__init__(animation_type.value, start, duration)

        if isinstance(animation_type, IntroType):
            self.animation_type = "in"
        elif isinstance(animation_type, OutroType):
            self.animation_type = "out"
        elif isinstance(animation_type, GroupAnimationType):
            self.animation_type = "group"

        self.is_video_animation = True

class Text_animation(Animation):
    animation_type: Literal["in", "out", "loop"]

    def __init__(self, animation_type: Union[TextIntro, TextOutro, TextLoopAnim],
                 start: int, duration: int):
        super().__init__(animation_type.value, start, duration)

        if isinstance(animation_type, TextIntro):
            self.animation_type = "in"
        elif isinstance(animation_type, TextOutro):
            self.animation_type = "out"
        elif isinstance(animation_type, TextLoopAnim):
            self.animation_type = "loop"

        self.is_video_animation = False

class SegmentAnimations:
    animation_id: str

    animations: List[Animation]

    def __init__(self):
        self.animation_id = uuid.uuid4().hex
        self.animations = []

    def get_animation_trange(self, animation_type: Literal["in", "out", "group", "loop"]) -> Optional[Timerange]:
        for animation in self.animations:
            if animation.animation_type == animation_type:
                return Timerange(animation.start, animation.duration)
        return None

    def add_animation(self, animation: Union[VideoAnimation, Text_animation]) -> None:
        if animation.animation_type in [ani.animation_type for ani in self.animations]:
            raise ValueError(f"当前片段已存在类型为 '{animation.animation_type}' 的动画")

        if isinstance(animation, VideoAnimation):
            if any(ani.animation_type == "group" for ani in self.animations):
                raise ValueError("当前片段已存在组合动画, 此时不能添加其它动画")
            if animation.animation_type == "group" and len(self.animations) > 0:
                raise ValueError("当前片段已存在动画时, 不能添加组合动画")
        elif isinstance(animation, Text_animation):
            if any(ani.animation_type == "loop" for ani in self.animations):
                raise ValueError("当前片段已存在循环动画, 若希望同时使用循环动画和入出场动画, 请先添加出入场动画再添加循环动画")

        self.animations.append(animation)

    def export_json(self) -> Dict[str, Any]:
        return {
            "id": self.animation_id,
            "type": "sticker_animation",
            "multi_language_current": "none",
            "animations": [animation.export_json() for animation in self.animations]
        }
