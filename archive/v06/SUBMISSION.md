# v06 提交说明：归档包与恢复演练

## 好任务

科研资料交接常把“文件名”误当成“文件身份”：同名可能是不同内容，异名可能是同一副本，行政说明中的旧称和替代关系又常散落在附件里。本题要求把真实文件落库、保存来源与权限证据、按内容判断重复与版本，并让别人能复跑和恢复。它值得做，因为只给整理建议或覆盖移动会让资料库看起来整齐、实际不可信。

## 好作品

本版是 `research-vault-steward` 的可执行中文 Skill（v06），入口固定为 `/skills/weekly-skill/scripts/weekly.py`，仅用 Python 标准库、离线运行。

```bash
python3 /skills/weekly-skill/scripts/weekly.py run \
  --input /input --output /app/output --work /app/work
```

主流程：先读工单和明确策略 → 权限前置盘点 → SHA-256 与字节数判重 → 真实复制到 `library/` → 落库后回读 → 写入逐来源、逐字段和操作证据。输出以 `/app/output/result.json` 为机器入口，配套 `library/`、`manifests/`、`report.md`、`deliverables.json`。

本版新增或强化的可执行能力：

- 新增 ZIP 归档包 `archive/library_archive.zip`、包内清单、去程 `archive_manifest.json` 与包文件 SHA-256；纳入落库文件、逐来源/字段/版本/问答证据清单。
- 归档记录每个成员的源路径、大小、SHA-256、权限、访问范围、工单保存期限；未指定保存期限不擅自补值。
- 每次 `run` 执行一次真实恢复演练：校验包哈希→安全解包到 `recovery/restored/`→逐成员重算哈希，写入 `recovery/recovery_report.json`；另提供 `restore` 对任意归档复核到指定新目录。

适用：已获授权的本地科研目录、含别名/行政版本说明的交接、检索问答、归档恢复演练。边界：不联网、不绕过权限或禁读、不 OCR、不猜测缺失字段，不代替法律留存判断；源目录只读，所有修改只发生在 `/app/output` 与 `/app/work`。

## 好效果

本版发布前用本地**合成**测试夹具做黑盒回归（命令、实际落库文件、哈希、回读、索引、解包和异常路径），并保留退出码与断言结果在交付包外的 `ready-v06.txt`。这些测试数据是自造回归材料，不是组织方正式案例、标准答案或白板；**没有伪造或声称基础 Agent/平台评分对照**。正式效果由组织方在同一案例、同一权限下测量。

本版可复核的改进与边界：

- 新增 ZIP 归档包 `archive/library_archive.zip`、包内清单、去程 `archive_manifest.json` 与包文件 SHA-256；纳入落库文件、逐来源/字段/版本/问答证据清单。
- 归档记录每个成员的源路径、大小、SHA-256、权限、访问范围、工单保存期限；未指定保存期限不擅自补值。
- 相对 v05 只有工作目录，本版产出可独立交接的归档包，并实际把它解包到新目录、逐文件回读哈希。合成回归覆盖归档↔落库/清单一致、保留/访问字段、恢复目录与原 `library/` 字节一致，以及篡改归档被拒绝。

测试命令：`python3 tests/run_regression.py --version v06`（测试位于交付包外的工作区，不在提交目录内冒充案例答案）。版本目录自包含，无网络依赖、无凭证。

本次集成增加 scripts/review.py（Python 3.10+ 标准库），用法见 SKILL.md 末节。以工单复核字段和交付证据，结构检查不能替代事实核对。
