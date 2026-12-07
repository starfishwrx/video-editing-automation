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
    "leg_edge": r"磨腿|勒腿|腿口",
    "waist_elasticity": r"腰腹|裤腰|蛮腰|腰围|弹[性力]|(?:腰.{0,6})?不勒",
    "wrap": r"360|全包裹|全包围|环绕",
    "count_four": r"(?:4|四)片",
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


def copy_points(text):
    points = {tag for tag, pattern in MATCH.items() if re.search(pattern, text)}
    if "dry_surface" in points and not re.search(r"吸水|吸液|瞬吸|秒吸|快吸|超强|很强", text):
        points.discard("absorption")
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
