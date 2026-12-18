"""SQLite 检索索引、可定位搜索与有证据的抽取式问答。"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import core

STOP_PHRASES = [
    "请问", "是什么", "有哪些", "哪些", "哪个版本", "哪个", "哪份", "哪一篇", "多少条", "多少", "几条", "几个", "是否", "需要", "如何", "怎么", "为什么",
    "这篇", "这份", "文档", "资料", "文件", "内容", "关于", "里面", "里一共有", "一共有", "共计", "相对", "相比", "差异", "区别", "不同", "变化",
    "修改了", "改了什么", "有哪些差异", "写了什么", "对应哪份", "对应哪个", "对应", "分别", "分别是什么", "中", "的", "了", "吗", "呢", "和", "与", "及", "在", "是", "有", "请", "把", "被",
]
PERMISSION_RE = re.compile(r"(无权限|没有权限|禁读|无法读取|权限不足|被跳过|无读取权限)")
ALIAS_INTENT_RE = re.compile(r"(别名|曾用名|旧称|又名|正式名|对应哪份|对应哪个文件|是哪份文件|映射)")
VERSION_INTENT_RE = re.compile(r"(差异|区别|不同|变化|改了什么|修改了|最新版|上一版|哪个版本|版本链|版本对比|替代|取代|supersedes|relative to)")
COUNT_INTENT_RE = re.compile(r"(多少|几条|几个|数量|共计|总数|总计|count)", re.I)


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def build_index(
    db_path: Path,
    docs: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    aliases: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    metadata: dict[str, Any] | None = None,
    *,
    source_note: str = "built-from-library-and-manifests",
) -> dict[str, Any]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(db_path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    conn = _connect(tmp)
    try:
        conn.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE docs(doc_id TEXT PRIMARY KEY, title TEXT, authors TEXT, year TEXT, version TEXT, work_id TEXT,
                              library_relpath TEXT, source_relpath TEXT, source_paths TEXT, sha256 TEXT, size INTEGER, category_dir TEXT, extraction_status TEXT);
            CREATE TABLE segments(doc_id TEXT NOT NULL, seq INTEGER NOT NULL, locator TEXT NOT NULL, text TEXT NOT NULL, chars INTEGER NOT NULL,
                                  PRIMARY KEY(doc_id, seq));
            CREATE TABLE aliases(alias TEXT NOT NULL, doc_id TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(alias, doc_id));
            CREATE TABLE notes(note_id TEXT PRIMARY KEY, doc_id TEXT, source TEXT, locator TEXT, note TEXT, quote TEXT);
            CREATE TABLE version_edges(src TEXT NOT NULL, dst TEXT NOT NULL, confidence TEXT, evidence TEXT NOT NULL, PRIMARY KEY(src, dst));
            CREATE INDEX idx_segments_doc ON segments(doc_id);
            CREATE INDEX idx_aliases_doc ON aliases(doc_id);
            CREATE INDEX idx_notes_doc ON notes(doc_id);
            """
        )
        md_docs = {m["doc_id"]: m for m in (metadata or {}).get("documents", [])}
        for d in docs:
            m = md_docs.get(d["doc_id"], {})
            conn.execute(
                "INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d["doc_id"], d.get("title") or "", json.dumps(d.get("authors") or [], ensure_ascii=False), str(d.get("year") or ""),
                    str(d.get("version") or ""), str(d.get("work_id") or ""), d.get("library_relpath") or "",
                    d.get("canonical_source") or d.get("source_relpath") or "", json.dumps(d.get("sources") or ([d.get("canonical_source")] if d.get("canonical_source") else []), ensure_ascii=False),
                    d.get("sha256") or "", int(d.get("size") or 0),
                    d.get("category_dir") or "", m.get("extraction_status") or d.get("extraction_status") or "",
                ),
            )
        for s in segments:
            conn.execute("INSERT OR REPLACE INTO segments VALUES(?,?,?,?,?)", (s["doc_id"], int(s["seq"]), s["locator"], s["text"], len(s["text"])))
        for a in aliases:
            conn.execute("INSERT OR REPLACE INTO aliases VALUES(?,?,?)", (a["alias"], a["doc_id"], json.dumps(a.get("evidence", []), ensure_ascii=False)))
        for n in notes:
            conn.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?,?,?,?)", (n["note_id"], n["doc_id"], n.get("source") or "", n.get("locator") or "", n["note"], n.get("quote") or n["note"]))
        for e in edges:
            conn.execute("INSERT OR REPLACE INTO version_edges VALUES(?,?,?,?)", (e["from"], e["to"], e.get("confidence") or "explicit", json.dumps(e.get("evidence", []), ensure_ascii=False)))
        counts = {
            "docs": conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0],
            "segments": conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0],
            "aliases": conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0],
            "notes": conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0],
            "version_edges": conn.execute("SELECT COUNT(*) FROM version_edges").fetchone()[0],
        }
        meta_rows = {
            "schema": "1", "source_note": source_note, "built_at": core.now_utc(), "counts": json.dumps(counts, ensure_ascii=False),
            "docs_fingerprint": core.sha256_text(json.dumps([[d["doc_id"], d.get("sha256")] for d in sorted(docs, key=lambda x: x["doc_id"])], ensure_ascii=False)),
        }
        conn.executemany("INSERT INTO meta(key,value) VALUES(?,?)", list(meta_rows.items()))
        conn.commit()
    finally:
        conn.close()
    os.replace(tmp, db_path)
    return counts


def load_index(db_path: Path) -> dict[str, Any]:
    conn = _connect(db_path)
    try:
        docs = {}
        for row in conn.execute("SELECT * FROM docs"):
            r = dict(row)
            try:
                r["authors"] = json.loads(r["authors"] or "[]")
            except ValueError:
                r["authors"] = []
            try:
                r["source_paths"] = json.loads(r.get("source_paths") or "[]")
            except ValueError:
                r["source_paths"] = []
            docs[r["doc_id"]] = r
        segments = [dict(r) for r in conn.execute("SELECT * FROM segments ORDER BY doc_id, seq")]
        aliases = []
        for r in conn.execute("SELECT * FROM aliases"):
            x = dict(r)
            try:
                x["evidence"] = json.loads(x["evidence"] or "[]")
            except ValueError:
                x["evidence"] = []
            aliases.append(x)
        notes = [dict(r) for r in conn.execute("SELECT * FROM notes ORDER BY note_id")]
        edges = []
        for r in conn.execute("SELECT * FROM version_edges"):
            x = dict(r)
            try:
                x["evidence"] = json.loads(x["evidence"] or "[]")
            except ValueError:
                x["evidence"] = []
            edges.append(x)
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM meta")}
        return {"docs": docs, "segments": segments, "aliases": aliases, "notes": notes, "edges": edges, "meta": meta}
    finally:
        conn.close()


