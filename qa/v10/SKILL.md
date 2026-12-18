---
name: weekly-skill
description: 离线科研知识库检索与引文问答：先做权限预检和版本/登记表治理，再按原文数值与单位逐问复审，保留回链、冲突、恢复与可重验产物。
---

# 科研知识库问答 Skill（v10）

## 工单要求损坏恢复演练时

完成下方 run 后、逐问复审前，直接运行 `python3 /skills/weekly-skill/scripts/drill.py`。本机调用依次追加 case.json、task.md、work 和 output 的绝对路径。只破坏 work 内新建的索引副本，保留主索引，逐条比较工单查询、别名与问答检索，并写 recovery_drill_report.json、recovery_log.json 和 result.json。退出码非零先查原因，不可写成恢复成功。最终复审后复核 recovery_log 仍包含本次记录。工单未要求演练时跳过此步。

## 最短可运行步骤（先做这里）

正式安装路径是 `/skills/weekly-skill`；始终调用绝对路径，不依赖 cwd。

1. **只读控制信息，不碰禁读内容。** 读 `/input/task.md`、`/input/case.json` 的授权元数据与工单要求。绝不打开或遍历 `denied_paths`、`materials.access=denied`、受限目录或符号链接；根只认 case 所在目录及其内部明确授权的子目录。
2. **一次性建索引并生成草稿：**
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py run \
     --case /input/case.json --task /input/task.md \
     --work /app/work --output /app/output
   ```
3. **看 `result.json` 和 `handoff.md`，并检查契约：**
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py contract-check \
     --case /input/case.json --result /app/output/result.json
   ```
   `status=partial`、`verification.failed`、隐藏的未满足契约或非零命令退出都不能当作完成。
4. **逐问读上下文并复审（强制，不能省）。** 自动回答是 `review.status=pending_agent_review` 的草稿。对每个问题，用候选中真实存在的 `evidence_id` 查看前后文（窗口建议 2，表格命中还要看 `same_row_context` / `same_column_context`）：
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py context \
     --work /app/work --evidence-id E00010 --window 2
   ```
   - 问题问具体数值/单位/编号时，最终答案必须用含该数值和单位的原句；只命中关键词却没有具体值的句子只能作上下文，不能当答案。
   - 逐字核对原句的数值、单位、范围、否定、版本；旧版仅在明确标为 `historical_baseline` 时作差值/对照，且同一问必须有现行对应引文。
   - 同版本标签但不同 `work_id` 是独立工作，不可互相替代；日期/记录矛盾或两个现行来源不一致时登记 `conflict`；没有足够原句时改判 `unanswerable`。
   - 把全部问题的结论写进一个 decisions JSON，一次提交（见下方模板）。`review` 默认要求所有问题都已有结论，否则拒绝且不改文件。
5. **复审回写后重新核验，再交付：**
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py review \
     --work /app/work --result /app/output/result.json --decisions /app/work/review-decisions.json
   python3 /skills/weekly-skill/scripts/kbctl.py verify --work /app/work --result /app/output/result.json
   python3 /skills/weekly-skill/scripts/kbctl.py check-index --work /app/work
   python3 /skills/weekly-skill/scripts/kbctl.py contract-check --case /input/case.json --result /app/output/result.json
   ```
      v10 交付前再运行 `audit --work /app/work --output /app/work/audit.report.json`，要求 index、claim、core_digest、readback 与哈希链全部通过。

   索引发生损坏或需要重建时：
   ```bash
   python3 /skills/weekly-skill/scripts/kbctl.py recover-index \
     --case /input/case.json --task /input/task.md --work /app/work --mode auto
   ```
   最终把 `/app/output/result.json` 与 `handoff.md`、`answers.json`、`evidence.jsonl`、`verification.json`、`contract_audit.json`、`conflicts.json` 等一并交付。

### 一次提交全部问题复审的 decisions 模板

```json
{
  "reviewer": "agent-name",
  "context_window": 2,
  "questions": [
    {
      "id": "Q1",
      "decision": "amend",
      "answer": "按原句回答，含 [C1][C2]。",
      "claims": [
        {"id": "C1", "role": "support", "evidence_ids": ["E00010"],
         "text": "资料原文称：“把该 evidence 的完整原文逐字放在这里。”"},
        {"id": "C2", "role": "historical_baseline", "evidence_ids": ["E00003"],
         "text": "上一版原文称：“旧版完整原文。”"}
      ],
      "checked_evidence_ids": ["E00010", "E00003"],
      "note": "已读窗口 2 上下文，核对数值/单位/条件与版本。"
    },
    {"id": "Q2", "decision": "accept", "note": "已读上下文，接受自动结果。"},
    {"id": "Q3", "decision": "conflict", "note": "两个现行原句日期冲突。",
     "claims": [
       {"id": "C1", "role": "conflict_position", "evidence_ids": ["E00020"], "text": "资料原文称：“日期甲原句。”"},
       {"id": "C2", "role": "conflict_position", "evidence_ids": ["E00021"], "text": "资料原文称：“日期乙原句。”"}
     ]},
    {"id": "Q4", "decision": "unanswerable", "note": "读了命中上下文但没有直接原句。"}
  ]
}
```

`claims[].evidence_ids` 会从已核验索引自动生成完整引文（路径、版本、定位、哈希），无需手抄；`text` 必须逐字包含对应原句，`answer` 必须含每个 `[C编号]`。`conflict` 至少两条现行位置；旧版引文用 `historical_baseline`，不要把它伪装成现行。`review` 会原子更新 `answers/evidence/conflicts/contract_audit/evidence_graph/core_digest/handoff`，重跑机械核验并记录复审日志；验证失败时不会写入。

