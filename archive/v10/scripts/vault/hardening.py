"""预演、近重复候选与同名冲突诊断；候选绝不自动并入确定关系。"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import core


def _shingles(text: str, n: int = 3) -> set[str]:
    compact = re.sub(r"\s+", " ", text.casefold()).strip()
    return {compact[i : i + n] for i in range(max(0, len(compact) - n + 1))} if len(compact) >= n else set()


def enrich_hardening(
    result: dict[str, Any],
    inp: Path,
    out: Path,
    policy: dict[str, Any],
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    manifests = out / "manifests"
    docs = [d for d in result["documents"] if d.get("library_relpath")]
    entries = core.read_jsonl(manifests / "entries.jsonl")
    segments = core.read_jsonl(manifests / "segments.jsonl")
    extraction = core.read_jsonl(manifests / "extraction.jsonl")
    text_by_doc: dict[str, list[str]] = defaultdict(list)
    for s in segments:
        text_by_doc[s["doc_id"]].append(s["text"])
    texts = {d["doc_id"]: "\n".join(text_by_doc.get(d["doc_id"], [])) for d in docs}

    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        by_name[os.path.basename(e["source_relpath"]).casefold()].append(e)
    same_name_conflicts: list[dict[str, Any]] = []
    for lname, rows in sorted(by_name.items()):
        shas = sorted({r["source_sha256"] for r in rows})
        if len(rows) > 1 and len(shas) > 1:
            same_name_conflicts.append({
                "basename": rows[0]["source_relpath"].split("/")[-1],
                "doc_ids": sorted({r["doc_id"] for r in rows}),
                "sha256s": shas,
                "entries": [{"entry_id": r["entry_id"], "source_relpath": r["source_relpath"], "doc_id": r["doc_id"], "library_relpath": r["library_relpath"]} for r in rows],
                "resolution": "both retained; first uses plain sanitized name, other different-content name gets __<sha8> suffix; no overwrite",
                "resolved_in_library": all(r.get("library_relpath") for r in rows) and len({r["library_relpath"] for r in rows}) == len(rows),
            })
    near: list[dict[str, Any]] = []
    cand_docs = [d for d in docs if len(texts.get(d["doc_id"], "").strip()) >= 24]
    for i in range(len(cand_docs)):
        for j in range(i + 1, len(cand_docs)):
            a, b = cand_docs[i], cand_docs[j]
            if a["sha256"] == b["sha256"]:
                continue
            sa, sb = _shingles(texts[a["doc_id"]]), _shingles(texts[b["doc_id"]])
            if not sa or not sb:
                continue
            inter = len(sa & sb)
            union = len(sa | sb)
            sim = round(inter / union, 4) if union else 0.0
            if sim >= 0.62 and inter >= 12:
                near.append({
                    "candidate_only": True,
                    "doc_a": a["doc_id"], "doc_b": b["doc_id"],
                    "similarity_jaccard_char3": sim, "shared_shingles": inter,
                    "sha_equal": False,
                    "basis": "字符三元组 Jaccard 相似度；只是复核线索，不是字节相同证据，也不自动生成版本边",
                    "action": "NONE_AUTOMATIC; 人工决定是否同一作品修订、补充或无关",
                })
    near.sort(key=lambda x: (-x["similarity_jaccard_char3"], x["doc_a"], x["doc_b"]))
    empty_files = [e["source_relpath"] for e in entries if e.get("size") == 0]
    truncated = [r["doc_id"] for r in extraction if r.get("truncated")]
    non_ok = [{"doc_id": r["doc_id"], "library_relpath": r["library_relpath"], "status": r["status"], "warnings": r.get("warnings", [])} for r in extraction if r["status"] != "ok"]
    value_conflicts = core.read_json(manifests / "value_conflicts.json").get("conflicts", []) if (manifests / "value_conflicts.json").is_file() else []
    doc_conflicts = {
        "schema": 1,
        "candidate_only_notice": "near_duplicates 只是候选；exact_duplicate_groups 才是内容相同事实；冲突未被自动合并",
        "basis": {"near_duplicates": "Jaccard(char 3-grams)>=0.62 且共享三元组>=12；长度>=24 字符；仅文本可用文档", "same_name": "basename 相同且 SHA-256 集合多于一个", "exact": "SHA-256 与字节数完全一致"},
        "exact_duplicate_groups": result.get("duplicates", []),
        "same_name_conflicts": same_name_conflicts,
        "near_duplicates": near[:100],
        "value_conflicts": value_conflicts,
        "empty_files": empty_files,
        "truncated_extraction_doc_ids": truncated,
        "extraction_not_ok": non_ok,
        "all_candidate_relationships_require_human_review": [x["doc_a"] + " ↔ " + x["doc_b"] for x in near],
    }
    core.dump_json(manifests / "conflicts.json", doc_conflicts)
    result["conflicts"] = {
        "path": "manifests/conflicts.json",
        "exact_duplicate_groups": len(result.get("duplicates", [])),
        "same_name_conflicts": len(same_name_conflicts),
        "near_duplicate_candidates": len(near),
        "value_conflicts": len(value_conflicts),
        "empty_files": len(empty_files),
        "truncated_extractions": len(truncated),
        "extraction_non_ok": len(non_ok),
    }
    result["summary"]["same_name_conflicts"] = len(same_name_conflicts)
    result["summary"]["near_duplicate_candidates"] = len(near)
    result["summary"]["value_conflicts"] = len(value_conflicts)
    result["summary"]["empty_files"] = len(empty_files)
    if "manifests/conflicts.json" not in result["artifacts"]:
        result["artifacts"].append("manifests/conflicts.json")
    result.setdefault("capabilities_added", []).append(f"边界诊断：{len(near)} 对近重复候选、{len(same_name_conflicts)} 组同名异内容冲突；候选均未自动合并")
    core.add_operation(operations, "conflict_candidates_analyzed", "manifests/conflicts.json", "recorded", near_duplicates=len(near), same_name_conflicts=len(same_name_conflicts))
    return result


def plan_run(
    *,
    input_root: str | os.PathLike[str],
    output_root: str | os.PathLike[str],
    work_root: str | os.PathLike[str],
    case_path: str | None = None,
    policy_path: str | None = None,
) -> dict[str, Any]:
    """只做权限元数据盘点和分类预演；不读取候选内容、不创建输出目录、不复制。"""
    inp = Path(input_root).expanduser().absolute()
    out = Path(output_root).expanduser().absolute()
    work = Path(work_root).expanduser().absolute()
    if not inp.is_dir() or inp.is_symlink() or not core.has_read_permission(inp, is_dir=True):
        raise core.StewardError("输入目录不存在、是符号链接或无读取权限")
    cp, case, task_text, case_issues = core.find_case_and_task(inp, case_path)
    case_id = core.extract_case_id(case, inp)
    policy, pmeta = core.resolve_policy(inp, cp, case, policy_path, task_text)
    reserved = set(core.CONTROL_REL)
    if cp is not None:
        try:
            reserved.add(cp.resolve().relative_to(inp.resolve()).as_posix())
        except (ValueError, OSError):
            pass
    if pmeta.get("source_path"):
        try:
            reserved.add(Path(pmeta["source_path"]).resolve().relative_to(inp.resolve()).as_posix())
        except (ValueError, OSError):
            pass
    inventory, candidates, disc_issues = core.discover_inputs(inp, policy, reserved, [out, work])
    plan_rows = []
    for row in sorted(candidates, key=lambda r: r["path"]):
        cat_id, cat_dir = core.classify_doc(policy, row["path"])
        plan_rows.append({
            "source_relpath": row["path"], "size": row.get("size"), "permission_checked": True,
            "category_id": cat_id, "category_dir": cat_dir,
            "planned_basename": core.sanitize_basename(os.path.basename(row["path"])),
            "content_hash": "not_computed_in_plan", "note": "实际落库名在 run 时按 SHA-256 去重与同名冲突后确定",
        })
    counts = {
        "inventory_rows": len(inventory), "readable_candidates": len(candidates),
        "permission_denied": sum(1 for i in disc_issues if i["code"] == "permission_denied"),
        "policy_excluded": sum(1 for r in inventory if r.get("reason") == "policy_excluded"),
        "symlinks_not_followed": sum(1 for r in inventory if r.get("reason") == "symlink_not_followed"),
        "candidate_total_bytes": sum(int(r.get("size") or 0) for r in candidates),
    }
    plan = {
        "schema": 1, "mode": "dry_run", "generated_at": core.now_utc(), "case_id": case_id,
        "wrote_library": False, "content_read": False, "output_dir_created": False,
        "input_root": str(inp), "output_root": str(out), "work_root": str(work),
        "policy_source": pmeta["source"], "policy_template_dirs": pmeta["template_dirs"],
        "counts": counts, "candidates": plan_rows,
        "issues": case_issues + disc_issues,
        "next_step": "确认模板、权限边界与规模后运行 run；本文件不是落库完成证据",
    }
    work.mkdir(parents=True, exist_ok=True)
    plan_path = work / "plan.json"
    core.dump_json(plan_path, plan)
    return plan