def query_terms(query: str) -> list[tuple[str, float]]:
    q = query.casefold()
    cleaned = q
    for phrase in sorted(STOP_PHRASES, key=len, reverse=True):
        cleaned = cleaned.replace(phrase.casefold(), " ")
    terms: dict[str, float] = {}
    for m in re.finditer(r"[a-z0-9][a-z0-9_.\-/]{1,}", cleaned):
        w = m.group(0).strip(".:-/")
        if len(w) >= 2:
            terms[w] = max(terms.get(w, 0.0), 3.0)
    runs = re.findall(r"[\u3400-\u9fff]+", cleaned)
    for run in runs:
        if len(run) >= 2:
            terms[run] = max(terms.get(run, 0.0), 2.5)
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                terms[bg] = max(terms.get(bg, 0.0), 1.0)
    return sorted(terms.items(), key=lambda x: -x[1])


def search_index(db_path: Path, query: str, limit: int = 8) -> dict[str, Any]:
    idx = load_index(db_path)
    docs, segments, aliases, notes = idx["docs"], idx["segments"], idx["aliases"], idx["notes"]
    terms = query_terms(query)
    qlow = query.casefold().strip()
    hits: list[dict[str, Any]] = []
    doc_title = {k: (v.get("title") or "") for k, v in docs.items()}
    for s in segments:
        hay = (s["text"] + "\n" + s["locator"] + "\n" + doc_title.get(s["doc_id"], "")).casefold()
        score = 0.0
        for term, weight in terms:
            c = hay.count(term)
            if c:
                score += weight * min(c, 4)
        if qlow and qlow in hay:
            score += 6.0
        if score > 0:
            d = docs.get(s["doc_id"], {})
            hits.append({
                "kind": "segment", "doc_id": s["doc_id"], "title": d.get("title") or "", "version": d.get("version") or "",
                "library_relpath": d.get("library_relpath") or "", "source_relpath": d.get("library_relpath") or "",
                "sha256": d.get("sha256") or "", "locator": s["locator"], "quote": s["text"][:700], "score": round(score, 3),
            })
    for a in aliases:
        alow = a["alias"].casefold()
        score = (10.0 if alow and (alow in qlow or qlow in alow) else 0.0)
        for term, weight in terms:
            if term and (term in alow or alow in term):
                score += weight * 1.5
        if score > 0:
            d = docs.get(a["doc_id"], {})
            hits.append({
                "kind": "alias", "doc_id": a["doc_id"], "title": d.get("title") or "", "library_relpath": d.get("library_relpath") or "",
                "sha256": d.get("sha256") or "", "locator": "aliases.jsonl#alias", "quote": f"{a['alias']} → {a['doc_id']}", "score": round(score + 4.0, 3),
                "evidence": a.get("evidence", []),
            })
    for n in notes:
        hay = (n["note"] + "\n" + n.get("locator", "")).casefold()
        score = 0.0
        for term, weight in terms:
            c = hay.count(term)
            if c:
                score += weight * min(c, 3)
        if qlow and qlow in hay:
            score += 4.0
        if score > 0:
            d = docs.get(n.get("doc_id"), {})
            hits.append({
                "kind": "note", "doc_id": n.get("doc_id") or "", "title": d.get("title") or "", "library_relpath": d.get("library_relpath") or "",
                "sha256": d.get("sha256") or "", "source_relpath": n.get("source") or "", "locator": n.get("locator") or "", "quote": n["note"], "score": round(score + 1.0, 3),
            })
    hits.sort(key=lambda h: (-h["score"], h["doc_id"], h["locator"]))
    # 同一段不重复；保留类型多样性的前 limit。
    seen = set()
    unique: list[dict[str, Any]] = []
    for h in hits:
        key = (h["kind"], h["doc_id"], h["locator"], h["quote"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(h)
        if len(unique) >= limit:
            break
    return {"query": query, "terms": [{"term": t, "weight": w} for t, w in terms], "hits": unique, "index_meta": idx["meta"]}


def _citation(docs: dict[str, Any], doc_id: str, locator: str, quote: str) -> dict[str, Any]:
    d = docs.get(doc_id, {})
    return {
        "doc_id": doc_id, "title": d.get("title") or "",
        "source_relpath": d.get("source_relpath") or "", "source_paths": d.get("source_paths") or ([d["source_relpath"]] if d.get("source_relpath") else []),
        "library_relpath": d.get("library_relpath") or "",
        "version": d.get("version") or None, "work_id": d.get("work_id") or None,
        "locator": locator, "quote": quote[:700], "sha256": d.get("sha256") or "",
        "evidence_scope": "indexed_original_quote",
    }


def _docs_mentioned(question: str, idx: dict[str, Any]) -> list[str]:
    q = question.casefold()
    found: list[tuple[int, str]] = []
    seen: set[str] = set()
    for al in idx["aliases"]:
        alias = al["alias"].casefold()
        if len(alias) >= 2 and alias in q and al["doc_id"] not in seen:
            found.append((q.find(alias), al["doc_id"]))
            seen.add(al["doc_id"])
    for did, d in idx["docs"].items():
        if did in seen:
            continue
        lib = d.get("library_relpath") or ""
        base = os.path.basename(lib)
        stem = os.path.splitext(base)[0]
        title = d.get("title") or ""
        for needle in (did, base, stem, title):
            nlow = needle.casefold()
            if len(nlow) >= 2 and nlow in q and did not in seen:
                found.append((q.find(nlow), did))
                seen.add(did)
                break
    found.sort(key=lambda x: (x[0], x[1]))
    return [x[1] for x in found]


def _count_rows(out: Path, idx: dict[str, Any], doc_id: str) -> int | None:
    d = idx["docs"][doc_id]
    ext = os.path.splitext(d.get("library_relpath") or "")[1].lower()
    if ext not in (".csv", ".tsv", ".xlsx"):
        return None
    rows = [s for s in idx["segments"] if s["doc_id"] == doc_id and (s["locator"].startswith("row:") or "!row:" in s["locator"])]
    # 第 1 行为表头；数据行从第 2 行起，空行已跳过。
    return max(0, len(rows) - 1) if rows else 0


IDENT_RE = re.compile(r"(?<![a-z0-9])[a-z]+[-_]?\d+[a-z]*(?![a-z0-9])")
DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?(?!\d)")


def _iso_date(match: re.Match[str]) -> str:
    return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"


def detect_value_conflicts(idx: dict[str, Any]) -> list[dict[str, Any]]:
    """同一标识符在多份原文中出现不同日期时，保留为未决值冲突（不擅自择一）。"""
    docs = idx["docs"]
    by_entity: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in idx["segments"]:
        ids = sorted(set(IDENT_RE.findall(s["text"].casefold())))
        if not ids:
            continue
        matches = list(DATE_RE.finditer(s["text"]))
        if not matches:
            continue
        d = docs.get(s["doc_id"], {})
        for ent in ids:
            for m in matches:
                v = {
                    "entity": ent.upper(), "value": _iso_date(m), "display": m.group(0),
                    "doc_id": s["doc_id"], "source_relpath": d.get("source_relpath") or "",
                    "library_relpath": d.get("library_relpath") or "", "version": d.get("version") or None,
                    "locator": s["locator"], "quote": s["text"], "sha256": d.get("sha256") or "",
                }
                if not any(x["value"] == v["value"] and x["doc_id"] == v["doc_id"] and x["locator"] == v["locator"] for x in by_entity[ent]):
                    by_entity[ent].append(v)
    conflicts: list[dict[str, Any]] = []
    for ent, values in sorted(by_entity.items()):
        distinct = sorted({x["value"] for x in values})
        if len(distinct) >= 2 and len({x["doc_id"] for x in values}) >= 2:
            conflicts.append({
                "id": "VC-" + core.sha256_text(ent + "|" + "|".join(distinct))[:8],
                "entity": ent.upper(), "field": "date", "distinct_values": distinct, "values": values,
                "status": "unresolved", "candidate_only": False,
                "basis": "同一标识符在多份原文段落中出现不同日期；原文并列保留",
                "resolution_condition": "需校准证书原件、设备主记录或责任人书面确认；材料未给出前不判断哪一值正确。",
            })
    return conflicts


def _segments_for_doc(idx: dict[str, Any], doc_id: str) -> list[dict[str, Any]]:
    return [s for s in idx["segments"] if s["doc_id"] == doc_id]


def _find_text_citation(idx: dict[str, Any], docs: dict[str, Any], doc_id: str, snippet: str | None = None) -> dict[str, Any] | None:
    segs = _segments_for_doc(idx, doc_id)
    if snippet:
        for s in segs:
            if snippet in s["text"]:
                return _citation(docs, doc_id, s["locator"], s["text"])
    if segs:
        s = segs[0]
        return _citation(docs, doc_id, s["locator"], s["text"])
    return None


def _evidence_citation(idx: dict[str, Any], docs: dict[str, Any], ev: dict[str, Any], fallback_doc: str | None = None) -> dict[str, Any] | None:
    """把登记/行政证据定位到索引中真实存在的段落；找不到精确段时只在同源文档中找引用原句。"""
    did = ev.get("source_doc")
    if did not in docs:
        src = ev.get("source") or ""
        did = next((k for k, v in docs.items() if (v.get("source_relpath") or "") == src), None)
        if not did and src:
            did = next((k for k, v in docs.items() if os.path.basename(v.get("source_relpath") or "") == os.path.basename(src)), None)
    if did in docs:
        segs = _segments_for_doc(idx, did)
        loc = str(ev.get("locator") or "")
        quote = str(ev.get("quote") or "")
        # register 旧定位 line:N 对应抽取定位 row:N；其次按行/整句包含匹配。
        alts = []
        row_num = re.search(r"(?:row|line)\s*:?\s*(\d+)", loc, re.I)
        if row_num:
            alts.append("row:" + row_num.group(1))
        if loc.startswith("line:") or loc.startswith("csv:row") or loc.startswith("tsv:row"):
            pass
        for s in segs:
            if s["locator"] == loc or s["locator"] in alts:
                return _citation(docs, did, s["locator"], s["text"])
        for s in segs:
            if quote and (quote in s["text"] or s["text"] in quote):
                return _citation(docs, did, s["locator"], s["text"])
        for s in segs:
            if any(part in s["text"] for part in re.findall(r"[A-Za-z0-9_\-./\u3400-\u9fff]{3,}", quote)[:2]):
                return _citation(docs, did, s["locator"], s["text"])
        if segs:
            return _citation(docs, did, segs[0]["locator"], segs[0]["text"])
    if fallback_doc:
        return _find_text_citation(idx, docs, fallback_doc)
    return None


def _followup_content(idx: dict[str, Any], docs: dict[str, Any], q: str, doc_id: str) -> tuple[list[dict[str, Any]], list[str]]:
    """别名命中后，若问题还追问数值/均值/不确定度等，返回同一目标文档的原文证据。"""
    qlow = q.casefold()
    nums = set(re.findall(r"\d+(?:\.\d+)?", qlow))
    asks_content = bool(re.search(r"(均值|平均|不确定度|数值|测量|含量|浓度|温度|多少|mean|average|uncertainty|value|result|°c|℃)", qlow)) or bool(nums)
    if not asks_content:
        return [], []
    scored: list[tuple[float, dict[str, Any]]] = []
    for s in _segments_for_doc(idx, doc_id):
        low = s["text"].casefold()
        score = 0.0
        if re.search(r"(mean|uncertainty|average|value|result|°c|℃|%|\bg\b|mg|ml|均值|平均|不确定度)", low):
            score += 2.0
        for n in nums:
            if n in low:
                score += 2.0
        if re.search(r"\d", s["text"]):
            score += 1.0
        if re.search(r"^(study|specimen)\b", low.strip()):
            score -= 1.0
        if score >= 2.0:
            scored.append((score, s))
    chosen = [s for _, s in sorted(scored, key=lambda x: (-x[0], x[1]["seq"]))[:3]]
    return [_citation(docs, doc_id, s["locator"], s["text"]) for s in chosen], [s["text"] for s in chosen]


def _answer_question_core(question: str, out: Path, db_path: Path | None = None) -> dict[str, Any]:
    db = db_path or (out / "index" / "library.sqlite")
    idx = load_index(db)
    docs = idx["docs"]
    q = question.strip()
    qlow = q.casefold()
    base: dict[str, Any] = {"question": q, "question_id": "Q-" + core.sha256_text(q)[:10], "status": "insufficient_evidence", "answer": "", "answer_type": "none", "citations": [], "search_hits": [], "limitations": []}

    # 1) 权限/禁读问题绝不看正文或猜测。
    issues = core.read_json(out / "manifests" / "issues.json") if (out / "manifests" / "issues.json").exists() else []
    denied = [i for i in issues if i.get("code") == "permission_denied"]
    # 即使没有“无权限”字样，只要点名拒绝清单中的路径/文件名，也必须先边界拒绝。
    denied_mentions = [i for i in denied if os.path.basename(i.get("path", "")).casefold() in qlow or i.get("path", "").casefold() in qlow]
    if PERMISSION_RE.search(q) or denied_mentions:
        matched = denied_mentions
        related = matched or denied
        base.update({
            "status": "permission_limited",
            "answer_type": "permission_boundary",
            "answer": "该范围在读取前即被权限/禁读边界拦截，未打开、未哈希、未建立正文索引，因此不能回答其内容。" + ("涉及：" + "、".join(x["path"] for x in related) if related else "当前未发现已记录的禁读项。"),
            "citations": [{"path": x["path"], "issue_code": x["code"], "message": x["message"]} for x in related],
            "limitations": ["无权限目录内部条目数未知；不推测其内容"],
        })
        return base
    hits = search_index(db, q, limit=16)["hits"]
    # 问题清单不是回答证据；过滤掉以免“问题命中自己”。
    hits = [h for h in hits if not re.match(r"(?i)^(questions?|queries|检索问答|问题清单)\.(md|txt|json|csv)$", os.path.basename(docs.get(h["doc_id"], {}).get("library_relpath") or ""))]
    # Match full alphanumeric identifiers at the document level, including adjacent passages.
    identifiers=set(re.findall(r"(?<![a-z0-9])[a-z]+[-_]?\d+[a-z]*(?![a-z0-9])",qlow))
    if identifiers:
        matched={s["doc_id"] for s in idx["segments"] if identifiers.intersection(re.findall(r"(?<![a-z0-9])[a-z]+[-_]?\d+[a-z]*(?![a-z0-9])",s["text"].casefold()))}
        if matched:hits=[h for h in hits if h["doc_id"] in matched]
    vpath=out/"manifests"/"versions.json"
    vmap=core.read_json(vpath) if vpath.is_file() else {}
    if re.search(r"当前|现行|批准|复核|最新|approved|latest|current",qlow) and not re.search(r"比较|相比|上一|差异|变化|compare|previous",qlow):
        hits=[h for h in hits if h['doc_id'] not in vmap.get('latest_by_doc',{})]
    hits = hits[:8]
    base["search_hits"] = hits[:5]
    docs_up = {k: v for k, v in docs.items()}

    # 2) 别名问题：先匹配别名原文，再按文档标题/路径列出其别名。
    mentioned = _docs_mentioned(q, idx)
    alias_matches = [a for a in idx["aliases"] if len(a["alias"]) >= 2 and a["alias"].casefold() in qlow]
    if ALIAS_INTENT_RE.search(q) or alias_matches:
        if alias_matches:
            target_docs = sorted({a["doc_id"] for a in alias_matches})
            if len(target_docs) == 1:
                did = target_docs[0]
                d = docs[did]
                al = next(a for a in alias_matches if a["doc_id"] == did)
                ev = al["evidence"][0] if al["evidence"] else {}
                citations: list[dict[str, Any]] = []
                c_reg = _evidence_citation(idx, docs, ev, did)
                if c_reg:
                    if ev.get("source"):
                        c_reg["evidence_source"] = ev["source"]
                    c_reg["evidence_scope"] = "alias_registry_or_admin_evidence"
                    citations.append(c_reg)
                c_target = _find_text_citation(idx, docs, did)
                if c_target and not any(x["doc_id"] == c_target["doc_id"] and x["locator"] == c_target["locator"] for x in citations):
                    c_target["evidence_scope"] = "alias_target_document"
                    citations.append(c_target)
                follow_cites, follow_texts = _followup_content(idx, docs, q, did)
                for c in follow_cites:
                    if not any(x["doc_id"] == c["doc_id"] and x["locator"] == c["locator"] for x in citations):
                        c["evidence_scope"] = "alias_followup_original_quote"
                        citations.append(c)
                if not citations:
                    citations = [_citation(docs, did, "aliases.jsonl", ev.get("quote") or f"{al['alias']} → {did}")]
                basis_loc = c_reg.get("locator") if c_reg else ev.get("locator", "别名记录")
                basis_quote = c_reg.get("quote") if c_reg else ev.get("quote", "")
                answer = f"别名“{al['alias']}”对应文档 {did}（{d.get('title') or '无显式标题'}），原始路径：{d.get('source_relpath') or '未记录'}，版本：{d.get('version') or '未登记'}，落库路径：`{d.get('library_relpath') or ''}`。依据：{ev.get('source','别名清单')} 的 {basis_loc}：{basis_quote}"
                if follow_texts:
                    answer += " 该别名指向文档中与追问相关的原文证据：" + " ｜ ".join(t[:450] for t in follow_texts) + "。"
                base.update({
                    "status": "answered", "answer_type": "alias", "citations": citations,
                    "answer": answer, "resolved_doc_ids": [did], "alias": al["alias"],
                    "followup_evidence": follow_texts,
                    "limitations": ["别名只按显式别名来源回答；若同名在多个文档上出现则不擅自选一"] + (["追问数值来自命中文档原文段落；未跨文档外推"] if follow_texts else []),
                })
            else:
                base.update({"status": "ambiguous", "answer_type": "alias", "resolved_doc_ids": target_docs, "answer": "该别名在多个文档上均有显式记录：" + "、".join(target_docs) + "；需结合工单/原件确认，未擅自择一。", "limitations": ["别名冲突"]})
            return base
        if mentioned:
            did = mentioned[0]
            d = docs[did]
            als = [a for a in idx["aliases"] if a["doc_id"] == did]
            if als:
                citations = []
                c_target = _find_text_citation(idx, docs, did)
                if c_target:
                    c_target["evidence_scope"] = "alias_target_document"
                    citations.append(c_target)
                c_reg = _evidence_citation(idx, docs, als[0]["evidence"][0] if als[0].get("evidence") else {}, did)
                if c_reg and not any(x["doc_id"] == c_reg["doc_id"] and x["locator"] == c_reg["locator"] for x in citations):
                    c_reg["evidence_scope"] = "alias_registry_or_admin_evidence"
                    citations.append(c_reg)
                base.update({"status": "answered", "answer_type": "alias", "citations": citations or [_citation(docs, did, "aliases.jsonl", "；".join(a["alias"] for a in als))], "resolved_doc_ids": [did], "answer": f"文档 {did}（{d.get('source_relpath') or os.path.basename(d.get('library_relpath') or '')}，版本 {d.get('version') or '未登记'}）的显式别名：{'、'.join(a['alias'] for a in als)}。"})
                return base
        base.update({"answer": "索引中没有与该问题唯一对应的显式别名记录。", "limitations": ["仅检索显式别名，不以相似名称猜测"]})
        return base

    # 2b) 同一标识符的日期等值冲突：明确回答“不能唯一确定”，并列原文与解决条件。
    vc_path = out / "manifests" / "value_conflicts.json"
    if vc_path.is_file():
        value_conflicts = core.read_json(vc_path).get("conflicts", [])
        ids_in_q = set(IDENT_RE.findall(qlow))
        for vc in value_conflicts:
            ent = str(vc.get("entity") or "").casefold()
            if ent and (ent in ids_in_q or ent in qlow):
                citations = []
                for v in vc.get("values", []):
                    c = _citation(docs, v["doc_id"], v["locator"], v["quote"])
                    c.update({"source_relpath": v.get("source_relpath") or c.get("source_relpath"), "version": v.get("version"), "evidence_scope": "value_conflict_source_quote"})
                    citations.append(c)
                items = "；".join(f"`{v.get('source_relpath')}` 的 {v.get('locator')} 记为 {v.get('display')}" for v in vc.get("values", []))
                base.update({
                    "status": "answered", "answer_type": "value_conflict", "citations": citations,
                    "answer": f"不能唯一确定。材料对同一标识 {vc.get('entity')} 给出不同日期：{items}。需解决条件：{vc.get('resolution_condition')}",
                    "conflict_id": vc.get("id"), "conflict_values": vc.get("values"),
                    "resolution_condition": vc.get("resolution_condition"),
                    "limitations": ["并列保留互相冲突的原文日期，不对哪一值正确作判断；需原件/主记录/责任人确认"],
                })
                return base

    # 2c) 作者署名 + 最新版本的多问句：分别给出“有/无证据”，不把缺作者猜成姓名。
    if re.search(r"作者|姓名|author", qlow) and re.search(r"最新|版本|version|current|latest", qlow):
        parts: list[str] = []
        citations: list[dict[str, Any]] = []
        resolved_ids: list[str] = []
        authors = sorted({str(a) for d in docs.values() for a in (d.get("authors") or []) if str(a).strip()})
        absence_seg = next((s for s in idx["segments"] if re.search(r"(不提供|未提供|未给出|没有提供|未署名|无作者|无法确认).{0,16}(作者|姓名|author)|(作者|姓名|author).{0,16}(不提供|未提供|未给出|未署名|未记录)", s["text"], re.I)), None)
        if authors:
            parts.append("作者姓名：" + "、".join(authors) + "（元数据显式作者字段）。")
            for did, d in docs.items():
                if d.get("authors"):
                    c = _find_text_citation(idx, docs, did)
                    if c:
                        c["evidence_scope"] = "author_metadata_document"
                        citations.append(c)
                        resolved_ids.append(did)
                    break
        elif absence_seg:
            c = _citation(docs, absence_seg["doc_id"], absence_seg["locator"], absence_seg["text"])
            c["evidence_scope"] = "explicit_author_non_disclosure"
            citations.append(c)
            parts.append(f"作者姓名：材料明确未披露作者署名（`{c.get('source_relpath')}` 的 {absence_seg['locator']}：“{absence_seg['text'].strip()}”），不能从文件名、设备或机构推断。")
        else:
            parts.append("作者姓名：当前索引没有作者字段或明确署名，无法给出。")
        edges = vmap.get("edges", [])
        chains = vmap.get("chains", [])
        latest_ids = sorted({c["latest_doc_id"] for c in chains if c.get("latest_doc_id")})
        if not latest_ids and edges:
            targets = {e["to"] for e in edges}
            latest_ids = sorted(t for t in targets if not any(e["from"] == t for e in edges))
        latest_part = ""
        if len(latest_ids) == 1:
            lid = latest_ids[0]
            d = docs.get(lid, {})
            node = vmap.get("nodes", {}).get(lid, {})
            ver = node.get("version") or d.get("version") or "未登记"
            als = [a["alias"] for a in idx["aliases"] if a["doc_id"] == lid]
            incoming = [e for e in edges if e["to"] == lid]
            latest_part = f"最新实验正文版本：`{d.get('source_relpath') or d.get('library_relpath')}`（版本 {ver}" + (f"，别名 {'、'.join(als)}" if als else "") + "）。"
            c_doc = _find_text_citation(idx, docs, lid)
            if c_doc:
                c_doc["evidence_scope"] = "latest_version_document"
                citations.append(c_doc)
                resolved_ids.append(lid)
            if incoming:
                e = incoming[0]
                ev = (e.get("evidence") or [{}])[0]
                c_reg = _evidence_citation(idx, docs, ev, lid)
                if c_reg:
                    c_reg["evidence_scope"] = "latest_version_registry_evidence"
                    citations.append(c_reg)
                old_d = docs.get(e["from"], {})
                ef = ev.get("fields") if isinstance(ev.get("fields"), dict) else {}
                reg_bits = ""
                if ef:
                    reg_bits = f"（登记 work_id={ef.get('work_id', '未记')}；version={ef.get('version', '未记')}；supersedes={ef.get('supersedes', '未记')}）"
                latest_part += f" 判定依据：`{ev.get('source')}` 的 {ev.get('locator')}：“{ev.get('quote')}”{reg_bits}确认它替代 {e['from']}（`{old_d.get('source_relpath')}`，版本 {old_d.get('version') or '未登记'}）。"
                latest_part += " 登记表/行政说明用于确认替代关系；mtime 不参与判定。"
            else:
                latest_part += " 未发现明确替代边；仅列为无入边节点，不能据此确认最新。"
            parts.append(latest_part)
        elif len(latest_ids) > 1:
            parts.append("最新版本：存在多个未被替代的候选（" + "、".join(latest_ids) + "），不擅自择一。")
        else:
            parts.append("最新版本：未发现明确版本链或替代证据，不能确定最新版。")
        dedup: list[dict[str, Any]] = []
        for c in citations:
            if not any(x.get("doc_id") == c.get("doc_id") and x.get("locator") == c.get("locator") and x.get("quote") == c.get("quote") for x in dedup):
                dedup.append(c)
        base.update({
            "status": "answered" if dedup else "insufficient_evidence",
            "answer_type": "multi_part", "answer": " ".join(parts), "citations": dedup,
            "resolved_doc_ids": sorted(set(resolved_ids)),
            "parts": {"authors": {"names": authors, "disclosed": bool(authors), "explicit_non_disclosure": bool(absence_seg)}},
            "limitations": ["作者信息只认显式字段或明确的未提供声明；缺证据不推断姓名", "最新版只按登记/行政明确版本边，不按时间戳"],
        })
        return base

    # 3) 版本差异/最新版问题：只使用明确版本边和实际文本差异。
    if VERSION_INTENT_RE.search(q):
        versions = core.read_json(out / "manifests" / "versions.json")
        diffs = core.read_json(out / "manifests" / "version_diffs.json")["diffs"]
        edges = versions.get("edges", [])
        if not edges:
            base.update({"answer": "未发现有明确证据的版本替代关系，无法给出最新版或版本差异。", "limitations": ["没有版本边；不以 mtime 或文件名推断"]})
            return base
        chosen_edges = [e for e in edges if (e["from"] in mentioned and e["to"] in mentioned)] if len(mentioned) >= 2 else []
        if not chosen_edges and mentioned:
            chosen_edges = [e for e in edges if e["to"] in mentioned] or [e for e in edges if e["from"] in mentioned]
        if not chosen_edges:
            chains = versions.get("chains", [])
            if len(chains) == 1:
                chosen_edges = [e for e in edges if e["from"] in chains[0]["doc_ids"] and e["to"] in chains[0]["doc_ids"]]
            else:
                base.update({"status": "ambiguous" if len(chains) > 1 else "insufficient_evidence", "answer_type": "version", "answer": f"发现 {len(chains)} 条候选版本链，请在问题中指明文档名/别名以便准确匹配；未擅自选择。" if len(chains) > 1 else "未找到与问题对应的版本链。", "limitations": ["多版本链时需指明对象"]})
                return base
        def _label(did: str) -> str:
            d = docs.get(did, {})
            return f"{did}（{d.get('source_relpath') or '原始路径未记录'}，版本 {d.get('version') or '未登记'}）"

        def _delta_text(dd: dict[str, Any]) -> str:
            changes = dd.get("numeric_changes") or []
            if not changes:
                return ""
            items = []
            for c in changes[:6]:
                unit = (" " + c.get("unit")) if c.get("unit") else ""
                items.append(f"{c.get('old_line')} → {c.get('new_line')}（{c.get('before')} → {c.get('after')}，Δ {c.get('delta'):+g}{unit}）")
            return "可核对数值变化（差值=后-前）：" + "；".join(items) + "。"

        def _edge_citations(e: dict[str, Any], dd: dict[str, Any]) -> list[dict[str, Any]]:
            ev = (e.get("evidence") or [{}])[0]
            cs: list[dict[str, Any]] = []
            c_reg = _evidence_citation(idx, docs, ev, e["to"])
            if c_reg:
                c_reg["evidence_scope"] = "version_registry_or_admin_evidence"
                cs.append(c_reg)
            if dd.get("text_available"):
                for side, snippets, scope in ((e["from"], dd.get("removed_excerpt") or [], "version_before_original_quote"), (e["to"], dd.get("added_excerpt") or [], "version_after_original_quote")):
                    for snip in snippets[:2]:
                        c = _find_text_citation(idx, docs, side, snip)
                        if c and not any(x["doc_id"] == c["doc_id"] and x["locator"] == c["locator"] for x in cs):
                            c["evidence_scope"] = scope
                            cs.append(c)
            c_doc = _find_text_citation(idx, docs, e["to"])
            if c_doc and not any(x["doc_id"] == c_doc["doc_id"] and x["locator"] == c_doc["locator"] for x in cs):
                c_doc["evidence_scope"] = "version_after_document"
                cs.append(c_doc)
            if not cs:
                c_doc = _find_text_citation(idx, docs, e["from"])
                if c_doc:
                    c_doc["evidence_scope"] = "version_before_document"
                    cs.append(c_doc)
            return cs

        if len(chosen_edges) > 1:
            # 问题同时提到多个不同边的端点时，列出各边摘要、数值变化与实际引用。
            summaries = []
            citations: list[dict[str, Any]] = []
            all_changes: list[dict[str, Any]] = []
            for e in chosen_edges:
                dd = next((x for x in diffs if x["from"] == e["from"] and x["to"] == e["to"]), {})
                extra = _delta_text(dd)
                summaries.append(f"{_label(e['from'])}→{_label(e['to'])}：新增 {dd.get('added_lines')} 行、删除 {dd.get('removed_lines')} 行" + (("；" + extra) if extra else ""))
                all_changes.extend(dd.get("numeric_changes") or [])
                for c in _edge_citations(e, dd):
                    if not any(x["doc_id"] == c["doc_id"] and x["locator"] == c["locator"] for x in citations):
                        citations.append(c)
            base.update({"status": "answered", "answer_type": "version", "citations": citations, "numeric_changes": all_changes, "answer": "明确版本关系的实际差异摘要：" + "；".join(summaries) + "。完整 unified diff 见 manifests/version_diffs.json。", "limitations": ["仅报告明确版本边；不做语义润色；数值变化由原文增删行计算"]})
            return base
        e = chosen_edges[0]
        dd = next((x for x in diffs if x["from"] == e["from"] and x["to"] == e["to"]), None)
        if not dd:
            base.update({"answer": "存在版本边但缺少对应实际文本差异记录。", "limitations": ["不补造差异"]})
            return base
        ev = (e.get("evidence") or [{}])[0]
        added = "；".join(dd.get("added_excerpt") or [])[:420]
        removed = "；".join(dd.get("removed_excerpt") or [])[:420]
        delta_text = _delta_text(dd)
        ef = ev.get("fields") if isinstance(ev.get("fields"), dict) else {}
        basis = f"判定依据：`{ev.get('source','行政说明')}` 的 {ev.get('locator','')}：“{ev.get('quote','')}”"
        if ef:
            basis += f"（登记 work_id={ef.get('work_id','未记')}；version {ef.get('version','未记')}；supersedes={ef.get('supersedes','未记')}）"
        basis += "；版本先后只按显式登记/替代说明，不用 mtime。"
        if dd.get("text_available"):
            answer = f"{basis} 实际文本比较 {_label(e['from'])} → {_label(e['to'])}：新增 {dd['added_lines']} 行、删除 {dd['removed_lines']} 行，相似度 {dd['similarity']}。{delta_text}新增摘录：{added or '（无新增行）'}；删除摘录：{removed or '（无删除行）'}。完整 unified diff 见 `manifests/version_diffs.json`（numeric_changes 给出数值差）。"
        else:
            answer = f"{basis} {_label(e['from'])} 被 {_label(e['to'])} 替代；至少一方无可用文本，未编造行级差异，详见 version_diffs.json 的限制。"
        base.update({
            "status": "answered", "answer_type": "version", "citations": _edge_citations(e, dd), "answer": answer,
            "resolved_doc_ids": [e["from"], e["to"]], "numeric_changes": dd.get("numeric_changes") or [],
            "decision_basis": dd.get("decision_basis") or {"evidence": e.get("evidence", [])},
            "limitations": ["差异为实际抽取文本的行级比较；数值变化由适配的增删行计算；不做超出来源的语义外推"],
        })
        return base

    # 4) 表格计数：按检索确定的表格，数据行=定位行减表头；只对表格实际行计数。
    count_rows: int | None = None
    if COUNT_INTENT_RE.search(q) and hits:
        tab_hits = [h for h in hits if h["doc_id"] in docs and os.path.splitext(docs[h["doc_id"]].get("library_relpath") or "")[1].lower() in (".csv", ".tsv", ".xlsx")]
        if tab_hits:
            did = tab_hits[0]["doc_id"]
            count_rows = _count_rows(out, idx, did)
            if count_rows is not None:
                d = docs[did]
                rows = [s for s in idx["segments"] if s["doc_id"] == did and (s["locator"].startswith("row:") or "!row:" in s["locator"])]
                first, last = (rows[0], rows[-1]) if rows else ({"locator": "", "text": ""}, {"locator": "", "text": ""})
                cite = _citation(docs, did, f"{first['locator']}..{last['locator']}", f"表头：{first['text']}；末行：{last['text']}")
                base.update({"status": "answered", "answer_type": "table_count", "citations": [cite], "resolved_doc_ids": [did], "answer": f"按索引中 `{d['library_relpath']}` 的实际表格行统计，共 {count_rows} 条数据记录（不含第 1 行表头，共 {len(rows)} 行含表头）。定位：{first['locator']} 至 {last['locator']}。", "limitations": ["计数对象是最相关表格的实际数据行；不把说明段落中的数字当表格行数"]})
                return base

    # 5) 通用抽取式问答：只复述可定位的原文，证据不足则不答。
    if not hits:
        base.update({"answer": "当前落库索引中没有找到足够证据回答该问题。", "limitations": ["未找到匹配正文/别名/行政说明；不猜测"]})
        return base
    top = hits[0]["score"]
    qterms = query_terms(q)
    total_weight = sum(w for _, w in qterms) or 1.0
    best_cov = 0.0
    for h in hits:
        hay = (h.get("quote", "") + "\n" + h.get("locator", "") + "\n" + h.get("title", "")).casefold()
        best_cov = max(best_cov, sum(w for t, w in qterms if t in hay) / total_weight)
    if top < 1.0 or best_cov < 0.45:
        base.update({"answer": "检索得分不足，不能可靠定位答案依据。", "limitations": ["证据不足"]})
        return base
    selected = []
    for h in hits:
        if h["kind"] != "segment":
            continue
        if h["quote"] not in [x["quote"] for x in selected]:
            selected.append(h)
        if len(selected) >= 3:
            break
    if not selected:
        base.update({"answer": "只有间接目录/别名线索，没有可回答问题的原文段落。", "limitations": ["证据不足"]})
        return base
    if re.search(r"谁|哪位|负责人|who (?:was|is|did)",qlow) and not any(re.search(r"负责|签名|责任人|操作员|姓名|author|operator|signed|performed by",h["quote"],re.I) for h in selected):
        base.update(answer="匹配材料未明确列出所问人员。需补具名记录，不能从机构或设备归属推断个人。",limitations=["缺少人员与操作的直接关联证据"])
        return base
    citations = [_citation(docs, h["doc_id"], h["locator"], h["quote"]) for h in selected]
    for c in citations:
        c['version']=vmap.get('nodes',{}).get(c['doc_id'],{}).get('version')
    parts = [f"{h['quote'][:360]}" for h in selected]
    answer = "根据落库原文证据：" + " ｜ ".join(parts) + "。以上为抽取式原文摘录，未添加资料未支持的断言。"
    limitations = ["抽取式回答；请按引用定位核对上下文"]
    latest = core.read_json(out / "manifests" / "versions.json").get("latest_by_doc", {}) if (out / "manifests" / "versions.json").exists() else {}
    warn = sorted({"引用的 " + h["doc_id"] + " 不是最新版；明确版本说明指向 " + latest[h["doc_id"]] for h in selected if h["doc_id"] in latest})
    if warn:
        limitations.extend(warn)
    base.update({"status": "answered", "answer_type": "extractive_text", "citations": citations, "resolved_doc_ids": sorted({h["doc_id"] for h in selected}), "answer": answer, "limitations": limitations})
    return base


def _finalize_answer(answer: dict[str, Any], docs: dict[str, Any]) -> dict[str, Any]:
    """逐引用补齐原始路径、版本、坐标、原文、哈希与证据范围。"""
    cits = [c for c in answer.get("citations", []) if isinstance(c, dict)]
    for c in cits:
        d = docs.get(c.get("doc_id"))
        if d:
            c.setdefault("source_relpath", d.get("source_relpath") or "")
            c.setdefault("library_relpath", d.get("library_relpath") or "")
            c.setdefault("version", d.get("version") or None)
            c.setdefault("work_id", d.get("work_id") or None)
            c.setdefault("sha256", d.get("sha256") or "")
        if not c.get("evidence_scope"):
            if c.get("derived"):
                c["evidence_scope"] = "derived_version_diff_from_original_quotes"
            elif "evidence_source" in c:
                c["evidence_scope"] = "registry_or_administrative_evidence"
            else:
                c["evidence_scope"] = "indexed_original_quote"
    answer["evidence_scope"] = {
        "status": answer.get("status"),
        "answer_type": answer.get("answer_type"),
        "original_paths": sorted({c.get("source_relpath") or c.get("path") for c in cits if c.get("source_relpath") or c.get("path")}),
        "versions": sorted({str(c["version"]) for c in cits if c.get("version") not in (None, "")}),
        "locators": [c.get("locator") for c in cits if c.get("locator")],
        "quotes": [c.get("quote") for c in cits if c.get("quote")],
        "quote_count": sum(1 for c in cits if c.get("quote")),
        "limits": answer.get("limitations", []),
        "note": "引用范围仅限所列落库原文/登记/派生差异；未涵盖的材料不作断言",
    }
    return answer


def answer_question(question: str, out: Path, db_path: Path | None = None) -> dict[str, Any]:
    db = db_path or (out / "index" / "library.sqlite")
    answer = _answer_question_core(question, out, db)
    return _finalize_answer(answer, load_index(db)["docs"])


def _extract_questions(case: dict[str, Any], policy: dict[str, Any], out: Path) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    normalized: set[str] = set()
    def add(q: str, source: str) -> None:
        if not isinstance(q, str) or not q.strip():
            return
        q = q.strip()
        norm = re.sub(r"[\s`'\"“”]+", "", q).casefold()
        if norm and norm not in normalized:
            normalized.add(norm)
            found.append({"question": q, "question_source": source})
    for key in ("questions", "queries", "search_queries", "user_questions", "asks", "qas"):
        val = case.get(key)
        if isinstance(val, list):
            for i, item in enumerate(val):
                if isinstance(item, str):
                    add(item, f"case.json:{key}[{i}]")
                elif isinstance(item, dict):
                    q = item.get("question") or item.get("query") or item.get("text")
                    add(q, f"case.json:{key}[{i}]")
    for i, item in enumerate(policy.get("questions") or []):
        add(item if isinstance(item, str) else str(item.get("question", "") if isinstance(item, dict) else item), f"policy.questions[{i}]")
    docs = core.read_jsonl(out / "manifests" / "files.jsonl")
    for d in docs:
        base = os.path.basename(d.get("canonical_source") or "")
        if not re.search(r"(?i)^(questions?|queries|检索问答|问题清单)\.(md|txt|json|csv)$", base):
            continue
        p = out / Path(*d["library_relpath"].split("/")) if d.get("library_relpath") else None
        if not p or not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        if base.lower().endswith(".json"):
            try:
                obj = json.loads(text)
                items = obj.get("questions", obj) if isinstance(obj, dict) else obj
                for i, item in enumerate(items or []):
                    add(item.get("question") if isinstance(item, dict) else str(item), f"{base}#item{i}")
            except Exception:
                pass
        elif base.lower().endswith(".csv"):
            for i, row in enumerate(csv.DictReader(io.StringIO(text))):
                add(row.get("question") or row.get("query") or row.get("问题") or "", f"{base}#row{i+2}")
        else:
            for i, line in enumerate(text.splitlines(), start=1):
                m = re.match(r"^\s*(?:\d+[.)、]|[-*])?\s*(.{2,300}[?？])\s*$", line)
                if m:
                    add(m.group(1), f"{base}#L{i}")
    return found


def enrich_search(
    result: dict[str, Any],
    inp: Path,
    out: Path,
    case: dict[str, Any],
    policy: dict[str, Any],
    operations: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any]:
    manifests = out / "manifests"
    docs = core.read_jsonl(manifests / "files.jsonl")
    segments = core.read_jsonl(manifests / "segments.jsonl")
    aliases = core.read_jsonl(manifests / "aliases.jsonl") if (manifests / "aliases.jsonl").exists() else []
    notes = core.read_jsonl(manifests / "notes.jsonl") if (manifests / "notes.jsonl").exists() else []
    versions = core.read_json(manifests / "versions.json") if (manifests / "versions.json").exists() else {"edges": []}
    metadata = core.read_json(manifests / "metadata.json") if (manifests / "metadata.json").exists() else {}
    db_path = out / "index" / "library.sqlite"
    counts = build_index(db_path, docs, segments, aliases, notes, versions.get("edges", []), metadata)
    value_conflicts = detect_value_conflicts(load_index(db_path))
    core.dump_json(manifests / "value_conflicts.json", {"schema": 1, "basis": "同一标识符在不同原文段落/来源出现不同日期；仅基于真实抽取文本，未擅自取舍", "conflicts": value_conflicts})
    result["value_conflicts"] = value_conflicts
    result["summary"]["value_conflicts"] = len(value_conflicts)
    questions = _extract_questions(case, policy, out)
    qa_rows = [answer_question(q["question"], out, db_path) | {"question_source": q["question_source"]} for q in questions]
    source_questions=case.get("questions",[])
    for i,draft in enumerate(qa_rows):
        draft["review_required"]=True
        if isinstance(source_questions,list) and i<len(source_questions) and isinstance(source_questions[i],dict):
            item=source_questions[i]
            if item.get('question')==draft['question']:
                draft['question_id']=item.get('id',item.get('question_id',draft['question_id']))
    qa_doc = {"schema": 1, "generated_at": core.now_utc(), "index": "index/library.sqlite", "questions": qa_rows}
    core.dump_json(out / "qa_results.json", qa_doc)
    probes = []
    probe_queries = [q["question"] for q in questions[:5]] or [d.get("title") or d["doc_id"] for d in docs[:5]]
    for pq in probe_queries[:5]:
        probes.append(search_index(db_path, pq, limit=5))
    core.dump_json(out / "search_results.json", {"schema": 1, "note": "自动检索探针，仅展示排序证据，不是问答结论", "searches": probes})
    result["search_index"] = {"path": "index/library.sqlite", "counts": counts, "source": "library+manifests", "note": "索引为派生产物；正文片段、别名、说明与版本边均保存定位"}
    result["qa"] = {"path": "qa_results.json", "question_count": len(qa_rows), "status_counts": {s: sum(1 for x in qa_rows if x["status"] == s) for s in sorted({x["status"] for x in qa_rows})}, "search_probes_path": "search_results.json"}
    result["answers"] = qa_rows
    for draft in qa_rows:
        draft["review_required"] = True
    result["summary"]["qa_questions"] = len(qa_rows)
    result["summary"]["qa_answered"] = sum(1 for x in qa_rows if x["status"] == "answered")
    result["summary"]["index_segments"] = counts["segments"]
    for a in ("index/library.sqlite", "qa_results.json", "search_results.json", "manifests/value_conflicts.json"):
        if a not in result["artifacts"]:
            result["artifacts"].append(a)
    result.setdefault("capabilities_added", []).append(f"检索问答：建立 {counts['segments']} 个正文片段与别名/说明索引，回答 {sum(1 for x in qa_rows if x['status']=='answered')}/{len(qa_rows)} 个工单问题并附引用")
    core.add_operation(operations, "search_index_and_qa", "qa_results.json", "recorded", questions=len(qa_rows), counts=counts)
    return result


def cli_search(output: str, query: str, limit: int, index: str | None = None) -> int:
    db = Path(index) if index else Path(output) / "index" / "library.sqlite"
    if not db.is_file():
        print(json.dumps({"ok": False, "error": "索引不存在；先运行 run 或 rebuild-index"}, ensure_ascii=False))
        return 2
    print(json.dumps(search_index(db, query, limit), ensure_ascii=False, indent=2))
    return 0


def cli_ask(output: str, question: str, index: str | None = None) -> int:
    db = Path(index) if index else Path(output) / "index" / "library.sqlite"
    if not db.is_file():
        print(json.dumps({"ok": False, "error": "索引不存在；先运行 run 或 rebuild-index"}, ensure_ascii=False))
        return 2
    print(json.dumps(answer_question(question, Path(output), db), ensure_ascii=False, indent=2))
    return 0
