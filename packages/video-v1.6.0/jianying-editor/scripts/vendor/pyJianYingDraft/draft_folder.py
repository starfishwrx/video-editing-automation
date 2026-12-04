import os
import shutil
import json
import tempfile
import time
import uuid

from typing import List

from . import assets
from .script_file import ScriptFile

class DraftFolder:
    folder_path: str

    def __init__(self, folder_path: str):
        self.folder_path = folder_path

        if not os.path.exists(self.folder_path):
            raise FileNotFoundError(f"根文件夹 {self.folder_path} 不存在")

    def list_drafts(self) -> List[str]:
        return [f for f in os.listdir(self.folder_path) if os.path.isdir(os.path.join(self.folder_path, f))]

    def has_draft(self, draft_name: str) -> bool:
        return draft_name in self.list_drafts()

    def remove(self, draft_name: str) -> None:
        draft_path = os.path.join(self.folder_path, draft_name)
        if not os.path.exists(draft_path):
            raise FileNotFoundError(f"草稿文件夹 {draft_name} 不存在")

        shutil.rmtree(draft_path)

    def create_draft(self, draft_name: str, width: int, height: int, fps: int = 30, *,
                     maintrack_adsorb: bool = True,
                     allow_replace: bool = False) -> ScriptFile:
        draft_path = os.path.join(self.folder_path, draft_name)
        if os.path.exists(draft_path):
            if not allow_replace:
                raise FileExistsError(f"草稿文件夹 {draft_name} 已存在且不允许覆盖")
            shutil.rmtree(draft_path)

        temp_path = tempfile.mkdtemp(prefix=f".{draft_name}.", dir=self.folder_path)
        try:
            script_file = ScriptFile(width, height, fps, maintrack_adsorb)
            draft_id = str(uuid.uuid4()).upper()
            script_file.content["id"] = draft_id
            script_file.content["name"] = draft_name
            now_ms = int(time.time() * 1000)
            script_file.content["create_time"] = now_ms
            script_file.content["update_time"] = now_ms

            shutil.copy(assets.get_asset_path("DRAFT_SETTINGS_TEMPLATE"), os.path.join(temp_path, "draft_settings"))
            shutil.copy(assets.get_asset_path("KEY_VALUE_TEMPLATE"), os.path.join(temp_path, "key_value.json"))

            with open(assets.get_asset_path("DRAFT_META_TEMPLATE"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            meta.update({
                "draft_id": draft_id,
                "draft_name": draft_name,
                "draft_fold_path": os.path.abspath(draft_path),
                "draft_root_path": os.path.abspath(self.folder_path),
                "draft_json_file": os.path.abspath(os.path.join(draft_path, "draft_info.json")),
                "tm_draft_create": now_ms * 1000,
                "tm_draft_modified": now_ms * 1000,
            })
            with open(os.path.join(temp_path, "draft_meta_info.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)

            if os.path.exists(draft_path):
                shutil.rmtree(draft_path)
            os.replace(temp_path, draft_path)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                shutil.rmtree(temp_path, ignore_errors=True)

        script_file.save_path = os.path.join(draft_path, "draft_info.json")

        return script_file

    def inspect_material(self, draft_name: str) -> None:
        draft_path = os.path.join(self.folder_path, draft_name)
        if not os.path.exists(draft_path):
            raise FileNotFoundError(f"草稿文件夹 {draft_name} 不存在")

        script_file = self.load_template(draft_name)
        script_file.inspect_material()

    def load_template(self, draft_name: str) -> ScriptFile:
        draft_path = os.path.join(self.folder_path, draft_name)
        if not os.path.exists(draft_path):
            raise FileNotFoundError(f"草稿文件夹 {draft_name} 不存在")

        info_path = os.path.join(draft_path, "draft_info.json")
        if not os.path.exists(info_path):
            info_path = os.path.join(draft_path, "draft_content.json")

        return ScriptFile.load_template(info_path)

    def duplicate_as_template(self, template_name: str, new_draft_name: str, allow_replace: bool = False) -> ScriptFile:
        template_path = os.path.join(self.folder_path, template_name)
        new_draft_path = os.path.join(self.folder_path, new_draft_name)
        if not os.path.exists(template_path):
            raise FileNotFoundError(f"模板草稿 {template_name} 不存在")
        if os.path.exists(new_draft_path) and not allow_replace:
            raise FileExistsError(f"新草稿 {new_draft_name} 已存在且不允许覆盖")

        shutil.copytree(template_path, new_draft_path, dirs_exist_ok=allow_replace)

        return self.load_template(new_draft_name)
