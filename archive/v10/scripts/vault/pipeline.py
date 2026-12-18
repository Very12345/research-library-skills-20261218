"""主流水线：先落库，再按版本启用分析、检索、归档和恢复。"""
from __future__ import annotations

import os
import json
import shutil
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

from . import core
from .version import CAPABILITIES, VERSION, enabled


def _doc_sort_key(item: dict[str, Any]) -> tuple[int, str]:
    path = item["path"]
    return (path.count("/"), path)


def _summary_base(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": 1,
        "skill": "research-vault-steward",
        "skill_version": VERSION,
        "generated_at": core.now_utc(),
        "case_id": result["case_id"],
        "input_id": result["case_id"],
        "status": result["status"],
        "summary": result["summary"],
        "output_contract": result.get("output_contract"),
        "workorder": result.get("workorder"),
        "counts": result.get("summary"),
        "issues": result.get("issues", []),
        "checks": result.get("checks", []),
        "uncertainty": result.get("uncertainty", []),
        "artifacts": result.get("artifacts", []),
    }


def run(
    *,
    input_root: str | os.PathLike[str],
    output_root: str | os.PathLike[str],
    work_root: str | os.PathLike[str],
    case_path: str | None = None,
    policy_path: str | None = None,
) -> dict[str, Any]:
    started = time.time()
    inp = Path(input_root).expanduser().absolute()
    out = Path(output_root).expanduser().absolute()
    work = Path(work_root).expanduser().absolute()
    if not inp.exists() or not inp.is_dir():
        raise core.StewardError(f"输入目录不存在或不是目录：{inp}")
    if inp.is_symlink():
        raise core.StewardError("输入根目录是符号链接；请传入明确的已授权目录")
    if not core.has_read_permission(inp, is_dir=True):
        raise core.StewardError("输入根目录读取权限检查未通过；未尝试读取内容")
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    if out.is_symlink() or work.is_symlink():
        raise core.StewardError("输出或工作根目录不能是符号链接")
    journal_path = work / "state" / "journal.jsonl"

    def journal(event: str, **fields: Any) -> None:
        if not enabled("verify"):
            return
        journal_path.parent.mkdir(parents=True, exist_ok=True)
        with open(journal_path, "a", encoding="utf-8", newline="\n") as jf:
            jf.write(json.dumps({"at": core.now_utc(), "event": event, **fields}, ensure_ascii=False) + "\n")

    stripped_work = work / "staging"
    if stripped_work.exists() and not stripped_work.is_symlink():
        core.safe_rmtree_under(work, stripped_work)
    operations: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    warnings: list[str] = []
    core.add_operation(operations, "run_started", str(inp), "started", version=VERSION)

    cp, case, task_text, case_issues = core.find_case_and_task(inp, case_path)
    issues.extend(case_issues)
    case_id = core.extract_case_id(case, inp)
    journal("run_started", version=VERSION, input=str(inp), case_id=case_id)
    policy, policy_meta = core.resolve_policy(inp, cp, case, policy_path, task_text)
    operations.append({"at": core.now_utc(), "action": "workorder_and_policy_loaded", "target": "case.json", "result": policy_meta["source"], "details": {"case_id": case_id}})

    reserved = set(core.CONTROL_REL)
    if cp is not None:
        try:
            reserved.add(cp.resolve().relative_to(inp.resolve()).as_posix())
        except (ValueError, OSError):
            pass
    if policy_meta.get("source_path"):
        try:
            reserved.add(Path(policy_meta["source_path"]).resolve().relative_to(inp.resolve()).as_posix())
        except (ValueError, OSError):
            pass
    if policy_meta["source"] == "input:library_policy.json":
        reserved.add("library_policy.json")

    inventory, candidates, disc_issues = core.discover_inputs(inp, policy, reserved, [out, work])
    issues.extend(disc_issues)
    core.add_operation(operations, "inventory_completed", str(inp), "recorded", candidates=len(candidates), inventory_rows=len(inventory))
    hashed = core.hash_candidates(inp, inventory, issues)
    journal("stage_completed", stage="inventory_and_hash", hashed=len(hashed), issues=len(issues))
    core.add_operation(operations, "hashing_completed", "candidate files", "recorded", hashed=len(hashed))

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in hashed:
        grouped[item["sha256"]].append(item)
    docs: list[dict[str, Any]] = []
    for digest in sorted(grouped):
        sources = sorted(grouped[digest], key=_doc_sort_key)
        canonical = sources[0]
        cat_id, cat_dir = core.classify_doc(policy, canonical["path"])
        plans=policy.get("placements",{})
        selected=[(s,plans[s['path']]) for s in sources if s['path'] in plans]
        if selected:
            choices=set()
            for s,rule in selected:
                if not isinstance(rule,dict): continue
                folder=rule.get("dir","")
                why=rule.get("source","")
                term=rule.get("retention","")
                if not all(isinstance(x,str) for x in (folder,why,term)) or not why.strip() or not folder or any(c in folder for c in (chr(92),':',chr(0))) or any(part in ('','.','..') or part!=core.sanitize_basename(part) for part in folder.split('/')):
                    continue
                choices.add((folder,term))
            if len(choices)==1 and all(isinstance(r,dict) and r.get("source") and (r.get("dir"),r.get("retention","")) in choices for s,r in selected):
                canonical=selected[0][0]
                cat_id="explicit-placement"
                cat_dir,term=next(iter(choices))
                core.add_operation(operations,"placement",canonical["path"],"mapped",sha256=digest,directory=cat_dir,retention=term,provenance=[r["source"] for s,r in selected])
            else:
                issues.append({"severity":"blocking","code":"placement_conflict","path":canonical["path"],"message":"相同内容有冲突、未标出处或非法目录，保留默认归类，待核对"})
        docs.append(
            {
                "doc_id": "D-" + digest[:12],
                "sha256": digest,
                "size": canonical["size"],
                "category_id": cat_id,
                "category_dir": cat_dir,
                "canonical_source": canonical["path"],
                "sources": sources,
                "copy_status": "pending",
                "library_relpath": None,
                "stored_sha256": None,
            }
        )

    lib_root = out / "library"
    stage_root = out / ".staging"
    if stage_root.exists() and not stage_root.is_symlink():
        core.safe_rmtree_under(out, stage_root)
    stage_root.mkdir(exist_ok=True)

    for doc in docs:
        digest = doc["sha256"]
        canonical_rel = doc["canonical_source"]
        source_path = inp / Path(*PurePosixPath(canonical_rel).parts)
        try:
            # 已做过权限预检；复制前再确认，避免在盘点后被替换成链接。
            if source_path.is_symlink() or not core.has_read_permission(source_path):
                raise PermissionError("源文件权限在复制前失效")
            rel, action = core.allocate_destination(out, doc["category_dir"], source_path.name, digest)
            target = core.safe_join_under(out, rel)
            if action == "reuse":
                readback, _ = core.sha256_file(target)
                if readback != digest:
                    raise core.StewardError("复用的既有落库文件回读哈希不符")
                doc.update({"library_relpath": rel, "stored_sha256": readback, "copy_status": "reused_verified", "copy_action": "reused"})
                core.add_operation(operations, "file_reused_verified", rel, "verified", doc_id=doc["doc_id"], sha256=digest)
            else:
                stage = stage_root / doc["doc_id"] / core.sanitize_basename(source_path.name)
                if stage.exists():
                    stage.unlink()
                staged_digest, staged_size = core.copy_hash_stage(source_path, stage)
                if staged_digest != digest or staged_size != doc["size"]:
                    stage.unlink(missing_ok=True)
                    doc.update({"copy_status": "copy_hash_mismatch", "copy_error": "复制期间源内容变化或读取不一致"})
                    issues.append({"code": "source_changed_during_copy", "path": canonical_rel, "severity": "blocking", "message": "复制哈希与盘点哈希不一致；未落库此文件"})
                    core.add_operation(operations, "file_copy_rejected", canonical_rel, "hash_mismatch", expected=digest, actual=staged_digest)
                    continue
                os.replace(stage, target)
                readback, readback_size = core.sha256_file(target)
                if readback != digest or readback_size != doc["size"]:
                    target.unlink(missing_ok=True)
                    doc.update({"copy_status": "readback_mismatch", "copy_error": "落库后回读校验失败"})
                    issues.append({"code": "readback_mismatch", "path": rel, "severity": "blocking", "message": "落库后回读哈希不符，已移除坏副本"})
                    core.add_operation(operations, "file_readback_failed", rel, "removed", expected=digest, actual=readback)
                    continue
                doc.update({"library_relpath": rel, "stored_sha256": readback, "copy_status": "verified", "copy_action": "new"})
                core.add_operation(operations, "file_copied_and_readback_verified", rel, "verified", doc_id=doc["doc_id"], source=canonical_rel, sha256=digest, bytes=doc["size"])
        except (OSError, core.StewardError, PermissionError) as exc:
            doc.update({"copy_status": "copy_failed", "copy_error": f"{type(exc).__name__}: {exc}"})
            issues.append({"code": "copy_failed", "path": canonical_rel, "severity": "blocking", "message": f"落库失败：{type(exc).__name__}"})
            core.add_operation(operations, "file_copy_failed", canonical_rel, "failed", error_type=type(exc).__name__)
    journal("stage_completed", stage="copy_and_readback", verified=sum(1 for d in docs if d.get("copy_status") in ("verified", "reused_verified")), total=len(docs))

    # entries 与文件一一对应；内容相同的来源共享一个物理副本，但绝不丢弃其记录。
    by_path = {h["path"]: h for h in hashed}
    doc_by_sha = {d["sha256"]: d for d in docs}
    entries: list[dict[str, Any]] = []
    for path, item in sorted(by_path.items(), key=lambda kv: kv[0]):
        doc = doc_by_sha[item["sha256"]]
        is_canonical = path == doc["canonical_source"]
        disposition = "stored_canonical" if is_canonical and doc["copy_status"] in ("verified", "reused_verified") else (
            "duplicate_same_content" if doc["copy_status"] in ("verified", "reused_verified") else "copy_not_completed"
        )
        entries.append(
            {
                "entry_id": "E-" + core.sha256_text(path)[:10],
                "source_relpath": path,
                "source_sha256": item["sha256"],
                "size": item["size"],
                "mtime_ns": item["mtime_ns"],
                "mode": item["mode"],
                "doc_id": doc["doc_id"],
                "is_canonical_source": is_canonical,
                "disposition": disposition,
                "duplicate_of_doc": None if is_canonical else doc["doc_id"],
                "library_relpath": doc["library_relpath"],
            }
        )

    duplicates: list[dict[str, Any]] = []
    for doc in docs:
        if len(doc["sources"]) > 1:
            duplicates.append(
                {
                    "sha256": doc["sha256"],
                    "size": doc["size"],
                    "doc_id": doc["doc_id"],
                    "canonical_source": doc["canonical_source"],
                    "library_relpath": doc["library_relpath"],
                    "copy_sources": [s["path"] for s in sorted(doc["sources"], key=_doc_sort_key)[1:]],
                    "basis": "SHA-256 与字节数完全一致；按内容判重，不按文件名",
                    "action": "只保存一个物理副本；所有来源、别名和原路径逐条保留在 entries.jsonl",
                }
            )

    verified_docs = [d for d in docs if d["copy_status"] in ("verified", "reused_verified") and d.get("library_relpath")]
    files_rows: list[dict[str, Any]] = []
    for doc in docs:
        files_rows.append(
            {
                "doc_id": doc["doc_id"],
                "sha256": doc["sha256"],
                "stored_sha256": doc["stored_sha256"],
                "size": doc["size"],
                "category_id": doc["category_id"],
                "category_dir": doc["category_dir"],
                "library_relpath": doc["library_relpath"],
                "canonical_source": doc["canonical_source"],
                "source_count": len(doc["sources"]),
                "sources": sorted(s["path"] for s in doc["sources"]),
                "copy_status": doc["copy_status"],
                "copy_action": doc.get("copy_action"),
                "copy_error": doc.get("copy_error"),
                "access_scope": policy.get("access_scope", "未指定"),
                "retention": (policy.get("placements",{}).get(doc["canonical_source"],{}).get("retention") if doc["category_id"]=="explicit-placement" else None) or core.retention_for(policy, doc["category_dir"]),
            }
        )

    blocking = [i for i in issues if i.get("severity") == "blocking"]
    warnings.extend(i["message"] for i in issues if i.get("severity") == "warning")
    all_verified = bool(docs) and len(verified_docs) == len(docs)
    if all_verified and not blocking:
        status = "complete"
    elif verified_docs:
        status = "partial"
    elif docs or blocking:
        status = "failed" if not verified_docs else "partial"
    else:
        status = "complete"
        warnings.append("未发现可入库的普通文件；这是空资料库结果，不代表任何文件已处理")
    checks = [
        {"name": "permission_checked_before_read", "ok": True, "detail": "所有候选先通过权限位与 os.access 预检；未通过者仅记录元数据，未打开内容"},
        {"name": "all_input_entries_accounted", "ok": True, "detail": f"盘点 {len(inventory)} 条（含目录/控制文件），可读候选 {len(candidates)}，已哈希 {len(hashed)}"},
        {"name": "all_stored_files_hash_verified", "ok": bool(verified_docs) and len(verified_docs) == len(docs), "detail": f"{len(verified_docs)}/{len(docs)} 个唯一内容副本在落库后回读 SHA-256 一致"},
        {"name": "source_hash_stable_during_copy", "ok": not any(i["code"] == "source_changed_during_copy" for i in issues), "detail": "新复制文件边读边算哈希，并与盘点哈希比对"},
        {"name": "no_symlink_followed_in_input", "ok": not any(i["code"] == "symlink_not_followed" for i in issues), "detail": "输入符号链接只记录、不跟随；若有则需人工确认"},
        {"name": "no_unrecorded_skip", "ok": all(r.get("status") == "container" or r.get("status") == "discovered" or r.get("status") == "hashed" or bool(r.get("reason")) for r in inventory), "detail": "所有非容器项都在 inventory.jsonl 中有处置原因；容器目录仅用于表达层级"},
    ]
    uncertainty: list[str] = list(warnings)
    if any(i["code"] == "permission_denied" for i in issues):
        uncertainty.append("存在无权限目录或文件；无法知道无权限目录内部条目数，本结果不声称覆盖它们")
    if not docs:
        uncertainty.append("没有可读取文件可用于哈希与落库")

    manifests = out / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    core.dump_jsonl(manifests / "inventory.jsonl", inventory)
    core.dump_jsonl(manifests / "entries.jsonl", entries)
    core.dump_jsonl(manifests / "files.jsonl", files_rows)
    core.write_csv(
        manifests / "files.csv",
        files_rows,
        ["doc_id", "library_relpath", "category_dir", "size", "sha256", "stored_sha256", "canonical_source", "source_count", "copy_status", "retention", "access_scope"],
    )
    core.dump_json(manifests / "duplicates.json", {"schema": 1, "basis": "sha256", "groups": duplicates})
    core.dump_json(manifests / "issues.json", issues)
    meta_doc: dict[str, Any] = {
        "documents": files_rows,
        "duplicate_groups": duplicates,
        "policy": core.sanitize_for_output(policy),
        "policy_meta": policy_meta,
    }
    workorder_doc = {
        "case_id": case_id,
        "input_root": str(inp),
        "case_loaded": bool(cp),
        "output_contract": core.sanitize_for_output(case.get("output_contract")),
        "policy_source": policy_meta["source"],
        "policy_sha256": policy_meta.get("source_sha256"),
        "policy_template_dirs": policy_meta.get("template_dirs"),
        "access_scope": policy.get("access_scope"),
        "retention_default": core.retention_for(policy, "__default__") if isinstance(policy.get("retention"), dict) else policy.get("retention"),
        "instructions_excerpt": (task_text[:1500] if task_text else None),
        "capabilities": list(CAPABILITIES),
    }
    core.dump_json(manifests / "workorder.json", core.sanitize_for_output(workorder_doc))
    core.dump_json(manifests / "metadata.json", core.sanitize_for_output(meta_doc))
    operations.append({"at": core.now_utc(), "action": "manifests_written", "target": "manifests/", "result": "written", "entries": len(entries), "documents": len(docs)})

    # 清掉空的隐藏暂存目录，交付目录不保留暂存垃圾。
    if stage_root.exists():
        core.safe_rmtree_under(out, stage_root)

    unknown_count = sum(1 for r in inventory if r.get("reason") == "permission_denied")
    summary = {
        "inventory_rows": len(inventory),
        "readable_candidates": len(candidates),
        "hashed_entries": len(hashed),
        "input_entries": len(entries),
        "stored_documents": len(verified_docs),
        "unique_contents": len(docs),
        "verified_documents": len(verified_docs),
        "exact_duplicate_groups": len(duplicates),
        "duplicate_sources": sum(len(d["sources"]) - 1 for d in docs),
        "blocking_issues": len(blocking),
        "permission_denied_entries": unknown_count,
        "library_files_readback_verified": len(verified_docs),
    }
    result: dict[str, Any] = {
        "schema": 1,
        "skill": "research-vault-steward",
        "skill_version": VERSION,
        "generated_at": core.now_utc(),
        "case_id": case_id,
        "input_id": case_id,
        "status": status,
        "summary": summary,
        "output_contract": core.sanitize_for_output(case.get("output_contract")),
        "workorder": core.sanitize_for_output(workorder_doc),
        "documents": files_rows,
        "entries": entries,
        "duplicates": duplicates,
        "issues": issues,
        "checks": checks,
        "uncertainty": uncertainty,
        "change_records": {
            "operations_path": "manifests/operations.jsonl",
            "started_at": core.now_utc(),
            "elapsed_seconds": round(time.time() - started, 3),
            "note": "逐文件变更见 operations.jsonl；entries.jsonl 保留每个输入到落库位置的对应关系",
        },
        "artifacts": [
            "library/",
            "manifests/inventory.jsonl",
            "manifests/entries.jsonl",
            "manifests/files.jsonl",
            "manifests/files.csv",
            "manifests/duplicates.json",
            "manifests/metadata.json",
            "manifests/issues.json",
            "manifests/workorder.json",
            "manifests/operations.jsonl",
            "report.md",
        ],
    }
    # 后续增强在落库成功后追加到 result；失败也保留已有事实，避免把未完成写成完成。
    if enabled("metadata") and verified_docs:
        from . import analysis

        result = analysis.enrich_metadata(result, inp, out, policy, operations, issues, warnings)
    if enabled("versions") and verified_docs:
        from . import analysis

        result = analysis.enrich_versions(result, inp, out, policy, operations, issues, warnings)
    if enabled("search") and verified_docs:
        from . import retrieval

        result = retrieval.enrich_search(result, inp, out, case, policy, operations, issues, warnings)
    if enabled("archive") and verified_docs:
        from . import archive

        result = archive.enrich_archive(result, inp, out, policy, operations, issues, warnings)
    if enabled("verify"):
        from . import archive

        result = archive.enrich_verify(result, out, operations)
    if enabled("recovery") and verified_docs:
        from . import recovery

        result = recovery.enrich_recovery(result, inp, out, operations, issues, warnings)
    if enabled("hardening") and verified_docs:
        from . import hardening

        result = hardening.enrich_hardening(result, inp, out, policy, operations, issues, warnings)
    if enabled("handoff") and verified_docs:
        from . import handoff

        result = handoff.enrich_handoff(result, out, operations)
    journal("stage_completed", stage="analysis_archive_and_verify", status=result.get("status"), artifacts=len(result.get("artifacts", [])))

    # enrichment 可能发现问题；重新计算有限的状态（不覆盖下游明确的 partial）。
    if blocking or any(i.get("severity") == "blocking" for i in issues):
        if result["status"] == "complete":
            result["status"] = "partial"
    result["issues"] = issues
    result["uncertainty"] = list(dict.fromkeys(list(result.get("uncertainty", [])) + warnings))
    core.dump_jsonl(manifests / "operations.jsonl", operations)
    core.dump_json(manifests / "issues.json", issues)
    contract=case.get("output_contract",{})
    if isinstance(contract,dict):
        required=contract.get("properties",contract)
        def contract_type(key):
            spec=required.get(key)
            return spec.get("type") if isinstance(spec,dict) else spec
        if contract_type("conflicts")=="array" and isinstance(result.get("conflicts"),dict):
            result["conflict_summary"]=result.pop("conflicts")
            detailed=core.read_json(manifests/"conflicts.json") if (manifests/"conflicts.json").is_file() else {}
            result["conflicts"]=[{"kind":kind,"evidence":item} for kind in ("same_name_conflicts","near_duplicates") for item in detailed.get(kind,[])]
            result["conflicts"]+=result.get("register_issues",[])+result.get("versions",{}).get("ambiguities",[])
        if "alias_map" in required:
            amap={}
            for rec in result.get("aliases",[]):
                if isinstance(rec,dict) and rec.get("alias"):amap.setdefault(rec["alias"],[]).append(rec["doc_id"])
            result["alias_map"]=result.get("aliases",[]) if contract_type("alias_map")=="array" else amap
        lookup={e["source_relpath"]:e for e in result.get("entries",[])}
        inventory=[{**i,**lookup.get(i.get("path"),{})} for i in inventory]
        defaults={"inventory":inventory,"conflicts":[i for i in issues if "conflict" in str(i).lower() or "冲突" in str(i)],
                  "recovery_log":[op for op in operations if any(x in str(op).lower() for x in ("recover","restore","恢复"))],
                  "answers":result.get("qa",{}).get("answers",[]) if isinstance(result.get("qa"),dict) else []}
        for key,val in defaults.items():
            if key in required and not result.get(key):result[key]=val
        if "answers" in required and case.get("questions") and not result.get("answers"):
            result["status"]="partial"
            result["uncertainty"].append("逐问答案仍须结合落库材料复核补写")
    core.dump_json(out / "result.json", result)
    core.dump_jsonl(manifests / "operations.jsonl", operations)
    report = render_report(result)
    (out / "report.md").write_text(report, encoding="utf-8", newline="\n")
    deliverables = core.write_deliverables(out)
    verification_ok: bool | None = None
    handoff_verdict: str | None = None
    if enabled("verify"):
        from . import archive as archive_module

        vreport = archive_module.verify_output(out, out / "verification_report.json")
        verification_ok = bool(vreport["ok"])
        journal("stage_completed", stage="verify", ok=verification_ok, checked=vreport.get("checked", 0))
    if enabled("handoff"):
        from . import handoff as handoff_module

        hreport = handoff_module.audit_handoff(out, include_deliverables=True, report_path=out / "handoff_acceptance.json", write_markdown=True)
        handoff_verdict = hreport["verdict"]
    if enabled("verify"):
        journal("run_completed", status=result["status"], verification_ok=verification_ok, handoff_verdict=handoff_verdict)
    # 回填摘要只用于 stdout；不修改已经写好的 result.json，避免自引用哈希。
    return {
        "ok": result["status"] != "failed",
        "status": result["status"],
        "version": VERSION,
        "case_id": case_id,
        "summary": result["summary"],
        "result": str(out / "result.json"),
        "report": str(out / "report.md"),
        "deliverables": len(deliverables["files"]),
        "elapsed_seconds": round(time.time() - started, 3),
        "verification_ok": verification_ok,
        "handoff_verdict": handoff_verdict,
    }


