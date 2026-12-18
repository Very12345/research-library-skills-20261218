---
name: weekly-skill
description: 离线科研库短流程：权限前置建索引，按紧凑证据包逐问复审，用 answer+evidence_ids 一次 finalize 更新并审计。
---

# weekly-skill compact

## 工单要求损坏恢复演练时

完成下方 run 后、逐问复审前，直接运行 `python3 /skills/weekly-skill/scripts/drill.py`。本机调用依次追加 case.json、task.md、work 和 output 的绝对路径。只破坏 work 内新建的索引副本，保留主索引，逐条比较工单查询、别名与问答检索，并写 recovery_drill_report.json、recovery_log.json 和 result.json。退出码非零先查原因，不可写成恢复成功。最终复审后复核 recovery_log 仍包含本次记录。工单未要求演练时跳过此步。

## 最短流程

1. 只读 `/input/task.md`、`/input/case.json`；绝不打开、列出或遍历 `denied_paths`、`materials.access=denied` 子树。
2. 建索引：
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py run \
     --case /input/case.json --task /input/task.md \
     --work /app/work --output /app/output
   ```
   输出：`/app/output/review_worklist.json`。**只先读这个紧凑文件**，不读全库/索引/`result.json` 全文。每问包含 `support_evidence`、`alias_target_evidence`、`numeric_neighbor_evidence`、`table_context_evidence`、`version_family_evidence`、`historical_candidates`、`conflict_review`、`gaps`；每项含 `evidence_id`、原文、定位、路径、版本/状态。
3. 写 `/app/work/decisions.json`：每题只写简短 `answer` 和采用的 `evidence_ids`：
   ```json
   {"reviewer":"agent","questions":[
     {"id":"Q1","status":"answered","answer":"简短结论，保留原句数值和单位","evidence_ids":["E00010","E00011"]},
     {"id":"Q2","status":"conflict","answer":"两处现行日期不一致","evidence_ids":["E00020","E00021"]},
     {"id":"Q3","status":"unanswerable","answer":"没有可直接回答的现行原句"},
     {"id":"Q4","status":"accept"}
   ]}
   ```
4. 一次提交并更新全部交付物：
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py finalize \
     --work /app/work --result /app/output/result.json --answers /app/work/decisions.json
   ```
   预期：`{"status":"amended","verification":"verified","contract_valid":true,"ready":true,"audit":{"valid":true}}`。`finalize` 自动追加引用标记、生成 claims/引文/冲突/契约/证据图/摘要/交接和审计链；失败不改文件。
5. `ready=true` 即交付 `/app/output/result.json`、`handoff.md`、`finalize_report.json`；否则看报告 `errors`/`verification`/`audit`。索引损坏时：
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py recover-index \
     --case /input/case.json --task /input/task.md --work /app/work --mode auto
   ```

规则：`answered` 必带 `evidence_ids`；`conflict` 至少两个现行 ID；`unanswerable` 不放 ID；差值题把旧版和现行版 ID 一起放，自动标 `historical_baseline`，只有旧版无现行版会失败。回答须保留原句数值、单位、条件和版本；关键词空句不是答案。不同 `work_id` 互相独立。详见 `references/compact-protocol.md`。

目录权限补充：按 denied_paths 和工单明确拒绝的目录在遍历前剪枝。未列举的子树内部数量未知，应在交接单保留拒绝原因，不能从可见资料推断受限内容。

当契约要求 alias_map 时，按获授权的文档标识回查相对路径。多目标值保留列表，无法唯一定位时必须列明冲突。复核后只更新有证据的字段，并检查工单指定的附加操作是否实际执行。
