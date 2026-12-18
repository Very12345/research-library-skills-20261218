# SUBMISSION · compact

## 好任务

科研资料交接的真正难点不是“把文件放进文件夹”，而是新手 Agent 在短上下文里既要看懂授权边界、登记表与版本关系，又要真实落库、给出带原文依据的答案，并能在修订后一次性把结果、归档、恢复和校验和同步好。原流程容易让 Agent 反复读全部原文、改多处 JSON、来回重跑。本题要求把这条路径压缩成一个可复制的简化工作流，同时不牺牲证据、权限或真实恢复。

## 好作品

`compact` 是独立候选，完整复用本轮已验证的归档/权限/契约引擎，但入口只有一个 `scripts/compact.py` 和三条命令；文档短、路径固定、默认离线：

```bash
# 1) 有许可的版本登记表时：按相对输入根的安全路径预览 placements（工单未许可/拒绝范围会在读取前报错）
python3 /skills/weekly-skill/scripts/compact.py prepare --input /input --work /app/work --registry 登记表.csv

# 2) 完整真实流水线：权限前置→落库→出处/版本/问答→归档→空目录恢复→重建索引→写短摘要
python3 /skills/weekly-skill/scripts/compact.py run --input /input --output /app/output --work /app/work
# 也可一步：run --input ... --work ... --registry 登记表.csv --template "档案/{work_id}/{version}"

# 3) Agent 只读 work/brief.md；如有修订，把简短 review.json 写进 work 后运行一次
python3 /skills/weekly-skill/scripts/compact.py finalize --output /app/output --work /app/work
```

示例输出（合成材料实测格式）：

```json
{"ok":true,"status":"complete","documents_verified":6,"answers":{"total":4,"answered":4},"gaps":2,"brief":"/app/work/brief.md"}
```

流程要点：

- **按工单许可读取登记表**：`prepare --registry` 只接受相对 input、无上跳且在 `case.json.materials` 中明确可读且非拒绝的路径；核对权限位后才打开，解析 CSV/TSV/JSON 行生成 `work/placements.preview.json`。默认 `01_正文/{work_id}/{version}`，或用 `--template` 指定 `{work_id}/{version}/{alias}` 占位符，`--structure` 定义非登记文件用途目录；同内容异名只生成一条 placement 并在预览标记 `duplicate_alias`。
- **短摘要替代通读**：`run` 生成 `work/brief.md`/`brief.json`，给 Agent 逐文档关键原文行、逐问答案及引用坐标、工单缺口（未答题、值冲突、契约缺口、权限/抽取边界等）。主 `SKILL.md` 约 770 个汉字，首屏就是命令、路径、输出、复核与提交前动作；细节放 `references/workflows.md` 渐进加载。
- **一次简短复核即可更新**：`work/review.json` 只需 `{"answers":{"<题号>":"修订文本"},"notes":["..."]}`；`finalize` 自动拾取新/变动文件，同步 `result.json` 与 `qa_results.json`，逐条回查真实段落/哈希/版本，重建归档、恢复目录与恢复索引，刷新 deliverables、verification_report、handoff_acceptance 和 brief。无效引用在写入前拒绝；`--check-only` 只读检查且能提醒未应用 review。
- **真实、可离线**：权限合并与拒绝优先（目录拒绝不列举子树、文件不打开）；归档、空目录恢复、索引重建和别名检索对照都是真执行。只用 Python 标准库，不联网、不提交、不读取拒绝内容、不预造答案。

## 好效果

- **独立工单实测**：在 `field-input` 的**获授权文件临时副本**上运行（只复制工单许可的文件，另建空占位拒绝目录验证跳过；从未打开或遍历真实 `field-input/保密`）。`prepare` 按许可登记表生成可预览归位并处理同内容异名不单列；`run` 真实落库、归并重复副本并保留逐来源路径，所有问题均得到带引用的回答；`brief.md` 一次展示文档关键原文行、逐问答案/引用及缺口；`finalize` 通过（唯一限制为占位拒绝目录）。
- **合成端到端**：显式 `--template "档案/{work_id}/v{version}"` 与 `--structure` 生效；组合涵盖同内容异名、同名/近重复/日期值冲突；`review.json` 仅改一道题答案文本后一次 `finalize` 更新 result/qa/brief 并重建归档；无效引用复核退出码 2 且结果文件哈希不变；权限监视确认拒绝文件与子树零打开/零 `scandir`，合同顶层字段真实无占位。
- 本地自测（记录在 `compact_tests/records/`，作品目录外）覆盖上述流程；这是自造材料和工单临时副本测试，**不是组织方评分或基线对照**，不声称未测的加速比。

## 同工单独立复测

使用两份相同的合成输入副本，在本地玻尔 DeepSeek Harness 上各运行一次 DeepSeek V4.1 Flash 1214（max），一组只用通用工具，另一组加载本目录的 Skill。两组各自从空工作目录开始。输入含同名异文、改名副本、登记表、相似编号、两份冲突记录及禁读项。没有使用平台案例或预制答案。

| 复核项 | 通用工具 | 本版 |
|---|---:|---:|
| 会话 step/start 事件数 | 22 | 55 |
| 能用来源哈希和原文核对的引文数 | 14 | 15 |

按问题、文件哈希和引文去重，表格允许将制表符还原为原 CSV 分隔符。引文数受分句和单元格切分影响，不是正确率。两端都把三份登记正文放入指定目录，按 SHA-256 核对，七种不同来源内容各存一份。本次加载后步骤增加，未观察到调用量下降。 样本只有一组，服务重试、工具调用习惯和运行环境会改变步骤数。正式效果应看平台固定案例对照。复跑时可自备相同结构的材料，分别在空目录检查契约字段、引用定位、源文件哈希、冲突说明和恢复前后查询记录。