def render_report(result: dict[str, Any]) -> str:
    s = result.get("summary", {})
    lines = [
        f"# 科研资料归位报告 · {result.get('case_id')} · {VERSION}",
        "",
        f"- 运行状态：**{result.get('status')}**",
        f"- 生成时间（UTC）：{result.get('generated_at')}",
        f"- 可读候选/入库来源：{s.get('readable_candidates', 0)} / {s.get('input_entries', 0)}",
        f"- 唯一内容副本：{s.get('unique_contents', 0)}；回读通过的副本：{s.get('verified_documents', 0)}",
        f"- 内容相同重复组：{s.get('exact_duplicate_groups', 0)}；被归并的同内容来源：{s.get('duplicate_sources', 0)}",
        f"- 阻断性事项：{s.get('blocking_issues', 0)}",
        "",
        "## 已完成的工作",
        "1. 先盘点权限与输入，再按 SHA-256 和字节数归并同内容来源，不覆盖同名异内容文件。",
        "2. 每个唯一内容只保存一个物理副本；`manifests/entries.jsonl` 仍逐条对应每个输入来源。",
        "3. 新复制文件均经过写入后回读 SHA-256；复用副本也重新核对哈希。",
        "",
        "## 交付物",
        "- 实际资料：`library/`",
        "- 来源与字段清单：`manifests/entries.jsonl`、`manifests/files.jsonl`、`manifests/files.csv`",
        "- 内容判重：`manifests/duplicates.json`",
        "- 变更与异常：`manifests/operations.jsonl`、`manifests/issues.json`",
        "- 机器可读总结果：`result.json`；文件校验清单：`deliverables.json`",
    ]
    extra = result.get("capabilities_added")
    if extra:
        lines += ["", "## 本版本新增的可执行结果", *[f"- {line}" for line in extra]]
    return "\n".join(lines) + "\n"
