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
from vault.version import VERSION  # noqa: E402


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
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "capabilities":
        from vault.version import CAPABILITIES

        print(json.dumps({"version": VERSION, "capabilities": list(CAPABILITIES)}, ensure_ascii=False, indent=2))
        return 0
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