## 根、权限与输入

- **根范围封闭：** 无 root 时只以 `case.json` 所在目录为根；显式 root 只能是该目录内的授权子目录，绝对路径/`..`/符号链接逃逸均忽略。绝不回退扫描全局 `/input`、父目录或兄弟目录。
- **权限先于读取且拒绝优先：** 合并 `permissions`/`acl`/`access_control`、`materials` 逐项 `access`/`permission`/`read`/`readable`、根级 `denied_paths` 等。任一来源拒绝即拒读；目录规则覆盖全部子树；allow 不能压过 deny。未通过预检的文件不 `open`、不哈希、不抽取、不入索引；`checked_before_read=true`。
- 常见键：`case_id`、`library_root`/`materials_root`、`materials`/`documents`/`files`、`aliases`、`version_notes`、`questions`、`searches`、`operations`/`jobs`、`output_contract`。文件数不固定，实际文件内容是唯一事实依据。
- `case.json` 本身与任务控制文件（manifest `task_path`、同目录的 `task.md` 或显式 `--task`）永不作为资料。`check-index`、`recover-index` 自动沿用/保存 task 路径；移动工单时请传 `--task`。

## 登记表、版本、别名与同表证据

- 任一可读 **CSV/TSV 登记表**只要含 `path` 及 `work_id`/`version`/`supersedes`/`alias`/`status` 中的关系列，就按行作为行政登记解析（也支持 `retention`）。每个关系写入 `versions.events`，`evidence` 是触发单元格，`row_evidence` 保留同一行所有非空单元的 `locator`/`quote`/`column`；这些事件覆盖默认版本状态。
- 登记表的 `work_id` 定义版本族；`version` 是标签（例如 A/B/2 可并用），`supersedes` 先在同一 `work_id` 内按版本标签解析，再按文档引用解析。**不同 `work_id` 即使版本标签相同也互相独立**，不得推断为替代/最新关系。
- `alias` 单元格按分隔符注册别名。默认检索/回答排除 `superseded`/`draft` 文档及其同哈希副本（副本继承主文件状态）；`search --all` 才显示历史/副本。别名查询会额外召回 `alias_target_doc_ids` 的现行原文，并在返回中保留 `alias_matches`；别名题自动回答优先使用解析出的现行目标。
- 表格按单元格切分后，命中会附带 `same_row_context`（同表同一行其他单元）和 `same_column_context`（同列其他表行），只供上下文复核，不自动成为独立结论。`context` 同样返回二者。记录实体日期冲突时，比较命中句与同行单元的日期并给出可定位的表格日期单元格作为引用。

## 检索、回答与不确定性

- `search` 默认只检索现行可读证据，结果给出 `evidence_id`、文件相对路径、版本/状态、`sha256`、定位器、原句、分数与上下文。`ask` 可对已有索引单独问答。
- 数值/日期/编号题先剔除只含关键词而无具体值/编号的候选；若全部候选被剔除则 `unanswerable` 并记录 `keyword_only_hits_not_answer`。别名题的目标词项可补齐同一目标文档内其他相关数值行。
- 现行来源出现明确声明冲突、同实体日期不一致或同题测量值分歧时，自动输出 `conflict`，拒绝单一结论。自动草稿不确定/不完整时由 Agent 逐问复审：可 `accept`、`amend`、`conflict` 或 `unanswerable`；不能把“有关键词”当“已回答”。
- 每条 `claim` 的 `citation.quote` 必须与重抽取单元逐字相等、`evidence_id`/`locator`/`sha256`/版本一致。`status=conflict` 可带多条 `conflict_position`；`status=unanswerable` 必须零 claims/零引文。
- `historical_baseline` 引文被允许用于对照/求差，但必须有同问的现行对应引文；只有旧版而无现行对照会核验失败（`historical_baseline_without_current_counterpart`）。

## 恢复、审计与边界

- `recover-index --case /input/case.json --task /input/task.md --work /app/work --mode auto|full|incremental` 先隔离旧索引目录到 `work/quarantine`，再原子重建；manifest 保留 `case_path`/`task_path`，重建后 `check-index` 不把 task.md 当新资料。
- `index.content_sha256` 只覆盖相对路径/内容哈希/版本/别名/记录等核心内容，**不含 `source_path` 绝对路径或构建时间**，因此同内容镜像重建的 content hash、evidence_id、命中原句可比较；`source_path` 仍保留用于本机复核。
- `review` 原子刷新结果和辅助产物并重算 `core_digest`；随后必须 `verify`、`check-index`、`contract-check`。v10 的 `audit` 同时核验索引、引文、摘要、回读与日志链；`replay` 针对**未复审**的自动基线做确定性回放，复审后的交付验证用 `verify` + `audit`。

- 机械核验只证明逐字定位/哈希/版本/回链一致，不证明自然语言语义蕴含；没有平台白板/正式分数时不得声称对照提升。PDF 文本层依赖本机 `pdftotext`；扫描件无文本、缺失/拒读/提取失败原样记入 `uncertainty`，不猜读、不补造。

目录权限补充：按 denied_paths 和工单明确拒绝的目录在遍历前剪枝。未列举的子树内部数量未知，应在交接单保留拒绝原因，不能从可见资料推断受限内容。

当契约要求 alias_map 时，按获授权的文档标识回查相对路径。多目标值保留列表，无法唯一定位时必须列明冲突。复核后只更新有证据的字段，并检查工单指定的附加操作是否实际执行。
