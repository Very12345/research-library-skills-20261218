# 运行与交接手册（v04）

## 1. 执行前

1. 确认 `/input/task.md` 与 `/input/case.json` 是本次唯一工单，输入目录已经授权。不要自行扩大路径或联网补充资料。
2. 把工作目录与输出目录放在 `/app/work`、`/app/output`；不要写回 `/input`。
3. 如有明确目录规范，优先在 `library_policy.json` 或 `--policy` 中给出。策略中的 `deny_read` 是授权边界，不是可绕过的建议。
4. 运行 `python3 /skills/weekly-skill/scripts/weekly.py capabilities` 确认版本能力。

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

`status=complete` 仅表示可读且纳入工单的文件已完成本版全部启用阶段；`partial` 表示留下可核查缺口。若 `blocking_issues>0`，按 `issues.jsonl` 的 `code/path/message` 说明，不得只报“已全部完成”。

## 3. 独立复核清单

- [ ] 重新读取 `result.json` 和 `report.md`；`case_id` 与工单一致。
- [ ] `entries.jsonl` 可读来源数等于 `inventory.jsonl` 中 `status=hashed` 的来源数。
- [ ] 对 `files.jsonl` 每行重算 `library_relpath` 的 SHA-256，等于 `stored_sha256` 与 `sha256`；失败项没有落库副本。
- [ ] `duplicates.json` 每组内来源源哈希一致；不同名的同内容来源没有丢记录。
- [ ] 存在同内容不同名时只有一个物理副本；同名异内容时两份都在且文件名不同。
- [ ] `issues.json` 中无权限项没有进入 entries/library/index/search，不泄露其正文。
- [ ] 运行本版可用的 `verify` / 恢复命令，核对 `deliverables.json`；不要只依赖生成时的自述。
- [ ] `uncertainty` 中列出抽取失败、近重复候选、版本歧义、保存期限未指定等限制。

## 4. 边界与恢复原则

- 权限：不 chmod、不提权、不跟随符号链接；无权限目录内部数量未知。
- 归档：先校验归档文件自身的 SHA-256，再以安全路径解包到全新临时目录；拒绝绝对路径、`..`、符号链接成员；回读每个解包成员。
- 索引：数据库是派生产物，不是唯一真相。保留 `library/` 与 `manifests/`，按恢复步骤重建和比对。
- 版本：不按 mtime 单独定先后，不把同内容异名当新版本；矛盾时标 `conflict`，交由资料责任人确认。
- 保留期限：仅执行工单明确值；未指定写“未指定”。
