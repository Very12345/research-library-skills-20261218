# 运行与交接手册（v10）

## 1. 执行前

1. 确认 `/input/task.md` 与 `/input/case.json` 是本次唯一工单，输入目录已经授权。不要自行扩大路径或联网补充资料。
2. 把工作目录与输出目录放在 `/app/work`、`/app/output`；不要写回 `/input`。
3. 如有明确目录规范，优先在 `library_policy.json` 或 `--policy` 中给出。策略中的 `deny_read` 是授权边界，不是可绕过的建议。
4. 如工单有明确登记/归位规则，只读取获授权的登记表，在 work 写 `library_policy.json` 的 `placements`（`dir/source`，有依据才写 `retention`）。
5. 运行 `python3 /skills/weekly-skill/scripts/weekly.py capabilities` 确认版本能力。

## 2. 执行与阅读结果

```bash
python3 /skills/weekly-skill/scripts/weekly.py run --input /input --output /app/output --work /app/work
python3 - <<'PY'
import json
r=json.load(open('/app/output/result.json',encoding='utf-8'))
print(r['status'], r['summary'])
for x in r['issues']:
    if x.get('severity')=='blocking': print(x['code'], x['path'])
PY
```

`status=complete` 仅表示可读且纳入工单的文件已完成本版全部启用阶段；`partial` 表示留下可核查缺口（包括工单拒绝目录/文件）。若 `blocking_issues>0`，按 `issues.jsonl` 的 `code/path/message` 说明，不得只报“已全部完成”。

## 2.1 Agent 修订后的最终复核（一条命令）

```bash
# 只检查不改文件；退出码 2 表示仍需最终复核
python3 /skills/weekly-skill/scripts/weekly.py finalize --check-only --output /app/output --work /app/work
# 应用：同步 result.answers / qa_results.questions 中较新的一份（也可 --prefer result|qa），回查每条引用，
# 重建归档/恢复目录/恢复索引，刷新 deliverables、verification_report、handoff_acceptance 与 handoff.md
python3 /skills/weekly-skill/scripts/weekly.py finalize --output /app/output --work /app/work
```

核对 `/app/work/final_check.json`：`ok=true`，`handoff.verdict` 为 `accepted`（无边界）或 `accepted_with_limitations`（有权限边界）；有 `citation_errors` / `library_errors` 时按提示修复后重跑。`finalize` 不会修复被篡改的落库文件，先运行 `repair`。不要通过改检查器或隐藏拒绝项通过验收。

## 3. 独立复核清单

- [ ] 重新读取 `result.json` 和 `report.md`；`case_id` 与工单一致。
- [ ] `entries.jsonl` 可读来源数等于 `inventory.jsonl` 中 `status=hashed` 的来源数。
- [ ] 对 `files.jsonl` 每行重算 `library_relpath` 的 SHA-256，等于 `stored_sha256` 与 `sha256`；失败项没有落库副本。
- [ ] `duplicates.json` 每组内来源源哈希一致；不同名的同内容来源没有丢记录。
- [ ] 存在同内容不同名时只有一个物理副本；同名异内容时两份都在且文件名不同。
- [ ] `issues.json` 中无权限项没有进入 entries/library/index/search，不泄露其正文。
- [ ] 运行本版可用的 `verify` / 恢复命令，核对 `deliverables.json`；不要只依赖生成时的自述。
- [ ] `uncertainty` 中列出抽取失败、近重复候选、版本歧义、保存期限未指定等限制。
- [ ] 若工单有 `output_contract`：`result.json` 顶层逐键存在且类型正确；真实盘点/问答/冲突/操作恢复字段非占位；无未解释缺口。
- [ ] `manifests/file_provenance.jsonl` 覆盖 `files.jsonl` 每个 `doc_id`；`version_diffs.json` 有 `numeric_changes`/`decision_basis`（若有版本边）。
- [ ] 最后一遍 `finalize --check-only` 退出 0；归档、`recovery/restored`、`recovery/reindex.sqlite` 的别名检索对照为真；校验和与交接验收一致。

## 4. 边界与恢复原则

- 权限：不 chmod、不提权、不跟随符号链接；无权限目录内部数量未知。
- 归档：先校验归档文件自身的 SHA-256，再以安全路径解包到全新临时目录；拒绝绝对路径、`..`、符号链接成员；回读每个解包成员。
- 索引：数据库是派生产物，不是唯一真相。保留 `library/` 与 `manifests/`，按恢复步骤重建和比对。
- 版本：不按 mtime 单独定先后，不把同内容异名当新版本；矛盾时标 `conflict`，交由资料责任人确认。
- 保留期限：仅执行工单明确值；未指定写“未指定”。
