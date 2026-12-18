# 字段字典（v10）

| 字段/文件 | 含义与出处规则 |
|---|---|
| `case_id` / `input_id` | 工单给定标识；缺失时用输入目录名，不编造项目号 |
| `doc_id` | `D-` + 实际字节 SHA-256 前 12 位；同一内容共享文档，不因改名改变 |
| `entry_id` | `E-` + 输入相对路径的 SHA-256 前 10 位；每个输入来源一条 |
| `source_relpath` | 输入目录内 NFC 规范化的相对路径，POSIX 分隔符 |
| `sha256` / `stored_sha256` | 源文件与落库文件分别计算的 SHA-256；完整 64 位十六进制 |
| `library_relpath` | 落库文件相对 `output/` 的路径；包含工单模板目录与安全化文件名 |
| `copy_status` | `verified` 新复制并回读、`reused_verified` 复用后回读、失败状态如实记录 |
| `canonical_source` | 同内容来源中最短路径者（深度优先、字典序稳定）；只是规范来源，不表示其他来源被删除 |
| `duplicate_of_doc` | 非规范同内容来源指向共享的 `doc_id`；不是版本替代关系 |
| `permission_checked` | 读取前是否做过权限位与 `os.access`/工单禁读预检 |
| `mtime_ns` / `mode` | 文件静态属性原值；仅记录，**不用于证明版本先后** |
| `access_scope` / `retention` | 工单策略原文；未明确时写“未指定”，不擅自补法律期限 |
| `field_provenance` | 每个字段的值、来源文件、定位符、原文引句、方法和状态；推断值不冒充已验证元数据 |
| `alias` | 仅来自原文显式元数据、行政说明或元数据附属表的旧称/又名；每条保留来源定位 |
| `version_edge` | 有明确替代/修订文字或结构化字段证据的有向边；按版本拓扑排序，循环则标冲突 |
| `version_diff` | 对明确相邻版本的实际抽取文本做行差异；二进制/无文本时只报告可核实差异，不造语义结论 |
| `qa.status` | `answered`、`insufficient_evidence`、`ambiguous`、`permission_limited` 等 |
| `index` | SQLite 检索索引；正文片段定位、别名、行政说明和版本关系分别可查 |
| `archive_manifest.json` | 归档成员、源大小/哈希、去程 SHA-256、权限、访问范围、保存期限和恢复规则 |
| `deliverables.json` | 最终交付清单的 SHA-256 与字节数；不包含自身，避免自引用 |
| `file_provenance.jsonl` | 逐件（每个物理 `doc_id` 一行）字段来源汇总；字段值附 `evidence[{source,source_kind,locator,quote,method}]`；无显式字段时说明无元数据，不猜 |
| `version_diffs[].numeric_changes` | 从实际增删行配对得到的数值前后值、`delta=after-before`、单位、旧/新原句；只对有依据的变化输出 |
| `version_diffs[].decision_basis` | 版本边规则与登记/行政证据、前后版本号；不使用 mtime |
| `value_conflicts.json` | 同标识符在不同原文来源出现不同日期时的未决冲突、并列证据与 `resolution_condition` |
| `answer.citations[]` | 每条引用含 `doc_id/title/source_relpath/source_paths/library_relpath/version/work_id/locator/quote/sha256/evidence_scope`；由原文段落或登记行实际定位 |
| `answer.evidence_scope` | 每问的证据范围：原始路径、版本、定位符、引句清单、限制 |
| `output_contract` 顶层字段 | `inventory`、`answers`、`conflicts`、`recovery_log`、`alias_map` 等按契约类型真实填充；见 `manifests/contract_report.json` |
| `final_check.json`（work） | `finalize` 回执：答案同步来源、引用回查、验证/交接结果、最终归档哈希与恢复别名一致性 |

## 证据强度

1. **字节事实**：SHA-256、大小、落库回读、归档解包回读；可由工具独立重算。
2. **原文事实**：从实际文件抽取的文本、表格行、OOXML 段落，附定位符和引句。
3. **工单事实**：`--policy`、`case.json` 或 `task.md` 明确写的规则、访问范围与保存期限。
4. **候选/不确定**：近重复、按文件名猜测、未确认的版本先后、扫描件、解析失败。必须单独标注，不能当成已确认事实。

## 合成示例（不是正式答案）

若两个不同名字的文件 SHA-256 相同，应产生一条重复组和一个物理副本、两条 `entries`；若内容不同而同名，应产生两个 `doc_id` 和两个落库文件，后一名带 `__<sha8>`。若行政说明写“乙替代甲”，才建立甲→乙候选/确认边；仅修改时间较新不够。
