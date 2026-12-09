import os
import uuid
import pymediainfo

from typing import Optional, Literal
from typing import Dict, Any

class CropSettings:
    upper_left_x: float
    upper_left_y: float
    upper_right_x: float
    upper_right_y: float
    lower_left_x: float
    lower_left_y: float
    lower_right_x: float
    lower_right_y: float

    def __init__(self, *, upper_left_x: float = 0.0, upper_left_y: float = 0.0,
                 upper_right_x: float = 1.0, upper_right_y: float = 0.0,
                 lower_left_x: float = 0.0, lower_left_y: float = 1.0,
                 lower_right_x: float = 1.0, lower_right_y: float = 1.0):
        self.upper_left_x = upper_left_x
        self.upper_left_y = upper_left_y
        self.upper_right_x = upper_right_x
        self.upper_right_y = upper_right_y
        self.lower_left_x = lower_left_x
        self.lower_left_y = lower_left_y
        self.lower_right_x = lower_right_x
        self.lower_right_y = lower_right_y

    def export_json(self) -> Dict[str, Any]:
        return {
            "upper_left_x": self.upper_left_x,
            "upper_left_y": self.upper_left_y,
            "upper_right_x": self.upper_right_x,
            "upper_right_y": self.upper_right_y,
            "lower_left_x": self.lower_left_x,
            "lower_left_y": self.lower_left_y,
            "lower_right_x": self.lower_right_x,
            "lower_right_y": self.lower_right_y
        }

class VideoMaterial:
    material_id: str
    local_material_id: str
    material_name: str
    path: str
    duration: int
    height: int
    width: int
    crop_settings: CropSettings
    material_type: Literal["video", "photo"]

    def __init__(self, path: str, material_name: Optional[str] = None, crop_settings: CropSettings = CropSettings(), duration: Optional[int] = None):
        path = os.path.abspath(path)
        postfix = os.path.splitext(path)[1]
        if not os.path.exists(path):
            raise FileNotFoundError(f"找不到 {path}")

        self.material_name = material_name if material_name else os.path.basename(path)
        self.material_id = uuid.uuid4().hex
        self.path = path
        self.crop_settings = crop_settings
        self.local_material_id = ""

        if not pymediainfo.MediaInfo.can_parse():
            raise ValueError(f"不支持的视频素材类型 '{postfix}'")

        try:
            info: pymediainfo.MediaInfo = \
                pymediainfo.MediaInfo.parse(path, mediainfo_options={"File_TestContinuousFileNames": "0"})  # type: ignore

            if len(info.video_tracks):
                self.material_type = "video"
                parsed_duration = info.video_tracks[0].duration

                if parsed_duration:
                    self.duration = int(float(parsed_duration) * 1e3)
                else:
                    if duration is not None:
                        self.duration = duration
                    else:
                        self.duration = 10 * 1000 * 1000

                track = info.video_tracks[0]
                self.width, self.height = track.width, track.height
                # MediaInfo gives the coded dimensions even when the player rotates the image.
                if float(getattr(track, "rotation", None) or 0) % 180 == 90:
                    self.width, self.height = self.height, self.width

            elif postfix.lower() == ".gif":
                import imageio
                gif = imageio.get_reader(path)

                self.material_type = "video"
                self.duration = int(round(gif.get_meta_data()['duration'] * gif.get_length() * 1e3))
                self.width, self.height = 1920, 1080
                if len(info.image_tracks):
                     self.width, self.height = info.image_tracks[0].width, info.image_tracks[0].height
                gif.close()

            elif len(info.image_tracks):
                self.material_type = "photo"
                self.duration = 10800000000
                self.width, self.height = info.image_tracks[0].width, info.image_tracks[0].height
            else:
                if duration is not None:
                    self.material_type = "video"
                    self.duration = duration
                    self.width, self.height = 1920, 1080
                else:
                    raise ValueError(f"输入的素材文件 {path} 没有视频轨道或图片轨道")

        except Exception as e:
            if duration is not None:
                 self.material_type = "video"
                 self.duration = duration
                 self.width, self.height = 1920, 1080
            else:
                raise e

    def export_json(self) -> Dict[str, Any]:
        video_material_json = {
            "audio_fade": None,
            "category_id": "",
            "category_name": "local",
            "check_flag": 63487,
            "crop": self.crop_settings.export_json(),
            "crop_ratio": "free",
            "crop_scale": 1.0,
            "duration": self.duration,
            "height": self.height,
            "id": self.material_id,
            "local_material_id": self.local_material_id,
            "material_id": self.material_id,
            "material_name": self.material_name,
            "media_path": "",
            "path": self.path,
            "type": self.material_type,
            "video_algorithm": {
                "algorithms": [],
                "complement_frame_config": None,
                "deflicker": None,
                "gameplay_configs": [],
                "motion_blur_config": None,
                "noise_reduction": None,
                "path": "",
                "quality_enhance": None,
                "time_range": None
            },
            "source_platform": 0,
            "team_id": "",
            "width": self.width
        }
        return video_material_json

class AudioMaterial:
    material_id: str
    material_name: str
    path: str

    duration: int

    def __init__(self, path: str, material_name: Optional[str] = None):
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise FileNotFoundError(f"找不到 {path}")

        self.material_name = material_name if material_name else os.path.basename(path)
        self.material_id = uuid.uuid4().hex
        self.path = path

        if not pymediainfo.MediaInfo.can_parse():
            raise ValueError("不支持的音频素材类型 %s" % os.path.splitext(path)[1])
        info: pymediainfo.MediaInfo = pymediainfo.MediaInfo.parse(path)  # type: ignore
        if len(info.video_tracks):
            raise ValueError("音频素材不应包含视频轨道")
        if not len(info.audio_tracks):
            raise ValueError(f"给定的素材文件 {path} 没有音频轨道")
        self.duration = int(info.audio_tracks[0].duration * 1e3)  # type: ignore

    def export_json(self) -> Dict[str, Any]:
        return {
            "app_id": 0,
            "category_id": "",
            "category_name": "local",
            "check_flag": 3,
            "copyright_limit_type": "none",
            "duration": self.duration,
            "effect_id": "",
            "formula_id": "",
            "id": self.material_id,
            "local_material_id": self.material_id,
            "music_id": self.material_id,
            "name": self.material_name,
            "path": self.path,
            "source_platform": 0,
            "type": "extract_music",
            "wave_points": []
        }
