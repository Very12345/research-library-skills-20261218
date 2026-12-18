"""从恢复目录重建 SQLite 索引，并与原索引做计数/查询一致性审计。"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any

from . import analysis, core, retrieval


def _actual_path(library_dir: Path, library_relpath: str) -> Path:
    parts = PurePosixPath(library_relpath).parts
    if parts and parts[0] == "library":
        parts = parts[1:]
    return library_dir.joinpath(*parts)


def rebuild_from_tree(
    library_dir: Path,
    manifests_dir: Path,
    db_path: Path,
    *,
    original_out: Path | None = None,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """只依赖恢复后的真实文件与清单，不读取旧数据库内容来填充新库。"""
    report: dict[str, Any] = {"schema": 1, "ok": False, "generated_at": core.now_utc(), "library": str(library_dir), "manifests": str(manifests_dir), "rebuilt_db": str(db_path), "differences": [], "warnings": []}
    docs_src = core.read_jsonl(manifests_dir / "files.jsonl") if (manifests_dir / "files.jsonl").exists() else []
    docs: list[dict[str, Any]] = []
    missing_or_bad: list[str] = []
    for d in docs_src:
        rel = d.get("library_relpath")
        if not rel:
            continue
        actual = _actual_path(library_dir, rel)
        if not actual.is_file() or actual.is_symlink():
            missing_or_bad.append(f"{rel}: missing_or_symlink")
            continue
        digest, size = core.sha256_file(actual)
        if digest != d.get("sha256") or size != d.get("size"):
            missing_or_bad.append(f"{rel}: hash_or_size_mismatch")
            continue
        docs.append(d)
    report["missing_or_bad_library"] = missing_or_bad
    if missing_or_bad:
        report["differences"].extend(missing_or_bad)
        report["ok"] = False
        if report_path:
            core.dump_json(report_path, report)
        return report
    segments: list[dict[str, Any]] = []
    for d in docs:
        actual = _actual_path(library_dir, d["library_relpath"])
        rec = analysis.extract_document(actual, d["library_relpath"], d["doc_id"], d["canonical_source"], max_bytes=8 * 1024 * 1024)
        report.setdefault("re_extraction_status", {})[d["doc_id"]] = rec["status"]
        for seq, seg in enumerate(rec["segments"]):
            segments.append({"doc_id": d["doc_id"], "seq": seq, "locator": seg["locator"], "text": seg["text"]})
    aliases = core.read_jsonl(manifests_dir / "aliases.jsonl") if (manifests_dir / "aliases.jsonl").exists() else []
    notes = core.read_jsonl(manifests_dir / "notes.jsonl") if (manifests_dir / "notes.jsonl").exists() else []
    versions = core.read_json(manifests_dir / "versions.json") if (manifests_dir / "versions.json").exists() else {"edges": []}
    metadata = core.read_json(manifests_dir / "metadata.json") if (manifests_dir / "metadata.json").exists() else {}
    counts = retrieval.build_index(db_path, docs, segments, aliases, notes, versions.get("edges", []), metadata, source_note="rebuilt-from-restored-library-and-manifests")
    report["rebuilt_counts"] = counts
    report["rebuilt_segments"] = len(segments)
    report["docs_count"] = len(docs)

    # 期望计数来自恢复清单中的独立证据；即使原数据库丢失也能判断重建是否完整。
    expected_segments = len(core.read_jsonl(manifests_dir / "segments.jsonl")) if (manifests_dir / "segments.jsonl").exists() else None
    expected = {"docs": len(docs), "aliases": len(aliases), "notes": len(notes), "version_edges": len(versions.get("edges", []))}
    if expected_segments is not None:
        expected["segments"] = expected_segments
    for k, v in expected.items():
        if counts.get(k) != v:
            report["differences"].append(f"count_{k}: rebuilt={counts.get(k)} expected_from_manifests={v}")
    baseline = original_out / "index" / "library.sqlite" if original_out else None
    if baseline and baseline.is_file():
        report["baseline_index"] = str(baseline)
        report["baseline_available"] = True
        idx_a, idx_b = retrieval.load_index(baseline), retrieval.load_index(db_path)
        counts_a = {"docs": len(idx_a["docs"]), "segments": len(idx_a["segments"]), "aliases": len(idx_a["aliases"]), "notes": len(idx_a["notes"]), "version_edges": len(idx_a["edges"])}
        counts_b = {"docs": len(idx_b["docs"]), "segments": len(idx_b["segments"]), "aliases": len(idx_b["aliases"]), "notes": len(idx_b["notes"]), "version_edges": len(idx_b["edges"])}
        report["baseline_counts"] = counts_a
        for k in counts_a:
            if counts_a[k] != counts_b[k]:
                report["differences"].append(f"baseline_count_{k}: {counts_a[k]} != {counts_b[k]}")
        docs_a = sorted((k, v.get("sha256"), v.get("library_relpath"), v.get("title")) for k, v in idx_a["docs"].items())
        docs_b = sorted((k, v.get("sha256"), v.get("library_relpath"), v.get("title")) for k, v in idx_b["docs"].items())
        if docs_a != docs_b:
            report["differences"].append("docs_identity_or_hash_mismatch")
        # 同一批问题/标题探针在旧库与新库上应返回同一 top doc 集合。
        probes: list[str] = []
        qa_path = (original_out / "qa_results.json") if original_out else None
        if qa_path and qa_path.is_file():
            probes += [q["question"] for q in core.read_json(qa_path).get("questions", [])][:8]
        probes += [d.get("title") or "" for d in docs if d.get("title")][:3]
        probes += [a["alias"] for a in aliases[:20]]
        probes = list(dict.fromkeys(p for p in probes if p))
        parity: list[dict[str, Any]] = []
        for probe in probes:
            ha = retrieval.search_index(baseline, probe, limit=5)["hits"]
            hb = retrieval.search_index(db_path, probe, limit=5)["hits"]
            top_a = [h["doc_id"] for h in ha]
            top_b = [h["doc_id"] for h in hb]
            if top_a != top_b:
                report["differences"].append(f"query_top_docs_mismatch:{probe[:40]}")
            parity.append({"probe": probe, "baseline_top_docs": top_a, "rebuilt_top_docs": top_b, "same": top_a == top_b})
        report["query_parity"] = parity
        # 工单明确要求的别名检索回环：逐别名比较原索引与恢复后重建索引的 top 文档集合。
        alias_parity: list[dict[str, Any]] = []
        for a in aliases[:50]:
            alias = a["alias"]
            ha = retrieval.search_index(baseline, alias, limit=5)["hits"]
            hb = retrieval.search_index(db_path, alias, limit=5)["hits"]
            top_a = [h["doc_id"] for h in ha]
            top_b = [h["doc_id"] for h in hb]
            same = top_a == top_b and a["doc_id"] in top_b
            if not same:
                report["differences"].append(f"alias_query_mismatch:{alias}")
            alias_parity.append({
                "alias": alias, "expected_doc_id": a["doc_id"], "baseline_top_docs": top_a,
                "rebuilt_top_docs": top_b, "same": top_a == top_b, "expected_doc_hit": a["doc_id"] in top_b,
            })
        report["alias_search_parity"] = alias_parity
        report["alias_parity_ok"] = all(x["same"] and x["expected_doc_hit"] for x in alias_parity)
    else:
        report["baseline_available"] = False
        report["warnings"].append("原索引不可用；已依据恢复目录与清单重建，但无法做旧库查询对照")
    report["ok"] = not report["differences"]
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        core.dump_json(report_path, report)
    return report


def enrich_recovery(
    result: dict[str, Any],
    inp: Path,
    out: Path,
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    restored = out / "recovery" / "restored"
    lib = restored / "library"
    man = restored / "manifests"
    db = out / "recovery" / "reindex.sqlite"
    audit_path = out / "recovery" / "index_audit.json"
    if not lib.is_dir() or not man.is_dir():
        report = {"schema": 1, "ok": False, "differences": ["recovery_restored_tree_missing"], "warnings": [], "generated_at": core.now_utc()}
        core.dump_json(audit_path, report)
    else:
        report = rebuild_from_tree(lib, man, db, original_out=out, report_path=audit_path)
    result["recovery_index"] = {
        "db": "recovery/reindex.sqlite",
        "audit": "recovery/index_audit.json",
        "ok": report["ok"],
        "counts": report.get("rebuilt_counts"),
        "differences": report.get("differences", []),
        "baseline_available": report.get("baseline_available"),
        "alias_parity_ok": report.get("alias_parity_ok"),
        "alias_probe_count": len(report.get("alias_search_parity", [])),
    }
    result["summary"]["recovery_index_ok"] = report["ok"]
    result["summary"]["recovery_index_docs"] = (report.get("rebuilt_counts") or {}).get("docs", 0)
    result["summary"]["recovery_alias_parity_ok"] = report.get("alias_parity_ok")
    for a in ("recovery/reindex.sqlite", "recovery/index_audit.json"):
        if a not in result["artifacts"]:
            result["artifacts"].append(a)
    if not report["ok"]:
        msg = "恢复索引审计失败：" + "；".join(report.get("differences", [])[:3])
        issues.append({"code": "recovery_index_mismatch", "path": "recovery/index_audit.json", "severity": "blocking", "message": msg})
        warnings.append(msg)
        if result.get("status") == "complete":
            result["status"] = "partial"
        core.add_operation(operations, "recovery_index_rebuild", "recovery/reindex.sqlite", "mismatch", differences=len(report.get("differences", [])))
    else:
        core.add_operation(operations, "recovery_index_rebuild", "recovery/reindex.sqlite", "audited", counts=report.get("rebuilt_counts"), probes=len(report.get("query_parity", [])))
    result.setdefault("capabilities_added", []).append(f"恢复索引：从恢复目录重新抽取并建库，计数与查询对照{'一致' if report['ok'] else '不一致'}，差异 {len(report.get('differences', []))} 项")
    return result
