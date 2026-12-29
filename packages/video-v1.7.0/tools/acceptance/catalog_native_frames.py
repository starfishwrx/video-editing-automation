"""One independent playback-rate review when ten-fps phase labels are ambiguous."""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path

FPS = 30
CELLS = 30
MAX_FRAMES = 8 * CELLS
WIDTH, HEIGHT = 216, 384
KINDS = ("pour", "absorb", "press", "lift", "result")


def prompt(count: int) -> str:
    return (
        f"这些是同一实播片段从 F0 到 F{count - 1} 的全部帧，每秒30帧。按页、逐行从左到右看。"
        "独立找同一轮实验。只报一轮，不能跨样品、场景或重复片段拼接。倒液 pour 必须看见液体落到产品，"
        "吸收 absorb 要能看见液体在减少或渗入，不能用静止色块。纸巾实际接触按压 press，"
        "最后一次从接触到离开的运动 lift，提离后清楚看见接触过的那面纸巾 result。"
        "把手掌与纸巾区分开。不要把展示、静止或下一镜计入提起。三个纸巾阶段不得共用帧号。"
        "每一项只报最清楚的一段，首尾都是实际可见的帧号（含首尾），不确定则填 null。"
        '只返回 JSON {"same_experiment":true,"tissue_outcome":"clean|stained|uncertain",'
        '"phases":{"pour":[0,1],"absorb":null,"press":null,"lift":null,"result":null},'
        '"observation":"实际内容、同场依据、纸面和缺失点"}。'
    )


def valid(answer, count):
    if (not isinstance(answer, dict) or type(answer.get("same_experiment")) is not bool
            or answer.get("tissue_outcome") not in ("clean", "stained", "uncertain")
            or not isinstance(answer.get("observation"), str) or not answer["observation"].strip()
            or not isinstance(answer.get("phases"), dict) or set(answer["phases"]) != set(KINDS)):
        return False
    return all(pair is None or (isinstance(pair, list) and len(pair) == 2
               and all(type(i) is int for i in pair) and 0 <= pair[0] <= pair[1] < count)
               for pair in answer["phases"].values())


def overlap(answer):
    if (not answer["same_experiment"] or answer["tissue_outcome"] != "clean"
            or None in answer["phases"].values()):
        return False
    press, lift, result = (answer["phases"][k] for k in KINDS[2:])
    return (press[0] <= lift[0] <= result[0]
            and (press[1] >= lift[0] or lift[1] >= result[0]))


def passes(answer, frame_ids):
    if (not valid(answer, len(frame_ids)) or not answer["same_experiment"]
            or answer["tissue_outcome"] != "clean" or None in answer["phases"].values()):
        return False
    pour, absorb, press, lift, result = (answer["phases"][kind] for kind in KINDS)
    if not (pour[0] <= absorb[0] and max(pour[1], absorb[1]) < press[0]
            and press[1] < lift[0] and lift[1] < result[0]):
        return False
    # Count decoded pictures, not frame labels or padded copies of a still.
    used = {}
    for pair, minimum in zip((pour, absorb, press, lift, result), (2, 9, 2, 2, 15), strict=True):
        start, end = pair
        if end - start + 1 < minimum:
            return False
        for index in range(start, end + 1):
            # Pour and absorption can legitimately share the same instant.
            # A copy of an earlier frame at a different instant cannot count.
            if used.setdefault(frame_ids[index], index) != index:
                return False
    return True


def sheets(video: Path, count: int):
    """Render one bounded, gap-free sequence. Regenerate on readback from the verified cut."""
    from PIL import Image, ImageDraw
    ffmpeg = os.environ.get("JY_FFMPEG") or shutil.which("ffmpeg")
    if not ffmpeg or not 1 <= count <= MAX_FRAMES:
        raise ValueError("NATIVE_SEQUENCE_UNAVAILABLE")
    size = WIDTH * HEIGHT * 3
    filters = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
               f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2")
    proc = subprocess.run([ffmpeg, "-loglevel", "error", "-threads", "1", "-filter_threads", "1",
                           "-i", str(video), "-vf", filters, "-fps_mode", "passthrough", "-frames:v", str(count + 1),
                           "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"], capture_output=True, timeout=90)
    if proc.returncode or len(proc.stdout) != count * size:
        raise ValueError("NATIVE_SEQUENCE_INCOMPLETE")
    pages, ids = [], []
    for start in range(0, count, CELLS):
        page = Image.new("RGB", (6 * WIDTH, 5 * (HEIGHT + 24)), "white")
        draw = ImageDraw.Draw(page)
        for i in range(start, min(start + CELLS, count)):
            buf = proc.stdout[i * size:(i + 1) * size]
            ids.append(hashlib.sha256(buf).digest())
            x, y = i % 6 * WIDTH, (i - start) // 6 * (HEIGHT + 24)
            draw.text((x + 4, y + 1), f"F{i}  {i/FPS:.3f}s", fill="black", font_size=18)
            page.paste(Image.frombytes("RGB", (WIDTH, HEIGHT), buf), (x, y + 24))
        stream = io.BytesIO()
        page.save(stream, format="JPEG", quality=92)
        pages.append(stream.getvalue())
    return pages, ids
