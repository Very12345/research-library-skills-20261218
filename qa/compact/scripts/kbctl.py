#!/usr/bin/env python3
"""Offline, evidence-first research library controller.

The controller never follows document symlinks, checks access policy before
opening content, and keeps every generated artifact inside the requested work
and output directories.  It has no network code path.
"""
from __future__ import annotations

import argparse
import copy
import csv
import difflib
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


LEVEL = 10
RELEASE = "compact"
SCHEMA = "research-kb-evidence/v1"
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TEXT_BYTES = 12 * 1024 * 1024
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".rst", ".log", ".json", ".jsonl", ".yaml",
    ".yml", ".xml", ".html", ".htm", ".tex", ".bib", ".csv", ".tsv", ".py",
}
IGNORED_DIRS = {".git", "__pycache__", "node_modules", ".pytest_cache"}
GOVERNANCE_WORDS = ("admin", "version_note", "version-note", "changelog", "版本说明", "行政", "变更记录")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm(text: Any) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(text or "")).lower()).strip()


def canon(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_obj(value: Any) -> str:
    return hashlib.sha256(canon(value).encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def read_json(path: Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def is_within(path: Path, root: Path) -> bool:
    try:
        p = os.path.normcase(os.path.realpath(str(path)))
        r = os.path.normcase(os.path.realpath(str(root)))
        return os.path.commonpath([p, r]) == r
    except (ValueError, OSError):
        return False


def ensure_safe_write(path: Path, root: Path) -> None:
    """Reject a write whose existing path or a parent traverses a symlink."""
    path = Path(path).absolute()
    root = Path(root).absolute()
    if not is_within(path, root):
        raise ValueError(f"write outside allowed root: {path}")
    probe = path
    while probe != root and probe != probe.parent:
        if probe.is_symlink():
            raise ValueError(f"refusing symlink write target: {probe}")
        probe = probe.parent


def relpath(path: Path, root: Path) -> str:
    try:
        return os.path.relpath(str(path), str(root)).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def iter_scopes(case: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """Yield case/container dictionaries in deterministic breadth-first order."""
    queue: list[tuple[dict[str, Any], int]] = [(case, 0)]
    seen: set[int] = set()
    while queue:
        obj, depth = queue.pop(0)
        if id(obj) in seen or depth > 4:
            continue
        seen.add(id(obj))
        yield obj
        for key, value in obj.items():
            if isinstance(value, dict) and key.lower() in {
                "workorder", "work_order", "task", "input", "inputs", "request",
                "payload", "data", "metadata", "library", "case", "context", "job",
            }:
                queue.append((value, depth + 1))
            elif isinstance(value, list) and key.lower() in {"workorder", "work_orders"}:
                for child in value:
                    if isinstance(child, dict):
                        queue.append((child, depth + 1))


def first_value(case: dict[str, Any], keys: Iterable[str]) -> Any:
    keys = tuple(k.lower() for k in keys)
    for scope in iter_scopes(case):
        for key, value in scope.items():
            if key.lower() in keys and value not in (None, "", []):
                return value
    return None


def collect_lists(case: dict[str, Any], keys: Iterable[str]) -> list[Any]:
    keyset = {k.lower() for k in keys}
    found: list[Any] = []
    seen: set[str] = set()
    for scope in iter_scopes(case):
        for key, value in scope.items():
            if key.lower() not in keyset:
                continue
            values = value if isinstance(value, list) else [value]
            for item in values:
                marker = canon(item) if isinstance(item, (dict, list)) else str(item)
                if marker not in seen:
                    seen.add(marker)
                    found.append(item)
    return found


def item_text(item: Any, keys: Iterable[str]) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        lowered = {str(k).lower(): v for k, v in item.items()}
        for key in keys:
            value = lowered.get(key.lower())
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def normalize_questions(items: list[Any], prefix: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, item in enumerate(items, 1):
        text = item_text(item, ("text", "question", "query", "prompt", "title", "内容", "问题"))
        if not text:
            continue
        ident = str(item.get("id") or item.get("qid") or f"{prefix}{index}") if isinstance(item, dict) else f"{prefix}{index}"
        raw = {k: v for k, v in item.items() if not str(k).startswith("_")} if isinstance(item, dict) else item
        out.append({"id": ident, "text": text, "_raw": raw})
    return out


def infer_case_plan(case: dict[str, Any]) -> dict[str, Any]:
    questions = normalize_questions(
        collect_lists(case, ("questions", "qa_questions", "queries", "qa", "问题", "问答任务")),
        "q",
    )
    searches = normalize_questions(
        collect_lists(case, ("searches", "search_requests", "search_tasks", "search_queries", "检索任务")),
        "s",
    )
    # A scalar question is accepted, but a long instruction blob is not a query.
    for key in ("question", "query"):
        value = first_value(case, (key,))
        if isinstance(value, str) and value.strip() and len(value.strip()) <= 500:
            if not any(norm(value) == norm(q["text"]) for q in questions + searches):
                questions.append({"id": f"q{len(questions) + 1}", "text": value.strip(), "_raw": value})
    jobs: list[dict[str, Any]] = []
    for source_key in ("operations", "jobs", "actions", "steps"):
        for index, raw in enumerate(collect_lists(case, (source_key,)), 1):
            if isinstance(raw, str):
                job = {"id": f"op{index}", "kind": raw.strip(), "_raw": raw}
            elif isinstance(raw, dict):
                kind = str(raw.get("op") or raw.get("kind") or raw.get("type") or raw.get("action") or "").strip()
                job = dict(raw)
                job["id"] = str(raw.get("id") or f"op{index}")
                job["kind"] = kind
            else:
                continue
            if job.get("kind"):
                jobs.append(job)
    # Do not double-run questions/searches that are also listed as operations.
    for job in jobs:
        kind = norm(job.get("kind", ""))
        if kind in {"search", "检索", "search_library"}:
            text = item_text(job, ("query", "text", "q", "关键词"))
            if text and not any(norm(text) == norm(s["text"]) for s in searches):
                searches.append({"id": job["id"], "text": text, "_raw": job})
        elif kind in {"ask", "question", "qa", "answer", "问答", "query"}:
            text = item_text(job, ("question", "text", "query", "q"))
            if text and not any(norm(text) == norm(q["text"]) for q in questions):
                questions.append({"id": job["id"], "text": text, "_raw": job})
    recovery_jobs = [j for j in jobs if norm(j.get("kind", "")) in {
        "recover", "recover_index", "recover-index", "repair_index", "repair-index",
        "rebuild_index", "rebuild-index", "reindex", "恢复索引", "修复索引",
    }]
    recovery = first_value(case, ("recovery", "index_recovery", "recover_index"))
    if recovery not in (None, False, "", [], {}) and not recovery_jobs:
        recovery_jobs.append({"id": "op-recovery", "kind": "recover_index", "_raw": recovery})
    return {"questions": questions, "searches": searches, "jobs": jobs, "recovery_jobs": recovery_jobs}


def _looks_like_path(text: str) -> bool:
    return bool(re.search(r"[\\/]", text) or re.search(r"\.[A-Za-z0-9]{1,6}$", text))


def _resolve_candidate(raw: str, base: Path, roots: list[Path]) -> Path:
    p = Path(raw)
    if p.is_absolute():
        return p
    candidate = base / p
    if candidate.exists():
        return candidate
    for root in roots:
        candidate = root / p
        if candidate.exists():
            return candidate
    return base / p


def _find_root_values(case: dict[str, Any], base: Path) -> list[Path]:
    """Discover roots only inside the case directory; no global filesystem fallback.

    Explicit root values are authorized only when they resolve to a child of the
    directory containing case.json.  Using first_value/collect_lists still
    handles nested workorders, but an absolute path or ../ that escapes the case
    directory is ignored rather than scanned.
    """
    roots: list[Path] = []
    keys = (
        "library_root", "materials_root", "corpus_root", "library_dir", "data_root",
        "knowledge_base", "input_root", "document_root", "materials_dir", "library_path",
        "资料根目录", "知识库目录", "输入目录",
    )
    for key in keys:
        value = first_value(case, (key,))
        if isinstance(value, str) and value.strip():
            p = _resolve_candidate(value.strip(), base, [base])
            if p.is_dir() and is_within(p, base):
                roots.append(p)
    # A materials/library value can itself be a directory or a list of paths.
    for key in ("materials", "library", "corpus", "data"):
        value = first_value(case, (key,))
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, dict):
                try:
                    denied, _ = _rule_denies(item, "_discovery_")
                except Exception:
                    denied = False
                if denied:
                    # A denied material directory must never become a scan root.
                    continue
            raw = item if isinstance(item, str) else item_text(item, ("root", "directory", "dir", "path"))
            raw = raw.strip() if isinstance(raw, str) else ""
            if raw and not _looks_like_path(raw) and Path(raw).is_absolute():
                raw = ""
            if raw:
                p = _resolve_candidate(raw, base, [base])
                if p.is_dir() and is_within(p, base):
                    roots.append(p)
    if not roots:
        roots.append(base)
    unique: list[Path] = []
    for root in roots:
        try:
            rp = root.resolve()
        except OSError:
            continue
        if rp not in unique:
            unique.append(rp)
    return unique


def _extract_doc_entries(case: dict[str, Any], base: Path, roots: list[Path]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in collect_lists(case, ("documents", "files", "materials", "document_entries", "资料", "文件")):
        if isinstance(raw, str):
            if not _looks_like_path(raw):
                continue
            meta = {"path": raw}
        elif isinstance(raw, dict):
            path_value = ""
            for key in ("path", "file", "filepath", "file_path", "filename", "source_path", "路径", "文件"):
                value = raw.get(key)
                if isinstance(value, str) and value.strip():
                    path_value = value.strip()
                    break
            if not path_value:
                continue
            meta = dict(raw)
            meta["path"] = path_value
        else:
            continue
        # A directory entry is expanded by discovery, not opened as a document.
        candidate = _resolve_candidate(meta["path"], base, roots)
        if candidate.is_dir():
            continue
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        entries.append(meta)
    return entries


def _abs_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _under_prefix(path: Path, prefix: Path) -> bool:
    p = _abs_key(path)
    r = _abs_key(prefix)
    return p == r or p.startswith(r + os.sep)


def _material_path_entries(case: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    result: list[tuple[dict[str, Any], str]] = []
    for raw in collect_lists(case, ("documents", "files", "materials", "document_entries", "资料", "文件")):
        if isinstance(raw, str):
            if _looks_like_path(raw):
                result.append(({"path": raw}, raw))
        elif isinstance(raw, dict):
            for key in ("path", "file", "filepath", "file_path", "filename", "source_path", "路径", "文件"):
                value = raw.get(key)
                if isinstance(value, str) and value.strip():
                    result.append((dict(raw), value.strip()))
                    break
    return result


def _denied_discovery_paths(case: dict[str, Any], base: Path, roots: list[Path], principal: str,
                            denied_paths: list[str]) -> tuple[list[Path], set[str]]:
    """Collect denied directory prefixes and denied file keys before walking.

    Directory entries from root denied_paths and from materials whose access is
    denied are pruned at their parent, so os.walk never enumerates those
    subtrees.  A material entry may name a directory even if it does not exist
    yet; extensionless or slash-terminated paths are therefore treated as
    subtree prefixes.
    """
    prefixes: list[Path] = []
    files: set[str] = set()
    for raw in denied_paths:
        value = str(raw).replace("\\", "/").strip()
        if not value:
            continue
        p = Path(value)
        candidates = [p] if p.is_absolute() else [base / p] + [root / p for root in roots]
        is_dir_hint = value.endswith("/") or (p.suffix == "" and (not candidates[0].exists() or candidates[0].is_dir()))
        for candidate in candidates:
            if candidate.is_dir() or is_dir_hint:
                prefixes.append(candidate)
            else:
                files.add(_abs_key(candidate))
    for entry, raw_path in _material_path_entries(case):
        denied, _ = _rule_denies(entry, principal)
        if not denied:
            continue
        candidate = _resolve_candidate(raw_path, base, roots)
        is_dir_hint = raw_path.replace("\\", "/").endswith("/") or (candidate.is_dir())
        if is_dir_hint:
            prefixes.append(candidate)
        elif not candidate.exists() and Path(raw_path).suffix == "":
            prefixes.append(candidate)
        else:
            files.add(_abs_key(candidate))
    unique: list[Path] = []
    seen: set[str] = set()
    for prefix in prefixes:
        key = _abs_key(prefix)
        if key not in seen:
            seen.add(key)
            unique.append(prefix)
    return unique, files


def _discover_files(roots: list[Path], exclude: set[str], denied_prefixes: list[Path] | None = None,
                    denied_files: set[str] | None = None) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    denied_prefixes = denied_prefixes or []
    denied_files = denied_files or set()
    for root in roots:
        if not root.is_dir():
            continue
        if any(_under_prefix(root, prefix) for prefix in denied_prefixes):
            continue
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            current_path = Path(current)
            dirs[:] = sorted(
                d for d in dirs
                if d not in IGNORED_DIRS
                and not (current_path / d).is_symlink()
                and not (current_path / d).name.startswith(".kb-")
                and not any(_under_prefix(current_path / d, prefix) for prefix in denied_prefixes)
            )
            for name in sorted(files):
                p = current_path / name
                key = os.path.normcase(os.path.abspath(str(p)))
                if (key in seen or key in exclude or key in denied_files or
                        any(_under_prefix(p, prefix) for prefix in denied_prefixes)):
                    continue
                seen.add(key)
                found.append(p)
    return found


def _add_policy_rule(policy: dict[str, list[Any]], key: str, rule: Any) -> None:
    key = str(key).replace("\\", "/").strip()
    if not key:
        return
    policy.setdefault(key, []).append(rule)


def _load_permission_policy(case: dict[str, Any]) -> tuple[dict[str, list[Any]], str, list[str]]:
    raw_policies = collect_lists(case, ("permissions", "access_control", "acl", "访问权限"))
    principal = str(
        os.environ.get("KB_PRINCIPAL")
        or first_value(case, ("principal", "requester", "user", "reader", "请求人"))
        or "current_user"
    )
    policy: dict[str, list[Any]] = {}
    denied_paths: list[str] = []

    def add_entry(entry: dict[str, Any]) -> None:
        p = entry.get("path") or entry.get("file") or entry.get("filepath") or entry.get("file_path") or entry.get("id")
        if p:
            _add_policy_rule(policy, str(p), entry)

    for raw in raw_policies:
        if isinstance(raw, dict):
            for key, value in raw.items():
                lk = str(key).lower()
                if lk in {"entries", "rules", "documents", "files"}:
                    if isinstance(value, list):
                        for entry in value:
                            if isinstance(entry, dict):
                                add_entry(entry)
                    elif isinstance(value, dict):
                        for nested_path, nested_rule in value.items():
                            _add_policy_rule(policy, str(nested_path), nested_rule)
                    continue
                if lk == "default":
                    _add_policy_rule(policy, "*", value)
                    continue
                _add_policy_rule(policy, str(key), value)
        elif isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    add_entry(entry)
                elif isinstance(entry, str) and entry.strip():
                    _add_policy_rule(policy, entry, False)
    # A root-level denial list is independent of permissions/acl entries and is
    # merged with every rule before any content open.  Directory entries cover
    # their complete descendant subtree.
    for raw in collect_lists(case, (
        "denied_paths", "denied_files", "blocked_paths", "restricted_paths",
        "forbidden_paths", "deny_paths", "private_paths", "不可读路径", "禁读路径", "拒绝路径",
    )):
        values = raw if isinstance(raw, list) else [raw]
        for item in values:
            if isinstance(item, str) and item.strip():
                denied_paths.append(item.strip())
            elif isinstance(item, dict):
                p = item.get("path") or item.get("file") or item.get("dir") or item.get("directory")
                if p:
                    denied_paths.append(str(p).strip())
    denied_paths = list(dict.fromkeys(x.replace("\\", "/").strip() for x in denied_paths if x.replace("\\", "/").strip()))
    return policy, principal, denied_paths


def _rules_for_path(policy: dict[str, list[Any]], path: Path, candidates: list[str]) -> list[Any]:
    """Merge all exact, ancestor-directory, and glob rules that cover a path."""
    path_posix = os.path.normpath(str(path)).replace("\\", "/")
    norm_candidates = []
    for candidate in candidates + [str(path), path_posix]:
        c = str(candidate).replace("\\", "/").strip()
        if c.startswith("./"):
            c = c[2:]
        norm_candidates.append(c)
    matched: list[Any] = []
    for raw_key, rules in policy.items():
        key = str(raw_key).replace("\\", "/").strip()
        if key.startswith("./"):
            key = key[2:]
        hit = False
        if any(ch in key for ch in "*?[]"):
            hit = any(fnmatch.fnmatch(c, key) or fnmatch.fnmatch(path.name, key) for c in norm_candidates if c)
        else:
            prefix = key.rstrip("/")
            for c in norm_candidates:
                if c == key or c == prefix or c.startswith(prefix + "/"):
                    hit = True
                    break
                # On Windows a drive-letter absolute key needs case-insensitive
                # prefix matching while POSIX remains exact.
                if os.name == "nt" and c.lower().startswith(prefix.lower() + "/"):
                    hit = True
                    break
        if hit:
            matched.extend(rules)
    return matched


def _denied_path_match(entry: str, path: Path, root: Path | None) -> str | None:
    """Return a reason if a denied_paths entry covers this file or directory subtree."""
    raw = str(entry).replace("\\", "/").strip()
    if not raw:
        return None
    path_posix = os.path.normpath(str(path)).replace("\\", "/")
    rel = relpath(path, root) if root is not None else path.name
    rel = rel.replace("\\", "/").lstrip("./")
    parts = [p for p in rel.split("/") if p]
    raw_no_dot = raw.lstrip("./") if raw.startswith("./") else raw
    if any(ch in raw_no_dot for ch in "*?[]"):
        if fnmatch.fnmatch(path_posix, raw_no_dot) or fnmatch.fnmatch(rel, raw_no_dot) or fnmatch.fnmatch(path.name, raw_no_dot):
            return "denied_paths_glob"
        return None
    # Absolute path entries (POSIX or Windows drive paths) match via subtree.
    looks_absolute = raw_no_dot.startswith("/") or bool(re.match(r"^[A-Za-z]:/", raw_no_dot))
    if looks_absolute:
        target = os.path.normpath(raw_no_dot).replace("\\", "/")
        target_n = target.rstrip("/")
        actual_n = path_posix.rstrip("/")
        cmp_actual, cmp_target = (actual_n.lower(), target_n.lower()) if os.name == "nt" else (actual_n, target_n)
        if cmp_actual == cmp_target or cmp_actual.startswith(cmp_target + "/"):
            return "denied_paths_subtree" if cmp_actual != cmp_target else "denied_paths_exact"
        return None
    target = raw_no_dot.rstrip("/")
    if not target:
        return None
    if rel == target:
        return "denied_paths_exact"
    if rel.startswith(target + "/"):
        return "denied_paths_subtree"
    # A bare directory/file name in denied_paths applies at any depth, and a
    # directory name covers every descendant even when nested under another dir.
    if "/" not in target:
        if path.name == target or target in parts:
            return "denied_paths_subtree" if path.name != target else "denied_paths_exact"
    return None


def _rule_denies(rule: Any, principal: str) -> tuple[bool, str]:
    if rule is None:
        return False, "no_explicit_rule"
    if isinstance(rule, list):
        for one in rule:
            denied, code = _rule_denies(one, principal)
            if denied:
                return True, code
        return False, "no_denying_rule"
    if isinstance(rule, bool):
        return (not rule), "explicit_boolean"
    if isinstance(rule, str):
        word = norm(rule)
        if word in {
            "deny", "denied", "restricted", "denied_read", "deny_read", "read_denied", "no_read",
            "forbid", "forbidden", "blocked", "private", "no", "false", "禁读", "受限", "拒绝", "无权限",
        }:
            return True, "explicit_deny"
        return False, "explicit_allow"
    if isinstance(rule, dict):
        allowed_principals = []
        for key in ("allowed_principals", "allowed_users", "allow", "readers", "principals"):
            value = rule.get(key)
            if isinstance(value, list):
                allowed_principals.extend(str(v) for v in value)
            elif isinstance(value, str):
                allowed_principals.append(value)
        denied_principals = []
        for key in ("denied_principals", "denied_users", "deny", "blocked_users"):
            value = rule.get(key)
            if isinstance(value, list):
                denied_principals.extend(str(v) for v in value)
            elif isinstance(value, str):
                denied_principals.append(value)
        if "*" not in denied_principals and principal in denied_principals:
            return True, "principal_explicitly_denied"
        if allowed_principals and "*" not in allowed_principals and principal not in allowed_principals:
            return True, "principal_not_allowlisted"
        if "read" in rule and rule["read"] in (False, 0, "false", "no", "deny", "denied"):
            return True, "read_flag_false"
        for key in ("access", "mode", "permission", "status", "readable"):
            value = rule.get(key)
            if value in (False, 0, "false", "no", "deny", "denied", "restricted", "forbidden", "受限", "无权限"):
                return True, f"{key}_denied"
            if value is True and key == "readable":
                return False, "readable_true"
        return False, "rule_allows"
    return False, "rule_allows"


def permission_preflight(path: Path, policy: dict[str, list[Any]], principal: str, root: Path | None = None,
                         doc_entry: dict[str, Any] | None = None,
                         denied_paths: list[str] | None = None) -> dict[str, Any]:
    """Inspect metadata only.  No document bytes are opened in this function."""
    report: dict[str, Any] = {
        "path": str(path), "principal": principal, "checked_before_read": True,
        "allowed": False, "reason": None, "symlink": False,
    }
    try:
        st = os.lstat(path)
        report["mode"] = oct(stat.S_IMODE(st.st_mode))
        report["is_regular"] = stat.S_ISREG(st.st_mode)
        report["mode_read_bits"] = bool(stat.S_IMODE(st.st_mode) & 0o444)
    except OSError as exc:
        report["reason"] = "stat_failed"
        report["detail"] = str(exc)
        return report
    if stat.S_ISLNK(st.st_mode):
        report["symlink"] = True
        report["reason"] = "symlink_not_followed"
        return report
    if not stat.S_ISREG(st.st_mode):
        report["reason"] = "not_regular_file"
        return report
    # Hard denials are evaluated first.  No allow rule, document metadata flag,
    # or explicit principal permission can override them.
    for denied_entry in denied_paths or []:
        hard_code = _denied_path_match(denied_entry, path, root)
        if hard_code:
            report["policy_code"] = hard_code
            report["reason"] = hard_code
            report["denied_by"] = "denied_paths"
            return report
    candidates = [path.name]
    if root is not None:
        candidates.extend([relpath(path, root), str(path).replace("\\", "/")])
    rules = _rules_for_path(policy, path, candidates)
    # per-document material metadata participates in the same deny-first merge.
    if isinstance(doc_entry, dict):
        rules.append(doc_entry)
    elif doc_entry is not None:
        rules.append(doc_entry)
    denial_codes: list[str] = []
    for rule in rules:
        denied, code = _rule_denies(rule, principal)
        if denied:
            denial_codes.append(code)
    report["policy_code"] = denial_codes[0] if denial_codes else ("no_explicit_rule" if not rules else "allow_rules_only")
    report["policy_rule_count"] = len(rules)
    if denial_codes:
        report["reason"] = denial_codes[0]
        return report
    mode = stat.S_IMODE(st.st_mode)
    if not (mode & 0o444):
        report["reason"] = "no_read_permission_bits"
        return report
    # os.access consults ACLs at runtime; it does not read file content.
    if not os.access(path, os.R_OK):
        report["reason"] = "os_access_denied"
        return report
    report["allowed"] = True
    report["reason"] = "allowed"
    return report


def _doc_meta(doc_entry: dict[str, Any] | None, path: Path, root: Path | None) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if doc_entry:
        meta = {k: v for k, v in doc_entry.items() if k != "path"}
    rel = relpath(path, root) if root else path.name
    meta.setdefault("doc_id", meta.get("id") or meta.get("doc_id") or f"d{sha256_bytes(rel.encode('utf-8'))[:10]}")
    meta.setdefault("title", meta.get("title") or meta.get("name") or path.stem)
    if "aliases" in meta and isinstance(meta["aliases"], str):
        meta["aliases"] = [x.strip() for x in re.split(r"[,，;；/|]", meta["aliases"]) if x.strip()]
    if not isinstance(meta.get("aliases"), list):
        meta["aliases"] = []
    meta["relative_path"] = rel
    return meta


def inventory_documents(case: dict[str, Any], case_path: Path, task_path: Path | None = None) -> dict[str, Any]:
    """Discover and preflight every candidate without leaking denied content."""
    base = case_path.resolve().parent
    roots = _find_root_values(case, base)
    explicit = _extract_doc_entries(case, base, roots)
    excluded = {os.path.normcase(os.path.abspath(str(case_path.resolve())))}
    if task_path is not None:
        excluded.add(os.path.normcase(os.path.abspath(str(task_path.resolve()))))
    policy, principal, denied_paths = _load_permission_policy(case)
    denied_prefixes, denied_files = _denied_discovery_paths(case, base, roots, principal, denied_paths)
    excluded.update(denied_files)
    discovered = _discover_files(roots, excluded, denied_prefixes, denied_files)
    combined: list[tuple[Path, dict[str, Any] | None]] = []
    seen: set[str] = set()
    for entry in explicit:
        p = _resolve_candidate(str(entry["path"]), base, roots)
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen:
            continue
        seen.add(key)
        combined.append((p, entry))
    for p in discovered:
        key = os.path.normcase(os.path.abspath(str(p)))
        if key in seen:
            continue
        seen.add(key)
        # metadata may refer to a relative filename discovered from a root
        found_meta = None
        for entry in explicit:
            ep = _resolve_candidate(str(entry["path"]), base, roots)
            if ep.name == p.name and not ep.exists():
                found_meta = entry
                break
        combined.append((p, found_meta))
    docs: list[dict[str, Any]] = []
    used_ids: dict[str, int] = {}
    for path, entry in combined:
        # Explicit paths can name an allowed child under the case directory;
        # otherwise only the case parent and its explicitly discovered child
        # roots are in scope.  There is deliberately no global /input fallback.
        allowed_roots = roots + [base]
        if not any(is_within(path, root) for root in allowed_roots) and path.exists():
            report = {"allowed": False, "reason": "outside_authorized_scope", "checked_before_read": True, "principal": principal}
            meta = _doc_meta(entry, path, None)
            doc_id = str(meta["doc_id"])
            docs.append({"doc_id": doc_id, "metadata": meta, "source_path": str(path), "relative_path": meta["relative_path"],
                         "exists": True, "permission": report, "access": "denied", "skip_reason": report["reason"]})
            continue
        root = next((r for r in roots if is_within(path, r)), base)
        meta = _doc_meta(entry, path, root)
        doc_id = str(meta["doc_id"])
        if doc_id in used_ids:
            used_ids[doc_id] += 1
            doc_id = f"{doc_id}-{used_ids[doc_id]}"
            meta["doc_id"] = doc_id
        else:
            used_ids[doc_id] = 1
        report = permission_preflight(path, policy, principal, root, doc_entry=entry, denied_paths=denied_paths)
        exists = path.exists() or path.is_symlink()
        doc: dict[str, Any] = {
            "doc_id": doc_id, "metadata": meta, "source_path": str(path),
            "relative_path": meta["relative_path"], "exists": exists,
            "permission": report, "access": "allowed" if report.get("allowed") else "denied",
        }
        if not exists:
            doc["access"] = "missing"
            doc["skip_reason"] = "file_missing"
        elif not report.get("allowed"):
            doc["skip_reason"] = report.get("reason")
        docs.append(doc)
    docs.sort(key=lambda d: (d["relative_path"], d["doc_id"]))
    return {"case_path": str(case_path.resolve()), "base_dir": str(base), "roots": [str(r) for r in roots],
            "principal": principal, "documents": docs, "discovered_count": len(combined)}


def _decode_text(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16"), "utf-16"
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), "latin-1-fallback"


def _split_sentences(text: str) -> list[tuple[int, int, str]]:
    """Return (start, end, quote) spans without inventing punctuation."""
    spans: list[tuple[int, int, str]] = []
    n = len(text)
    start = 0
    i = 0
    while i < n:
        ch = text[i]
        boundary = ch in "。！？!?；;"
        if ch == "." and i + 1 < n and text[i + 1].isspace() and not (i > 0 and text[i - 1].isdigit() and i + 1 < n and text[i + 1].isdigit()):
            boundary = True
        if boundary:
            end = i + 1
            while end < n and text[end] in "”’」』）)]":
                end += 1
            _append_span(spans, text, start, end)
            start = end
            i = end
            continue
        i += 1
    _append_span(spans, text, start, n)
    # Further split pathological long lines at whitespace so each quote stays usable.
    result: list[tuple[int, int, str]] = []
    for s, e, quote in spans:
        if len(quote) <= 700:
            result.append((s, e, quote))
            continue
        a = s
        while e - a > 700:
            cut = text.rfind(" ", a, a + 700)
            if cut <= a:
                cut = a + 700
            _append_span(result, text, a, cut)
            a = cut
        _append_span(result, text, a, e)
    return result


def _append_span(spans: list[tuple[int, int, str]], text: str, start: int, end: int) -> None:
    raw = text[start:end]
    if not raw.strip():
        return
    lead = len(raw) - len(raw.lstrip())
    trail = len(raw) - len(raw.rstrip())
    s = start + lead
    e = end - trail
    quote = text[s:e]
    if quote:
        spans.append((s, e, quote))


def _text_units(doc_id: str, text: str, prefix: str = "L", offset_base: int = 1) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), offset_base):
        for seg_no, (s, e, quote) in enumerate(_split_sentences(line), 1):
            units.append({
                "doc_id": doc_id, "locator": f"{prefix}{line_no}#s{seg_no}",
                "text": quote, "char_start": s, "char_end": e,
                "line": line_no, "segment": seg_no,
            })
    return units


def extract_text_units(doc_id: str, data: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text, encoding = _decode_text(data)
    if len(text.encode("utf-8", errors="ignore")) > MAX_TEXT_BYTES:
        raise ValueError("text_too_large")
    return _text_units(doc_id, text), {"format": "text", "encoding": encoding, "characters": len(text)}


def _pdf_units(doc_id: str, path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    exe = shutil.which("pdftotext")
    if not exe:
        raise RuntimeError("pdftotext_not_installed")
    proc = subprocess.run([exe, "-enc", "UTF-8", "-layout", str(path), "-"], capture_output=True, timeout=45)
    if proc.returncode != 0:
        raise RuntimeError("pdf_extract_failed:" + proc.stderr.decode("utf-8", "replace")[:120])
    text = proc.stdout.decode("utf-8", "replace")
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    units: list[dict[str, Any]] = []
    for page_no, page in enumerate(pages, 1):
        for line_no, line in enumerate(page.splitlines(), 1):
            for seg_no, (s, e, quote) in enumerate(_split_sentences(line), 1):
                units.append({
                    "doc_id": doc_id, "locator": f"page:{page_no}:l{line_no}#s{seg_no}",
                    "text": quote, "char_start": s, "char_end": e,
                    "page": page_no, "line": line_no, "segment": seg_no,
                })
    if not units:
        raise RuntimeError("no_extractable_text")
    return units, {"format": "pdf", "pages": len(pages)}


def _docx_xml_text(element: ET.Element) -> str:
    parts: list[str] = []
    for node in element.iter():
        if node.tag.endswith("}t") and node.text:
            parts.append(node.text)
        elif node.tag.endswith("}tab"):
            parts.append("\t")
        elif node.tag.endswith("}br"):
            parts.append("\n")
    return "".join(parts)


def _docx_units(doc_id: str, data: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("docx_missing_document_xml")
        root = ET.fromstring(zf.read("word/document.xml"))
    units: list[dict[str, Any]] = []
    paragraphs = [el for el in root.iter() if el.tag.endswith("}p")]
    for para_no, paragraph in enumerate(paragraphs, 1):
        text = _docx_xml_text(paragraph)
        if not text.strip():
            continue
        for seg_no, (s, e, quote) in enumerate(_split_sentences(text), 1):
            units.append({
                "doc_id": doc_id, "locator": f"para:{para_no}#s{seg_no}", "text": quote,
                "char_start": s, "char_end": e, "paragraph": para_no, "segment": seg_no,
            })
    if not units:
        raise RuntimeError("no_extractable_text")
    return units, {"format": "docx", "paragraphs": len(paragraphs)}


def _xlsx_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    values: list[str] = []
    for si in root:
        if not si.tag.endswith("}si"):
            continue
        values.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
    return values


def _xlsx_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    ns_main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns_pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    shared = _xlsx_shared_strings(zf)
    rels: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        relroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in relroot:
            if rel.tag.endswith("}Relationship"):
                rels[rel.attrib.get("Id", "")] = rel.attrib.get("Target", "")
    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in zf.namelist():
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        for sheet in wb.iter(f"{{{ns_main}}}sheet"):
            name = sheet.attrib.get("name", "Sheet")
            target = rels.get(sheet.attrib.get(f"{{{ns_rel}}}id", ""), "")
            if not target:
                continue
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target.lstrip("./")
            if target in zf.namelist():
                sheets.append((name, target))
    if not sheets:
        sheets = [(Path(n).stem, n) for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
    return sheets


def _xlsx_units(doc_id: str, data: bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    units: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared = _xlsx_shared_strings(zf)
        for sheet_name, sheet_path in _xlsx_sheets(zf):
            root = ET.fromstring(zf.read(sheet_path))
            for cell in root.iter():
                if not cell.tag.endswith("}c"):
                    continue
                coord = cell.attrib.get("r", "?")
                typ = cell.attrib.get("t", "")
                v = next((n.text or "" for n in cell if n.tag.endswith("}v")), "")
                if typ == "s" and v.isdigit() and int(v) < len(shared):
                    value = shared[int(v)]
                elif typ == "inlineStr":
                    value = "".join(t.text or "" for t in cell.iter() if t.tag.endswith("}t"))
                else:
                    value = v
                value = str(value).strip()
                if not value:
                    continue
                units.append({
                    "doc_id": doc_id, "locator": f"sheet:{sheet_name}!{coord}",
                    "text": value, "char_start": 0, "char_end": len(value),
                    "sheet": sheet_name, "cell": coord,
                })
    if not units:
        raise RuntimeError("no_extractable_text")
    return units, {"format": "xlsx", "sheets": len(set(u["sheet"] for u in units))}


def _csv_units(doc_id: str, data: bytes, delimiter: str = ",") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text, encoding = _decode_text(data)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = list(reader)
    headers = [norm(c) for c in rows[0]] if rows else []
    units: list[dict[str, Any]] = []
    for row_no, row in enumerate(rows, 1):
        for col_no, value in enumerate(row, 1):
            quote = value.strip()
            if not quote:
                continue
            column = headers[col_no - 1] if row_no > 1 and col_no - 1 < len(headers) and headers[col_no - 1] else f"c{col_no}"
            units.append({
                "doc_id": doc_id, "locator": f"row:{row_no}:col:{col_no}",
                "text": quote, "char_start": 0, "char_end": len(quote),
                "row": row_no, "column": column,
            })
    if not units:
        raise RuntimeError("no_extractable_text")
    return units, {"format": "csv" if delimiter == "," else "tsv", "encoding": encoding, "rows": len(rows)}


def extract_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Read a document only after a successful permission preflight."""
    if not doc.get("permission", {}).get("allowed"):
        raise PermissionError("permission_preflight_not_approved")
    path = Path(doc["source_path"])
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
        raise ValueError("not_regular_or_too_large")
    data = path.read_bytes()
    ext = path.suffix.lower()
    doc_id = str(doc["doc_id"])
    if ext == ".pdf":
        units, info = _pdf_units(doc_id, path)
    elif ext == ".docx":
        units, info = _docx_units(doc_id, data)
    elif ext == ".xlsx":
        units, info = _xlsx_units(doc_id, data)
    elif ext == ".csv":
        units, info = _csv_units(doc_id, data, ",")
    elif ext == ".tsv":
        units, info = _csv_units(doc_id, data, "\t")
    elif ext in TEXT_EXTS or path.suffix == "":
        units, info = extract_text_units(doc_id, data)
    else:
        # Unknown textual formats are still inspectable as UTF-8 text, but the
        # extractor is explicitly recorded so that no parse claim is overstated.
        units, info = extract_text_units(doc_id, data)
        info["format"] = "unknown-as-text"
        info["warning"] = f"unsupported extension {ext or '<none>'}; treated as text"
    return {"data": data, "units": units, "extraction": info}


def language_hint(text: str) -> str:
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk and latin:
        return "mixed" if cjk > 10 and latin > 20 else ("zh" if cjk >= latin / 3 else "en")
    return "zh" if cjk else ("en" if latin else "und")


STOPWORDS = {
    "的", "了", "是", "在", "和", "与", "及", "为", "对", "中", "有", "吗", "呢", "什么", "多少", "哪些",
    "如何", "怎么", "是否", "已经", "这个", "那个", "请问", "一下", "以及", "分别", "目前", "当前",
    "the", "a", "an", "is", "are", "was", "were", "of", "to", "in", "on", "for", "and", "or", "by",
    "what", "which", "who", "how", "does", "do", "did", "with", "from", "as", "at", "be", "been",
    "this", "that", "these", "those", "please", "about", "into",
}

# A compact domain glossary, not a case answer table.  It is deliberately broad
# and can be extended from workorder-provided translation/alias metadata.
GLOSSARY: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("样本", "样品", "标本"), ("sample", "specimen")),
    (("处理", "加工", "处置"), ("processing", "treatment", "handling")),
    (("温度",), ("temperature",)),
    (("长期保存", "长期储存", "长期存储", "保存", "储存", "存储"), ("long-term storage", "longterm storage", "storage", "preserve", "preservation")),
    (("质量控制", "质控", "质量检查"), ("quality control", "qc")),
    (("阈值", "门槛", "临界值"), ("threshold", "cutoff", "cut-off")),
    (("版本", "修订版", "版次"), ("version", "revision", "edition")),
    (("现行", "当前", "有效", "最新"), ("current", "active", "latest", "effective")),
    (("作废", "废止", "停用", "失效", "淘汰"), ("deprecated", "obsolete", "superseded", "retired")),
    (("别名", "又名", "亦称", "别名对应"), ("alias", "aliases", "also known as", "aka")),
    (("权限", "授权", "访问权限"), ("permission", "authorization", "access control")),
    (("受限", "禁止读取", "无权读取", "保密"), ("restricted", "denied", "confidential", "forbidden")),
    (("索引", "目录索引"), ("index",)),
    (("恢复", "修复", "重建", "还原"), ("recovery", "recover", "repair", "rebuild", "restore")),
    (("核验", "验证", "检查", "校验"), ("verify", "verification", "validation", "check")),
    (("引文", "引用", "出处"), ("citation", "quote", "reference")),
    (("证据", "依据", "来源"), ("evidence", "source", "provenance")),
    (("方法", "办法", "方案"), ("method", "approach", "protocol")),
    (("实验", "试验"), ("experiment", "experimental", "trial")),
    (("剂量", "给药量"), ("dose", "dosage")),
    (("浓度",), ("concentration",)),
    (("结果", "发现", "结论"), ("result", "finding", "conclusion")),
    (("数据", "数据集"), ("data", "dataset")),
    (("模型",), ("model",)),
    (("训练",), ("training",)),
    (("测试", "检测", "检验"), ("test", "testing", "assay")),
    (("评估", "评价", "评测"), ("evaluation", "assessment", "evaluate")),
    (("统计", "统计学"), ("statistics", "statistical")),
    (("显著性", "显著"), ("significance", "significant")),
    (("误差", "偏差"), ("error", "bias", "deviation")),
    (("随机", "随机化"), ("random", "randomized", "randomization")),
    (("对照", "对照组"), ("control", "comparator")),
    (("患者", "受试者", "参与者", "病人"), ("patient", "participant", "subject")),
    (("入组", "纳入", "招募"), ("enrollment", "inclusion", "recruit")),
    (("排除", "剔除"), ("exclusion", "exclude")),
    (("伦理", "伦理审批", "伦理审查"), ("ethics", "ethical", "irb", "ethics approval")),
    (("作者",), ("author",)),
    (("标题", "题目"), ("title",)),
    (("期刊",), ("journal",)),
    (("年份", "年度"), ("year",)),
    (("摘要", "概述"), ("abstract", "summary")),
    (("协议", "方案", "规程"), ("protocol", "procedure")),
    (("指标", "度量"), ("indicator", "metric", "measure")),
    (("温度计",), ("thermometer",)),
    (("剂量反应", "剂量效应"), ("dose-response", "dose-response relationship")),
    (("均值", "平均值", "平均数"), ("mean", "average")),
    (("不确定度",), ("uncertainty",)),
    (("更正", "勘误", "修正"), ("corrected", "correction", "erratum")),
    (("改变", "变化", "差值"), ("change", "difference", "delta")),
    (("上一版", "前一版", "旧版"), ("previous version", "prior version", "earlier version")),
    (("初稿",), ("draft", "initial version")),
    (("重复", "副本", "复印件"), ("duplicate", "copy", "replica")),
    (("校准",), ("calibration", "calibrated")),
    (("日期",), ("date",)),
]
CN_DOMAIN_TERMS = sorted({x for pair in GLOSSARY for x in pair[0]}, key=len, reverse=True)
EN_DOMAIN_TERMS = sorted({x for pair in GLOSSARY for x in pair[1]}, key=len, reverse=True)


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("es") and not word.endswith("ses"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    return word


def tokenize(text: str) -> list[str]:
    value = norm(text)
    tokens: list[str] = []
    for m in re.finditer(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*|[\u3400-\u9fff]+", value):
        part = m.group(0)
        if re.match(r"[\u3400-\u9fff]", part):
            if len(part) == 1:
                tokens.append(part)
            else:
                tokens.extend(part[i:i + 2] for i in range(len(part) - 1))
        else:
            tokens.append(part)
            if "-" in part or "_" in part:
                tokens.extend(p for p in re.split(r"[-_]", part) if p)
    return [t for t in tokens if t and t not in STOPWORDS]


def token_counts(text: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for token in tokenize(text):
        out[token] = out.get(token, 0) + 1
    return out


def _load_glossary(case: dict[str, Any]) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    pairs = list(GLOSSARY)
    raw_tables = []
    for key in ("glossary", "translation_table", "translations", "term_pairs", "bilingual_terms"):
        raw_tables.extend(collect_lists(case, (key,)))
    for item in raw_tables:
        if isinstance(item, dict):
            left = item.get("zh") or item.get("cn") or item.get("source") or item.get("left")
            right = item.get("en") or item.get("translation") or item.get("target") or item.get("right")
            if isinstance(left, str) and isinstance(right, str) and left.strip() and right.strip():
                pairs.append(((left.strip().lower(),), (right.strip().lower(),)))
        elif isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) for x in item):
            pairs.append(((item[0].lower(),), (item[1].lower(),)))
    return pairs


def expand_query(query: str, glossary: list[tuple[tuple[str, ...], tuple[str, ...]]]) -> dict[str, Any]:
    """Cross-language expansion for v03+; callers gate the feature by LEVEL."""
    query_n = norm(query)
    add_terms: list[str] = []
    bridges: list[dict[str, str]] = []
    used_zh: set[str] = set()
    used_en: set[str] = set()
    for zh_terms, en_terms in glossary:
        zh_hit = next((z for z in zh_terms if z.lower() in query_n), None)
        en_hit = next((e for e in en_terms if e.lower() in query_n), None)
        if zh_hit and not en_hit:
            for en in en_terms:
                if en not in used_en:
                    add_terms.extend(tokenize(en))
                    used_en.add(en)
            bridges.append({"from": zh_hit, "to": " | ".join(en_terms)})
        elif en_hit and not zh_hit:
            for zh in zh_terms:
                if zh not in used_zh:
                    add_terms.extend(tokenize(zh))
                    used_zh.add(zh)
            bridges.append({"from": en_hit, "to": " | ".join(zh_terms)})
    # In Chinese text, also mine explicit bilingual parentheses already present
    # in the query, e.g. “质控（quality control）”.
    for m in re.finditer(r"([\u4e00-\u9fff]{2,10})[（(]([A-Za-z][A-Za-z0-9 -]{1,40})[）)]", query):
        for token in tokenize(m.group(2)):
            if token not in add_terms:
                add_terms.append(token)
        for token in tokenize(m.group(1)):
            if token not in add_terms:
                add_terms.append(token)
        bridges.append({"from": m.group(1), "to": m.group(2)})
    # Deduplicate while preserving order.
    seen: set[str] = set()
    expansion: list[str] = []
    for term in add_terms:
        if term and term not in seen:
            seen.add(term)
            expansion.append(term)
    return {"base_tokens": tokenize(query), "added_tokens": expansion, "bridges": bridges}


def _table_row_context(rec: dict[str, Any], records: list[dict[str, Any]], docs: dict[str, dict[str, Any]],
                       limit: int = 8) -> list[dict[str, Any]]:
    """Enrich a table-cell hit with peer cells from the same row (and column)."""
    out: list[dict[str, Any]] = []
    row = rec.get("row")
    if row is None and isinstance(rec.get("cell"), str):
        m = re.search(r"(\d+)$", rec["cell"])
        row = int(m.group(1)) if m else None
    for peer in records:
        if peer.get("doc_id") != rec.get("doc_id") or peer.get("evidence_id") == rec.get("evidence_id"):
            continue
        peer_row = peer.get("row")
        if peer_row is None and isinstance(peer.get("cell"), str):
            m = re.search(r"(\d+)$", peer["cell"])
            peer_row = int(m.group(1)) if m else None
        same_row = row is not None and peer_row == row
        same_col = (rec.get("column") and peer.get("column") == rec.get("column") and
                    rec.get("doc_id") and peer.get("row") is not None and peer.get("row") != row)
        if not (same_row or same_col):
            continue
        doc = docs.get(peer.get("doc_id", ""), {})
        item = {
            "evidence_id": peer["evidence_id"], "doc_id": peer["doc_id"], "locator": peer["locator"],
            "quote": peer.get("text", ""), "title": doc.get("title", peer["doc_id"]),
            "version": doc.get("version"), "effective_status": doc.get("effective_status", "active"),
            "eligible": doc.get("effective_status", "active") == "active",
            "relative_path": doc.get("relative_path"), "source_path": doc.get("source_path"),
            "sha256": doc.get("sha256"), "score": 0.0, "matched_terms": [],
            "expansion_matched_terms": [], "match_mode": "same_row_context" if same_row else "same_column_context",
            "duplicate_of": doc.get("duplicate_of"), "matched_aliases": [],
            "context_relation": "same_row" if same_row else "same_column",
        }
        if item not in out:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def search_index(index: dict[str, Any], query: str, glossary: list[tuple[tuple[str, ...], tuple[str, ...]]] | None = None,
                 include_inactive: bool = False, top_k: int = 10) -> dict[str, Any]:
    docs = {d["doc_id"]: d for d in index.get("documents", [])}
    expansion = expand_query(query, glossary or []) if LEVEL >= 3 else {"base_tokens": tokenize(query), "added_tokens": [], "bridges": []}
    base_terms = expansion["base_tokens"]
    added_terms = expansion["added_tokens"] if LEVEL >= 3 else []
    all_terms = list(dict.fromkeys(base_terms + added_terms))
    query_norm = norm(query)
    alias_targets: dict[str, list[str]] = {}
    if LEVEL >= 2:
        for alias_item in index.get("aliases", []):
            alias_name = norm(alias_item.get("alias", ""))
            target_id = alias_item.get("target_doc_id")
            if target_id and len(alias_name) >= 2 and (alias_name in query_norm or (len(query_norm) >= 3 and query_norm in alias_name)):
                alias_targets.setdefault(str(target_id), []).append(str(alias_item.get("alias")))
    if not all_terms and not alias_targets:
        return {"query": query, "expanded_terms": [], "bridges": [], "hits": [], "excluded_inactive": 0}
    records = index.get("records", [])
    n_docs = max(1, len(records))
    df: dict[str, int] = {}
    for rec in records:
        counts = rec.get("term_counts", {})
        for term in all_terms:
            if counts.get(term, 0):
                df[term] = df.get(term, 0) + 1
    ranked: list[dict[str, Any]] = []
    excluded = 0
    query_n = norm(query)
    for rec in records:
        doc = docs.get(rec["doc_id"])
        if not doc:
            continue
        eligible = doc.get("effective_status", "active") == "active"
        if not include_inactive and LEVEL >= 2 and not eligible:
            counts = rec.get("term_counts", {})
            if any(counts.get(t, 0) for t in base_terms):
                excluded += 1
            continue
        counts = rec.get("term_counts", {})
        base_overlap = [t for t in base_terms if counts.get(t, 0)]
        added_overlap = [t for t in added_terms if counts.get(t, 0)]
        all_overlap = [t for t in all_terms if counts.get(t, 0)]
        if not all_overlap and rec["doc_id"] not in alias_targets:
            continue
        score = 0.0
        for term in all_overlap:
            idf = 1.0 + (n_docs / (1.0 + df.get(term, 0)))
            tf = counts.get(term, 0)
            weight = 1.0 if term in base_terms else 0.72
            score += weight * idf * (tf * 2.2) / (tf + 1.2)
        text_n = norm(rec.get("text", ""))
        if query_n and query_n in text_n:
            score *= 1.6
            score += 3.0
        # A sentence must match more than a lone generic bigram when the query
        # has multiple substantive terms; ranking preserves partial recall.
        coverage = len(set(all_overlap)) / max(1, len(set(all_terms)))
        score *= 0.7 + 0.5 * coverage
        alias_match = rec["doc_id"] in alias_targets
        if alias_match:
            score += 4.0
        if not base_overlap and not (LEVEL >= 3 and added_overlap) and not alias_match:
            continue
        # Pure alias resolution should not return every passage from the target;
        # the first record per target doc is enough for discovery.
        if alias_match and not all_overlap and not any(h["doc_id"] == rec["doc_id"] for h in ranked):
            score = 4.0
        ranked.append({
            "evidence_id": rec["evidence_id"], "doc_id": rec["doc_id"],
            "title": doc.get("title", rec["doc_id"]), "version": doc.get("version"),
            "effective_status": doc.get("effective_status", "active"), "eligible": eligible,
            "relative_path": doc.get("relative_path"), "source_path": doc.get("source_path"),
            "sha256": doc.get("sha256"), "locator": rec["locator"], "quote": rec.get("text", ""),
            "row": rec.get("row"), "column": rec.get("column"), "cell": rec.get("cell"), "sheet": rec.get("sheet"),
            "score": round(score, 6), "matched_terms": sorted(set(base_overlap)),
            "expansion_matched_terms": sorted(set(added_overlap) - set(base_overlap)),
            "match_mode": "exact_lexical" if set(all_overlap) & set(base_overlap) else "cross_language_expansion",
            "duplicate_of": doc.get("duplicate_of"),
            "matched_aliases": alias_targets.get(rec["doc_id"], []),
        })
    ranked.sort(key=lambda h: (-h["score"], h.get("duplicate_of") is not None, h["doc_id"], h["locator"]))
    # Table cells are not standalone claims: every CSV/TSV/XLSX hit carries its
    # same-row peers (e.g. a code cell plus the date/value in that row) so the
    # caller/Agent can review the relevant context without a second scan.
    for hit in ranked:
        peers = _table_row_context(hit, records, docs)
        if peers:
            hit["same_row_context"] = [p for p in peers if p.get("context_relation") == "same_row"]
            hit["same_column_context"] = [p for p in peers if p.get("context_relation") == "same_column"]
    return {"query": query, "expanded_terms": added_terms, "bridges": expansion["bridges"],
            "alias_matches": sorted({a for vals in alias_targets.values() for a in vals}),
            "alias_target_doc_ids": sorted(alias_targets),
            "hits": ranked[:top_k], "excluded_inactive": excluded if LEVEL >= 2 else 0}


def _public_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """Return catalog fields with no content or denied-path leakage."""
    out = {
        "doc_id": doc["doc_id"], "access": doc.get("access"),
        "exists": doc.get("exists"), "skip_reason": doc.get("skip_reason"),
        "relative_path": doc.get("relative_path"), "source_path": doc.get("source_path"),
        "permission": {k: doc.get("permission", {}).get(k) for k in (
            "allowed", "reason", "checked_before_read", "principal", "mode", "policy_code", "symlink",
        )},
    }
    if doc.get("access") != "allowed":
        return out
    for key in (
        "doc_id", "title", "version", "effective_status", "status_reason", "status_evidence",
        "aliases", "language", "role", "authors", "year", "doi", "tags", "family", "is_governance",
        "size", "sha256", "format", "extraction", "units_count", "duplicate_of", "duplicate_group",
        "paths", "parent_docs", "child_docs", "version_id", "governance_actions", "extraction_status",
        "work_id", "retention", "registry_evidence", "inherits_status_from", "duplicate_status_source",
    ):
        if key in doc:
            out[key] = doc[key]
    if "metadata" in doc:
        safe_meta_keys = {"title", "version", "status", "aliases", "language", "role", "authors", "year", "doi", "tags", "family", "work_id"}
        out["metadata"] = {k: v for k, v in doc["metadata"].items() if k in safe_meta_keys}
    return out


def _index_record(doc: dict[str, Any], unit: dict[str, Any], n: int) -> dict[str, Any]:
    rec = dict(unit)
    rec["evidence_id"] = f"E{n:05d}"
    rec["term_counts"] = token_counts(rec["text"])
    rec["tokens"] = sorted(rec["term_counts"])
    return rec


def _unit_key(doc_id: str, locator: str) -> str:
    return f"{doc_id}::{locator}"


def normalize_status(value: Any) -> str:
    word = norm(value)
    if word in {"active", "current", "valid", "effective", "现行", "当前", "有效", "最新", "生效"}:
        return "active"
    if word in {
        "superseded", "deprecated", "obsolete", "retired", "archived", "old", "inactive",
        "作废", "已作废", "废止", "停用", "失效", "已被替代", "历史", "旧版", "已替代",
    }:
        return "superseded"
    if word in {"draft", "proposed", "pending", "草稿", "草案", "待审", "未生效"}:
        return "draft"
    if word in {"restricted", "denied", "blocked", "forbidden", "受限", "禁读"}:
        return "restricted"
    return "unknown"


def _status_from_metadata(meta: dict[str, Any]) -> tuple[str | None, str | None]:
    for key in ("effective_status", "status", "lifecycle", "state", "状态"):
        if key in meta:
            status = normalize_status(meta[key])
            if status != "unknown":
                return status, f"metadata.{key}={meta[key]}"
    return None, None


def _reference_keys(doc: dict[str, Any]) -> list[str]:
    meta = doc.get("metadata", {})
    keys: list[str] = []
    for key in (
        doc.get("doc_id"), doc.get("relative_path"), Path(doc.get("relative_path", "")).name,
        Path(doc.get("relative_path", "")).stem, meta.get("title"), meta.get("work_id"),
    ):
        if isinstance(key, str) and key.strip():
            keys.append(key.strip())
    keys.extend(str(x) for x in meta.get("aliases", []) if str(x).strip())
    # Do not match very short generic tokens in prose.
    out: list[str] = []
    for key in keys:
        key = key.strip().strip("`'\"“”")
        if len(norm(key)) >= 3:
            out.append(key)
    return list(dict.fromkeys(out))


def _find_refs(text: str, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    haystack = norm(text)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, doc in enumerate(docs):
        best = 0
        for key in _reference_keys(doc):
            k = norm(key)
            if k and k in haystack:
                best = max(best, len(k))
        if best:
            scored.append((best, -idx, doc))
    scored.sort(reverse=True, key=lambda item: (item[0], item[1]))
    return [doc for _, _, doc in scored]


def _upsert_alias(alias_map: dict[str, str], alias: str, doc_id: str) -> None:
    alias = alias.strip().strip("`'\"“”")
    if len(norm(alias)) < 2:
        return
    alias_map.setdefault(alias, doc_id)


def _structured_governance(case: dict[str, Any], docs: list[dict[str, Any]]) -> tuple[dict[str, str], list[dict[str, Any]], set[str], set[str], set[str]]:
    alias_map: dict[str, str] = {}
    events: list[dict[str, Any]] = []
    superseded: set[str] = set()
    active_hint: set[str] = set()
    supersedes_links: set[tuple[str, str]] = set()
    raw_aliases = first_value(case, ("aliases", "title_aliases", "document_aliases", "别名"))
    pairs: list[tuple[str, str]] = []
    if isinstance(raw_aliases, dict):
        for alias, target in raw_aliases.items():
            if isinstance(target, str):
                pairs.append((str(alias), target))
            elif target:
                pairs.append((str(alias), str(target)))
    elif isinstance(raw_aliases, list):
        for item in raw_aliases:
            if isinstance(item, dict):
                alias = item.get("alias") or item.get("name") or item.get("text") or item.get("from")
                target = item.get("target") or item.get("canonical") or item.get("doc_id") or item.get("to") or item.get("id")
                if isinstance(alias, str) and target:
                    pairs.append((alias, str(target)))
    for alias, target in pairs:
        refs = _find_refs(target, docs)
        if refs:
            _upsert_alias(alias_map, alias, refs[0]["doc_id"])
            events.append({"type": "alias", "alias": alias, "target_doc_id": refs[0]["doc_id"], "origin": "case"})
    # Per-document aliases that point at another document are handled below;
    # all other aliases are names of this document.
    for doc in docs:
        for alias in doc["metadata"].get("aliases", []):
            refs = _find_refs(str(alias), docs)
            if refs and refs[0]["doc_id"] != doc["doc_id"]:
                _upsert_alias(alias_map, str(alias), refs[0]["doc_id"])
            else:
                _upsert_alias(alias_map, str(alias), doc["doc_id"])
    raw_notes = collect_lists(case, ("version_notes", "version_graph", "administrative_notes", "admin_notes", "versions", "版本说明", "版本关系"))
    for item in raw_notes:
        if not isinstance(item, dict):
            continue
        refs_cur: list[dict[str, Any]] = []
        for key in ("current", "active", "current_doc", "current_version", "现行版本", "当前版本"):
            value = item.get(key)
            if isinstance(value, str):
                refs_cur.extend(_find_refs(value, docs))
        for key in ("superseded", "deprecated", "obsolete", "old", "supersedes", "replaces", "替代", "作废", "旧版"):
            value = item.get(key)
            values = value if isinstance(value, list) else [value]
            for one in values:
                if isinstance(one, str):
                    for ref in _find_refs(one, docs):
                        if key in {"supersedes", "replaces", "替代"}:
                            for cur in refs_cur or ([refs_cur[0]] if refs_cur else []):
                                pass
                        superseded.add(ref["doc_id"])
                        events.append({"type": "supersede", "doc_id": ref["doc_id"], "origin": "case.version_notes", "key": key})
        for ref in refs_cur:
            active_hint.add(ref["doc_id"])
            events.append({"type": "active", "doc_id": ref["doc_id"], "origin": "case.version_notes"})
        # structured alias map inside a note
        note_alias = item.get("aliases") or item.get("alias")
        if isinstance(note_alias, dict):
            for alias, target in note_alias.items():
                refs = _find_refs(str(target), docs)
                if refs:
                    _upsert_alias(alias_map, str(alias), refs[0]["doc_id"])
                    events.append({"type": "alias", "alias": str(alias), "target_doc_id": refs[0]["doc_id"], "origin": "case.version_notes"})
    return alias_map, events, superseded, active_hint, supersedes_links


def _table_governance_rows(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract a header-addressed governance table from CSV/TSV evidence units."""
    if doc.get("extraction_status") != "ok" or doc.get("format") not in {"csv", "tsv"}:
        return []
    by_row: dict[int, dict[str, dict[str, Any]]] = {}
    for unit in doc.get("units", []):
        try:
            row = int(unit.get("row"))
        except (TypeError, ValueError):
            continue
        if row <= 1:
            continue
        column = norm(unit.get("column") or "")
        if not column or column.startswith("c") and column[1:].isdigit():
            continue
        by_row.setdefault(row, {})[column] = unit
    if not by_row:
        return []
    columns = set().union(*(set(cells) for cells in by_row.values()))
    if "path" not in columns or not ({"work_id", "version", "supersedes", "alias", "status"} & columns):
        return []
    rows: list[dict[str, Any]] = []
    for row_no in sorted(by_row):
        cells = by_row[row_no]
        if "path" not in cells or not cells["path"].get("text", "").strip():
            continue
        rows.append({
            "row": row_no, "columns": sorted(columns),
            "cells": {col: {"text": u["text"], "locator": u["locator"], "column": col}
                      for col, u in cells.items()},
        })
    return rows


def _is_governance_table_doc(doc: dict[str, Any]) -> bool:
    return bool(_table_governance_rows(doc))


def _mine_table_governance(docs: list[dict[str, Any]], alias_map: dict[str, str]) -> tuple[list[dict[str, Any]], set[str], set[str], set[tuple[str, str]]]:
    """Parse path/work_id/version/supersedes/alias registry rows with cell coordinates."""
    events: list[dict[str, Any]] = []
    superseded: set[str] = set()
    active_hint: set[str] = set()
    links: set[tuple[str, str]] = set()
    version_index: dict[tuple[str, str], dict[str, Any]] = {}
    path_index: dict[str, dict[str, Any]] = {}
    for doc in docs:
        if doc.get("access") == "allowed" and doc.get("extraction_status") == "ok":
            path_index[norm(doc.get("relative_path", ""))] = doc
    parsed_rows: list[dict[str, Any]] = []
    for registry in docs:
        if registry.get("access") != "allowed" or registry.get("extraction_status") != "ok":
            continue
        for row in _table_governance_rows(registry):
            cells = row["cells"]
            target = path_index.get(norm(cells["path"]["text"]).lstrip("./"))
            if target is None:
                # Basename fallback is allowed only when unique.
                candidates = [d for d in docs if d.get("access") == "allowed" and
                              Path(d.get("relative_path", "")).name == Path(cells["path"]["text"]).name]
                if len(candidates) == 1:
                    target = candidates[0]
            row_evidence = [{
                "doc_id": registry["doc_id"], "locator": cell["locator"], "quote": cell["text"],
                "column": cell["column"], "row": row["row"],
            } for cell in cells.values()]
            if target is None:
                events.append({"type": "registry_unresolved", "origin": "table_register",
                               "row": row["row"], "path_text": cells["path"]["text"],
                               "evidence": row_evidence[0], "row_evidence": row_evidence})
                continue
            work_id = cells.get("work_id", {}).get("text", "").strip()
            version = cells.get("version", {}).get("text", "").strip()
            retention = cells.get("retention", {}).get("text", "").strip()
            if work_id:
                target["metadata"]["family"] = work_id
                target["work_id"] = work_id
            if version:
                target["metadata"]["version"] = version
                target["version"] = version
            if retention:
                target["retention"] = retention
            target["registry_evidence"] = row_evidence
            record = {"registry": registry, "row": row, "target": target, "work_id": work_id,
                      "version": version, "cells": cells, "row_evidence": row_evidence}
            parsed_rows.append(record)
            if work_id and version:
                version_index[(norm(work_id), norm(version))] = target
            events.append({
                "type": "register", "doc_id": target["doc_id"], "work_id": work_id,
                "version": version, "retention": retention, "origin": "table_register",
                "evidence": {"doc_id": registry["doc_id"], "locator": cells["path"]["locator"],
                             "quote": cells["path"]["text"], "column": "path", "row": row["row"]},
                "row_evidence": row_evidence,
            })
            active_hint.add(target["doc_id"])
            alias_cell = cells.get("alias")
            if alias_cell:
                for alias in re.split(r"[,，;；|、]", alias_cell["text"]):
                    alias = alias.strip().strip("`'\"“”")
                    if len(norm(alias)) >= 2:
                        _upsert_alias(alias_map, alias, target["doc_id"])
                        events.append({
                            "type": "alias", "alias": alias, "target_doc_id": target["doc_id"],
                            "origin": "table_register",
                            "evidence": {"doc_id": registry["doc_id"], "locator": alias_cell["locator"],
                                         "quote": alias_cell["text"], "column": "alias", "row": row["row"]},
                            "row_evidence": row_evidence,
                        })
    # Resolve supersedes cells only after every registry row has been indexed.
    for record in parsed_rows:
        target, work_id, cells = record["target"], record["work_id"], record["cells"]
        sup_cell = cells.get("supersedes")
        if not sup_cell or not sup_cell["text"].strip():
            continue
        for token in re.split(r"[,，;；|]", sup_cell["text"]):
            token = token.strip()
            if not token:
                continue
            old = version_index.get((norm(work_id), norm(token))) if work_id else None
            if old is None:
                refs = _find_refs(token, docs)
                old = refs[0] if len(refs) == 1 else None
            if old is None or old.get("doc_id") == target.get("doc_id"):
                continue
            superseded.add(old["doc_id"])
            active_hint.add(target["doc_id"])
            links.add((target["doc_id"], old["doc_id"]))
            events.append({
                "type": "supersede", "old_doc_id": old["doc_id"], "new_doc_id": target["doc_id"],
                "origin": "table_register", "work_id": work_id,
                "evidence": {"doc_id": record["registry"]["doc_id"], "locator": sup_cell["locator"],
                             "quote": sup_cell["text"], "column": "supersedes", "row": record["row"]["row"]},
                "row_evidence": record["row_evidence"],
            })
    # A registry "status" column, when present, is an administrative statement.
    for record in parsed_rows:
        status_cell = record["cells"].get("status")
        if not status_cell:
            continue
        status = normalize_status(status_cell["text"])
        doc_id = record["target"]["doc_id"]
        if status == "superseded":
            superseded.add(doc_id)
        elif status == "active":
            active_hint.add(doc_id)
        if status != "unknown":
            events.append({
                "type": "active" if status == "active" else "supersede" if status == "superseded" else "registry_status",
                "doc_id": doc_id, "old_doc_id": doc_id if status == "superseded" else None,
                "new_doc_id": doc_id if status == "active" else None, "origin": "table_register",
                "evidence": {"doc_id": record["registry"]["doc_id"], "locator": status_cell["locator"],
                             "quote": status_cell["text"], "column": "status", "row": record["row"]["row"]},
                "row_evidence": record["row_evidence"],
            })
    return events, superseded, active_hint, links


def _is_governance_doc(doc: dict[str, Any]) -> bool:
    meta = doc.get("metadata", {})
    role = norm(meta.get("role") or meta.get("type") or meta.get("kind") or "")
    hay = " ".join([norm(meta.get("title", "")), norm(doc.get("relative_path", "")), role]).replace("-", "_")
    return (_is_governance_table_doc(doc) or
            any(word.replace("-", "_") in hay for word in GOVERNANCE_WORDS) or
            role in {"admin", "version_note", "changelog"})


def _mine_governance(case: dict[str, Any], docs: list[dict[str, Any]], alias_map: dict[str, str]) -> tuple[list[dict[str, Any]], set[str], set[str], set[tuple[str, str]]]:
    """Parse explicit administrative statements conservatively at sentence level."""
    events: list[dict[str, Any]] = []
    superseded: set[str] = set()
    active_hint: set[str] = set()
    links: set[tuple[str, str]] = set()
    aliases: list[tuple[str, str]] = []
    for doc in docs:
        if doc.get("access") != "allowed" or doc.get("extraction_status") != "ok":
            continue
        if not _is_governance_doc(doc):
            continue
        for unit in doc.get("units", []):
            text = unit["text"]
            low = norm(text)
            evidence = {
                "doc_id": doc["doc_id"], "locator": unit["locator"], "quote": text,
                "source_sha256": doc.get("sha256"),
            }
            alias_marker = next((w for w in ("别名：", "别名:", "又名：", "又名:", "alias:", "aliases:", "also known as", "aka ") if w in low), None)
            if alias_marker:
                eq = re.search(r"=|＝|->|→|指向|映射到|对应", text)
                if eq:
                    left = text[:eq.start()]
                    right = text[eq.end():]
                    refs_right = _find_refs(right, docs)
                    if refs_right:
                        left = re.sub(r"^.*?(?:别名|又名|alias(?:es)?|also known as|aka)\s*[:：]?", "", left, flags=re.I)
                        for alias in re.split(r"[,，;；/|、]|\s{2,}", left):
                            a = alias.strip().strip("`'\"“”")
                            if len(norm(a)) >= 2:
                                aliases.append((a, refs_right[0]["doc_id"]))
                                _upsert_alias(alias_map, a, refs_right[0]["doc_id"])
                                events.append({"type": "alias", "alias": a, "target_doc_id": refs_right[0]["doc_id"],
                                               "evidence": evidence, "origin": "administrative_note"})
            else:
                # Semicolon-separated alias lists lose the leading "别名" label
                # after sentence splitting, so accept unambiguous "alias = ref"
                # pairs inside a governance document as well.
                eq = re.search(r"\s*[=＝]\s*", text)
                if eq:
                    left = text[:eq.start()].strip().strip("`'\"“”")
                    right = text[eq.end():].strip().strip("`'\"“”；;。.")
                    refs_right = _find_refs(right, docs)
                    if len(refs_right) == 1 and len(norm(left)) >= 2 and len(norm(left)) <= 80 and not _find_refs(left, docs):
                        aliases.append((left, refs_right[0]["doc_id"]))
                        _upsert_alias(alias_map, left, refs_right[0]["doc_id"])
                        events.append({"type": "alias", "alias": left, "target_doc_id": refs_right[0]["doc_id"],
                                       "evidence": evidence, "origin": "administrative_note"})
        # A note-level "现行版本" can disambiguate alias-only lines elsewhere
        # in that note, but only within the same document.
        note_active: list[str] = []
        for unit in doc.get("units", []):
            low = norm(unit["text"])
            refs = _find_refs(unit["text"], docs)
            if re.search(r"现行版本|当前版本|有效版本|current version|active version|effective version", low) and refs:
                note_active.append(refs[0]["doc_id"])
        for alias, target_id in list(aliases):
            # aliases parsed without an explicit target are finalized after the note.
            pass
    # Re-scan alias lines that do not carry "=" but are in a governance doc with
    # exactly one active hint.  This keeps the parser useful for compact notes.
    for doc in docs:
        if doc.get("access") != "allowed" or doc.get("extraction_status") != "ok" or not _is_governance_doc(doc):
            continue
        active_refs: list[str] = []
        for unit in doc.get("units", []):
            low = norm(unit["text"])
            refs = _find_refs(unit["text"], docs)
            if refs and re.search(r"现行版本|当前版本|有效版本|current version|active version|effective version", low):
                active_refs.append(refs[0]["doc_id"])
            if refs and re.search(r"\bcurrent\b|\bactive\b", low) and re.search(r"\bversion\b|版本", low):
                active_refs.append(refs[0]["doc_id"])
        if len(set(active_refs)) != 1:
            continue
        target = active_refs[0]
        for unit in doc.get("units", []):
            text = unit["text"]
            low = norm(text)
            if any(w in low for w in ("别名：", "别名:", "又名：", "又名:", "alias:", "aliases:", "also known as", "aka ")):
                refs = _find_refs(text, docs)
                if refs:
                    continue  # already handled by explicit "=" form or a concrete target
                residual = re.sub(r"^.*?(?:别名|又名|alias(?:es)?|also known as|aka)\s*[:：]?", "", text, flags=re.I)
                for alias in re.split(r"[,，;；/|、]|和|及|以及|\s{2,}", residual):
                    a = alias.strip().strip("`'\"“”.。")
                    if len(norm(a)) >= 2 and len(norm(a)) <= 80:
                        aliases.append((a, target))
                        _upsert_alias(alias_map, a, target)
                        events.append({"type": "alias", "alias": a, "target_doc_id": target,
                                       "evidence": {"doc_id": doc["doc_id"], "locator": unit["locator"], "quote": text},
                                       "origin": "administrative_note"})
        # De-duplicate alias events caused by both passes.
    seen_alias_events: set[tuple[str, str, str, str]] = set()
    unique_events: list[dict[str, Any]] = []
    for event in events:
        if event["type"] == "alias":
            ev = event.get("evidence") or {}
            marker = (event["alias"], event["target_doc_id"], ev.get("doc_id", ""), ev.get("locator", ""))
            if marker in seen_alias_events:
                continue
            seen_alias_events.add(marker)
        unique_events.append(event)
    events = unique_events
    # Supersession/current statements are parsed in document order.
    for doc in docs:
        if doc.get("access") != "allowed" or doc.get("extraction_status") != "ok" or not _is_governance_doc(doc):
            continue
        for unit in doc.get("units", []):
            text = unit["text"]
            low = norm(text)
            refs = _find_refs(text, docs)
            evidence = {"doc_id": doc["doc_id"], "locator": unit["locator"], "quote": text}
            sup_word = re.search(r"superseded\s+by|replaced\s+by|已被.{0,80}?替代|被.{0,80}?替代|由.{0,80}?替代|由.{0,80}?取代|已被.{0,80}?取代|被.{0,80}?取代", low)
            act_word = re.search(r"\bsupersedes\b|\breplaces\b|替代|取代", low)
            if len(refs) >= 2 and (sup_word or act_word):
                if sup_word:
                    old, new = refs[0], refs[1]
                else:
                    new, old = refs[0], refs[1]
                if old["doc_id"] != new["doc_id"]:
                    superseded.add(old["doc_id"])
                    active_hint.add(new["doc_id"])
                    links.add((new["doc_id"], old["doc_id"]))
                    events.append({"type": "supersede", "old_doc_id": old["doc_id"], "new_doc_id": new["doc_id"],
                                   "evidence": evidence, "origin": "administrative_note"})
                    continue
            if refs and re.search(r"现行版本|当前版本|有效版本|现行版|current version|active version|effective version|is current", low):
                active_hint.add(refs[0]["doc_id"])
                events.append({"type": "active", "doc_id": refs[0]["doc_id"], "evidence": evidence, "origin": "administrative_note"})
                continue
            if len(refs) == 1 and re.search(r"已作废|已废止|作废|废止|停用|失效|deprecated|obsolete|retired|no longer (?:valid|active)", low):
                if not re.search(r"未作废|not deprecated|not obsolete", low):
                    superseded.add(refs[0]["doc_id"])
                    events.append({"type": "supersede", "old_doc_id": refs[0]["doc_id"], "new_doc_id": None,
                                   "evidence": evidence, "origin": "administrative_note"})
    return events, superseded, active_hint, links


def _family_key(doc: dict[str, Any]) -> str:
    meta = doc.get("metadata", {})
    explicit = meta.get("family") or meta.get("work_id") or meta.get("group") or meta.get("series") or meta.get("series_id")
    if explicit:
        return "family:" + norm(explicit)
    title = meta.get("title") or Path(doc.get("relative_path", "")).stem
    name = Path(title).stem if "." in title else title
    name = re.sub(r"(?i)(?:[_\-\s]*(?:v|ver|rev|版本?)\s*\d+(?:\.\d+)*|\s*第[一二三四五六七八九十\d]+版|(?:[_\-]*(?:final|draft|草稿|定稿|修订版?|old|new|当前|现行)))+$", "", name).strip(" _-")
    return "inferred:" + norm(name)


def _version_number(doc: dict[str, Any]) -> tuple[int, ...] | None:
    meta = doc.get("metadata", {})
    raw = " ".join(str(x) for x in [meta.get("version"), doc.get("relative_path"), meta.get("title")] if x)
    m = re.search(r"(?i)(?:v|ver|rev|版本?)\s*(\d+(?:\.\d+)*)", raw)
    if not m:
        return None
    try:
        return tuple(int(x) for x in m.group(1).split("."))
    except ValueError:
        return None


def resolve_versions(case: dict[str, Any], docs: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve status/version facts.  v02+ additionally parses admin notes."""
    alias_map, structured_events, sup2, active2, links2 = _structured_governance(case, docs)
    note_events: list[dict[str, Any]] = []
    sup3: set[str] = set()
    active3: set[str] = set()
    links3: set[tuple[str, str]] = set()
    table_events: list[dict[str, Any]] = []
    sup4: set[str] = set()
    active4: set[str] = set()
    links4: set[tuple[str, str]] = set()
    if LEVEL >= 2:
        note_events, sup3, active3, links3 = _mine_governance(case, docs, alias_map)
        table_events, sup4, active4, links4 = _mine_table_governance(docs, alias_map)
    # Attach case/document aliases explicitly; this is also safe in v01.
    for doc in docs:
        doc["is_governance"] = _is_governance_doc(doc)
        meta = doc.get("metadata", {})
        status, reason = _status_from_metadata(meta)
        if LEVEL >= 2:
            if doc["doc_id"] in (sup2 | sup3 | sup4):
                status, reason = "superseded", "administrative_version_note"
            elif doc["doc_id"] in (active2 | active3 | active4):
                status, reason = "active", "administrative_version_note"
        if status is None:
            status, reason = "active", "default_no_contradicting_status_metadata"
        doc["effective_status"] = status
        doc["status_reason"] = reason
        meta_status = normalize_status(meta.get("status") or meta.get("effective_status") or "")
        if meta_status != "unknown" and meta_status != status and LEVEL >= 2:
            doc["status_conflict"] = {"metadata": meta_status, "resolved": status, "reason": "administrative note takes precedence"}
        doc["version"] = str(meta.get("version") or meta.get("revision") or "unversioned")
        doc["family"] = _family_key(doc)
        doc["version_id"] = doc["family"]
    # Add explicit replacement links from note events.
    graph_links: set[tuple[str, str]] = set(links2) | links3 | links4
    for ev in structured_events + table_events + note_events:
        if ev.get("type") == "supersede" and ev.get("new_doc_id") and ev.get("old_doc_id"):
            graph_links.add((ev["new_doc_id"], ev["old_doc_id"]))
    # If a family has an explicit work_id/version metadata and a clearly highest
    # non-draft numeric version, use it as an active hint only when no
    # administrative status exists.  Never silently overrides a stated status.
    families: dict[str, list[dict[str, Any]]] = {}
    for doc in docs:
        if doc.get("access") == "allowed":
            families.setdefault(doc["family"], []).append(doc)
    for family, members in families.items():
        explicit_family = family.startswith("family:")
        if not explicit_family:
            continue
        numeric = [(d, _version_number(d)) for d in members]
        numeric = [(d, n) for d, n in numeric if n is not None]
        if len(numeric) >= 2:
            newest = max(n for _, n in numeric)
            for d, n in numeric:
                if n < newest and d["effective_status"] == "active" and d["status_reason"] == "default_no_contradicting_status_metadata":
                    d["effective_status"] = "superseded"
                    d["status_reason"] = "numeric_version_order_within_explicit_family"
                    graph_links.add((next(dd["doc_id"] for dd, nn in numeric if nn == newest), d["doc_id"]))
    # Exact duplicate copies inherit lifecycle status from their canonical
    # source; a copy of an obsolete version must not re-enter current answers.
    for doc in docs:
        if doc.get("duplicate_of"):
            primary = next((d for d in docs if d["doc_id"] == doc["duplicate_of"]), None)
            if primary and primary.get("effective_status") in {"superseded", "draft"}:
                doc["effective_status"] = primary["effective_status"]
                doc["status_reason"] = "duplicate_of:" + primary["doc_id"]
                doc["inherits_status_from"] = primary["doc_id"]
            elif primary:
                doc["duplicate_status_source"] = primary["doc_id"]
    for new_id, old_id in graph_links:
        new_doc = next((d for d in docs if d["doc_id"] == new_id), None)
        old_doc = next((d for d in docs if d["doc_id"] == old_id), None)
        if not new_doc or not old_doc:
            continue
        new_doc.setdefault("child_docs", [])
        old_doc.setdefault("parent_docs", [])
        if old_id not in new_doc["child_docs"]:
            new_doc["child_docs"].append(old_id)
        if new_id not in old_doc["parent_docs"]:
            old_doc["parent_docs"].append(new_id)
            old_doc["superseded_by"] = new_id
    # Status evidence for machine-readable explanations.
    for doc in docs:
        ev = []
        for event in structured_events + table_events + note_events:
            if event.get("type") in {"active", "supersede"}:
                if event.get("doc_id") == doc["doc_id"] or event.get("old_doc_id") == doc["doc_id"] or event.get("new_doc_id") == doc["doc_id"]:
                    ev.append(event)
        doc["status_evidence"] = ev[:12]
    alias_events = [e for e in structured_events + table_events + note_events if e.get("type") == "alias"]
    for doc in docs:
        doc["aliases"] = sorted({alias for alias, target in alias_map.items() if target == doc["doc_id"]})
        doc["governance_actions"] = [e for e in structured_events + table_events + note_events if e.get("doc_id") == doc["doc_id"] or e.get("old_doc_id") == doc["doc_id"] or e.get("new_doc_id") == doc["doc_id"]][:20]
    # Family summary with current members.
    version_groups: list[dict[str, Any]] = []
    for family, members in sorted(families.items()):
        version_groups.append({
            "family": family,
            "members": [{"doc_id": d["doc_id"], "version": d["version"], "status": d["effective_status"],
                         "sha256": d.get("sha256"), "relative_path": d["relative_path"]} for d in sorted(members, key=lambda x: x["relative_path"])],
            "active_docs": [d["doc_id"] for d in members if d["effective_status"] == "active"],
            "superseded_docs": [d["doc_id"] for d in members if d["effective_status"] == "superseded"],
        })
    return {
        "groups": version_groups,
        "aliases": [{"alias": a, "target_doc_id": t} for a, t in sorted(alias_map.items())],
        "alias_map": alias_map,
        "supersedes": sorted([{"new_doc_id": n, "old_doc_id": o} for n, o in graph_links], key=lambda x: (x["new_doc_id"], x["old_doc_id"])),
        "events": structured_events + table_events + note_events,
    }


def _duplicate_groups(docs: list[dict[str, Any]]) -> None:
    groups: dict[str, list[dict[str, Any]]] = {}
    for doc in docs:
        if doc.get("access") == "allowed" and doc.get("sha256"):
            groups.setdefault(doc["sha256"], []).append(doc)
    for sha, members in groups.items():
        if len(members) < 2:
            continue
        members_sorted = sorted(members, key=lambda d: (d["doc_id"] != d.get("metadata", {}).get("doc_id"), len(d["relative_path"]), d["relative_path"]))
        primary = members_sorted[0]["doc_id"]
        for member in members:
            member["duplicate_group"] = sha
            if member["doc_id"] != primary:
                member["duplicate_of"] = primary


def prepare_catalog(case: dict[str, Any], case_path: Path, task_path: Path | None = None,
                    reuse_index: dict[str, Any] | None = None, incremental: bool = False) -> dict[str, Any]:
    inv = inventory_documents(case, case_path, task_path)
    docs: list[dict[str, Any]] = []
    reuse_records: dict[str, list[dict[str, Any]]] = {}
    if incremental and LEVEL >= 7 and isinstance(reuse_index, dict):
        for rec in reuse_index.get("records", []):
            reuse_records.setdefault(rec["doc_id"], []).append(rec)
    reused_docs = 0
    for item in inv["documents"]:
        doc = dict(item)
        meta = doc["metadata"]
        safe_meta = {
            "title": str(meta.get("title") or Path(doc["relative_path"]).stem),
            "version": meta.get("version"), "status": meta.get("status"),
            "aliases": meta.get("aliases", []), "language": meta.get("language"),
            "role": meta.get("role") or meta.get("type"), "authors": meta.get("authors"),
            "year": meta.get("year"), "doi": meta.get("doi"), "tags": meta.get("tags"),
            "family": meta.get("family") or meta.get("work_id") or meta.get("series"),
        }
        doc["metadata"] = safe_meta
        doc["title"] = safe_meta["title"]
        for key in ("authors", "year", "doi", "tags", "family"):
            if safe_meta.get(key) not in (None, "", []):
                doc[key] = safe_meta[key]
        if safe_meta.get("language"):
            doc["language"] = safe_meta["language"]
        if safe_meta.get("role"):
            doc["role"] = safe_meta["role"]
        docs.append(doc)
    for doc in docs:
        if doc["access"] != "allowed":
            continue
        path = Path(doc["source_path"])
        try:
            doc["size"] = os.lstat(path).st_size
            doc["sha256"] = sha256_file(path)
            # Reuse requires an unchanged hash and an explicit incremental pass.
            old_units = None
            if incremental and LEVEL >= 7:
                old = reuse_records.get(doc["doc_id"], [])
                old_doc = next((d for d in (reuse_index or {}).get("documents", []) if d["doc_id"] == doc["doc_id"]), None)
                if old and old_doc and old_doc.get("sha256") == doc["sha256"]:
                    old_units = [{k: v for k, v in rec.items() if k not in {"evidence_id", "term_counts", "tokens"}}
                                 for rec in old]
            if old_units is not None:
                doc["units"] = old_units
                doc["extraction"] = dict(old_doc.get("extraction", {"format": "reused"}))
                doc["extraction_status"] = "ok"
                doc["reused_records"] = True
                reused_docs += 1
            else:
                extracted = extract_document(doc)
                doc["units"] = extracted["units"]
                doc["extraction"] = extracted["extraction"]
                doc["extraction_status"] = "ok"
                doc["format"] = extracted["extraction"].get("format")
            doc["units_count"] = len(doc["units"])
            if not doc["units"]:
                doc["extraction_status"] = "empty_text"
                doc["skip_reason"] = "no_extractable_text"
            doc.setdefault("format", path.suffix.lower().lstrip(".") or "text")
            doc["language"] = doc.get("language") or language_hint(" ".join(u["text"] for u in doc["units"][:30]) or path.stem)
        except Exception as exc:  # extraction failures are data, never fatal
            doc["extraction_status"] = "failed"
            doc["skip_reason"] = "extraction_failed"
            doc["extraction"] = {"format": path.suffix.lower().lstrip(".") or "unknown", "error": f"{type(exc).__name__}: {str(exc)[:240]}"}
            doc["units"] = []
            doc["units_count"] = 0
            doc["format"] = path.suffix.lower().lstrip(".") or "unknown"
            if "sha256" not in doc:
                try:
                    doc["sha256"] = sha256_file(path)
                except OSError:
                    pass
    _duplicate_groups(docs)
    versions = resolve_versions(case, docs)
    # Clean internal unit payloads from the public catalog at serialization.
    for doc in docs:
        doc.pop("units", None) if False else None
    return {"schema": SCHEMA, "documents": docs, "inventory": inv, "versions": versions,
            "profile": {"version": RELEASE, "level": LEVEL}, "reused_docs": reused_docs}


def _doc_public_from_internal(doc: dict[str, Any]) -> dict[str, Any]:
    out = _public_doc(doc)
    for key in ("extraction", "extraction_status", "format", "units_count", "language"):
        if key in doc and doc.get("access") == "allowed":
            out[key] = doc[key]
    return out


def build_index_data(catalog: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    docs = catalog["documents"]
    records: list[dict[str, Any]] = []
    n = 0
    for doc in sorted(docs, key=lambda d: d["doc_id"]):
        if doc.get("access") != "allowed" or doc.get("extraction_status") != "ok":
            continue
        for unit in doc.get("units", []):
            n += 1
            records.append(_index_record(doc, unit, n))
    index_docs: list[dict[str, Any]] = []
    for doc in sorted(docs, key=lambda d: d["doc_id"]):
        if doc.get("access") != "allowed":
            continue
        index_docs.append({k: doc.get(k) for k in (
            "doc_id", "title", "relative_path", "source_path", "sha256", "version", "effective_status",
            "status_reason", "family", "version_id", "language", "role", "is_governance", "duplicate_of",
            "duplicate_group", "extraction_status", "format", "work_id", "retention",
        )})
    glossary = _load_glossary(case)
    content = {
        "schema": "kb-index/v1", "level": LEVEL, "release": RELEASE,
        "documents": index_docs, "records": records,
        "aliases": catalog.get("versions", {}).get("aliases", []),
        "stats": {"documents": len(index_docs), "records": len(records),
                  "active_documents": sum(1 for d in index_docs if d.get("effective_status") == "active")},
        "glossary": [[list(a), list(b)] for a, b in glossary],
    }
    content["content_sha256"] = _index_content_digest(content)
    content["built_at"] = now()
    return content


def _index_content_digest(index: dict[str, Any]) -> str:
    """Path/timestamp-independent content digest used for mirror recovery comparison."""
    payload = {k: v for k, v in index.items() if k not in {"built_at", "content_sha256"}}
    payload["documents"] = [
        {k: v for k, v in doc.items() if k not in {"source_path"}}
        for doc in payload.get("documents", [])
    ]
    return digest_obj(payload)


def _sqlite_write(index: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        con = sqlite3.connect(str(tmp))
        try:
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            con.execute("CREATE TABLE documents (doc_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            con.execute("CREATE TABLE records (evidence_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, locator TEXT NOT NULL, text TEXT NOT NULL, tokens TEXT NOT NULL, payload TEXT NOT NULL)")
            con.execute("CREATE INDEX idx_records_doc ON records(doc_id)")
            con.executemany("INSERT INTO meta(key,value) VALUES(?,?)", [
                ("schema", "kb-sqlite/v1"), ("content_sha256", index["content_sha256"]),
                ("release", RELEASE), ("record_count", str(len(index["records"]))),
            ])
            con.executemany("INSERT INTO documents(doc_id,payload) VALUES(?,?)",
                            [(d["doc_id"], canon(d)) for d in index["documents"]])
            con.executemany("INSERT INTO records(evidence_id,doc_id,locator,text,tokens,payload) VALUES(?,?,?,?,?,?)",
                            [(r["evidence_id"], r["doc_id"], r["locator"], r["text"], canon(r["term_counts"]), canon(r))
                             for r in index["records"]])
            con.commit()
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError("sqlite_integrity_failed")
        finally:
            con.close()
        with tmp.open("rb+") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_index(work: Path, index: dict[str, Any]) -> dict[str, Any]:
    work = Path(work)
    idx_dir = work / "index"
    idx_dir.mkdir(parents=True, exist_ok=True)
    ensure_safe_write(idx_dir, work)
    index_path = idx_dir / "index.json"
    manifest_path = idx_dir / "manifest.json"
    atomic_write_json(index_path, index)
    manifest: dict[str, Any] = {
        "schema": "kb-index-manifest/v1", "release": RELEASE, "level": LEVEL,
        "index_file": "index.json", "index_file_sha256": sha256_file(index_path),
        "content_sha256": index["content_sha256"], "record_count": len(index["records"]),
        "document_count": len(index["documents"]), "built_at": index["built_at"],
        "files": [{"doc_id": d["doc_id"], "relative_path": d["relative_path"], "sha256": d.get("sha256"),
                   "effective_status": d.get("effective_status")} for d in index["documents"]],
    }
    if LEVEL >= 5:
        sqlite_path = idx_dir / "kb.sqlite3"
        _sqlite_write(index, sqlite_path)
        manifest.update({
            "sqlite_file": "kb.sqlite3", "sqlite_file_sha256": sha256_file(sqlite_path),
            "sqlite_schema": "kb-sqlite/v1",
        })
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def load_work_index(work: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    idx_dir = Path(work) / "index"
    return read_json(idx_dir / "index.json"), read_json(idx_dir / "manifest.json")


def glossary_from_index(index: dict[str, Any]) -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    pairs: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for item in index.get("glossary", []):
        try:
            pairs.append((tuple(item[0]), tuple(item[1])))
        except (IndexError, TypeError):
            continue
    return pairs or list(GLOSSARY)


def check_manifest_basic(work: Path) -> list[str]:
    errors: list[str] = []
    idx_dir = Path(work) / "index"
    index_path = idx_dir / "index.json"
    manifest_path = idx_dir / "manifest.json"
    if not index_path.is_file():
        return ["index_missing"]
    if not manifest_path.is_file():
        return ["manifest_missing"]
    try:
        manifest = read_json(manifest_path)
        index = read_json(index_path)
    except Exception as exc:
        return [f"index_json_unreadable:{type(exc).__name__}"]
    if manifest.get("index_file_sha256") != sha256_file(index_path):
        errors.append("index_file_sha256_mismatch")
    if index.get("content_sha256") != _index_content_digest(index):
        errors.append("index_content_sha256_mismatch")
    if manifest.get("content_sha256") != index.get("content_sha256"):
        errors.append("manifest_content_sha256_mismatch")
    if manifest.get("record_count") != len(index.get("records", [])):
        errors.append("record_count_mismatch")
    if manifest.get("document_count") != len(index.get("documents", [])):
        errors.append("document_count_mismatch")
    if LEVEL >= 5:
        sqlite_path = idx_dir / "kb.sqlite3"
        if not sqlite_path.is_file():
            errors.append("sqlite_missing")
        else:
            if manifest.get("sqlite_file_sha256") != sha256_file(sqlite_path):
                errors.append("sqlite_file_sha256_mismatch")
            try:
                con = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True)
                try:
                    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                    if integrity != "ok":
                        errors.append("sqlite_integrity_check_failed")
                    count = con.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                    if count != len(index.get("records", [])):
                        errors.append("sqlite_record_count_mismatch")
                    dcount = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
                    if dcount != len(index.get("documents", [])):
                        errors.append("sqlite_document_count_mismatch")
                finally:
                    con.close()
            except Exception as exc:
                errors.append(f"sqlite_unreadable:{type(exc).__name__}")
    return errors


def index_search_work(work: Path, query: str, include_inactive: bool = False, top_k: int = 10) -> dict[str, Any]:
    index, manifest = load_work_index(work)
    errors = check_manifest_basic(work)
    if errors:
        return {"query": query, "hits": [], "error": "index_invalid", "details": errors}
    return search_index(index, query, glossary_from_index(index), include_inactive=include_inactive, top_k=top_k)


def evidence_context(work: Path, evidence_id: str, window: int = 2) -> dict[str, Any]:
    """Return an accessible hit plus adjacent evidence units for human/Agent review."""
    work = Path(work)
    errors = check_manifest_basic(work)
    if errors:
        return {"status": "error", "error": "index_invalid", "details": errors}
    index, manifest = load_work_index(work)
    records = index.get("records", [])
    target_index = next((i for i, rec in enumerate(records) if rec.get("evidence_id") == evidence_id), None)
    if target_index is None:
        return {"status": "not_found", "evidence_id": evidence_id,
                "error": "evidence_id_not_in_index"}
    target = records[target_index]
    same_doc = [i for i, rec in enumerate(records) if rec.get("doc_id") == target.get("doc_id")]
    pos = same_doc.index(target_index)
    window = max(0, min(int(window), 10))
    chosen_positions = same_doc[max(0, pos - window):min(len(same_doc), pos + window + 1)]
    doc = next((d for d in index.get("documents", []) if d.get("doc_id") == target.get("doc_id")), {})
    context = []
    for idx in chosen_positions:
        rec = records[idx]
        context.append({
            "evidence_id": rec["evidence_id"], "doc_id": rec["doc_id"], "locator": rec["locator"],
            "quote": rec["text"], "selected": rec["evidence_id"] == evidence_id,
            "relative_position": chosen_positions.index(idx) - pos,
        })
    docs_by_id = {d["doc_id"]: d for d in index.get("documents", [])}
    row_peers = _table_row_context(target, records, docs_by_id, limit=12)
    return {
        "status": "ok", "evidence_id": evidence_id, "doc_id": target["doc_id"],
        "title": doc.get("title"), "relative_path": doc.get("relative_path"),
        "source_path": doc.get("source_path"), "sha256": doc.get("sha256"),
        "version": doc.get("version"), "effective_status": doc.get("effective_status"),
        "locator": target["locator"], "target": {"quote": target["text"], "locator": target["locator"]},
        "context": context, "window": window,
        "same_row_context": [p for p in row_peers if p.get("context_relation") == "same_row"],
        "same_column_context": [p for p in row_peers if p.get("context_relation") == "same_column"],
        "note": "候选上下文不是自动结论；必须核对原句是否直接包含问题所需的值、单位、限定条件与版本。",
    }


def _doc_by_id(docs: list[dict[str, Any]], doc_id: str) -> dict[str, Any] | None:
    return next((d for d in docs if d["doc_id"] == doc_id), None)


def _content_tokens(text: str) -> set[str]:
    return set(tokenize(text))


_VALUE_RE = re.compile(
    r"(?<![\w.])(-?\d+(?:\.\d+)?)\s*(°\s*c|℃|%|mg|μg|ug|ng|ml|µl|ul|kg|g\b|mm|cm|m\b|μm|um|"
    r"kpa|pa|mmhg|小时|h\b|分钟|min\b|秒|s\b|天|日|days?\b|倍|x\b|周|weeks?\b|月|months?\b)",
    re.IGNORECASE,
)


def _measurements(text: str) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for number, unit in _VALUE_RE.findall(text):
        unit_n = norm(unit).replace(" ", "")
        if unit_n == "°c":
            unit_n = "℃"
        try:
            number_n = str(float(number))
        except ValueError:
            number_n = number
        out.add((number_n, unit_n))
    return out


_VALUE_QUESTION_WORDS = (
    "多少", "几", "数值", "多高", "多大", "多长", "多久", "数量", "温度", "阈值", "浓度",
    "剂量", "比例", "百分比", "含量", "编号", "文号", "年份", "日期", "误差", "显著",
)
_VALUE_QUESTION_EN = (
    "how many", "how much", "what value", "temperature", "threshold", "concentration",
    "dosage", "dose", "percentage", "ratio", "count", "error", "significance",
)


def _question_expects_value(question: str) -> bool:
    q = norm(question)
    return any(word in q for word in _VALUE_QUESTION_WORDS) or any(word in q for word in _VALUE_QUESTION_EN)


def _has_answer_value(text: str) -> bool:
    """A substantive value cue; a keyword-only sentence is context, not an answer."""
    return bool(re.search(r"\d", text) or _measurements(text))


def _date_values(text: str) -> set[str]:
    return set(re.findall(r"\b\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\b", text))


def _entity_codes(text: str) -> set[str]:
    # Alphanumeric identifiers such as A1 or ID-42; plain measured
    # numbers/units are deliberately excluded.
    return {norm(x) for x in re.findall(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9-]*[A-Za-z])(?=[A-Za-z0-9-]*\d)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", text)}


def _public_hit(hit: dict[str, Any], rank: int) -> dict[str, Any]:
    out = {k: v for k, v in hit.items() if k not in {"_doc", "term_counts"}}
    out["rank"] = rank
    return out


def detect_conflicts(case: dict[str, Any], question: str, hits: list[dict[str, Any]],
                     docs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Conservative conflict detector: explicit declarations or divergent units."""
    active_hits = [h for h in hits if h.get("eligible") and h.get("effective_status") == "active"
                   and not (_doc_by_id(docs, h["doc_id"]) or {}).get("is_governance")]
    if not active_hits:
        return None
    q_terms = _content_tokens(question)
    q_terms = {t for t in q_terms if t not in STOPWORDS and len(t) >= 1}
    # Explicit workorder declarations are respected only when all named
    # documents remain readable/active and their evidence is actually retrieved.
    for decl in collect_lists(case, ("conflicts", "contradictions", "disagreements", "冲突")):
        if not isinstance(decl, dict):
            continue
        topic = str(decl.get("topic") or decl.get("question") or decl.get("keywords") or decl.get("主题") or "")
        topic_terms = _content_tokens(topic)
        overlap = len(q_terms & topic_terms) / max(1, min(len(q_terms), len(topic_terms))) if topic_terms else 0.0
        if topic and overlap < 0.45 and norm(topic) not in norm(question) and norm(question) not in norm(topic):
            continue
        between_raw = decl.get("between") or decl.get("docs") or decl.get("documents") or decl.get("doc_ids") or []
        if isinstance(between_raw, str):
            between_raw = [between_raw]
        wanted: list[str] = []
        for ref in between_raw:
            matches = [d for d in docs if ref in {d["doc_id"], d.get("relative_path"), Path(d.get("relative_path", "")).name}]
            if not matches:
                matches = _find_refs(str(ref), docs)
            if matches:
                wanted.append(matches[0]["doc_id"])
        if len(set(wanted)) < 2:
            continue
        if any((_doc_by_id(docs, did) or {}).get("effective_status") != "active" for did in wanted):
            continue
        sides: list[dict[str, Any]] = []
        for did in dict.fromkeys(wanted):
            candidates = [h for h in active_hits if h["doc_id"] == did]
            if not candidates:
                candidates = [h for h in active_hits if h["doc_id"] == did and (not q_terms or q_terms & _content_tokens(h["quote"]))]
            if candidates:
                sides.append(candidates[0])
        if len(sides) >= 2:
            return {"reason": "explicit_conflict_declaration", "description": str(decl.get("reason") or decl.get("description") or "工单明确声明现行资料存在冲突"),
                    "topic": topic or question, "sides": sides[:4]}
    # Same-entity date conflict, using same-row table evidence.  A table label
    # hit alone has no date; its row peer becomes the verifiable quote side.
    entities = _entity_codes(question)
    if entities:
        date_sides: dict[str, dict[str, Any]] = {}
        for hit in active_hits[:30]:
            related_units = [hit] + list(hit.get("same_row_context") or [])
            is_relevant = any(ent in norm(hit.get("quote", "")) for ent in entities) or any(
                ent in norm(peer.get("quote", "")) for ent in entities for peer in related_units
            )
            if not is_relevant:
                continue
            for unit in related_units:
                dates = _date_values(unit.get("quote", ""))
                if not dates:
                    continue
                for date in dates:
                    if date not in date_sides:
                        side = dict(unit)
                        side["conflict_entity"] = next((e for e in entities if e in norm(hit.get("quote", "")) or
                                                        any(e in norm(p.get("quote", "")) for p in related_units)), None)
                        date_sides[date] = side
                    if len(date_sides) >= 2:
                        break
                if len(date_sides) >= 2:
                    break
            if len(date_sides) >= 2:
                break
        if len(date_sides) >= 2:
            return {"reason": "divergent_dates_in_current_evidence",
                    "description": "同一标识的现行文字记录与表格同行单元给出不同日期",
                    "topic": question, "sides": list(date_sides.values())[:4]}
    # Numeric divergence across topically comparable active units.  A same
    # measurement set is corroboration, not conflict; different quantities with
    # only one of them in the question should not become false conflicts.
    if not q_terms:
        return None
    eligible: list[tuple[float, dict[str, Any]]] = []
    for hit in active_hits[:20]:
        ht = _content_tokens(hit["quote"])
        denom = max(1, len(q_terms))
        coverage = len(q_terms & ht) / denom
        values = _measurements(hit["quote"])
        if coverage >= 0.5 and values:
            eligible.append((coverage, hit))
    if len(eligible) < 2:
        return None
    max_cov = max(c for c, _ in eligible)
    top = [(c, h) for c, h in eligible if c >= max(0.6, max_cov - 0.08)]
    divergent: list[dict[str, Any]] = []
    for cov, hit in top:
        vals = _measurements(hit["quote"])
        # Compare against the first top-side; a conflict is claimed only if two
        # topically equivalent statements have no numeric value in common.
        if not divergent:
            divergent.append(hit)
            continue
        first_vals = _measurements(divergent[0]["quote"])
        if hit["doc_id"] != divergent[0]["doc_id"] and first_vals.isdisjoint(vals):
            divergent.append(hit)
        elif first_vals & vals:
            # corroborating numeric statement; keep one representative.
            continue
    if len(divergent) >= 2:
        return {"reason": "divergent_active_measurements", "description": "两份及以上现行资料的直接数值不一致",
                "topic": question, "sides": divergent[:4]}
    return None


def _public_citation(hit: dict[str, Any], answer_id: str, claim_id: str) -> dict[str, Any]:
    return {
        "answer_id": answer_id, "claim_id": claim_id, "evidence_id": hit["evidence_id"],
        "doc_id": hit["doc_id"], "title": hit["title"], "version": hit["version"],
        "effective_status": hit["effective_status"], "source_path": hit["source_path"],
        "relative_path": hit["relative_path"], "sha256": hit["sha256"],
        "locator": hit["locator"], "quote": hit["quote"],
    }


def _claim_from_hit(answer_id: str, claim_no: int, hit: dict[str, Any], role: str = "support") -> tuple[dict[str, Any], dict[str, Any]]:
    cid = f"C{claim_no}"
    citation = _public_citation(hit, answer_id, cid)
    claim = {
        "id": cid, "text": f"资料原文称：{hit['quote']}", "role": role,
        "citations": [citation],
        "support_status": "quote_linked",
    }
    return claim, citation


def answer_question(question: dict[str, Any], index: dict[str, Any], case: dict[str, Any],
                    docs: list[dict[str, Any]], glossary: list[tuple[tuple[str, ...], tuple[str, ...]]]) -> dict[str, Any]:
    answer_id = question["id"]
    search = search_index(index, question["text"], glossary, include_inactive=False, top_k=20)
    all_hits = search["hits"]
    # Regular evidence takes precedence over governance statements when present.
    regular = [h for h in all_hits if not (_doc_by_id(docs, h["doc_id"]) or {}).get("is_governance")]
    hits = regular if regular else all_hits
    eligible_hits = [h for h in hits if h.get("eligible") and h.get("effective_status") == "active"]
    alias_target_ids = set(search.get("alias_target_doc_ids", []))
    if alias_target_ids:
        target_hits = [h for h in eligible_hits if h["doc_id"] in alias_target_ids]
        if target_hits:
            # When the question names a registered alias, answer from its
            # resolved current target first; legacy/independent works stay as
            # review context rather than becoming competing answer claims.
            eligible_hits = target_hits
    numeric_expected = _question_expects_value(question["text"])
    keyword_only_filtered = 0
    if numeric_expected:
        value_hits = [h for h in eligible_hits if _has_answer_value(h["quote"])]
        keyword_only_filtered = len(eligible_hits) - len(value_hits)
        # A sentence that repeats the question's keywords but provides no
        # numeric value/code is a context candidate, not a final answer.
        eligible_hits = value_hits
    conflict = None
    if LEVEL >= 2 and eligible_hits:
        conflict = detect_conflicts(case, question["text"], eligible_hits, docs)
    uncertainty: dict[str, Any] = {"level": "low", "codes": []}
    claims: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    if conflict:
        status = "conflict"
        selected = conflict["sides"]
        for rank, hit in enumerate(selected[:4], 1):
            claim, citation = _claim_from_hit(answer_id, rank, hit, role="conflict_position")
            claims.append(claim)
            citations.append(citation)
        answer_text = (
            "无法给出唯一结论：现有可读且处于现行状态的资料存在冲突。"
            + " ".join(f"一方原文（{c['relative_path']}，{c['locator']}）为“{c['quote']}”[{c['claim_id']}]；" for c in citations)
            + " 需要作者确认、更正版本或提供裁决记录后再回答。"
        )
        uncertainty = {
            "level": "high", "codes": ["conflicting_current_evidence"],
            "message": "现行资料互相矛盾；未替用户选择任一版本，也未把冲突压成单一答案。",
            "missing": "能够解释差异的勘误、裁决记录或权威最终版本。",
            "reason": conflict["reason"],
        }
        confidence = "low"
    elif not eligible_hits:
        status = "unanswerable"
        if keyword_only_filtered:
            answer_text = "无法回答：检索到仅命中关键词的上下文，但没有包含问题所需具体数值/编号或单位的原句；关键词命中不能作为最终答案。"
        else:
            answer_text = "无法回答：在可读且处于现行状态的资料中，没有检索到足以支持该问题的原文。"
        denied = [d for d in docs if d.get("access") == "denied"]
        missing = "与问题主题相关的可读现行原文；现有索引未覆盖该问题。"
        codes = ["insufficient_evidence"]
        if keyword_only_filtered:
            codes.append("keyword_only_hits_not_answer")
            missing += f" 另有 {keyword_only_filtered} 条仅命中关键词的上下文句未含具体值，需阅读其上下文并补充能直接回答的原句。"
        if denied:
            codes.append("permission_denied_in_scope")
            missing += f" 同时有 {len(denied)} 份候选资料因权限/可读性预检未读取，不能假定其中内容支持或反驳该问题。"
        uncertainty = {"level": "high", "codes": codes, "message": "缺少可定位的原文依据。",
                       "missing": missing, "permission_denied_count": len(denied)}
        confidence = "none"
    else:
        status = "answered"
        # Select top evidence, drop exact duplicate quotes, and include only
        # distinct documents that are close enough in rank to be corroboration.
        selected: list[dict[str, Any]] = []
        seen_text: set[str] = set()
        seen_docs: set[str] = set()
        top_score = eligible_hits[0]["score"]
        for hit in eligible_hits:
            text_key = norm(hit["quote"])
            if text_key in seen_text:
                continue
            if selected and hit["score"] < top_score * 0.72:
                continue
            if hit["doc_id"] in seen_docs and len(selected) < 1:
                continue
            selected.append(hit)
            seen_text.add(text_key)
            seen_docs.add(hit["doc_id"])
            if len(selected) >= 3:
                break
        # A multi-part alias question often asks for two values in the same
        # target document (e.g. mean and uncertainty); include the other
        # query-relevant numeric line(s) from that resolved target.
        if alias_target_ids and numeric_expected:
            for hit in eligible_hits:
                if len(selected) >= 3:
                    break
                if hit["doc_id"] not in alias_target_ids or hit in selected:
                    continue
                if not _has_answer_value(hit["quote"]):
                    continue
                if not (hit.get("matched_terms") or hit.get("expansion_matched_terms")):
                    continue
                selected.append(hit)
                seen_text.add(norm(hit["quote"]))
        for rank, hit in enumerate(selected, 1):
            claim, citation = _claim_from_hit(answer_id, rank, hit, role="support")
            claims.append(claim)
            citations.append(citation)
        answer_text = "根据可读且处于现行状态的资料原文：" + " ".join(
            f"“{c['quote']}”[{c['claim_id']}]" for c in citations
        ) + " 以上逐条对应原文；未使用无引文的推断。"
        distinct_sources = len({(c["doc_id"], c["sha256"]) for c in citations})
        if distinct_sources >= 2:
            confidence = "high"
            uncertainty = {"level": "low", "codes": ["multi_source_agreement"],
                           "message": "至少两个独立文件哈希给出一致方向的原句；仍只构成原文级支持，不等同于领域真值证明。"}
        else:
            confidence = "medium"
            uncertainty = {"level": "medium", "codes": ["single_source_support"],
                           "message": "仅一个独立文件哈希提供直接原句；回答范围限于该句，不外推到未提及条件。"}
    excluded_inactive = int(search.get("excluded_inactive", 0))
    if excluded_inactive and status not in {"conflict", "unanswerable"}:
        uncertainty["codes"] = list(dict.fromkeys(uncertainty.get("codes", []) + ["inactive_evidence_excluded"]))
        uncertainty["excluded_inactive_evidence"] = excluded_inactive
    return {
        "id": answer_id, "question": question["text"], "status": status, "answer": answer_text,
        "claims": claims, "citations": citations, "confidence": confidence, "uncertainty": uncertainty,
        "excluded_inactive_evidence": excluded_inactive,
        "retrieval": {"query": question["text"], "expanded_terms": search["expanded_terms"],
                      "bridges": search["bridges"], "candidate_count": len(all_hits),
                      "eligible_count": len(eligible_hits),
                      "numeric_expected": numeric_expected,
                      "keyword_only_filtered": keyword_only_filtered},
        "review": {
            "required": True, "status": "pending_agent_review", "must_read_context": True,
            "value_filter": {"numeric_expected": numeric_expected,
                             "keyword_only_sentences_excluded": keyword_only_filtered,
                             "evidence_units_selected": len(citations)},
            "checklist": [
                "用 context 或获准原文阅读每条命中的前后文，确认它直接回答问题而不是仅命中关键词。",
                "核对原句中的具体数值、单位、限定条件、否定词与版本状态；不得改写单位或补造数值。",
                "逐问复审 answer/claims/citations，未能确认时改为拒答或标 partial，再交付。",
            ],
        },
    }


_COMPARISON_WORDS = (
    "改变", "变化", "差异", "差值", "相比", "相对", "上一版", "前版",
    "difference", "change", "delta", "previous", "versus", " vs ",
)


def _packet_item_from_fields(fields: dict[str, Any], role: str, reason: str | None = None) -> dict[str, Any]:
    out = {
        "evidence_id": fields.get("evidence_id"), "quote": fields.get("quote"),
        "locator": fields.get("locator"), "relative_path": fields.get("relative_path"),
        "version": fields.get("version"), "effective_status": fields.get("effective_status"),
        "role": role,
    }
    if reason:
        out["reason"] = reason
    for key in ("matched_aliases", "context_relation", "citation_role", "claim_id"):
        if fields.get(key):
            out[key] = fields[key]
    return out


def _packet_item_from_hit(hit: dict[str, Any], role: str, reason: str | None = None) -> dict[str, Any]:
    return _packet_item_from_fields(hit, role, reason)


def build_review_packets(answers: list[dict[str, Any]], index: dict[str, Any],
                         docs: list[dict[str, Any]], glossary: list[tuple[tuple[str, ...], tuple[str, ...]]]) -> list[dict[str, Any]]:
    """Compact per-question evidence pack: enough to answer without reading files or index."""
    index_docs = {d["doc_id"]: d for d in index.get("documents", [])}
    docs_by_id = {d["doc_id"]: d for d in docs}
    records_by_doc: dict[str, list[dict[str, Any]]] = {}
    evidence_lookup: dict[tuple[str, str], str] = {}
    records_by_id: dict[str, dict[str, Any]] = {}
    for rec in index.get("records", []):
        records_by_doc.setdefault(rec["doc_id"], []).append(rec)
        evidence_lookup[(rec["doc_id"], rec["locator"])] = rec["evidence_id"]
        records_by_id[rec["evidence_id"]] = rec
    active_work_ids = sorted({
        str(d.get("work_id") or d.get("metadata", {}).get("work_id"))
        for d in docs if d.get("access") == "allowed" and d.get("effective_status") == "active"
        and (d.get("work_id") or d.get("metadata", {}).get("work_id"))
    })
    packets: list[dict[str, Any]] = []
    for ans in answers:
        q = ans["question"]
        search_cur = search_index(index, q, glossary, include_inactive=False, top_k=30)
        search_all = search_index(index, q, glossary, include_inactive=True, top_k=30)
        cur_hits = [h for h in search_cur["hits"] if h.get("eligible") and h.get("effective_status") == "active"]
        hits_by_id = {h["evidence_id"]: h for h in cur_hits}
        alias_doc_ids = set(search_cur.get("alias_target_doc_ids", []))
        support_ids = {c["evidence_id"] for c in ans.get("citations", [])}
        support = []
        for cite in ans.get("citations", []):
            role = "conflict_position" if ans.get("status") == "conflict" else "support"
            support.append(_packet_item_from_fields(cite, role))
        alias_target = []
        for hit in cur_hits:
            relevant = bool(hit.get("matched_terms") or hit.get("expansion_matched_terms") or
                            _measurements(hit.get("quote", "")))
            if hit["doc_id"] in alias_doc_ids and relevant and len(alias_target) < 5:
                alias_target.append(_packet_item_from_hit(hit, "alias_target",
                                                         "matches alias: " + ",".join(hit.get("matched_aliases", []))))
        if not alias_target and alias_doc_ids:
            for did in sorted(alias_doc_ids):
                for rec in records_by_doc.get(did, [])[:3]:
                    doc = index_docs.get(did, {})
                    alias_target.append(_packet_item_from_fields({
                        "evidence_id": rec["evidence_id"], "quote": rec["text"], "locator": rec["locator"],
                        "relative_path": doc.get("relative_path"), "version": doc.get("version"),
                        "effective_status": doc.get("effective_status"),
                    }, "alias_target", "resolved alias target document"))
                    if len(alias_target) >= 5:
                        break
        used_context_ids = set(support_ids) | {x["evidence_id"] for x in alias_target}
        numeric_neighbors: list[dict[str, Any]] = []
        neighbor_seen_quotes: set[str] = set()
        def add_neighbor(item: dict[str, Any], reason: str) -> None:
            quote_key = norm(item.get("quote", ""))
            if (item.get("evidence_id") in used_context_ids or quote_key in neighbor_seen_quotes
                    or len(numeric_neighbors) >= 5):
                return
            if not item.get("evidence_id"):
                return
            used_context_ids.add(item["evidence_id"])
            neighbor_seen_quotes.add(quote_key)
            numeric_neighbors.append(_packet_item_from_hit(item, "numeric_neighbor", reason))
        def add_record_neighbor(doc_id: str, rec: dict[str, Any], reason: str) -> None:
            doc = index_docs.get(doc_id, {})
            if doc.get("is_governance"):
                return
            add_neighbor({
                "evidence_id": rec["evidence_id"], "quote": rec["text"], "locator": rec["locator"],
                "relative_path": doc.get("relative_path"), "version": doc.get("version"),
                "effective_status": doc.get("effective_status"),
            }, reason)
        # Peer cells from table hits are valuable context even when the label
        # cell itself has no numeric value.
        for hit in cur_hits:
            for peer_key in ("same_row_context", "same_column_context"):
                for peer in hit.get(peer_key, []) or []:
                    if _measurements(peer.get("quote", "")) or _date_values(peer.get("quote", "")):
                        add_neighbor(peer, "table_" + peer_key)
        for hit in cur_hits:
            doc = index_docs.get(hit["doc_id"], {})
            if (not doc.get("is_governance") and _measurements(hit.get("quote", "")) and
                    (hit.get("matched_terms") or hit.get("expansion_matched_terms"))):
                add_neighbor(hit, "query-relevant active numeric segment")
        # Numeric peer segments from the same cited document (e.g. a mean line
        # plus its uncertainty line) are included even before the draft cites them.
        for cite in ans.get("citations", []):
            for rec in records_by_doc.get(cite["doc_id"], []):
                if _measurements(rec["text"]):
                    add_record_neighbor(cite["doc_id"], rec, "active-document numeric segment")
        table_context: list[dict[str, Any]] = []
        seen_table_ids: set[str] = set(support_ids)
        for hit in cur_hits:
            if hit["evidence_id"] not in support_ids and hit["doc_id"] not in alias_doc_ids:
                continue
            for peer_key in ("same_row_context", "same_column_context"):
                for peer in hit.get(peer_key, []) or []:
                    peid = peer.get("evidence_id")
                    if not peid or peid in seen_table_ids or len(table_context) >= 5:
                        continue
                    seen_table_ids.add(peid)
                    item = _packet_item_from_hit(peer, "table_context", "peer cell of a support/alias hit")
                    item["related_evidence_id"] = hit["evidence_id"]
                    item["context_relation"] = peer.get("context_relation") or peer_key
                    table_context.append(item)
        for sid in support_ids:
            rec = records_by_id.get(sid)
            if not rec:
                continue
            for peer in _table_row_context(rec, index.get("records", []), index_docs):
                peid = peer.get("evidence_id")
                if not peid or peid in seen_table_ids or len(table_context) >= 5:
                    continue
                seen_table_ids.add(peid)
                table_context.append({
                    "evidence_id": peid, "quote": peer.get("quote", ""), "locator": peer.get("locator"),
                    "relative_path": peer.get("relative_path"), "version": peer.get("version"),
                    "effective_status": peer.get("effective_status"), "role": "table_context",
                    "reason": "peer cell of a support/alias hit", "related_evidence_id": sid,
                    "context_relation": peer.get("context_relation"),
                })
        version_family_evidence: list[dict[str, Any]] = []
        if len(active_work_ids) > 1:
            seen_family_cells: set[str] = set()
            for d in docs:
                if (d.get("access") != "allowed" or d.get("effective_status") != "active"
                        or not (d.get("work_id") or d.get("metadata", {}).get("work_id"))):
                    continue
                for cell in d.get("registry_evidence", []) or []:
                    ev_id = evidence_lookup.get((cell.get("doc_id"), cell.get("locator")))
                    if not ev_id or ev_id in seen_family_cells or len(version_family_evidence) >= 10:
                        continue
                    seen_family_cells.add(ev_id)
                    reg_doc = index_docs.get(cell.get("doc_id"), {})
                    version_family_evidence.append({
                        "evidence_id": ev_id, "quote": cell.get("quote"), "locator": cell.get("locator"),
                        "relative_path": reg_doc.get("relative_path"), "version": reg_doc.get("version"),
                        "effective_status": reg_doc.get("effective_status"), "role": "version_family",
                        "reason": f"work_id={d.get('work_id')}; target_path={d.get('relative_path')}; target_version={d.get('version')}; column={cell.get('column')}",
                    })
        candidate_hits: list[dict[str, Any]] = []
        used_candidate_ids = (set(support_ids) | {x["evidence_id"] for x in alias_target} |
                              {x["evidence_id"] for x in numeric_neighbors} |
                              {x["evidence_id"] for x in table_context} |
                              {x["evidence_id"] for x in version_family_evidence})
        for hit in cur_hits:
            if hit["evidence_id"] not in used_candidate_ids and len(candidate_hits) < 5:
                used_candidate_ids.add(hit["evidence_id"])
                candidate_hits.append(_packet_item_from_hit(hit, "candidate_hit", "other query-matched active hit for review"))
        # Inactive/parent-document values are useful for a reviewed baseline
        # comparison, but never enter the auto answer without explicit review.
        historical_candidates: list[dict[str, Any]] = []
        seen_hist: set[str] = set()
        seen_hist_quotes: set[str] = set()
        def add_hist(item: dict[str, Any], reason: str) -> None:
            quote_key = norm(item.get("quote", ""))
            if (item.get("evidence_id") in seen_hist or quote_key in seen_hist_quotes
                    or len(historical_candidates) >= 5):
                return
            seen_hist.add(item["evidence_id"])
            seen_hist_quotes.add(quote_key)
            historical_candidates.append(_packet_item_from_hit(item, "historical_baseline_candidate", reason))
        for hit in search_all["hits"]:
            if not hit.get("eligible") and _measurements(hit.get("quote", "")) and not (
                    index_docs.get(hit["doc_id"], {}).get("is_governance")):
                add_hist(hit, "inactive version matched query; use historical_baseline only if comparing")
        for cite in ans.get("citations", []):
            related_doc = docs_by_id.get(cite["doc_id"]) or {}
            related_ids = list(related_doc.get("parent_docs", [])) + list(related_doc.get("child_docs", []))
            for pid in related_ids:
                doc = index_docs.get(pid, {})
                for rec in records_by_doc.get(pid, []):
                    if _measurements(rec["text"]):
                        add_hist({
                            "evidence_id": rec["evidence_id"], "quote": rec["text"], "locator": rec["locator"],
                            "relative_path": doc.get("relative_path"), "version": doc.get("version"),
                            "effective_status": doc.get("effective_status"),
                        }, "superseded/related version of cited document")
        conflict_review: list[dict[str, Any]] = []
        if ans.get("status") == "conflict":
            for i, cite in enumerate(ans.get("citations", []), 1):
                conflict_review.append({
                    "position": i, "evidence_id": cite["evidence_id"], "quote": cite["quote"],
                    "locator": cite["locator"], "relative_path": cite["relative_path"],
                    "version": cite["version"], "effective_status": cite["effective_status"],
                    "claim_id": cite.get("claim_id"), "reason": ans.get("uncertainty", {}).get("reason"),
                })
        numeric_expected = bool(ans.get("retrieval", {}).get("numeric_expected"))
        gaps: list[str] = []
        if ans.get("status") == "unanswerable":
            gaps.append("缺少可直接作答的可读现行原句；保持拒答或说明缺什么。")
        elif ans.get("status") == "conflict":
            gaps.append("现行原文存在冲突；不得替用户选单边，交付前登记裁决需求/更正来源。")
        else:
            if numeric_expected and not any(_measurements(c.get("quote", "")) for c in ans.get("citations", [])):
                gaps.append("数值题当前引文未识别到带单位的数值；请核对原句单位/量纲或历史/同行数值段。")
            if any(word in norm(q) for word in _COMPARISON_WORDS) and len({c.get("doc_id") for c in ans.get("citations", [])}) < 2:
                gaps.append("疑似比较/变化题：草稿未同时引用上一版与现行版；请核对 historical_candidates 并计算差值。")
            missing_alias = [x["evidence_id"] for x in alias_target
                             if _measurements(x.get("quote", "")) and x["evidence_id"] not in support_ids]
            if missing_alias:
                gaps.append("别名目标尚有相关数值段未进入草稿：" + ",".join(missing_alias))
            if len(active_work_ids) > 1 and any(w in norm(q) for w in ("最新", "当前", "current", "latest")):
                gaps.append("存在多个独立 work_id：问“最新/当前”时需指明工作族，不能把独立工作当成替代版本。")
            kf = (ans.get("review") or {}).get("value_filter", {}).get("keyword_only_sentences_excluded", 0)
            if kf:
                gaps.append(f"已排除 {kf} 条仅命中关键词、无具体值的句子；不要把关键词当答案。")
        if not gaps:
            gaps.append("请读下列上下文核对数值/单位、版本与问题焦点后确认。")
        ids_by_role = {
            "support": [x["evidence_id"] for x in support],
            "alias_target": [x["evidence_id"] for x in alias_target],
            "numeric_neighbor": [x["evidence_id"] for x in numeric_neighbors],
            "table_context": [x["evidence_id"] for x in table_context],
            "version_family": [x["evidence_id"] for x in version_family_evidence],
            "candidate_hit": [x["evidence_id"] for x in candidate_hits],
            "historical_candidate": [x["evidence_id"] for x in historical_candidates],
            "conflict": [x["evidence_id"] for x in conflict_review],
        }
        packets.append({
            "id": ans["id"], "question": q, "auto_status": ans.get("status"),
            "answer_draft": ans.get("answer"), "support_evidence": support,
            "alias_target_evidence": alias_target, "numeric_neighbor_evidence": numeric_neighbors,
            "table_context_evidence": table_context,
            "version_family_evidence": version_family_evidence,
            "candidate_hit_evidence": candidate_hits,
            "historical_candidates": historical_candidates, "conflict_review": conflict_review,
            "gaps": gaps, "evidence_ids_by_role": ids_by_role,
            "required_action": "review_then_finalize",
        })
    return packets


def _compact_worklist(packets: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema": "kb-compact-worklist/v1",
        "instructions": "Read this compact packet, answer each question briefly, then call finalize once. Use evidence_ids exactly as listed in the chosen packet.",
        "how_to_finish": {
            "command": "python3 /skills/weekly-skill/scripts/kbctl.py finalize --work /app/work --result /app/output/result.json --answers /app/work/decisions.json",
            "decisions_json": {
                "reviewer": "agent", "context_window": 1,
                "questions": [
                    {"id": "Q_ID", "status": "answered|unanswerable|conflict",
                     "answer": "简短中文回答（无需写 [C1] 标记；finalize 会自动追加）",
                     "evidence_ids": ["E_ID_FROM_PACKET"]}
                ],
            },
        },
        "packets": packets,
    }


def _event_hash(prev_hash: str, event: dict[str, Any]) -> str:
    material = {k: v for k, v in event.items() if k != "hash"}
    material["prev_hash"] = prev_hash
    return digest_obj(material)


def append_log(work: Path, events: list[dict[str, Any]], action: str, data: dict[str, Any] | None = None,
               status: str = "ok") -> dict[str, Any]:
    path = Path(work) / "operations.jsonl"
    prev_hash = events[-1]["hash"] if events else "GENESIS"
    event: dict[str, Any] = {
        "seq": len(events) + 1, "ts": now(), "action": action, "status": status,
        "data": data or {}, "prev_hash": prev_hash,
    }
    event["hash"] = _event_hash(prev_hash, event)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    events.append(event)
    return event


def load_log(work: Path) -> list[dict[str, Any]]:
    path = Path(work) / "operations.jsonl"
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                events.append(json.loads(line))
    return events


def verify_operation_chain(path: Path) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    try:
        with Path(path).open("r", encoding="utf-8") as handle:
            for line_no, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    errors.append({"line": line_no, "code": "invalid_json", "detail": str(exc)})
                    continue
                events.append(event)
    except OSError as exc:
        return {"valid": False, "events": 0, "errors": [{"code": "log_unreadable", "detail": str(exc)}]}
    prev_hash = "GENESIS"
    for idx, event in enumerate(events, 1):
        expected = _event_hash(prev_hash, event)
        if event.get("seq") != idx:
            errors.append({"seq": idx, "code": "sequence_mismatch", "actual": event.get("seq")})
        if event.get("prev_hash") != prev_hash:
            errors.append({"seq": idx, "code": "prev_hash_mismatch"})
        if event.get("hash") != expected:
            errors.append({"seq": idx, "code": "event_hash_mismatch"})
        prev_hash = str(event.get("hash") or "")
    return {"valid": not errors, "events": len(events), "last_hash": events[-1].get("hash") if events else None,
            "errors": errors}


def _case_id(case: dict[str, Any], case_path: Path) -> str:
    value = first_value(case, ("case_id", "task_id", "workorder_id", "instance_id", "id"))
    return str(value) if value not in (None, "") else case_path.stem


def _output_contract_fields(case: dict[str, Any]) -> list[str]:
    raw = first_value(case, ("output_contract", "output_schema", "required_output_fields", "输出契约"))
    fields: list[str] = []
    if isinstance(raw, dict):
        # If the dict is itself a JSON Schema, use its properties.
        props = raw.get("properties") if isinstance(raw.get("properties"), dict) else None
        source = props or raw
        for key in source:
            if key not in {"$schema", "type", "required", "description", "title"}:
                fields.append(str(key))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                fields.append(item)
            elif isinstance(item, dict):
                name = item.get("name") or item.get("field") or item.get("key") or item.get("id")
                if name:
                    fields.append(str(name))
    return list(dict.fromkeys(fields))


def resolved_alias_paths(result):
    """Keep distinct document targets; never silently choose an ambiguous alias."""
    docs = {d['doc_id']: d for d in result.get('documents', []) if d.get('access')=='allowed'}
    paths = {}
    for row in (result.get('versions') or {}).get('aliases', []):
        alias = row.get('alias')
        target = docs.get(row.get('target_doc_id'), {}).get('relative_path')
        if alias and target:
            paths.setdefault(alias, set()).add(target)
    return {a: sorted(values)[0] if len(values)==1 else sorted(values) for a,values in paths.items()}


def _contract_target(field: str, result: dict[str, Any]) -> tuple[bool, Any, str]:
    key = norm(field).replace("-", "_").replace(" ", "_")
    mapping: list[tuple[tuple[str, ...], Any]] = [
        (("alias_map", "alias_mapping", "别名映射"), resolved_alias_paths(result)),
        (("alias_records", "alias_details", "别名记录"), (result.get("versions") or {}).get("aliases", [])),
        (("case_id", "caseid", "任务id", "案例id"), result.get("case_id")),
        (("status", "状态"), result.get("status")),
        (("answer", "answers", "qa", "问答", "问答结果"), result.get("answers")),
        (("search", "searches", "search_results", "检索", "检索结果"), result.get("searches")),
        (("evidence", "citations", "sources", "引文", "证据", "来源"), result.get("evidence")),
        (("inventory", "documents", "catalog", "files", "资料清单", "文件清单"), result.get("documents")),
        (("conflicts", "conflict_log", "contradictions", "disagreements", "冲突", "冲突记录"), result.get("conflicts", [])),
        (("recovery_log", "recovery_logs", "recovery_history", "recovery_operations", "恢复日志", "恢复记录"), result.get("recovery_log", [])),
        (("version", "versions", "version_graph", "版本", "版本关系"), result.get("versions")),
        (("recovery", "recoveries", "恢复"), result.get("recovery")),
        (("operation", "operations", "logs", "operation_log", "操作记录"), result.get("operations")),
        (("verification", "checks", "核验", "验证"), result.get("verification")),
        (("uncertainty", "uncertainties", "limits", "不确定性"), result.get("uncertainty")),
        (("summary", "answer_text", "verdict", "conclusion", "结论", "摘要"), _aggregate_answer(result)),
    ]
    for aliases, value in mapping:
        if key in aliases:
            return True, value, "alias:" + key
    for aliases, value in mapping:
        for alias in aliases:
            if len(alias) >= 4 and (alias in key or key in alias):
                return True, value, "fuzzy:" + alias
    return False, None, "unmapped"


def build_conflict_log(answers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten conflict answers into a stable, real, machine-readable array."""
    conflicts: list[dict[str, Any]] = []
    for ans in answers:
        if ans.get("status") != "conflict":
            continue
        positions = []
        for claim in ans.get("claims", []):
            for cite in claim.get("citations", []):
                positions.append({
                    "claim_id": claim.get("id"), "doc_id": cite.get("doc_id"),
                    "title": cite.get("title"), "version": cite.get("version"),
                    "effective_status": cite.get("effective_status"),
                    "locator": cite.get("locator"), "quote": cite.get("quote"),
                    "sha256": cite.get("sha256"), "evidence_id": cite.get("evidence_id"),
                })
        conflicts.append({
            "id": f"conflict-{ans['id']}", "answer_id": ans["id"], "question": ans.get("question"),
            "status": "conflict", "reason": ans.get("uncertainty", {}).get("reason"),
            "message": ans.get("answer"), "positions": positions,
            "uncertainty": ans.get("uncertainty"),
        })
    return conflicts


def build_recovery_log(recovery_operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return actual recovery actions as an array (empty when none were requested)."""
    entries: list[dict[str, Any]] = []
    for index, item in enumerate(recovery_operations, 1):
        report = item.get("report") if isinstance(item.get("report"), dict) else {}
        entries.append({
            "id": item.get("id") or f"recovery-{index}", "kind": item.get("kind") or "recover_index",
            "status": report.get("status"), "mode": report.get("mode"),
            "quarantined": report.get("quarantined"),
            "errors_before": report.get("errors_before", []),
            "reused_docs": report.get("reused_docs"),
            "action": report.get("action"), "note": report.get("note"),
        })
    return entries


def _contract_specs(case: dict[str, Any]) -> dict[str, str]:
    raw = first_value(case, ("output_contract", "output_schema", "required_output_fields", "输出契约"))
    specs: dict[str, str] = {}
    if isinstance(raw, dict):
        props = raw.get("properties") if isinstance(raw.get("properties"), dict) else raw
        for key, value in props.items():
            if key in {"$schema", "type", "required", "description", "title"}:
                continue
            if isinstance(value, str):
                specs[str(key)] = value
            elif isinstance(value, dict):
                specs[str(key)] = str(value.get("type") or value.get("description") or "")
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = item.get("name") or item.get("field") or item.get("key") or item.get("id")
                if name:
                    specs[str(name)] = str(item.get("type") or item.get("description") or "")
    return specs


def _contract_type_matches(value: Any, spec: str) -> bool:
    expected = norm(spec)
    if not expected:
        return True
    if any(word in expected for word in ("array", "list", "数组", "列表")):
        return isinstance(value, list)
    if any(word in expected for word in ("object", "dict", "mapping", "对象", "映射")):
        return isinstance(value, dict)
    if any(word in expected for word in ("boolean", "bool", "布尔")):
        return isinstance(value, bool)
    if any(word in expected for word in ("integer", "int", "整数")):
        return isinstance(value, int) and not isinstance(value, bool)
    if any(word in expected for word in ("number", "float", "数值", "数字")):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if any(word in expected for word in ("string", "text", "str", "字符串", "文本")):
        return isinstance(value, str)
    return True


def validate_contract_result(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    fields = _output_contract_fields(case)
    specs = _contract_specs(case)
    checks = []
    errors = []
    for field in fields:
        present = field in result
        value = result.get(field)
        spec = specs.get(field, "")
        type_ok = _contract_type_matches(value, spec) if present else False
        item = {"field": field, "expected": spec or "unspecified", "present": present,
                "non_null": value is not None, "type_ok": type_ok,
                "actual_type": type(value).__name__ if present else "missing"}
        checks.append(item)
        if not present:
            errors.append({"field": field, "code": "missing_required_field"})
        elif value is None:
            errors.append({"field": field, "code": "required_field_is_null"})
        elif not type_ok:
            errors.append({"field": field, "code": "contract_type_mismatch", "expected": spec,
                           "actual_type": type(value).__name__})
    return {"valid": not errors, "required_fields": fields, "checks": checks, "errors": errors,
            "method": "presence_nullability_and_declared_type_check"}


def adapt_contract(case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    fields = _output_contract_fields(case)
    specs = _contract_specs(case)
    audit = {"required_fields": fields, "present_fields": [], "satisfied_fields": [],
             "unmapped_fields": [], "type_errors": [], "method": "deterministic_alias_mapping"}
    for field in fields:
        full, value, via = _contract_target(field, result)
        result[field] = value if full else None
        audit["present_fields"].append(field)
        if full:
            spec = specs.get(field, "")
            type_ok = _contract_type_matches(value, spec)
            audit["satisfied_fields"].append({"field": field, "via": via, "type_ok": type_ok})
            if not type_ok:
                audit["type_errors"].append({"field": field, "expected": spec,
                                             "actual_type": type(value).__name__, "via": via})
        else:
            audit["unmapped_fields"].append({"field": field, "reason": "no_fabricated_value_available"})
    if not fields:
        audit["note"] = "workorder did not expose output_contract field names; standard schema is used"
    return audit


def _aggregate_answer(result: dict[str, Any]) -> str:
    parts: list[str] = []
    for ans in result.get("answers", []):
        parts.append(f"[{ans['id']}: {ans['status']}] {ans['answer']}")
    return "\n".join(parts) if parts else "本次运行没有显式问答任务。"


def verify_result_obj(result: dict[str, Any], work: Path) -> dict[str, Any]:
    """Mechanical claim/citation verification against freshly extracted sources."""
    errors: list[dict[str, Any]] = []
    checks = 0
    work = Path(work)
    basic_errors = check_manifest_basic(work)
    for err in basic_errors:
        errors.append({"code": "index_integrity", "detail": err})
    checks += 1
    manifest_path = work / "index" / "manifest.json"
    snapshot_path = work / "case.snapshot.json"
    if not manifest_path.is_file() or not snapshot_path.is_file():
        errors.append({"code": "verification_context_missing", "detail": "manifest or case snapshot absent"})
        return {"status": "failed", "scope": "claim_citation", "checks": checks, "errors": errors}
    manifest = read_json(manifest_path)
    case_snapshot = read_json(snapshot_path)
    try:
        fresh = prepare_catalog(
            case_snapshot, Path(manifest.get("case_path") or snapshot_path),
            Path(manifest["task_path"]) if manifest.get("task_path") else None,
        )
        index, _ = load_work_index(work)
    except Exception as exc:
        errors.append({"code": "fresh_extraction_failed", "detail": f"{type(exc).__name__}: {exc}"})
        return {"status": "failed", "scope": "claim_citation", "checks": checks, "errors": errors}
    docs = {d["doc_id"]: d for d in fresh["documents"]}
    records = {r["evidence_id"]: r for r in index.get("records", [])}
    total_citations = 0
    total_claims = 0
    for ans in result.get("answers", []):
        aid = str(ans.get("id"))
        status = ans.get("status")
        claims = ans.get("claims") or []
        if status in {"answered", "conflict"} and not claims:
            errors.append({"code": "answered_without_claims", "answer_id": aid})
            checks += 1
        if status == "unanswerable" and claims:
            errors.append({"code": "unanswerable_has_claims", "answer_id": aid})
            checks += 1
        active_citations_in_answer = 0
        historical_citations_in_answer = 0
        claim_ids: set[str] = set()
        for claim in claims:
            total_claims += 1
            cid = str(claim.get("id"))
            checks += 1
            if cid in claim_ids:
                errors.append({"code": "duplicate_claim_id", "answer_id": aid, "claim_id": cid})
            claim_ids.add(cid)
            if f"[{cid}]" not in str(ans.get("answer", "")):
                errors.append({"code": "claim_marker_missing_in_answer", "answer_id": aid, "claim_id": cid})
            cites = claim.get("citations") or []
            if not cites:
                errors.append({"code": "claim_without_citation", "answer_id": aid, "claim_id": cid})
            for cite in cites:
                total_citations += 1
                checks += 1
                doc_id = cite.get("doc_id")
                doc = docs.get(str(doc_id))
                if not doc:
                    errors.append({"code": "cited_doc_not_found", "answer_id": aid, "claim_id": cid, "doc_id": doc_id})
                    continue
                if doc.get("access") != "allowed":
                    errors.append({"code": "cited_doc_not_readable", "answer_id": aid, "claim_id": cid, "doc_id": doc_id})
                    continue
                if doc.get("sha256") != cite.get("sha256"):
                    errors.append({"code": "cited_hash_stale_or_mismatched", "answer_id": aid, "claim_id": cid, "doc_id": doc_id})
                if doc.get("source_path") != cite.get("source_path"):
                    errors.append({"code": "cited_path_mismatch", "answer_id": aid, "claim_id": cid, "doc_id": doc_id})
                is_active_version = doc.get("effective_status") == "active"
                historical_allowed = (
                    claim.get("role") in {"historical_baseline", "derived", "comparison", "contrast", "baseline"}
                    or cite.get("citation_role") == "historical_baseline"
                )
                if is_active_version:
                    active_citations_in_answer += 1
                elif LEVEL >= 2 and historical_allowed:
                    historical_citations_in_answer += 1
                elif LEVEL >= 2:
                    errors.append({"code": "cited_version_not_active", "answer_id": aid, "claim_id": cid, "doc_id": doc_id})
                evidence_id = cite.get("evidence_id")
                rec = records.get(str(evidence_id))
                if not rec:
                    errors.append({"code": "evidence_id_not_in_index", "answer_id": aid, "claim_id": cid, "evidence_id": evidence_id})
                else:
                    if rec.get("doc_id") != doc_id or rec.get("locator") != cite.get("locator") or rec.get("text") != cite.get("quote"):
                        errors.append({"code": "evidence_id_payload_mismatch", "answer_id": aid, "claim_id": cid, "evidence_id": evidence_id})
                unit = next((u for u in doc.get("units", []) if u.get("locator") == cite.get("locator")), None)
                if unit is None:
                    errors.append({"code": "locator_not_found", "answer_id": aid, "claim_id": cid, "doc_id": doc_id, "locator": cite.get("locator")})
                elif cite.get("quote") != unit.get("text"):
                    errors.append({"code": "quote_not_exact_at_locator", "answer_id": aid, "claim_id": cid, "doc_id": doc_id, "locator": cite.get("locator")})
                if cite.get("quote") not in str(claim.get("text", "")):
                    errors.append({"code": "claim_text_does_not_contain_linked_quote", "answer_id": aid, "claim_id": cid})
                if cite.get("answer_id") != aid or cite.get("claim_id") != cid:
                    errors.append({"code": "citation_parent_mismatch", "answer_id": aid, "claim_id": cid})
        if status == "answered" and historical_citations_in_answer and not active_citations_in_answer:
            errors.append({"code": "historical_baseline_without_current_counterpart", "answer_id": aid})
        for i, claim in enumerate(claims):
            for cite in claim.get("citations", []):
                if i == 0:
                    pass
    # Top-level evidence must be the exact flattened citation ledger.
    flattened: list[dict[str, Any]] = []
    for ans in result.get("answers", []):
        for claim in ans.get("claims", []):
            flattened.extend(claim.get("citations", []))
    if result.get("evidence") is not None and canon(result["evidence"]) != canon(flattened):
        errors.append({"code": "top_level_evidence_not_flattened_claims"})
    checks += 1
    return {
        "status": "failed" if errors else "verified", "scope": "claim_citation",
        "method": "exact_locator_quote_hash_and_version_check",
        "semantic_entailment": "not_claimed",
        "checked_at": now(), "claims_checked": total_claims, "citations_checked": total_citations,
        "checks": checks, "errors": errors,
    }


def verify_result_file(result_path: Path, work: Path | None = None) -> dict[str, Any]:
    result_path = Path(result_path)
    result = read_json(result_path)
    work = Path(work) if work else Path(result.get("work_dir", "."))
    report = verify_result_obj(result, work)
    report["result_path"] = str(result_path)
    atomic_write_json(result_path.parent / "verification.json", report)
    return report


def _write_handoff(output: Path, result: dict[str, Any]) -> None:
    lines = [
        "# 科研知识库问答交接单", "",
        f"- 案例：`{result.get('case_id')}`",
        f"- 运行状态：`{result.get('status')}`",
        f"- Skill/版本级别：`{RELEASE}` / `{LEVEL}`",
        f"- 总目录：{len(result.get('documents', []))} 份候选；可读 {sum(1 for d in result.get('documents', []) if d.get('access') == 'allowed')} 份；"
        f"未读取/缺失 {sum(1 for d in result.get('documents', []) if d.get('access') != 'allowed')} 份。",
        f"- 问答：完成 {sum(1 for a in result.get('answers', []) if a.get('status') == 'answered')}；冲突拒答 "
        f"{sum(1 for a in result.get('answers', []) if a.get('status') == 'conflict')}；证据不足 "
        f"{sum(1 for a in result.get('answers', []) if a.get('status') == 'unanswerable')}。",
        "", "## 交付前必须逐问复审（不能省略）", "",
        "本文件中的自动回答只是待复核草稿。Agent 必须对每个问题先用 "
        "`/skills/weekly-skill/scripts/kbctl.py context --work /app/work --evidence-id <证据ID>` "
        "阅读命中原句的前后文（或获准读取的原文上下文），逐问确认后再交付：",
        "- 关键词命中不等于回答；若原句只重复题面词汇、没有具体数值/编号或单位，不得把它当最终答案。",
        "- 数值题必须逐字核对原句中的数值、单位、条件、否定与版本；从原句直接作答，单位不得省略或改写。",
        "- 上下文不足或上下文与问法不一致时，改写为 `unanswerable`/`conflict` 或标 `partial` 并说明缺什么。",
        "- 最终结果保留 `review.required=true` 的逐问检查；确认每个 answer 都已复审后才能宣称交付。",
        "", "## 结果速览", "",
    ]
    for ans in result.get("answers", []):
        lines.append(f"### {ans['id']} · {ans['status']} · 置信 {ans['confidence']}")
        lines.append("")
        lines.append(ans["answer"])
        lines.append("")
        if ans.get("citations"):
            lines.append("| 引文 | 文件 | 版本/状态 | 定位 |")
            lines.append("|---|---|---|---|")
            for c in ans["citations"]:
                lines.append(f"| {c['claim_id']} | `{c['relative_path']}` | {c['version']} / {c['effective_status']} | `{c['locator']}` |")
        lines.append("")
    lines.extend([
        "## 复核入口", "",
        "- `result.json`：完整结构化结果、逐论断引文、操作与不确定性。",
        "- `inventory.json`：权限前置盘点与跳过原因；受限文件未读取。",
        "- `catalog.json`：可交接元数据、哈希、版本/别名关系与重复组。",
        "- `evidence.jsonl`：逐引文台账。",
        "- `verification.json`：机器核验报告；仅证明定位/哈希/版本一致性，不宣称语义蕴含证明。",
        "- `operations.jsonl`：操作事件及哈希链。",
        "- 索引位于 `work/index`；核验可重新运行 `verify`，故障时可运行 `check-index` / `recover-index`。",
        "", "## 边界", "",
        "- 扫描 PDF、加密文件、缺失文件和权限不足均不会被猜读；查看 `inventory.json` 和 `uncertainty`。",
        "- 引文是抽取文本中的原句；不将文本抽取误称为原始版式或图像级 OCR。",
    ])
    atomic_write_text(output / "handoff.md", "\n".join(lines) + "\n")


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    text = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
    atomic_write_text(path, text)


def run_pipeline(case_path: Path, task_path: Path | None, work: Path, output: Path,
                 input_root: Path | None = None, quiet: bool = False) -> dict[str, Any]:
    case_path = Path(case_path).resolve()
    work = Path(work).resolve()
    output = Path(output).resolve()
    if not case_path.is_file():
        raise FileNotFoundError(f"case file missing: {case_path}")
    case = read_json(case_path)
    if not isinstance(case, dict):
        raise ValueError("case.json root must be an object")
    task_path = Path(task_path).resolve() if task_path else None
    if task_path is not None and not task_path.is_file():
        task_path = None
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    ensure_safe_write(work / "index", work)
    ensure_safe_write(output / "result.json", output)
    # Each invocation has its own coherent operation ledger.  Re-running in the
    # same work directory performs a full deterministic rebuild.
    log_path = work / "operations.jsonl"
    if log_path.exists():
        log_path.unlink()
    events: list[dict[str, Any]] = []
    case_snapshot_path = work / "case.snapshot.json"
    atomic_write_json(case_snapshot_path, case)
    if task_path is not None:
        atomic_write_text(work / "task.snapshot.md", task_path.read_text(encoding="utf-8", errors="replace"))
    plan = infer_case_plan(case)
    recovery_report: dict[str, Any] | None = None
    recovery_operations: list[dict[str, Any]] = []
    existing_index = (work / "index" / "index.json").is_file() or (work / "index" / "manifest.json").is_file()
    # v08: execute explicit recovery workorder operations.  The check occurs on
    # the prior state, so a corrupt index is actually observed and quarantined.
    if LEVEL >= 8 and plan["recovery_jobs"] and existing_index:
        try:
            precheck = check_index(work, case_path, task_path)
            recovery_report = recover_index(case_path, work, case=case, mode="auto",
                                            prior_check=precheck, task_path=task_path)
            catalog = prepare_catalog(case, case_path, task_path)
            index = recovery_report["index"]
        except Exception as exc:
            recovery_report = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
            catalog = prepare_catalog(case, case_path, task_path)
            index = build_index_data(catalog, case)
            write_index(work, index)
    else:
        catalog = prepare_catalog(case, case_path, task_path)
        index = build_index_data(catalog, case)
        write_index(work, index)
        if LEVEL >= 8 and plan["recovery_jobs"]:
            recovery_report = {"status": "no_prior_index_at_run_start", "action": "built_fresh_index",
                               "note": "没有可恢复的旧索引；已构建并核验新索引，未伪造损坏。"}
    manifest = read_json(work / "index" / "manifest.json")
    manifest["case_path"] = str(case_path)
    manifest["task_path"] = str(task_path) if task_path else None
    manifest["work_dir"] = str(work)
    atomic_write_json(work / "index" / "manifest.json", manifest)
    if recovery_report and "index" in recovery_report:
        recovery_report = {k: v for k, v in recovery_report.items() if k != "index"}
    if recovery_report:
        recovery_operations.append({"id": "recovery", "kind": "recover_index", "report": recovery_report})
    docs = catalog["documents"]
    docs_public = [_doc_public_from_internal(d) for d in docs]
    versions_public = {k: v for k, v in catalog["versions"].items() if k != "alias_map"}
    glossary = glossary_from_index(index)
    append_log(work, events, "inventory_preflight", {
        "candidates": len(docs), "readable": sum(1 for d in docs if d.get("access") == "allowed"),
        "not_read": [{"doc_id": d["doc_id"], "reason": d.get("skip_reason")} for d in docs if d.get("access") != "allowed"],
    })
    append_log(work, events, "index_built", {"content_sha256": index["content_sha256"],
                                             "records": len(index["records"]), "documents": len(index["documents"])})
    if recovery_report:
        append_log(work, events, "recover_index", {"status": recovery_report.get("status"),
                                                   "mode": recovery_report.get("mode")},
                   status="ok" if recovery_report.get("status") not in {"failed", "error"} else "error")
    # Search tasks
    searches_out: list[dict[str, Any]] = []
    for req in plan["searches"]:
        include_inactive = bool(req.get("_raw").get("include_inactive")) if isinstance(req.get("_raw"), dict) else False
        result = search_index(index, req["text"], glossary, include_inactive=include_inactive and LEVEL >= 2, top_k=20)
        hits = [_public_hit(h, i) for i, h in enumerate(result["hits"], 1)]
        searches_out.append({
            "id": req["id"], "query": req["text"], "status": "ok" if hits else "no_hits",
            "expanded_terms": result["expanded_terms"], "bridges": result["bridges"],
            "excluded_inactive_evidence": result.get("excluded_inactive", 0),
            "alias_matches": result.get("alias_matches", []),
            "alias_target_doc_ids": result.get("alias_target_doc_ids", []),
            "hits": hits,
        })
        append_log(work, events, "search", {"id": req["id"], "hits": len(hits),
                                            "excluded_inactive": result.get("excluded_inactive", 0)})
    answers_out: list[dict[str, Any]] = []
    for question in plan["questions"]:
        ans = answer_question(question, index, case, docs, glossary)
        answers_out.append(ans)
        append_log(work, events, "answer", {"id": ans["id"], "status": ans["status"],
                                            "claims": len(ans["claims"]), "confidence": ans["confidence"]})
    review_packets = build_review_packets(answers_out, index, docs, glossary)
    flattened: list[dict[str, Any]] = []
    for ans in answers_out:
        for claim in ans["claims"]:
            flattened.extend(claim["citations"])
    extraction_failed = [d for d in docs if d.get("extraction_status") == "failed"]
    missing = [d for d in docs if d.get("exists") is False]
    uncertain_items: list[dict[str, Any]] = []
    for ans in answers_out:
        uncertain_items.append({"scope": "answer", "answer_id": ans["id"], **ans["uncertainty"]})
    for doc in docs:
        if doc.get("access") != "allowed":
            uncertain_items.append({
                "scope": "document", "doc_id": doc["doc_id"],
                "relative_path": doc.get("relative_path"), "access": doc.get("access"),
                "level": "medium" if doc.get("access") == "denied" else "high",
                "code": doc.get("skip_reason") or "not_readable",
                "message": "权限/可读性预检未通过，未打开文件内容。",
            })
        elif doc.get("extraction_status") == "failed":
            uncertain_items.append({
                "scope": "document", "doc_id": doc["doc_id"], "relative_path": doc.get("relative_path"),
                "level": "high", "code": "extraction_failed",
                "message": (doc.get("extraction") or {}).get("error") or "提取失败",
            })
    conflicts_out = build_conflict_log(answers_out)
    recovery_log_out = build_recovery_log(recovery_operations)
    status = "partial" if (extraction_failed or missing) else "completed"
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "case_id": _case_id(case, case_path),
        "status": status,
        "skill_version": RELEASE,
        "profile": {"release": RELEASE, "level": LEVEL, "generated_by": "build/generator.py"},
        "run_at": now(),
        "work_dir": str(work),
        "output_dir": str(output),
        "input_paths": {"case": str(case_path), "task": str(task_path) if task_path else None},
        "documents": docs_public,
        "inventory": {
            "principal": catalog["inventory"]["principal"],
            "discovered": catalog["inventory"]["discovered_count"],
            "readable": sum(1 for d in docs if d.get("access") == "allowed"),
            "denied": sum(1 for d in docs if d.get("access") == "denied"),
            "missing": len(missing),
            "extraction_failed": len(extraction_failed),
            "documents": docs_public,
        },
        "versions": versions_public,
        "index": {
            "path": str(work / "index" / "index.json"),
            "sqlite_path": str(work / "index" / "kb.sqlite3") if LEVEL >= 5 else None,
            "manifest_path": str(work / "index" / "manifest.json"),
            "content_sha256": manifest.get("content_sha256"),
            "index_file_sha256": manifest.get("index_file_sha256"),
            "sqlite_file_sha256": manifest.get("sqlite_file_sha256"),
            "record_count": manifest.get("record_count"),
        },
        "searches": searches_out,
        "answers": answers_out,
        "evidence": flattened,
        "review_packets": review_packets,
        "conflicts": conflicts_out,
        "recovery_log": recovery_log_out,
        "recovery": {"operations": recovery_operations, "report": recovery_report},
        "uncertainty": {"items": uncertain_items, "summary": {
            "high": sum(1 for x in uncertain_items if x.get("level") == "high"),
            "medium": sum(1 for x in uncertain_items if x.get("level") == "medium"),
            "low": sum(1 for x in uncertain_items if x.get("level") == "low"),
        }},
        "changes": [{"type": "read_only_ingest", "target": str(case_path), "input_mutated": False,
                     "note": "原始输入未修改；生成物仅写入 work_dir 与 output_dir。",
                     "output_contract": _output_contract_fields(case)}],
        "limits": [
            "本工具供离线运行，不访问网络。",
            "机械核验证明引文逐字、定位、哈希与版本一致性，不证明自然语言语义蕴含。",
            "PDF 依赖本机 pdftotext 文本层；扫描件无文本时明确失败，不伪称 OCR。",
            "DOCX/XLSX 由标准库 OOXML 读取；不保证宏、批注、隐藏修订的语义还原。",
        ],
        "operations": [],
        "verification": {"status": "pending"},
    }
    if task_path is not None:
        result["task_path"] = str(task_path)
    # Keep canonical auxiliary payloads before contract fields are materialized
    # at the top level.  A contract is allowed to name "inventory" as an array;
    # in that case result.json["inventory"] is the array, while the detailed
    # inventory.json deliverable must remain the canonical object.
    canonical_inventory = result["inventory"]
    canonical_recovery = result["recovery"]
    # Output-contract adaptation is available in every release: real standard
    # fields are materialized as arrays/objects with declared-type validation,
    # and unmapped names remain null + partial rather than being invented.
    result["contract_audit"] = adapt_contract(case, result)
    contract_validation = validate_contract_result(case, result)
    result["contract_audit"]["validation"] = contract_validation
    if result["contract_audit"].get("unmapped_fields") or not contract_validation["valid"]:
        result["status"] = "partial"
        uncertain_items.append({
            "scope": "output_contract", "level": "high", "code": "contract_not_fully_satisfied",
            "message": "输出契约未能由真实结果完整映射、补齐并通过字段/类型检查；未满足项已留痕，未伪造值。",
            "unmapped_fields": [x["field"] for x in result["contract_audit"]["unmapped_fields"]],
            "validation_errors": contract_validation["errors"],
        })
        result["uncertainty"]["items"] = uncertain_items
        result["uncertainty"]["summary"]["high"] = sum(1 for x in uncertain_items if x.get("level") == "high")
    # Persist v01/v02 document manifests before verification.
    atomic_write_json(output / "inventory.json", canonical_inventory)
    atomic_write_json(work / "inventory.snapshot.json", canonical_inventory)
    atomic_write_json(output / "catalog.json", {
        "schema": "kb-catalog/v1", "case_id": result["case_id"], "documents": docs_public,
        "versions": versions_public, "generated_at": result["run_at"],
    })
    atomic_write_json(output / "answers.json", {"answers": answers_out, "evidence": flattened})
    atomic_write_json(output / "review_worklist.json", _compact_worklist(review_packets))
    atomic_write_json(work / "review_worklist.json", _compact_worklist(review_packets))
    atomic_write_json(output / "searches.json", {"searches": searches_out})
    _write_jsonl(output / "evidence.jsonl", flattened)
    # Verification: older levels provide structural manifest checks; v04+
    # additionally checks every claim citation against a fresh extraction.
    if LEVEL >= 4:
        result["verification"] = verify_result_obj(result, work)
        if result["verification"].get("status") == "failed":
            result["status"] = "partial"
    else:
        basic = check_manifest_basic(work)
        result["verification"] = {
            "status": "structural_passed" if not basic else "failed",
            "scope": "index_manifest_only", "checks": 1, "errors": [{"code": "index_integrity", "detail": e} for e in basic],
            "semantic_entailment": "not_claimed",
        }
        if basic:
            result["status"] = "partial"
    append_log(work, events, "verification", {"status": result["verification"].get("status"),
                                              "scope": result["verification"].get("scope")},
               status="ok" if result["verification"].get("status") in {"verified", "structural_passed"} else "error")
    result["operations"] = events
    _write_jsonl(output / "operations.jsonl", events)
    canonical_verification = result["verification"]
    atomic_write_json(output / "recovery.json", canonical_recovery)
    atomic_write_json(output / "contract_audit.json", result.get("contract_audit", {}))
    atomic_write_json(output / "conflicts.json", result.get("conflicts", []))
    atomic_write_json(output / "recovery_log.json", result.get("recovery_log", []))
    # Freeze uncertainty after verification/contract diagnostics.
    if result["verification"].get("status") == "failed":
        result["uncertainty"]["items"].append({
            "scope": "verification", "level": "high", "code": "mechanical_verification_failed",
            "message": "逐引文机械核验失败；结果标为 partial，不应提交为已验证答案。",
        })
        result["uncertainty"]["summary"]["high"] += 1
    atomic_write_json(output / "verification.json", canonical_verification)
    if LEVEL >= 9:
        result["evidence_graph"] = build_evidence_graph(result, glossary)
        atomic_write_json(output / "evidence_graph.json", result["evidence_graph"])
    # v10 core fingerprint is deterministic with respect to source bytes,
    # resolved statuses, query results and answer claims (not timestamps/paths).
    result["core_digest"] = compute_core_digest(result)
    atomic_write_json(output / "result.json", result)
    # Copy the canonical index manifest for handoff; the index itself stays in
    # the writable work area and can be independently rebuilt.
    atomic_write_json(output / "index_manifest.json", read_json(work / "index" / "manifest.json"))
    _write_handoff(output, result)
    # Delivery readback: parse every text/first-line mention from disk and
    # compare key facts; this is run even before v04's deep verifier exists.
    readback_errors = readback_outputs(output, result)
    if readback_errors:
        result["status"] = "partial"
        result["readback_verification"] = {"status": "failed", "errors": readback_errors}
        atomic_write_json(output / "result.json", result)
    else:
        result["readback_verification"] = {
            "status": "passed", "checked_at": now(),
            "files": ["result.json", "inventory.json", "catalog.json", "answers.json",
                      "searches.json", "evidence.jsonl", "verification.json", "operations.jsonl",
                      "index_manifest.json", "contract_audit.json", "conflicts.json",
                      "recovery_log.json", "review_worklist.json", "handoff.md"],
        }
        atomic_write_json(output / "result.json", result)
    if not quiet:
        print(json.dumps({"status": result["status"], "case_id": result["case_id"],
                          "answers": [{"id": a["id"], "status": a["status"]} for a in answers_out],
                          "verification": result["verification"].get("status"),
                          "output": str(output / "result.json")}, ensure_ascii=False))
    return result


def check_index(work: Path, case_path: Path | None = None, task_path: Path | None = None) -> dict[str, Any]:
    """Deep integrity/drift check for the JSON+SQLite index."""
    work = Path(work)
    errors = check_manifest_basic(work)
    report: dict[str, Any] = {"valid": not errors, "errors": errors, "drift": {}, "checked_at": now()}
    idx_dir = work / "index"
    manifest_for_check: dict[str, Any] = {}
    try:
        if (idx_dir / "manifest.json").is_file():
            manifest_for_check = read_json(idx_dir / "manifest.json")
    except Exception:
        manifest_for_check = {}
    index: dict[str, Any] | None = None
    try:
        index = read_json(idx_dir / "index.json")
    except Exception as exc:
        report["errors"].append(f"index_unreadable:{type(exc).__name__}")
    if index is not None:
        snapshot_path = work / "case.snapshot.json"
        if not case_path and snapshot_path.is_file():
            try:
                case_path = Path(manifest_for_check.get("case_path") or snapshot_path)
            except Exception:
                case_path = snapshot_path
        if task_path is None and case_path:
            sibling_task = Path(case_path).parent / "task.md"
            if sibling_task.is_file():
                task_path = sibling_task
        if task_path is None and manifest_for_check.get("task_path"):
            task_path = Path(manifest_for_check["task_path"])
        if case_path and Path(case_path).is_file():
            try:
                case = read_json(Path(case_path))
                # An explicitly supplied case (or one recovered from the
                # persisted manifest above) is the comparison base; otherwise a
                # moved/copied corpus would be compared against the old root.
                fresh = prepare_catalog(case, Path(case_path), Path(task_path) if task_path else None)
                old_docs = {d["doc_id"]: d for d in index.get("documents", [])}
                fresh_docs = {d["doc_id"]: d for d in fresh["documents"] if d.get("access") == "allowed"}
                old_allowed_ids = {d["doc_id"] for d in index.get("documents", [])}
                missing_docs = sorted(old_allowed_ids - set(fresh_docs))
                new_docs = sorted(set(fresh_docs) - old_allowed_ids)
                changed_docs: list[dict[str, Any]] = []
                status_changed: list[dict[str, Any]] = []
                for did in sorted(old_allowed_ids & set(fresh_docs)):
                    old, cur = old_docs[did], fresh_docs[did]
                    if old.get("sha256") != cur.get("sha256"):
                        changed_docs.append({"doc_id": did, "old_sha256": old.get("sha256"), "new_sha256": cur.get("sha256")})
                    if old.get("effective_status") != cur.get("effective_status"):
                        status_changed.append({"doc_id": did, "old_status": old.get("effective_status"), "new_status": cur.get("effective_status")})
                drift = {"missing_or_unreadable_docs": missing_docs, "changed_docs": changed_docs,
                         "new_docs": new_docs, "status_changed": status_changed}
                report["drift"] = drift
                if any(drift.values()):
                    report["valid"] = False
                    report["errors"].append("source_drift_detected")
            except Exception as exc:
                report["valid"] = False
                report["errors"].append(f"source_comparison_failed:{type(exc).__name__}: {exc}")
        # Read-only integrity read of the SQLite cache even for older work dirs.
        sqlite_path = idx_dir / "kb.sqlite3"
        if sqlite_path.is_file():
            try:
                con = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True)
                try:
                    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
                    report["sqlite_integrity"] = integrity
                    if integrity != "ok":
                        report["valid"] = False
                        if "sqlite_integrity_check_failed" not in report["errors"]:
                            report["errors"].append("sqlite_integrity_check_failed")
                finally:
                    con.close()
            except Exception as exc:
                report["valid"] = False
                report["sqlite_integrity"] = f"unreadable: {type(exc).__name__}"
        report["valid"] = report["valid"] and not report["errors"]
    return report


def _quarantine_index(work: Path, suffix: str = "corrupt") -> str | None:
    idx_dir = work / "index"
    if not idx_dir.exists():
        return None
    target = work / "quarantine" / f"index-{suffix}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    ensure_safe_write(target, work)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(idx_dir), str(target))
    return str(target)


def recover_index(case_path: Path, work: Path, case: dict[str, Any] | None = None,
                  mode: str = "auto", prior_check: dict[str, Any] | None = None,
                  task_path: Path | None = None) -> dict[str, Any]:
    """Quarantine a broken index and atomically rebuild from source workorder."""
    case_path = Path(case_path).resolve()
    work = Path(work).resolve()
    case = case if case is not None else read_json(case_path)
    idx_dir = work / "index"
    old_manifest: dict[str, Any] = {}
    try:
        if (idx_dir / "manifest.json").is_file():
            old_manifest = read_json(idx_dir / "manifest.json")
    except Exception:
        old_manifest = {}
    if task_path is None:
        sibling_task = case_path.parent / "task.md"
        if sibling_task.is_file():
            task_path = sibling_task
    if task_path is None and old_manifest.get("task_path"):
        task_path = Path(old_manifest["task_path"])
    task_path = Path(task_path).resolve() if task_path else None
    check = prior_check if prior_check is not None else check_index(work, case_path, task_path)
    old_index: dict[str, Any] | None = None
    try:
        old_index = read_json(idx_dir / "index.json")
    except Exception:
        old_index = None
    mode_n = norm(mode)
    if mode_n in {"auto", "check"} and check.get("valid") and not prior_check:
        if check.get("valid"):
            return {"status": "healthy_no_repair_needed", "mode": mode_n, "quarantined": None,
                    "errors_before": [], "index": state_index_snapshot(work)}
    if mode_n not in {"auto", "full", "incremental"}:
        mode_n = "auto"
    # In auto mode, reuse valid old records if the JSON itself is readable.
    incremental = mode_n == "incremental" or (mode_n == "auto" and old_index is not None and not check.get("errors"))
    quarantined = None
    if idx_dir.exists() and (not check.get("valid") or mode_n == "full" or not check.get("errors") == []):
        quarantined = _quarantine_index(work, "corrupt" if not check.get("valid") else "replaced")
    case_snapshot = work / "case.snapshot.json"
    if not case_snapshot.is_file():
        atomic_write_json(case_snapshot, case)
    base_case_path = case_path
    if not Path(base_case_path).is_file():
        base_case_path = case_snapshot
    try:
        catalog = prepare_catalog(case, base_case_path, task_path, reuse_index=old_index, incremental=incremental)
        index = build_index_data(catalog, case)
        manifest = write_index(work, index)
        manifest["case_path"] = str(case_path)
        manifest["task_path"] = str(task_path) if task_path else old_manifest.get("task_path")
        manifest["work_dir"] = str(work)
        atomic_write_json(idx_dir / "manifest.json", manifest)
        after = check_index(work, case_path, task_path)
        # Rebuild changed the work index by design; only an integrity failure
        # here is a recovery failure.
        integrity_failed = bool(after.get("errors")) and any(
            e in {"index_missing", "manifest_missing", "index_json_unreadable", "sqlite_missing",
                  "sqlite_integrity_check_failed", "sqlite_file_sha256_mismatch", "sqlite_unreadable"}
            or e.startswith("sqlite_unreadable") or e.startswith("index_json_unreadable")
            for e in after.get("errors", [])
        )
        status = "failed" if integrity_failed else ("recovered" if not check.get("valid") or quarantined else "rebuilt")
        return {"status": status, "mode": mode_n, "quarantined": quarantined,
                "errors_before": check.get("errors", []), "drift_before": check.get("drift", {}),
                "reused_docs": catalog.get("reused_docs", 0), "after_check": after, "index": index}
    except Exception as exc:
        return {"status": "failed", "mode": mode_n, "quarantined": quarantined,
                "errors_before": check.get("errors", []), "error": f"{type(exc).__name__}: {exc}"}


def state_index_snapshot(work: Path) -> dict[str, Any]:
    try:
        index, _ = load_work_index(work)
        return index
    except Exception:
        return {}


def readback_outputs(output: Path, result: dict[str, Any]) -> list[str]:
    """Read generated artifacts back from disk and compare core records."""
    output = Path(output)
    errors: list[str] = []
    recommended = ["result.json", "inventory.json", "catalog.json", "answers.json", "searches.json",
                   "evidence.jsonl", "verification.json", "operations.jsonl", "index_manifest.json", "handoff.md"]
    recommended.extend(["contract_audit.json", "conflicts.json", "recovery_log.json", "review_worklist.json"])
    for name in recommended:
        path = output / name
        if not path.is_file():
            errors.append(f"missing:{name}")
            continue
        if path.is_symlink():
            errors.append(f"unexpected_symlink:{name}")
    try:
        disk = read_json(output / "result.json")
        if disk.get("case_id") != result.get("case_id"):
            errors.append("readback_case_id_mismatch")
        if len(disk.get("answers", [])) != len(result.get("answers", [])):
            errors.append("readback_answer_count_mismatch")
        if [a.get("id") for a in disk.get("answers", [])] != [a.get("id") for a in result.get("answers", [])]:
            errors.append("readback_answer_ids_mismatch")
        if [c.get("quote") for c in disk.get("evidence", [])] != [c.get("quote") for c in result.get("evidence", [])]:
            errors.append("readback_evidence_quotes_mismatch")
        inv = read_json(output / "inventory.json")
        if len(inv.get("documents", [])) != len(result.get("documents", [])):
            errors.append("readback_inventory_count_mismatch")
        catalog = read_json(output / "catalog.json")
        if len(catalog.get("documents", [])) != len(result.get("documents", [])):
            errors.append("readback_catalog_count_mismatch")
        manifest = read_json(output / "index_manifest.json")
        if manifest.get("content_sha256") != result.get("index", {}).get("content_sha256"):
            errors.append("readback_index_manifest_mismatch")
        if not isinstance(disk.get("conflicts"), list) or read_json(output / "conflicts.json") != disk.get("conflicts"):
            errors.append("readback_conflicts_mismatch")
        if not isinstance(disk.get("recovery_log"), list) or read_json(output / "recovery_log.json") != disk.get("recovery_log"):
            errors.append("readback_recovery_log_mismatch")
        worklist = read_json(output / "review_worklist.json")
        if worklist.get("packets") != disk.get("review_packets"):
            errors.append("readback_review_worklist_mismatch")
        evidence_rows = []
        with (output / "evidence.jsonl").open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    evidence_rows.append(json.loads(line))
        if len(evidence_rows) != len(result.get("evidence", [])):
            errors.append("readback_evidence_jsonl_count_mismatch")
        event_rows = []
        with (output / "operations.jsonl").open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event_rows.append(json.loads(line))
        if len(event_rows) != len(result.get("operations", [])):
            errors.append("readback_operations_count_mismatch")
        handoff = (output / "handoff.md").read_text(encoding="utf-8")
        if result.get("case_id") and str(result["case_id"]) not in handoff:
            errors.append("readback_handoff_case_missing")
        if LEVEL >= 10:
            chain = verify_operation_chain(output / "operations.jsonl")
            if not chain.get("valid"):
                errors.append("readback_operation_chain_invalid")
    except Exception as exc:
        errors.append(f"readback_exception:{type(exc).__name__}: {exc}")
    return errors


def compute_core_digest(result: dict[str, Any]) -> str:
    """Path/timestamp-independent digest of sources, resolution, retrieval and claims."""
    docs = []
    for d in sorted(result.get("documents", []), key=lambda x: str(x.get("doc_id"))):
        docs.append({k: d.get(k) for k in (
            "doc_id", "relative_path", "access", "skip_reason", "sha256", "version",
            "effective_status", "duplicate_of", "units_count", "extraction_status",
        )})
    versions = result.get("versions", {})
    version_core = {
        "groups": versions.get("groups"),
        "aliases": versions.get("aliases"),
        "supersedes": versions.get("supersedes"),
    }
    searches = []
    for s in result.get("searches", []):
        searches.append({
            "id": s.get("id"), "query": s.get("query"), "expanded_terms": s.get("expanded_terms"),
            "hits": [{k: h.get(k) for k in (
                "evidence_id", "doc_id", "locator", "quote", "sha256", "effective_status",
                "score", "match_mode", "matched_aliases",
            )} for h in s.get("hits", [])],
        })
    answers = []
    for a in result.get("answers", []):
        answers.append({
            "id": a.get("id"), "question": a.get("question"), "status": a.get("status"),
            "answer": a.get("answer"), "confidence": a.get("confidence"),
            "claims": [{
                "id": c.get("id"), "text": c.get("text"), "role": c.get("role"),
                "citations": [{k: ci.get(k) for k in (
                    "evidence_id", "doc_id", "locator", "quote", "sha256", "effective_status",
                    "version", "relative_path",
                )} for ci in c.get("citations", [])],
            } for c in a.get("claims", [])],
            "uncertainty": {"level": a.get("uncertainty", {}).get("level"),
                            "codes": a.get("uncertainty", {}).get("codes")},
        })
    return digest_obj({
        "case_id": result.get("case_id"), "documents": docs, "versions": version_core,
        "index_content_sha256": result.get("index", {}).get("content_sha256"),
        "searches": searches, "answers": answers,
    })


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._\-\u3400-\u9fff]+", "_", name).strip("._")
    return cleaned[:120] or "document"


def plan_organize(work: Path, output_path: Path | None = None) -> dict[str, Any]:
    work = Path(work).resolve()
    index, manifest = load_work_index(work)
    if check_manifest_basic(work):
        raise ValueError("index_invalid_run_check_or_recover_first")
    items: list[dict[str, Any]] = []
    for doc in sorted(index.get("documents", []), key=lambda d: d["doc_id"]):
        if doc.get("extraction_status") == "failed":
            continue
        ext = Path(doc.get("relative_path", "")).suffix.lower()
        status = doc.get("effective_status") or "active"
        if doc.get("is_governance"):
            category = "governance"
        elif ext == ".pdf":
            category = "papers"
        elif ext == ".docx":
            category = "reports"
        elif ext in {".csv", ".tsv", ".xlsx", ".json", ".jsonl"}:
            category = "data"
        elif status == "active":
            category = "current"
        elif status == "superseded":
            category = "history"
        elif status == "draft":
            category = "drafts"
        else:
            category = "other"
        dest_name = _safe_name(doc["doc_id"] + "__" + Path(doc.get("relative_path", "file")).name)
        if doc.get("duplicate_of"):
            dest_rel = f"duplicates/{_safe_name(str(doc['duplicate_of']))}/{dest_name}"
        else:
            dest_rel = f"{category}/{dest_name}"
        items.append({
            "doc_id": doc["doc_id"], "source_path": doc["source_path"],
            "relative_path": doc.get("relative_path"), "sha256": doc.get("sha256"),
            "effective_status": status, "destination_rel": dest_rel,
            "duplicate_of": doc.get("duplicate_of"), "category": dest_rel.split("/", 1)[0],
        })
    excluded = [{"doc_id": d["doc_id"], "relative_path": d.get("relative_path"),
                 "reason": d.get("skip_reason") or "not_readable", "content_copied": False}
                for d in load_public_inventory(work) if d.get("access") != "allowed"]
    txid = "org-" + digest_obj([{"doc_id": x["doc_id"], "sha256": x["sha256"], "destination_rel": x["destination_rel"]} for x in items])[:12]
    tx_root = work / "organized" / txid
    for item in items:
        item["destination"] = str(tx_root / item["destination_rel"])
    plan = {
        "schema": "kb-organize-plan/v1", "version": RELEASE, "txid": txid,
        "status": "planned", "work_dir": str(work), "destination_root": str(tx_root),
        "source_mutated": False, "layout_policy": {
            "governance": "governance", "pdf": "papers", "docx": "reports", "data": "data",
            "active": "current", "superseded": "history", "draft": "drafts",
            "duplicates": "duplicates/<primary_doc_id>", "collision_avoidance": "doc_id + '__' + filename",
        },
        "files": items, "excluded": excluded,
        "total_bytes": sum(Path(x["source_path"]).stat().st_size for x in items),
        "generated_at": now(),
    }
    plan["plan_content_sha256"] = digest_obj({k: v for k, v in plan.items() if k not in {"generated_at", "plan_content_sha256"}})
    if output_path is not None:
        atomic_write_json(Path(output_path), plan)
    else:
        atomic_write_json(work / "organize.plan.json", plan)
    return plan


def load_public_inventory(work: Path) -> list[dict[str, Any]]:
    path = Path(work) / "catalog.public.json"
    if path.is_file():
        return read_json(path).get("documents", [])
    # Base catalog.json is in output, not work; fall back to the index's view
    # (which deliberately omits denied documents).  Denied names are retained
    # in the inventory snapshot written by run when available.
    inv = Path(work) / "inventory.snapshot.json"
    if inv.is_file():
        return read_json(inv).get("documents", [])
    return []


def _readback_tx(tx_root: Path, files: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]], list[str]]:
    results: list[dict[str, Any]] = []
    errors: list[str] = []
    tx_real = Path(os.path.realpath(str(tx_root)))
    for item in files:
        rel = item["destination_rel"]
        target = tx_root / rel
        # All copy destinations must stay inside this transaction.
        try:
            inside = os.path.commonpath([os.path.realpath(str(target)), str(tx_real)]) == str(tx_real)
        except ValueError:
            inside = False
        if not inside:
            errors.append(f"destination_escapes_tx:{rel}")
            continue
        if target.is_symlink() or not target.is_file():
            errors.append(f"missing:{rel}")
            results.append({"destination_rel": rel, "expected_sha256": item["sha256"], "readback_sha256": None})
            continue
        actual = sha256_file(target)
        results.append({"destination_rel": rel, "expected_sha256": item["sha256"], "readback_sha256": actual})
        if actual != item["sha256"]:
            errors.append(f"hash_mismatch:{rel}")
    return not errors, results, errors


def _journal_path(work: Path, txid: str) -> Path:
    return Path(work) / "organized" / "journal" / f"{txid}.json"


def _write_journal(work: Path, journal: dict[str, Any]) -> None:
    path = _journal_path(work, journal["txid"])
    ensure_safe_write(path, work)
    atomic_write_json(path, journal)


def apply_organize(work: Path, plan_path: Path, fault_after: int | None = None) -> dict[str, Any]:
    work = Path(work).resolve()
    plan_path = Path(plan_path).resolve()
    plan = read_json(plan_path)
    if plan.get("schema") != "kb-organize-plan/v1":
        raise ValueError("unsupported_plan_schema")
    txid = str(plan.get("txid") or "")
    if not re.fullmatch(r"org-[0-9a-f]{12}", txid):
        raise ValueError("invalid_txid")
    tx_root = work / "organized" / txid
    ensure_safe_write(tx_root, work)
    journal_path = _journal_path(work, txid)
    journal: dict[str, Any] = read_json(journal_path) if journal_path.is_file() else {"txid": txid}
    files = plan.get("files", [])
    if not isinstance(files, list):
        raise ValueError("plan.files must be a list")
    # If a complete copy already exists, verify it instead of duplicating.
    if tx_root.is_dir():
        ok, readback, errors = _readback_tx(tx_root, files)
        if ok:
            journal.update({"state": "applied", "already_applied": True, "txid": txid,
                            "destination_root": str(tx_root), "readback": {"verified": True, "files": readback},
                            "plan_path": str(plan_path)})
            _write_journal(work, journal)
            return {"status": "already_applied", "transaction_id": txid, "destination_root": str(tx_root),
                    "readback": journal["readback"], "journal": str(journal_path)}
        raise RuntimeError("destination_exists_but_readback_failed:" + ",".join(errors))
    # Validate all sources before writing anything.
    for item in files:
        source = Path(item["source_path"])
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"source_missing_or_symlink:{item['doc_id']}")
        if sha256_file(source) != item.get("sha256"):
            raise ValueError(f"source_hash_changed:{item['doc_id']}")
        if Path(item["destination_rel"]).is_absolute() or ".." in Path(item["destination_rel"]).parts:
            raise ValueError(f"unsafe_destination:{item['destination_rel']}")
    # A copied plan must not smuggle new paths into another work area.
    if norm(plan.get("work_dir")) != norm(str(work)):
        raise ValueError("plan_work_dir_mismatch")
    journal = {
        "txid": txid, "state": "preparing", "plan_path": str(plan_path),
        "plan_file_sha256": sha256_file(plan_path), "destination_root": str(tx_root),
        "files": [{"doc_id": f["doc_id"], "destination_rel": f["destination_rel"], "sha256": f["sha256"]} for f in files],
        "started_at": now(), "errors": [],
    }
    _write_journal(work, journal)
    organized = work / "organized"
    organized.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".staging-{txid}-", dir=str(organized)))
    failure: str | None = None
    try:
        for idx, item in enumerate(files, 1):
            target = staging / item["destination_rel"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item["source_path"], target)
            if sha256_file(target) != item["sha256"]:
                raise RuntimeError(f"copy_hash_mismatch:{item['doc_id']}")
            if fault_after is not None and idx >= fault_after:
                raise RuntimeError("fault_injected_after_copy")
            if os.environ.get("KB_FAULT_INJECT") == "after_first_copy" and idx >= 1:
                raise RuntimeError("fault_injected_after_copy")
        journal["state"] = "applying"
        journal["staging_readback"] = {"verified": True, "files": len(files)}
        _write_journal(work, journal)
        if tx_root.exists():
            raise RuntimeError("destination_race")
        os.replace(staging, tx_root)
        ok, readback, errors = _readback_tx(tx_root, files)
        if not ok:
            raise RuntimeError("final_readback_failed:" + ",".join(errors))
        journal.update({"state": "applied", "applied_at": now(),
                        "readback": {"verified": True, "files": readback}})
        _write_journal(work, journal)
        return {"status": "applied", "transaction_id": txid, "destination_root": str(tx_root),
                "readback": journal["readback"], "journal": str(journal_path)}
    except Exception as exc:
        failure = f"{type(exc).__name__}: {exc}"
        # Only delete the staging directory and a transaction root that this
        # function itself created (never input or unvalidated paths).
        if staging.exists() and is_within(staging, organized):
            shutil.rmtree(staging, ignore_errors=True)
        if tx_root.exists() and is_within(tx_root, organized):
            shutil.rmtree(tx_root, ignore_errors=True)
        journal.update({"state": "rolled_back", "rolled_back_at": now(), "errors": [failure]})
        _write_journal(work, journal)
        return {"status": "failed", "transaction_id": txid, "destination_root": str(tx_root),
                "error": failure, "journal": str(journal_path), "rolled_back": True}


def rollback_organize(work: Path, txid: str) -> dict[str, Any]:
    work = Path(work).resolve()
    txid = str(txid)
    if not re.fullmatch(r"org-[0-9a-f]{12}", txid):
        raise ValueError("invalid_txid")
    journal_path = _journal_path(work, txid)
    if not journal_path.is_file():
        return {"status": "failed", "transaction_id": txid, "error": "journal_not_found"}
    journal = read_json(journal_path)
    if journal.get("state") == "rolled_back":
        return {"status": "already_rolled_back", "transaction_id": txid, "journal": str(journal_path)}
    tx_root = work / "organized" / txid
    removed: list[dict[str, Any]] = []
    if tx_root.exists():
        if tx_root.is_symlink() or not is_within(tx_root, work / "organized"):
            return {"status": "failed", "transaction_id": txid, "error": "unsafe_transaction_path"}
        for path in sorted(tx_root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                removed.append({"path": path.relative_to(tx_root).as_posix(), "sha256": sha256_file(path)})
        shutil.rmtree(tx_root)
        journal["state"] = "rolled_back"
    else:
        journal["state"] = "rolled_back"
    journal.update({"rolled_back_at": now(), "removed_files": removed,
                    "rollback_readback": {"destination_absent": not tx_root.exists()}})
    _write_journal(work, journal)
    return {"status": "rolled_back", "transaction_id": txid, "removed_files": len(removed),
            "destination_absent": not tx_root.exists(), "journal": str(journal_path)}


def recover_organize(work: Path) -> dict[str, Any]:
    work = Path(work).resolve()
    journal_dir = work / "organized" / "journal"
    recovered: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    if journal_dir.is_dir():
        for path in sorted(journal_dir.glob("org-*.json")):
            try:
                journal = read_json(path)
            except Exception as exc:
                failed.append({"path": str(path), "error": f"{type(exc).__name__}: {exc}"})
                continue
            if journal.get("state") in {"preparing", "applying"}:
                report = rollback_organize(work, journal["txid"])
                (recovered if report.get("status") == "rolled_back" else failed).append(report)
    return {"status": "failed" if failed else ("recovered" if recovered else "nothing_to_recover"),
            "recovered": recovered, "failed": failed, "checked_at": now()}


def build_evidence_graph(result: dict[str, Any], glossary: list[tuple[tuple[str, ...], tuple[str, ...]]] | None = None) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    edge_seen: set[str] = set()

    def add_edge(edge: dict[str, Any]) -> None:
        key = canon(edge)
        if key not in edge_seen:
            edge_seen.add(key)
            edges.append(edge)

    for doc in result.get("documents", []):
        if doc.get("access") != "allowed":
            continue
        nid = f"doc:{doc['doc_id']}"
        nodes[nid] = {
            "id": nid, "type": "document", "doc_id": doc["doc_id"], "label": doc.get("relative_path"),
            "title": doc.get("title"), "status": doc.get("effective_status"), "version": doc.get("version"),
            "sha256": doc.get("sha256"), "duplicate_of": doc.get("duplicate_of"),
        }
        if doc.get("duplicate_of"):
            add_edge({"type": "duplicate_of", "source": nid, "target": f"doc:{doc['duplicate_of']}",
                      "same_sha256": doc.get("sha256"), "label": "内容哈希相同的重复副本"})
    aliases = result.get("versions", {}).get("aliases", []) or []
    for idx, item in enumerate(aliases):
        alias = str(item.get("alias"))
        target = str(item.get("target_doc_id"))
        aid = "alias:" + digest_obj({"alias": alias, "target": target})[:12]
        nodes[aid] = {"id": aid, "type": "alias", "label": alias, "target_doc_id": target}
        add_edge({"type": "alias", "source": f"doc:{target}", "target": aid, "label": alias})
    for item in result.get("versions", {}).get("supersedes", []) or []:
        add_edge({"type": "supersedes", "source": f"doc:{item['new_doc_id']}", "target": f"doc:{item['old_doc_id']}",
                  "label": "行政说明/版本关系：新文件替代旧文件"})
    for ans in result.get("answers", []):
        for claim in ans.get("claims", []):
            cid = f"claim:{ans['id']}:{claim['id']}"
            nodes[cid] = {"id": cid, "type": "claim", "answer_id": ans["id"], "claim_id": claim["id"],
                          "role": claim.get("role"), "text": claim.get("text")}
            for cite in claim.get("citations", []):
                eid = f"evidence:{cite['evidence_id']}"
                nodes.setdefault(eid, {
                    "id": eid, "type": "evidence", "evidence_id": cite["evidence_id"],
                    "doc_id": cite["doc_id"], "locator": cite["locator"], "quote": cite["quote"],
                    "sha256": cite["sha256"],
                })
                add_edge({"type": "supports", "source": cid, "target": eid,
                          "answer_id": ans["id"], "claim_id": claim["id"]})
                add_edge({"type": "belongs_to", "source": eid, "target": f"doc:{cite['doc_id']}"})
        if ans.get("status") == "conflict":
            evidence_nodes = []
            for claim in ans.get("claims", []):
                for cite in claim.get("citations", []):
                    evidence_nodes.append(f"evidence:{cite['evidence_id']}")
            evidence_nodes = list(dict.fromkeys(evidence_nodes))
            for i in range(len(evidence_nodes)):
                for j in range(i + 1, len(evidence_nodes)):
                    add_edge({"type": "contradicts", "source": evidence_nodes[i], "target": evidence_nodes[j],
                              "answer_id": ans["id"], "label": "同一问题上的现行资料冲突"})
    type_counts: dict[str, int] = {}
    for node in nodes.values():
        type_counts[node["type"]] = type_counts.get(node["type"], 0) + 1
    edge_counts: dict[str, int] = {}
    for edge in edges:
        edge_counts[edge["type"]] = edge_counts.get(edge["type"], 0) + 1
    return {
        "schema": "kb-evidence-graph/v1", "generated_at": now(),
        "nodes": list(nodes.values()), "edges": edges,
        "stats": {"node_count": len(nodes), "edge_count": len(edges),
                  "node_types": type_counts, "edge_types": edge_counts},
    }


def _resolve_doc_for_diff(docs: list[dict[str, Any]], ref: str) -> tuple[dict[str, Any] | None, list[str]]:
    ref_norm = norm(ref)
    exact = []
    for doc in docs:
        if doc.get("access") != "allowed":
            continue
        candidates = {
            str(doc["doc_id"]), str(doc.get("relative_path")), Path(doc.get("relative_path", "")).name,
            Path(doc.get("relative_path", "")).stem, str(doc.get("title")),
        }
        candidates.update(str(a) for a in doc.get("aliases", []))
        if ref_norm in {norm(x) for x in candidates if x}:
            exact.append(doc)
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, [d["doc_id"] for d in exact]
    candidate = _find_refs(ref, [d for d in docs if d.get("access") == "allowed"])
    if len(candidate) == 1:
        return candidate[0], []
    return None, [d["doc_id"] for d in candidate] or ["not_found"]


def diff_documents(work: Path, left_ref: str, right_ref: str) -> dict[str, Any]:
    work = Path(work).resolve()
    snapshot, manifest, docs, _ = _load_case_context(work)
    left, left_matches = _resolve_doc_for_diff(docs, left_ref)
    right, right_matches = _resolve_doc_for_diff(docs, right_ref)
    errors: list[dict[str, Any]] = []
    if not left:
        errors.append({"side": "left", "code": "ambiguous_or_missing_document", "candidates": left_matches})
    if not right:
        errors.append({"side": "right", "code": "ambiguous_or_missing_document", "candidates": right_matches})
    if errors:
        return {"status": "error", "left_ref": left_ref, "right_ref": right_ref, "errors": errors}
    left_units = left.get("units", [])
    right_units = right.get("units", [])
    left_texts = [norm(u["text"]) for u in left_units]
    right_texts = [norm(u["text"]) for u in right_units]
    matcher = difflib.SequenceMatcher(a=left_texts, b=right_texts, autojunk=False)
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            for unit in right_units[j1:j2]:
                added.append({"locator": unit["locator"], "quote": unit["text"], "doc_id": right["doc_id"]})
        elif tag == "delete":
            for unit in left_units[i1:i2]:
                removed.append({"locator": unit["locator"], "quote": unit["text"], "doc_id": left["doc_id"]})
        elif tag == "replace":
            n = min(i2 - i1, j2 - j1)
            for k in range(n):
                lu, ru = left_units[i1 + k], right_units[j1 + k]
                changed.append({"left_locator": lu["locator"], "right_locator": ru["locator"],
                                "left_quote": lu["text"], "right_quote": ru["text"]})
            for unit in left_units[i1 + n:i2]:
                removed.append({"locator": unit["locator"], "quote": unit["text"], "doc_id": left["doc_id"]})
            for unit in right_units[j1 + n:j2]:
                added.append({"locator": unit["locator"], "quote": unit["text"], "doc_id": right["doc_id"]})
    return {
        "status": "ok", "checked_at": now(),
        "left": {"doc_id": left["doc_id"], "relative_path": left["relative_path"], "sha256": left.get("sha256"),
                 "version": left.get("version"), "effective_status": left.get("effective_status")},
        "right": {"doc_id": right["doc_id"], "relative_path": right["relative_path"], "sha256": right.get("sha256"),
                  "version": right.get("version"), "effective_status": right.get("effective_status")},
        "diff": {"added": added, "removed": removed, "changed": changed,
                 "counts": {"added": len(added), "removed": len(removed), "changed": len(changed)}},
        "method": "SequenceMatcher on normalized extracted evidence units; locators retained",
        "semantic_equivalence": "not_claimed",
    }


def audit_workspace(work: Path, output_path: Path | None = None, result_path: Path | None = None) -> dict[str, Any]:
    work = Path(work).resolve()
    index_report = check_index(work)
    chain = verify_operation_chain(work / "operations.jsonl")
    errors: list[str] = []
    if not index_report.get("valid"):
        errors.append("index_invalid")
    if not chain.get("valid"):
        errors.append("operation_chain_invalid")
    result_path = Path(result_path).resolve() if result_path is not None else work.parent / "output" / "result.json"
    claims: dict[str, Any] = {"status": "not_checked", "errors": []}
    digest_check: dict[str, Any] = {"status": "not_checked"}
    readback: dict[str, Any] = {"status": "not_checked"}
    leak_check: dict[str, Any] = {"status": "not_checked"}
    if result_path.is_file():
        result = read_json(result_path)
        claims = verify_result_obj(result, work)
        expected = compute_core_digest(result)
        digest_check = {"status": "matched" if result.get("core_digest") == expected else "mismatch",
                        "stored": result.get("core_digest"), "recomputed": expected}
        readback = {"status": "passed" if not readback_outputs(result_path.parent, result) else "failed"}
        allowed_ids = {d["doc_id"] for d in result.get("documents", []) if d.get("access") == "allowed"}
        denied_ids = {d["doc_id"] for d in result.get("documents", []) if d.get("access") != "allowed"}
        cited_ids = {c.get("doc_id") for c in result.get("evidence", [])}
        leak_check = {
            "status": "passed" if cited_ids <= allowed_ids and not (cited_ids & denied_ids) else "failed",
            "denied_documents_in_evidence": sorted(str(x) for x in (cited_ids & denied_ids)),
            "note": "结构检查确保被拒/缺失文档没有成为引文；受限正文未进入索引/清单。",
        }
        if claims.get("status") != "verified":
            errors.append("claim_verification_failed")
        if digest_check["status"] != "matched":
            errors.append("core_digest_mismatch")
        if readback["status"] == "failed":
            errors.append("readback_failed")
        if leak_check["status"] == "failed":
            errors.append("denied_document_cited")
        # Both deliverable and work log copies must retain the chain.
        out_chain = verify_operation_chain(result_path.parent / "operations.jsonl")
        if not out_chain.get("valid"):
            errors.append("output_operation_chain_invalid")
    else:
        errors.append("result_json_not_found_beside_work")
    report = {
        "schema": "kb-audit/v1", "valid": not errors, "errors": errors, "checked_at": now(),
        "work_dir": str(work), "result_path": str(result_path), "index": index_report,
        "operation_chain": chain, "claim_verification": claims, "core_digest": digest_check,
        "readback": readback, "denied_evidence_check": leak_check,
    }
    if output_path is not None:
        atomic_write_json(Path(output_path), report)
    else:
        atomic_write_json(work / "audit.report.json", report)
    return report


def replay_run(case_path: Path, task_path: Path | None, baseline_result: Path, work: Path, output: Path) -> dict[str, Any]:
    baseline_result = Path(baseline_result).resolve()
    baseline = read_json(baseline_result)
    work = Path(work).resolve()
    output = Path(output).resolve()
    baseline_digest = baseline.get("core_digest") or compute_core_digest(baseline)
    replay = run_pipeline(case_path, task_path, work, output, quiet=True)
    replay_digest = replay.get("core_digest")
    checks = {
        "same_case_id": baseline.get("case_id") == replay.get("case_id"),
        "same_document_count": len(baseline.get("documents", [])) == len(replay.get("documents", [])),
        "same_answer_count": len(baseline.get("answers", [])) == len(replay.get("answers", [])),
        "same_core_digest": baseline_digest == replay_digest,
        "replay_claim_verification": replay.get("verification", {}).get("status") == "verified",
        "replay_readback": replay.get("readback_verification", {}).get("status") == "passed",
    }
    status = "matched" if all(checks.values()) else "mismatch"
    report = {
        "status": status, "checked_at": now(), "baseline_result": str(baseline_result),
        "baseline_digest": baseline_digest, "replay_digest": replay_digest,
        "checks": checks, "replay_result": str(output / "result.json"),
        "replay_status": replay.get("status"),
        "note": "core_digest 忽略时间、绝对工作路径和日志措辞；覆盖文档哈希/状态、版本关系、索引内容、检索命中与逐条问答引文。",
    }
    atomic_write_json(output / "replay.json", report)
    return report


def _flatten_answer_citations(answers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for ans in answers:
        for claim in ans.get("claims", []):
            flat.extend(claim.get("citations", []))
    return flat


def _review_citation_from_index(evidence_id: str, index: dict[str, Any], index_docs: dict[str, dict[str, Any]],
                                answer_id: str, claim_id: str) -> dict[str, Any]:
    rec = next((r for r in index.get("records", []) if r.get("evidence_id") == evidence_id), None)
    if rec is None:
        raise ValueError(f"unknown evidence_id: {evidence_id}")
    doc = index_docs.get(rec["doc_id"])
    if doc is None:
        raise ValueError(f"evidence has no index document: {evidence_id}")
    citation = {
        "answer_id": answer_id, "claim_id": claim_id, "evidence_id": evidence_id,
        "doc_id": rec["doc_id"], "title": doc.get("title", rec["doc_id"]), "version": doc.get("version"),
        "effective_status": doc.get("effective_status", "active"), "source_path": doc.get("source_path"),
        "relative_path": doc.get("relative_path"), "sha256": doc.get("sha256"),
        "locator": rec["locator"], "quote": rec.get("text", ""),
    }
    if citation["effective_status"] != "active":
        citation["citation_role"] = "historical_baseline"
    else:
        citation["citation_role"] = "current"
    return citation


def _hydrate_review_claims(answer_id: str, decision: dict[str, Any], index: dict[str, Any],
                           index_docs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    raw_claims = decision.get("claims")
    if raw_claims is None and decision.get("evidence_ids"):
        raw_claims = [{"evidence_ids": [eid]} for eid in decision["evidence_ids"]]
    if raw_claims is None:
        raw_claims = []
    claims: list[dict[str, Any]] = []
    for i, raw in enumerate(raw_claims, 1):
        cid = str(raw.get("id") or f"C{i}")
        citations = list(copy.deepcopy(raw.get("citations") or []))
        for eid in raw.get("evidence_ids") or []:
            citations.append(_review_citation_from_index(str(eid), index, index_docs, answer_id, cid))
        for cite in citations:
            cite["answer_id"] = answer_id
            cite["claim_id"] = cid
            if cite.get("effective_status") != "active" and "citation_role" not in cite:
                cite["citation_role"] = "historical_baseline"
        if not citations:
            raise ValueError(f"review claim {answer_id}/{cid} has neither evidence_ids nor citations")
        text = raw.get("text")
        if not text:
            text = "资料原文称：" + "；".join(f"“{c['quote']}”" for c in citations)
        claim = {k: v for k, v in raw.items() if k not in {"evidence_ids"}}
        claim.update({"id": cid, "text": text, "citations": citations,
                      "support_status": "agent_reviewed_quote_link"})
        if any(c.get("effective_status") != "active" for c in citations) and not claim.get("role"):
            claim["role"] = "historical_baseline"
        elif not claim.get("role"):
            claim["role"] = "support"
        claims.append(claim)
    return claims


def _review_answer_text(claims: list[dict[str, Any]]) -> str:
    if not claims:
        return "经 Agent 复审：没有可引用的原句，已改判为证据不足。"
    parts = []
    for claim in claims:
        quote = claim["citations"][0]["quote"]
        parts.append(f"“{quote}”[{claim['id']}]")
    return "经 Agent 逐问复审，依据原文：" + " ".join(parts) + " 结论仅以所列原句及其定位为限。"


def _review_conflict_text(claims: list[dict[str, Any]]) -> str:
    parts = []
    for claim in claims:
        c = claim["citations"][0]
        parts.append(f"“{c['quote']}”[{claim['id']}]（{c['relative_path']}，{c['locator']}）")
    return "经 Agent 复审登记为冲突，无法给出唯一结论：" + "；".join(parts) + "。需补充裁决记录或更正版本。"


def submit_review(work: Path, result_path: Path, decisions_path: Path, reviewer: str | None = None,
                  context_window: int | None = None, require_all: bool = True) -> dict[str, Any]:
    """Apply Agent-reviewed answers atomically, re-verify and refresh derived artifacts."""
    work = Path(work).resolve()
    result_path = Path(result_path).resolve()
    decisions = read_json(Path(decisions_path))
    current = read_json(result_path)
    if Path(current.get("work_dir", "")).resolve() != work:
        return {"status": "failed", "error": "result_work_dir_mismatch"}
    updated = copy.deepcopy(current)
    case_snapshot = read_json(work / "case.snapshot.json")
    index, _ = load_work_index(work)
    index_docs = {d["doc_id"]: d for d in index.get("documents", [])}
    reviewer_name = reviewer or decisions.get("reviewer") or "agent"
    try:
        cw = int(context_window if context_window is not None else decisions.get("context_window", 2))
    except (TypeError, ValueError):
        cw = 2
    answers = updated.get("answers", [])
    by_id = {str(a.get("id")): a for a in answers}
    entries = decisions.get("questions")
    if entries is None:
        entries = decisions.get("answers")
    if not isinstance(entries, list):
        return {"status": "failed", "error": "decisions must contain a questions or answers list"}
    applied: list[dict[str, Any]] = []
    for d in entries:
        if not isinstance(d, dict):
            return {"status": "failed", "error": "decision entry must be an object"}
        aid = str(d.get("id") or d.get("answer_id") or "")
        ans = by_id.get(aid)
        if ans is None:
            return {"status": "failed", "error": f"unknown answer id: {aid}"}
        kind = norm(d.get("decision") or d.get("status") or "accept")
        note = str(d.get("note") or d.get("reason") or "")
        checked = d.get("checked_evidence_ids") or d.get("context_evidence_ids") or []
        try:
            if kind in {"accept", "accepted", "reviewed", "keep", "pass", "approve"}:
                review_status = "accepted"
            elif kind in {"amend", "amended", "answer", "answered", "replace"}:
                claims = _hydrate_review_claims(aid, d, index, index_docs)
                if not claims:
                    return {"status": "failed", "error": f"amend decision for {aid} requires claims or evidence_ids"}
                ans["status"] = "answered"
                ans["claims"] = claims
                ans["citations"] = _flatten_answer_citations([ans])
                ans["answer"] = d.get("answer") or _review_answer_text(claims)
                ans["confidence"] = d.get("confidence") or "medium"
                default_uncertainty = {
                    "level": "low" if ans["confidence"] == "high" else "medium",
                    "codes": ["agent_reviewed"],
                    "message": "已由 Agent 对照命中上下文逐问复审；结论范围限于所列原句、单位、条件与版本。",
                }
                ans["uncertainty"] = d.get("uncertainty") or default_uncertainty
                review_status = "amended"
            elif kind in {"unanswerable", "refuse", "rejected", "insufficient_evidence"}:
                ans["status"] = "unanswerable"
                ans["claims"] = []
                ans["citations"] = []
                ans["confidence"] = "none"
                ans["answer"] = d.get("answer") or "经 Agent 逐问复审：可读且处于现行状态的资料不足以支持该问题的具体答案。"
                ans["uncertainty"] = d.get("uncertainty") or {
                    "level": "high", "codes": ["agent_reviewed_insufficient_evidence"],
                    "message": "已阅读命中上下文，但仍缺少可直接回答的原句。",
                    "missing": "可定位的现行原句、明确数值/单位或必要的权威说明。",
                }
                review_status = "amended"
            elif kind in {"conflict", "register_conflict", "disputed"}:
                claims = _hydrate_review_claims(aid, d, index, index_docs)
                if len(claims) < 2:
                    return {"status": "failed", "error": f"conflict decision for {aid} requires at least two cited positions"}
                for claim in claims:
                    claim["role"] = "conflict_position"
                    for cite in claim.get("citations", []):
                        if cite.get("effective_status") != "active":
                            return {"status": "failed", "error": f"conflict position for {aid} must be current/active: {cite.get('evidence_id')}"}
                ans["status"] = "conflict"
                ans["claims"] = claims
                ans["citations"] = _flatten_answer_citations([ans])
                ans["answer"] = d.get("answer") or _review_conflict_text(claims)
                ans["confidence"] = "low"
                ans["uncertainty"] = d.get("uncertainty") or {
                    "level": "high", "codes": ["conflicting_current_evidence", "agent_registered_conflict"],
                    "message": "Agent 复审发现现行原文间冲突，已登记，不输出单一结论。",
                    "reason": note or "agent_registered_conflict",
                    "missing": "能够解释差异的裁决记录、勘误或权威版本。",
                }
                review_status = "amended"
            else:
                return {"status": "failed", "error": f"unsupported review decision for {aid}: {kind}"}
        except ValueError as exc:
            return {"status": "failed", "error": str(exc)}
        ans["review"] = {
            "required": True, "status": review_status, "reviewer": reviewer_name,
            "reviewed_at": now(), "context_window": cw, "decision": kind, "reason": note,
            "checked_evidence_ids": checked,
            "value_filter": (ans.get("review") or {}).get("value_filter", {}),
            "completed_by": "agent_review_submission",
        }
        applied.append({"answer_id": aid, "status": ans["status"], "review_status": review_status})
    if require_all:
        pending = [a.get("id") for a in answers if (a.get("review") or {}).get("status") not in {"accepted", "amended"}]
        if pending:
            return {"status": "failed", "error": "review_incomplete_for_all_questions", "pending_answer_ids": pending}
    # Rebuild all derived artifacts from the proposed answer set before commit.
    updated["answers"] = answers
    updated["evidence"] = _flatten_answer_citations(answers)
    updated["conflicts"] = build_conflict_log(answers)
    updated["contract_audit"] = adapt_contract(case_snapshot, updated)
    contract_validation = validate_contract_result(case_snapshot, updated)
    updated["contract_audit"]["validation"] = contract_validation
    if not contract_validation.get("valid"):
        updated["status"] = "partial"
    verification = verify_result_obj(updated, work)
    if verification.get("status") != "verified":
        return {"status": "failed", "error": "post_review_verification_failed",
                "verification": verification}
    updated["verification"] = verification
    # Refresh the per-answer entries inside top-level uncertainty, retaining
    # document/permission/contract findings unchanged.
    reviewed_ids = {x["answer_id"] for x in applied}
    uncertainty = updated.setdefault("uncertainty", {"items": [], "summary": {}})
    old_items = [x for x in uncertainty.get("items", []) if not (x.get("scope") == "answer" and x.get("answer_id") in reviewed_ids)]
    for ans in answers:
        if str(ans.get("id")) in reviewed_ids:
            old_items.append({"scope": "answer", "answer_id": ans["id"], **ans.get("uncertainty", {})})
    uncertainty["items"] = old_items
    uncertainty["summary"] = {k: sum(1 for x in old_items if x.get("level") == k) for k in ("high", "medium", "low")}
    if LEVEL >= 9:
        updated["evidence_graph"] = build_evidence_graph(updated, glossary_from_index(index))
        atomic_write_json(result_path.parent / "evidence_graph.json", updated["evidence_graph"])
    events = load_log(work)
    append_log(work, events, "review_submitted", {
        "reviewer": reviewer_name, "context_window": cw, "applied": applied,
        "verification": verification.get("status"),
    })
    updated["operations"] = events
    updated["core_digest"] = compute_core_digest(updated)
    out = result_path.parent
    atomic_write_json(out / "answers.json", {"answers": answers, "evidence": updated["evidence"]})
    _write_jsonl(out / "evidence.jsonl", updated["evidence"])
    atomic_write_json(out / "conflicts.json", updated["conflicts"])
    atomic_write_json(out / "verification.json", verification)
    atomic_write_json(out / "contract_audit.json", updated["contract_audit"])
    atomic_write_json(out / "recovery_log.json", updated.get("recovery_log", []))
    _write_jsonl(out / "operations.jsonl", events)
    atomic_write_json(out / "result.json", updated)
    _write_handoff(out, updated)
    report = {
        "status": "reviewed" if not any(x["review_status"] == "amended" for x in applied) else "amended",
        "reviewer": reviewer_name, "context_window": cw, "applied": applied,
        "verification": verification.get("status"), "core_digest": updated["core_digest"],
        "contract_valid": contract_validation.get("valid"), "result_path": str(result_path),
        "reviewed_at": now(),
    }
    errors = readback_outputs(out, updated)
    updated["readback_verification"] = {
        "status": "passed" if not errors else "failed", "checked_at": now(), "errors": errors,
        "files": ["result.json", "inventory.json", "catalog.json", "answers.json", "searches.json",
                  "evidence.jsonl", "verification.json", "operations.jsonl", "index_manifest.json",
                  "contract_audit.json", "conflicts.json", "recovery_log.json",
                  "review_worklist.json", "handoff.md"],
    }
    if errors:
        updated["status"] = "partial"
        report["status"] = "failed"
        report["readback_errors"] = errors
    atomic_write_json(out / "result.json", updated)
    atomic_write_json(out / "review_report.json", report)
    return report


def _append_missing_markers(answer: str, count: int) -> str:
    missing = [f"[C{i}]" for i in range(1, count + 1) if f"[C{i}]" not in answer]
    if not missing:
        return answer
    return answer.rstrip() + " " + " ".join(missing)


def minimal_to_review_decisions(minimal: dict[str, Any], reviewer: str | None = None) -> dict[str, Any]:
    """Turn a short {id,status,answer,evidence_ids} list into the full review schema."""
    entries = minimal.get("questions")
    if entries is None:
        entries = minimal.get("answers")
    if not isinstance(entries, list):
        raise ValueError("compact decisions require a questions or answers list")
    questions: list[dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("compact question entry must be an object")
        aid = str(item.get("id") or item.get("answer_id") or "")
        if not aid:
            raise ValueError("compact question entry missing id")
        status = norm(item.get("status") or item.get("decision") or "")
        eids = [str(x) for x in (item.get("evidence_ids") or []) if str(x).strip()]
        answer = item.get("answer")
        if status in {"accept", "accepted", "keep", "pass"} or (not status and not eids and not answer):
            questions.append({"id": aid, "decision": "accept", "note": item.get("note") or "reviewed"})
        elif status in {"unanswerable", "refuse", "rejected", "insufficient_evidence"}:
            entry = {"id": aid, "decision": "unanswerable", "note": item.get("note") or "reviewed insufficient evidence"}
            if answer:
                entry["answer"] = str(answer)
            questions.append(entry)
        elif status in {"conflict", "disputed", "register_conflict"} or (status == "" and item.get("conflict")):
            if not eids:
                raise ValueError(f"conflict for {aid} requires evidence_ids")
            entry = {"id": aid, "decision": "conflict", "evidence_ids": eids,
                     "note": item.get("note") or "reviewed conflict"}
            if answer:
                entry["answer"] = _append_missing_markers(str(answer), len(eids))
            questions.append(entry)
        elif status in {"", "answer", "answered", "amend", "amended"}:
            if not eids:
                raise ValueError(f"answered question {aid} requires evidence_ids (or use status=accept/unanswerable)")
            entry = {"id": aid, "decision": "answered", "evidence_ids": eids,
                     "note": item.get("note") or "reviewed answer"}
            if answer:
                entry["answer"] = _append_missing_markers(str(answer), len(eids))
            questions.append(entry)
        else:
            raise ValueError(f"unsupported compact status for {aid}: {status}")
    return {
        "reviewer": reviewer or minimal.get("reviewer") or "agent",
        "context_window": minimal.get("context_window", 1),
        "questions": questions,
    }


def finalize_compact(work: Path, result_path: Path, answers_path: Path, reviewer: str | None = None) -> dict[str, Any]:
    work = Path(work).resolve()
    result_path = Path(result_path).resolve()
    answers_path = Path(answers_path).resolve()
    minimal = read_json(answers_path)
    decisions = minimal_to_review_decisions(minimal, reviewer)
    tmp = work / f".compact-decisions-{uuid.uuid4().hex}.json"
    ensure_safe_write(tmp, work)
    try:
        atomic_write_json(tmp, decisions)
        report = submit_review(work, result_path, tmp, reviewer=decisions.get("reviewer"),
                               context_window=int(decisions.get("context_window", 1) or 1),
                               require_all=True)
    finally:
        if tmp.exists():
            tmp.unlink()
    if report.get("status") not in {"reviewed", "amended"}:
        report["ready"] = False
        return report
    audit = None
    if LEVEL >= 10:
        audit_path = result_path.parent / "audit.report.json"
        audit = audit_workspace(work, output_path=audit_path, result_path=result_path)
        report["audit"] = {"valid": audit.get("valid"), "errors": audit.get("errors"),
                           "report_path": str(audit_path)}
    report["ready"] = bool(report.get("verification") == "verified" and report.get("contract_valid")
                           and (audit is None or audit.get("valid")))
    report["finalized_at"] = now()
    atomic_write_json(result_path.parent / "finalize_report.json", report)
    return report


COMMAND_LEVEL = {
    "run": 1, "search": 1, "context": 1, "ask": 1, "verify": 4,
    "check-index": 5, "recover-index": 5,
    "plan-organize": 6, "apply-organize": 6, "rollback-organize": 6,
    "recover": 7, "contract-check": 1, "review": 1, "finalize": 1, "diff": 9, "audit": 10, "audit-verify": 10, "replay": 10,
}


def command_available(command: str) -> bool:
    return LEVEL >= COMMAND_LEVEL.get(command, 1)


def _cmd_search(args: argparse.Namespace) -> int:
    result = index_search_work(Path(args.work), args.query, include_inactive=args.all and LEVEL >= 2, top_k=args.top)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("error") else 0


def _cmd_context(args: argparse.Namespace) -> int:
    result = evidence_context(Path(args.work), args.evidence_id, args.window)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "ok" else 1


def _load_case_context(work: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    work = Path(work)
    manifest = read_json(work / "index" / "manifest.json")
    snapshot = read_json(work / "case.snapshot.json")
    base = Path(manifest.get("case_path") or work / "case.snapshot.json")
    task = Path(manifest["task_path"]) if manifest.get("task_path") else None
    catalog = prepare_catalog(snapshot, base, task)
    return snapshot, manifest, catalog["documents"], catalog["versions"]


def _cmd_ask(args: argparse.Namespace) -> int:
    work = Path(args.work)
    case, manifest, docs, versions = _load_case_context(work)
    index, _ = load_work_index(work)
    errors = check_manifest_basic(work)
    if errors:
        print(json.dumps({"status": "error", "error": "index_invalid", "details": errors}, ensure_ascii=False))
        return 1
    ans = answer_question({"id": args.id or "ask", "text": args.query}, index, case, docs, glossary_from_index(index))
    if args.output:
        atomic_write_json(Path(args.output), ans)
    print(json.dumps(ans, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = verify_result_file(Path(args.result), Path(args.work) if args.work else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") == "verified" else 1


def _cmd_check_index(args: argparse.Namespace) -> int:
    report = check_index(Path(args.work), Path(args.case) if args.case else None,
                         Path(args.task) if args.task else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("valid") else 1


def _cmd_recover_index(args: argparse.Namespace) -> int:
    work = Path(args.work)
    case_path = Path(args.case)
    if not work.is_dir():
        work.mkdir(parents=True, exist_ok=True)
    # Make case context available even when recovering into a fresh directory.
    if not (work / "case.snapshot.json").is_file():
        atomic_write_json(work / "case.snapshot.json", read_json(case_path))
    report = recover_index(case_path, work, mode=args.mode,
                           task_path=Path(args.task) if args.task else None)
    public = {k: v for k, v in report.items() if k != "index"}
    atomic_write_json(work / "recovery.latest.json", public)
    print(json.dumps(public, ensure_ascii=False, indent=2))
    return 0 if report.get("status") not in {"failed", "error"} else 1


def _cmd_plan_organize(args: argparse.Namespace) -> int:
    plan = plan_organize(Path(args.work), Path(args.output) if args.output else None)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


def _cmd_apply_organize(args: argparse.Namespace) -> int:
    report = apply_organize(Path(args.work), Path(args.plan))
    if args.output:
        atomic_write_json(Path(args.output), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") in {"applied", "already_applied"} else 1


def _cmd_rollback_organize(args: argparse.Namespace) -> int:
    report = rollback_organize(Path(args.work), args.tx)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") in {"rolled_back", "already_rolled_back"} else 1


def _cmd_recover(args: argparse.Namespace) -> int:
    work = Path(args.work)
    case_path = Path(args.case)
    index_report = recover_index(case_path, work, mode=args.mode, prior_check=None,
                                 task_path=Path(args.task) if getattr(args, "task", None) else None) if getattr(args, "index", True) else {"status": "skipped"}
    organize_report = recover_organize(work) if getattr(args, "organize", True) else {"status": "skipped"}
    report = {"status": "ok" if index_report.get("status") != "failed" and organize_report.get("status") != "failed" else "failed",
              "index": {k: v for k, v in index_report.items() if k != "index"}, "organize": organize_report,
              "checked_at": now()}
    atomic_write_json(work / "recovery.latest.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "ok" else 1


def _cmd_diff(args: argparse.Namespace) -> int:
    report = diff_documents(Path(args.work), args.left, args.right)
    if args.output:
        atomic_write_json(Path(args.output), report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    report = audit_workspace(Path(args.work), Path(args.output) if args.output else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("valid") else 1


def _cmd_contract_check(args: argparse.Namespace) -> int:
    case = read_json(Path(args.case))
    result_path = Path(args.result)
    result = read_json(result_path)
    report = validate_contract_result(case, result)
    report["result_path"] = str(result_path.resolve())
    report["checked_at"] = now()
    atomic_write_json(result_path.parent / "contract_validation.json", report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("valid") else 1


def _cmd_review(args: argparse.Namespace) -> int:
    report = submit_review(
        Path(args.work), Path(args.result), Path(args.decisions),
        reviewer=args.reviewer, context_window=args.context_window,
        require_all=not args.allow_partial,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") in {"reviewed", "amended"} else 1


def _cmd_finalize(args: argparse.Namespace) -> int:
    report = finalize_compact(
        Path(args.work), Path(args.result), Path(args.answers), reviewer=args.reviewer,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ready") else 1


def _cmd_audit_verify(args: argparse.Namespace) -> int:
    report = verify_operation_chain(Path(args.log))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("valid") else 1


def _cmd_replay(args: argparse.Namespace) -> int:
    report = replay_run(Path(args.case), Path(args.task) if args.task else None,
                        Path(args.baseline_result), Path(args.work), Path(args.output))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") == "matched" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kbctl.py", description="Offline evidence-linked research library controller")
    parser.add_argument("--release", action="store_true", help="show release metadata")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("run", help="permission-first ingest, index, search, QA and delivery")
    p.add_argument("--case", required=True)
    p.add_argument("--task")
    p.add_argument("--input-root")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--output", default="/app/output")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=lambda a: (run_pipeline(Path(a.case), Path(a.task) if a.task else None, Path(a.work), Path(a.output), Path(a.input_root) if a.input_root else None, a.quiet) and 0) or 0)
    p = sub.add_parser("search", help="search an existing work index")
    p.add_argument("--work", default="/app/work")
    p.add_argument("query")
    p.add_argument("--all", action="store_true", help="include inactive evidence (v02+)")
    p.add_argument("--top", type=int, default=10)
    p.set_defaults(func=_cmd_search)
    p = sub.add_parser("ask", help="answer one question against an existing work index")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--query", required=True)
    p.add_argument("--id", default="ask")
    p.add_argument("--output")
    p.set_defaults(func=_cmd_ask)
    p = sub.add_parser("context", help="show a search hit and its adjacent readable evidence units")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--evidence-id", required=True)
    p.add_argument("--window", type=int, default=2)
    p.set_defaults(func=_cmd_context)
    p = sub.add_parser("verify", help="mechanically verify every claim citation (v04+)")
    p.add_argument("--result", required=True)
    p.add_argument("--work")
    p.set_defaults(func=_cmd_verify)
    p = sub.add_parser("check-index", help="deep index integrity/drift check (v05+)")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--case")
    p.add_argument("--task", help="control task file to exclude from source comparison")
    p.set_defaults(func=_cmd_check_index)
    p = sub.add_parser("recover-index", help="quarantine and atomically rebuild an index (v05+)")
    p.add_argument("--case", required=True)
    p.add_argument("--work", default="/app/work")
    p.add_argument("--mode", choices=("auto", "full", "incremental"), default="auto")
    p.add_argument("--task", help="control task file to preserve/exclude during recovery")
    p.set_defaults(func=_cmd_recover_index)
    p = sub.add_parser("plan-organize", help="plan a deterministic non-destructive copy layout (v06+)")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--output")
    p.set_defaults(func=_cmd_plan_organize)
    p = sub.add_parser("apply-organize", help="apply a copy plan transactionally and read back (v06+)")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--plan", required=True)
    p.add_argument("--output")
    p.set_defaults(func=_cmd_apply_organize)
    p = sub.add_parser("rollback-organize", help="remove an applied staged copy transaction (v06+)")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--tx", required=True)
    p.set_defaults(func=_cmd_rollback_organize)
    p = sub.add_parser("recover", help="recover index and incomplete organize journal (v07+)")
    p.add_argument("--case", required=True)
    p.add_argument("--work", default="/app/work")
    p.add_argument("--mode", choices=("auto", "full", "incremental"), default="auto")
    p.add_argument("--task", help="control task file to preserve/exclude during recovery")
    p.set_defaults(func=_cmd_recover)
    p = sub.add_parser("diff", help="diff two versioned documents by locator (v09+)")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--left", required=True)
    p.add_argument("--right", required=True)
    p.add_argument("--output")
    p.set_defaults(func=_cmd_diff)
    p = sub.add_parser("audit", help="verify workspace index, claims, and hash chain (v10)")
    p.add_argument("--work", required=True)
    p.add_argument("--output")
    p.set_defaults(func=_cmd_audit)
    p = sub.add_parser("audit-verify", help="verify an operations JSONL hash chain (v10)")
    p.add_argument("--log", required=True)
    p.set_defaults(func=_cmd_audit_verify)
    p = sub.add_parser("contract-check", help="check required workorder fields and declared types (v08+)")
    p.add_argument("--case", required=True)
    p.add_argument("--result", required=True)
    p.set_defaults(func=_cmd_contract_check)
    p = sub.add_parser("review", help="apply Agent-reviewed answers/conflicts, re-verify and refresh outputs")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--result", required=True)
    p.add_argument("--decisions", required=True, help="JSON file with reviewer and questions/answers decisions")
    p.add_argument("--reviewer")
    p.add_argument("--context-window", type=int)
    p.add_argument("--allow-partial", action="store_true", help="do not require every answer to be reviewed")
    p.set_defaults(func=_cmd_review)
    p = sub.add_parser("finalize", help="compact one-shot review: short answer + evidence_ids -> all artifacts refreshed and audited")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--result", required=True)
    p.add_argument("--answers", required=True, help="JSON with questions:[{id,status,answer,evidence_ids}]")
    p.add_argument("--reviewer")
    p.set_defaults(func=_cmd_finalize)
    p = sub.add_parser("replay", help="fresh deterministic replay and digest comparison (v10)")
    p.add_argument("--case", required=True)
    p.add_argument("--task")
    p.add_argument("--baseline-result", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--output", required=True)
    p.set_defaults(func=_cmd_replay)
    return parser


def main(argv: list[str] | None = None) -> int:
    # JSON is always UTF-8 even when Windows/PowerShell uses a local code page.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.release or not getattr(args, "command", None):
        print(json.dumps({"release": RELEASE, "level": LEVEL, "schema": SCHEMA,
                          "capabilities": sorted(k for k, v in COMMAND_LEVEL.items() if LEVEL >= v)},
                         ensure_ascii=False, indent=2))
        return 0
    if not command_available(args.command):
        print(json.dumps({"status": "error", "error": "command_not_enabled_in_this_release",
                          "command": args.command, "required_level": COMMAND_LEVEL[args.command],
                          "release_level": LEVEL}, ensure_ascii=False))
        return 64
    try:
        return int(args.func(args))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
