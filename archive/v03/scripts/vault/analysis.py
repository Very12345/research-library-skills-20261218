"""正文抽取、逐字段出处、别名与明确证据驱动的版本差异。"""
from __future__ import annotations

import csv
import difflib
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from . import core

TEXT_EXTS = {".txt", ".md", ".markdown", ".rst", ".tex", ".log", ".ini", ".cfg", ".py", ".r", ".m", ".jl", ".sql"}
MARKUP_EXTS = {".html", ".htm", ".xml", ".yaml", ".yml", ".json", ".jsonl"}
TABULAR_EXTS = {".csv", ".tsv"}
OOXML_EXTS = {".docx", ".xlsx", ".pptx"}
PDF_EXTS = {".pdf"}
BINARY_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp", ".svg", ".eps", ".zip", ".gz", ".tgz", ".7z", ".rar", ".parquet", ".h5", ".hdf5", ".npy", ".npz", ".dta", ".sav", ".pkl", ".pickle", ".doc", ".xls", ".ppt", ".mp3", ".mp4", ".wav"}
SIDECAR_RE = re.compile(r"(?i)(metadata|meta|aliases?|versions?|admin|元数据|别名|版本|行政|说明)")
ALLOWED_FIELDS = ("title", "authors", "year", "version", "work_id", "aliases")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _warn(issues: list[dict[str, Any]], code: str, path: str, message: str, severity: str = "warning") -> None:
    issues.append({"code": code, "path": path, "severity": severity, "message": message})


def decode_text(data: bytes) -> tuple[str | None, str | None]:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            pass
    if b"\x00" in data[:4096]:
        return None, None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    text = data.decode("latin-1")
    printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in text) / max(1, len(text))
    if printable >= 0.9:
        return text, "latin-1-fallback"
    return None, None


def _segments_from_lines(text: str) -> list[dict[str, str]]:
    segs = []
    for idx, line in enumerate(text.splitlines(), start=1):
        if line.strip():
            segs.append({"locator": f"L{idx}", "text": line})
    return segs


