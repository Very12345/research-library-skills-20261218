---
name: research-vault-steward
description: 将已授权的科研文件真实归位，按内容哈希去重并保留逐字段出处、版本关系、检索问答、归档与恢复记录。适用于科研资料入库、目录整理、别名与行政版本说明、数据与论文清单、交接验收；不适用于绕过权限、伪造元数据或替代法律留存判断。
---

# 科研资料库归位与版本归档（v10）

## 先看这里：最短可运行路径

只读 `/input/case.json` 与 `/input/task.md`；**不要**用 shell 的 `ls/find/cat/grep` 先遍历语料，尤其不要进入工单声明的拒绝目录。其余交给脚本：权限在读取前合并，`denied_paths`、`materials[].access=denied` 与 `deny_read` 统一生效，**拒绝优先，目录拒绝覆盖整棵子树且不列举**。

```bash
# 1) 有明确归位/版本登记规则时，先在 work 写 placements（无则跳过 --policy）
#    {"placements":{"稿件A.txt":{"dir":"01_正文/W1/v1","retention":"3年","source":"登记表第2行"}}}
#    目录必须是 library 下安全相对目录；source 必填，retention 只在有明确依据时写。
# 2) 一次运行：权限盘点→真实落库→字段出处/版本→问答→归档→实际恢复→重建索引
python3 /skills/weekly-skill/scripts/weekly.py run --input /input --output /app/output --work /app/work --policy /app/work/library_policy.json

# 3) 看结果，按需修订输出下的可编辑成果/answers；不要编造、不要越权补写拒绝内容。
# 4) Agent 修订后一键最终复核（同步答案、回查引用、重建恢复链、刷新校验和与验收）
python3 /skills/weekly-skill/scripts/weekly.py finalize --output /app/output --work /app/work
```

没有明确归位规则时，第 2 步去掉 `--policy /app/work/library_policy.json`。`finalize` 是收尾必跑：成功条件为退出码 0、`/app/work/final_check.json` 的 `ok=true`、`handoff.verdict` 为 `accepted` 或 `accepted_with_limitations`。只想检查不写入时执行 `finalize --check-only --output /app/output --work /app/work`；若提示需最终复核，再运行不带 `--check-only` 的命令。最终回复前逐项检查 `result.json.output_contract` 的每个顶层键（见下文），不能只口头声称完成。

本版是 combined-v10 的集成改进：保留版本登记、路径映射与 `review.py` 二次审查，并整合第二轮权限合并与 `output_contract` 真实字段补齐，新增 `finalize` 一键最终复核。只使用 Python 标准库，不访问网络。

## 现场适配未知工单

- **先读当前工单**：以实际 `/input` 盘点为准，不假设文档数量或固定标题。控制文件是 `case.json`、`task.md`；其他文件只在授权范围内读取。
- **归位**：工单没有明确规则时使用内置目录模板；有登记表/路径映射时，在 `/app/work/library_policy.json` 写 `placements`：

```json
{
  "placements": {
    "作者目录/实验稿.txt": {"dir": "01_正文/P1/v2", "retention": "5年", "source": "现场登记表第 3 行或工单条款"}
  }
}
```

  `placements` 以原始完整相对路径为键，`dir` 为 `library/` 下目录，`source` 必填；`retention` 仅在登记表/工单明确时写。相同内容对应多条规则时必须一致，冲突会记 `placement_conflict` 并保留默认归类，不静默覆盖。可同时保留 `template`、`exclude`、`deny_read`、`access_scope`、`questions` 等工单策略。
- **登记与版本**：`scripts/vault/register.py` 支持 ≤4MiB 的 UTF-8 CSV/TSV/JSON 登记表，按完整路径→`doc_id`、`work_id`+`version` 建组、`supersedes` 指向前版；不把登记号当版本号、不以 mtime 消歧。登记歧义写入 `register_issues` 并在输出中保留。行政说明只确认关系，不替换实验正文。
- **二次审查**：保留 `python3 /skills/weekly-skill/scripts/review.py --context`（只读）。它核对输出契约和落库副本哈希；`finalize` 额外做引用逐段回查、恢复/归档/验收闭环和校验和刷新。两者都不能替代对原文的事实复核。

## 权限、安全与拒绝优先

- 合并来源：策略 `deny_read/denied_paths/materials`、`case.json.denied_paths`、`materials[].access=denied`（以及嵌套声明）；`allowed/read` 不抵消任何拒绝来源。
- 在 `os.scandir` 目录列举、打开、哈希、抽取、建索引之前检查。命中拒绝目录时只以 `lstat` 记录该目录，**不列举子树**；拒绝文件不 `open`，不进入 entries/library/index/QA 正文。
- 无权限/拒绝项记录 `permission_denied`（`inventory.jsonl`、`issues.json`、`workorder.deny_evidence`），`status=partial` 如实保留。无权限目录内部条目数未知；不要推测，不要用提权/链接绕过，不要 chmod 源文件。
- 符号链接不跟随；输出目录中的符号链接拒绝写入；绝对路径、`..`、盘符路径拒绝。

## 输出契约必须逐项补齐

`case.json.output_contract` 为 `{字段:"类型"}` 映射（如 `inventory/answers/conflicts/recovery_log/alias_map`）时，这些键必须真实出现在 `/app/output/result.json` 顶层，不能只回显 schema：

