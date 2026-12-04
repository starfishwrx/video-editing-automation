from enum import Enum

from typing import List, Dict, Any
from typing import TypeVar, Optional

class EffectParam:
    name: str
    default_value: float
    min_value: float
    max_value: float

    def __init__(self, name: str, default_value: float, min_value: float, max_value: float):
        self.name = name
        self.default_value = default_value
        self.min_value = min_value
        self.max_value = max_value

class EffectParamInstance(EffectParam):
    index: int
    value: float

    def __init__(self, meta: EffectParam, index: int, value: float):
        super().__init__(meta.name, meta.default_value, meta.min_value, meta.max_value)
        self.index = index
        self.value = value

    def export_json(self) -> Dict[str, Any]:
        return {
            "default_value": self.default_value,
            "max_value": self.max_value,
            "min_value": self.min_value,
            "name": self.name,
            "parameterIndex": self.index,
            "portIndex": 0,
            "value": self.value
        }

class EffectMeta:
    name: str
    is_vip: bool

    resource_id: str
    effect_id: str
    md5: str

    params: List[EffectParam]

    def __init__(self, name: str, is_vip: bool, resource_id: str, effect_id: str, md5: str, params: List[EffectParam] = []):
        self.name = name
        self.is_vip = is_vip
        self.resource_id = resource_id
        self.effect_id = effect_id
        self.md5 = md5
        self.params = params

    def parse_params(self, params: Optional[List[Optional[float]]]) -> List[EffectParamInstance]:
        ret: List[EffectParamInstance] = []

        if params is None: params = []
        for i, param in enumerate(self.params):
            val = param.default_value
            if i < len(params):
                input_v = params[i]
                if input_v is not None:
                    if input_v < 0 or input_v > 100:
                        raise ValueError("Invalid parameter value %f within %s" % (input_v, str(param)))
                    val = param.min_value + (param.max_value - param.min_value) * input_v / 100.0
            ret.append(EffectParamInstance(param, i, val))
        return ret


EffectEnumSubclass = TypeVar("EffectEnumSubclass", bound="EffectEnum")

class EffectEnum(Enum):
    @classmethod
    def from_name(cls: "type[EffectEnumSubclass]", name: str) -> EffectEnumSubclass:
        name = name.lower().replace(" ", "").replace("_", "")
        for effect in cls:
            if effect.name.lower().replace(" ", "").replace("_", "") == name:
                return effect
        raise ValueError(f"Effect named '{name}' not found")

class AnimationMeta:
    title: str
    is_vip: bool
    duration: int

    resource_id: str
    effect_id: str
    md5: str

    def __init__(self, title: str, is_vip: bool, duration: float, resource_id: str, effect_id: str, md5: str):
        self.title = title
        self.is_vip = is_vip
        self.duration = int(round(duration * 1e6))
        self.resource_id = resource_id
        self.effect_id = effect_id
        self.md5 = md5

class MaskMeta:
    name: str

    resource_type: str

    resource_id: str
    effect_id: str
    md5: str

    default_aspect_ratio: float

    def __init__(self, name: str, resource_type: str, resource_id: str, effect_id: str, md5: str, default_aspect_ratio: float):
        self.name = name
        self.resource_type = resource_type
        self.resource_id = resource_id
        self.effect_id = effect_id
        self.md5 = md5

        self.default_aspect_ratio = default_aspect_ratio

class TransitionMeta:
    name: str
    is_vip: bool

    resource_id: str
    effect_id: str
    md5: str

    default_duration: int
    is_overlap: bool

    def __init__(self, name: str, is_vip: bool, resource_id: str, effect_id: str, md5: str, default_duration: float, is_overlap: bool):
        self.name = name
        self.is_vip = is_vip
        self.resource_id = resource_id
        self.effect_id = effect_id
        self.md5 = md5

        self.default_duration = int(round(default_duration * 1e6))
        self.is_overlap = is_overlap
