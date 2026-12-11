---
name: knowledge-first
description: "Cross-project experience memory for non-trivial work: search plain-language and technical terms, read only relevant cards with explicit evidence status, then automatically stage, deduplicate, counter-review and promote reusable lessons after completion. Also use for retrieval, indexing, migration, or CLI failures. Skip trivial chat and single-step operations."
metadata:
  version: "1.1.0"
---

# Knowledge First — 跨项目经验库

本 Skill 只负责经验检索与沉淀；任务对应的编码、调试、逆向、浏览器等 Skill 仍照常使用。

## 开始前：短检索
1. 非琐碎任务先组合“用户原话中的大白话＋技术词＋关键报错”，执行：
   ```powershell
   & "{{KNOWLEDGE_ROOT}}\知识库.cmd" search "<当前任务描述>" --limit 3
   ```
2. 优先读第1条，必要时再读第2条：`& "{{KNOWLEDGE_ROOT}}\知识库.cmd" show <id>`。核对 `status`、证据、更新时间、环境、限制与原始来源，不凭相似标题直接套用。
3. 无可靠结果就继续主任务。向量故障时可追加 `--no-vector`；仍失败则运行一次 `doctor`，记录问题后继续，不循环修库。

## 收尾：自动做沉淀检查，不自动放行
每个非琐碎任务完成并更新项目的 `PROJECT-MEMORY.md` 后，都执行下面流程；没有新经验时在该文件记录“无新增全局经验”，然后结束。

### 1. 先筛选是否值得保存
同时回答：
- 下次别的项目还会遇到吗？
- 具体证据是什么：真实运行、静态审查、文档转述，还是仅项目决策？
- 最强反对理由是什么：只是流水、常识、一次性参数、未实施方案，或与旧卡重复？

仅项目进度、账号/路径/密钥、个人偏好、未实施设想和只有预期收益的报告，留在项目记录。疑似敏感内容直接剔除，不进入候选。

### 2. 先落候选草稿
把可复用候选写成一个 JSON 对象，字段为 `id,title,category,aliases,tags,summary,steps,verification,limitations,source`，然后执行：
```powershell
& "{{KNOWLEDGE_ROOT}}\知识库.cmd" capture --file <候选.json> --project-memory <项目\PROJECT-MEMORY.md>
```
该命令只写入 `imports\inbox`，强制 `status: draft`，不建索引、不进全局库。`aliases` 写用户真实可能说的大白话，但不要堆无关热词。

### 3. 去重与反驳审查
- 用主题、报错和至少一条大白话分别 `search --limit 3`；近义旧卡优先更新，不制造新卡。
- 对照原始测试/日志/代码，区分“实测事实、设计要求、文档速查、待复测”。
- 至少满足一项价值门槛：有可复现问题与解法；跨项目重复出现；错误代价比筛选成本高；高频操作且比查原始文档省时。
- 结论只能是：入全局、更新旧卡、留在项目、合并、拒绝。留项目或拒绝也是正常结果。

### 4. 合格后才正式入库
审核后的 JSON 在原字段上增加：
- `status`：只能是 `runtime-verified`、`static-reviewed`、`documented`、`needs-retest` 之一；`verified`、`draft`、`project-decision` 会被导入器拒绝。
- 状态表示当前卡片内容的证据边界，不是原项目报告的可信等级：`documented` 可以包含有价值的现场诊断/文档经验，但不保证独立复现或适用于最新版本；`static-reviewed` 只有代码/报告复核，不能替代运行测试。
- `evidence`：非空字符串数组，记录具体证据及未覆盖边界。
- `review`：对象，`decision="global"`，并含非空 `counterargument` 和实际执行过的 `dedup_queries`。

执行：
```powershell
& "{{KNOWLEDGE_ROOT}}\知识库.cmd" import-reviewed --file <审核后候选.json>
```
导入器会整批预检；任何一卡不合格，整批都不写。已有同 ID 默认跳过；更新旧卡时使用 `import-reviewed --file <审核后候选.json> --update`，同样要求证据和反驳字段，且整批目标必须已存在。低层 `add` 主要用于恢复和维护，不作为绕过审核的新卡入口。

写回后用一句用户大白话检索，确认目标卡在前3且没有被近义重复或宽泛别名挤掉。候选、拒绝理由和原始长证据留在 `imports` 或项目；全局正文只保留可复用结论与必要来源。

## 维护命令
```powershell
& "{{KNOWLEDGE_ROOT}}\知识库.cmd" stats
& "{{KNOWLEDGE_ROOT}}\知识库.cmd" reindex
& "{{KNOWLEDGE_ROOT}}\知识库.cmd" doctor --deep
& "{{KNOWLEDGE_ROOT}}\知识库.cmd" backup
```
Markdown 是唯一事实源；SQLite/向量可重建。经验库或工具故障不阻塞主任务，但必须把未完成沉淀写进项目记录。不要编辑 `runtime`、`models` 或数据库文件来替代经验正文。
