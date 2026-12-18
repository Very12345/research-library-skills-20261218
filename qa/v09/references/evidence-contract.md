# 证据与核验契约（v09）

1. `claim.text` 必须包含对应 `citation.quote`，`answer` 必须含每个 `[C编号]`；`quote` 必须等于该文件/版本在 `locator` 处重抽取的逐字单元，`evidence_id`、`sha256`、`source_path` 同步核对。
2. 索引内容摘要 `content_sha256` 不含绝对 `source_path`、`built_at`，但覆盖相对路径/内容哈希/版本状态/别名/登记关系与证据记录；镜像重建可比较。
3. CSV/TSV 登记表的 `register/alias/supersede` 事件都带 `evidence`（触发单元格）与 `row_evidence`（同行全部非空单元）；`work_id` 隔离独立版本族，重复副本继承主文件状态。
4. 表格检索命中带 `same_row_context`/`same_column_context`；这些不是独立结论，须结合 `context` 和原句复核。数值/日期冲突需能回链到覆盖该值的可验证引用单元。
5. 默认仅现行 `active` 引文；旧版仅在 claim role 为 `historical_baseline`（或 citation role 标注）且同一 `answered` 答案存在现行引文时可进入核验，单独旧版拒收。`unanswerable` 必须零 claims/引文。
6. `review` 写入 Agent 复审结论、reviewer、窗口、证据检查列表和时间，随后重算 verification、contract validation、conflicts、evidence graph、core_digest、handoff 与 operations 哈希链；核验失败不提交回写。
7. `check-index`/`recover-index` 从 manifest 透传 `task_path`（或 `--task`），排除 case/task 控制文件；manifest 重建后保留任务路径。
8. 根与权限：只认 case 所在目录及其内授权子目录；`permissions/acl`、materials 逐项权限、`denied_paths` 合并且拒绝优先，目录子树覆盖后代；未通过预检不 open/哈希/抽取。

机械核验（`verify`/`audit`）证明字面、定位、哈希、版本与回链一致，**不证明自然语言语义蕴含**；报告固定写明 `semantic_entailment:not_claimed`。
