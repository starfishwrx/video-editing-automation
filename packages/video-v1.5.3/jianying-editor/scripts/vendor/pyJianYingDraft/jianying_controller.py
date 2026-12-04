import time
import shutil
import uiautomation as uia

from enum import Enum
from typing import Optional, Literal, Callable

from . import exceptions
from .exceptions import AutomationError


class ExportResolution(Enum):
    RES_8K = "8K"
    RES_4K = "4K"
    RES_2K = "2K"
    RES_1080P = "1080P"
    RES_720P = "720P"
    RES_480P = "480P"


class ExportFramerate(Enum):
    FR_24 = "24fps"
    FR_25 = "25fps"
    FR_30 = "30fps"
    FR_50 = "50fps"
    FR_60 = "60fps"


class ControlFinder:
    @staticmethod
    def desc_matcher(
        target_desc: str, depth: int = 2, exact: bool = False
    ) -> Callable[[uia.Control, int], bool]:
        target_desc = target_desc.lower()

        def matcher(control: uia.Control, _depth: int) -> bool:
            if _depth != depth:
                return False
            full_desc: str = control.GetPropertyValue(30159).lower()
            return (target_desc == full_desc) if exact else (target_desc in full_desc)

        return matcher

    @staticmethod
    def class_name_matcher(
        class_name: str, depth: int = 1, exact: bool = False
    ) -> Callable[[uia.Control, int], bool]:
        class_name = class_name.lower()

        def matcher(control: uia.Control, _depth: int) -> bool:
            if _depth != depth:
                return False
            curr_class_name: str = control.ClassName.lower()
            return (class_name == curr_class_name) if exact else (class_name in curr_class_name)

        return matcher


