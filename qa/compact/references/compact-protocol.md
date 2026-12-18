# compact 协议附录（渐进加载）

## 1. 目录与权限

- 根范围封闭：无 root 时根是 `case.json` 所在目录；显式 root 只能是该目录内部授权子目录。全局 `/input` 回退、父目录和兄弟目录不参与扫描。
- `_discover_files` 在 `os.walk` topdown 阶段先剪枝 `denied_paths` 中的目录前缀（从根拒绝清单或 `materials.access=denied` 的目录项解析），被剪枝目录不会成为 `os.walk` 的当前目录，也不会进入文件候选。显式 denied 文件在预检阶段直接拒绝，不 `open`/哈希/抽取。
- 仍合并 `permissions`/`acl`/`access_control`、materials 逐项权限与根级 `denied_paths`：拒绝优先，目录规则覆盖完整子树，allow 不能压过 deny。符号链接不跟随。

## 2. 登记表与版本

- 可读 CSV/TSV 表头包含 `path` 且含 `work_id`/`version`/`supersedes`/`alias`/`status` 任一关系列时，作为行政登记表逐行解析；`retention` 作为附加元数据。
- 每行事件进入 `versions.events`：`evidence` 是触发列单元格（`doc_id`/`locator`/`quote`/`column`/`row`），`row_evidence` 是同行全部非空单元。`work_id` 隔离版本族，版本标签相同也不合并不同 `work_id`。
- `supersedes` 先按同 `work_id` 的 `version` 标签解析，再按文档引用解析；目标旧版标为 `superseded`，新版本标为 `active`。同哈希副本继承主文件生命周期，避免旧版副本回到现行检索。
- `alias` 支持逗号/分号/顿号/竖线分隔；检索返回 `alias_target_doc_ids`，默认只给现行目标证据，`--all`/`include_inactive` 才显示旧版与副本。

## 3. 检索与证据包

`run` 为每问生成 `review_packets`（结果文件内）并同步写到 `output/review_worklist.json`：

- `support_evidence`：自动草稿实际引用的证据。
- `alias_target_evidence`：别名解析出的现行目标段落（最多 5 条）。
- `numeric_neighbor_evidence`：现行命中中含数字/测量值或表格同行/同列的邻段（最多 5 条，去重）。
- `table_context_evidence`：支持/冲突表格引用的同行或同列标签单元（如代码标签与值在同一行），最多 5 条；`version_family_evidence` 在多 `work_id` 时提供登记表的路径/work_id/version 单元。
- `historical_candidates`：匹配查询的旧版值或已引用现行版的父版本值（最多 5 条）；仅作复审比较候选，不会自动成为引文。
- `candidate_hit_evidence`：其他命中的现行候选句（最多 5 条，去重），用于捕捉自动草稿未采用但与问题相关的句子。
- `conflict_review`：自动冲突时的双方/多方证据表，含 `position`、定位、路径、版本、状态和冲突原因。
- `gaps`：逐问缺口与复核提示（无值关键词、比较题缺旧版、别名目标数值未入草稿、多个独立 work_id、冲突/拒答原因等）。
- `evidence_ids_by_role`：按角色汇总 ID，方便最短 JSON 选择。

表格命中附 `same_row_context`/`same_column_context` 和 `context` 命令输出同类字段。自动回答只作为待复审草稿；数值题过滤无值关键词句；别名题优先目标文件。

## 4. 最短复审 JSON 与 finalize

`decisions.json` 只要求 `reviewer` 和 `questions`：

- `status=answered`：`answer` + `evidence_ids`（按希望引用顺序）；`answer` 可省略引用标记，`finalize` 会自动追加 `[C1]…[Cn]` 并从证据 ID 生成完整 citations。旧版 ID 若出现在同一答案，自动标为 `historical_baseline`；只有旧版没有现行 ID 会验证失败。
- `status=conflict`：至少两个现行 `evidence_ids`；`finalize` 生成 `conflict_position` claims、登记 `conflicts` 台账和拒绝单一结论文本。
- `status=unanswerable`：不带 evidence；清空 claims 并保留零引文。
- `status=accept`：保留并确认自动草稿（当自动草稿已经满足问题时最省步骤）。

`finalize` 对全部问题一次性应用：必须覆盖所有问题，失败不写文件；成功后自动刷新 answers/evidence/conflicts/contracts/audit/evidence_graph/core_digest/handoff/操作链并重跑机械核验；在 compact 中再运行 `audit`，报告 `ready=true` 才表示可交付。

`review --decisions` 是高级接口，可显式给 claims/text/role；日常优先 `finalize`，避免手写。`review` 和 `finalize` 失败均保持原结果不变。

## 5. 索引、恢复、审计

- `run` 同时写 `index/index.json`、`index/kb.sqlite3`、`index/manifest.json`、索引摘要与哈希；`contract-check` 检查全部 `output_contract` 字段非空与声明类型。
- `check-index` 使用 manifest 的 `case_path`/`task_path`；优先同目录 `task.md`、其次 manifest task、或显式 `--task`；恢复同样保存 task path，绝不将 `task.md` 编入索引。
- `recover-index --case ... --task ... --work ... --mode auto|full|incremental` 隔离旧索引到 `work/quarantine` 后原子重建；`content_sha256`（`_index_content_digest`）排除 `source_path` 与时间，仅覆盖相对路径、内容哈希、版本/别名/登记关系、记录，因此同内容镜像重建可比较。
- compact 的 `finalize` 在 LEVEL 10 后自动运行 `audit`：核对索引完整性、逐引文核验、core_digest、回读、拒读文档不被引用、操作日志哈希链。旧版/冲突操作也写入链。

## 6. 限制

没有平台分数/白板对照；机械核验仅证明字面、定位、哈希、版本与回链，不宣称语义蕴含。PDF 文本层依赖本机 `pdftotext`，失败原样记录不伪造 OCR。`replay` 针对未复审的自动基线；复审后使用 `finalize`/`verify`/`audit`。
