from __future__ import annotations

import argparse
import json
from pathlib import Path

from .. import ai_editor_contract as contract
from . import evidence_store as store
from . import vision_analyzer as vision


def read(path):
    return Path(path).read_text(encoding="utf-8-sig")


def import_qc(manifest, report, path):
    raise RuntimeError("QC_MODULE_REMOVED")


def import_product(manifest, analysis, path, frozen):
    sources = {str(Path(s["path"]).resolve()):s for s in analysis["material_cache"]["source_inventory"]}
    for shot in analysis.get("shots", []):
        source = str(Path(shot["video"]).resolve())
        if (contract.source_identity(source) != sources.get(source) or
                vision._vision_cache_key(manifest, shot) != shot.get("analysis_cache_key")):
            raise ValueError("HISTORICAL_OBSERVATION_IDENTITY_MISMATCH")
    from .evidence_media import seed
    seed(manifest, analysis, vision._vision_cache_path(Path(path).parent).parent, frozen)
    store.index_analysis(manifest, analysis, path)


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("kind",choices=["product","qc","review"])
    cli.add_argument("--manifest", type=Path, required=True)
    cli.add_argument("--report", type=Path, required=True)
    cli.add_argument("--contract", type=Path, help="Frozen input SHA-256 contract for historical product or review")
    args = cli.parse_args()
    if args.kind in ("product","review") and not args.contract:
        cli.error("--contract is required for historical product or review")
    manifest, report = (json.loads(read(p)) for p in (args.manifest,args.report))
    if args.kind == "qc":
        count = import_qc(manifest,report,args.report)
    elif args.kind == "product":
        import_product(manifest, report, args.report, json.loads(read(args.contract)))
        count = len(report["shots"])
    else:
        count = import_reviews(manifest, report, args.report, json.loads(read(args.contract)))
    print(json.dumps({"kind":args.kind,"admitted":count},ensure_ascii=False))


def import_reviews(manifest, plan, path, frozen):
    frozen = dict(frozen)
    if frozen.pop("contract_hash", "") != "sha256:" + contract.digest(frozen):
        raise ValueError("FROZEN_MATERIAL_CONTRACT_INVALID")
    hashes = {str(Path(x["path"]).resolve()):x["sha256"] for x in frozen["inputs"]}
    info = plan.get("identity") or {}
    cfg = vision._qwen_settings() if vision._vision_transport() == "qwen" else vision._volc_settings()
    if (info.get("model") != cfg["model"] or info.get("policy_version") != contract.POLICY_VERSION
            or info.get("editorial_rules") != contract.rules_identity(manifest)):
        return 0
    task_file = next((parent/"task.json" for parent in path.parents if (parent/"task.json").is_file()), None)
    task = json.loads(read(task_file)) if task_file else {}
    if (contract.digest(task) != frozen.get("task_sha256") or task.get("record_id") != frozen.get("task_id")
            or not task.get("product") or task.get("product") != manifest.get("product")):
        return 0
    allowed = {str(Path(p).resolve()) for p in manifest.get("material_sources", [])}
    count = 0
    for sentence in plan.get("sentences") or []:
        for review in plan.get("reviews", {}).get(str(sentence.get("index")), []):
            sig = review.get("source_identity") or {}
            source = sig.get("path")
            if (source in allowed and Path(source).is_file() and contract.source_identity(source) == sig
                    and Path(review.get("sheet") or "").is_file() and review.get("review_window_us")
                    and review.get("observation") and hashes.get(source) == store.identity(source)):
                reviewed = {**review,"source_sha256":hashes[source],"completed_dense_review":False}
                store.remember_review(manifest,sentence,{"video":source},reviewed)
                count += 1
    return count


if __name__ == "__main__":
    main()
