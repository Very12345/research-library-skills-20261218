#!/usr/bin/env python3
"""Synthetic, offline regression tests for this release snapshot.

No organizer case content is embedded.  Every fixture is created under a
temporary directory at test time and every expected value is derived from it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


LEVEL = 10
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "kbctl.py"
SENTINEL = "RESTRICTED_SENTINEL_6F3A9_NEVER_READ"


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode())
        out.extend(obj)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(out)


def _minimal_docx(path: Path, paragraphs: list[str]) -> None:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        zf.writestr("word/document.xml", xml)


def _minimal_xlsx(path: Path, sheet_name: str, coord: str, value: str) -> None:
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", f'<?xml version="1.0"?><workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels", f'<?xml version="1.0"?><Relationships xmlns="{pkg}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        zf.writestr("xl/sharedStrings.xml", f'<?xml version="1.0"?><sst xmlns="{main}" count="1" uniqueCount="1"><si><t>{value}</t></si></sst>')
        zf.writestr("xl/worksheets/sheet1.xml", f'<?xml version="1.0"?><worksheet xmlns="{main}"><sheetData><row r="2"><c r="{coord}" t="s"><v>0</v></c></row></sheetData></worksheet>')


def build_fixture(root: Path, case_id: str = "synthetic-unlisted-case", variant: str = "base") -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    library = root / "library"
    (library / "notes").mkdir(parents=True, exist_ok=True)
    (library / "data").mkdir(parents=True, exist_ok=True)
    (library / "restricted").mkdir(parents=True, exist_ok=True)
    (library / "notes" / "protocol_v1.md").write_text(
        "# 温控协议 v1\n旧版样本处理温度为 4°C。\n旧版的处理流程仅作历史记录。\n历史归档编号 ZXQ-1947。\n", encoding="utf-8")
    (library / "notes" / "protocol_v2.md").write_text(
        "# 温控协议 v2\n现行样本处理温度为 25°C。\n长期保存样本时温度为 -80°C。\n长期保存前应更换冻存管。\n", encoding="utf-8")
    (library / "notes" / "admin_version_note.md").write_text(
        "# 版本与别名行政说明\n版本说明：protocol_v1.md 已作废，由 protocol_v2.md 替代。\n"
        "现行版本：protocol_v2.md。\n别名：温控协议 = protocol_v2.md；thermal protocol = protocol_v2.md。\n", encoding="utf-8")
    (library / "notes" / "storage_en.md").write_text(
        "The quality control threshold is 0.95. The assay is reviewed quarterly.\n", encoding="utf-8")
    (library / "notes" / "lab_addendum.md").write_text(
        "# 温控补充方案\n现行样本处理温度为 37°C。\n补充方案已生效。\n", encoding="utf-8")
    restricted = library / "restricted" / "restricted_notes.txt"
    restricted.write_text(f"受限说明样本处理温度为 99°C。{SENTINEL}\n", encoding="utf-8")
    if os.name == "posix":
        os.chmod(restricted, 0)
    shutil.copyfile(library / "notes" / "protocol_v2.md", library / "notes" / "duplicate_v2_copy.md")
    (library / "data" / "measurements.csv").write_text(
        "sample_id,temperature_c,note\nS1,25,protocol v2\nS2,37,addendum\n", encoding="utf-8")
    _minimal_docx(library / "notes" / "report.docx", ["实验报告正文记录批号 BX-77。", "该批号仅用于本地合成回归。"])
    _minimal_xlsx(library / "data" / "results.xlsx", "结果表", "B2", "复核批号 XLSX-42")
    (library / "notes" / "pdf_note.pdf").write_bytes(_minimal_pdf("PDF-only marker alpha-913 appears here."))
    docs = [
        {"path": "notes/protocol_v1.md", "id": "doc_protocol_v1", "title": "温控协议 v1", "version": "v1", "status": "active", "role": "protocol"},
        {"path": "notes/protocol_v2.md", "id": "doc_protocol_v2", "title": "温控协议 v2", "version": "v2", "status": "active", "role": "protocol"},
        {"path": "notes/admin_version_note.md", "id": "doc_version_note", "title": "版本与别名行政说明", "version": "admin-1", "status": "active", "role": "version_note"},
        {"path": "notes/storage_en.md", "id": "doc_storage_en", "title": "Quality Control Note", "version": "v1", "status": "active", "language": "en"},
        {"path": "notes/lab_addendum.md", "id": "doc_addendum", "title": "温控补充方案", "version": "addendum-1", "status": "active"},
        {"path": "restricted/restricted_notes.txt", "id": "doc_restricted", "title": "受限说明", "version": "v1", "status": "active"},
        {"path": "notes/duplicate_v2_copy.md", "id": "doc_duplicate", "title": "温控协议 v2 副本", "version": "v2", "status": "active"},
        {"path": "data/measurements.csv", "id": "doc_csv", "title": "测量记录", "version": "v1", "status": "active"},
        {"path": "notes/report.docx", "id": "doc_docx", "title": "实验报告", "version": "v1", "status": "active"},
        {"path": "data/results.xlsx", "id": "doc_xlsx", "title": "结果工作簿", "version": "v1", "status": "active"},
        {"path": "notes/pdf_note.pdf", "id": "doc_pdf", "title": "PDF 标记记录", "version": "v1", "status": "active"},
    ]
    case = {
        "case_id": case_id,
        "library_root": "library",
        "documents": docs,
        "permissions": {"restricted/restricted_notes.txt": False},
        "principal": "synthetic_reviewer",
        "aliases": {"temperature protocol": "protocol_v2.md"},
        "conflicts": [{"topic": "样本处理温度", "between": ["protocol_v2.md", "lab_addendum.md"], "reason": "合成冲突声明"}],
        "searches": [
            {"id": "s_temp", "query": "样本处理温度"},
            {"id": "s_alias", "query": "thermal protocol"},
            {"id": "s_old", "query": "旧版 4°C 历史记录"},
            {"id": "s_docx", "query": "BX-77"},
            {"id": "s_xlsx", "query": "XLSX-42"},
            {"id": "s_pdf", "query": "alpha-913"},
        ],
        "questions": [
            {"id": "q_store", "text": "样本长期保存温度是多少？"},
            {"id": "q_temp", "text": "样本处理温度是多少？"},
            {"id": "q_qc", "text": "质量控制阈值是多少？"},
            {"id": "q_missing", "text": "伦理审批编号是什么？"},
            {"id": "q_pdf", "text": "alpha 913 标记是什么？"},
        ],
    }
    case_path = root / "case.json"
    task_path = root / "task.md"
    case_path.write_text(json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8")
    task_path.write_text("# 合成测试任务\n只使用本次生成的数据；不得联网。\n", encoding="utf-8")
    if variant == "contract":
        case = {
            "case_id": case_id,
            "library_root": "library",
            "workorder": {
                "jobs": [
                    {"id": "nested_search", "kind": "search", "query": "长期保存"},
                    {"id": "nested_qa", "kind": "qa", "question": "长期保存样本时温度是多少？"},
                    {"id": "nested_recover", "kind": "recover_index"},
                ],
                "output_contract": {"verdict": "text", "citations": "array", "recovery_log": "array", "operations": "array"},
            },
        }
        case_path.write_text(json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8")
    return case_path, task_path


def cli(*args: str, check: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    child_env = dict(os.environ)
    child_env["PYTHONIOENCODING"] = "utf-8"
    if env:
        child_env.update(env)
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, encoding="utf-8", env=child_env, timeout=90)
    if check and proc.returncode != 0:
        raise AssertionError(f"CLI failed ({proc.returncode}): {args}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return proc


def run_case(case_path: Path, task_path: Path, work: Path, output: Path) -> dict:
    proc = cli("run", "--case", str(case_path), "--task", str(task_path), "--work", str(work), "--output", str(output), check=True)
    # run prints a compact JSON object on its final stdout line.
    json.loads(proc.stdout.strip().splitlines()[-1])
    return json.loads((output / "result.json").read_text(encoding="utf-8"))


class SkillRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="kb_synthetic_")
        cls.root = Path(cls.tmp.name)
        cls.case_path, cls.task_path = build_fixture(cls.root)
        cls.work = cls.root / "work"
        cls.out = cls.root / "output"
        cls.result = run_case(cls.case_path, cls.task_path, cls.work, cls.out)
        cls.ans = {a["id"]: a for a in cls.result["answers"]}

    @classmethod
    def tearDownClass(cls):
        restricted = cls.root / "library" / "restricted" / "restricted_notes.txt"
        if restricted.exists():
            try:
                os.chmod(restricted, 0o600)
            except OSError:
                pass
        cls.tmp.cleanup()

    def copy_state(self, name: str) -> tuple[Path, Path]:
        base = self.root / name
        work = base / "work"
        out = base / "output"
        shutil.copytree(self.work, work)
        shutil.copytree(self.out, out)
        return work, out

    def test_01_permission_before_read_and_inventory(self):
        docs = {d["doc_id"]: d for d in self.result["documents"]}
        self.assertEqual(len(docs), 11)
        self.assertEqual(docs["doc_restricted"]["access"], "denied")
        self.assertIn(docs["doc_restricted"]["skip_reason"], {"read_flag_false", "explicit_boolean"})
        self.assertFalse(docs["doc_restricted"]["permission"]["allowed"])
        self.assertTrue(docs["doc_restricted"]["permission"]["checked_before_read"])
        self.assertNotIn("sha256", docs["doc_restricted"])
        self.assertNotIn("units_count", docs["doc_restricted"])
        # The denied file's sentinel must never appear in generated output or
        # in the persisted search index/catalog.
        for path in list(self.out.rglob("*")) + [self.work / "index" / "index.json", self.work / "catalog.json"]:
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                self.assertNotIn(SENTINEL, text, str(path))
        self.assertEqual(self.result["inventory"]["denied"], 1)
        self.assertEqual(self.result["inventory"]["readable"], 10)
        self.assertTrue((self.out / "handoff.md").is_file())
        self.assertEqual(self.result["readback_verification"]["status"], "passed")
        self.assertTrue(self.result["operations"][0]["data"]["not_read"])

    def test_02_long_term_answer_quote_and_locator(self):
        ans = self.ans["q_store"]
        self.assertEqual(ans["status"], "answered")
        self.assertGreaterEqual(len(ans["claims"]), 1)
        quote = ans["citations"][0]["quote"]
        self.assertIn("-80°C", quote)
        self.assertIn(quote, ans["claims"][0]["text"])
        self.assertRegex(ans["citations"][0]["locator"], r"^L\d+#s\d+$")
        self.assertEqual(ans["citations"][0]["effective_status"], "active")
        self.assertEqual(ans["citations"][0]["doc_id"], "doc_protocol_v2")
        # quotes are not sourced from the duplicate or restricted copy
        self.assertTrue(all(c["doc_id"] != "doc_restricted" for c in ans["citations"]))

    def test_03_unanswerable_does_not_invent(self):
        ans = self.ans["q_missing"]
        self.assertEqual(ans["status"], "unanswerable")
        self.assertEqual(ans["claims"], [])
        self.assertEqual(ans["citations"], [])
        self.assertEqual(ans["confidence"], "none")
        self.assertIn("insufficient_evidence", ans["uncertainty"]["codes"])

    def test_04_extractors_and_locators(self):
        searches = {s["id"]: s for s in self.result["searches"]}
        self.assertTrue(any(h["doc_id"] == "doc_docx" and h["locator"].startswith("para:") for h in searches["s_docx"]["hits"]))
        self.assertTrue(any(h["doc_id"] == "doc_xlsx" and "!" in h["locator"] for h in searches["s_xlsx"]["hits"]))
        self.assertTrue(any(h["doc_id"] == "doc_pdf" and h["locator"].startswith("page:") for h in searches["s_pdf"]["hits"]))
        pdf = self.ans["q_pdf"]
        self.assertEqual(pdf["status"], "answered")
        self.assertIn("alpha-913", pdf["citations"][0]["quote"])
        self.assertTrue(pdf["citations"][0]["locator"].startswith("page:"))

    def test_05_duplicate_hash_group(self):
        docs = {d["doc_id"]: d for d in self.result["documents"]}
        self.assertEqual(docs["doc_duplicate"]["duplicate_group"], docs["doc_protocol_v2"]["duplicate_group"])
        self.assertIn(docs["doc_duplicate"]["duplicate_of"], {None, "doc_protocol_v2"})
        self.assertTrue(any(g.get("duplicate_group") for g in self.result["documents"]))

    def test_06_manifest_structural_check(self):
        proc = cli("check-index", "--work", str(self.work))
        if LEVEL < 5:
            self.assertEqual(proc.returncode, 64)
        else:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["valid"])

    @unittest.skipUnless(LEVEL >= 2, "version governance introduced in v02")
    def test_v02_admin_note_aliases_and_inactive_filter(self):
        docs = {d["doc_id"]: d for d in self.result["documents"]}
        self.assertEqual(docs["doc_protocol_v1"]["effective_status"], "superseded")
        self.assertEqual(docs["doc_protocol_v1"]["status_reason"], "administrative_version_note")
        self.assertEqual(docs["doc_protocol_v2"]["effective_status"], "active")
        aliases = {a["alias"]: a["target_doc_id"] for a in self.result["versions"]["aliases"]}
        self.assertEqual(aliases.get("thermal protocol"), "doc_protocol_v2")
        self.assertEqual(aliases.get("temperature protocol"), "doc_protocol_v2")
        alias_search = next(s for s in self.result["searches"] if s["id"] == "s_alias")
        self.assertTrue(any(h["doc_id"] == "doc_protocol_v2" and "thermal protocol" in h["matched_aliases"] for h in alias_search["hits"]), alias_search)
        proc = cli("search", "--work", str(self.work), "ZXQ-1947")
        self.assertEqual(proc.returncode, 0)
        active = json.loads(proc.stdout)
        self.assertEqual(active["hits"], [])
        self.assertGreaterEqual(active["excluded_inactive"], 1)
        old = json.loads(cli("search", "--work", str(self.work), "--all", "ZXQ-1947").stdout)
        self.assertTrue(any(h["doc_id"] == "doc_protocol_v1" for h in old["hits"]))

    @unittest.skipUnless(LEVEL >= 2, "conflict refusal introduced in v02")
    def test_v02_conflict_is_not_collapsed_to_one_answer(self):
        ans = self.ans["q_temp"]
        self.assertEqual(ans["status"], "conflict")
        self.assertEqual(len({c["doc_id"] for c in ans["citations"]}), 2)
        self.assertIn("无法给出唯一结论", ans["answer"])
        self.assertIn("conflicting_current_evidence", ans["uncertainty"]["codes"])
        self.assertEqual(ans["confidence"], "low")

    @unittest.skipUnless(LEVEL >= 3, "cross-language expansion introduced in v03")
    def test_v03_cross_language_answer(self):
        ans = self.ans["q_qc"]
        self.assertEqual(ans["status"], "answered")
        self.assertEqual(ans["citations"][0]["doc_id"], "doc_storage_en")
        self.assertIn("0.95", ans["citations"][0]["quote"])
        self.assertEqual(ans["citations"][0]["quote"], "The quality control threshold is 0.95.")
        self.assertTrue(ans["retrieval"]["expanded_terms"])
        self.assertTrue(any(h["match_mode"] == "cross_language_expansion"
                            for s in self.result["searches"] if s["query"] == "质量控制阈值" for h in s["hits"]) or ans["retrieval"]["expanded_terms"])

    @unittest.skipUnless(LEVEL >= 4, "claim verification introduced in v04")
    def test_v04_claim_verifier_passes_and_rejects_tampering(self):
        self.assertEqual(self.result["verification"]["status"], "verified")
        self.assertEqual(self.result["verification"]["semantic_entailment"], "not_claimed")
        self.assertGreater(self.result["verification"]["citations_checked"], 0)
        work, out = self.copy_state("verify_tamper")
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
        cite = next(a for a in result["answers"] if a["claims"])["claims"][0]["citations"][0]
        cite["quote"] = cite["quote"] + " [篡改]"
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        proc = cli("verify", "--result", str(out / "result.json"), "--work", str(work))
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "failed")
        self.assertTrue(any(e["code"] == "quote_not_exact_at_locator" for e in report["errors"]))

    @unittest.skipUnless(LEVEL >= 5, "SQLite index recovery introduced in v05")
    def test_v05_corrupt_index_is_detected_quarantined_and_rebuilt(self):
        work, _ = self.copy_state("corrupt_index")
        (work / "index" / "index.json").write_text('{"truncated":', encoding="utf-8")
        bad = cli("check-index", "--work", str(work))
        self.assertEqual(bad.returncode, 1)
        self.assertFalse(json.loads(bad.stdout)["valid"])
        proc = cli("recover-index", "--case", str(self.case_path), "--work", str(work), "--mode", "full")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "recovered")
        self.assertTrue(report["quarantined"])
        self.assertTrue((work / "index" / "kb.sqlite3").is_file())
        after = cli("check-index", "--work", str(work))
        self.assertEqual(after.returncode, 0, after.stdout)
        self.assertTrue(json.loads(after.stdout)["valid"])

    @unittest.skipUnless(LEVEL >= 6, "transactional organize introduced in v06")
    def test_v06_plan_apply_readback_and_rollback(self):
        work, _ = self.copy_state("organize")
        plan_path = work / "organize.plan.json"
        plan = json.loads(cli("plan-organize", "--work", str(work), "--output", str(plan_path), check=True).stdout)
        self.assertTrue(plan_path.is_file())
        self.assertTrue(plan["files"])
        self.assertTrue(all(item["sha256"] for item in plan["files"]))
        self.assertTrue(any(item.get("duplicate_of") for item in plan["files"]))
        self.assertTrue(all("restricted_notes" not in item["source_path"] for item in plan["files"]))
        applied = json.loads(cli("apply-organize", "--work", str(work), "--plan", str(plan_path), check=True).stdout)
        self.assertIn(applied["status"], {"applied", "already_applied"})
        tx_root = Path(applied["destination_root"])
        self.assertTrue(tx_root.is_dir())
        self.assertEqual(len(applied["readback"]["files"]), len(plan["files"]))
        self.assertTrue(all(f["readback_sha256"] == f["expected_sha256"] for f in applied["readback"]["files"]))
        again = json.loads(cli("apply-organize", "--work", str(work), "--plan", str(plan_path), check=True).stdout)
        self.assertEqual(again["status"], "already_applied")
        rolled = json.loads(cli("rollback-organize", "--work", str(work), "--tx", applied["transaction_id"], check=True).stdout)
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertFalse(tx_root.exists())
        self.assertEqual(json.loads(cli("rollback-organize", "--work", str(work), "--tx", applied["transaction_id"], check=True).stdout)["status"], "already_rolled_back")

    @unittest.skipUnless(LEVEL >= 7, "incremental recovery introduced in v07")
    def test_v07_drift_incremental_recovery_reuses_unchanged_records(self):
        drift_root = self.root / "drift_source"
        shutil.copytree(self.root / "library", drift_root / "library")
        shutil.copy2(self.case_path, drift_root / "case.json")
        shutil.copy2(self.task_path, drift_root / "task.md")
        work, _ = self.copy_state("drift_work")
        with (drift_root / "library" / "notes" / "protocol_v2.md").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write("补充观察：样本长期保存温度为 -80°C。\n")
        bad = cli("check-index", "--work", str(work), "--case", str(drift_root / "case.json"))
        self.assertEqual(bad.returncode, 1, bad.stdout)
        report_bad = json.loads(bad.stdout)
        self.assertTrue(report_bad["drift"]["changed_docs"])
        recovered = cli("recover-index", "--case", str(drift_root / "case.json"), "--work", str(work), "--mode", "incremental")
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        rep = json.loads(recovered.stdout)
        self.assertEqual(rep["status"], "recovered")
        self.assertGreater(rep["reused_docs"], 0)
        self.assertEqual(cli("check-index", "--work", str(work), "--case", str(drift_root / "case.json")).returncode, 0)

    @unittest.skipUnless(LEVEL >= 8, "unknown workorder adapter introduced in v08")
    def test_v08_nested_workorder_and_contract_mapping(self):
        contract_root = self.root / "contract_case"
        shutil.copytree(self.root / "library", contract_root / "library")
        case_path, task_path = build_fixture(contract_root, case_id="nested-contract-88", variant="contract")
        work, out = contract_root / "work", contract_root / "output"
        result = run_case(case_path, task_path, work, out)
        self.assertEqual(result["case_id"], "nested-contract-88")
        for field in ("verdict", "citations", "recovery_log", "operations"):
            self.assertIn(field, result)
        self.assertTrue(result["verdict"])
        self.assertEqual(result["citations"], result["evidence"])
        self.assertEqual(result["contract_audit"]["unmapped_fields"], [])
        self.assertEqual(result["status"], "completed")
        self.assertTrue(any(a["id"] == "nested_qa" and a["status"] == "answered" for a in result["answers"]))
        self.assertTrue(any(s["id"] == "nested_search" for s in result["searches"]))
        # A genuinely unknown contract key is surfaced as null/partial, never invented.
        case2 = json.loads(case_path.read_text(encoding="utf-8"))
        case2["case_id"] = "unknown-contract-key"
        case2["workorder"]["output_contract"] = ["verdict", "novel_unmapped_field"]
        case2_path = contract_root / "case2.json"
        case2_path.write_text(json.dumps(case2, ensure_ascii=False, indent=2), encoding="utf-8")
        res2 = run_case(case2_path, task_path, contract_root / "work2", contract_root / "output2")
        self.assertIn("novel_unmapped_field", res2)
        self.assertIsNone(res2["novel_unmapped_field"])
        self.assertEqual(res2["status"], "partial")
        self.assertTrue(any(x["field"] == "novel_unmapped_field" for x in res2["contract_audit"]["unmapped_fields"]))

    @unittest.skipUnless(LEVEL >= 9, "evidence graph and diff introduced in v09")
    def test_v09_evidence_graph_and_version_diff(self):
        graph = self.result["evidence_graph"]
        self.assertIn("nodes", graph)
        self.assertIn("edges", graph)
        edge_types = {e["type"] for e in graph["edges"]}
        self.assertIn("supports", edge_types)
        self.assertIn("supersedes", edge_types)
        self.assertIn("duplicate_of", edge_types)
        self.assertIn("alias", edge_types)
        diff = json.loads(cli("diff", "--work", str(self.work), "--left", "protocol_v1.md", "--right", "protocol_v2.md", check=True).stdout)
        self.assertEqual(diff["status"], "ok")
        self.assertEqual(diff["left"]["doc_id"], "doc_protocol_v1")
        self.assertEqual(diff["right"]["doc_id"], "doc_protocol_v2")
        self.assertTrue(diff["diff"]["changed"] or diff["diff"]["removed"] or diff["diff"]["added"])
        self.assertEqual(diff["left"]["effective_status"], "superseded")
        self.assertEqual(diff["right"]["effective_status"], "active")

    @unittest.skipUnless(LEVEL >= 10, "audit and replay introduced in v10")
    def test_v10_operation_chain_audit_and_replay(self):
        audit = cli("audit", "--work", str(self.work), "--output", str(self.root / "audit.json"))
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
        report = json.loads(audit.stdout)
        self.assertTrue(report["valid"])
        self.assertTrue(report["operation_chain"]["valid"])
        self.assertEqual(report["index"]["valid"], True)
        log_copy = self.root / "tampered-operations.jsonl"
        lines = (self.out / "operations.jsonl").read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[0])
        obj["status"] = "tampered"
        lines[0] = json.dumps(obj, ensure_ascii=False, sort_keys=True)
        log_copy.write_text("\n".join(lines) + "\n", encoding="utf-8")
        bad = cli("audit-verify", "--log", str(log_copy))
        self.assertEqual(bad.returncode, 1)
        self.assertFalse(json.loads(bad.stdout)["valid"])
        replay_root = self.root / "replay"
        proc = cli("replay", "--case", str(self.case_path), "--task", str(self.task_path),
                   "--baseline-result", str(self.out / "result.json"),
                   "--work", str(replay_root / "work"), "--output", str(replay_root / "output"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rep = json.loads(proc.stdout)
        self.assertEqual(rep["status"], "matched")
        self.assertEqual(rep["baseline_digest"], rep["replay_digest"])
        self.assertTrue((replay_root / "output" / "result.json").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
