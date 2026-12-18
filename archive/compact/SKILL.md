---
name: research-vault-steward-compact
description: compact 科研交接工作流：按授权登记表预览归位，真实落库与归档恢复，输出短摘要和缺口，Agent 只写一次简短复核即可最终验收。适用于本地资料交接、版本登记、别名与归档恢复；不绕过权限。
---

# 科研资料交接 Compact

## 先做：三条命令 + 一次复核

只读 `/input/case.json`、`/input/task.md` 开工；**不要**先 `ls/find/cat/grep` 整个语料，**不要**进入任何 `denied_paths`、`materials.access=denied` 或 `deny_read` 路径。

**1）有登记表时先生成可预览归位**（路径用相对输入根的许可路径；脚本会拒绝绝对路径、上跳、未许可或拒绝目标）：

```bash
python3 /skills/weekly-skill/scripts/compact.py prepare --input /input --work /app/work --registry 登记表.csv
```

登记表路径换成工单实际许可的那个。严格按工单模板，去掉 library/ 前缀，不额外增加层级。明确要求按成果和版本归位时用 `--template "{work_id}/{version}"`（可用 `{work_id}`、`{version}`、`{alias}`、`{record_id}`），其他文件按内置/`--structure` 用途规则。必须核对首条和末条预览目录与工单层级完全一致。看 `/app/work/placements.preview.json` 的 `placements` 与 `issues`；没有问题时脚本已写 `/app/work/library_policy.json`。无登记表可跳过此步。

**2）运行完整流水线**（自动使用上一步的 policy）：

```bash
python3 /skills/weekly-skill/scripts/compact.py run --input /input --output /app/output --work /app/work
```

也可用 `run --registry 登记表.csv --template "..."` 一步完成 prepare+run。典型回执：

```json
{"ok":true,"status":"partial","documents_verified":6,"answers":{"total":4,"answered":4},"gaps":2,"brief":"/app/work/brief.md"}
```

**3）只读 `/app/work/brief.md`**（几 KB、通常几十行，含逐文档关键原文行、逐问答案与引用、工单缺口；`brief.json` 可给脚本读）。不必开每一份原文；需要抽检时按引用坐标查。

**4）修订只写一个短文件**（无需改一堆产物；题号用 brief 里的 ID）：

```json
{"answers":{"<题号>":"复核后的答案"},"notes":["补充限制或人工判断"]}
```

存到 `/app/work/review.json`。对象形式可多带 `"status"`、`"notes"`、`"citations"`；文本形式保留原引用，适合小修。无修订就用 `{"notes":["复核备注"]}` 或不写此文件。

**5）一次简短复核输入即可更新并最终验收**：

```bash
python3 /skills/weekly-skill/scripts/compact.py finalize --output /app/output --work /app/work
```

它自动拾取新增/变化的 `review.json`，同步 `result.json` 与 `qa_results.json`，回查每条引用的 doc_id/坐标/原文/版本/哈希，按当前真实落库重建归档、空目录恢复与 SQLite 索引，刷新 `deliverables.json`、`verification_report.json`、`handoff_acceptance.json`、`handoff.md` 和 `brief.md`。只想只读检查用 `finalize --check-only`；若有未应用 review 或需重收尾则退出码 2。

成功条件：**退出码 0**、`/app/work/final_check.json` 的 `ok=true`、`handoff.verdict` 为 `accepted` 或 `accepted_with_limitations`。失败按 `errors`、`citation_errors`、`library_errors` 修；无效 review 不会写入半更新结果。

## 路径与最终提交动作

| 位置 | 作用 |
|---|---|
| `/app/work/placements.preview.json`、`library_policy.json` | 登记归位预览/采用的 policy |
| `/app/work/brief.md`、`brief.json` | 供 Agent 读的短摘要：文档要点、逐问、缺口 |
| `/app/work/review.json` | 唯一的短复核输入（可选） |
| `/app/output/result.json` | 总结果；先确认 `status`、`summary`、`answers`、`issues` |
| `/app/output/library/`、`manifests/`、`archive/`、`recovery/` | 真实落库、清单、归档包与恢复证据 |
| `/app/work/final_check.json` | 最终验收回执；`--check-only` 可复验 |

**提交前 / 最终回复前**：确认 `finalize` 已通过；逐一检查 `/app/output/result.json` 的 `output_contract` 顶层键确为约定类型（如 `inventory/answers/conflicts/recovery_log` 为数组、`alias_map` 为对象）；只报告 brief 中真实 `status`、已答数、`gaps` 与验收结果，不编造、不越权补全；最终回复列出 `result.json`、`report.md`、`archive/`、`final_check.json` 路径及限制即可。

## 边界与进阶

- 权限先于读取：工单 `denied_paths`、`materials.access=denied`、`deny_read` 合并且拒绝优先；拒绝目录只记录目录名，不列举、不递归、不哈希、不索引。不要 chmod、提权、跟随符号链接或联网。
- `prepare` 只读 `case.materials` 明确允许、相对输入根且非拒绝的登记表；`--structure` 可给 `{"registry_template":"...","unregistered":[{"match_contains":["管理"],"dir":"02_管理"}],"default_dir":"04_其他"}`。
- 短摘要/复核 JSON 结构、模板示例、错误修复、`review.py` 二次审查与离线说明见 **附录** [`references/workflows.md`](references/workflows.md)。不要用压缩摘要替代原文引用；无证据就保留缺口，不预造正式答案。

版本：compact · GITHUB 链接见 `GITHUB_URL.txt`。
