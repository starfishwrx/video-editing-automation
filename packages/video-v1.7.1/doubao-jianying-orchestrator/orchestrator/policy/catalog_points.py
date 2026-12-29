"""Copy claims and source observations use the same editorial vocabulary."""
import re


PHASES = ("pour", "absorb", "press", "lift", "result")
PHASE_LABELS = dict(zip(PHASES, ("倒液", "吸收", "纸巾按压", "纸巾提起", "提起后的结果")))
LABELS = {
    "absorption": "液体吸收", "rewet": "按压后纸巾未见明显蓝液", "dry_surface": "表面干爽表现",
    "non_sticky": "接触后无明显黏附", "thinness": "厚度展示", "breathability": "透气",
    "side_barrier": "侧边防漏结构", "side_leak_test": "侧漏实验", "soft_surface": "面层触感示意",
    "leg_edge": "腿口接触面", "waist_elasticity": "腰口弹性", "wrap": "环绕结构",
    "count_four": "4片规格", "fluorescence_test": "荧光测试", "individual_seal": "独立小袋与拆封",
}
MATCH = {
    "absorption": r"吸[收干]|[瞬秒快]吸|吸得[快多]|吸水|吸液|倒[入上]?[蓝色]*[水液]|洪水量.{0,4}倒入",
    "rewet": r"[反返回]渗|纸巾.{0,6}(?:按压|测试|验证)",
    "dry_surface": r"干爽|干燥|干得.{0,2}快|干的.{0,2}快",
    "non_sticky": r"不.{0,2}[粘黏](?:手|腻|身体|皮肤)|不[粘黏](?:$|[，。])",
    "thinness": r"超薄|轻薄|薄如|厚度",
    "breathability": r"透气|闷热|不闷",
    "side_barrier": r"防侧漏|防漏|护围",
    "side_leak_test": r"(?:侧漏|防漏).{0,8}(?:试验|实验|测试)",
    "soft_surface": r"云朵|柔[软嫩]|亲肤|面层|棉感",
    "leg_edge": r"磨腿|勒腿|腿[口围边部]|脚口",
    "waist_elasticity": r"腰腹|裤腰|蛮腰|呼吸腰|腰[围口头部]|弹[性力]|回弹|不勒(?!腿)",
    "wrap": r"360|全包裹|全包围|环绕",
    "count_four": r"(?<![\d一二两三四五六七八九十百千万])(?:4|四)片",
    "fluorescence_test": r"荧光",
    "individual_seal": r"独立.{0,5}(?:密封|包装|小袋)|每片.{0,8}密封",
}
MANUAL = {
    "吸水实验+验证": ("absorption", "rewet", "dry_surface"),
    "荧光测试": ("fluorescence_test",), "超薄透气卖点": ("thinness", "breathability"),
    "防侧漏": ("side_barrier", "side_leak_test"), "面层卖点": ("soft_surface", "leg_edge"),
    "腰腹卖点": ("waist_elasticity",), "4片": ("count_four",), "360°全包裹": ("wrap",),
}
_EXPERIMENT_POINTS = {"absorption", "rewet", "dry_surface", "non_sticky"}
_COMPETING_POINTS = set(LABELS) - _EXPERIMENT_POINTS
_PHASE_SOURCE = {"pour": 0, "absorb": 0, "press": 1, "lift": 1, "result": 1}
_WAIST_CLAIM = re.compile(r"^((?:加[高宽]){1,2})的?((?:高)?弹[力性](?:腰围|腰头|裤腰|腰口))$")
_WEARER_SIZE = r"(?:\d+\s*斤|大码|肉肉|肚子胖|胖胖)"
_WAIST_FIT = re.compile(
    rf"{_WEARER_SIZE}[^，。；！？,.!?;]{{0,14}}(?:(?:能|可以)(?:放心|轻松)?穿|放心穿|轻松穿|穿得下|不勒)"
    rf"|穿(?:到|至|下|得下)\s*{_WEARER_SIZE}")
_OPENING_PREP = re.compile(
    r"(?:准备|试图|正要|欲|尚未|没有|还没|未见|正在找)[^。；]{0,9}(?:撕开|拆开|打开|开口|开袋|拆包|取出|抽出)"
    r"|(?:捏住|捏着|抓住|抓着|扯着|拉扯|拉住)[^。；]{0,7}(?:袋口|封边|封口|包装袋边|箱盖)")
_OPENING_RESULT = re.compile(r"撕开|拆开|打开|开口|敞开|撕掉|分离|脱离|露出|显露|取出|抽出|拿出|离开|已在手中")
_GROUP_ACTION = {
    "waist_elasticity": "先看高腰结构和拉伸，后句延续撑开或回弹。",
    "soft_surface": "先看产品面层，后句延续手触、抚摸或按压等可见动作。",
}


_NUMBER = r"(?:\d+(?:[.．]\d+)?|[零〇一二两三四五六七八九十百千万几]+)"


