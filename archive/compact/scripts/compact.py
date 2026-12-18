#!/usr/bin/env python3
"""Compact front-end for research file handover: prepare → run → brief → optional short review → finalize."""
from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import os
import re
import string
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from vault import contract, core, finalize, pipeline  # noqa: E402
from vault.version import VERSION  # noqa: E402

DEFAULT_TEMPLATE = "01_正文/{work_id}/{version}"
DEFAULT_STRUCTURE = {
    "unregistered": [
        {"match_contains": ["管理", "登记", "版本说明", "说明", "admin", "metadata"], "dir": "02_管理"},
        {"match_contains": ["仪器", "校准", "设备", "instrument", "calibration"], "dir": "03_仪器"},
        {"match_contains": ["数据", "表格", "dataset", "data"], "dir": "03_数据"},
    ],
    "default_dir": "04_其他",
}
DENIED = {"denied", "deny", "blocked", "forbidden", "restricted", "no_access", "no_read", "none", "禁止", "拒绝", "无权限"}
ALLOWED_ACCESS = {"read", "allowed", "allow", "r", "readonly", "read_only", "读取", "允许", "可读"}

TARGET_KEYS = ("path", "target", "file", "source_path", "relative_path", "文件路径", "文件", "路径")
WORK_KEYS = ("work_id", "series_id", "record_id", "document_id", "family_id", "成果编号", "文献编号", "记录号")
VERSION_KEYS = ("version", "revision", "版本", "版本号")
DIR_KEYS = ("dir", "directory", "placement", "place", "归位目录")
RETENTION_KEYS = ("retention", "keep_years", "留存年限", "保存期限", "保存年限")
SOURCE_KEYS = ("placement_source", "source", "依据")
ALIAS_KEYS = ("alias", "aliases", "别名")


def _norm_rel(value: Any) -> str | None:
    if value is None:
        return None
    s = core.normalize_name(str(value).strip()).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s)
    if not s or s.startswith("/") or (len(s) > 1 and s[1] == ":"):
        return None
    parts: list[str] = []
    for part in s.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return "/".join(parts) or None