| 字段 | 真实来源与含义 |
|---|---|
| `inventory` | 实际盘点数组 + `entries.jsonl` 逐件回链（`entry_id/doc_id/library_relpath`、权限、留存与分歧）；含允许与拒绝项 |
| `answers` | 真实问题数组；`status/answer/answer_type/citations`，每条引用含原始路径、版本、坐标、原文、哈希与 `evidence_scope` |
| `conflicts` | 真实 `issues`、同名异内容、近重复候选、登记/版本歧义、同标识日期冲突；保留 `kind`、`type`、`evidence` 与 `candidate_only` |
| `recovery_log` | `operations.jsonl` 的真实动作 + 恢复报告逐成员回读；不是占位数组 |
| `alias_map` | `object` 时别名→`doc_id` 列表；`array` 时为带证据的别名记录 |
| 其他 | 已存在的事实字段直接保留；无法从真实记录得到的键留空并列原因，不编造 |

`manifests/contract_report.json` 记录每个字段的期望/实际类型、来源、计数、缺口和待办。**最终回复前 Agent 必须逐项补齐**：逐键核对 `output_contract`，把仍缺失或不匹配的字段用实际清单/问答/原文证据补入 `result.json`；无法补齐时写清缺少什么。若你修改了 `result.json` 或 `qa_results.json`，直接运行 `finalize`：它按较新修改时间同步两份答案、回查引用并刷新归档、校验和与交接验收；若修改的是 `qa_results.json` 也可显式加 `--prefer qa`。不要留下 `deliverables.json` 与 `result.json` 不一致的状态。

## 证据、版本差异与问答回链

- **逐件字段来源**：`manifests/file_provenance.jsonl` 每个物理文档一行，列出字段值及 `source/source_kind/locator/quote/method`；总表 `field_provenance.jsonl/json`。字段只认显式原文、文档属性或附属登记表；没有证据的字段不按文件名猜。
- **版本差异与判定依据**：`manifests/versions.json` 的边逐条带来源/定位/原句（登记行或行政说明），`version_diffs.json` 给出旧/新哈希、实际文本增删、`numeric_changes`（前后值、差值、单位、原句）和 `decision_basis`。明确相同字节只作别名副本，不建版本边；循环/多最新版标歧义。
- **检索与别名回链**：`index/library.sqlite` 与 `qa_results.json`。别名问题先定位映射，再在同一目标文档抽取追问的数值/原文（如均值与不确定度），回答同时给出登记证据、目标文档原文与原始路径/版本。版本问题给出数值差与登记依据；同标识日期冲突回答“不能唯一确定”并列出各处原句与解决条件；作者未披露就明确说未提供，不猜姓名。
- **恢复重建**：每次 `run`/`finalize` 将当前落库与清单打包、校验归档、在 `recovery/restored` 新目录实际恢复、重建 `recovery/reindex.sqlite`，对逐问题 top 文档与每个别名做恢复前后检索对照（`alias_search_parity`）。不一致即为失败，不宣称一致。

## 主要交付

| 路径 | 内容 |
|---|---|
| `library/` | 实际落库文件（内容相同只落一份） |
| `manifests/inventory.jsonl`、`entries.jsonl`、`files.jsonl/csv` | 盘点、逐来源回链（权限/留存/重复）、唯一内容清单 |
| `manifests/file_provenance.jsonl`、`field_provenance.jsonl` | 逐件与逐字段来源 |
| `manifests/versions.json`、`version_diffs.json`、`aliases.jsonl`、`notes.jsonl` | 版本图、差异与数值变化、别名/行政证据 |
| `manifests/conflicts.json`、`value_conflicts.json`、`register_issues` | 冲突、候选、值冲突与解决条件 |
| `qa_results.json`、`index/library.sqlite` | 问答及 SQLite 检索索引 |
| `archive/`、`recovery/` | 归档包、归档清单、恢复报告、重建索引审计 |
| `result.json`、`report.md`、`deliverables.json` | 机器可读总结果与结构化清单；可能含 `verification_report.json`、`handoff_acceptance.json`、`handoff.md` |
| `/app/work/final_check.json` | `finalize` 的一键复核回执（成功为 `ok=true`） |

## 异常与边界

- 材料缺失、无法判断、格式不支持、无权限是不同状态：分别记 `issues`/`uncertainty`/`limitations`，不得统一写成“完成”。扫描件不做 OCR；损坏/不支持的抽取标 `needs_ocr/error/unsupported_binary`，原件仍可真实落库。
- 同名异内容都保留（后到者的落库名加 `__<sha8>`）；同内容异名只落一份但 `entries.jsonl` 保留每个原路径、权限、留存与出处。
- 归档恢复拒绝绝对路径、上跳、符号链接成员，逐成员回读；`repair` 只按已校验归档替换缺失/受损的落库文件；`finalize` 发现落库哈希与清单不符会先拒绝，需先 `repair`。
- `finalize` 失败时按输出中的 `errors`/`citation_errors`/`library_errors` 修复：无效引用必须改回真实段落原文；不要通过改检查器或隐藏问题来过关。`--check-only` 不写任何文件，退出码 2 表示仍需最终复核。
- 仅使用标准库、离线运行；不发布、不提交、不写回 `/input`、不在交付中写凭证。存档/删除期限仅执行工单明确值，未指定写“未指定”。

## 最小调用示例（合成的接口示例，不是正式案例或答案）

```bash
python3 /skills/weekly-skill/scripts/weekly.py run --input /input --output /app/output --work /app/work
python3 /skills/weekly-skill/scripts/weekly.py finalize --check-only --output /app/output --work /app/work
python3 /skills/weekly-skill/scripts/weekly.py finalize --output /app/output --work /app/work
```

脚本绝对位于 `/skills/weekly-skill/scripts/`，不依赖当前工作目录；`weekly.py --help`/各子命令 `--help` 可查参数。版本号保持 `v10`，链接见 `GITHUB_URL.txt`。
