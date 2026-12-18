"""端到端交接验收：重新打开并检查每一类交付证据。"""
from __future__ import annotations

import os
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from . import archive, core


def _check(checks: list[dict[str, Any]], cid: str, ok: bool, detail: str, evidence: str, status: str | None = None) -> None:
    checks.append({"id": cid, "ok": bool(ok), "status": status or ("pass" if ok else "fail"), "detail": detail, "evidence": evidence})


def _compute_checks(out: Path, result: dict[str, Any], include_final: bool) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    files = core.read_jsonl(out / "manifests" / "files.jsonl") if (out / "manifests" / "files.jsonl").exists() else []
    entries = core.read_jsonl(out / "manifests" / "entries.jsonl") if (out / "manifests" / "entries.jsonl").exists() else []
    inventory = core.read_jsonl(out / "manifests" / "inventory.jsonl") if (out / "manifests" / "inventory.jsonl").exists() else []
    issues = core.read_json(out / "manifests" / "issues.json") if (out / "manifests" / "issues.json").exists() else result.get("issues", [])
    # 1) 落库实际文件重哈希
    bad: list[str] = []
    checked_docs = 0
    for f in files:
        rel = f.get("library_relpath")
        if not rel:
            bad.append(f"{f.get('doc_id')}:no_library_path")
            continue
        p = out / Path(*rel.split("/"))
        if not p.is_file() or p.is_symlink():
            bad.append(rel + ":missing_or_symlink")
            continue
        digest, size = core.sha256_file(p)
        checked_docs += 1
        if digest != f.get("sha256") or digest != f.get("stored_sha256") or size != f.get("size"):
            bad.append(rel + ":hash_or_size_mismatch")
    _check(checks, "library_readback", not bad and checked_docs == len(files), f"重新哈希 {checked_docs}/{len(files)} 个落库文件；问题 {len(bad)} 项", "library/ + manifests/files.jsonl")
    # 2) entries 与源覆盖
    hashed_inv = [r for r in inventory if r.get("status") == "hashed"]
    entry_bad = [e["source_relpath"] for e in entries if not e.get("library_relpath") or not (out / Path(*e["library_relpath"].split("/"))).is_file()]
    _check(checks, "entries_coverage", len(entries) == len(hashed_inv) and not entry_bad and len(entries) >= len(files), f"已哈希来源 {len(hashed_inv)}，entries {len(entries)}，落库文档 {len(files)}，失效 entry {len(entry_bad)}", "manifests/inventory.jsonl + entries.jsonl")
    # 3) 字段/出处
    meta = core.read_json(out / "manifests" / "metadata.json") if (out / "manifests" / "metadata.json").exists() else {}
    prov = core.read_jsonl(out / "manifests" / "field_provenance.jsonl") if (out / "manifests" / "field_provenance.jsonl").exists() else []
    missing_prov: list[str] = []
    field_count = 0
    for m in meta.get("documents", []):
        for field, value in (m.get("fields") or {}).items():
            if value in (None, "", []):
                continue
            field_count += 1
            if not any(p["doc_id"] == m["doc_id"] and p["field"] == field and p.get("source") and p.get("locator") and p.get("quote") for p in prov):
                missing_prov.append(m["doc_id"] + ":" + field)
    _check(checks, "field_provenance", bool(meta.get("documents")) and not missing_prov, f"元数据文档 {len(meta.get('documents', []))}，非空字段 {field_count}，缺出处 {len(missing_prov)}", "manifests/metadata.json + field_provenance.jsonl")
    # 4) 版本边与差异
    versions = core.read_json(out / "manifests" / "versions.json") if (out / "manifests" / "versions.json").exists() else {}
    diffs = core.read_json(out / "manifests" / "version_diffs.json").get("diffs", []) if (out / "manifests" / "version_diffs.json").exists() else []
    edges = versions.get("edges", [])
    edge_ok = all(e.get("evidence") and all(x.get("source") and x.get("locator") and x.get("quote") for x in e["evidence"]) for e in edges)
    diff_pairs = {(d.get("from"), d.get("to")) for d in diffs}
    edge_pairs = {(e.get("from"), e.get("to")) for e in edges}
    _check(checks, "version_evidence_and_diffs", edge_ok and edge_pairs == diff_pairs and len(diffs) == len(edges), f"版本边 {len(edges)}，差异记录 {len(diffs)}，边证据完整={edge_ok}；歧义 {len(versions.get('ambiguities', []))} 条单独列示", "manifests/versions.json + version_diffs.json")
    # 5) 问答引用
    qa = core.read_json(out / "qa_results.json") if (out / "qa_results.json").exists() else {}
    qs = qa.get("questions", [])
    answered_no_cite = [q["question_id"] for q in qs if q.get("status") == "answered" and not q.get("citations")]
    denied_leak = [q["question_id"] for q in qs if q.get("status") == "permission_limited" and any("sha256" in c for c in q.get("citations", []))]
    _check(checks, "qa_citations_and_permission_boundary", bool(qa) and not answered_no_cite and not denied_leak, f"问题 {len(qs)}，answered 缺引用 {len(answered_no_cite)}，permission_limited 含正文哈希 {len(denied_leak)}", "qa_results.json")
    # 6) 归档包/清单/恢复
    zpath = out / "archive" / "library_archive.zip"
    mpath = out / "archive" / "archive_manifest.json"
    arch_ok = False
    arch_detail = "归档或清单不存在"
    manifest: dict[str, Any] = {}
    if zpath.is_file() and mpath.is_file():
        manifest = core.read_json(mpath)
        zsha, zsize = core.sha256_file(zpath)
        sidecar = (out / "archive" / "library_archive.zip.sha256")
        sidecar_ok = sidecar.is_file() and zsha in sidecar.read_text(encoding="utf-8")
        try:
            with zipfile.ZipFile(zpath) as zf:
                crc_ok = zf.testzip() is None
                names = set(zf.namelist())
                member_ok = names == {e["path"] for e in manifest.get("entries", [])} and all(core.sha256_bytes(zf.read(e["path"])) == e["sha256"] for e in manifest.get("entries", []))
        except Exception as exc:
            crc_ok = False
            member_ok = False
            arch_detail = f"ZIP 读取失败：{type(exc).__name__}"
        arch_ok = zsha == manifest.get("archive_sha256") and zsize == manifest.get("archive_size") and sidecar_ok and crc_ok and member_ok
        if arch_ok:
            arch_detail = f"归档 SHA、侧车、清单 {manifest.get('member_count')} 个成员、ZIP CRC 均通过"
        else:
            arch_detail = f"arch_sha={zsha == manifest.get('archive_sha256')}, sidecar={sidecar_ok}, crc={crc_ok}, members={member_ok}"
    _check(checks, "archive_integrity", arch_ok, arch_detail, "archive/library_archive.zip + archive_manifest.json")
    rpath = out / "recovery" / "recovery_report.json"
    rec = core.read_json(rpath) if rpath.is_file() else {}
    restored = out / "recovery" / "restored"
    restore_ok = rec.get("status") == "verified" and rec.get("verified_members") == rec.get("member_count") == manifest.get("member_count") and rec.get("member_count", 0) > 0
    restore_bad: list[str] = []
    if restore_ok:
        for e in manifest.get("entries", []):
            p = restored.joinpath(*PurePosixPath(e["path"]).parts)
            if not p.is_file() or core.sha256_file(p)[0] != e["sha256"]:
                restore_bad.append(e["path"])
    _check(checks, "restore_drill_readback", restore_ok and not restore_bad, f"恢复报告状态 {rec.get('status')}，验证 {rec.get('verified_members')}/{rec.get('member_count')}，恢复目录字节不符 {len(restore_bad)}", "recovery/recovery_report.json + recovery/restored/")
    # 7) 恢复索引
    ra = core.read_json(out / "recovery" / "index_audit.json") if (out / "recovery" / "index_audit.json").exists() else {}
    rdb = out / "recovery" / "reindex.sqlite"
    recovery_ok = ra.get("ok") is True and not ra.get("differences") and rdb.is_file() and (ra.get("rebuilt_counts") or {}).get("docs") == len(files)
    _check(checks, "recovery_index_consistency", recovery_ok, f"恢复索引审计 ok={ra.get('ok')}，差异 {len(ra.get('differences', []))}，重建计数 {ra.get('rebuilt_counts')}", "recovery/index_audit.json + reindex.sqlite")
    # 8) 冲突候选保持候选
    conf = core.read_json(out / "manifests" / "conflicts.json") if (out / "manifests" / "conflicts.json").exists() else {}
    near = conf.get("near_duplicates", [])
    _check(checks, "candidate_relations_not_promoted", bool(conf) and all(x.get("candidate_only") is True for x in near), f"近重复候选 {len(near)} 对，均已标记 candidate_only；同名异内容 {len(conf.get('same_name_conflicts', []))} 组", "manifests/conflicts.json")
    # 9) 权限边界与阻断问题
    denied = [i for i in issues if i.get("severity") == "blocking" and i.get("code") in ("permission_denied", "symlink_not_followed")]
    hard_blocks = [i for i in issues if i.get("severity") == "blocking" and i.get("code") not in ("permission_denied", "symlink_not_followed")]
    denied_paths = {i["path"] for i in denied if i.get("code") == "permission_denied"}
    denied_not_ingested = not any(e.get("source_relpath") in denied_paths for e in entries) and not any(r.get("path") in denied_paths and r.get("sha256") for r in inventory)
    _check(checks, "permission_boundary_honest", denied_not_ingested, f"权限/符号链接边界 {len(denied)} 项，未进入 entries/哈希={denied_not_ingested}；result.status={result.get('status')}", "manifests/issues.json + inventory/entries")
    _check(checks, "no_unresolved_integrity_issue", not hard_blocks, f"非权限边界阻断问题 {len(hard_blocks)} 项" + (("：" + ",".join(i["code"] for i in hard_blocks[:4])) if hard_blocks else ""), "manifests/issues.json")
    if include_final:
        vrep = archive.verify_output(out, None)
        _check(checks, "deliverables_integrity", vrep["ok"] is True, f"检查 {vrep['checked']} 项；缺失 {len(vrep['missing'])}，篡改 {len(vrep['tampered'])}，未登记 {len(vrep['unlisted'])}", "deliverables.json（独立重算）")
    return checks


