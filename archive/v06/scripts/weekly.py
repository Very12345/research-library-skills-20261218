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
    try:
        summary = pipeline.run(
            input_root=args.input,
            output_root=args.output,
            work_root=args.work,
            case_path=args.case,
            policy_path=args.policy,
        )
    except Exception as exc:  # 明确报错，不伪装成功
        print(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
