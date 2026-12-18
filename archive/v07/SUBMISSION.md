# v07 提交说明：交付校验与归档修复

## 好任务

科研资料交接常把“文件名”误当成“文件身份”：同名可能是不同内容，异名可能是同一副本，行政说明中的旧称和替代关系又常散落在附件里。本题要求把真实文件落库、保存来源与权限证据、按内容判断重复与版本，并让别人能复跑和恢复。它值得做，因为只给整理建议或覆盖移动会让资料库看起来整齐、实际不可信。

## 好作品

本版是 `research-vault-steward` 的可执行中文 Skill（v07），入口固定为 `/skills/weekly-skill/scripts/weekly.py`，仅用 Python 标准库、离线运行。

```bash
python3 /skills/weekly-skill/scripts/weekly.py run \
  --input /input --output /app/output --work /app/work
```

主流程：先读工单和明确策略 → 权限前置盘点 → SHA-256 与字节数判重 → 真实复制到 `library/` → 落库后回读 → 写入逐来源、逐字段和操作证据。输出以 `/app/output/result.json` 为机器入口，配套 `library/`、`manifests/`、`report.md`、`deliverables.json`。

本版新增或强化的可执行能力：

- 新增 `verify`：按 `deliverables.json` 独立重算所有交付文件的 SHA-256/大小，检查缺失、篡改与未登记文件，输出 `verification_report.json`，失败时非零退出。
- 新增 `repair`：从已校验归档恢复并逐个比对清单，只原子替换哈希不符或缺失的落库文件，把修复动作追加到 `repair_log.json`；不覆盖不同内容、不伪造修复成功。
- 新增运行日志 `state/journal.jsonl`（阶段开始/完成/失败）与 `verify` 后的结果状态重算；归档/恢复/索引任一失败进入阻断问题。

适用：已获授权的本地科研目录、含别名/行政版本说明的交接、检索问答、归档恢复演练。边界：不联网、不绕过权限或禁读、不 OCR、不猜测缺失字段，不代替法律留存判断；源目录只读，所有修改只发生在 `/app/output` 与 `/app/work`。

## 好效果

本版发布前用本地**合成**测试夹具做黑盒回归（命令、实际落库文件、哈希、回读、索引、解包和异常路径），并保留退出码与断言结果在交付包外的 `ready-v07.txt`。这些测试数据是自造回归材料，不是组织方正式案例、标准答案或白板；**没有伪造或声称基础 Agent/平台评分对照**。正式效果由组织方在同一案例、同一权限下测量。

本版可复核的改进与边界：

- 新增 `verify`：按 `deliverables.json` 独立重算所有交付文件的 SHA-256/大小，检查缺失、篡改与未登记文件，输出 `verification_report.json`，失败时非零退出。
- 新增 `repair`：从已校验归档恢复并逐个比对清单，只原子替换哈希不符或缺失的落库文件，把修复动作追加到 `repair_log.json`；不覆盖不同内容、不伪造修复成功。
- 相对 v06 只有生成时回读，本版可在交付后发现和修复篡改：合成回归先验证干净交付，再改动落库文件，观察 `verify` 失败、`repair` 仅恢复受损文件并回读一致，最后 `verify` 通过。

测试命令：`python3 tests/run_regression.py --version v07`（测试位于交付包外的工作区，不在提交目录内冒充案例答案）。版本目录自包含，无网络依赖、无凭证。

本次集成增加 scripts/review.py（Python 3.10+ 标准库），用法见 SKILL.md 末节。以工单复核字段和交付证据，结构检查不能替代事实核对。
