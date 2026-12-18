# v05 提交说明：中文检索索引与抽取式问答

## 好任务

科研资料交接常把“文件名”误当成“文件身份”：同名可能是不同内容，异名可能是同一副本，行政说明中的旧称和替代关系又常散落在附件里。本题要求把真实文件落库、保存来源与权限证据、按内容判断重复与版本，并让别人能复跑和恢复。它值得做，因为只给整理建议或覆盖移动会让资料库看起来整齐、实际不可信。

## 好作品

本版是 `research-vault-steward` 的可执行中文 Skill（v05），入口固定为 `/skills/weekly-skill/scripts/weekly.py`，仅用 Python 标准库、离线运行。

```bash
python3 /skills/weekly-skill/scripts/weekly.py run \
  --input /input --output /app/output --work /app/work
```

主流程：先读工单和明确策略 → 权限前置盘点 → SHA-256 与字节数判重 → 真实复制到 `library/` → 落库后回读 → 写入逐来源、逐字段和操作证据。输出以 `/app/output/result.json` 为机器入口，配套 `library/`、`manifests/`、`report.md`、`deliverables.json`。

本版新增或强化的可执行能力：

- 新增 SQLite 检索索引 `index/library.sqlite`，保存正文分段、逐字段出处、别名、行政说明与版本边，中文按词项/子串回退检索，ASCII 词项加权。
- 新增 `search` 与 `ask` 命令；问题自动从 `case.json.questions`、`policy.questions` 与 `questions.json/txt/md/csv` 中读取（如存在），结果落 `qa_results.json` 并带原文定位/哈希。
- 问答为有证据的抽取式：别名映射、版本差异、通用原文证据、计数限定、无权限问题分别处理；证据不足返回 `insufficient_evidence`，不编造答案。

适用：已获授权的本地科研目录、含别名/行政版本说明的交接、检索问答、归档恢复演练。边界：不联网、不绕过权限或禁读、不 OCR、不猜测缺失字段，不代替法律留存判断；源目录只读，所有修改只发生在 `/app/output` 与 `/app/work`。

## 好效果

本版发布前用本地**合成**测试夹具做黑盒回归（命令、实际落库文件、哈希、回读、索引、解包和异常路径），并保留退出码与断言结果在交付包外的 `ready-v05.txt`。这些测试数据是自造回归材料，不是组织方正式案例、标准答案或白板；**没有伪造或声称基础 Agent/平台评分对照**。正式效果由组织方在同一案例、同一权限下测量。

本版可复核的改进与边界：

- 新增 SQLite 检索索引 `index/library.sqlite`，保存正文分段、逐字段出处、别名、行政说明与版本边，中文按词项/子串回退检索，ASCII 词项加权。
- 新增 `search` 与 `ask` 命令；问题自动从 `case.json.questions`、`policy.questions` 与 `questions.json/txt/md/csv` 中读取（如存在），结果落 `qa_results.json` 并带原文定位/哈希。
- 相对 v04 只能读清单，本版能按问题检索落库正文和行政说明并给出文档/定位/哈希引用；中文问题可命中别名、版本差异、数值与表格行。合成回归覆盖五种问题（版本差异、别名、正文、表格计数、无权限）及证据不足问题。

测试命令：`python3 tests/run_regression.py --version v05`（测试位于交付包外的工作区，不在提交目录内冒充案例答案）。版本目录自包含，无网络依赖、无凭证。

本次集成增加 scripts/review.py（Python 3.10+ 标准库），用法见 SKILL.md 末节。以工单复核字段和交付证据，结构检查不能替代事实核对。
