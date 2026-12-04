import json
import uuid
from copy import deepcopy

from typing import Dict, Tuple, Any, List
from typing import Union, Optional, Literal

from .time_util import Timerange, tim
from .segment import ClipSettings, VisualSegment
from .animation import SegmentAnimations, Text_animation

from .metadata import FontType, EffectMeta
from .metadata import TextIntro, TextOutro, TextLoopAnim

class TextStyle:
    size: float

    bold: bool
    italic: bool
    underline: bool

    color: Tuple[float, float, float]
    alpha: float

    align: Literal[0, 1, 2]
    vertical: bool

    letter_spacing: int
    line_spacing: int

    auto_wrapping: bool
    max_line_width: float

    def __init__(self, *, size: float = 8.0, bold: bool = False, italic: bool = False, underline: bool = False,
                 color: Tuple[float, float, float] = (1.0, 1.0, 1.0), alpha: float = 1.0,
                 align: Literal[0, 1, 2] = 0, vertical: bool = False,
                 letter_spacing: int = 0, line_spacing: int = 0,
                 auto_wrapping: bool = False, max_line_width: float = 0.82):
        self.size = size
        self.bold = bold
        self.italic = italic
        self.underline = underline

        self.color = color
        self.alpha = alpha

        self.align = align
        self.vertical = vertical

        self.letter_spacing = letter_spacing
        self.line_spacing = line_spacing

        self.auto_wrapping = auto_wrapping
        self.max_line_width = max_line_width

class TextBorder:
    alpha: float
    color: Tuple[float, float, float]
    width: float

    def __init__(self, *, alpha: float = 1.0, color: Tuple[float, float, float] = (0.0, 0.0, 0.0), width: float = 40.0):
        self.alpha = alpha
        self.color = color
        self.width = width / 100.0 * 0.2

    def export_json(self) -> Dict[str, Any]:
        return {
            "content": {
                "solid": {
                    "alpha": self.alpha,
                    "color": list(self.color),
                }
            },
            "width": self.width
        }

class TextBackground:
    style: Literal[1, 2]

    alpha: float
    color: str
    round_radius: float
    height: float
    width: float
    horizontal_offset: float
    vertical_offset: float

    def __init__(self, *, color: str, style: Literal[1, 2] = 1, alpha: float = 1.0, round_radius: float = 0.0,
                 height: float = 0.14, width: float = 0.14,
                 horizontal_offset: float = 0.5, vertical_offset: float = 0.5):
        self.style = style

        self.alpha = alpha
        self.color = color
        self.round_radius = round_radius
        self.height = height
        self.width = width
        self.horizontal_offset = horizontal_offset * 2 - 1
        self.vertical_offset = vertical_offset * 2 - 1

    def export_json(self) -> Dict[str, Any]:
        return {
            "background_style": self.style,
            "background_color": self.color,
            "background_alpha": self.alpha,
            "background_round_radius": self.round_radius,
            "background_height": self.height,
            "background_width": self.width,
            "background_horizontal_offset": self.horizontal_offset,
            "background_vertical_offset": self.vertical_offset,
        }

class TextBubble:
    global_id: str

    effect_id: str
    resource_id: str

    def __init__(self, effect_id: str, resource_id: str):
        self.global_id = uuid.uuid4().hex
        self.effect_id = effect_id
        self.resource_id = resource_id

    def export_json(self) -> Dict[str, Any]:
        return {
            "apply_target_type": 0,
            "effect_id": self.effect_id,
            "id": self.global_id,
            "resource_id": self.resource_id,
            "type": "text_shape",
            "value": 1.0,
        }

class TextEffect(TextBubble):
    def export_json(self) -> Dict[str, Any]:
        ret = super().export_json()
        ret["type"] = "text_effect"
        ret["source_platform"] = 1
        return ret

class TextShadow:
    alpha: float
    color: Tuple[float, float, float]
    diffuse: float
    distance: float
    angle: float

    def __init__(self, *, alpha: float = 1.0, color: Tuple[float, float, float] = (0.0, 0.0, 0.0),
                 diffuse: float = 15.0, distance: float = 5.0, angle: float = -45.0):
        self.alpha = alpha
        self.color = color
        self.diffuse = diffuse
        self.distance = distance
        self.angle = angle

    def export_json(self) -> Dict[str, Any]:
        return {
            "diffuse": self.diffuse / 100.0 / 6,
            "alpha": self.alpha,
            "distance": self.distance,
            "content": {
                "solid": {
                    "color": list(self.color),
                }
            },
            "angle": self.angle
        }

class RichTextSpan:
    start: int
    end: int

    color: Optional[Tuple[float, float, float]]
    size: Optional[float]
    bold: Optional[bool]
    italic: Optional[bool]
    underline: Optional[bool]

    def __init__(self, start: int, end: int, style: Optional[TextStyle] = None, *,
                 color: Optional[Tuple[float, float, float]] = None,
                 size: Optional[float] = None,
                 bold: Optional[bool] = None,
                 italic: Optional[bool] = None,
                 underline: Optional[bool] = None):
        self.start = start
        self.end = end

        if style:
            self.color = style.color
            self.size = style.size
            self.bold = style.bold
            self.italic = style.italic
            self.underline = style.underline
        else:
            self.color = color
            self.size = size
            self.bold = bold
            self.italic = italic
            self.underline = underline

        if color is not None: self.color = color
        if size is not None: self.size = size
        if bold is not None: self.bold = bold
        if italic is not None: self.italic = italic
        if underline is not None: self.underline = underline

    def apply_to_style(self, base_style: Dict[str, Any]) -> Dict[str, Any]:
        new_style = deepcopy(base_style)
        new_style["range"] = [self.start, self.end]
        if self.color is not None:
            new_style["fill"]["content"]["solid"]["color"] = list(self.color)
        if self.size is not None:
            new_style["size"] = self.size
        if self.bold is not None:
            new_style["bold"] = self.bold
        if self.italic is not None:
            new_style["italic"] = self.italic
        if self.underline is not None:
            new_style["underline"] = self.underline
        return new_style

