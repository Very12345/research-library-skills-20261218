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
SIDECAR_RE = re.compile(r"(?i)(登记|台账|register|registry|catalog|清单|metadata|meta|aliases?|versions?|admin|元数据|别名|版本|行政|说明)")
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
            target = row.get("target") or row.get("path") or row.get("文件路径") or row.get("路径") or row.get("source_relpath") or row.get("file") or row.get("doc_id") or row.get("id")
            doc_id, why = _resolve_ref(refs, target)
            if not doc_id:
                _warn(issues, "sidecar_" + (why or "unresolved"), base, f"附属表 {locator} 的目标 {target!r} 无法唯一解析，未应用字段")
                continue
            fields2: dict[str, list[dict[str, Any]]] = {}
            for key, value in row.items():
                low = str(key).strip().lower().replace("-", "_")
                mapping = {"title": "title", "author": "authors", "authors": "authors", "creator": "authors", "year": "year", "date": "year", "version": "version", "work_id": "work_id", "document_id": "work_id", "series_id": "work_id", "record_id": "work_id", "aliases": "aliases", "alias": "aliases", "曾用名": "aliases", "别名": "aliases", "标题": "title", "作者": "authors", "年份": "year", "版本": "version"}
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

    # 逐件汇总：一个物理文档一行，所有字段都回链到 field_provenance 的来源/定位/原句。
    md_by_id = {m["doc_id"]: m for m in all_mds}
    prov_by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in field_prov:
        prov_by_doc[p["doc_id"]].append(p)
    file_prov_rows: list[dict[str, Any]] = []
    for d in docs:
        doc_id = d["doc_id"]
        md = md_by_id.get(doc_id, {"fields": {}})
        field_detail: dict[str, Any] = {}
        for field, value in (md.get("fields") or {}).items():
            evs = [
                {k: p.get(k) for k in ("source", "source_kind", "locator", "quote", "method", "status")}
                for p in prov_by_doc.get(doc_id, []) if p.get("field") == field
            ]
            if value not in (None, "", []):
                field_detail[field] = {"value": value, "evidence": evs}
        file_prov_rows.append({
            "doc_id": doc_id, "library_relpath": d.get("library_relpath"), "sha256": d.get("sha256"),
            "stored_sha256": d.get("stored_sha256"), "canonical_source": d.get("canonical_source"), "sources": d.get("sources", []),
            "version": (md.get("fields") or {}).get("version"), "work_id": (md.get("fields") or {}).get("work_id"),
            "title": (md.get("fields") or {}).get("title"), "authors": (md.get("fields") or {}).get("authors"),
            "aliases": (md.get("fields") or {}).get("aliases") or [],
            "extraction_status": d.get("extraction_status"), "extraction_method": d.get("extraction_method"),
            "fields": field_detail, "field_names": sorted(field_detail),
            "basis": "仅显式原文/文档属性/附属登记表字段；每个值附 evidence；未知字段不按文件名猜测",
            "status": "explicit_fields" if field_detail else ("no_explicit_metadata" if d.get("extraction_status") == "ok" else "limited_extraction"),
        })
    manifests = out / "manifests"
    core.dump_jsonl(manifests / "extraction.jsonl", extraction_rows)
    core.dump_jsonl(manifests / "segments.jsonl", segment_rows)
    core.dump_jsonl(manifests / "field_provenance.jsonl", field_prov)
    core.dump_json(manifests / "field_provenance.json", {"schema": 1, "fields": field_prov})
    core.dump_jsonl(manifests / "file_provenance.jsonl", file_prov_rows)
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
    result["summary"]["file_provenance_rows"] = len(file_prov_rows)
    for a in ("manifests/extraction.jsonl", "manifests/segments.jsonl", "manifests/field_provenance.jsonl", "manifests/field_provenance.json", "manifests/file_provenance.jsonl"):
        if a not in result["artifacts"]:
            result["artifacts"].append(a)
    result.setdefault("capabilities_added", []).append("逐字段出处：每个非空字段均写入 field_provenance.jsonl（来源、定位、原引句、方法）")
    core.add_operation(operations, "metadata_extracted", "library files", "recorded", extraction_ok=result["summary"]["extraction_ok"], fields=len(field_prov))
    return result


_NUM_RE = re.compile(r"(?<![A-Za-z0-9])[-+]?\d+(?:\.\d+)?")


