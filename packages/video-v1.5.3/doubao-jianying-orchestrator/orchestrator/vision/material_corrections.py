from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

SCHEMA = "material_corrections.v1"
_CHUNK = 1 << 20


def signature(path: str | os.PathLike[str]) -> dict[str, Any]:
    p = Path(path)
    size = p.stat().st_size
    digest = hashlib.sha256()
    with p.open("rb") as handle:
        digest.update(handle.read(_CHUNK))
        if size > _CHUNK:
            handle.seek(max(_CHUNK, size - _CHUNK))
            digest.update(handle.read(_CHUNK))
    return {"size": size, "head_tail_sha256": digest.hexdigest()}


def _paths(manifest: dict[str, Any]) -> list[Path]:
    value = manifest.get("material_corrections_file")
    items = value if isinstance(value, list) else [value] if value else []
    return [Path(str(item)).expanduser() for item in items if str(item or "").strip()]


def load(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise ValueError(f"{path}: schema 不是 {SCHEMA}")
    return data


def apply(manifest: dict[str, Any], analysis: dict[str, Any],
          report_dir: Path | None = None) -> dict[str, Any]:
    files = _paths(manifest)
    if not files or not isinstance(analysis.get("shots"), list):
        return analysis
    report: dict[str, Any] = {"files": [], "applied": [], "skipped": []}
    entries: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for path in files:
        try:
            data = load(path)
        except (OSError, ValueError) as exc:
            report["files"].append({"path": str(path), "error": str(exc)[:300]})
            continue
        report["files"].append({"path": str(path), "version": data.get("version")})
        for entry in data.get("entries") or []:
            if isinstance(entry, dict) and entry.get("file"):
                entries.setdefault(str(entry["file"]).lower(), []).append((entry, str(data.get("version") or "")))
    signatures: dict[str, dict[str, Any] | None] = {}
    shots = []
    for shot in analysis["shots"]:
        video = str((shot or {}).get("video") or "")
        matches = entries.get(Path(video).name.lower()) if video else None
        if not matches:
            shots.append(shot)
            continue
        if video not in signatures:
            try:
                signatures[video] = signature(video)
            except OSError:
                signatures[video] = None
        actual = signatures[video]
        updated = dict(shot)
        for entry, version in matches:
            expected = entry.get("signature") or {}
            if not actual or any(actual.get(k) != v for k, v in expected.items()):
                report["skipped"].append({"shot_id": shot.get("shot_id"), "file": entry.get("file"),
                                          "reason": "SIGNATURE_MISMATCH" if actual else "FILE_UNREADABLE"})
                continue
            fields = entry.get("fields") or {}
            original = {key: shot.get(key) for key in fields}
            updated.update(fields)
            updated["correction"] = {
                "version": version, "file": entry.get("file"), "original": original,
                "action_interval": entry.get("action_interval"), "supports": entry.get("supports"),
                "not_supported": entry.get("not_supported"), "review": entry.get("review"),
            }
            report["applied"].append({"shot_id": shot.get("shot_id"), "file": entry.get("file"),
                                      "fields": sorted(fields), "version": version})
        shots.append(updated)
    out = {**analysis, "shots": shots, "material_corrections": report}
    if report_dir is not None:
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        (Path(report_dir) / "material_corrections_applied.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return out