class TextSegment(VisualSegment):
    text: str
    font: Optional[EffectMeta]
    style: TextStyle

    border: Optional[TextBorder]
    background: Optional[TextBackground]
    shadow: Optional[TextShadow]

    bubble: Optional[TextBubble]
    effect: Optional[TextEffect]

    def __init__(self, text: str, timerange: Timerange, *,
                 font: Optional[FontType] = None,
                 style: Optional[TextStyle] = None, clip_settings: Optional[ClipSettings] = None,
                 border: Optional[TextBorder] = None, background: Optional[TextBackground] = None,
                 shadow: Optional[TextShadow] = None,
                 rich_spans: Optional[List[RichTextSpan]] = None):
        super().__init__(uuid.uuid4().hex, None, timerange, 1.0, 1.0, False, clip_settings=clip_settings)

        self.text = text
        self.font = font.value if font else None
        self.style = style or TextStyle()
        self.rich_spans = rich_spans or []
        self.border = border
        self.background = background
        self.shadow = shadow

        self.bubble = None
        self.effect = None

    @classmethod
    def create_from_template(cls, text: str, timerange: Timerange, template: "TextSegment") -> "TextSegment":
        new_segment = cls(text, timerange, style=deepcopy(template.style), clip_settings=deepcopy(template.clip_settings),
                          border=deepcopy(template.border), background=deepcopy(template.background),
                          shadow=deepcopy(template.shadow))
        new_segment.font = deepcopy(template.font)

        if template.animations_instance:
            new_segment.animations_instance = deepcopy(template.animations_instance)
            new_segment.animations_instance.animation_id = uuid.uuid4().hex
            new_segment.extra_material_refs.append(new_segment.animations_instance.animation_id)
        if template.bubble:
            new_segment.add_bubble(template.bubble.effect_id, template.bubble.resource_id)
        if template.effect:
            new_segment.add_effect(template.effect.effect_id)

        return new_segment

    def add_animation(self, animation_type: Union[TextIntro, TextOutro, TextLoopAnim],
                      duration: Union[str, float, None] = None) -> "TextSegment":
        if duration is None:
            duration = animation_type.value.duration
        duration = min(tim(duration), self.target_timerange.duration)

        if isinstance(animation_type, TextIntro):
            start = 0
        elif isinstance(animation_type, TextOutro):
            start = self.target_timerange.duration - duration
        elif isinstance(animation_type, TextLoopAnim):
            intro_trange = self.animations_instance and self.animations_instance.get_animation_trange("in")
            outro_trange = self.animations_instance and self.animations_instance.get_animation_trange("out")
            start = intro_trange.start if intro_trange else 0
            duration = self.target_timerange.duration - start - (outro_trange.duration if outro_trange else 0)
        else:
            raise TypeError("Invalid animation type %s" % type(animation_type))

        if self.animations_instance is None:
            self.animations_instance = SegmentAnimations()
            self.extra_material_refs.append(self.animations_instance.animation_id)

        self.animations_instance.add_animation(Text_animation(animation_type, start, duration))

        return self

    def add_bubble(self, effect_id: str, resource_id: str) -> "TextSegment":
        self.bubble = TextBubble(effect_id, resource_id)
        self.extra_material_refs.append(self.bubble.global_id)
        return self

    def add_effect(self, effect_id: str) -> "TextSegment":
        self.effect = TextEffect(effect_id, effect_id)
        self.extra_material_refs.append(self.effect.global_id)
        return self

    def export_material(self) -> Dict[str, Any]:
        check_flag: int = 7
        if self.border:
            check_flag |= 8
        if self.background:
            check_flag |= 16
        if self.shadow:
            check_flag |= 32

        base_style = {
            "fill": {
                "alpha": 1.0,
                "content": {
                    "render_type": "solid",
                    "solid": {
                        "alpha": 1.0,
                        "color": list(self.style.color)
                    }
                }
            },
            "range": [0, len(self.text)],
            "size": self.style.size,
            "bold": self.style.bold,
            "italic": self.style.italic,
            "underline": self.style.underline,
            "strokes": [self.border.export_json()] if self.border else []
        }

        if self.rich_spans:
            styles = [span.apply_to_style(base_style) for span in self.rich_spans]
        else:
            styles = [base_style]

        content_json = {
            "styles": styles,
            "text": self.text
        }
        if self.font:
            content_json["styles"][0]["font"] = {
                "id": self.font.resource_id,
                "path": "D:"
            }
        if self.effect:
            content_json["styles"][0]["effectStyle"] = {
                "id": self.effect.effect_id,
                "path": "C:"
            }
        if self.shadow:
            content_json["styles"][0]["shadows"] = [self.shadow.export_json()]

        ret = {
            "id": self.material_id,
            "content": json.dumps(content_json, ensure_ascii=False),

            "typesetting": int(self.style.vertical),
            "alignment": self.style.align,
            "letter_spacing": self.style.letter_spacing * 0.05,
            "line_spacing": 0.02 + self.style.line_spacing * 0.05,

            "line_feed": 1,
            "line_max_width": self.style.max_line_width,
            "force_apply_line_max_width": False,

            "check_flag": check_flag,

            "type": "subtitle" if self.style.auto_wrapping else "text",

            "global_alpha": self.style.alpha,

        }

        if self.background:
            ret.update(self.background.export_json())

        return ret
