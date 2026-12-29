#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import time
from typing import Any
from urllib.parse import unquote, urlsplit
from tools.draft_delivery import archive_shared_copy, same_path, verify_existing_shared_tree, verify_shared_tree
from tools.acceptance import delivery_gate
from tools.acceptance.delivery_naming import receipt_reference_root
from tools.acceptance.task_review import validate_draft_package
from tools.lark_command import actor as lark_actor

PIPE = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_POLICY = PIPE / "WINDOWS_VIDEO_CLOSED_LOOP_RULES_20260930.json"
DEFAULT_TABLE_ENV = "LARK_TABLE_ID"
DRAFTS = pathlib.Path(os.environ.get("JY_DRAFT_ROOT", str(PIPE / "drafts")))
VIDEO_EXTS = {".mp4", ".mov", ".m4v"}
FAILURE_TASK_STATUS = "生成失败"


def read_json(path: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json(path: pathlib.Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def safe_name(value: str) -> str:
    result = "".join("_" if ch in '<>:"/\\|?*' else ch for ch in value).strip(" .")
    return result or "task"


def lark_cli_executable() -> str:
    configured = os.environ.get("LARK_CLI_PATH", "").strip()
    candidates = [configured] if configured else []
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            candidates.append(str(pathlib.Path(appdata) / "npm" / "lark-cli.cmd"))
        candidates.extend(["lark-cli.cmd", "lark-cli"])
    else:
        candidates.append("lark-cli")
    for candidate in candidates:
        if not candidate:
            continue
        if pathlib.Path(candidate).is_file() or shutil.which(candidate):
            return candidate
    return "lark-cli.cmd" if os.name == "nt" else "lark-cli"


def policy(path: pathlib.Path) -> dict[str, Any]:
    value = read_json(path)
    if not value.get("policy_id"):
        raise RuntimeError("CLOSED_LOOP_POLICY_INVALID")
    return value


def qc_statuses(task_dir: pathlib.Path, done: dict[str, Any]) -> list[str]:
    return delivery_gate.qc_statuses(task_dir, done, DRAFTS)


def package_check(draft: pathlib.Path) -> dict[str, Any]:
    issues: list[str] = []
    if not draft.is_dir():
        return {"ok": False, "issues": ["DRAFT_DIR_MISSING"]}
    from tools.native_drafts import is_native
    if is_native(draft):
        return validate_draft_package(draft, video_extensions=VIDEO_EXTS)
    for required in ("draft_info.json", "media"):
        if not (draft / required).exists():
            issues.append("MISSING_" + required.upper())
    media = [item for item in (draft / "media").rglob("*") if item.is_file()] if (draft / "media").is_dir() else []
    if not media:
        issues.append("MEDIA_EMPTY")
    graph = validate_draft_package(draft, video_extensions=VIDEO_EXTS)
    issues.extend(graph.get("issues") or [])
    return {"ok": not issues, "issues": issues, "media_count": len(media)}


def _catalog_source_check(draft: pathlib.Path) -> dict[str, Any]:
    from tools.acceptance.catalog_draft import validate_package
    from tools.native_drafts import timeline
    graph = validate_package(draft)
    issues = list(graph.get("issues") or [])
    checked = 0
    try:
        info = timeline(draft)
        materials = info.get("materials") or {}
        for track in info.get("tracks") or []:
            kind = track.get("type") if isinstance(track, dict) else None
            if kind not in {"video", "audio"}:
                continue
            rows = materials.get("videos" if kind == "video" else "audios") or []
            by_id = {}
            for material in rows:
                if not isinstance(material, dict):
                    continue
                key = str(material.get("id") or material.get("material_id") or "")
                if key in by_id:
                    issues.append("CATALOG_MATERIAL_ID_DUPLICATED:" + key)
                by_id[key] = material
            for segment in track.get("segments") or []:
                if not isinstance(segment, dict):
                    issues.append("CATALOG_SEGMENT_INVALID")
                    continue
                key = str(segment.get("material_id") or "")
                item = by_id.get(key) or {}
                raw = str(item.get("path") or item.get("media_path") or "").strip()
                path = pathlib.Path(raw) if raw else pathlib.Path()
                if not raw or not path.is_absolute() or not path.is_file():
                    issues.append("CATALOG_LITERAL_MEDIA_MISSING:" + (raw or key))
                else:
                    checked += 1
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError) as exc:
        issues.append("CATALOG_TIMELINE_INVALID:" + str(exc))
    return {"ok": bool(graph.get("ok")) and not issues, "issues": issues,
            "literal_media_references": checked}


def audit(task_path: pathlib.Path, done_path: pathlib.Path, policy_path: pathlib.Path) -> dict[str, Any]:
    rules = policy(policy_path)
    task = read_json(task_path)
    done = read_json(done_path)
    task_dir = done_path.parent
    reasons: list[str] = []
    if str(done.get("status") or "").upper() != "OK":
        reasons.append("DONE_NOT_OK")
    reasons.extend(delivery_gate.mode_issues(task, done))
    statuses = qc_statuses(task_dir, done)
    required_qc = ["PASS"]
    if not statuses:
        reasons.append("QC_REPORT_MISSING")
    if any(status not in required_qc for status in statuses):
        reasons.append("QC_NOT_FORMAL: " + ",".join(statuses or ["UNCERTIFIED"]))
    if any(status in {"FAIL", "UNCERTIFIED", "PASS_WITH_GAPS"} for status in statuses):
        reasons.append("QC_BLOCKED")
    package_rows = []
    for draft in (done.get("local_only_drafts") or done.get("drafts") or []):
        draft_path = pathlib.Path(str(draft))
        if not draft_path.is_absolute():
            draft_path = DRAFTS / draft_path
        package_rows.append(_catalog_source_check(draft_path) if isinstance(task.get("catalog_draft"), dict)
                            else package_check(draft_path))
    if any(not row.get("ok") for row in package_rows):
        reasons.append("PACKAGE_INCOMPLETE")
    frozen_path = task_dir / 'eval' / 'active_contract.json'
    if not frozen_path.is_file():
        reasons.append('EVAL_CONTRACT_MISSING')
    if frozen_path.is_file():
        from tools import production_eval
        try:
            contract = production_eval.read(frozen_path)
            wrapper = done.get('eval_receipt') or {}
            receipt = production_eval.read(pathlib.Path(wrapper['receipt_path']))
            names = [str(name) for name in done.get('drafts', [])]
            draft_indexes = {name: index for index, name in enumerate(names, 1)}
            outputs = [DRAFTS / name for name in names]
            runtime_root = pathlib.Path(os.environ.get('JY_EVAL_RUNTIME_ROOT', str(PIPE)))
            current = production_eval.runtime_identity(runtime_root)
            if receipt.get('status') != 'PASS' or not production_eval.verify_receipt(receipt, contract, task, current, outputs):
                reasons.append('EVAL_RECEIPT_NOT_VERIFIED')
            elif wrapper.get('receipt_sha256') != receipt.get('receipt_sha256'):
                reasons.append('EVAL_RECEIPT_WRAPPER_MISMATCH')
            distribution = done.get('distribution_receipts') or []
            by_name = {str(row.get('draft_name') or ''): row
                       for row in distribution if isinstance(row, dict)}
            if (by_name.keys() != draft_indexes.keys()
                    or (isinstance(task.get('catalog_draft'), dict) and len(distribution) != len(by_name))):
                reasons.append('DISTRIBUTION_RECEIPTS_MISSING')
            else:
                if isinstance(task.get('catalog_draft'), dict):
                    links = done.get('nas_links')
                    if (not isinstance(links, list) or len(links) != len(by_name)
                            or any(sum(same_path(row['nas_target'], link) for link in links) != 1
                                   for row in by_name.values())):
                        reasons.append('DISTRIBUTION_LINKS_MISMATCH')
                for name, row in by_name.items():
                    try:
                        output_hash = production_eval.output_identity([DRAFTS / name])['sha256']
                        target = pathlib.Path(row['nas_target'])
                        reference_root = receipt_reference_root(task, draft_indexes[name], row)
                        target_identity, _ = verify_shared_tree(target, reference_root)
                        receipt_body = dict(row)
                        receipt_body.pop('receipt_sha256', None)
                        receipt_body.pop('receipt_path', None)
                        if (row.get('status') != 'VERIFIED'
                                or row.get('task_id') != contract.get('task_id')
                                or row.get('run_id') != contract.get('run_id')
                                or row.get('contract_hash') != contract.get('contract_hash')
                                or row.get('source_output_sha256') != output_hash
                                or row.get('transformed_tree_sha256') != target_identity['sha256']
                                or row.get('eval_receipt_sha256') != receipt.get('receipt_sha256')
                                or row.get('eval_status') != 'PASS'
                                or row.get('shared_media_references_verified') is not True
                                or (isinstance(task.get('catalog_draft'), dict)
                                    and (not row.get('shared_reference_root')
                                         or not same_path(row['shared_reference_root'], reference_root)))
                                or row.get('receipt_sha256') != production_eval.digest(receipt_body)):
                            reasons.append('DISTRIBUTION_RECEIPT_INVALID:' + name)
                    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
                        reasons.append('DISTRIBUTION_READBACK_INVALID:' + name)
        except (OSError, ValueError, KeyError, TypeError):
            reasons.append('EVAL_RECEIPT_MISSING_OR_DRIFTED')
    return {
        "policy_id": rules["policy_id"],
        "policy_version": rules["policy_version"],
        "eligible": not reasons,
        "reasons": reasons,
        "done_status": done.get("status"),
        "qc_statuses": statuses,
        "task_id": task.get("task_id"),
        "record_id": task.get("record_id"),
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def archive_parent(task_path: pathlib.Path, done_path: pathlib.Path, policy_path: pathlib.Path) -> dict[str, Any]:
    audit_result = audit(task_path, done_path, policy_path)
    if not audit_result.get("eligible"):
        return {"ok": False, "status": "BLOCKED", "audit": audit_result}
    rules = policy(policy_path)
    task = read_json(task_path)
    done = read_json(done_path)
    links = [str(item) for item in (done.get("nas_links") or []) if str(item).strip()]
    if not links:
        raise RuntimeError("NAS_DRAFT_LINKS_MISSING")
    if len(links) == 1:
        parent = links[0]
        source = pathlib.Path(parent)
        if not source.is_dir():
            raise RuntimeError("NAS_DRAFT_MISSING:" + parent)
        check = package_check(source)
        if not check.get("ok"):
            raise RuntimeError("SINGLE_PACKAGE_INVALID:%s:%s" % (source, check.get("issues")))
        source_identity, _ = verify_existing_shared_tree(source)
        receipt = {
            "record_id": task.get("record_id"),
            "parent_folder": parent,
            "versions": [parent],
            "source_links": links,
            "policy_id": rules["policy_id"],
            "policy_version": rules["policy_version"],
            "verified": True,
            "already_grouped": True,
            "version_identities": [source_identity],
            "receipt_hash": digest({"parent_folder": parent, "versions": [parent],
                                    "source_links": links, "version_identities": [source_identity]}),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        write_json(done_path.parent / "distribution_receipt.json", receipt)
        done["nas_parent_folder"] = parent
        done["distribution_status"] = "VERIFIED"
        write_json(done_path, done)
        return receipt
    stamp = time.strftime("%Y%m%d-%H%M%S")
    title = safe_name(str(task.get("title") or task.get("record_id") or "task"))
    distribution_root = os.environ.get("JY_NAS_DISTRIBUTION_ROOT", "").strip()
    if not distribution_root:
        raise RuntimeError("JY_NAS_DISTRIBUTION_ROOT_MISSING")
    parent = pathlib.Path(distribution_root) / (title + "-closed-loop-" + stamp)
    parent.mkdir(parents=True, exist_ok=False)
    versions = []
    version_identities = []
    explicit_names = {row["nas_target"]: pathlib.Path(row["delivery_path"]).name
                      for row in done.get("distribution_receipts") or [] if row.get("delivery_path")}
    for index, raw in enumerate(links, 1):
        source = pathlib.Path(raw)
        if not source.is_dir():
            raise RuntimeError("NAS_DRAFT_MISSING:" + raw)
        target = parent / explicit_names.get(raw, "版本%d" % index)
        archived = archive_shared_copy(source, target)
        copied_identity = archived['tree_identity']
        check = package_check(target)
        if not check.get("ok"):
            raise RuntimeError("GROUPED_PACKAGE_INVALID:%s:%s" % (target, check.get("issues")))
        versions.append(str(target))
        version_identities.append(copied_identity)
    receipt = {
        "record_id": task.get("record_id"),
        "parent_folder": str(parent),
        "versions": versions,
        "source_links": links,
        "self_contained_versions": True,
        "policy_id": rules["policy_id"],
        "policy_version": rules["policy_version"],
        "verified": True,
        "version_identities": version_identities,
        "receipt_hash": digest({"parent_folder": str(parent), "versions": versions,
                                "source_links": links, "version_identities": version_identities}),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    write_json(done_path.parent / "distribution_receipt.json", receipt)
    done["nas_parent_folder"] = str(parent)
    done["nas_links"] = [str(parent)]
    done["distribution_status"] = "GROUPED_VERIFIED"
    write_json(done_path, done)
    return receipt


def _table_readback_cells(response: dict[str, Any], record_id: str) -> dict[str, Any]:
    data = response.get('data')
    if not isinstance(data, dict) or data.get('has_more'):
        return {}
    ids, fields, rows = data.get('record_id_list'), data.get('fields'), data.get('data')
    if (ids != [record_id] or not isinstance(fields, list) or len(set(fields)) != len(fields)
            or not isinstance(rows, list) or len(rows) != 1
            or not isinstance(rows[0], list) or len(rows[0]) != len(fields)):
        return {}
    return dict(zip(fields, rows[0]))


def _table_cell_matches(field: str, actual: Any, expected: Any) -> bool:
    if field == '草稿文件' and isinstance(actual, str):
        match = re.fullmatch(r'\[([^\]]+)\]\(([^)]+)\)', actual)
        if match:
            target = match[2]
            if target.startswith('http://\\\\'):
                target = target[7:]
            elif isinstance(expected, str) and expected.startswith('\\\\'):
                try:
                    url = urlsplit(target)
                except ValueError:
                    return False
                if url.scheme in {'http', 'https'} and url.netloc and not (url.query or url.fragment):
                    target = '\\\\' + url.netloc + unquote(url.path).replace('/', '\\')
            return match[1] == expected and target == expected
    return actual == expected


def _catalog_bound_aliases(cells: dict, task: dict) -> set[str]:
    """Require an operator-pinned original sheet and frozen metadata before matching a local name."""
    profile = os.environ.get("JY_CATALOG_ORDER_EVIDENCE")
    if not profile or task.get("category") not in {"weipin", "zhipin"}:
        return set()
    from tools.acceptance import evaluation as pe
    try:
        index = read_json(pathlib.Path(profile))
        key = task["record_id"]
        proof = index["orders"][key]
        if proof["metadata"] != pe.digest({k: v for k, v in task.items() if k != "catalog_draft"}):
            return set()
        snapshot = pathlib.Path(index["snapshot"])
        if pe.file_hash(snapshot) != index["sha256"]:
            return set()
        source = read_json(snapshot)
        data = source["data"]
        ids, fields = data["record_id_list"], data["fields"]
        if (source["ok"] is not True or ids.count(key) != 1 or len(set(fields)) != len(fields)
                or len(ids) != len(data["data"])):
            return set()
        original = dict(zip(fields, data["data"][ids.index(key)], strict=True))
        aliases = set()
        title = original["视频标题"]
        if (task["category"] == "weipin" and title and cells["视频标题"] == title
                and task["title"] == f"{title}-任务{task['row']}"):
            aliases.add("视频标题")
        if (original["BGM名称"] in (None, "") and cells["BGM名称"] in (None, "")
                and task.get("bgm") and pathlib.Path(task["bgm"]).is_absolute()):
            edl = read_json(pathlib.Path(task["catalog_draft"]["edl"]))
            receipt = pathlib.Path(edl["provenance"]["bgm_receipt"])
            music = pathlib.Path(edl["music"]["file"])
            binding = read_json(receipt)
            if (binding["status"] == "BGM_PREPARED" and binding["task_id"] == task["task_id"]
                    and binding["selected"]["selection_mode"] == "explicit_path"
                    and pathlib.Path(binding["selected"]["path"]).samefile(task["bgm"])
                    and pathlib.Path(binding["path"]).samefile(music)
                    and pe.file_hash(receipt) == proof["receipt"] and pe.file_hash(music) == proof["music"]):
                aliases.add("BGM名称")
        return aliases
    except (TypeError, ValueError, OSError, KeyError, IndexError, AttributeError):
        return set()


def _catalog_order_conflict(cells: dict, task: dict, parent: str) -> list[str]:
    changed = []
    expected = {"脚本文案": "script", "视频标题": "title", "配音名称": "voice"}
    for field, key in expected.items():
        if key in task and cells.get(field) != task[key]:
            changed.append(field)
    if task.get("material_dir"):
        value = cells.get("分镜素材")
        if not _table_cell_matches("草稿文件", value, task["material_dir"]):
            changed.append("分镜素材")
    destination = cells.get("草稿文件")
    same_destination = bool(destination) and _table_cell_matches("草稿文件", destination, parent)
    if (destination or "已完成" in (cells.get("任务状态") or [])) and not same_destination:
        changed.append("草稿文件")
    if not same_destination and "bgm" in task and (cells.get("BGM名称") or "") != (task["bgm"] or ""):
        changed.append("BGM名称")
    if changed:
        aliases = _catalog_bound_aliases(cells, task)
        return [field for field in changed if field not in aliases]
    return changed


def _approved_table_patch(task, done, target, prior, patch):
    """An operator may reconcile an exact rejected write, never authorize an order from the queue."""
    source = os.environ.get("JY_CATALOG_TABLE_APPROVAL")
    if not source or not task.get("catalog_draft") or task.get("category") not in {"zhipin", "weipin"}:
        return None
    try:
        order = read_json(pathlib.Path(source))["orders"][task["record_id"]]
        task_hash = digest(task)
        fields = order["fields"]
        allowed = {"脚本文案", "BGM名称", "草稿文件"}
        original = order["original"]
        if (not isinstance(original, dict) or not isinstance(fields, list) or not fields
                or not set(fields) <= allowed or not set(fields) <= original.keys()
                or not isinstance(order["authorization"], str) or not order["authorization"].strip()
                or not done.get("run_id") or order["run_id"] != done["run_id"]
                or order["task_identity"] != task_hash or order["target_identity"] != target
                or order["destination"] != patch["草稿文件"]
                or not order["destination"] or order["record_id"] != task["record_id"]
                or not {"视频标题", "配音名称", "脚本文案", "分镜素材", "草稿文件", "BGM名称",
                        "任务状态", "成片状态"} <= original.keys()
                or prior.get("task_identity") != task_hash or prior.get("target_identity") != target
                or prior.get("record_id") != task["record_id"]):
            raise ValueError
        # Preserve the decision on readback-only retries. Never send a second write for a lost read.
        if not prior.get("approval_identity"):
            if (prior.get("status") != "TABLE_ORDER_CHANGED" or prior.get("write_acknowledged") is not False
                    or set(prior["mismatched_fields"]) != set(fields) or prior["patch"] != patch):
                raise ValueError
        elif prior["approval_identity"] != digest(order):
            raise ValueError
        return order
    except (AttributeError, OSError, TypeError, KeyError, ValueError) as exc:
        raise ValueError("TABLE_APPROVAL_MISMATCH") from exc


def table_update(task_path: pathlib.Path, done_path: pathlib.Path, policy_path: pathlib.Path) -> dict[str, Any]:
    rules = policy(policy_path)
    task = read_json(task_path)
    done = read_json(done_path)
    audit_result = audit(task_path, done_path, policy_path)
    if not audit_result.get("eligible"):
        return {"ok": False, "status": "BLOCKED", "audit": audit_result}
    parent = str(done.get("nas_parent_folder") or (done.get("nas_links") or [""])[0]).strip()
    if not parent:
        return {"ok": False, "status": "BLOCKED", "reason": "NAS_PARENT_MISSING"}
    record_id = str(task.get("record_id") or "").strip()
    task_id = str(task.get("task_id") or record_id).strip()
    film_status = rules["table_write"]["revision_status"] if task.get("rev") or task.get("issue") else rules["table_write"]["initial_success_status"]
    patch = {"草稿文件": parent, "任务状态": ["已完成"], "成片状态": [film_status]}
    from tools.native_drafts import bgm_title
    titles = []
    for name in done.get('local_only_drafts') or done.get('drafts') or []:
        source = pathlib.Path(name)
        if not source.is_absolute():
            source = DRAFTS / source
        title = bgm_title(source)
        if title and title not in titles:
            titles.append(title)
    if not titles and task.get("catalog_draft"):
        edl = read_json(pathlib.Path(task["catalog_draft"]["edl"]))
        receipt_path = (edl.get("provenance") or {}).get("bgm_receipt")
        if receipt_path:
            selected = read_json(pathlib.Path(receipt_path)).get("selected") or {}
            if selected.get("title"):
                titles.append(selected["title"])
    if titles:
        patch['BGM名称'] = '\n'.join(titles)
    token_env = str(rules["table_write"].get("base_token_env") or "LARK_BASE_TOKEN")
    base_token = str(task.get('lark_base_token') or os.environ.get(token_env, '')).strip()
    if not base_token:
        return {"ok": False, "status": "BLOCKED", "reason": "LARK_BASE_TOKEN_MISSING", "record_id": record_id, "task_id": task_id}
    table_id = str(task.get('lark_table_id') or rules["table_write"].get("table_id") or os.environ.get(DEFAULT_TABLE_ENV, "")).strip()
    if not table_id:
        return {"ok": False, "status": "BLOCKED", "reason": "LARK_TABLE_ID_MISSING", "record_id": record_id, "task_id": task_id}
    profile = os.environ.get("LARK_PROFILE", "").strip()
    receipt_path = done_path.parent / 'table_update_receipt.json'
    target_identity = digest({'base': base_token, 'table': table_id, 'actor': lark_actor(), 'profile': profile})
    task_identity = digest(task)
    previous = read_json(receipt_path)
    try:
        approval = _approved_table_patch(task, done, target_identity, previous, patch)
    except ValueError:
        return {"ok": False, "status": "TABLE_APPROVAL_MISMATCH", "record_id": record_id}
    if (previous.get("approval_identity") and previous.get("task_identity") == task_identity
            and previous.get("target_identity") == target_identity and not approval):
        return {"ok": False, "status": "TABLE_APPROVAL_REQUIRED", "record_id": record_id}
    if approval:
        patch.pop("BGM名称", None)
    payload = {"update_records": {record_id: patch}}
    arguments = ["base", "+record-batch-update", "--base-token", base_token, "--table-id", table_id, "--as", lark_actor(), "--json", json.dumps(payload, ensure_ascii=False)]
    from tools.lark_command import command as lark_command
    try:
        command = lark_command(arguments, executable=lark_cli_executable(), profile=profile)
    except RuntimeError as exc:
        return {'ok': False, 'status': 'BLOCKED', 'reason': str(exc), 'record_id': record_id, 'task_id': task_id}
    ack = (previous.get('write_acknowledged') is True and previous.get('record_id') == record_id
           and previous.get('patch') == patch and previous.get('target_identity') == target_identity
           and previous.get('task_identity') == task_identity)
    receipt = {'ok': False, 'record_id': record_id, 'task_id': task_id, 'patch': patch,
               'target_identity': target_identity, 'task_identity': task_identity, 'write_acknowledged': ack,
               'readback_verified': False, 'retryable': True, 'resume_stage': 'qc', 'phase': 'delivery',
               'next_action': 'retry_table_readback', 'created_at': time.strftime('%Y-%m-%d %H:%M:%S')}
    read_args = ['base', '+record-get', '--base-token', base_token, '--table-id', table_id,
                 '--as', lark_actor(), '--format', 'json', '--record-id', record_id]
    if approval:
        receipt["approval_identity"] = digest(approval)
        receipt["original_conflicts"] = approval["fields"]
    if task.get("catalog_draft") and not ack:
        look = lark_command(read_args, executable=lark_cli_executable(), profile=profile)
        try:
            response = subprocess.run(look, capture_output=True, text=True, encoding='utf-8',
                                      errors='replace', timeout=30)
            content = json.loads(response.stdout or '{}')
            cells = _table_readback_cells(content, record_id) if (
                response.returncode == 0 and isinstance(content, dict) and content.get('ok') is True) else {}
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            cells = {}
        conflicts = _catalog_order_conflict(cells, task, parent) if cells else []
        if approval and cells:
            if cells != approval["original"] or set(conflicts) != set(approval["fields"]):
                return {"ok": False, "status": "TABLE_APPROVAL_STALE", "record_id": record_id}
            # Re-read the entire order, including fields the patch does not touch.
            try:
                again = subprocess.run(look, capture_output=True, text=True, encoding="utf-8",
                                       errors="replace", timeout=30)
                value = json.loads(again.stdout or "{}")
                if (again.returncode or not isinstance(value, dict) or value.get("ok") is not True
                        or _table_readback_cells(value, record_id) != cells):
                    raise ValueError
            except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
                return {"ok": False, "status": "TABLE_APPROVAL_STALE", "record_id": record_id}
            conflicts = []
        if not cells or conflicts:
            receipt.update(status='TABLE_ORDER_CHANGED' if cells else 'TABLE_ORDER_READ_FAILED',
                           mismatched_fields=conflicts, retryable=not cells,
                           next_action='refresh_order' if cells else 'retry_table_update')
            write_json(receipt_path, receipt)
            return receipt
    if not ack:
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
            response = json.loads(result.stdout or '{}')
            ack = result.returncode == 0 and isinstance(response, dict) and response.get('ok') is True
            receipt['returncode'] = result.returncode
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            ack = False
        receipt['write_acknowledged'] = ack
        if not ack:
            receipt.update(status='TABLE_UPDATE_FAILED', next_action='retry_table_update')
            write_json(receipt_path, receipt)
            return receipt
        write_json(receipt_path, receipt)
    for field in patch:
        read_args.extend(['--field-id', field])
    read_command = lark_command(read_args, executable=lark_cli_executable(), profile=profile)
    for attempt in range(3):
        receipt['readback_attempts'] = attempt + 1
        try:
            result = subprocess.run(read_command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20)
            response = json.loads(result.stdout or '{}')
            valid = result.returncode == 0 and isinstance(response, dict) and response.get('ok') is True
            cells = _table_readback_cells(response, record_id) if valid else {}
            mismatches = [field for field, value in patch.items()
                          if field not in cells or not _table_cell_matches(field, cells[field], value)]
            receipt.update(status='TABLE_READBACK_MISMATCH' if valid else 'TABLE_READBACK_FAILED',
                           mismatched_fields=mismatches)
            if valid and not mismatches:
                receipt.update(ok=True, status='TABLE_UPDATE_VERIFIED', readback_verified=True,
                               retryable=False, next_action='none')
                break
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            receipt.update(status='TABLE_READBACK_FAILED', mismatched_fields=list(patch))
        if attempt < 2:
            time.sleep(1)
    write_json(receipt_path, receipt)
    return receipt


def _failure_summary(done: dict[str, Any]) -> str:
    rows = done.get("failures") or []
    parts: list[str] = []
    if isinstance(rows, list):
        for row in rows[:3]:
            if not isinstance(row, dict):
                continue
            phase = str(row.get("phase") or row.get("type") or "failure").strip()
            message = " ".join(str(row.get("message") or "").split())
            if message:
                parts.append(f"{phase}: {message[:300]}")
    error = " ".join(str(done.get("error") or "").split())
    if error and not parts:
        parts.append(error[:500])
    return "；".join(parts) or "未提供结构化失败原因，详见任务 work 目录证据"


def failure_update(task_path: pathlib.Path, done_path: pathlib.Path,
                   policy_path: pathlib.Path) -> dict[str, Any]:
    task = read_json(task_path)
    done = read_json(done_path)
    record_id = str(task.get("record_id") or done.get("record_id") or "").strip()
    task_id = str(task.get("task_id") or record_id).strip()
    status = str(done.get("status") or "ERROR").upper()
    try:
        preview = delivery_gate.preview_requested(task, done)
    except ValueError:
        preview = True
    if preview:
        receipt = {"ok": False, "status": "SKIPPED", "reason": "PREVIEW_OR_INVALID_MODE_NO_WRITEBACK",
                   "record_id": record_id, "task_id": task_id}
        write_json(done_path.parent / "failure_notification_receipt.json", receipt)
        return receipt
    rules = policy(policy_path)
    if status in {"OK", "SUCCESS", "PREVIEW_READY"}:
        return {"ok": False, "status": "SKIPPED", "reason": "NOT_A_FAILURE", "record_id": record_id}
    failure_cfg = rules.get("failure_notification") or {}
    task_field = str(failure_cfg.get("task_status_field") or "任务状态")
    feedback_field = str(failure_cfg.get("feedback_field") or "问题反馈")
    failure_status = str(failure_cfg.get("task_status") or FAILURE_TASK_STATUS)
    summary = _failure_summary(done)
    stamp = str(done.get("finished_at") or time.strftime("%Y-%m-%d %H:%M:%S"))
    note = (f"[自动化失败回执] {stamp} | 状态={status} | 任务={task_id} | 原因={summary}")
    original_issue = str(task.get("issue") or "").strip()
    feedback = (original_issue + "\n\n" + note).strip() if original_issue else note
    fingerprint = digest({"record_id": record_id, "status": status,
                          "failures": done.get("failures") or [],
                          "error": done.get("error") or ""})
    receipt: dict[str, Any] = {
        "ok": False, "record_id": record_id, "task_id": task_id,
        "status": status, "notification_id": fingerprint,
        "patch": {task_field: [failure_status], feedback_field: feedback},
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    token_env = str(rules["table_write"].get("base_token_env") or "LARK_BASE_TOKEN")
    base_token = str(task.get('lark_base_token') or os.environ.get(token_env, '')).strip()
    table_id = str(task.get("lark_table_id") or rules["table_write"].get("table_id") or os.environ.get(DEFAULT_TABLE_ENV, "")).strip()
    if not base_token:
        receipt["reason"] = "LARK_BASE_TOKEN_MISSING"
        write_json(done_path.parent / "failure_notification_receipt.json", receipt)
        return receipt
    if not table_id:
        receipt["reason"] = "LARK_TABLE_ID_MISSING"
        write_json(done_path.parent / "failure_notification_receipt.json", receipt)
        return receipt
    delivery = read_json(done_path.parent / 'table_update_receipt.json')
    failures = done.get('failures') or []
    def pending_table_failure(row):
        if (not isinstance(row, dict) or row.get('phase') != 'closed_loop'
                or row.get('type') != 'delivery_or_table_gate'):
            return False
        import ast
        try:
            detail = (row['detail'] if 'detail' in row
                      else ast.literal_eval(row.get('message', '')))
            if not isinstance(detail, dict) or detail.get('reason') != 'TABLE_UPDATE_FAILED':
                return False
            current = (detail['table_update_receipt'] if 'table_update_receipt' in detail
                       else json.loads(detail.get('output', '')))
            return (isinstance(current, dict) and current.get('write_acknowledged') is True
                    and current.get('status') in {'TABLE_READBACK_FAILED', 'TABLE_READBACK_MISMATCH'}
                    and current == delivery)
        except (ValueError, SyntaxError, TypeError, RecursionError):
            return False
    only_delivery = (isinstance(failures, list) and bool(failures) and not done.get('error')
                     and all(pending_table_failure(row) for row in failures))
    target_identity = digest({'base': base_token, 'table': table_id, 'actor': lark_actor(),
                              'profile': os.environ.get('LARK_PROFILE', '').strip()})
    if (only_delivery and delivery.get('write_acknowledged') is True
            and delivery.get('status') in {'TABLE_READBACK_FAILED', 'TABLE_READBACK_MISMATCH'}
            and delivery.get('record_id') == record_id
            and delivery.get('task_identity') == digest(task)
            and delivery.get('target_identity') == target_identity):
        deferred = {'ok': False, 'status': 'DEFERRED', 'reason': 'DELIVERY_READBACK_PENDING',
                    'record_id': record_id, 'retryable': True, 'resume_stage': 'qc',
                    'next_action': 'retry_table_readback', 'remote_write_skipped': True}
        write_json(done_path.parent / 'failure_notification_receipt.json', deferred)
        return deferred
    arguments = ["base", "+record-batch-update", "--base-token", base_token,
               "--table-id", table_id, "--as", lark_actor(), "--json",
               json.dumps({"update_records": {record_id: receipt["patch"]}}, ensure_ascii=False)]
    profile = os.environ.get("LARK_PROFILE", "").strip()
    from tools.lark_command import command as lark_command
    try:
        command = lark_command(arguments, executable=lark_cli_executable(), profile=profile)
    except RuntimeError as exc:
        receipt['reason'] = str(exc)
        write_json(done_path.parent / 'failure_notification_receipt.json', receipt)
        return receipt
    if (delivery.get('write_acknowledged') is True
            and delivery.get('record_id') == record_id
            and delivery.get('target_identity') == target_identity):
        delivery.update(write_acknowledged=False, readback_verified=False,
                        status='TABLE_ACK_INVALIDATED_BY_FAILURE_UPDATE', ok=False,
                        retryable=True, next_action='retry_table_update')
        write_json(done_path.parent / 'table_update_receipt.json', delivery)
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=60)
        raw = (result.stdout or result.stderr or "")[-4000:]
        try:
            response = json.loads(raw)
        except (ValueError, TypeError):
            response = {}
        receipt["ok"] = result.returncode == 0 and response.get("ok") is True
        receipt["returncode"] = result.returncode
        receipt["response"] = response if response else raw
    except (OSError, subprocess.SubprocessError) as exc:
        receipt["reason"] = str(exc)
    if not receipt["ok"] and failure_cfg.get("feedback_only_fallback", True):
        fallback_payload = {"update_records": {record_id: {feedback_field: feedback}}}
        fallback_cmd = list(command)
        fallback_cmd[-1] = json.dumps(fallback_payload, ensure_ascii=False)
        try:
            fallback = subprocess.run(fallback_cmd, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=60)
            raw = (fallback.stdout or fallback.stderr or "")[-4000:]
            try:
                response = json.loads(raw)
            except (ValueError, TypeError):
                response = {}
            receipt["feedback_only_ok"] = fallback.returncode == 0 and response.get("ok") is True
            receipt["feedback_only_response"] = response if response else raw
        except (OSError, subprocess.SubprocessError) as exc:
            receipt["feedback_only_ok"] = False
            receipt["feedback_only_response"] = str(exc)
    write_json(done_path.parent / "failure_notification_receipt.json", receipt)
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("audit", "archive-parent", "table-update", "failure-update"))
    parser.add_argument("--task-json", required=True, type=pathlib.Path)
    parser.add_argument("--done-json", required=True, type=pathlib.Path)
    parser.add_argument("--policy", type=pathlib.Path, default=DEFAULT_POLICY)
    args = parser.parse_args()
    try:
        if args.command == "audit":
            result = audit(args.task_json, args.done_json, args.policy)
        elif args.command == "archive-parent":
            result = archive_parent(args.task_json, args.done_json, args.policy)
        elif args.command == "table-update":
            result = table_update(args.task_json, args.done_json, args.policy)
        else:
            result = failure_update(args.task_json, args.done_json, args.policy)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("eligible", result.get("ok", True)) else 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