def quantity_modifier(text):
    """Only promotion totals and qualitative feature multipliers change visual matching."""
    if re.search(r"逐[个片包]|数一数|实测|读数|对照|对比|每(?:一|1)?[包片]|单[包片]|规格|片装|认证|国标", text):
        return None
    if re.search(_NUMBER + r"\s*倍", text):
        if re.search(r"吸收|吸水|能吸|瞬吸|吸液", text):
            return "absorption"
        if re.search(r"腰围|腰腹|弹力|高弹|透气", text):
            return "fit"
    count = re.search(r"(" + _NUMBER + r")\s*(?:多|余)?片(?!装|式|区)", text)
    if count and count[1] not in {"1", "１", "一"}:
        if (re.search(r"到手|囤|整整|下单|拍一|合计|一共|总共|总量|整箱|共计", text)
                or re.fullmatch(r"\d{2,}|[一二两三四五六七八九十百千万]*[十百千万][一二两三四五六七八九十百千万]*", count[1])):
            return "promotion"
    return None


def copy_points(text):
    points = {tag for tag, pattern in MATCH.items() if re.search(pattern, text)}
    if "leg_edge" not in points and _WAIST_FIT.search(text):
        points.add("waist_elasticity")
    if "dry_surface" in points and not re.search(r"吸水|吸液|瞬吸|秒吸|快吸|超强|很强", text):
        points.discard("absorption")
    return points


def requires_waist_release(approval):
    approval = approval or {}
    show = approval.get("show") or ""
    return bool(approval.get("mode") == "display" and re.search(r"回弹|回缩|腰[^。]*(?:松手|松开|放手)", show))


def waist_visual_target(text, points):
    if "waist_elasticity" not in points or "leg_edge" in points:
        return ""
    if "breathability" in points and "腰" in text:
        return "看清实物腰口和薄的腰边面料，展示部位应是腰口。透气性能需要独立试验。"
    if _WAIST_FIT.search(text) or re.search(r"弹[力性]|回弹", text):
        return "看清实物腰口两侧，看到松紧腰边被拉开或保持撑开的状态。穿着体重和具体倍数另列未实测。"
    return "看清实物腰口和与肚子接触的腰边，动作应发生在口播所说的腰腹部位。"


def incomplete_action(fact):
    if "action_complete" in fact:
        return fact["action_complete"] is False
    action, after = (fact.get(key) or "" for key in ("action", "after"))
    return bool((_OPENING_PREP.search(action) or _OPENING_PREP.search(after))
                and not (_OPENING_RESULT.search(after) and not _OPENING_PREP.search(after)))


def literal_claims(claims):
    """Keep visible elasticity separate from comparative dimensions."""
    parts = []
    for claim in claims:
        match = _WAIST_CLAIM.fullmatch(claim.strip("，。 "))
        parts.extend(match.groups() if match else (claim,))
    return list(dict.fromkeys(parts))


def set_visual_focus(lines, max_group_members):
    """Route specific demonstrations by the spoken point and its immediate setup."""
    previous = None
    indices, groups = [], []
    for line in lines:
        text = line["text"]
        points = copy_points(text)
        mode = (line.get("approved_visual") or {}).get("mode")
        if mode in {None, "display"} and "waist_elasticity" in points and "leg_edge" not in points:
            focus = "waist_elasticity"
        elif mode:
            focus = None
        elif "fluorescence_test" in points:
            focus = "fluorescence_test"
        elif "individual_seal" in points:
            focus = "individual_seal"
        elif previous == "individual_seal" and re.fullmatch(r"干净(?:又)?卫生[，。 ]*", text):
            focus = "packaging_display"
        elif ("面层" in text and re.search(r"柔软|亲肤|云朵|细腻|丝滑", text)
              or previous == "fluorescence_test" and "敏感肌" in text
              or previous == "soft_surface" and re.search(r"软乎乎|棉花|贴肤|不扎", text)):
            focus = "soft_surface"
        else:
            focus = None
        if indices and (focus != previous or len(indices) == max_group_members
                        or line["index"] != indices[-1] + 1):
            if len(indices) >= 2:
                groups.append({"indices": indices, "action": _GROUP_ACTION[previous]})
            indices = []
        if focus in _GROUP_ACTION:
            indices.append(line["index"])
        if focus:
            line["visual_focus"] = focus
        previous = focus
    if len(indices) >= 2:
        groups.append({"indices": indices, "action": _GROUP_ACTION[previous]})
    return groups


