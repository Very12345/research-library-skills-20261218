#!/usr/bin/env python3
"""研究资料归位与归档 Skill 的唯一命令入口。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from vault import pipeline  # noqa: E402
from vault.version import VERSION, enabled  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="weekly.py",
        description="科研资料真实归位、版本关系、检索与归档恢复（离线、标准库）。",
    )
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="读取工单与输入，执行本版本启用的完整流水线")
    run.add_argument("--input", default="/input", help="已授权输入目录")
    run.add_argument("--case", default=None, help="case.json 路径（默认 INPUT/case.json）")
    run.add_argument("--output", default="/app/output", help="最终交付目录")
    run.add_argument("--work", default="/app/work", help="工作目录")
    run.add_argument("--policy", default=None, help="可选的明确工单策略 JSON")

    sub.add_parser("capabilities", help="输出本版本的启用能力与命令")
    if enabled("search"):
        search = sub.add_parser("search", help="在已建 SQLite 索引中检索正文/别名/行政说明")
        search.add_argument("--output", default="/app/output")
        search.add_argument("--index", default=None, help="可选数据库路径，默认 OUTPUT/index/library.sqlite")
        search.add_argument("--query", required=True)
        search.add_argument("--limit", type=int, default=8)
        ask = sub.add_parser("ask", help="基于索引做有原文证据的抽取式问答")
        ask.add_argument("--output", default="/app/output")
        ask.add_argument("--index", default=None)
        ask.add_argument("--question", required=True)
    if enabled("archive"):
        restore = sub.add_parser("restore", help="先校验归档哈希，再安全解包到空目录并逐成员回读")
        restore.add_argument("--archive", required=True)
        restore.add_argument("--target", required=True)
        restore.add_argument("--manifest", default=None)
        restore.add_argument("--report", default=None)
    if enabled("verify"):
        verify = sub.add_parser("verify", help="按 deliverables.json 独立重算交付哈希")
        verify.add_argument("--output", default="/app/output")
        verify.add_argument("--report", default=None)
        repair = sub.add_parser("repair", help="只按已校验归档原子修复缺失/受损的落库文件")
        repair.add_argument("--output", default="/app/output")
        repair.add_argument("--archive", default=None)
        repair.add_argument("--manifest", default=None)
        repair.add_argument("--report", default=None)
    if enabled("recovery"):
        reb = sub.add_parser("rebuild-index", help="从恢复后的 library/manifests 重抽取并重建 SQLite 索引与审计")
        reb.add_argument("--output", default="/app/output", help="原交付目录（用于旧索引/问题探针）")
        reb.add_argument("--library", required=True, help="恢复后的 library 目录")
        reb.add_argument("--manifests", required=True, help="恢复后的 manifests 目录")
        reb.add_argument("--db", required=True, help="新索引路径")
        reb.add_argument("--report", default=None)
    if enabled("hardening"):
        plan = sub.add_parser("plan", help="只读权限元数据与分类预演；不读取候选内容、不复制、不创建输出目录")
        plan.add_argument("--input", default="/input")
        plan.add_argument("--case", default=None)
        plan.add_argument("--output", default="/app/output")
        plan.add_argument("--work", default="/app/work")
        plan.add_argument("--policy", default=None)
    if enabled("handoff"):
        audit = sub.add_parser("audit-handoff", help="端到端重新核验交付清单、字段、版本、问答、归档、恢复和索引")
        audit.add_argument("--output", default="/app/output")
        audit.add_argument("--input", default="/input", help="可选，仅用于记录；不重新读取语料")
        audit.add_argument("--report", default=None)
        fin = sub.add_parser("finalize", help="Agent 修订后的一键最终复核/收尾：同步答案→回查引用→重建归档/恢复/索引→刷新校验和与验收")
        fin.add_argument("--output", default="/app/output")
        fin.add_argument("--work", default="/app/work")
        fin.add_argument("--prefer", choices=["auto", "result", "qa"], default="auto", help="result.answers 与 qa_results 不同时优先哪份（auto 按修改时间）")
        fin.add_argument("--check-only", action="store_true", help="只读核验，不写任何文件")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "capabilities":
        from vault.version import CAPABILITIES

        print(json.dumps({"version": VERSION, "capabilities": list(CAPABILITIES)}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "search":
        from vault import retrieval

        return retrieval.cli_search(args.output, args.query, args.limit, args.index)
    if args.command == "ask":
        from vault import retrieval

        return retrieval.cli_ask(args.output, args.question, args.index)
    if args.command == "restore":
        from vault import archive

        report = archive.restore_archive(
            Path(args.archive), Path(args.target), Path(args.manifest) if args.manifest else None, Path(args.report) if args.report else None
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] == "verified" else 2
    if args.command == "verify":
        from vault import archive

        target = Path(args.report) if args.report else Path(args.output) / "verification_report.json"
        report = archive.verify_output(Path(args.output), target)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2
    if args.command == "repair":
        from vault import archive

        output = Path(args.output)
        arch = Path(args.archive) if args.archive else output / "archive" / "library_archive.zip"
        man = Path(args.manifest) if args.manifest else arch.with_name("archive_manifest.json")
        rep = Path(args.report) if args.report else output / "repair_log.json"
        report = archive.repair_output(output, arch, man if man.is_file() else None, rep)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["status"] in ("repaired", "no_action") else 2
    if args.command == "rebuild-index":
        from vault import recovery

        rep = Path(args.report) if args.report else Path(args.db).with_name("index_audit.json")
        report = recovery.rebuild_from_tree(
            Path(args.library), Path(args.manifests), Path(args.db), original_out=Path(args.output), report_path=rep
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2
    if args.command == "plan":
        from vault import hardening

        plan = hardening.plan_run(
            input_root=args.input, output_root=args.output, work_root=args.work, case_path=args.case, policy_path=args.policy
        )
        print(json.dumps({"ok": True, "mode": "dry_run", "plan": str(Path(args.work) / "plan.json"), "counts": plan["counts"]}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "audit-handoff":
        from vault import handoff

        rep = Path(args.report) if args.report else Path(args.output) / "handoff_acceptance.json"
        report = handoff.audit_handoff(Path(args.output), include_deliverables=True, report_path=rep, write_markdown=True)
        print(json.dumps({"ok": report["ok"], "verdict": report["verdict"], "failed_checks": report["failed_checks"], "limitations": report["limitations"], "report": str(rep)}, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2
    if args.command == "finalize":
        from vault import finalize

        report = finalize.finalize_output(Path(args.output), Path(args.work), prefer=args.prefer, check_only=args.check_only)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 2
    try:
        summary = pipeline.run(
            input_root=args.input,
            output_root=args.output,
            work_root=args.work,
            case_path=args.case,
            policy_path=args.policy,
        )
    except Exception as exc:  # 明确报错，不伪装成功
        if enabled("verify") and hasattr(args, "work"):
            try:
                from vault import core

                jp = Path(args.work) / "state" / "journal.jsonl"
                jp.parent.mkdir(parents=True, exist_ok=True)
                with open(jp, "a", encoding="utf-8") as jf:
                    jf.write(json.dumps({"at": core.now_utc(), "event": "run_failed", "error": type(exc).__name__, "message": str(exc)[:300]}, ensure_ascii=False) + "\n")
            except Exception:
                pass
        print(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
