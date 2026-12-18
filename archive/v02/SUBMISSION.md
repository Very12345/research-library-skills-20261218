# v02 提交说明：工单适配与策略边界

## 好任务

科研资料交接常把“文件名”误当成“文件身份”：同名可能是不同内容，异名可能是同一副本，行政说明中的旧称和替代关系又常散落在附件里。本题要求把真实文件落库、保存来源与权限证据、按内容判断重复与版本，并让别人能复跑和恢复。它值得做，因为只给整理建议或覆盖移动会让资料库看起来整齐、实际不可信。

## 好作品

本版是 `research-vault-steward` 的可执行中文 Skill（v02），入口固定为 `/skills/weekly-skill/scripts/weekly.py`，仅用 Python 标准库、离线运行。

```bash
python3 /skills/weekly-skill/scripts/weekly.py run \
  --input /input --output /app/output --work /app/work
```

主流程：先读工单和明确策略 → 权限前置盘点 → SHA-256 与字节数判重 → 真实复制到 `library/` → 落库后回读 → 写入逐来源、逐字段和操作证据。输出以 `/app/output/result.json` 为机器入口，配套 `library/`、`manifests/`、`report.md`、`deliverables.json`。

本版新增或强化的可执行能力：

- 新增保守工单适配：接受 `case.json` 中明确的 `library_policy`/`placement_policy`、`target_directories` 等结构，或 `task.md` 中带编号的目录清单，自动写入落库模板。
- 明确策略优先级：`--policy` 最先，其后 case 内嵌策略、输入根 `library_policy.json`（需有模板键），最后才是自动适配；不会从零散描述猜目录。
- 把策略来源、目录、禁读/排除规则写入 `manifests/workorder.json`；非法目录、重复目录或缺失默认分类明确报错，不静默接受路径穿越。

适用：已获授权的本地科研目录、含别名/行政版本说明的交接、检索问答、归档恢复演练。边界：不联网、不绕过权限或禁读、不 OCR、不猜测缺失字段，不代替法律留存判断；源目录只读，所有修改只发生在 `/app/output` 与 `/app/work`。

## 好效果

本版发布前用本地**合成**测试夹具做黑盒回归（命令、实际落库文件、哈希、回读、索引、解包和异常路径），并保留退出码与断言结果在交付包外的 `ready-v02.txt`。这些测试数据是自造回归材料，不是组织方正式案例、标准答案或白板；**没有伪造或声称基础 Agent/平台评分对照**。正式效果由组织方在同一案例、同一权限下测量。

本版可复核的改进与边界：

- 新增保守工单适配：接受 `case.json` 中明确的 `library_policy`/`placement_policy`、`target_directories` 等结构，或 `task.md` 中带编号的目录清单，自动写入落库模板。
- 明确策略优先级：`--policy` 最先，其后 case 内嵌策略、输入根 `library_policy.json`（需有模板键），最后才是自动适配；不会从零散描述猜目录。
- 相对 v01 需要手写策略，本版直接消费工单中明确的目录字段或编号目录行，适配未知工单的目录规范；同时保留显式策略优先与安全校验，避免把散乱文字硬猜成目录。

测试命令：`python3 tests/run_regression.py --version v02`（测试位于交付包外的工作区，不在提交目录内冒充案例答案）。版本目录自包含，无网络依赖、无凭证。

本次集成增加 scripts/review.py（Python 3.10+ 标准库），用法见 SKILL.md 末节。以工单复核字段和交付证据，结构检查不能替代事实核对。