def numeric_changes(removed_lines: list[str], added_lines: list[str]) -> list[dict[str, Any]]:
    """从实际增删行中配对相近表述，给出可核对的数值前后值与差值；不推断非数值语义。"""
    import difflib
    def norm(line: str) -> str:
        s = _NUM_RE.sub("#", line.casefold())
        return re.sub(r"\s+", " ", s).strip()
    out: list[dict[str, Any]] = []
    used: set[int] = set()
    for old in removed_lines:
        old_nums = [float(x) for x in _NUM_RE.findall(old)]
        if not old_nums:
            continue
        best = None
        for j, new in enumerate(added_lines):
            if j in used:
                continue
            new_nums = [float(x) for x in _NUM_RE.findall(new)]
            if len(new_nums) != len(old_nums):
                continue
            score = difflib.SequenceMatcher(None, norm(old), norm(new)).ratio()
            if best is None or score > best[0]:
                best = (score, j, new, new_nums)
        if best is None or best[0] < 0.62:
            continue
        score, j, new, new_nums = best
        used.add(j)
        for idx, (a, b) in enumerate(zip(old_nums, new_nums)):
            if abs(a - b) < 1e-12:
                continue
            delta = round(b - a, 8)
            # 只对变化数字附近取单位/标签片段，保留原行全文作为核对依据。
            unit = ""
            m = re.search(re.escape(_NUM_RE.findall(old)[idx]) + r"\s*([A-Za-z%°℃]+)", old)
            if m:
                unit = m.group(1)
            out.append({
                "before": a, "after": b, "delta": delta, "unit": unit,
                "old_line": old, "new_line": new, "line_similarity": round(score, 4),
                "basis": "实际抽取文本的增删行配对；差值=after-before",
            })
    return out