def _parse_simple_value(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value[0:1] in ('"', "'") and value[-1:] == value[0:1]:
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        try:
            parsed = json.loads(value.replace("'", '"'))
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
    if ";" in value or "；" in value:
        return [x.strip() for x in re.split(r"[;；]", value) if x.strip()]
    return value


def _norm_field_value(field: str, value: Any) -> Any:
    if field in ("authors", "aliases"):
        if isinstance(value, list):
            parts = [str(x).strip() for x in value]
        else:
            parts = [x.strip() for x in re.split(r"[;；,，、]", str(value)) if x.strip()]
        return list(dict.fromkeys(p for p in parts if p))
    if field == "year":
        m = re.search(r"(?:19|20)\d{2}", str(value))
        return int(m.group(0)) if m else str(value).strip()
    if isinstance(value, list):
        return "; ".join(str(x) for x in value)
    return str(value).strip()


def _add_field(fields: dict[str, list[dict[str, Any]]], field: str, value: Any, locator: str, quote: str, method: str) -> None:
    if field not in ALLOWED_FIELDS or value in (None, "", []):
        return
    fields.setdefault(field, []).append(
        {"value": _norm_field_value(field, value), "locator": locator, "quote": quote[:500], "method": method}
    )


def _frontmatter_fields(text: str, fields: dict[str, list[dict[str, Any]]]) -> None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return
    end = None
    for i in range(1, min(len(lines), 160)):
        if lines[i].strip() in ("---", "..."):
            end = i
            break
    if end is None:
        return
    for i in range(1, end):
        line = lines[i]
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        key, raw = line.split(":", 1)
        key = key.strip().lower().replace("-", "_")
        mapping = {
            "title": "title",
            "author": "authors",
            "authors": "authors",
            "creator": "authors",
            "year": "year",
            "date": "year",
            "version": "version",
            "work_id": "work_id",
            "document_id": "work_id",
            "series_id": "work_id",
            "aliases": "aliases",
            "alias": "aliases",
            "曾用名": "aliases",
            "别名": "aliases",
            "版本": "version",
            "标题": "title",
            "作者": "authors",
            "年份": "year",
        }
        if key in mapping:
            _add_field(fields, mapping[key], _parse_simple_value(raw), f"frontmatter:L{i + 1}", line.strip(), "frontmatter")


def _json_fields(obj: Any, fields: dict[str, list[dict[str, Any]]], locator_prefix: str = "json") -> None:
    if not isinstance(obj, dict):
        return
    containers = [obj]
    for k in ("metadata", "meta", "fields"):
        if isinstance(obj.get(k), dict):
            containers.append(obj[k])
    for container in containers:
        for key, value in container.items():
            low = str(key).lower().replace("-", "_")
            mapping = {
                "title": "title",
                "author": "authors",
                "authors": "authors",
                "creator": "authors",
                "year": "year",
                "version": "version",
                "work_id": "work_id",
                "document_id": "work_id",
                "series_id": "work_id",
                "aliases": "aliases",
                "alias": "aliases",
                "曾用名": "aliases",
                "别名": "aliases",
            }
            if low in mapping:
                quote = json.dumps(value, ensure_ascii=False)
                _add_field(fields, mapping[low], value, f"{locator_prefix}:{key}", quote, "json-field")


def _extract_ooxml(path: Path, ext: str, limit: int) -> tuple[str, list[dict[str, str]], str, list[str]]:
    segments: list[dict[str, str]] = []
    fields: dict[str, list[dict[str, Any]]] = {}
    warnings: list[str] = []
    truncated = False
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        if ext == ".docx":
            if "docProps/core.xml" in names:
                try:
                    root = ET.fromstring(zf.read("docProps/core.xml"))
                    for node in root.iter():
                        tag = _local(node.tag)
                        val = (node.text or "").strip()
                        if not val:
                            continue
                        if tag == "title":
                            _add_field(fields, "title", val, "docProps/core.xml:dc:title", val, "core-properties")
                        elif tag == "creator":
                            _add_field(fields, "authors", val, "docProps/core.xml:dc:creator", val, "core-properties")
                        elif tag in ("created", "modified"):
                            _add_field(fields, "year", val, f"docProps/core.xml:dcterms:{tag}", val, "core-properties")
                except ET.ParseError:
                    warnings.append("docProps/core.xml 解析失败")
            xml_parts = [n for n in zf.namelist() if re.match(r"word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$", n)]
            total = 0
            pidx = 0
            for part in sorted(xml_parts):
                try:
                    root = ET.fromstring(zf.read(part))
                except (ET.ParseError, OSError):
                    warnings.append(f"{part} 解析失败")
                    continue
                for p in root.iter():
                    if _local(p.tag) != "p":
                        continue
                    texts = [(t.text or "") for t in p.iter() if _local(t.tag) in ("t", "delText")]
                    txt = "".join(texts).strip()
                    if not txt:
                        continue
                    pidx += 1
                    total += len(txt)
                    if total > limit:
                        truncated = True
                        break
                    segments.append({"locator": f"{part}:p{pidx}", "text": txt})
                if truncated:
                    break
            text = "\n".join(s["text"] for s in segments)
            if segments and "title" not in fields:
                # 仅当首段具有显式标题样式时才作为标题证据。
                try:
                    root = ET.fromstring(zf.read("word/document.xml"))
                    for p in root.iter():
                        if _local(p.tag) != "p":
                            continue
                        style = next((x.attrib.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val", "") for x in p.iter() if _local(x.tag) == "pStyle"), "")
                        txt = "".join((t.text or "") for t in p.iter() if _local(t.tag) == "t").strip()
                        if txt and style.lower().startswith("heading"):
                            _add_field(fields, "title", txt, "word/document.xml:p1(style=heading)", txt, "ooxml-heading")
                        break
                except (ET.ParseError, KeyError):
                    pass
            return text, segments, "docx-ooxml", warnings
        if ext == ".xlsx":
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                try:
                    sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                    for si in sroot.iter():
                        if _local(si.tag) == "si":
                            shared.append("".join((t.text or "") for t in si.iter() if _local(t.tag) == "t"))
                except ET.ParseError:
                    warnings.append("sharedStrings.xml 解析失败")
            sheet_names: dict[str, str] = {}
            if "xl/workbook.xml" in names:
                try:
                    wb = ET.fromstring(zf.read("xl/workbook.xml"))
                    for sn in wb.iter():
                        if _local(sn.tag) == "sheet":
                            rid = next((v for k, v in sn.attrib.items() if _local(k) == "id"), "")
                            sheet_names["xl/worksheets/sheet" + str(len(sheet_names) + 1) + ".xml"] = sn.attrib.get("name", rid or "sheet")
                except ET.ParseError:
                    warnings.append("workbook.xml 解析失败")
            sheets = sorted(n for n in zf.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
            total = 0
            for sheet in sheets:
                sname = sheet_names.get(sheet, Path(sheet).stem)
                try:
                    root = ET.fromstring(zf.read(sheet))
                except (ET.ParseError, OSError):
                    warnings.append(f"{sheet} 解析失败")
                    continue
                for row in root.iter():
                    if _local(row.tag) != "row":
                        continue
                    vals: list[str] = []
                    for cell in row:
                        if _local(cell.tag) != "c":
                            continue
                        ctype = cell.attrib.get("t", "")
                        if ctype == "inlineStr":
                            val = "".join((t.text or "") for t in cell.iter() if _local(t.tag) == "t")
                        else:
                            v = next((c for c in cell if _local(c.tag) == "v"), None)
                            val = (v.text or "") if v is not None else ""
                            if ctype == "s":
                                try:
                                    val = shared[int(val)]
                                except (ValueError, IndexError):
                                    pass
                        vals.append(val)
                    txt = "\t".join(vals).strip()
                    if not txt:
                        continue
                    if total + len(txt) > limit:
                        truncated = True
                        break
                    total += len(txt)
                    rnum = row.attrib.get("r", str(len(segments) + 1))
                    segments.append({"locator": f"sheet:{sname}!row:{rnum}", "text": txt})
                if truncated:
                    break
            return "\n".join(s["text"] for s in segments), segments, "xlsx-ooxml", warnings
        if ext == ".pptx":
            slides = sorted((n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
            total = 0
            for idx, slide in enumerate(slides, start=1):
                try:
                    root = ET.fromstring(zf.read(slide))
                except (ET.ParseError, OSError):
                    warnings.append(f"{slide} 解析失败")
                    continue
                for pidx, p in enumerate((x for x in root.iter() if _local(x.tag) == "p"), start=1):
                    txt = "".join((t.text or "") for t in p.iter() if _local(t.tag) == "t").strip()
                    if not txt:
                        continue
                    if total + len(txt) > limit:
                        truncated = True
                        break
                    total += len(txt)
                    segments.append({"locator": f"ppt/slides/slide{idx}.xml:p{pidx}", "text": txt})
                if truncated:
                    break
            return "\n".join(s["text"] for s in segments), segments, "pptx-ooxml", warnings
    raise core.StewardError("未知 OOXML 类型")


def _extract_pdf(path: Path, limit: int) -> tuple[str, list[dict[str, str]], str, list[str], str]:
    warnings: list[str] = []
    exe = shutil.which("pdftotext")
    text = ""
    method = "pdftotext" if exe else "stdlib-limited"
    if exe:
        try:
            cp = subprocess.run([exe, "-layout", str(path), "-"], capture_output=True, timeout=30)
            if cp.returncode == 0 and cp.stdout:
                text = cp.stdout.decode("utf-8", errors="replace")
            else:
                warnings.append(f"pdftotext 返回 {cp.returncode}，尝试内置有限解析")
        except (OSError, subprocess.TimeoutExpired) as exc:
            warnings.append(f"pdftotext 不可用或超时：{type(exc).__name__}")
    if not text.strip():
        # 标准库有限回退：只解压 FlateDecode 内容流并提取简单 Tj/TJ 文本。
        import zlib
        try:
            raw = path.read_bytes()[: limit * 4]
            parts: list[str] = []
            for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.S):
                data = m.group(1)
                try:
                    data = zlib.decompress(data)
                except Exception:
                    pass
                for sm in re.finditer(rb"\((?:\\.|[^\\()])*\)\s*Tj", data):
                    token = sm.group(0)
                    lit = token[: token.rfind(b")") + 1]
                    s = lit[1:-1].replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
                    parts.append(s.decode("latin-1", errors="replace"))
                if parts:
                    break
            text = "\n".join(parts)
            method = "stdlib-limited"
        except OSError:
            raise
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    pages = text.split("\f")
    segs: list[dict[str, str]] = []
    for i, page in enumerate(pages, start=1):
        if page.strip():
            segs.append({"locator": f"page:{i}", "text": page.strip()[:limit]})
    out_text = "\n".join(s["text"] for s in segs)[:limit]
    status_note = "ok" if segs else "needs_ocr"
    if not segs:
        warnings.append("未抽取到可读文本；可能是扫描件/图像型 PDF，未做 OCR")
    return out_text, segs, method, warnings, status_note


def extract_document(path: Path, rel: str, doc_id: str, source_rel: str, max_bytes: int = 8 * 1024 * 1024) -> dict[str, Any]:
    ext = Path(rel).suffix.lower()
    rec: dict[str, Any] = {
        "doc_id": doc_id,
        "library_relpath": rel,
        "source_relpath": source_rel,
        "format": ext.lstrip(".") or "unknown",
        "status": "error",
        "method": None,
        "charset": None,
        "char_count": 0,
        "truncated": False,
        "warnings": [],
        "segments": [],
        "fields": {},
        "text": "",
    }
    try:
        size = os.lstat(path).st_size
        if ext in BINARY_EXTS or size > 64 * 1024 * 1024 and ext not in OOXML_EXTS | PDF_EXTS:
            rec["status"] = "unsupported_binary"
            rec["warnings"].append("二进制或非文本格式不内置解析；文件已原样归位，字段仅来自工单/附属表（若有）")
            return rec
        fields: dict[str, list[dict[str, Any]]] = {}
        if ext in PDF_EXTS:
            text, segs, method, warns, status = _extract_pdf(path, max_bytes)
            rec.update({"text": text, "segments": segs, "method": method, "warnings": warns, "status": status})
        elif ext in OOXML_EXTS:
            text, segs, method, warns = _extract_ooxml(path, ext, max_bytes)
            rec.update({"text": text[:max_bytes], "segments": segs, "method": method, "warnings": warns, "status": "ok" if segs else "empty", "truncated": sum(len(s["text"]) for s in segs) > max_bytes})
            # OOXML 核心字段由独立函数再解析（避免把正文误作字段）。
            if ext == ".docx":
                rec["fields"] = _ooxml_fields(path)
        elif ext in TABULAR_EXTS:
            with open(path, "rb") as fh:
                data = fh.read(max_bytes + 1)
            truncated = len(data) > max_bytes
            data = data[:max_bytes]
            text, charset = decode_text(data)
            if text is None:
                rec["status"] = "error"
                rec["warnings"].append("表格文本无法以 UTF-8/GB18030 解码")
                return rec
            delimiter = "\t" if ext == ".tsv" else ","
            rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
            segs = [{"locator": f"row:{i}", "text": "\t".join(row)} for i, row in enumerate(rows, start=1) if any(cell.strip() for cell in row)]
            rec.update({"text": text, "segments": segs, "charset": charset, "method": "csv", "truncated": truncated, "status": "ok", "warnings": ["超过抽取上限，仅索引截断部分"] if truncated else []})
        elif ext in TEXT_EXTS | MARKUP_EXTS:
            with open(path, "rb") as fh:
                data = fh.read(max_bytes + 1)
            truncated = len(data) > max_bytes
            data = data[:max_bytes]
            text, charset = decode_text(data)
            if text is None:
                rec["status"] = "unsupported_binary"
                rec["warnings"].append("内容含二进制字节或不是可判定文本编码，未建立正文索引")
                return rec
            rec.update({"text": text, "segments": _segments_from_lines(text), "charset": charset, "method": "text", "truncated": truncated, "status": "ok" if text.strip() else "empty", "warnings": ["超过抽取上限，仅索引截断部分"] if truncated else []})
            _frontmatter_fields(text, fields)
            if ext == ".json":
                try:
                    _json_fields(json.loads(text), fields)
                except ValueError:
                    pass
            if ext in (".md", ".markdown", ".html", ".htm") and "title" not in fields:
                if ext.startswith(".htm"):
                    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
                    if m:
                        val = re.sub(r"\s+", " ", m.group(1)).strip()
                        _add_field(fields, "title", val, "html:title", m.group(0)[:300], "html-title")
                else:
                    for i, line in enumerate(text.splitlines(), start=1):
                        m = re.match(r"^#\s+(.+?)\s*#*$", line)
                        if m:
                            _add_field(fields, "title", m.group(1), f"markdown:L{i}", line.strip(), "markdown-heading")
                            break
            rec["fields"] = fields
        else:
            # 无扩展名/未知扩展名：先尝试 UTF-8，不可判定时如实标二进制。
            with open(path, "rb") as fh:
                data = fh.read(max_bytes + 1)
            text, charset = decode_text(data[:max_bytes])
            if text is None:
                rec["status"] = "unsupported_binary"
                rec["warnings"].append("未知扩展名且内容非可判定文本，未建立索引")
                return rec
            rec.update({"text": text, "segments": _segments_from_lines(text), "charset": charset, "method": "text-by-content", "truncated": len(data) > max_bytes, "status": "ok" if text.strip() else "empty"})
        rec["char_count"] = len(rec["text"])
        return rec
    except (OSError, zipfile.BadZipFile, ET.ParseError, core.StewardError, ValueError) as exc:
        rec["status"] = "error"
        rec["warnings"].append(f"解析失败：{type(exc).__name__}: {str(exc)[:160]}")
        return rec


def _ooxml_fields(path: Path) -> dict[str, list[dict[str, Any]]]:
    fields: dict[str, list[dict[str, Any]]] = {}
    try:
        with zipfile.ZipFile(path) as zf:
            if "docProps/core.xml" in zf.namelist():
                root = ET.fromstring(zf.read("docProps/core.xml"))
                for node in root.iter():
                    tag = _local(node.tag)
                    val = (node.text or "").strip()
                    if tag == "title" and val:
                        _add_field(fields, "title", val, "docProps/core.xml:dc:title", val, "core-properties")
                    elif tag == "creator" and val:
                        _add_field(fields, "authors", val, "docProps/core.xml:dc:creator", val, "core-properties")
                    elif tag in ("created", "modified") and val:
                        _add_field(fields, "year", val, f"docProps/core.xml:dcterms:{tag}", val, "core-properties")
    except Exception:
        pass
    return fields


def _ref_index(result: dict[str, Any]) -> dict[str, set[str]]:
    refs: dict[str, set[str]] = defaultdict(set)
    for e in result.get("entries", []):
        for key in (e["source_relpath"], os.path.basename(e["source_relpath"]), os.path.splitext(os.path.basename(e["source_relpath"]))[0], e["entry_id"], e["doc_id"]):
            refs[str(key).lower()].add(e["doc_id"])
    for d in result.get("documents", []):
        refs[d["doc_id"].lower()].add(d["doc_id"])
    return refs


def _resolve_ref(refs: dict[str, set[str]], value: Any) -> tuple[str | None, str | None]:
    if value is None:
        return None, "empty-reference"
    key = str(value).strip().replace("\\", "/").lower()
    if key in refs and len(refs[key]) == 1:
        return next(iter(refs[key])), None
    base = os.path.basename(key)
    if base in refs and len(refs[base]) == 1:
        return next(iter(refs[base])), None
    stem = os.path.splitext(base)[0]
    if stem in refs and len(refs[stem]) == 1:
        return next(iter(refs[stem])), None
    return None, "unresolved-or-ambiguous-reference"


def _iter_sidecar_rows(rel: str, text: str) -> list[tuple[dict[str, Any], str]]:
    """把 JSON/CSV 附属表归一为 (record, locator) 序列。"""
    ext = Path(rel).suffix.lower()
    out: list[tuple[dict[str, Any], str]] = []
    if ext == ".json":
        try:
            obj = json.loads(text)
        except ValueError:
            return []
        if isinstance(obj, list):
            for i, row in enumerate(obj):
                if isinstance(row, dict):
                    out.append((row, f"json:item{i}"))
        elif isinstance(obj, dict):
            for key in ("documents", "records", "items"):
                if isinstance(obj.get(key), list):
                    for i, row in enumerate(obj[key]):
                        if isinstance(row, dict):
                            out.append((row, f"json:{key}[{i}]"))
                    return out
            # 形态：{ "文件": {"title": "...", "aliases": [...]}}
            for key, val in obj.items():
                if isinstance(val, dict):
                    out.append(({"target": key, **val}, f"json:{key}"))
            if not out:
                out.append((obj, "json:root"))
    elif ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delim))
        long_form = rows and {"target", "field", "value"}.issubset(set(rows[0].keys()))
        if long_form:
            grouped: dict[str, dict[str, Any]] = {}
            wher: dict[str, str] = {}
            for i, row in enumerate(rows, start=2):
                target = row.get("target") or row.get("path") or ""
                field = (row.get("field") or "").strip().lower()
                if field in ALLOWED_FIELDS and target:
                    rec = grouped.setdefault(target, {"target": target})
                    rec[field] = row.get("value") or ""
                    wher.setdefault(target, f"csv:row{i}")
            for target, rec in grouped.items():
                out.append((rec, wher[target]))
        else:
            for i, row in enumerate(rows, start=2):
                out.append((dict(row), f"csv:row{i}"))
    return out


def _provenance_from_fields(doc_id: str, fields: dict[str, list[dict[str, Any]]], source_rel: str, source_kind: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for field, items in fields.items():
        seen: set[tuple[str, str, str]] = set()
        for it in items:
            key = (field, str(it.get("locator")), str(it.get("quote")))
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "doc_id": doc_id,
                    "field": field,
                    "value": it.get("value"),
                    "source": source_rel,
                    "source_kind": source_kind,
                    "locator": it.get("locator"),
                    "quote": it.get("quote"),
                    "method": it.get("method"),
                    "status": "explicit",
                }
            )
    return rows


def _merge_fields(fields: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for field, items in fields.items():
        vals = [it["value"] for it in items if it.get("value") not in (None, "", [])]
        if field in ("authors", "aliases"):
            flat: list[str] = []
            for val in vals:
                flat.extend(val if isinstance(val, list) else [str(val)])
            merged[field] = list(dict.fromkeys(str(x) for x in flat if str(x).strip()))
        elif vals:
            merged[field] = vals[0]
    return merged


def enrich_metadata(
    result: dict[str, Any],
    inp: Path,
    out: Path,
    policy: dict[str, Any],
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    docs = [d for d in result["documents"] if d.get("library_relpath")]
    max_bytes = int(policy.get("max_extract_bytes") or 8 * 1024 * 1024)
    refs = _ref_index(result)
    extraction_rows: list[dict[str, Any]] = []
    segment_rows: list[dict[str, Any]] = []
    field_prov: list[dict[str, Any]] = []
    metadocs: list[dict[str, Any]] = []
    rec_by_doc: dict[str, dict[str, Any]] = {}
    for d in docs:
        doc_id = d["doc_id"]
        libpath = out / Path(*d["library_relpath"].split("/"))
        rec = extract_document(libpath, d["library_relpath"], doc_id, d["canonical_source"], max_bytes=max_bytes)
        rec_by_doc[doc_id] = rec
        fields: dict[str, list[dict[str, Any]]] = {k: list(v) for k, v in rec.get("fields", {}).items()}
        # 原生字段来源记录使用输入相对路径，便于回查原件；定位符指向解析器实际读到的部分。
        field_prov.extend(_provenance_from_fields(doc_id, fields, d["canonical_source"], "document"))
        d["extraction_status"] = rec["status"]
        d["extraction_method"] = rec["method"]
        d["char_count"] = rec["char_count"]
        d["truncated"] = bool(rec.get("truncated"))
        if rec["status"] in ("error", "needs_ocr", "unsupported_binary", "empty"):
            msg = f"{rec['status']}：{d['canonical_source']}（{'；'.join(rec['warnings'])[:200]}）"
            warnings.append(msg)
            if rec["status"] == "error":
                _warn(issues, "extraction_failed", d["canonical_source"], msg)
            elif rec["status"] == "needs_ocr":
                _warn(issues, "needs_ocr", d["canonical_source"], msg)
            elif rec["status"] == "unsupported_binary":
                _warn(issues, "unsupported_binary", d["canonical_source"], msg, "info")
        for i, seg in enumerate(rec["segments"]):
            segment_rows.append({"doc_id": doc_id, "seq": i, "locator": seg["locator"], "text": seg["text"], "text_sha256": core.sha256_text(seg["text"]), "chars": len(seg["text"])})
        extraction_rows.append({k: v for k, v in rec.items() if k not in ("segments", "fields", "text")} | {"segment_count": len(rec["segments"])})

    # 结构化附属表：只有文件名明确像元数据/别名表时才按字段映射处理，不猜测普通数据表语义。
    for d in docs:
        base = os.path.basename(d["canonical_source"])
        if not SIDECAR_RE.search(base) or Path(base).suffix.lower() not in (".json", ".csv", ".tsv"):
            continue
        rec = rec_by_doc.get(d["doc_id"])
        if not rec or not rec.get("text"):
            continue
        for row, locator in _iter_sidecar_rows(base, rec["text"]):
            target = row.get("target") or row.get("path") or row.get("source_relpath") or row.get("file") or row.get("doc_id") or row.get("id")
            doc_id, why = _resolve_ref(refs, target)
            if not doc_id:
                _warn(issues, "sidecar_" + (why or "unresolved"), base, f"附属表 {locator} 的目标 {target!r} 无法唯一解析，未应用字段")
                continue
            fields2: dict[str, list[dict[str, Any]]] = {}
            for key, value in row.items():
                low = str(key).strip().lower().replace("-", "_")
                mapping = {"title": "title", "author": "authors", "authors": "authors", "creator": "authors", "year": "year", "date": "year", "version": "version", "work_id": "work_id", "document_id": "work_id", "series_id": "work_id", "aliases": "aliases", "alias": "aliases", "曾用名": "aliases", "别名": "aliases", "标题": "title", "作者": "authors", "年份": "year", "版本": "version"}
                if low in mapping:
                    _add_field(fields2, mapping[low], value, f"{locator}.{key}", f"{key}: {value}", "sidecar-" + Path(base).suffix.lstrip("."))
            if not fields2:
                continue
            target_doc = next((x for x in docs if x["doc_id"] == doc_id), None)
            if target_doc is None:
                continue
            # 合并到该文档的字段与出处。
            existing = next((m for m in metadocs if m["doc_id"] == doc_id), None)
            if existing is None:
                existing = {"doc_id": doc_id, "library_relpath": target_doc["library_relpath"], "fields": {}, "provenance": []}
                # 原生字段先放入。
                native_fields = rec_by_doc[doc_id].get("fields", {}) if doc_id in rec_by_doc else {}
                existing["fields"] = _merge_fields(native_fields)
                existing["provenance"] = [p for p in field_prov if p["doc_id"] == doc_id and p["source_kind"] == "document"]
                metadocs.append(existing)
            combined: dict[str, list[dict[str, Any]]] = {}
            for p in existing["provenance"]:
                combined.setdefault(p["field"], []).append({"value": p["value"], "locator": p["locator"], "quote": p["quote"], "method": p["method"]})
            for p in _provenance_from_fields(doc_id, fields2, d["canonical_source"], "sidecar"):
                combined.setdefault(p["field"], []).append({"value": p["value"], "locator": p["locator"], "quote": p["quote"], "method": p["method"]})
                # 替换 target 名称：附属表来源是当前 sidecar 文档，而非被描述目标文档。
                field_prov.append(p)
            existing["fields"] = _merge_fields(combined)
            existing["provenance"] = [p for p in field_prov if p["doc_id"] == doc_id]
        # 重建元数据列表中的 provenance 引用
    # 组装每个文档的元数据（包括只有原生字段的文档）
    all_mds: list[dict[str, Any]] = []
    for d in docs:
        doc_id = d["doc_id"]
        existing = next((m for m in metadocs if m["doc_id"] == doc_id), None)
        if existing is None:
            fields = _merge_fields(rec_by_doc[doc_id].get("fields", {}))
            existing = {"doc_id": doc_id, "library_relpath": d["library_relpath"], "fields": fields, "provenance": [p for p in field_prov if p["doc_id"] == doc_id and p["source_kind"] == "document"]}
        else:
            existing["provenance"] = [p for p in field_prov if p["doc_id"] == doc_id]
        existing["extraction_status"] = rec_by_doc[doc_id]["status"]
        existing["extraction_warnings"] = rec_by_doc[doc_id].get("warnings", [])
        all_mds.append(existing)
        for key in ("title", "authors", "year", "version", "work_id", "aliases"):
            if key in existing["fields"]:
                d[key] = existing["fields"][key]

    manifests = out / "manifests"
    core.dump_jsonl(manifests / "extraction.jsonl", extraction_rows)
    core.dump_jsonl(manifests / "segments.jsonl", segment_rows)
    core.dump_jsonl(manifests / "field_provenance.jsonl", field_prov)
    core.dump_json(manifests / "field_provenance.json", {"schema": 1, "fields": field_prov})
    # 重写 v01 文件清单，加入解析字段/状态，不改变哈希或落库事实。
    core.dump_jsonl(manifests / "files.jsonl", result["documents"])
    core.write_csv(
        manifests / "files.csv",
        result["documents"],
        ["doc_id", "library_relpath", "category_dir", "size", "sha256", "stored_sha256", "title", "authors", "year", "version", "work_id", "aliases", "canonical_source", "source_count", "copy_status", "extraction_status", "retention", "access_scope"],
    )
    meta = {
        "schema": 1,
        "documents": all_mds,
        "extraction": extraction_rows,
        "field_provenance": field_prov,
        "policy": core.sanitize_for_output(policy),
    }
    core.dump_json(manifests / "metadata.json", core.sanitize_for_output(meta))
    result["summary"]["extraction_ok"] = sum(1 for r in extraction_rows if r["status"] == "ok")
    result["summary"]["extraction_non_ok"] = sum(1 for r in extraction_rows if r["status"] != "ok")
    result["summary"]["fields_with_provenance"] = len(field_prov)
    result["summary"]["documents_with_fields"] = sum(1 for m in all_mds if m["fields"])
    for a in ("manifests/extraction.jsonl", "manifests/segments.jsonl", "manifests/field_provenance.jsonl", "manifests/field_provenance.json"):
        if a not in result["artifacts"]:
            result["artifacts"].append(a)
    result.setdefault("capabilities_added", []).append("逐字段出处：每个非空字段均写入 field_provenance.jsonl（来源、定位、原引句、方法）")
    core.add_operation(operations, "metadata_extracted", "library files", "recorded", extraction_ok=result["summary"]["extraction_ok"], fields=len(field_prov))
    return result


def enrich_versions(
    result: dict[str, Any],
    inp: Path,
    out: Path,
    policy: dict[str, Any],
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    """在 v04 起由 analysis 的版本解析实现替换。"""
    return result
