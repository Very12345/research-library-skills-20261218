"""安全盘点、工单读取、策略、哈希与原子落库的公共实现。"""
from __future__ import annotations

import csv
import datetime as dt
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from .version import enabled

SHA_CHUNK = 1024 * 1024
SECRET_KEY_RE = re.compile(r"(?i)(api[_-]?key|token|password|passwd|secret|credential|authorization|cookie)")
CONTROL_REL = {"case.json", "task.md", "environment/resources.yaml"}


class StewardError(RuntimeError):
    pass


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8", errors="replace"))


def sha256_file(path: os.PathLike[str] | str) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(SHA_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def has_read_permission(path: os.PathLike[str] | str, is_dir: bool = False) -> bool:
    """先检查权限位与 os.access，再允许调用者打开内容。

    POSIX 下额外检查模式位，避免容器以 root 运行时 os.access 对 0000 文件
    也返回 True 而静默读取本应被跳过的资料。这里绝不 chmod。
    """
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return False
        if os.name == "posix":
            bits = stat.S_IMODE(st.st_mode)
            if is_dir:
                return bool(bits & 0o444) and bool(bits & 0o111) and os.access(path, os.R_OK | os.X_OK)
            return bool(bits & 0o444) and os.access(path, os.R_OK)
        return os.access(path, os.R_OK | (os.X_OK if is_dir else 0))
    except OSError:
        return False


def is_same_or_child(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def safe_join_under(root: Path, rel: str) -> Path:
    if not rel or rel.startswith(("/", "\\")) or "\\" in rel:
        raise StewardError(f"非法相对路径：{rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
        raise StewardError(f"非法相对路径：{rel!r}")
    target = root.joinpath(*parts)
    if not is_same_or_child(target, root) and target.resolve() != root.resolve():
        raise StewardError(f"路径越界：{rel!r}")
    return target


def safe_mkdir_under(root: Path, rel: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise StewardError("输出根目录是符号链接，拒绝写入")
    current = root
    for part in PurePosixPath(rel).parts:
        if part in ("", ".", ".."):
            raise StewardError(f"非法输出路径：{rel!r}")
        current = current / part
        if current.is_symlink():
            raise StewardError(f"输出路径含符号链接：{current}")
        if current.exists() and not current.is_dir():
            raise StewardError(f"输出路径不是目录：{current}")
        current.mkdir(exist_ok=True)
    return current


def sanitize_for_output(value: Any) -> Any:
    """移除常见凭证键；只输出工单所需字段，绝不复制环境变量或认证信息。"""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if SECRET_KEY_RE.search(str(key)):
                out[str(key)] = "[REDACTED]"
            else:
                out[str(key)] = sanitize_for_output(item)
        return out
    if isinstance(value, list):
        return [sanitize_for_output(item) for item in value]
    return value


def read_json_limited(path: Path, max_bytes: int = 8 * 1024 * 1024) -> Any:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise StewardError(f"不是可读取的普通 JSON 文件：{path}")
    if st.st_size > max_bytes:
        raise StewardError(f"JSON 文件过大（{st.st_size} 字节），拒绝整份读入：{path.name}")
    with open(path, "rb") as fh:
        return json.loads(fh.read().decode("utf-8-sig"))


def dump_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def dump_jsonl(path: Path, rows: Iterable[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=False) + "\n")
    os.replace(tmp, path)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def read_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def write_csv(path: Path, rows: list[dict[str, Any]], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_value(row.get(key)) for key in columns})
    os.replace(tmp, path)


def _csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def default_template() -> list[dict[str, Any]]:
    return [
        {
            "id": "admin",
            "dir": "05_行政与版本说明",
            "extensions": [],
            "keywords": ["admin", "version", "alias", "note", "metadata", "元数据", "别名", "版本", "行政", "说明", "勘误", "问答", "questions"],
        },
        {
            "id": "papers",
            "dir": "01_论文与正文",
            "extensions": [".pdf", ".docx", ".doc", ".odt", ".rtf", ".tex", ".epub", ".md", ".markdown", ".txt", ".html", ".htm"],
            "keywords": ["paper", "article", "manuscript", "论文", "正文", "手稿"],
        },
        {
            "id": "figures",
            "dir": "03_图像与谱图",
            "extensions": [".png", ".jpg", ".jpeg", ".tif", ".tiff", ".svg", ".eps", ".bmp", ".webp", ".gif"],
            "keywords": ["figure", "fig", "image", "图", "谱图", "显微"],
        },
        {
            "id": "data",
            "dir": "02_数据与表格",
            "extensions": [".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".xml", ".yaml", ".yml", ".parquet", ".h5", ".hdf5", ".npy", ".npz", ".dta", ".sav"],
            "keywords": ["data", "dataset", "table", "数据", "表格", "补充表"],
        },
        {
            "id": "code",
            "dir": "04_代码与模型",
            "extensions": [".py", ".r", ".m", ".ipynb", ".sh", ".jl", ".c", ".cpp", ".h", ".do", ".sql"],
            "keywords": ["code", "script", "notebook", "代码", "脚本", "模型"],
        },
        {"id": "other", "dir": "90_未归类", "extensions": [], "keywords": []},
    ]


def default_policy() -> dict[str, Any]:
    return {
        "schema": 1,
        "template": default_template(),
        "default_category": "other",
        "exclude": [],
        "deny_read": [],
        "deny_evidence": [],
        "access_scope": "仅限本题授权的资料使用范围；沿用源资料访问限制",
        "retention": {"default": "未指定；交接前由资料责任人确认，工具不擅自设定保存期限"},
        "questions": [],
    }


def _valid_rel_dir(value: str) -> bool:
    if not isinstance(value, str) or not value or value.startswith(("/", "\\")) or "\\" in value:
        return False
    parts = PurePosixPath(value).parts
    return bool(parts) and all(p not in ("", ".", "..") for p in parts) and ":" not in parts[0]


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    policy = default_policy()
    if not raw:
        return policy
    if not isinstance(raw, dict):
        raise StewardError("策略 JSON 顶层必须为对象")
    template = raw.get("template") or raw.get("categories")
    if template is not None:
        if not isinstance(template, list) or not template:
            raise StewardError("策略 template 必须是非空列表")
        normalized: list[dict[str, Any]] = []
        seen_dirs: set[str] = set()
        for idx, item in enumerate(template):
            if isinstance(item, str):
                item = {"id": f"cat{idx + 1}", "dir": item}
            if not isinstance(item, dict):
                raise StewardError("template 项必须是对象或目录字符串")
            cat_dir = item.get("dir") or item.get("directory") or item.get("path")
            if not _valid_rel_dir(str(cat_dir or "")):
                raise StewardError(f"template 目录非法：{cat_dir!r}")
            if cat_dir in seen_dirs:
                raise StewardError(f"template 目录重复：{cat_dir}")
            seen_dirs.add(cat_dir)
            exts = item.get("extensions") or []
            kws = item.get("keywords") or item.get("name_contains") or []
            if isinstance(exts, str):
                exts = [exts]
            if isinstance(kws, str):
                kws = [kws]
            normalized.append(
                {
                    "id": str(item.get("id") or f"cat{idx + 1}"),
                    "dir": cat_dir,
                    "extensions": [str(x).lower() if str(x).startswith(".") else "." + str(x).lower() for x in exts],
                    "keywords": [str(x) for x in kws],
                }
            )
        if not normalized:
            raise StewardError("策略 template 不能为空")
        if not any(c["id"] == str(raw.get("default_category") or "") for c in normalized):
            if "default_category" in raw and raw.get("default_category") not in (None, ""):
                raise StewardError("default_category 不在 template 中")
            raw = dict(raw)
            raw["default_category"] = normalized[-1]["id"]
        policy["template"] = normalized
    policy["default_category"] = str(raw.get("default_category") or policy["default_category"])
    if not any(c["id"] == policy["default_category"] for c in policy["template"]):
        policy["default_category"] = policy["template"][-1]["id"]
    if isinstance(raw.get("exclude"), list):
        policy["exclude"] = [str(x) for x in raw["exclude"]]
    # 策略自身与工单的拒绝声明先统一收集；deny_read 只增不减，拒绝优先。
    for field in ("deny_read", "denied_paths", "deny_paths"):
        if isinstance(raw.get(field), list):
            _collect_policy_denies(policy, raw[field], "policy", field)
    if isinstance(raw.get("materials"), list):
        _collect_material_denies(policy, raw["materials"], "policy", "materials")
    for key in ("access_scope", "case_id", "notes"):
        if key in raw and isinstance(raw[key], (str, int, float)):
            policy[key] = raw[key] if isinstance(raw[key], str) else str(raw[key])
    if isinstance(raw.get("retention"), dict):
        policy["retention"] = raw["retention"]
    elif isinstance(raw.get("retention"), str):
        policy["retention"] = {"default": raw["retention"]}
    if isinstance(raw.get("questions"), list):
        policy["questions"] = raw["questions"]
    for key in ("max_extract_bytes", "max_diff_chars", "archive_max_members", "archive_max_uncompressed"):
        if isinstance(raw.get(key), int) and raw[key] > 0:
            policy[key] = raw[key]
    policy["_raw_keys"] = sorted(raw.keys())
    return policy



def workorder_denials(case):
    """Explicit restrictions override all defaults and metadata."""
    blocked=set()
    def visit(x):
        if isinstance(x,list):
            for v in x:visit(v)
        elif isinstance(x,dict):
            for key in ('denied_paths','deny_read','blocked_paths','restricted_paths'):
                values=x.get(key,[])
                if isinstance(values,str):values=[values]
                if isinstance(values,list):blocked.update(p for p in values if isinstance(p,str))
            if any(str(x.get(key,'')).lower() in ('denied','restricted','no_access','forbidden','deny','false','禁读','无权限') for key in ('access','permission','readable','allow_read')):
                for key in ('path','relative_path','file_path','source_path','file'):
                    if isinstance(x.get(key),str):blocked.add(x[key])
            for v in x.values():visit(v)
    visit(case)
    return {s.replace(chr(92),'/').removeprefix('./').rstrip('/') for s in blocked if s.strip()}


DENIED_ACCESS = {"denied", "deny", "blocked", "forbidden", "restricted", "no_access", "no_read", "none", "false", "禁止", "拒绝", "无权限"}


def normalize_deny_pattern(value):
    """把权限声明归一为根相对 POSIX 前缀；保留 glob；禁止 .. 越出根。"""
    if isinstance(value, dict):
        value = value.get("path") or value.get("relative_path") or value.get("relpath") or value.get("file_path") or value.get("source_path") or value.get("target") or value.get("file")
    if value is None:
        return None
    s = normalize_name(str(value).strip()).replace("\\", "/")
    if not s:
        return None
    while s.startswith("./"):
        s = s[2:]
    s = re.sub(r"/+", "/", s).lstrip("/")
    parts = []
    for part in s.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts) or None


def _add_deny(policy, pattern, evidence):
    existing = {str(x).casefold() for x in policy.get("deny_read", [])}
    if pattern.casefold() not in existing:
        policy.setdefault("deny_read", []).append(pattern)
    evs = policy.setdefault("deny_evidence", [])
    if evidence not in evs:
        evs.append(evidence)


def _collect_policy_denies(policy, values, source, field):
    for i, item in enumerate(values):
        access = None
        if isinstance(item, dict):
            access = str(item.get("access") or item.get("permission") or item.get("read") or item.get("readable") or "denied").strip().lower()
            if access not in DENIED_ACCESS:
                continue
        pat = normalize_deny_pattern(item)
        if not pat:
            continue
        _add_deny(policy, pat, {"path": pat, "source": source, "field": f"{field}[{i}]", "access": access or "denied"})


def _collect_material_denies(policy, materials, source, field):
    for i, item in enumerate(materials):
        if not isinstance(item, dict):
            continue
        access = str(item.get("access") or item.get("permission") or item.get("read") or item.get("readable") or "").strip().lower()
        if access not in DENIED_ACCESS:
            continue
        pat = normalize_deny_pattern(item)
        if not pat:
            continue
        _add_deny(policy, pat, {"path": pat, "source": source, "field": f"{field}[{i}].path", "access": access})


def merge_case_permissions(policy, case, input_root=None):
    """合并根 denied_paths、递归声明的拒绝项与 materials.access=denied；只增不减。"""
    for field in ("denied_paths", "deny_paths", "denied"):
        if isinstance(case.get(field), list):
            _collect_policy_denies(policy, case[field], "case.json", field)
    if isinstance(case.get("materials"), list):
        _collect_material_denies(policy, case["materials"], "case.json", "materials")
    # 兼容嵌套/变体字段：workorder_denials 已递归识别 blocked/restricted 等，全部并入证据。
    for raw in sorted(workorder_denials(case)):
        pat = normalize_deny_pattern(raw)
        if not pat:
            continue
        if input_root is not None and Path(pat).is_absolute():
            try:
                pat = Path(pat).relative_to(input_root).as_posix()
            except ValueError:
                continue
        _add_deny(policy, pat, {"path": pat, "source": "case.json", "field": "workorder_denials", "access": "denied"})


def is_path_denied(policy, relpath):
    """拒绝文件精确命中；拒绝目录覆盖整棵子树；glob 规则保留。"""
    rel = normalize_name(relpath).replace("\\", "/").strip("/")
    low = rel.casefold()
    base = os.path.basename(low)
    for raw in policy.get("deny_read", []):
        pat = str(raw).replace("\\", "/").strip("/")
        if not pat:
            continue
        plow = pat.casefold()
        if any(ch in pat for ch in "*?["):
            if fnmatch.fnmatchcase(low, plow) or fnmatch.fnmatchcase(base, plow):
                return str(raw)
            continue
        if low == plow or low.startswith(plow + "/"):
            return str(raw)
        if "/" not in plow and base == plow:
            return str(raw)
    return None

def resolve_policy(
    input_root: Path,
    case_path: Path | None,
    case: dict[str, Any],
    policy_path: str | None,
    task_text: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """解析明确策略。v02 起再从工单做保守适配。"""
    chosen: Any = None
    source = "builtin-default"
    sha = None
    path_used: str | None = None
    candidates: list[tuple[str, Path | None, Any]] = []
    if policy_path:
        p = Path(policy_path)
        if not p.is_absolute():
            chosen_path = next((c for c in (Path.cwd() / p, input_root / p, input_root.parent / p) if c.exists()), Path.cwd() / p)
            p = chosen_path
        if not has_permission_or_raise_json(p):
            raise StewardError(f"策略文件不可读或不是普通文件：{p}")
        raw = read_json_limited(p)
        candidates.append(("explicit-policy", p, raw))
    for key in ("library_policy", "placement_policy", "vault_policy"):
        if isinstance(case.get(key), dict):
            candidates.append((f"case.json:{key}", case_path, case[key]))
    if not candidates:
        auto = input_root / "library_policy.json"
        if auto.is_file() and not auto.is_symlink() and has_read_permission(auto):
            try:
                raw = read_json_limited(auto)
                if isinstance(raw, dict) and ("template" in raw or "categories" in raw):
                    candidates.append(("input:library_policy.json", auto, raw))
            except (StewardError, ValueError, OSError):
                pass
    if enabled("policy") and not candidates:
        adapted = adapt_policy_from_workorder(case, task_text)
        if adapted:
            candidates.append(("workorder-adaptation", None, adapted))
    if candidates:
        source, path_used_obj, chosen = candidates[0]
        if path_used_obj is not None and path_used_obj.exists() and path_used_obj.is_file() and has_read_permission(path_used_obj):
            try:
                sha = sha256_file(path_used_obj)[0]
            except OSError:
                sha = None
        path_used = str(path_used_obj) if path_used_obj else None
    policy = normalize_policy(chosen)
    merge_case_permissions(policy, case, input_root)
    if isinstance(chosen,dict) and isinstance(chosen.get("placements"),dict):
        policy["placements"] = chosen["placements"]
    meta = {
        "source": source,
        "source_path": path_used,
        "source_sha256": sha,
        "adapted": source == "workorder-adaptation",
        "template_dirs": [c["dir"] for c in policy["template"]],
        "excluded_patterns": policy["exclude"],
        "denied_paths": list(policy.get("deny_read", [])),
        "deny_evidence": list(policy.get("deny_evidence", [])),
    }
    return policy, meta


def has_permission_or_raise_json(path: Path) -> bool:
    try:
        st = os.lstat(path)
        return stat.S_ISREG(st.st_mode) and has_read_permission(path)
    except OSError:
        return False


def adapt_policy_from_workorder(case: dict[str, Any], task_text: str) -> dict[str, Any] | None:
    """保守适配：只接受工单内明确的结构化字段，不从散乱文字臆造目录。"""
    raw: dict[str, Any] = {}
    for key in ("library_policy", "placement_policy", "vault_policy"):
        if isinstance(case.get(key), dict):
            raw = dict(case[key])
            break
    explicit_dirs: list[str] = []
    for key in ("target_directories", "required_directories", "library_directories", "folder_template"):
        value = case.get(key)
        if isinstance(value, list) and value and all(isinstance(x, str) for x in value):
            explicit_dirs = list(value)
            break
    if explicit_dirs and "template" not in raw:
        built = _template_from_dirs(explicit_dirs)
        if built:
            raw["template"] = built["template"]
            raw.setdefault("default_category", built["default_category"])
    if raw:
        return raw
    # 仅识别工单/策略文本中一份明确的、带编号的目录清单；不做模糊关键词猜测。
    dirs: list[str] = []
    for line in task_text.splitlines():
        m = re.match(r"^\s*(?:[-*]|\d+[.)、])?\s*`?(\d{2}_[^\s`/：:，,；;|]{1,24})`?\s*(?:/|：|:|\||$)", line)
        if m:
            token = m.group(1).strip()
            if _valid_rel_dir(token) and token not in dirs:
                dirs.append(token)
    if 2 <= len(dirs) <= 12:
        return _template_from_dirs(dirs)
    return None


def _template_from_dirs(dirs: list[str]) -> dict[str, Any] | None:
    if not 2 <= len(dirs) <= 12 or not all(_valid_rel_dir(x) for x in dirs):
        return None
    template: list[dict[str, Any]] = []
    for token in dirs:
        lower = token.lower()
        spec: dict[str, Any] = {"id": f"dir{len(template) + 1}", "dir": token, "extensions": [], "keywords": []}
        if any(x in lower for x in ("论文", "正文", "paper", "article", "原稿")):
            spec["extensions"] = [".pdf", ".docx", ".doc", ".tex", ".md", ".txt"]
        elif any(x in lower for x in ("数据", "表格", "data", "table", "supp")):
            spec["extensions"] = [".csv", ".tsv", ".xlsx", ".xls", ".json", ".xml", ".parquet", ".h5"]
        elif any(x in lower for x in ("图", "谱", "fig", "image")):
            spec["extensions"] = [".png", ".jpg", ".jpeg", ".tif", ".tiff", ".svg", ".eps"]
        elif any(x in lower for x in ("代码", "模型", "code", "script")):
            spec["extensions"] = [".py", ".r", ".m", ".ipynb", ".sh", ".jl"]
        elif any(x in lower for x in ("实验", "记录", "日志", "protocol", "lab", "log")):
            spec["keywords"] = ["protocol", "实验记录", "实验", "记录", "lab", "log"]
        elif any(x in lower for x in ("行政", "说明", "版本", "元数据", "alias", "version", "admin", "note", "检索", "问答")):
            spec["keywords"] = ["admin", "version", "alias", "metadata", "元数据", "别名", "版本", "行政", "说明", "问答", "questions"]
        template.append(spec)
    if template:
        generic = next((c for c in template if any(k in c["dir"].lower() for k in ("其他", "其它", "未归类", "other", "misc"))), None)
        if generic is None:
            generic = {"id": "other", "dir": "90_未归类", "extensions": [], "keywords": []}
            template.append(generic)
        return {"template": template, "default_category": generic["id"]}
    return None


def find_case_and_task(input_root: Path, case_path: str | None) -> tuple[Path | None, dict[str, Any], str, list[dict[str, Any]]]:
    """在读取任何语料内容之前定位并读取获授权工单。返回 (path, case, task_text, issues)。"""
    issues: list[dict[str, Any]] = []
    cp: Path | None
    if case_path:
        cp = Path(case_path)
    else:
        candidate = input_root / "case.json"
        cp = candidate if candidate.exists() or candidate.is_symlink() else None
    case: dict[str, Any] = {}
    if cp and (cp.exists() or cp.is_symlink()):
        if cp.is_symlink() or not cp.is_file():
            issues.append({"code": "case_unreadable", "path": str(cp), "severity": "blocking", "message": "工单不是普通文件或为符号链接"})
        elif not has_read_permission(cp):
            issues.append({"code": "permission_denied", "path": str(cp), "severity": "blocking", "message": "工单无读取权限，未尝试打开"})
        else:
            try:
                loaded = read_json_limited(cp)
                if isinstance(loaded, dict):
                    case = loaded
                else:
                    issues.append({"code": "case_invalid", "path": str(cp), "severity": "blocking", "message": "case.json 顶层不是对象"})
            except (OSError, ValueError, StewardError) as exc:
                issues.append({"code": "case_invalid", "path": str(cp), "severity": "blocking", "message": f"case.json 解析失败：{type(exc).__name__}"})
    task_text = ""
    tp = input_root / "task.md"
    if tp.exists() and not tp.is_symlink() and tp.is_file() and has_read_permission(tp):
        try:
            if os.lstat(tp).st_size <= 4 * 1024 * 1024:
                task_text = tp.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            pass
    return cp, case, task_text, issues


def extract_case_id(case: dict[str, Any], input_root: Path) -> str:
    for key in ("case_id", "task_id", "id", "name"):
        val = case.get(key)
        if isinstance(val, (str, int)) and str(val).strip():
            return str(val).strip()
    if input_root.name.lower() not in ("input", ".", ""):
        return input_root.name
    return "unknown-case"


def normalize_name(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def sanitize_basename(name: str) -> str:
    name = normalize_name(os.path.basename(name))
    name = re.sub(r"[\x00-\x1f\x7f/\\:*?\"<>|]", "_", name).strip().rstrip(". ")
    if not name or name in (".", ".."):
        name = "unnamed"
    if re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", name):
        name = "_" + name
    probe = name.encode("utf-8")
    if len(probe) > 180:
        ext = os.path.splitext(name)[1]
        if len(ext.encode("utf-8")) > 24:
            ext = ""
        stem = name[: len(name) - len(ext)] if ext else name
        while stem and len((stem + ext).encode("utf-8")) > 180:
            stem = stem[:-1]
        name = (stem or "unnamed") + ext
    return name


def classify_doc(policy: dict[str, Any], relpath: str) -> tuple[str, str]:
    """按工单模板做可解释打分；关键词优先于扩展名，保留策略顺序。"""
    lower = relpath.lower()
    ext = os.path.splitext(lower)[1]
    best_id = policy["default_category"]
    best_dir = next((c["dir"] for c in policy["template"] if c["id"] == best_id), policy["template"][-1]["dir"])
    best_score = 0
    for cat in policy["template"]:
        score = 0
        for kw in cat["keywords"]:
            if kw and kw.lower() in lower:
                score += 10 + min(len(kw), 8)
        if ext and ext in cat["extensions"]:
            score += 5
        if score > best_score:
            best_score = score
            best_id = cat["id"]
            best_dir = cat["dir"]
    return best_id, best_dir


def match_patterns(relpath: str, patterns: Iterable[str]) -> str | None:
    for pat in patterns:
        pat = str(pat)
        if pat.endswith("/") and (relpath == pat[:-1] or relpath.startswith(pat)):
            return pat
        if fnmatch.fnmatchcase(relpath, pat) or fnmatch.fnmatchcase(os.path.basename(relpath), pat):
            return pat
    return None


def discover_inputs(
    input_root: Path,
    policy: dict[str, Any],
    reserved_rels: set[str],
    skip_roots: list[Path],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """不跟随符号链接的盘点。返回 inventory, readable candidates, issues。"""
    inventory: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    input_root = input_root.resolve()
    skip_resolved = [p.resolve() for p in skip_roots]

    def issue(code: str, rel: str, severity: str, message: str) -> None:
        issues.append({"code": code, "path": rel, "severity": severity, "message": message})

    def record_denied(abs_path: Path, rel: str, rule: str) -> None:
        """只读 lstat 记录拒绝项静态属性；绝不 scandir/open 该路径或其子树。"""
        meta: dict[str, Any] = {"path": rel}
        kind = "unknown"
        try:
            st = os.lstat(abs_path)
            mode = oct(stat.S_IMODE(st.st_mode))
            meta.update({"size": st.st_size, "mtime_ns": st.st_mtime_ns, "mode": mode})
            if stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISLNK(st.st_mode):
                kind = "symlink"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
        except OSError:
            pass
        inventory.append({**meta, "kind": kind, "included": False, "reason": "permission_denied", "status": "skipped", "permission_checked": True, "rule": rule, "denial_wins": True})
        if kind == "dir":
            issue("permission_denied", rel, "blocking", "工单拒绝访问（denied_paths/materials.access=denied/deny_read）命中目录；拒绝优先，未列举该目录，子树条目数未知")
        else:
            issue("permission_denied", rel, "blocking", "工单拒绝访问（denied_paths/materials.access=denied/deny_read）；拒绝优先，未打开、未哈希、未建立索引")

    def walk(abs_dir: Path, rel_dir: str) -> None:
        # 先合并权限再列举：拒绝目录时连 scandir 都不调用，整棵子树不进入候选。
        if rel_dir:
            deny_rule = is_path_denied(policy, rel_dir)
            if deny_rule:
                record_denied(abs_dir, rel_dir, deny_rule)
                return
        if not has_read_permission(abs_dir, is_dir=True):
            inventory.append({"path": rel_dir or ".", "kind": "dir", "included": False, "reason": "permission_denied", "status": "skipped"})
            issue("permission_denied", rel_dir or ".", "blocking", "目录无读取/遍历权限，未尝试列举；其内部文件数未知")
            return
        try:
            entries = sorted(os.scandir(abs_dir), key=lambda e: normalize_name(e.name))
        except OSError as exc:
            inventory.append({"path": rel_dir or ".", "kind": "dir", "included": False, "reason": "list_failed", "status": "skipped"})
            issue("directory_list_failed", rel_dir or ".", "blocking", f"列举目录失败：{type(exc).__name__}")
            return
        for entry in entries:
            name = normalize_name(entry.name)
            rel = f"{rel_dir}/{name}" if rel_dir else name
            abs_path = Path(entry.path)
            # 拒绝优先于打开、哈希、递归和 stat 以外的任何访问；目录在 scandir 前已拦截。
            deny_rule = is_path_denied(policy, rel)
            if deny_rule:
                record_denied(abs_path, rel, deny_rule)
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                inventory.append({"path": rel, "kind": "unknown", "included": False, "reason": "stat_failed", "status": "skipped"})
                issue("stat_failed", rel, "blocking", "无法读取文件属性，未尝试打开")
                continue
            mode = oct(stat.S_IMODE(st.st_mode))
            meta = {"path": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "mode": mode}
            if stat.S_ISLNK(st.st_mode):
                inventory.append({**meta, "kind": "symlink", "included": False, "reason": "symlink_not_followed", "status": "skipped"})
                issue("symlink_not_followed", rel, "blocking", "按安全边界未跟随符号链接，不读取链接目标")
                continue
            if stat.S_ISDIR(st.st_mode):
                if any(is_same_or_child(abs_path, skip) for skip in skip_resolved) or name in (".git", "__pycache__"):
                    inventory.append({**meta, "kind": "dir", "included": False, "reason": "control_directory", "status": "skipped"})
                    continue
                inventory.append({**meta, "kind": "dir", "included": False, "reason": "directory", "status": "container"})
                walk(abs_path, rel)
                continue
            if not stat.S_ISREG(st.st_mode):
                inventory.append({**meta, "kind": "special", "included": False, "reason": "not_regular_file", "status": "skipped"})
                issue("not_regular_file", rel, "blocking", "不是普通文件，未读取")
                continue
            if rel in reserved_rels:
                inventory.append({**meta, "kind": "file", "included": False, "reason": "control_file", "status": "excluded"})
                continue
            denied_pat = match_patterns(rel, policy.get("exclude", []))
            if denied_pat:
                inventory.append({**meta, "kind": "file", "included": False, "reason": "policy_excluded", "status": "excluded", "rule": denied_pat})
                continue
            if not has_read_permission(abs_path):
                inventory.append({**meta, "kind": "file", "included": False, "reason": "permission_denied", "status": "skipped", "permission_checked": True})
                issue("permission_denied", rel, "blocking", "读取权限检查未通过，未尝试打开或哈希")
                continue
            row = {**meta, "kind": "file", "included": True, "reason": "candidate", "status": "discovered", "permission_checked": True}
            inventory.append(row)
            candidates.append(row)

    walk(input_root, "")
    return inventory, candidates, issues


def hash_candidates(
    input_root: Path,
    inventory: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    looked_up = {row["path"]: row for row in inventory if row.get("included") and row.get("kind") == "file"}
    hashed: list[dict[str, Any]] = []
    for rel, row in sorted(looked_up.items()):
        path = input_root / Path(*PurePosixPath(rel).parts)
        try:
            digest, size = sha256_file(path)
        except OSError as exc:
            row.update({"included": False, "status": "hash_failed", "reason": "read_failed"})
            issues.append({"code": "read_failed", "path": rel, "severity": "blocking", "message": f"权限预检通过但读取失败：{type(exc).__name__}"})
            continue
        if size != row.get("size"):
            row.update({"included": False, "status": "hash_failed", "reason": "size_changed"})
            issues.append({"code": "size_changed", "path": rel, "severity": "blocking", "message": "哈希时大小与盘点不同，资料可能正在变化"})
            continue
        row.update({"sha256": digest, "status": "hashed"})
        hashed.append({"path": rel, "sha256": digest, "size": size, "mtime_ns": row["mtime_ns"], "mode": row["mode"]})
    return hashed


def copy_hash_stage(source: Path, destination: Path) -> tuple[str, int]:
    """复制并边写边算哈希；调用者此前已完成读取权限检查。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    total = 0
    with open(source, "rb") as src, open(destination, "wb") as dst:
        while True:
            chunk = src.read(SHA_CHUNK)
            if not chunk:
                break
            dst.write(chunk)
            digest.update(chunk)
            total += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    return digest.hexdigest(), total


def retention_for(policy: dict[str, Any], category_dir: str) -> str:
    ret = policy.get("retention") or {}
    by_cat = ret.get("by_category") if isinstance(ret, dict) else None
    if isinstance(by_cat, dict) and isinstance(by_cat.get(category_dir), str):
        return by_cat[category_dir]
    if isinstance(ret, dict) and isinstance(ret.get("default"), str):
        return ret["default"]
    if isinstance(ret, str):
        return ret
    return "未指定"


def allocate_destination(
    output_root: Path,
    category_dir: str,
    original_name: str,
    digest: str,
) -> tuple[str, str]:
    """返回 (library 相对路径, 动作 reuse|new)。绝不覆盖不同内容。"""
    lib = output_root / "library"
    if lib.is_symlink():
        raise StewardError("output/library 是符号链接，拒绝写入")
    lib.mkdir(parents=True, exist_ok=True)
    safe_mkdir_under(lib, category_dir)
    base = sanitize_basename(original_name)
    stem, ext = os.path.splitext(base)
    if len(ext.encode("utf-8")) > 24:
        stem, ext = base, ""
    candidates = [base, f"{stem}__{digest[:8]}{ext}"]
    candidates += [f"{stem}__{digest[:8]}-{n}{ext}" for n in range(2, 1000)]
    for name in candidates:
        rel = f"library/{category_dir}/{name}"
        target = safe_join_under(output_root, rel)
        if target.parent.is_symlink() or target.is_symlink():
            raise StewardError(f"目标路径含符号链接：{rel}")
        if not target.exists():
            return rel, "new"
        if target.is_file():
            try:
                existing, _ = sha256_file(target)
            except OSError:
                continue
            if existing == digest:
                return rel, "reuse"
        # 同名不同内容：继续尝试带哈希后缀的新名，保留双方
    raise StewardError(f"无法为 {base} 分配不冲突的落库名")


def relative_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def add_operation(operations: list[dict[str, Any]], action: str, target: str, result: str, **details: Any) -> None:
    operations.append({"at": now_utc(), "action": action, "target": target, "result": result, **details})


def write_deliverables(output_root: Path) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for path in sorted(output_root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(output_root).as_posix()
        if rel in ("deliverables.json", "verification_report.json", "repair_log.json", "handoff_acceptance.json", "handoff.md") or rel.startswith(".staging/"):
            continue
        digest, size = sha256_file(path)
        rows.append({"path": rel, "sha256": digest, "size": size})
    doc = {"schema": 1, "generated_at": now_utc(), "excluded": ["deliverables.json", "verification_report.json", "repair_log.json", "handoff_acceptance.json", "handoff.md", ".staging/"], "files": rows}
    dump_json(output_root / "deliverables.json", doc)
    return doc


def safe_rmtree_under(root: Path, target: Path) -> None:
    root = root.resolve()
    if target.is_symlink():
        target.unlink()
        return
    if not is_same_or_child(target, root) or target.resolve() == root:
        raise StewardError(f"拒绝清理根目录外路径：{target}")
    if target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