def enrich_versions(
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
    doc_by_id = {d["doc_id"]: d for d in docs}
    prov = core.read_jsonl(manifests / "field_provenance.jsonl")
    segments = core.read_jsonl(manifests / "segments.jsonl")
    seg_by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in segments:
        seg_by_doc[s["doc_id"]].append(s)
    meta = core.read_json(manifests / "metadata.json")
    md_by_id = {m["doc_id"]: m for m in meta.get("documents", [])}

    # 1) 别名：只接受原文显式字段/附属表字段。
    aliases_map: dict[tuple[str, str], dict[str, Any]] = {}
    for p in prov:
        if p["field"] != "aliases":
            continue
        vals = p["value"] if isinstance(p["value"], list) else [p["value"]]
        for val in vals:
            alias = str(val).strip()
            if not alias:
                continue
            key = (alias.casefold(), p["doc_id"])
            if key not in aliases_map:
                aliases_map[key] = {"alias": alias, "doc_id": p["doc_id"], "evidence": []}
            ev = {"source": p["source"], "source_kind": p["source_kind"], "locator": p["locator"], "quote": p["quote"], "method": p["method"]}
            if ev not in aliases_map[key]["evidence"]:
                aliases_map[key]["evidence"].append(ev)

    def add_alias(alias: str, doc_id: str, ev: dict[str, Any]) -> None:
        alias = alias.strip().strip("`'\"“”「」『』。，,；;")
        if not alias or len(alias) > 100:
            return
        key = (alias.casefold(), doc_id)
        if key not in aliases_map:
            aliases_map[key] = {"alias": alias, "doc_id": doc_id, "evidence": []}
        if ev not in aliases_map[key]["evidence"]:
            aliases_map[key]["evidence"].append(ev)

    # 2) 文档提及索引：用文件名/路径/显式标题/既有别名，不使用模糊相似。
    def mention_map() -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for d in docs:
            did = d["doc_id"]
            candidates = [did, d.get("canonical_source", ""), os.path.basename(d.get("canonical_source", "")), os.path.splitext(os.path.basename(d.get("canonical_source", "")))[0]]
            candidates += list(d.get("sources", []))
            candidates += [d.get("title")] if isinstance(d.get("title"), str) else []
            candidates += list(d.get("aliases", []) or [])
            for al in aliases_map.values():
                if al["doc_id"] == did:
                    candidates.append(al["alias"])
            for c in candidates:
                c = str(c).strip()
                if len(c) >= 2 and (c.casefold(), did) not in seen:
                    seen.add((c.casefold(), did))
                    pairs.append((c, did))
        owners=defaultdict(set)
        for name, owner in pairs:owners[name.casefold()].add(owner)
        pairs=[(name,owner) for name,owner in pairs if len(owners[name.casefold()])==1]
        pairs.sort(key=lambda x: -len(x[0]))
        return pairs

    def find_mentions(line: str, pairs: list[tuple[str, str]]) -> list[tuple[int, int, str]]:
        low = line.casefold()
        occupied: list[tuple[int, int]] = []
        found: list[tuple[int, int, str]] = []
        order = sorted(pairs, key=lambda x: -len(x[0]))
        # 先按匹配长度降序占位，避免把长文件名中的短词重复当成第二个文档。
        provisional: list[tuple[int, int, str]] = []
        for needle, did in order:
            nlow = needle.casefold()
            start = 0
            while True:
                pos = low.find(nlow, start)
                if pos < 0:
                    break
                end = pos + len(nlow)
                if not any(pos < e and end > s for s, e in occupied):
                    provisional.append((pos, end, did))
                    occupied.append((pos, end))
                start = pos + max(1, len(nlow))
        provisional.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        seen_doc: set[str] = set()
        for s, e, did in provisional:
            if did not in seen_doc:
                found.append((s, e, did))
                seen_doc.add(did)
        return found

    admin_re = re.compile(r"(?i)(admin|version[_ -]?notes?|版本说明|行政|勘误|alias[_ -]?notes?)")
    admin_docs = [d for d in docs if admin_re.search(os.path.basename(d["canonical_source"]))]
    pairs = mention_map()
    notes_rows: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    edge_seen: set[tuple[str, str, str]] = set()
    relation_re = re.compile(r"(替代|取代|supersedes?|replaces?|修订版|更新版|新版|下一版|旧版|上一版)")
    negation_re = re.compile(r"(不是|并非|不算|不属于).{0,8}(新版|新版本|修订版|替代|升级版)|内容相同|别名副本")
    quoted_re = re.compile(r"[“\"「『']([^”\"」』']{1,100})[”\"」』']")

    for ad in admin_docs:
        adid = ad["doc_id"]
        for seg in sorted(seg_by_doc.get(adid, []), key=lambda s: s["seq"]):
            line = seg["text"]
            if not line.strip():
                continue
            notes_rows.append({"note_id": f"N-{core.sha256_text(adid + ':' + seg['locator'])[:10]}", "note": line, "doc_id": adid, "source": ad["canonical_source"], "locator": seg["locator"], "quote": line[:500], "kind": "administrative"})
            mentions = find_mentions(line, pairs)
            ev = {"source": ad["canonical_source"], "locator": seg["locator"], "quote": line[:600], "method": "admin-note-pattern", "note_id": notes_rows[-1]["note_id"]}
            # 别名句：捕获引号内、且不是已知文档名/标题的字符串，归到本行明确提及的文档。
            if re.search(r"(别名|曾用名|又名|旧称|also known as|alias)", line, re.I) and len(mentions) >= 1:
                target_id = mentions[0][2]
                occupied_tokens = {line[s:e].casefold() for s, e, _ in mentions}
                for q in quoted_re.findall(line):
                    q = q.strip()
                    if not q or q.casefold() in occupied_tokens:
                        continue
                    if any(q.casefold() == needle.casefold() for needle, _ in pairs):
                        # 已是已知文档/别名提及：仅在属于同文档时补充出处。
                        known = [did for needle, did in pairs if needle.casefold() == q.casefold()]
                        if target_id in known:
                            add_alias(q, target_id, ev)
                        continue
                    add_alias(q, target_id, ev)
                m = re.search(r"(?:别名|曾用名|又名|旧称)(?:是|为|：|:)?\s*([^\s，。；;、]+)", line)
                if m:
                    cand = m.group(1).strip("“”\"'`「」『』")
                    if cand and not any(cand.casefold() == needle.casefold() for needle, _ in pairs):
                        add_alias(cand, target_id, ev)
            # 版本句：必须有恰好两个不同文档提及且无否定/同内容声明。
            if not relation_re.search(line) or negation_re.search(line) or len(mentions) != 2:
                continue
            first, second = mentions[0], mentions[1]
            a, b = first[2], second[2]
            if a == b:
                continue
            kw_pos = relation_re.search(line).start()
            if re.search(r"(被.{0,12}(替代|取代))", line):
                old, new = a, b
            elif re.search(r"(是|为).{0,24}(修订版|更新版|新版|新版本)", line):
                # “A 是 B 的修订版” → A=new, B=old。要求 first 在第二提及之前且位于“是”前。
                old, new = b, a
            elif "下一版" in line or "上一版" in line:
                old, new = (a, b) if "下一版" in line else (b, a)
            else:
                # “B 替代 A” / “B supersedes A”：关键词前为新，后为旧。
                before = [m for m in mentions if m[0] < kw_pos]
                after = [m for m in mentions if m[0] >= kw_pos]
                if before and after:
                    old, new = after[0][2], before[0][2]
                else:
                    old, new = a, b
            if old == new:
                continue
            key = (old, new, ev["quote"])
            if key in edge_seen:
                continue
            edge_seen.add(key)
            edges.append({"from": old, "to": new, "kind": "supersedes", "confidence": "explicit", "evidence": [ev]})

    from .register import infer
    table_edges, register_issues = infer(result,out)
    edges.extend(table_edges)
    result["register_issues"]=register_issues
    if register_issues:
        warnings.append("版本登记表存在未决指向或格式问题，见 register_issues")
        result["status"]="partial"
    # 同一对节点多条证据合并。
    merged_edges: dict[tuple[str, str], dict[str, Any]] = {}
    for e in edges:
        key = (e["from"], e["to"])
        if key not in merged_edges:
            merged_edges[key] = dict(e)
        else:
            merged_edges[key]["evidence"].extend(e["evidence"])
    edges = list(merged_edges.values())

    # 拓扑排序/环检测；绝不使用 mtime 排序。
    node_ids = sorted({x for e in edges for x in (e["from"], e["to"])})
    adj: dict[str, set[str]] = defaultdict(set)
    indeg: dict[str, int] = {n: 0 for n in node_ids}
    for e in edges:
        if e["to"] not in adj[e["from"]]:
            adj[e["from"]].add(e["to"])
            indeg[e["to"]] += 1
    ready = sorted([n for n in node_ids if indeg[n] == 0])
    topo: list[str] = []
    while ready:
        n = ready.pop(0)
        topo.append(n)
        for m in sorted(adj[n]):
            indeg[m] -= 1
            if indeg[m] == 0:
                ready.append(m)
                ready.sort()
    ambiguities: list[dict[str, Any]] = []
    cyclic = sorted(set(node_ids) - set(topo))
    if cyclic:
        ambiguities.append({"kind": "version_cycle", "doc_ids": cyclic, "message": "版本替代关系出现环，无法确定先后；未擅自选最新"})
    # 弱连通分量形成链；分支/多汇点明确标记。
    und: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        und[e["from"]].add(e["to"])
        und[e["to"]].add(e["from"])
    visited: set[str] = set()
    chains: list[dict[str, Any]] = []
    latest_by_doc: dict[str, str] = {}
    for n in sorted(node_ids):
        if n in visited:
            continue
        stack = [n]
        comp = set()
        while stack:
            x = stack.pop()
            if x in comp:
                continue
            comp.add(x)
            stack.extend(und[x] - comp)
        visited |= comp
        ordered = [x for x in topo if x in comp]
        sinks = sorted(x for x in comp if not adj.get(x))
        sources = sorted(x for x in comp if not any(x == e["to"] for e in edges))
        comp_amb: list[dict[str, Any]] = []
        if comp & set(cyclic):
            comp_amb.append({"kind": "cycle_in_chain", "message": "链内有环，顺序未定"})
        if len(sinks) != 1:
            comp_amb.append({"kind": "multiple_latest", "doc_ids": sinks, "message": "存在多个未被替代的版本，最新版不唯一"})
        latest = sinks[0] if len(sinks) == 1 and not comp_amb else None
        if latest:
            for x in comp:
                if x != latest:
                    latest_by_doc[x] = latest
        ambiguities.extend(comp_amb)
        chains.append({
            "chain_id": "V-" + core.sha256_text("|".join(sorted(comp)))[:10],
            "doc_ids": ordered if not (comp & set(cyclic)) else sorted(comp),
            "source_ids": sources,
            "latest_doc_id": latest,
            "has_branch": len(sinks) > 1 or len(sources) > 1,
            "ambiguities": comp_amb,
        })

    # 3) 相邻版本的实际文本差异。
    texts: dict[str, str] = {}
    for did, segs in seg_by_doc.items():
        texts[did] = "\n".join(s["text"] for s in sorted(segs, key=lambda x: x["seq"]))
    max_diff = int(policy.get("max_diff_chars") or 30000)
    diffs: list[dict[str, Any]] = []
    for e in sorted(edges, key=lambda x: (x["from"], x["to"])):
        a, b = e["from"], e["to"]
        old_text, new_text = texts.get(a), texts.get(b)
        rec: dict[str, Any] = {"from": a, "to": b, "evidence": e["evidence"], "text_available": bool(old_text is not None and new_text is not None), "added_lines": None, "removed_lines": None, "similarity": None, "unified_diff": None, "truncated": False}
        if old_text is not None and new_text is not None:
            old_lines, new_lines = old_text.splitlines(), new_text.splitlines()
            ud = list(difflib.unified_diff(old_lines, new_lines, fromfile=a, tofile=b, lineterm="", n=2))
            added = [l[1:] for l in ud if l.startswith("+") and not l.startswith("+++")]
            removed = [l[1:] for l in ud if l.startswith("-") and not l.startswith("---")]
            rec.update({
                "added_lines": len(added),
                "removed_lines": len(removed),
                "similarity": round(difflib.SequenceMatcher(None, old_text, new_text).ratio(), 4),
                "added_excerpt": added[:20],
                "removed_excerpt": removed[:20],
                "unified_diff": "\n".join(ud)[:max_diff] if ud else "",
                "truncated": len("\n".join(ud)) > max_diff,
                "text_length_before": len(old_text),
                "text_length_after": len(new_text),
            })
            rec["numeric_changes"] = numeric_changes(removed, added)
        else:
            rec["limitations"] = "至少一方无可用抽取文本；未计算语义/行差异，仅保留哈希与大小事实"
        rec["decision_basis"] = {
            "rule": "版本边来自登记表 supersedes/work_id/version 或行政说明的明确替代/修订句；mtime 不参与判定",
            "from_version": next((f.get("version") for f in result.get("documents", []) if f.get("doc_id") == a), None),
            "to_version": next((f.get("version") for f in result.get("documents", []) if f.get("doc_id") == b), None),
            "evidence": e.get("evidence", []),
        }
        diffs.append(rec)

    alias_rows = sorted(aliases_map.values(), key=lambda x: (x["alias"].casefold(), x["doc_id"]))
    versions_doc = {
        "schema": 1,
        "basis": "版本边只来自显式结构化字段或行政说明中的替代/修订句；不使用 mtime 定先后；完全相同的字节仅判副本",
        "aliases": alias_rows,
        "nodes": {
            d["doc_id"]: {"doc_id": d["doc_id"], "title": d.get("title"), "version": d.get("version"), "work_id": d.get("work_id"), "authors": d.get("authors"), "year": d.get("year"), "library_relpath": d["library_relpath"], "sha256": d["sha256"]}
            for d in docs
        },
        "edges": edges,
        "chains": chains,
        "latest_by_doc": latest_by_doc,
        "ambiguities": ambiguities,
        "unresolved_notes": [],
        "duplicates_not_versions": [{"doc_id": d["doc_id"], "sources": d["sources"], "reason": "字节完全相同，仅作别名副本；不建立版本边"} for d in docs if len(d["sources"]) > 1],
        "admin_note_documents": [d["doc_id"] for d in admin_docs],
    }
    core.dump_jsonl(manifests / "aliases.jsonl", alias_rows)
    core.dump_jsonl(manifests / "notes.jsonl", notes_rows)
    core.dump_json(manifests / "versions.json", versions_doc)
    core.dump_json(manifests / "version_diffs.json", {"schema": 1, "diffs": diffs})
    for a in ("manifests/versions.json", "manifests/version_diffs.json", "manifests/aliases.jsonl", "manifests/notes.jsonl"):
        if a not in result["artifacts"]:
            result["artifacts"].append(a)
    result["versions"] = {
        "path": "manifests/versions.json",
        "diffs_path": "manifests/version_diffs.json",
        "edge_count": len(edges),
        "chain_count": len(chains),
        "edges": [{"from": e["from"], "to": e["to"], "evidence_count": len(e["evidence"])} for e in edges],
        "latest_by_doc": latest_by_doc,
        "ambiguities": ambiguities,
        "alias_count": len(alias_rows),
        "note_count": len(notes_rows),
    }
    result["aliases"] = [{"alias": a["alias"], "doc_id": a["doc_id"], "evidence_count": len(a["evidence"])} for a in alias_rows]
    result["summary"]["version_edges"] = len(edges)
    result["summary"]["version_chains"] = len(chains)
    result["summary"]["alias_rows"] = len(alias_rows)
    result["summary"]["admin_notes_indexed"] = len(notes_rows)
    result["summary"]["version_diffs"] = len(diffs)
    for amb in ambiguities:
        warnings.append("版本歧义：" + str(amb.get("message")))
    if ambiguities:
        for amb in ambiguities:
            _warn(issues, "version_ambiguity", ",".join(amb.get("doc_ids", [])) or "version graph", str(amb.get("message")))
    meta["versions"] = versions_doc
    meta["aliases"] = alias_rows
    core.dump_json(manifests / "metadata.json", core.sanitize_for_output(meta))
    result.setdefault("capabilities_added", []).append(f"版本与别名：识别 {len(edges)} 条明确版本边、{len(alias_rows)} 条别名记录、{len(diffs)} 个实际差异")
    core.add_operation(operations, "versions_analyzed", "manifests/versions.json", "recorded", edges=len(edges), aliases=len(alias_rows), notes=len(notes_rows), diffs=len(diffs))
    return result
