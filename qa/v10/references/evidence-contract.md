# 证据与核验契约（10 级）

1. 一个 `claim` 是回答中的一条原子引文陈述；`claim.text` 必须包含其 `citation.quote`。
2. `citation.quote` 必须与 `citation.doc_id` 在 `citation.locator` 处的重抽取单元**完全相等**；不是只在全文任意位置出现。
3. `citation.sha256` 必须等于当前获准读取的源文件哈希和索引/清单记录的哈希；旧版（v02+）不得充当现行结论。
4. `citation.evidence_id` 必须仍指向索引中同一 `(doc_id, locator, text)`。
5. 回答文本必须含每条 claim 的 `[C编号]`；顶层 `evidence` 必须等于各 answer/claim 引文的展平结果。
6. v04+ 由 `verify` 重读来源、重抽取并机械检查以上约束；任何字段篡改都应失败。该证明仅覆盖字面、定位、哈希与版本，不覆盖自然语言语义蕴含，故各报告固定写明 `semantic_entailment: not_claimed`。

权限前置：未获准文件的元数据可入盘点，但不会计算内容哈希或进入索引；`inventory.json` 记录 `checked_before_read` 与拒绝原因。`quote` 永不取自拒读文件。

范围：v01/v02/v03 运行内只做清单结构一致检查；v04+ 起默认对全部论断执行上述独立核验；v05+ 还核对 SQLite 缓存；v10 追加操作链和确定性回放。
