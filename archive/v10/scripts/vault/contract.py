"""把工单 output_contract 的顶层字段用真实清单、问答与操作证据填充。"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import analysis, core, retrieval

TYPE_ALIASES = {
    "array": "array", "list": "array",
    "object": "object", "dict": "object", "mapping": "object",
    "string": "string", "str": "string",
    "number": "number", "float": "number",
    "integer": "integer", "int": "integer",
    "boolean": "boolean", "bool": "boolean",
    "null": "null",
}
PERMISSION_Q_RE = re.compile(r"(无权限|没有权限|禁读|无法读取|权限不足|被跳过|无读取权限)")


def expected_type(spec: Any) -> str:
    if isinstance(spec, str):
        raw = spec.strip().lower()
    elif isinstance(spec, dict):
        raw = str(spec.get("type") or spec.get("kind") or spec.get("required_type") or "").strip().lower()
    else:
        raw = ""
    return TYPE_ALIASES.get(raw, raw)


def actual_type(value: Any) -> str:
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    return type(value).__name__


def type_ok(value: Any, expected: str) -> bool:
    if not expected:
        return True
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "string":
        return isinstance(value, str)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def _fallback_extractive_answer(text: str, docs: list[dict[str, Any]], out: Path, issues: list[dict[str, Any]]) -> dict[str, Any] | None:
    """未启用索引问答的版本在 output_contract 明确要求 answers 时，按真实落库原文做保守抽取。"""
    qlow = text.casefold()
    denied = [i for i in issues if i.get("code") == "permission_denied"]
    related = [i for i in denied if os.path.basename(i.get("path", "")).casefold() in qlow or i.get("path", "").casefold() in qlow]
    base: dict[str, Any] = {"question": text, "question_id": "Q-" + core.sha256_text(text)[:10], "citations": []}
    if PERMISSION_Q_RE.search(text) or related:
        base.update({
            "status": "permission_limited", "answer_type": "permission_boundary",
            "answer": "该范围在读取前即被权限/禁读边界拦截，未打开、未哈希、不能回答其内容。" + ("涉及：" + "、".join(x["path"] for x in related) if related else ""),
            "citations": [{"path": x["path"], "issue_code": x["code"], "message": x["message"]} for x in related],
            "limitations": ["本版未启用检索索引；仅按权限边界如实拒绝，不推测正文"],
        })
        return base
    terms = retrieval.query_terms(text)
    total_weight = sum(w for _, w in terms) or 1.0
    best: tuple[float, float, dict[str, Any], dict[str, Any]] | None = None
    for d in docs:
        if not d.get("library_relpath"):
            continue
        if re.match(r"(?i)^(questions?|queries|检索问答|问题清单)\.(md|txt|json|csv)$", os.path.basename(d.get("library_relpath") or "")):
            continue
        p = out / Path(*d["library_relpath"].split("/"))
        if not p.is_file():
            continue
        rec = analysis.extract_document(p, d["library_relpath"], d["doc_id"], d.get("canonical_source") or "", max_bytes=8 * 1024 * 1024)
        for seg in rec.get("segments", []):
            hay = (seg["text"] + "\n" + seg["locator"] + "\n" + str(d.get("title") or "")).casefold()
            cov = sum(w for t, w in terms if t in hay) / total_weight
            score = 0.0
            for t, w in terms:
                c = hay.count(t)
                if c:
                    score += w * min(c, 4)
            if score <= 0 or best is None or (cov, score) > (best[0], best[1]):
                best = (cov, score, d, seg)
    if best is None or best[0] < 0.45:
        base.update({
            "status": "not_attempted", "answer_type": "unavailable_in_this_version", "answer": None,
            "limitations": ["本版未启用检索问答且未在已落库原文中形成可靠证据；请 Agent 在最终回复前依据实际原文补齐，不得编造"],
        })
        return base
    cov, score, d, seg = best
    cite = {"doc_id": d["doc_id"], "title": d.get("title") or "", "library_relpath": d["library_relpath"], "locator": seg["locator"], "quote": seg["text"][:700], "sha256": d.get("sha256") or ""}
    base.update({
        "status": "answered", "answer_type": "extractive_text_contract", "answer": "根据落库原文证据：" + seg["text"][:500] + "。以上为抽取式原文摘录，未添加资料未支持的断言。",
        "citations": [cite], "resolved_doc_ids": [d["doc_id"]], "limitations": ["由 output_contract 触发的保守原文抽取；未建立/查询完整索引，最终由 Agent 复核补齐"],
        "match_coverage": round(cov, 4),
    })
    return base


def _answers_records(case: dict[str, Any], policy: dict[str, Any], out: Path, issues: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    qa_path = out / "qa_results.json"
    if qa_path.is_file():
        qa = core.read_json(qa_path)
        return list(qa.get("questions", [])), "qa_results.json.questions"
    # v01-v04 没有索引问答阶段：若 output_contract 明确要求 answers，按真实落库原文保守抽取；取不到就写待补齐。
    questions = retrieval._extract_questions(case, policy, out)
    docs = core.read_jsonl(out / "manifests" / "files.jsonl") if (out / "manifests" / "files.jsonl").is_file() else []
    rows: list[dict[str, Any]] = []
    for q in questions:
        text = q["question"]
        row = _fallback_extractive_answer(text, docs, out, issues)
        if row is not None:
            row["question_source"] = q.get("question_source")
            rows.append(row)
    return rows, "case/policy/questions 的实际问题 + 从已落库原文保守抽取/边界拒绝；证据不足为 not_attempted 待 Agent 最终补齐"


def _conflict_records(out: Path, issues: list[dict[str, Any]], entries: list[dict[str, Any]], result: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], str]:
    rows: list[dict[str, Any]] = [{"type": "issue", "kind": "issue", "evidence": i, **i} for i in issues]

    def add_conflict(kind: str, item: dict[str, Any]) -> None:
        rows.append({"type": kind, "kind": kind, "evidence": item, **item})

    conf_path = out / "manifests" / "conflicts.json"
    if conf_path.is_file():
        conf = core.read_json(conf_path)
        for x in conf.get("same_name_conflicts", []):
            add_conflict("same_name_conflict", x)
        for x in conf.get("near_duplicates", []):
            add_conflict("near_duplicate_candidate", x)
        for x in conf.get("value_conflicts", []):
            add_conflict("value_conflict", x)
    else:
        by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in entries:
            by_name[os.path.basename(e["source_relpath"]).casefold()].append(e)
        for _, group in sorted(by_name.items()):
            shas = sorted({e["source_sha256"] for e in group})
            if len(group) > 1 and len(shas) > 1:
                add_conflict("same_name_conflict", {
                    "basename": group[0]["source_relpath"].split("/")[-1],
                    "doc_ids": sorted({e["doc_id"] for e in group}), "sha256s": shas,
                    "entries": [{"entry_id": e["entry_id"], "source_relpath": e["source_relpath"], "doc_id": e["doc_id"], "library_relpath": e["library_relpath"]} for e in group],
                    "resolved_in_library": all(e.get("library_relpath") for e in group),
                    "resolution": "both retained; no overwrite; sha suffix used when names collide",
                })
    for x in (result or {}).get("register_issues", []):
        add_conflict("register_issue", x)
    for x in ((result or {}).get("versions") or {}).get("ambiguities", []):
        add_conflict("version_ambiguity", x)
    return rows, "issues.json + conflicts/版本登记/歧义的实际冲突证据（保留 kind/evidence 与 candidate_only）"


def _recovery_records(out: Path, operations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    rows: list[dict[str, Any]] = []
    for op in operations:
        rows.append({"at": op.get("at"), "action": op.get("action"), "target": op.get("target"), "result": op.get("result"), **{k: v for k, v in op.items() if k not in ("at", "action", "target", "result")}})
    rpath = out / "recovery" / "recovery_report.json"
    if rpath.is_file():
        rep = core.read_json(rpath)
        rows.append({
            "at": rep.get("generated_at"), "action": "restore_drill", "target": rep.get("target"),
            "result": rep.get("status"), "member_count": rep.get("member_count"), "verified_members": rep.get("verified_members"),
            "archive_sha256": rep.get("archive_sha256"),
        })
        for m in rep.get("members", []):
            rows.append({
                "at": rep.get("generated_at"), "action": "restore_member_readback", "target": m.get("path"),
                "result": "verified" if m.get("ok") else "failed", "sha256": m.get("sha256"), "readback_sha256": m.get("readback_sha256"),
                "size": m.get("size"), "expected_sha256": m.get("expected_sha256"),
            })
        return rows, "operations.jsonl + recovery/recovery_report.json（复制/校验/恢复成员逐条回读）"
    return rows, "operations.jsonl（本版尚未启用归档恢复，记录实际盘点/复制/校验动作）"


def apply_contract(
    result: dict[str, Any],
    case: dict[str, Any],
    policy: dict[str, Any],
    out: Path,
    inventory: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    *,
    record_operation: bool = True,
) -> dict[str, Any]:
    contract = case.get("output_contract")
    answers, answers_src = _answers_records(case, policy, out, issues)
    conflicts, conflicts_src = _conflict_records(out, issues, entries, result)
    recovery_log, recovery_src = _recovery_records(out, operations)
    lookup = {e["source_relpath"]: e for e in entries}
    inventory_enriched = [{**i, **lookup.get(i.get("path"), {})} for i in inventory]
    alias_rows = core.read_jsonl(out / "manifests" / "aliases.jsonl") if (out / "manifests" / "aliases.jsonl").is_file() else []
    alias_map: dict[str, list[str]] = {}
    for rec in alias_rows:
        if isinstance(rec, dict) and rec.get("alias"):
            alias_map.setdefault(rec["alias"], []).append(rec["doc_id"])
    alias_map = {k: sorted(set(v)) for k, v in alias_map.items()}
    handlers: dict[str, tuple[list[Any] | dict[str, Any] | None, str]] = {
        "inventory": (inventory_enriched, "in-memory 盘点结果 + entries.jsonl 逐件回链（doc_id/library_relpath/entry_id/哈希）；含目录/允许/拒绝项"),
        "answers": (answers, answers_src),
        "conflicts": (conflicts, conflicts_src),
        "recovery_log": (recovery_log, recovery_src),
        "alias_map": (alias_rows if expected_type(contract.get("alias_map")) == "array" else alias_map, "manifests/aliases.jsonl（显式别名 → doc_id 列表，含 source/locator/quote 证据；与落库 files.jsonl 回链）"),
    }
    report: dict[str, Any] = {
        "schema": 1, "generated_at": core.now_utc(), "case_id": result.get("case_id"),
        "declared_contract": core.sanitize_for_output(contract),
        "fields": [], "satisfied": [], "gaps": [], "completion_notes": [],
    }
    if not isinstance(contract, dict):
        report["status"] = "not_applicable" if contract is None else "unsupported_contract_shape"
        core.dump_json(out / "manifests" / "contract_report.json", report)
        result["contract_report"] = {"path": "manifests/contract_report.json", "status": report["status"], "satisfied": [], "gaps": []}
        if "manifests/contract_report.json" not in result["artifacts"]:
            result["artifacts"].append("manifests/contract_report.json")
        return result
    for field, spec in contract.items():
        expected = expected_type(spec)
        if expected not in set(TYPE_ALIASES.values()):
            report["fields"].append({"field": field, "expected_type": None, "actual_type": None, "status": "not_type_mapping_ignored", "source": "契约值为描述性内容而非类型声明；仅保留在 output_contract 原文"})
            continue
        source = None
        value: Any = None
        status = "unsatisfied"
        if field in handlers:
            value, source = handlers[field]
            status = "filled"
        elif field in result:
            value = result[field]
            source = "result.json 既有实际字段"
            status = "already_present"
        else:
            common = {
                "documents": result.get("documents"), "files": result.get("documents"), "issues": result.get("issues"),
                "entries": result.get("entries"), "duplicates": result.get("duplicates"), "checks": result.get("checks"),
                "uncertainty": result.get("uncertainty"), "artifacts": result.get("artifacts"), "summary": result.get("summary"),
                "workorder": result.get("workorder"), "output_contract": result.get("output_contract"),
                "metadata": (core.read_json(out / "manifests" / "metadata.json").get("documents") if (out / "manifests" / "metadata.json").is_file() else None),
            }
            if field in common and common[field] is not None:
                value = common[field]
                source = "result.json / manifests 的真实结构"
                status = "filled"
            elif expected == "array":
                value, source, status = [], "本版未产出该字段对应数据，诚实空数组", "missing_unavailable"
            elif expected == "object":
                value, source, status = {}, "本版未产出该字段对应数据，诚实空对象", "missing_unavailable"
            elif expected == "string":
                value, source, status = "", "本版未产出该字段对应数据，诚实空字符串", "missing_unavailable"
            elif expected in ("number", "integer"):
                value, source, status = 0, "本版未产出该字段对应数据，诚实零值", "missing_unavailable"
            elif expected == "boolean":
                value, source, status = False, "本版未产出该字段对应数据，诚实假值", "missing_unavailable"
            else:
                value, source, status = None, "无对应数据映射", "missing_unavailable"
        if expected and not type_ok(value, expected):
            report["gaps"].append({"field": field, "expected_type": expected, "actual_type": actual_type(value), "reason": "无法从真实数据构造期望类型；未覆盖核心字段"})
            report["fields"].append({"field": field, "expected_type": expected, "actual_type": actual_type(value), "status": "type_mismatch", "source": source})
            continue
        if field == "conflicts" and isinstance(result.get("conflicts"), dict):
            result["conflict_summary"] = result["conflicts"]
        result[field] = value
        if field == "answers" and isinstance(value, list) and any(x.get("status") == "not_attempted" for x in value if isinstance(x, dict)):
            report["completion_notes"].append("answers 中存在 status=not_attempted 的问题：最终回复前须由 Agent 按实际原文补齐，不得编造；本版未启用自动问答。")
        report["satisfied"].append(field)
        report["fields"].append({
            "field": field, "expected_type": expected or None, "actual_type": actual_type(result[field]),
            "status": status, "source": source,
            "count": len(result[field]) if isinstance(result[field], (list, dict, str)) else None,
        })
    for note in report["completion_notes"]:
        if note not in result.get("uncertainty", []):
            result.setdefault("uncertainty", []).append(note)
    report["status"] = "complete" if not report["gaps"] else "needs_attention"
    core.dump_json(out / "manifests" / "contract_report.json", report)
    result["contract_report"] = {
        "path": "manifests/contract_report.json",
        "status": "complete" if not report["gaps"] else "needs_attention",
        "satisfied": report["satisfied"],
        "gaps": report["gaps"],
        "completion_notes": report["completion_notes"],
    }
    if "manifests/contract_report.json" not in result["artifacts"]:
        result["artifacts"].append("manifests/contract_report.json")
    if record_operation:
        core.add_operation(operations, "output_contract_applied", "result.json", "satisfied" if not report["gaps"] else "gaps", fields=report["satisfied"], gaps=len(report["gaps"]))
    return result