class JianyingController:
    app: uia.WindowControl
    app_status: Literal["home", "edit", "pre_export"]

    def __init__(self, keep_topmost: bool = True):
        self.keep_topmost = keep_topmost
        self.get_window(topmost=keep_topmost)

    def export_draft(
        self,
        draft_name: str,
        output_path: Optional[str] = None,
        *,
        resolution: Optional[ExportResolution] = None,
        framerate: Optional[ExportFramerate] = None,
        timeout: float = 1200,
    ) -> None:
        print(f"开始导出 {draft_name} 至 {output_path}")
        self.get_window()
        self.switch_to_home()

        draft_name_text = self.app.TextControl(
            searchDepth=2,
            Compare=ControlFinder.desc_matcher(f"HomePageDraftTitle:{draft_name}", exact=True),
        )
        if not draft_name_text.Exists(0):
            raise exceptions.DraftNotFound(f"未找到名为{draft_name}的剪映草稿")
        draft_btn = draft_name_text.GetParentControl()
        assert draft_btn is not None
        draft_btn.Click(simulateMove=False)
        time.sleep(10)
        self.get_window()

        export_btn = self.app.TextControl(
            searchDepth=2, Compare=ControlFinder.desc_matcher("MainWindowTitleBarExportBtn")
        )
        if not export_btn.Exists(0):
            raise AutomationError("未在编辑窗口中找到导出按钮")
        export_btn.Click(simulateMove=False)
        time.sleep(10)
        self.get_window()

        export_path_sib = self.app.TextControl(
            searchDepth=2, Compare=ControlFinder.desc_matcher("ExportPath")
        )
        if not export_path_sib.Exists(0):
            raise AutomationError("未找到导出路径框")
        export_path_text = export_path_sib.GetSiblingControl(lambda ctrl: True)
        assert export_path_text is not None
        export_path = export_path_text.GetPropertyValue(30159)

        if resolution is not None:
            setting_group = self.app.GroupControl(
                searchDepth=1,
                Compare=ControlFinder.class_name_matcher("PanelSettingsGroup_QMLTYPE"),
            )
            if not setting_group.Exists(0):
                raise AutomationError("未找到导出设置组")
            resolution_btn = setting_group.TextControl(
                searchDepth=2, Compare=ControlFinder.desc_matcher("ExportSharpnessInput")
            )
            if not resolution_btn.Exists(0.5):
                raise AutomationError("未找到导出分辨率下拉框")
            resolution_btn.Click(simulateMove=False)
            time.sleep(0.5)
            resolution_item = self.app.TextControl(
                searchDepth=2, Compare=ControlFinder.desc_matcher(resolution.value)
            )
            if not resolution_item.Exists(0.5):
                raise AutomationError(f"未找到{resolution.value}分辨率选项")
            resolution_item.Click(simulateMove=False)
            time.sleep(0.5)

        if framerate is not None:
            setting_group = self.app.GroupControl(
                searchDepth=1,
                Compare=ControlFinder.class_name_matcher("PanelSettingsGroup_QMLTYPE"),
            )
            if not setting_group.Exists(0):
                raise AutomationError("未找到导出设置组")
            framerate_btn = setting_group.TextControl(
                searchDepth=2, Compare=ControlFinder.desc_matcher("FrameRateInput")
            )
            if not framerate_btn.Exists(0.5):
                raise AutomationError("未找到导出帧率下拉框")
            framerate_btn.Click(simulateMove=False)
            time.sleep(0.5)
            framerate_item = self.app.TextControl(
                searchDepth=2, Compare=ControlFinder.desc_matcher(framerate.value)
            )
            if not framerate_item.Exists(0.5):
                raise AutomationError(f"未找到{framerate.value}帧率选项")
            framerate_item.Click(simulateMove=False)
            time.sleep(0.5)

        export_btn = self.app.TextControl(
            searchDepth=2, Compare=ControlFinder.desc_matcher("ExportOkBtn", exact=True)
        )
        if not export_btn.Exists(0):
            raise AutomationError("未在导出窗口中找到导出按钮")
        export_btn.Click(simulateMove=False)
        time.sleep(5)

        st = time.time()
        while True:
            self.get_window()
            if self.app_status != "pre_export":
                continue

            succeed_close_btn = self.app.TextControl(
                searchDepth=2, Compare=ControlFinder.desc_matcher("ExportSucceedCloseBtn")
            )
            if succeed_close_btn.Exists(0):
                succeed_close_btn.Click(simulateMove=False)
                break

            if time.time() - st > timeout:
                raise AutomationError("导出超时, 时限为%d秒" % timeout)

            time.sleep(1)
        time.sleep(2)

        self.get_window()
        self.switch_to_home()
        time.sleep(2)

        if output_path is not None:
            shutil.move(export_path, output_path)

        print(f"导出 {draft_name} 至 {output_path} 完成")

    def switch_to_home(self) -> None:
        if self.app_status == "home":
            return
        if self.app_status != "edit":
            raise AutomationError("仅支持从编辑模式切换到主页")
        close_btn = self.app.GroupControl(searchDepth=1, ClassName="TitleBarButton", foundIndex=3)
        close_btn.Click(simulateMove=False)
        time.sleep(2)
        self.get_window(topmost=self.keep_topmost)

    def get_window(self, *, topmost: Optional[bool] = None) -> None:
        if topmost is None:
            topmost = self.keep_topmost
        if hasattr(self, "app") and self.app.Exists(0):
            self.app.SetTopmost(False)

        self.app = uia.WindowControl(searchDepth=1, Compare=self.__jianying_window_cmp)
        if not self.app.Exists(0):
            raise AutomationError("剪映窗口未找到")

        export_window = self.app.WindowControl(searchDepth=1, Name="导出")
        if export_window.Exists(0):
            self.app = export_window
            self.app_status = "pre_export"

        self.app.SetActive()
        self.app.SetTopmost(bool(topmost))

    def release_topmost(self) -> None:
        if hasattr(self, "app") and self.app.Exists(0):
            self.app.SetTopmost(False)

    def __jianying_window_cmp(self, control: uia.WindowControl, depth: int) -> bool:
        if control.Name != "剪映专业版":
            return False
        if "HomePage".lower() in control.ClassName.lower():
            self.app_status = "home"
            return True
        if "MainWindow".lower() in control.ClassName.lower():
            self.app_status = "edit"
            return True
        return False
