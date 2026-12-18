# 提交说明 · weekly-skill compact

## 好任务

科研资料问答里，Agent 常陷入“读很多文件、找很多段、改很多产物”，真正的难点却是把每个具体数值/单位、版本、路径、定位和缺口在有限轮次内可靠交付。本题要组织科研资料，保留版本/别名/副本，揭示冲突和不足，并给出可复核的索引恢复记录。compact 让这一流程在一次运行、一个短证据包、一次 JSON 提交内完成。

## 好作品

这是基于最终候选脚本独立重构的 **compact** 作品，入口固定为 `/skills/weekly-skill/scripts/kbctl.py`；保持给定 GitHub URL（见同目录 `GITHUB_URL.txt`）。离线运行，只写工作区与输出区，权限预检拒绝优先，根锁定在 case 目录及内部授权子目录。

输入示例（路径为示例，不代表正式案例答案）：

```bash
python3 /skills/weekly-skill/scripts/kbctl.py run --case /input/case.json --task /input/task.md --work /app/work --output /app/output
```

`run` 不再让模型逐个翻索引：它在 `output/review_worklist.json` 自动汇总每问的 `evidence_id` 与支持段原文、别名命中目标段、数值邻段、历史基线候选、冲突检视表、来源路径/版本/状态与逐项缺口。模型只需写一个最短 JSON：

```json
{"reviewer":"agent","questions":[
  {"id":"Q1","status":"answered","answer":"简短结论（保留原句数值与单位）","evidence_ids":["E00010","E00011"]},
  {"id":"Q2","status":"conflict","answer":"两处现行来源不一致","evidence_ids":["E00020","E00021"]}
]}
```

再用一条命令 `finalize` 自动重建 claims/引文/冲突/契约/证据图/摘要/交接与审计链，验证失败则不改文件。典型输出（示例）：

```json
{"status":"amended","verification":"verified","contract_valid":true,"ready":true,"audit":{"valid":true}}
```

流程效率来自：`run` 一次建索引和证据包、模型只读紧凑 worklist、`finalize` 一次原子更新全部交付物；无需手写引文或逐文件编辑。`_discover_files` 在遍历前剪枝 `denied_paths` 和 `materials.access=denied` 的目录子树；`check-index`/`recover-index` 透传 `task_path`，并采用路径无关的内容摘要，镜像恢复可比较。

## 好效果

仅报告本地离线实测，不提供平台分数或白板对照结论。实测记录在 `compact_tests/evidence/`（不随作品收集）：

- 本地结果：随包合成回归 **20/20**；外部 short-flow 合成 **2/2**（含 `os.walk` 剪枝拦截、最短 JSON `finalize` 与旧版单独引用拒收）；授权工单临时副本演练通过：`review_worklist.json` 31,885 字节、`result.json` 214,740 字节（约 14.8%），`finalize` 一次 `ready=true`、`audit.valid=true`，随后损坏重建恢复与 audit 再验均通过。验证了不可读目录不被遍历、版本/别名/同行日期冲突、历史基线、契约与恢复。
- 工单演练没有读取或遍历受限目录正文；演练副本中的拒读占位文件从未出现在索引或输出；正式作品不含工单答案或案例特定内容。
- 运行只需标准库；PDF 文本层可选调用本机 `pdftotext`。无网络调用。

适用边界：可抽取文本的科研库、版本与登记关系、引文问答、索引恢复。扫描件无文本、缺失文件、拒读文件或基于原句的算术推断均须显式复审；机械核验只证明字面/定位/哈希/版本一致，不宣称语义蕴含证明。

## 同工单独立复测

使用两份相同的合成输入副本，在本地玻尔 DeepSeek Harness 上各运行一次 DeepSeek V4.1 Flash 1214（max），一组只用通用工具，另一组加载本目录的 Skill。两组各自从空工作目录开始。输入含同名异文、改名副本、登记表、相似编号、两份冲突记录及禁读项。没有使用平台案例或预制答案。

| 复核项 | 通用工具 | 本版 |
|---|---:|---:|
| 会话 step/start 事件数 | 27 | 44 |
| 能用来源哈希和原文核对的引文数 | 18 | 27 |

按问题、文件哈希和引文去重，表格允许将制表符还原为原 CSV 分隔符。引文数受分句和单元格切分影响，不是正确率。两端均交付检索索引和恢复记录。本次加载后步骤增加，未观察到调用量下降。 样本只有一组，服务重试、工具调用习惯和运行环境会改变步骤数。正式效果应看平台固定案例对照。复跑时可自备相同结构的材料，分别在空目录检查契约字段、引用定位、源文件哈希、冲突说明和恢复前后查询记录。