def fact_points(fact):
    reviewed = set(fact.get("reviewed_visual_claims") or ())
    points = set(fact.get("selling_point_tags") or ()) | reviewed
    action = fact.get("action") or ""
    observation = " ".join(fact.get(key) or "" for key in ("view", "action", "after"))
    if (re.search(r"裤型卫生巾|巾体|面层|巾面", observation) and re.search(r"抚摸|揉捏|按压|轻触", action)
            and not re.search(r"外包装|包装袋|外袋", action)):
        points.add("soft_surface")
    if ("soft_surface" not in reviewed and fact.get("time_basis") == "historical_model_estimate_not_decoded_pts"
            and not (fact.get("view") or fact.get("after"))
            and re.fullmatch(r"(?:抚摸|按压|展示|触摸)面层[。.]?", action)):
        # A terse action estimate can land on the wrapper. Require the observed
        # surface or the outcome of the touch before routing a surface close-up.
        points.discard("soft_surface")
    # Older converted windows often describe the instrument without a search tag.
    if re.search(r"荧光|紫外|检测仪|检测笔", observation) and re.search(r"照|扫|读数|数值|显示", observation):
        points.add("fluorescence_test")
    if re.search(r"包装|包袋|封袋|单包", observation) and re.search(r"拆|开|取|拿|握|举|展示|可见", observation):
        points.add("packaging_display")
    state = " ".join(fact.get(key) or "" for key in ("view", "after"))
    if (re.search(r"独立(?:密封|(?:小|内)?包装|小袋|内袋)|封边完整|完整封边", state)
            and not re.search(r"(?:拆开|撕开)(?:单片|独立)|封边已撕|裸露的巾体", state)):
        points.add("individual_seal")
    return points


def experiment_runs(lines):
    """A dry/texture follow-up belongs to an adjacent absorption or rewet claim."""
    current = []
    pending = None
    for line in [*lines, {"text": "", "claims": []}]:
        approval = (line.get("approved_visual") or {}).get("mode")
        claim_tags = set().union(*(copy_points(v) for v in line["claims"]))
        tags = claim_tags or copy_points(line["text"])
        if approval == "absorption":
            tags.add("absorption")
        if approval == "display" or tags & _COMPETING_POINTS:
            role = None
        elif "rewet" in tags:
            role = "rewet"
        elif "absorption" in tags:
            role = "absorption"
        else:
            role = "followup" if tags & {"dry_surface", "non_sticky"} else None
        if not role and current and pending is None and re.search(
                r"^(?:像|比如|尤其|特别是)?(?:平时|平常)?(?:经|流)?量(?:特别|比较|偏|很)?大(?:的|时|的时候)?[，。 ]*$",
                line["text"]):
            pending = {**line, "experiment_role": "bridge"}
            continue
        if not role or (role == "absorption" and any(v["experiment_role"] == "rewet" for v in current)):
            if any(v["experiment_role"] in {"absorption", "rewet"} for v in current):
                yield current
            current = []
        elif pending is not None:
            current.append(pending)
        pending = None
        if role:
            current.append({**line, "experiment_role": role})


def absorption_source_paths(table):
    records = [group for group in table.get("experiment_groups", []) if group.get("kind") == "absorb_rewet"]
    ids = {record["id"] for record in records}
    annotations = table.get("selling_point_annotations", {}).get("by_source", {})
    paths = {path for path, note in annotations.items()
             if note.get("experiment_id") in ids or "吸水实验+验证" in note.get("manual_folders", [])}
    for record in records:
        paths.update(p["source_path"] for p in record.get("phases", []) if p.get("source_path"))
        paths.update(record.get("related_sources") or ())
        if record.get("candidate_source"):
            paths.add(record["candidate_source"])
    shots = table["shots"]
    hashes = {shot["source_sha256"] for shot in shots if shot["video"] in paths and shot.get("source_sha256")}
    return paths | {shot["video"] for shot in shots if shot.get("source_sha256") in hashes}


def verified_phases(record):
    if record.get("status") != "verified" or record.get("kind") != "absorb_rewet":
        raise ValueError("CATALOG_EXPERIMENT_NOT_VERIFIED")
    phases = record["phases"]
    if (tuple(p.get("phase") for p in phases) != PHASES
            or not isinstance(record.get("verification_note"), str) or not record["verification_note"].strip()
            or not isinstance(record.get("selling_points"), list)
            or not set(record["selling_points"]) <= _EXPERIMENT_POINTS
            or "absorption" not in record["selling_points"]):
        raise ValueError("CATALOG_EXPERIMENT_PHASES_INVALID")
    sources, used = {}, {}
    for phase in phases:
        name, start, end = phase["phase"], phase.get("start_us"), phase.get("end_us")
        path, sha = phase.get("source_path"), phase.get("source_sha256")
        if (not isinstance(path, str) or not path or not isinstance(sha, str)
                or not re.fullmatch(r"[a-f0-9]{64}", sha)
                or type(start) is not int or type(end) is not int or not 0 <= start < end
                or not isinstance(phase.get("observation"), str) or not phase["observation"].strip()
                or start < used.get(sha, 0)):
            raise ValueError("CATALOG_EXPERIMENT_SOURCE_INVALID")
        previous = sources.setdefault(_PHASE_SOURCE[name], (path, sha))
        if previous != (path, sha):
            raise ValueError("CATALOG_EXPERIMENT_SOURCE_INVALID")
        used[sha] = end
    return phases