def _first(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        v = row.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _valid_dir(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    s = core.normalize_name(value.strip()).replace("\\", "/").strip("/")
    if not s or ":" in s.split("/")[0]:
        return None
    parts = [p for p in s.split("/") if p]
    if not parts or any(p in (".", "..") or not p.strip() for p in parts):
        return None
    if any(core.sanitize_basename(p) != p for p in parts):
        return None
    return "/".join(parts)


def _read_bytes_checked(path: Path, max_bytes: int = 4 * 1024 * 1024) -> bytes:
    """调用前必须已完成权限/相对路径/拒绝检查。"""
    st = os.lstat(path)
    import stat
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise core.StewardError("指定登记表不是普通文件或为符号链接")
    if not core.has_read_permission(path):
        raise core.StewardError("指定登记表读取权限检查未通过，未尝试打开")
    if st.st_size > max_bytes:
        raise core.StewardError("指定登记表超过 4MiB 上限")
    with open(path, "rb") as fh:
        return fh.read()


def _read_registry(path: Path) -> list[tuple[str, dict[str, Any]]]:
    data = _read_bytes_checked(path)
    suffix = path.suffix.lower()
    text = data.decode("utf-8-sig", errors="strict")
    rows: list[tuple[str, dict[str, Any]]] = []
    if suffix in (".csv", ".tsv"):
        reader = csv.DictReader(io.StringIO(text), delimiter="," if suffix == ".csv" else "\t")
        for i, raw in enumerate(reader, start=2):
            if not isinstance(raw, dict):
                continue
            row = {str(k).strip().lower().replace("-", "_"): v for k, v in raw.items() if k is not None}
            if any(str(v).strip() for v in row.values() if v is not None):
                rows.append((f"第 {i} 行", row))
        return rows
    if suffix == ".json":
        obj = json.loads(text)
        if isinstance(obj, dict):
            for key in ("records", "rows", "items", "versions", "documents", "materials", "registrations"):
                if isinstance(obj.get(key), list):
                    obj = obj[key]
                    break
        if isinstance(obj, list):
            for i, raw in enumerate(obj, start=1):
                if isinstance(raw, dict):
                    rows.append((f"第 {i} 条", {str(k).strip().lower().replace("-", "_"): v for k, v in raw.items()}))
            return rows
    raise core.StewardError("登记表仅支持 UTF-8 CSV、TSV 或 JSON 数组/记录列表")


def _material_map(case: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in case.get("materials", []) if isinstance(case.get("materials"), list) else []:
        if not isinstance(m, dict):
            continue
        rel = _norm_rel(m.get("path") or m.get("relative_path") or m.get("file_path"))
        if rel:
            access = str(m.get("access") or m.get("permission") or m.get("read") or "").strip().lower()
            if rel in out and out[rel] in DENIED:
                continue
            out[rel] = access
    for d in case.get("denied_paths", []) if isinstance(case.get("denied_paths"), list) else []:
        rel = _norm_rel(d.get("path") if isinstance(d, dict) else d)
        if rel:
            out[rel] = "denied"
    return out


def _load_structure(arg: str | None, input_root: Path, base_policy: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if not arg:
        st = copy.deepcopy(DEFAULT_STRUCTURE)
        st["registry_template"] = DEFAULT_TEMPLATE
        return st, "builtin"
    raw_arg = arg.strip()
    if raw_arg.startswith("{"):
        obj = json.loads(raw_arg)
        label = "inline-json"
    else:
        p = Path(raw_arg)
        if not p.is_absolute():
            p = (Path.cwd() / p) if (Path.cwd() / p).exists() else (input_root / p if (input_root / p).exists() else input_root.parent / p)
        # 结构文件优先位于 work 或操作者提供的工作路径；若位于输入内则同样执行拒绝检查。
        try:
            rel_in = p.resolve().relative_to(input_root.resolve()).as_posix()
            if core.is_path_denied(base_policy, rel_in) or not core.has_read_permission(p):
                raise core.StewardError("structure 文件位于拒绝/无权限范围，未读取")
        except ValueError:
            pass
        raw = p.read_bytes()
        if len(raw) > 128 * 1024:
            raise core.StewardError("structure JSON 超过 128KiB 上限")
        obj = json.loads(raw.decode("utf-8-sig"))
        label = str(p)
    if not isinstance(obj, dict):
        raise core.StewardError("structure 顶层必须是 JSON 对象")
    st = copy.deepcopy(DEFAULT_STRUCTURE)
    st["registry_template"] = str(obj.get("registry_template") or DEFAULT_TEMPLATE)
    if "unregistered" in obj:
        if not isinstance(obj["unregistered"], list):
            raise core.StewardError("structure.unregistered 必须是数组")
        st["unregistered"] = obj["unregistered"]
    if "default_dir" in obj:
        st["default_dir"] = str(obj["default_dir"])
    if not _valid_dir(st["default_dir"]):
        raise core.StewardError("structure.default_dir 不是安全相对目录")
    for rule in st["unregistered"]:
        if not isinstance(rule, dict) or not isinstance(rule.get("dir"), str) or not _valid_dir(rule["dir"]):
            raise core.StewardError("structure.unregistered[].dir 不是安全相对目录")
        needles = rule.get("match_contains") or rule.get("contains") or []
        if isinstance(needles, str):
            needles = [needles]
        if not isinstance(needles, list) or not all(isinstance(x, str) for x in needles):
            raise core.StewardError("structure.unregistered[].match_contains 必须是字符串数组")
    return st, label


def _format_placement(pattern: str, row: dict[str, Any]) -> str:
    allowed = {"work_id", "version", "alias", "record_id"}
    mapping = {
        "work_id": _first(row, WORK_KEYS) or "",
        "version": _first(row, VERSION_KEYS) or "",
        "record_id": _first(row, ("record_id",)) or "",
        "alias": (_first(row, ALIAS_KEYS) or "").split(",")[0].split("；")[0].strip(),
    }
    for _, field_name, _, conversion in string.Formatter().parse(pattern):
        if field_name is None:
            continue
        if field_name not in allowed or conversion:
            raise core.StewardError(f"template 仅允许占位符 {sorted(allowed)} 且不支持格式说明")
        if not mapping.get(field_name):
            raise core.StewardError(f"template 占位符 {{{field_name}}} 在登记行无值")
    try:
        return pattern.format(**mapping)
    except (KeyError, ValueError) as exc:
        raise core.StewardError(f"template 无法应用：{exc}")


def prepare(input_root: str | os.PathLike[str], work_root: str | os.PathLike[str], registry_rel: str, template: str | None = None, structure_arg: str | None = None) -> dict[str, Any]:
    """只读取工单材料中明确允许且非拒绝的相对路径登记表，生成可预览 placements 与 work/library_policy.json。"""
    inp = Path(input_root).expanduser().absolute()
    work = Path(work_root).expanduser().absolute()
    if not inp.is_dir() or inp.is_symlink():
        raise core.StewardError("input 不是目录或为符号链接")
    raw_registry = str(registry_rel).strip()
    rel = _norm_rel(raw_registry)
    if not rel or rel != raw_registry.replace("\\", "/").strip("/").removeprefix("./"):
        # 允许 ./ 前缀的等价写法一次，其他绝对/上跳/异常写法直接拒绝。
        if not rel or any(p == ".." for p in re.split(r"[\\/]", raw_registry)) or Path(raw_registry).is_absolute():
            raise core.StewardError("登记表必须是输入根内、不含上跳的相对路径")
    cp, case, task_text, _ = core.find_case_and_task(inp, None)
    if cp is None or not case:
        raise core.StewardError("缺少 case.json；无法确认工单许可的登记表")
    base_policy, _ = core.resolve_policy(inp, cp, case, None, task_text)
    materials = _material_map(case)
    access = materials.get(rel)
    if access is None or access not in ALLOWED_ACCESS:
        raise core.StewardError("登记表未在 case.materials 中以可读相对路径明确许可，拒绝读取")
    if core.is_path_denied(base_policy, rel):
        raise core.StewardError("登记表命中拒绝规则，拒绝读取")
    reg_path = core.safe_join_under(inp, rel)
    if reg_path.is_symlink() or not reg_path.is_file():
        raise core.StewardError("登记表路径不是 input 内普通文件或不存在")
    if not core.has_read_permission(reg_path):
        raise core.StewardError("登记表读取权限预检未通过，未尝试打开")
    reg_bytes = _read_bytes_checked(reg_path)
    reg_sha = core.sha256_bytes(reg_bytes)
    rows = _read_registry(reg_path)
    if not rows:
        raise core.StewardError("登记表没有可解析的数据行")
    structure, structure_label = _load_structure(structure_arg, inp, base_policy)
    use_template = template if template is not None else structure.get("registry_template") or DEFAULT_TEMPLATE
    workorder_templates=set()
    for suffix in re.findall(r"(?:^|[/\s`])library/((?:[A-Za-z0-9._-]+/|[{](?:work_id|version|alias|record_id)[}]/)*[{](?:work_id|version|alias|record_id)[}])", task_text):
        if not any(x in ('.','..','') for x in suffix.split('/')):
            workorder_templates.add(suffix)
    if len(workorder_templates)==1:
        requested=next(iter(workorder_templates))
        if template and template.strip('/')!=requested:
            raise core.StewardError("命令目录与工单明确路径不一致，请核对 library/ 后的相对目录模板："+requested)
        use_template=requested
        structure['registry_template']=requested
        structure_label='task.md'
    elif len(workorder_templates)>1 and not template:
        raise core.StewardError("工单有多个目录模板，请按登记范围指定 --template")


    reserved = set(core.CONTROL_REL)
    try:
        reserved.add(cp.resolve().relative_to(inp.resolve()).as_posix())
    except (ValueError, OSError):
        pass
    inventory, candidates, disc_issues = core.discover_inputs(inp, base_policy, reserved, [work])
    allowed = {c["path"]: c for c in candidates}
    # 只对已通过权限前置检查的允许文件计算哈希，用于预览中的同内容副本合并（不打开拒绝项）。
    sha_by_rel: dict[str, str] = {}
    for relpath in sorted(allowed):
        try:
            sha_by_rel[relpath] = core.sha256_file(core.safe_join_under(inp, relpath))[0]
        except (OSError, core.StewardError):
            disc_issues.append({"code": "hash_failed_in_preview", "path": relpath, "severity": "warning", "message": "预览哈希失败，不生成该文件的 placements"})
    allowed = {k: v for k, v in allowed.items() if k in sha_by_rel}

    placements: dict[str, dict[str, Any]] = {}
    preview: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    registered_targets: set[str] = set()
    seen_preview: set[str] = set()

    for loc, row in rows:
        target = _norm_rel(_first(row, TARGET_KEYS))
        if not target:
            continue
        wid = _first(row, WORK_KEYS)
        ver = _first(row, VERSION_KEYS)
        explicit_dir = _first(row, DIR_KEYS)
        if not (wid or ver or explicit_dir):
            continue
        registered_targets.add(target)
        if target not in allowed:
            issues.append({"kind": "registry_target_not_available", "path": target, "registry_locator": loc, "reason": "目标不存在、未被工单许可或位于拒绝子树；未读取其内容"})
            continue
        dir_value: str | None = None
        if explicit_dir:
            dir_value = _valid_dir(explicit_dir)
            if not dir_value:
                issues.append({"kind": "invalid_directory", "path": target, "registry_locator": loc, "value": explicit_dir})
                continue
        else:
            try:
                dir_value = _valid_dir(_format_placement(use_template, row))
            except core.StewardError as exc:
                issues.append({"kind": "template_error", "path": target, "registry_locator": loc, "message": str(exc)})
                continue
            if not dir_value:
                issues.append({"kind": "invalid_directory", "path": target, "registry_locator": loc, "message": "模板生成目录不是安全相对路径"})
                continue
        retention = _first(row, RETENTION_KEYS)
        source = _first(row, SOURCE_KEYS) or f"{rel} {loc}（work_id={wid or '未记'}；version={ver or '未记'}）"
        placement: dict[str, Any] = {"dir": dir_value, "source": source}
        if retention:
            placement["retention"] = retention
        if target in placements and placements[target] != placement:
            issues.append({"kind": "placement_conflict", "path": target, "registry_locator": loc, "message": "同一路径的登记归位规则冲突；未擅自覆盖，需人工决定"})
            placements.pop(target, None)
            continue
        if target not in placements:
            placements[target] = placement
        if target not in seen_preview:
            preview.append({
                "source_relpath": target, "kind": "registered", "dir": dir_value, "work_id": wid, "version": ver,
                "retention": retention, "source": source, "sha256": sha_by_rel[target], "registry_locator": loc,
            })
            seen_preview.add(target)

    # 按实际哈希识别同内容来源：有登记副本的内容不再额外生成 unregistered placement，避免同内容多规则冲突。
    by_hash: dict[str, list[str]] = defaultdict(list)
    for rel_path, digest in sha_by_rel.items():
        by_hash[digest].append(rel_path)
    placed_by_hash: dict[str, str] = {}
    for target, p in placements.items():
        dg = sha_by_rel.get(target)
        if dg and dg not in placed_by_hash:
            placed_by_hash[dg] = target

    def unregistered_dir(rel_path: str) -> tuple[str, str]:
        low = rel_path.casefold()
        for rule in structure.get("unregistered", []):
            needles = rule.get("match_contains") or rule.get("contains") or []
            if isinstance(needles, str):
                needles = [needles]
            if any(str(n).casefold() in low for n in needles if str(n).strip()):
                return rule["dir"], f"match_contains={needles} via {structure_label}"
        return structure["default_dir"], f"default_dir via {structure_label}"

    for digest, rels in sorted(by_hash.items()):
        rels = sorted(rels, key=lambda x: (x.count("/"), x))
        if digest in placed_by_hash:
            canonical = placed_by_hash[digest]
            for r in rels:
                if r in registered_targets:
                    continue
                if r not in seen_preview:
                    preview.append({
                        "source_relpath": r, "kind": "duplicate_alias", "dir": placements.get(canonical, {}).get("dir"),
                        "duplicate_of": canonical, "sha256": digest,
                        "note": "与已登记目标字节相同；不单独生成 placement，只落一份，entries 保留全部原路径",
                    })
                    seen_preview.add(r)
            continue
        if any(r in registered_targets for r in rels):
            # 登记目标不可用/冲突时不要猜别的目录，保留缺口。
            for r in rels:
                if r not in seen_preview:
                    preview.append({"source_relpath": r, "kind": "unplaced_registry_issue", "dir": None, "sha256": digest, "note": "对应登记目标问题尚未解决"})
                    seen_preview.add(r)
            continue
        canonical = rels[0]
        dir_value, why = unregistered_dir(canonical)
        source = f"未登记文件按用途模板归类（{why}）"
        placements[canonical] = {"dir": dir_value, "source": source}
        preview.append({"source_relpath": canonical, "kind": "unregistered", "dir": dir_value, "source": source, "sha256": digest})
        seen_preview.add(canonical)
        for r in rels[1:]:
            if r not in seen_preview:
                preview.append({
                    "source_relpath": r, "kind": "duplicate_alias", "dir": dir_value, "duplicate_of": canonical,
                    "sha256": digest, "note": "未登记的同内容来源不单独生成 placement；只落一份并保留原路径",
                })
                seen_preview.add(r)
    for r in sorted(allowed):
        if r not in seen_preview:
            preview.append({"source_relpath": r, "kind": "unplaced", "dir": None, "sha256": sha_by_rel.get(r), "note": "预览未生成 placement"})
            issues.append({"kind": "unplaced_file", "path": r, "message": "预览中存在未归位文件，请检查登记/模板"})

    counts = {
        "registered_placements": sum(1 for p in preview if p.get("kind") == "registered"),
        "unregistered_placements": sum(1 for p in preview if p.get("kind") == "unregistered"),
        "duplicate_aliases": sum(1 for p in preview if p.get("kind") == "duplicate_alias"),
        "placements_total": len(placements),
        "registry_rows": len(rows),
        "issues": len(issues),
    }
    preview_doc = {
        "schema": 1, "case_id": core.extract_case_id(case, inp), "registry": rel, "registry_sha256": reg_sha,
        "template": use_template, "structure": structure, "structure_source": structure_label,
        "counts": counts, "placements": placements, "preview": preview, "issues": issues, "discovery_issues": disc_issues,
        "note": "preview 仅是工单归位计划；不含正文答案。policy 写入后台运行 compact.py run 即真实落库、归档和恢复。",
    }
    work.mkdir(parents=True, exist_ok=True)
    preview_path = work / "placements.preview.json"
    core.dump_json(preview_path, preview_doc)
    policy_doc = {
        "schema": 1, "template": base_policy.get("template"), "default_category": base_policy.get("default_category"),
        "placements": placements, "notes": f"generated from permitted registry {rel} by compact prepare; structure={structure_label}",
    }
    policy_path = work / "library_policy.json"
    core.dump_json(policy_path, policy_doc)
    return {
        "ok": True, "mode": "prepare", "registry": rel, "registry_sha256": reg_sha, "counts": counts,
        "preview": str(preview_path), "policy": str(policy_path), "issues": issues[:5],
        "next": "检查 preview 后执行 compact.py run --input ... --output ... --work ...",
    }


def _key_lines_for_doc(segments: list[dict[str, Any]]) -> list[str]:
    candidates = []
    for s in segments:
        t = str(s.get("text") or "").strip()
        if not t or t in ("---", "..."):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_-]*:\s*\S+", t):
            continue
        if t.startswith("#") and len(t.strip("# ")) <= 2:
            continue
        candidates.append(t)
    picked = [t for t in candidates if re.search(r"\d", t) and len(t) >= 12]
    for t in candidates:
        if len(picked) >= 2:
            break
        if t not in picked:
            picked.append(t)
    return [t[:170] + ("…" if len(t) > 170 else "") for t in picked[:2]]


def write_brief(out: Path, work: Path) -> dict[str, Any]:
    """写 work/brief.json 与 brief.md：逐文档关键信息、逐问答案、工单缺口，供 Agent 少量阅读。"""
    out, work = Path(out), Path(work)
    r = core.read_json(out / "result.json")
    files = core.read_jsonl(out / "manifests" / "files.jsonl") if (out / "manifests" / "files.jsonl").is_file() else []
    qas = []
    if (out / "qa_results.json").is_file():
        qas = core.read_json(out / "qa_results.json").get("questions", [])
    segments = core.read_jsonl(out / "manifests" / "segments.jsonl") if (out / "manifests" / "segments.jsonl").is_file() else []
    seg_by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in segments:
        seg_by_doc[s.get("doc_id")].append(s)
    versions = r.get("versions") if isinstance(r.get("versions"), dict) else {}
    if (out / "manifests" / "versions.json").is_file():
        vv = core.read_json(out / "manifests" / "versions.json")
        if isinstance(vv, dict) and vv.get("edges") is not None:
            versions = {"edges": vv.get("edges", []), "ambiguities": vv.get("ambiguities", [])}
    vc_path = out / "manifests" / "value_conflicts.json"
    value_conflicts = core.read_json(vc_path).get("conflicts", []) if vc_path.is_file() else []
    cr = core.read_json(out / "manifests" / "contract_report.json") if (out / "manifests" / "contract_report.json").is_file() else {}
    issues = r.get("issues") if isinstance(r.get("issues"), list) else []
    extraction = core.read_jsonl(out / "manifests" / "extraction.jsonl") if (out / "manifests" / "extraction.jsonl").is_file() else []
    docs_brief = []
    for d in files:
        did = d.get("doc_id")
        segs = sorted(seg_by_doc.get(did, []), key=lambda x: x.get("seq", 0))
        docs_brief.append({
            "doc_id": did, "source_relpath": d.get("canonical_source"), "sources": d.get("sources", []),
            "library_relpath": d.get("library_relpath"), "version": d.get("version"), "work_id": d.get("work_id"),
            "aliases": d.get("aliases") or [], "retention": d.get("retention"), "sha256": d.get("sha256"),
            "key_lines": _key_lines_for_doc(segs),
        })
    gaps: list[dict[str, Any]] = []
    for a in qas:
        if a.get("status") != "answered":
            gaps.append({"kind": "question_not_answered", "id": a.get("question_id"), "question": a.get("question"), "status": a.get("status"), "limitations": a.get("limitations", [])})
        lim_text = " ".join(str(x) for x in (a.get("limitations") or []))
        if a.get("status") == "answered" and re.search(r"(未提供|未披露|缺少|不唯一|不能唯一|无法确定|证据不足|未指定)", lim_text):
            gaps.append({"kind": "answer_limitation_or_missing_material", "id": a.get("question_id"), "question": a.get("question"), "limitation": lim_text[:240]})
    for x in value_conflicts:
        gaps.append({"kind": "value_conflict", "entity": x.get("entity"), "distinct_values": x.get("distinct_values"), "resolution_condition": x.get("resolution_condition"), "values": [{"source_relpath": v.get("source_relpath"), "locator": v.get("locator"), "display": v.get("display")} for v in x.get("values", [])]})
    for x in cr.get("gaps", []) or []:
        gaps.append({"kind": "contract_gap", **x})
    for x in cr.get("completion_notes", []) or []:
        gaps.append({"kind": "contract_completion_note", "message": x})
    for x in (r.get("register_issues") or []):
        gaps.append({"kind": "register_issue", "issue": x})
    for x in versions.get("ambiguities", []) or []:
        gaps.append({"kind": "version_ambiguity", "issue": x})
    for x in issues:
        if x.get("code") in ("permission_denied", "symlink_not_followed"):
            gaps.append({"kind": "boundary_limitation", "code": x.get("code"), "path": x.get("path"), "message": x.get("message")})
    for x in extraction:
        if x.get("status") != "ok":
            gaps.append({"kind": "extraction_limitation", "doc_id": x.get("doc_id"), "library_relpath": x.get("library_relpath"), "status": x.get("status"), "warnings": x.get("warnings", [])[:2]})
    answers_brief = []
    for a in qas:
        cits = a.get("citations", []) or []
        answers_brief.append({
            "id": a.get("question_id") or a.get("id"), "question": a.get("question"), "status": a.get("status"), "answer_type": a.get("answer_type"),
            "answer": str(a.get("answer") or "")[:500], "citation_count": len(cits),
            "citations": [{"source_relpath": c.get("source_relpath") or c.get("path"), "version": c.get("version"), "locator": c.get("locator"), "evidence_scope": c.get("evidence_scope")} for c in cits[:4]],
            "limitations": a.get("limitations", []),
        })
    brief = {
        "schema": 1, "case_id": r.get("case_id"), "status": r.get("status"), "skill_version": VERSION,
        "summary": r.get("summary", {}),
        "versions": {"edge_count": len(versions.get("edges", [])), "chains": versions.get("chains", [])[:3], "edges": [{"from": e.get("from"), "to": e.get("to"), "evidence_count": len(e.get("evidence", []))} for e in versions.get("edges", [])[:8]]},
        "documents": docs_brief, "answers": answers_brief, "gaps": gaps,
        "review_template": {"answers": {}, "notes": []},
        "next": "读本摘要；如需修订，把简短复核写入 work/review.json（answers 用题号映射，可只写修订文本），然后运行 compact.py finalize。",
    }
    work.mkdir(parents=True, exist_ok=True)
    core.dump_json(work / "brief.json", brief)
    lines = [
        f"# 交接摘要 · {r.get('case_id')} · {VERSION}",
        "",
        f"- 状态：**{r.get('status')}**；唯一内容副本 {r.get('summary', {}).get('verified_documents', 0)}/{r.get('summary', {}).get('unique_contents', 0)}；内容重复组 {r.get('summary', {}).get('exact_duplicate_groups', 0)}；版本边 {len(versions.get('edges', []))}；问答 {r.get('summary', {}).get('qa_answered', 0)}/{r.get('summary', {}).get('qa_questions', 0)} 已答；缺口/限制 {len(gaps)} 项。",
        f"- 下一步：只需阅读本摘要并抽检引用；有修订时在 `/app/work/review.json` 写简短复核（见末尾），运行 `compact.py finalize`。无修订也运行一次 finalize 做最终校验。",
        "",
        "## 文档速览（原路径 → 版本/别名 → 关键原文）",
    ]
    for d in docs_brief:
        retention_txt = str(d.get("retention") or "")
        has_retention = bool(retention_txt and not retention_txt.startswith("未指定") and retention_txt != "None")
        extra = "；".join(x for x in [f"版本 {d['version']}" if d.get("version") else "", f"别名 {'、'.join(d['aliases'])}" if d.get("aliases") else "", f"留存 {retention_txt}" if has_retention else ""] if x)
        lines.append(f"- `{d['source_relpath']}` → `{d['doc_id']}`" + (f"（{extra}）" if extra else "") + f"；落库 `{d['library_relpath']}`")
        for key in d.get("key_lines", []):
            lines.append(f"  - {key}")
        if len(d.get("sources", [])) > 1:
            lines.append(f"  - 同内容来源 {len(d['sources'])} 个：另见 entries.jsonl")
    lines += ["", "## 逐问（直接读这里，通常无需打开各文档）"]
    for a in answers_brief:
        cits = "；".join(f"{c.get('source_relpath')} {c.get('locator')}" for c in a["citations"]) or "无引用"
        lines.append(f"- **{a['id']}** [{a['status']}/{a['answer_type']}] {a['question']}")
        lines.append(f"  - {a['answer']}")
        lines.append(f"  - 引用：{cits}")
    lines += ["", "## 工单缺口 / 待确认"]
    if gaps:
        for g in gaps:
            msg = json.dumps({k: v for k, v in g.items() if k not in ("values",)}, ensure_ascii=False)
            lines.append(f"- {msg[:450]}")
    else:
        lines.append("- 自动检查未识别缺口；仍需按原文方式抽查答案与引用。")
    lines += [
        "", "## 一次简短复核（可选）",
        "把下列 JSON 写入 `/app/work/review.json`（answers 的键是题号；可以只写要改的题，文本可保留原引用）：",
        '```json',
        '{"answers":{"<题号>":"复核后的简短答案"},"notes":["补充限制或人工判断"]}',
        '```',
        "然后执行：`python3 /skills/weekly-skill/scripts/compact.py finalize --output /app/output --work /app/work`。只需这一次命令，脚本同步答案、校验引用、重建归档恢复/索引、刷新校验和与验收。",
    ]
    (work / "brief.md").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return brief


def _review_file_status(work: Path, review_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"exists": review_path.is_file(), "pending": False, "path": str(review_path), "sha256": None}
    if not review_path.is_file():
        return info
    raw = review_path.read_bytes()
    info["sha256"] = core.sha256_bytes(raw)
    applied_path = work / "review_applied.json"
    if applied_path.is_file():
        try:
            applied = core.read_json(applied_path)
            info["pending"] = applied.get("sha256") != info["sha256"]
        except Exception:
            info["pending"] = True
    else:
        info["pending"] = True
    return info


def _apply_review(out: Path, work: Path, review_path: Path) -> dict[str, Any]:
    """把简短复核 JSON 应用到 result/qa（只改答案文本/状态/notes），之后交给 finalize 重建全部派生件。"""
    raw = review_path.read_bytes()
    if len(raw) > 64 * 1024:
        raise core.StewardError("review 文件超过 64KiB；只接受简短复核")
    obj = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(obj, dict):
        raise core.StewardError("review JSON 顶层必须是对象")
    rp, qp = out / "result.json", out / "qa_results.json"
    r, qa = core.read_json(rp), core.read_json(qp)
    qa_rows = qa.get("questions", []) if isinstance(qa.get("questions"), list) else []
    res_rows = r.get("answers") if isinstance(r.get("answers"), list) else []
    if [str(x.get("question", "")) for x in res_rows if isinstance(x, dict)] != [str(x.get("question", "")) for x in qa_rows if isinstance(x, dict)]:
        raise core.StewardError("result.answers 与 qa_results.questions 题集不一致；请先解决后再应用 review")
    # 两份可能只有一份被 Agent 改过；自动取修改时间较新的一份为底稿，避免丢失。
    base_rows = copy.deepcopy(qa_rows if qp.stat().st_mtime_ns > rp.stat().st_mtime_ns else res_rows)
    applied, errors = [], []
    answers_map = obj.get("answers")
    if answers_map is not None and not isinstance(answers_map, (dict, list)):
        raise core.StewardError("review.answers 必须是 {题号: 修订} 对象或修订数组")
    items: list[tuple[str | None, Any]] = []
    if isinstance(answers_map, dict):
        items = list(answers_map.items())
    elif isinstance(answers_map, list):
        for i, val in enumerate(answers_map):
            if not isinstance(val, dict):
                errors.append(f"answers[{i}] 不是对象")
                continue
            items.append((val.get("id") or val.get("question_id") or val.get("question"), val))
    for key, val in items:
        matches = []
        for idx, a in enumerate(base_rows):
            if not isinstance(a, dict):
                continue
            if (key is not None and (a.get("question_id") == key or a.get("id") == key or a.get("question") == key)) or (isinstance(val, dict) and val.get("question") and a.get("question") == val.get("question")):
                matches.append((idx, a))
        if len(matches) != 1:
            errors.append(f"review 题号未唯一匹配：{key!r}")
            continue
        idx, a = matches[0]
        if isinstance(val, str):
            a["answer"] = val
            a["reviewed"] = True
            a["review_source"] = "work/review.json"
            applied.append({"question_id": a.get("question_id") or a.get("id"), "fields": ["answer"]})
        elif isinstance(val, dict):
            changed = []
            if "answer" in val:
                if not isinstance(val["answer"], str):
                    errors.append(f"{key}: answer 必须是字符串")
                    continue
                a["answer"] = val["answer"]
                changed.append("answer")
            if "status" in val:
                a["status"] = str(val["status"])
                changed.append("status")
            if "answer_type" in val:
                a["answer_type"] = str(val["answer_type"])
                changed.append("answer_type")
            if "citations" in val:
                if not isinstance(val["citations"], list):
                    errors.append(f"{key}: citations 必须是数组")
                    continue
                a["citations"] = val["citations"]
                changed.append("citations")
            extra_notes = val.get("notes") or val.get("limitations")
            if extra_notes is not None:
                if isinstance(extra_notes, str):
                    extra_notes = [extra_notes]
                if not isinstance(extra_notes, list) or not all(isinstance(x, str) for x in extra_notes):
                    errors.append(f"{key}: notes 必须是字符串数组")
                    continue
                a.setdefault("limitations", [])
                for x in extra_notes:
                    if x not in a["limitations"]:
                        a["limitations"].append(x)
                changed.append("notes")
            if not changed:
                errors.append(f"{key}: 未提供可应用的 answer/status/notes/citations")
                continue
            a["reviewed"] = True
            a["review_source"] = "work/review.json"
            applied.append({"question_id": a.get("question_id") or a.get("id"), "fields": changed})
        else:
            errors.append(f"{key}: 修订值必须是字符串或对象")
    notes = obj.get("notes") or obj.get("uncertainty")
    if notes is not None:
        if isinstance(notes, str):
            notes = [notes]
        if not isinstance(notes, list) or not all(isinstance(x, str) for x in notes):
            errors.append("notes 必须是字符串数组")
        else:
            r.setdefault("uncertainty", [])
            for x in notes:
                if x not in r["uncertainty"]:
                    r["uncertainty"].append(x)
            applied.append({"notes_added": len(notes)})
    allowed_top = {"answers", "notes", "uncertainty"}
    unknown_top = sorted(set(obj) - allowed_top)
    if unknown_top:
        errors.append("review 含未知顶层键：" + ",".join(unknown_top))
    if errors:
        raise core.StewardError("review 未应用：" + "；".join(errors[:4]))
    # 写入前先回查新引用/哈希/版本；无效 review 不留下半更新状态。
    files_rows = core.read_jsonl(out / "manifests" / "files.jsonl") if (out / "manifests" / "files.jsonl").is_file() else []
    docs = {
        d["doc_id"]: {
            "doc_id": d["doc_id"], "title": d.get("title") or "", "authors": d.get("authors") or [],
            "source_relpath": d.get("canonical_source") or "", "source_paths": d.get("sources") or [],
            "library_relpath": d.get("library_relpath") or "", "version": d.get("version"), "work_id": d.get("work_id"),
            "sha256": d.get("sha256") or "", "size": d.get("size") or 0,
        }
        for d in files_rows if d.get("doc_id")
    }
    segments = core.read_jsonl(out / "manifests" / "segments.jsonl") if (out / "manifests" / "segments.jsonl").is_file() else []
    base_rows = finalize._normalize_answers(base_rows, docs)
    val_errors = finalize._validate_answers(base_rows, docs, segments)
    if val_errors:
        raise core.StewardError("review 未应用：引用回查失败 " + "；".join(f"{e.get('code')}@{e.get('question_id', '')}" for e in val_errors[:4]))
    r["answers"] = base_rows
    r.setdefault("qa", {})
    qa["questions"] = copy.deepcopy(base_rows)
    qa["finalized_at"] = core.now_utc()
    # 两份同步写入，避免后续 finalize 按时间误选旧稿。
    core.dump_json(rp, r)
    core.dump_json(qp, qa)
    answer_updates = sum(1 for x in applied if x.get("fields"))
    return {"applied": applied, "answers_updated": answer_updates, "review_sha256": core.sha256_bytes(raw), "errors": []}


def finalize_command(output: str, work: str, review: str | None = None, prefer: str = "auto", check_only: bool = False) -> dict[str, Any]:
    out, work = Path(output).absolute(), Path(work).absolute()
    review_path = Path(review).absolute() if review else (work / "review.json")
    status = _review_file_status(work, review_path)
    if review and not review_path.is_file():
        return {"ok": False, "mode": "finalize", "errors": [f"指定的 review 文件不存在：{review}"], "handoff": None, "verification": None}
    review_summary = None
    if check_only:
        rep = finalize.finalize_output(out, work, prefer=prefer, check_only=True)
        if status.get("pending"):
            rep["review_pending"] = True
            rep["needs_finalize"] = True
            rep["ok"] = False
            rep.setdefault("warnings", []).append("work/review.json 存在且尚未应用或内容有变化；运行 compact.py finalize 应用")
        else:
            rep["review_pending"] = False
    else:
        if status.get("pending"):
            try:
                review_summary = _apply_review(out, work, review_path)
            except (core.StewardError, ValueError, OSError) as exc:
                return {"ok": False, "mode": "finalize", "errors": [f"review 应用失败：{type(exc).__name__}: {exc}"], "handoff": None, "verification": None, "review_pending": True}
        rep = finalize.finalize_output(out, work, prefer=prefer, check_only=False)
        if review_summary and rep.get("ok"):
            applied_path = work / "review_applied.json"
            core.dump_json(applied_path, {"schema": 1, "review_path": str(review_path), "sha256": review_summary["review_sha256"], "applied_at": core.now_utc(), "applied": review_summary["applied"]})
            fc_path = work / "final_check.json"
            if fc_path.is_file():
                try:
                    fc = core.read_json(fc_path)
                    fc["review_applied"] = review_summary
                    core.dump_json(fc_path, fc)
                except Exception:
                    pass
        # 只要 output 可读就刷新 brief，供下一轮/最终回复引用。
        try:
            write_brief(out, work)
        except Exception:
            pass
    rep = dict(rep)
    rep["review_pending"] = bool(status.get("pending")) if check_only else False
    if review_summary:
        rep["review_applied"] = {"applied": review_summary["applied"], "answers_updated": review_summary["answers_updated"]}
    rep["brief"] = str(work / "brief.md")
    rep["final_check"] = str(work / "final_check.json")
    return rep


def run_command(input_root: str, output: str, work: str, registry: str | None = None, template: str | None = None, structure: str | None = None) -> dict[str, Any]:
    inp, out, wk = Path(input_root).expanduser().absolute(), Path(output).expanduser().absolute(), Path(work).expanduser().absolute()
    prep = None
    if registry:
        prep = prepare(inp, wk, registry, template=template, structure_arg=structure)
    policy_path = wk / "library_policy.json"
    policy_arg = str(policy_path) if policy_path.is_file() else None
    summary = pipeline.run(input_root=inp, output_root=out, work_root=wk, case_path=None, policy_path=policy_arg)
    brief = write_brief(out, wk)
    r = core.read_json(out / "result.json")
    answers = r.get("answers", []) if isinstance(r.get("answers"), list) else []
    return {
        "ok": summary.get("status") != "failed", "mode": "run", "case_id": summary.get("case_id"), "status": summary.get("status"),
        "documents_verified": summary.get("summary", {}).get("verified_documents"),
        "unique_contents": summary.get("summary", {}).get("unique_contents"),
        "duplicate_groups": summary.get("summary", {}).get("exact_duplicate_groups"),
        "answers": {"total": len(answers), "answered": sum(1 for a in answers if isinstance(a, dict) and a.get("status") == "answered")},
        "gaps": len(brief.get("gaps", [])), "prepare": prep,
        "brief": str(wk / "brief.md"), "result": str(out / "result.json"), "next": "读 /app/work/brief.md；如需修订写 /app/work/review.json，然后运行 compact.py finalize",
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="compact.py", description="Compact research-handover Skill：准备 placements → 运行 → 简短复核 → 一键最终校验。", epilog="常用：prepare --input /input --work /app/work --registry <相对路径>；run --input /input --output /app/output --work /app/work；finalize --output /app/output --work /app/work")
    p.add_argument("--version", action="version", version=f"research-vault-steward compact ({VERSION})")
    sub = p.add_subparsers(dest="command", required=True)
    pr = sub.add_parser("prepare", help="安全读取工单许可的相对路径登记表，生成可预览 placements 与 work/library_policy.json（不落库）")
    pr.add_argument("--input", default="/input")
    pr.add_argument("--work", default="/app/work")
    pr.add_argument("--registry", required=True, help="input 内相对路径；必须被 case.materials 允许阅读且不属于拒绝范围")
    pr.add_argument("--template", default=None, help="登记文件目标归位目录模板，默认 01_正文/{work_id}/{version}；可用 {work_id}/{version}/{alias}/{record_id}")
    pr.add_argument("--structure", default=None, help="可选 JSON 文件或内联对象：registry_template、unregistered[{match_contains,dir}]、default_dir")
    ru = sub.add_parser("run", help="执行完整真实流水线并生成短摘要 brief.md（可带 --registry 自动先生成 placements）")
    ru.add_argument("--input", default="/input")
    ru.add_argument("--output", default="/app/output")
    ru.add_argument("--work", default="/app/work")
    ru.add_argument("--registry", default=None, help="可选：先 prepare 此相对路径登记表，再自动使用生成的 work/library_policy.json")
    ru.add_argument("--template", default=None)
    ru.add_argument("--structure", default=None)
    fi = sub.add_parser("finalize", help="Agent 简短复核后的一键最终校验/同步/重建归档恢复/刷新校验和与验收")
    fi.add_argument("--output", default="/app/output")
    fi.add_argument("--work", default="/app/work")
    fi.add_argument("--review", default=None, help="简短复核 JSON，默认 work/review.json（存在且未应用时自动使用）")
    fi.add_argument("--prefer", choices=["auto", "result", "qa"], default="auto")
    fi.add_argument("--check-only", action="store_true", help="只读检查；若有未应用 review 或需重收尾，退出码 2")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "prepare":
            res = prepare(args.input, args.work, args.registry, template=args.template, structure_arg=args.structure)
        elif args.command == "run":
            res = run_command(args.input, args.output, args.work, registry=args.registry, template=args.template, structure=args.structure)
        elif args.command == "finalize":
            rep = finalize_command(args.output, args.work, review=args.review, prefer=args.prefer, check_only=args.check_only)
            res = {
                "ok": bool(rep.get("ok")), "mode": "finalize-check" if args.check_only else "finalize",
                "handoff": (rep.get("handoff") or {}).get("verdict") if isinstance(rep.get("handoff"), dict) else rep.get("handoff"),
                "verification_ok": (rep.get("verification") or {}).get("ok") if isinstance(rep.get("verification"), dict) else None,
                "answers_checked": rep.get("answers_checked"), "answers_count": rep.get("answers_count"),
                "citation_errors": rep.get("citation_errors", []), "library_errors": rep.get("library_errors", []),
                "errors": rep.get("errors", []), "review_pending": rep.get("review_pending"), "review_applied": rep.get("review_applied"),
                "changes": rep.get("changes", []), "brief": rep.get("brief"), "final_check": rep.get("final_check"),
            }
        else:
            raise core.StewardError("未知命令")
    except (core.StewardError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
