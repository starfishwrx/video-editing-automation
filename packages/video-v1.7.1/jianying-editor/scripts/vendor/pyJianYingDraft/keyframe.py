import uuid

from enum import Enum
from typing import Dict, List, Any, Tuple, Optional

class Keyframe:
    kf_id: str
    time_offset: int
    values: List[float]
    curve_type: str
    left_control: Tuple[float, float]
    right_control: Tuple[float, float]

    EASE_IN = {"curve_type": "Bezier", "left_control": (0.42, 0.0), "right_control": (1.0, 1.0)}
    EASE_OUT = {"curve_type": "Bezier", "left_control": (0.0, 0.0), "right_control": (0.58, 1.0)}
    EASE_IN_OUT = {"curve_type": "Bezier", "left_control": (0.42, 0.0), "right_control": (0.58, 1.0)}

    def __init__(self, time_offset: int, value: float, *,
                 curve_type: str = "Line",
                 left_control: Tuple[float, float] = (0.0, 0.0),
                 right_control: Tuple[float, float] = (0.0, 0.0)):
        if isinstance(curve_type, dict):
            pass

        self.kf_id = uuid.uuid4().hex

        self.time_offset = time_offset
        self.values = [value]
        self.curve_type = curve_type
        self.left_control = left_control
        self.right_control = right_control

    def export_json(self) -> Dict[str, Any]:
        return {
            "curveType": self.curve_type,
            "graphID": "",
            "left_control": {"x": self.left_control[0], "y": self.left_control[1]},
            "right_control": {"x": self.right_control[0], "y": self.right_control[1]},
            "id": self.kf_id,
            "time_offset": self.time_offset,
            "values": self.values
        }

class KeyframeProperty(Enum):
    position_x = "KFTypePositionX"
    position_y = "KFTypePositionY"
    rotation = "KFTypeRotation"

    scale_x = "KFTypeScaleX"
    scale_y = "KFTypeScaleY"
    uniform_scale = "UNIFORM_SCALE"

    alpha = "KFTypeAlpha"
    saturation = "KFTypeSaturation"
    contrast = "KFTypeContrast"
    brightness = "KFTypeBrightness"

    volume = "KFTypeVolume"

class KeyframeList:
    list_id: str
    keyframe_property: KeyframeProperty
    keyframes: List[Keyframe]

    def __init__(self, keyframe_property: KeyframeProperty):
        self.list_id = uuid.uuid4().hex

        self.keyframe_property = keyframe_property
        self.keyframes = []

    def add_keyframe(self, time_offset: int, value: float, *,
                     curve_type: str = "Line",
                     left_control: Tuple[float, float] = (0.0, 0.0),
                     right_control: Tuple[float, float] = (0.0, 0.0)):
        keyframe = Keyframe(time_offset, value,
                            curve_type=curve_type,
                            left_control=left_control,
                            right_control=right_control)
        self.keyframes.append(keyframe)
        self.keyframes.sort(key=lambda x: x.time_offset)

    def export_json(self) -> Dict[str, Any]:
        return {
            "id": self.list_id,
            "keyframe_list": [kf.export_json() for kf in self.keyframes],
            "material_id": "",
            "property_type": self.keyframe_property.value
        }
