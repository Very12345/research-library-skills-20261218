# compact 进阶附录（渐进加载）

本文只在主 `SKILL.md` 的默认流程不够用时读取；不需要先读完整代码或全部 manifest。

## 1. 三条命令与产物

| 命令 | 输入 | 实际写入/输出 |
|---|---|---|
| `compact.py prepare` | 工单许可的相对登记表 | `work/placements.preview.json`、`work/library_policy.json` |
| `compact.py run` | input；自动采用已有的 `work/library_policy.json` | `output/` 全流水线（真实复制、清单、问答、归档、空目录恢复、重建索引）+ `work/brief.md/.json` |
| `compact.py finalize` | 当前 output/work；自动拾取未应用的 `work/review.json` | 更新 result/qa；重建归档、恢复目录、恢复索引；刷新校验和、交接验收、brief |

`run --registry <相对路径> [--template ...] [--structure ...]` 会先 prepare 再运行。没有 `--registry` 时不要强行使用 `--template`；手工维护 `work/library_policy.json` 也可以。

## 2. 登记表与归位模板

- `--registry` 必须是相对 input 根、无上跳的路径，且 `case.json.materials` 里明确声明该路径可读；`denied_paths` / `materials.access=denied` / `deny_read` 命中时脚本在读取前拒绝。绝对路径、`..`、符号链接、未列为可读的登记表均拒绝。
- 支持 UTF-8 CSV/TSV（首行表头）与 JSON 数组。识别列：`path`、`work_id`、`version`、`supersedes`、`alias`、`retention`、可选 `dir`。`dir` 优先于模板。
- `--template` 默认 `01_正文/{work_id}/{version}`；可用占位符 `{work_id}`、`{version}`、`{alias}`、`{record_id}`。目录不得含绝对路径、`..`、空段或非法文件名。
- 非登记文件：默认按用途关键词归到 `02_管理` / `03_仪器` / `03_数据` / `04_其他`。需要明确模板时传 `--structure` 文件或内联 JSON：

```json
{
  "registry_template": "资料/{work_id}/v{version}",
  "unregistered": [
    {"match_contains": ["管理", "登记"], "dir": "09_管理"},
    {"match_contains": ["仪器", "校准"], "dir": "08_仪器"}
  ],
  "default_dir": "99_其他"
}
```

- 预览的 `preview` 每项含 `kind`：`registered`、`unregistered`、`duplicate_alias`、`unplaced_registry_issue`、`unplaced`。同内容异名只生成一条 placement，其余列为 `duplicate_alias`；若仍有 `issues`，先按 `path/kind/message` 解决再运行。没有正文答案写进 preview。

## 3. 简短复核 `work/review.json`

初始 `brief.md` 的题号示例：`P`、`D`。所有字段都可选；只写要改的题即可。

```json
{
  "answers": {
    "P": "只修订答案文本，保留原有真实引用。",
    "C": {
      "answer": "需要修订时同时调整状态/引用。",
      "status": "answered",
      "notes": ["人工补充限制"],
      "citations": [
        {"doc_id": "D-xxxxxxxxxxxx", "locator": "L3", "quote": "原文中真实出现的一段"}
      ]
    }
  },
  "notes": ["写入 result.uncertainty 的人工说明"]
}
```

- 字符串形式：仅改 `answer`，保留原状态、引用、证据范围；适合小修。
- 对象形式：可写 `answer`、`status`、`answer_type`、`notes`/`limitations`、`citations`（替换）。新写引用必须填真实 `doc_id/locator/quote`；可省略 `source_relpath/version/sha256`，写入前由脚本补齐。
- 应用前会回查每条引用是否真实落在 `manifests/segments.jsonl`、哈希/版本是否与 `files.jsonl` 一致。无效引用/未答题缺引用会在写入前拒绝，不留下半更新。
- 系统取 `result.answers` 与 `qa_results.questions` 中修改时间较新的一份为底稿；复核成功后两份同步，写入 `review_applied.json`，并在 `final_check.json.review_applied` 留摘要。同一 review 文件再次运行不会重复待处理；改动文件后 `check-only` 会重新报待处理。
- 回复前只核对：`finalize` 退出 0、`final_check.json.ok=true`、handoff `accepted`/`accepted_with_limitations`、`result.output_contract` 每键类型正确。

## 4. 摘要与缺口怎么读

- `work/brief.md` 是给人读的短版：状态计数、逐文档关键原文行、逐问答案/引用、工单缺口、复核模板。`brief.json` 同内容机器可读。
- 缺口类型：`question_not_answered`、`answer_limitation_or_missing_material`、`value_conflict`、`contract_gap`、`contract_completion_note`、`register_issue`、`version_ambiguity`、`boundary_limitation`、`extraction_limitation`。无权限/符号链接属于边界限制，不得用内容补写。
- 若摘要里的答案不够，只查对应引用坐标；不必读全部原文。没有证据就保留 `insufficient_evidence`/`ambiguous`/`permission_limited`。

## 5. 失败怎么修

| 回执字段 | 处理 |
|---|---|
| `citation_errors` | 引用不在真实段落/哈希或版本不符；改正 `review.json` 或重跑，不能改检查器 |
| `library_errors` | 落库文件与 `manifests/files.jsonl` 不一致；先恢复/修复落库文件，不要直接重建归档 |
| `review_pending: true` | 有未应用或改动的 review；运行无 `--check-only` 的 finalize |
| `errors` 含权限/输入 | 检查相对路径、工单 materials.access、拒绝目录；不要绕过 |
| `handoff=needs_attention` | 读取 `output/handoff_acceptance.json` 的 failed_checks；常见是权限/版本/契约未解释 |
| `prepare` 报 template/目录错误 | 检查占位符有值、目录是安全相对路径、`--structure` 为合法 JSON |

`review.py` 仍可作为只读二次审查：`python3 /skills/weekly-skill/scripts/review.py --context`；它检查输出契约与落库副本哈希。`compact.py finalize` 额外逐条回查引用、重建归档/恢复/索引并刷新校验和与验收。脚本只用 Python 标准库、离线运行，不写 `/input`，不联网、不提交。