def audit_handoff(out: Path, *, include_deliverables: bool = True, report_path: Path | None = None, write_markdown: bool = True) -> dict[str, Any]:
    out = Path(out)
    result: dict[str, Any] = {}
    if (out / "result.json").is_file():
        try:
            result = core.read_json(out / "result.json")
        except Exception:
            result = {}
    checks = _compute_checks(out, result, include_deliverables)
    failed = [c["id"] for c in checks if not c["ok"]]
    # 用结构化字段判定限制，避免依赖文本计数。
    issues = core.read_json(out / "manifests" / "issues.json") if (out / "manifests" / "issues.json").exists() else result.get("issues", [])
    boundary = [i for i in issues if i.get("severity") == "blocking" and i.get("code") in ("permission_denied", "symlink_not_followed")]
    if failed:
        verdict = "needs_attention"
    elif boundary:
        verdict = "accepted_with_limitations"
    else:
        verdict = "accepted"
    limitations = [
        ("权限边界" if i.get("code") == "permission_denied" else "符号链接边界") + f"（{i.get('code')}）：{i.get('message')}"
        for i in boundary
    ] + [f"版本歧义：{x.get('message')}" for x in (core.read_json(out / "manifests" / "versions.json").get("ambiguities", []) if (out / "manifests" / "versions.json").exists() else [])]
    report = {
        "schema": 1,
        "generated_at": core.now_utc(),
        "case_id": result.get("case_id"),
        "verdict": verdict,
        "ok": verdict != "needs_attention",
        "result_status": result.get("status"),
        "scope": "本工具定义的本地证据链验收；不代表组织方评分或法律保管责任已转移",
        "checks": checks,
        "failed_checks": failed,
        "limitations": limitations,
        "evidence_root": str(out),
    }
    if report_path:
        report_path = Path(report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        core.dump_json(report_path, report)
        if write_markdown:
            md = report_path.with_name("handoff.md") if report_path.name == "handoff_acceptance.json" else report_path.with_suffix(".md")
            lines = [
                f"# 交接验收 · {report.get('case_id')} · {verdict}",
                "",
                f"- 生成时间（UTC）：{report['generated_at']}",
                f"- 结果状态：`result_status={report.get('result_status')}`（权限边界存在时可为 partial，仍可交接但限制已列明）",
                f"- 范围：{report['scope']}",
                "",
                "| 检查 | 状态 | 说明 | 证据 |",
                "|---|---|---|---|",
                *[f"| `{c['id']}` | {'PASS' if c['ok'] else 'FAIL'} | {c['detail'].replace('|', '/')} | `{c['evidence']}` |" for c in checks],
                "",
                "## 限制与待确认事项",
                *([f"- {x}" for x in limitations] if limitations else ["- 无已记录的边界限制"]),
                "",
                "验收只说明本工具重新打开了上述实际证据并核对了一致性；不替代资料责任人的内容与留存决策。",
            ]
            md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return report


def enrich_handoff(result: dict[str, Any], out: Path, operations: list[dict[str, Any]]) -> dict[str, Any]:
    # 生成阶段尚无论文级 deliverables.json；先跑不依赖最终清单的核心验收，最终 CLI/流水线尾部再全量复核。
    report = audit_handoff(out, include_deliverables=False, report_path=out / "handoff_acceptance.json", write_markdown=True)
    result["handoff"] = {
        "verdict": report["verdict"],
        "ok": report["ok"],
        "report": "handoff_acceptance.json",
        "markdown": "handoff.md",
        "failed_checks": report["failed_checks"],
        "limitations": report["limitations"],
        "note": "生成阶段核心验收；最终 deliverables 完整性由流水线尾部/CLI audit-handoff 复核",
    }
    if not report["ok"] and result.get("status") == "complete":
        result["status"] = "partial"
    for a in ("handoff_acceptance.json", "handoff.md"):
        if a not in result.get("artifacts", []):
            result.setdefault("artifacts", []).append(a)
    core.add_operation(operations, "handoff_precheck", "handoff_acceptance.json", report["verdict"], checks=len(report["checks"]), failed=len(report["failed_checks"]))
    return result
