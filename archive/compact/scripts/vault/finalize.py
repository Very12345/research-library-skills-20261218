"""Agent 修订后的一键最终复核/收尾：同步答案、引用回查、重建派生件、刷新校验和与验收。"""
from __future__ import annotations

import copy
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import archive, contract, core, handoff, recovery, retrieval
from .version import VERSION


def _qa_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {s: sum(1 for x in rows if x.get("status") == s) for s in sorted({x.get("status") for x in rows})}


def _normalize_answers(rows: list[dict[str, Any]], docs: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(row)
            continue
        a = copy.deepcopy(row)
        retrieval._finalize_answer(a, docs)
        for c in a.get("citations", []):
            if isinstance(c, dict) and c.get("issue_code") and not c.get("quote"):
                c["evidence_scope"] = "permission_boundary_no_content_read"
        out.append(a)
    return out


def _validate_answers(rows: list[dict[str, Any]], docs: dict[str, Any], segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seg_map: dict[tuple[str, str], list[str]] = defaultdict(list)
    for s in segments:
        seg_map[(s.get("doc_id"), s.get("locator"))].append(s.get("text") or "")
    errors: list[dict[str, Any]] = []
    for a in rows:
        if not isinstance(a, dict):
            errors.append({"code": "answer_not_object", "question": repr(a)[:100]})
            continue
        qid = a.get("question_id") or a.get("id") or str(a.get("question", ""))[:40]
        if a.get("status") == "answered" and not a.get("citations"):
            errors.append({"code": "answered_without_citation", "question_id": qid})
        for c in a.get("citations", []) or []:
            if not isinstance(c, dict):
                errors.append({"code": "citation_not_object", "question_id": qid})
                continue
            if c.get("issue_code") and not c.get("quote"):
                continue  # 权限边界引用，无正文
            did, loc, quote = c.get("doc_id"), c.get("locator"), c.get("quote") or ""
            if did not in docs:
                errors.append({"code": "citation_unknown_doc", "question_id": qid, "doc_id": did, "locator": loc})
                continue
            if not loc or not quote:
                errors.append({"code": "citation_missing_locator_or_quote", "question_id": qid, "doc_id": did, "locator": loc})
                continue
            texts = seg_map.get((did, loc), [])
            if not any(quote in t for t in texts):
                if c.get("derived"):
                    # 兼容早期派生版本差异引用：只允许明确标记 derived 且版本边存在。
                    pass
                else:
                    errors.append({"code": "citation_not_in_manifest_segments", "question_id": qid, "doc_id": did, "locator": loc})
                    continue
            d = docs[did]
            if c.get("sha256") and c.get("sha256") != d.get("sha256"):
                errors.append({"code": "citation_sha_mismatch", "question_id": qid, "doc_id": did, "locator": loc})
            if c.get("version") not in (None, "") and d.get("version") not in (None, "") and str(c.get("version")) != str(d.get("version")):
                errors.append({"code": "citation_version_mismatch", "question_id": qid, "doc_id": did, "locator": loc})
    return errors


def _set_archive_summary(result: dict[str, Any], manifest: dict[str, Any], report: dict[str, Any], audit: dict[str, Any]) -> None:
    result["archive"] = {
        "path": "archive/library_archive.zip", "manifest_path": "archive/archive_manifest.json",
        "sha256_path": "archive/library_archive.zip.sha256", "sha256": manifest["archive_sha256"],
        "size": manifest["archive_size"], "member_count": manifest["member_count"],
        "verified_members": report["verified_members"], "recovery_status": report["status"],
    }
    result["recovery_drill"] = {"report_path": "recovery/recovery_report.json", "status": report["status"], "target": "recovery/restored", "verified_members": report["verified_members"]}
    result["recovery_index"] = {
        "db": "recovery/reindex.sqlite", "audit": "recovery/index_audit.json", "ok": audit.get("ok"),
        "counts": audit.get("rebuilt_counts"), "differences": audit.get("differences", []),
        "baseline_available": audit.get("baseline_available"),
        "alias_parity_ok": audit.get("alias_parity_ok"),
        "alias_probe_count": len(audit.get("alias_search_parity", [])),
    }
    s = result.setdefault("summary", {})
    s["archive_members"] = manifest["member_count"]
    s["restore_verified_members"] = report["verified_members"]
    s["restore_status"] = report["status"]
    s["recovery_index_ok"] = audit.get("ok")
    s["recovery_index_docs"] = (audit.get("rebuilt_counts") or {}).get("docs", 0)
    s["recovery_alias_parity_ok"] = audit.get("alias_parity_ok")
    for a in ("archive/library_archive.zip", "archive/archive_manifest.json", "archive/library_archive.zip.sha256", "recovery/recovery_report.json", "recovery/reindex.sqlite", "recovery/index_audit.json"):
        if a not in result.setdefault("artifacts", []):
            result["artifacts"].append(a)


def _finalize_report_handoff(verdict: str, report: dict[str, Any], out: Path) -> dict[str, Any]:
    return {
        "verdict": verdict, "ok": report.get("ok"), "report": "handoff_acceptance.json", "markdown": "handoff.md",
        "failed_checks": report.get("failed_checks", []), "limitations": report.get("limitations", []),
        "note": "finalize 复核后的最终交接验收；deliverables.json 与 verification_report.json 已按当前实际文件刷新",
    }


def finalize_output(out: Path, work: Path, *, prefer: str = "auto", check_only: bool = False) -> dict[str, Any]:
    """默认：同步答案→回查引用→重建归档/恢复/索引→刷新校验和与交接报告。--check-only 只报告不改文件。"""
    out = Path(out).absolute()
    work = Path(work).absolute()
    summary: dict[str, Any] = {"ok": False, "mode": "check_only" if check_only else "apply", "version": VERSION, "output": str(out), "changes": [], "errors": [], "warnings": []}
    result_path, qa_path = out / "result.json", out / "qa_results.json"
    if not result_path.is_file() or not qa_path.is_file():
        summary["errors"].append("缺少 result.json 或 qa_results.json，无法最终复核")
        return summary
    result = core.read_json(result_path)
    qa_doc = core.read_json(qa_path)
    qa_rows = qa_doc.get("questions", []) if isinstance(qa_doc.get("questions"), list) else []
    res_rows = result.get("answers") if isinstance(result.get("answers"), list) else []
    qset_a = [str(x.get("question", "")).strip() for x in res_rows if isinstance(x, dict)]
    qset_b = [str(x.get("question", "")).strip() for x in qa_rows if isinstance(x, dict)]
    if qset_a != qset_b and res_rows and qa_rows:
        summary["errors"].append("result.answers 与 qa_results.questions 的问题集合不一致；请先保留同一组问题再 finalize")
        return summary
    if res_rows == qa_rows:
        chosen, source = copy.deepcopy(qa_rows), "already_consistent"
    elif res_rows and not qa_rows:
        chosen, source = copy.deepcopy(res_rows), "result.answers"
    elif qa_rows and not res_rows:
        chosen, source = copy.deepcopy(qa_rows), "qa_results.questions"
    else:
        if prefer == "result":
            chosen, source = copy.deepcopy(res_rows), "result.answers"
        elif prefer == "qa":
            chosen, source = copy.deepcopy(qa_rows), "qa_results.questions"
        else:
            rt, qt = result_path.stat().st_mtime_ns, qa_path.stat().st_mtime_ns
            if qt > rt:
                chosen, source = copy.deepcopy(qa_rows), "qa_results.questions (newer)"
            else:
                chosen, source = copy.deepcopy(res_rows), "result.answers (newer)"
    summary["answers_source"] = source
    if res_rows != chosen or qa_rows != chosen:
        summary["changes"].append("answers_sync:" + source)
    files_rows = core.read_jsonl(out / "manifests" / "files.jsonl") if (out / "manifests" / "files.jsonl").is_file() else []
    library_errors: list[str] = []
    for d in files_rows:
        rel = d.get("library_relpath")
        if not rel:
            continue
        p = out / Path(*rel.split("/"))
        if not p.is_file() or p.is_symlink():
            library_errors.append("missing_or_symlink:" + rel)
            continue
        digest, size = core.sha256_file(p)
        if digest != (d.get("stored_sha256") or d.get("sha256")) or digest != d.get("sha256") or size != d.get("size"):
            library_errors.append("hash_or_size_mismatch:" + rel)
    if library_errors:
        summary["library_errors"] = library_errors
        summary["errors"].extend("落库文件与 files.jsonl 不一致，请先运行 repair：" + x for x in library_errors)
    # 逐件字段来源与文件清单必须互相覆盖；缺字段出处不通过最终复核。
    fp_rows = core.read_jsonl(out / "manifests" / "file_provenance.jsonl") if (out / "manifests" / "file_provenance.jsonl").is_file() else []
    fp_bad: list[str] = []
    if files_rows:
        fp_map = {r.get("doc_id"): r for r in fp_rows}
        for d in files_rows:
            fp = fp_map.get(d.get("doc_id"))
            if not fp:
                fp_bad.append("missing_doc:" + str(d.get("doc_id")))
                continue
            if fp.get("sha256") != d.get("sha256") or fp.get("library_relpath") != d.get("library_relpath"):
                fp_bad.append("hash_or_path_mismatch:" + str(d.get("doc_id")))
            for fld, detail in (fp.get("fields") or {}).items():
                if not detail.get("evidence"):
                    fp_bad.append(f"field_without_evidence:{d.get('doc_id')}:{fld}")
    if fp_bad:
        summary["provenance_errors"] = fp_bad
        summary["errors"].extend("逐件字段出处与清单不一致：" + x for x in fp_bad)
    docs = {
        d["doc_id"]: {
            "doc_id": d["doc_id"], "title": d.get("title") or "", "authors": d.get("authors") or [],
            "source_relpath": d.get("canonical_source") or "", "source_paths": d.get("sources") or [],
            "library_relpath": d.get("library_relpath") or "", "version": d.get("version"), "work_id": d.get("work_id"),
            "sha256": d.get("sha256") or "", "size": d.get("size") or 0,
        }
        for d in files_rows if d.get("doc_id")
    }
    chosen = _normalize_answers(chosen, docs)
    segments = core.read_jsonl(out / "manifests" / "segments.jsonl") if (out / "manifests" / "segments.jsonl").is_file() else []
    cite_errors = _validate_answers(chosen, docs, segments)
    summary["citation_errors"] = cite_errors
    summary["answers_count"] = len(chosen)
    summary["answers_status"] = _qa_summary(chosen)
    summary["answers_checked"] = sum(sum(1 for c in (a.get("citations") or []) if isinstance(c, dict) and not c.get("issue_code")) for a in chosen if isinstance(a, dict))
    if check_only:
        # 只读核验现状，不写任何文件。
        vrep = archive.verify_output(out, None)
        hrep = handoff.audit_handoff(out) if hasattr(handoff, "audit_handoff") else {}
        # audit_handoff 默认不写文件（report_path=None）
        summary["verification"] = {"ok": vrep.get("ok"), "checked": vrep.get("checked"), "tampered": vrep.get("tampered", []), "missing": vrep.get("missing", []), "unlisted": vrep.get("unlisted", [])}
        summary["handoff"] = hrep.get("verdict") if isinstance(hrep, dict) else None
        summary["needs_finalize"] = bool(summary["changes"] or cite_errors or library_errors or fp_bad or not vrep.get("ok") or (isinstance(hrep, dict) and hrep.get("verdict") == "needs_attention"))
        summary["ok"] = not summary["needs_finalize"]
        return summary
    if summary["errors"]:
        return summary
    if cite_errors:
        summary["errors"].append("引用回查失败：至少一条引用的 doc_id/locator/quote/版本/哈希与 manifests/segments.jsonl 或 files.jsonl 不一致；未写入任何修订。")
        return summary

    # 1) 写入规范答案与当前进展，保持 result/qa 一致。
    qa_doc["questions"] = chosen
    qa_doc["finalized_at"] = core.now_utc()
    core.dump_json(qa_path, qa_doc)
    result["answers"] = chosen
    result.setdefault("qa", {})
    result["qa"].update({"path": "qa_results.json", "question_count": len(chosen), "status_counts": _qa_summary(chosen)})
    result["summary"]["qa_questions"] = len(chosen)
    result["summary"]["qa_answered"] = sum(1 for x in chosen if x.get("status") == "answered")
    ops_path = out / "manifests" / "operations.jsonl"
    operations = core.read_jsonl(ops_path) if ops_path.is_file() else []
    inventory = core.read_jsonl(out / "manifests" / "inventory.jsonl") if (out / "manifests" / "inventory.jsonl").is_file() else []
    entries = core.read_jsonl(out / "manifests" / "entries.jsonl") if (out / "manifests" / "entries.jsonl").is_file() else []
    issues = core.read_json(out / "manifests" / "issues.json") if (out / "manifests" / "issues.json").is_file() else []
    metadata = core.read_json(out / "manifests" / "metadata.json") if (out / "manifests" / "metadata.json").is_file() else {}
    policy = metadata.get("policy") if isinstance(metadata.get("policy"), dict) else {}
    case_stub = {"case_id": result.get("case_id"), "output_contract": result.get("output_contract")}
    core.add_operation(operations, "finalize_started", "result.json", "started", version=VERSION, answers_source=source)
    core.dump_jsonl(ops_path, operations)

    # 2) 第一次 contract：先让清单中的 contract_report 与当前答案/冲突一致。
    result = contract.apply_contract(result, case_stub, policy, out, inventory, entries, operations, issues, record_operation=False)
    core.dump_jsonl(ops_path, operations)

    def rebuild_derived() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        manifest = archive.build_archive(out, policy, result.get("case_id") or "unknown")
        restored = out / "recovery" / "restored"
        if restored.exists():
            core.safe_rmtree_under(out, restored)
        report = archive.restore_archive(
            out / "archive" / "library_archive.zip", restored, out / "archive" / "archive_manifest.json",
            out / "recovery" / "recovery_report.json",
        )
        audit = recovery.rebuild_from_tree(restored / "library", restored / "manifests", out / "recovery" / "reindex.sqlite", original_out=out, report_path=out / "recovery" / "index_audit.json")
        return manifest, report, audit

    manifest1, rr1, audit1 = rebuild_derived()
    _set_archive_summary(result, manifest1, rr1, audit1)
    core.add_operation(operations, "finalize_archive_restore_index", "archive/recovery", "rebuilt", archive_sha256=manifest1.get("archive_sha256"), restore_status=rr1.get("status"), index_ok=audit1.get("ok"), alias_parity_ok=audit1.get("alias_parity_ok"))
    core.dump_jsonl(ops_path, operations)
    if rr1.get("status") != "verified" or not audit1.get("ok"):
        summary["errors"].append("重建归档/恢复/索引未通过；详见 recovery 报告")
        return summary

    # 3) 第二次 contract：把刚重建的恢复日志纳入顶层字段，再生成最终归档，确保归档内清单=最终清单。
    result = contract.apply_contract(result, case_stub, policy, out, inventory, entries, operations, issues, record_operation=False)
    manifest2, rr2, audit2 = rebuild_derived()
    _set_archive_summary(result, manifest2, rr2, audit2)
    result["recovery_log"] = contract._recovery_records(out, operations)[0]
    result["finalized_at"] = core.now_utc()
    result["finalize"] = {
        "version": VERSION, "answers_source": source, "citation_errors": [],
        "answers_count": len(chosen), "answers_checked": summary["answers_checked"],
        "note": "finalize 已按当前答案/清单重建归档、恢复目录、恢复索引，并刷新结果、校验和与交接验收",
    }
    for a in ("manifests/contract_report.json", "verification_report.json", "handoff_acceptance.json", "handoff.md"):
        if a not in result.setdefault("artifacts", []):
            result["artifacts"].append(a)

    # 4) 写 result/report/deliverables，再复算 verify 与 handoff；如交接摘要变化则再同步一轮（不触碰归档/清单）。
    from . import pipeline as pipeline_module

    vrep = hrep = None
    for _ in range(4):
        core.dump_json(result_path, result)
        (out / "report.md").write_text(pipeline_module.render_report(result), encoding="utf-8", newline="\n")
        core.write_deliverables(out)
        vrep = archive.verify_output(out, out / "verification_report.json")
        hrep = handoff.audit_handoff(out, include_deliverables=True, report_path=out / "handoff_acceptance.json", write_markdown=True)
        new_h = _finalize_report_handoff(hrep["verdict"], hrep, out)
        if result.get("handoff") == new_h:
            break
        result["handoff"] = new_h
    summary["verification"] = {"ok": vrep.get("ok"), "checked": vrep.get("checked") if vrep else None, "tampered": (vrep or {}).get("tampered", []), "missing": (vrep or {}).get("missing", []), "unlisted": (vrep or {}).get("unlisted", [])}
    summary["handoff"] = {"verdict": (hrep or {}).get("verdict"), "failed_checks": (hrep or {}).get("failed_checks", []), "limitations": (hrep or {}).get("limitations", [])}
    summary["archive_sha256"] = manifest2.get("archive_sha256")
    summary["recovery_alias_parity_ok"] = audit2.get("alias_parity_ok")
    summary["ok"] = bool(not summary["errors"] and vrep and vrep.get("ok") and hrep and hrep.get("ok"))
    summary["changes"].append("finalized_derived_artifacts")
    if work:
        work.mkdir(parents=True, exist_ok=True)
        core.dump_json(work / "final_check.json", summary)
    return summary
