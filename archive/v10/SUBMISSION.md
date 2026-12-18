# v10 提交说明：端到端交接验收（finalist 改进版）

## 好任务

科研资料交接常把“文件名”误当成“文件身份”：同名可能是不同内容，异名可能是同一副本，行政说明中的旧称和替代关系又散落在附件里。本题要求把真实文件落库、保存来源与权限证据、按内容判断重复与版本，并让别人能复跑和恢复。它值得做，因为只给整理建议或覆盖移动会让资料库看起来整齐、实际不可信。

## 好作品

本版是在 `combined-v10` 集成增强基础上完成的完整改进版（版本号仍为 `v10`，`GITHUB_URL.txt` 不变），保留版本登记、`placements` 路径映射与 `review.py` 二次审查，入口固定为 `/skills/weekly-skill/scripts/weekly.py`，仅用 Python 标准库、离线运行。

最短流程：

```bash
python3 /skills/weekly-skill/scripts/weekly.py run --input /input --output /app/output --work /app/work --policy /app/work/library_policy.json
python3 /skills/weekly-skill/scripts/weekly.py finalize --output /app/output --work /app/work
```

无明确归位规则时去掉 `--policy`。运行输出 `result.json`、`library/`、`manifests/`、`qa_results.json`、归档与恢复证据；`finalize` 在 Agent 修订后做一键最终复核：

- 同步 `result.answers` 与 `qa_results.questions` 中较新的一份（也可 `--prefer`），逐条回查引用是否真实落在 `manifests/segments.jsonl` 的文档/坐标/原文，核对版本与哈希；
- 重建归档、空目录恢复、恢复索引，刷新 `deliverables.json`、`verification_report.json`、`handoff_acceptance.json` 与 `handoff.md`，保证清单、归档、结果、报告和校验和一致；`--check-only` 只读不改文件。

本版新增/强化的可执行能力：

- **权限合并与拒绝优先**：`denied_paths`、`materials[].access=denied` 与策略 `deny_read` 在读取前统一合并；拒绝目录覆盖整棵子树，不 `scandir`、不递归；拒绝文件不 `open/哈希/索引`，允许项不抵消拒绝。
- **契约真实字段**：`inventory/answers/conflicts/recovery_log/alias_map` 按类型写入 `result.json` 顶层，均来实际盘点、问答、冲突/登记歧义/值冲突、操作与恢复日志；生成 `manifests/contract_report.json`。
- **逐件与逐字段出处**：新增 `manifests/file_provenance.jsonl`，每个物理文档一行，逐字段回链来源、定位、原句与方法；`entries.jsonl` 逐原路径保留权限、留存依据与 placement 来源。
- **版本差异与判定依据**：`version_diffs.json` 新增 `numeric_changes`（前后值/差值/单位/原句）和 `decision_basis`；登记表 locator 已与索引真实段落（如 `row:N`/`L N`）对齐，回答直接给出数值差和登记 `work_id/version/supersedes` 证据，不使用 mtime 定先后。
- **别名检索与回链**：别名回答同时引用登记证据和目标文档原文；追问的均值/不确定度在同一目标文档抽取，引用带原始路径、版本、坐标、原文、哈希和 `evidence_scope`。
- **冲突与人员缺证**：同标识符在不同原文出现不同日期时生成 `value_conflicts.json` 并回答“不能唯一确定”及解决条件；作者未披露时明确说未提供，不推断姓名；最新版给出登记替代依据。
- **恢复重建**：每次运行/收尾在独立空目录恢复、重建 SQLite 索引，并逐别名验证恢复前后 top 文档一致（`alias_search_parity`），差异即失败。

适用：已授权的本地科研目录、含别名/行政版本说明与登记表的交接、检索问答、归档恢复与 Agent 修订后的最终复核。边界：不联网、不绕过权限/禁读、不 OCR、不猜测缺失字段；扫描/损坏材料的抽取限制如实保留；不代替法律留存判断。

## 好效果

本版在交付目录之外完成了独立工单与多组合成回归（详见 `finalists/records/final-test-results.json` 与 `field-test-summary.json`）：

- 独立工单只在**测试临时副本**上运行，只复制工单明确允许的文件，并以空占位目录验证拒绝子树跳过；从未打开或遍历真实保密目录。实测覆盖真实归位与重复副本追踪、别名回链、版本数值差异、同标识日期冲突、未披露作者与最新版判定、恢复后逐别名检索一致，以及 `finalize` 验收。
- 合成回归覆盖：`open/io.open/os.scandir` 监视下拒绝文件/目录子树零命中；权限合同顶层字段真实无占位；同名异内容/近重复候选/日期值冲突/重复副本组合；编辑 `result.answers` 与 `qa_results.questions` 后 `finalize` 自动取较新者并同步；无效引用、篡改落库文件被拒绝且不写入，修复后恢复通过；合成的版本登记、别名回链和恢复索引对照通过。
- 上述均为本地自造材料与独立工单临时副本验证，**不是组织方正式评分或基础 Agent 对照**；无凭证，未联网、未发布、未提交。

## 同工单独立复测

使用两份相同的合成输入副本，在本地玻尔 DeepSeek Harness 上各运行一次 DeepSeek V4.1 Flash 1214（max），一组只用通用工具，另一组加载本目录的 Skill。两组各自从空工作目录开始。输入含同名异文、改名副本、登记表、相似编号、两份冲突记录及禁读项。没有使用平台案例或预制答案。

| 复核项 | 通用工具 | 本版 |
|---|---:|---:|
| 会话 step/start 事件数 | 22 | 51 |
| 能用来源哈希和原文核对的引文数 | 14 | 12 |

按问题、文件哈希和引文去重，表格允许将制表符还原为原 CSV 分隔符。引文数受分句和单元格切分影响，不是正确率。两端都把三份登记正文放入指定目录，按 SHA-256 核对，七种不同来源内容各存一份。本次加载后步骤增加，未观察到调用量下降。 样本只有一组，服务重试、工具调用习惯和运行环境会改变步骤数。正式效果应看平台固定案例对照。复跑时可自备相同结构的材料，分别在空目录检查契约字段、引用定位、源文件哈希、冲突说明和恢复前后查询记录。
