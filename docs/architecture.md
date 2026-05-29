# Job Hunter Agent - 技术架构文档

## 项目功能总览

本项目是一个基于 Anthropic Claude API 的求职分析 Agent，具备以下已实现功能：

### Agent 核心能力
- **Tool Use 工具调用闭环**：基于 Anthropic API 的 tool_use 协议，实现 LLM → 工具执行 → 结果回注的完整循环，采用 Dispatch Map 模式管理 16 个工具
- **父子 Agent 并行架构**：父 Agent 负责任务调度与报告生成，子 Agent 通过 ThreadPoolExecutor 并行执行具体分析，工具权限隔离（子代理仅有 read_file + load_skill）
- **两级上下文压缩**：micro_compact（每轮清理旧 tool_result，按工具分级策略压缩）+ auto_compact（条件触发 LLM 摘要，transcript 持久化到 .transcripts/），支撑 30 轮对话不溢出
- **跨会话记忆系统**：JSON KV 存储，支持新鲜度检查（30 天过期），命中缓存时跳过子代理分析
- **后台异步任务**：threading.Thread 实现耗时任务后台执行，支持状态轮询
- **报告质检机制**：写报告后实时 LLM-as-Judge 质检，未通过时自动注入修复指令，LLM 定点修复后重新提交
- **反幻觉约束系统**：多层级显式约束规则（系统级/子代理级/修复级），基于事实约束和时间逻辑降低幻觉率
- **对话记录持久化**：每次对话结束时写入 `output/final/{session_id}_对话记录.txt`，session_id 在程序启动时生成
- **循环保护**：主 Agent MAX_ROUNDS=30，子代理 MAX_ROUNDS=10，防止无限循环

### 技能与模板系统
- **可扩展 Skill 模板**：JD 分析和简历匹配的 Prompt 模板化为独立 .md 文件，按需加载，新增分析维度无需改代码
- **路径自动纠错**：resolve_path 基于已知前缀列表自动补全常见拼写错误
- **LaTeX 简历解析**：自动识别 .tex 文件并提取纯文本内容

### 评估与质量保障
- **LLM-as-Judge 评估框架**：三个核心指标——幻觉率（加权 5 种幻觉类型）、关键信息覆盖率、评分合理性，输出综合分（满分 100）
- **实时质检（QC）**：报告写入后按抽样率触发评估，反馈注入 tool_result 驱动 LLM 修复
- **批量评估**：自动扫描报告目录、匹配 JD 和简历来源、逐一评估并生成汇总表
- **评估失败降级**：单指标评估失败时权重重新分配，不影响其他指标的可信度

### 工程化能力
- **确定性报告路径**：md5 哈希（jd_stem + resume_stem）生成文件名，相同输入始终对应同一文件
- **模块化工具系统**：tools/ 目录按职责拆分为 file_tools、skill_manager、memory_tools、todo_manager、quality_check、context_compress、background_tasks 7 个模块
- **斜杠命令**：/read、/memory、/tasks、/skills、/clear_memory、/clear_history、/help
- **对话记录持久化**：每次对话结束时写入 `output/final/{session_id}_对话记录.txt`，session_id 在程序启动时生成

---

## 1. 项目整体架构图

```
                          ┌─────────────────────────────┐
                          │         main.py             │
                          │  while True: 接收用户输入    │
                          │  斜杠命令 → handle_command  │
                          │  普通输入 → agent_loop      │
                          └─────────────┬───────────────┘
                                        │
                    ┌───────────────────┼───────────────────┐
                    ▼                   ▼                   ▼
┌───────────────────────────────────────────────────────────────────────────────┐
│                              agent.py                                        │
│  ┌─────────────────────────────────────────────────────────────────────────┐  │
│  │                         agent_loop(user_input)                          │  │
│  │                                                                         │  │
│  │  ① 重置 TodoManager                                                    │  │
│  │  ② 正则提取 current_resume_path（默认 data/resume/resume.txt）                │  │
│  │  ③ 构建 messages = [{role:"user", content:user_input + 系统注入}]      │  │
│  │  ④ while round_count <= MAX_ROUNDS(30):                                │  │
│  │     ┌──────────────────────────────────────────────────────┐            │  │
│  │     │ micro_compact(messages) 按工具分级清理 tool_result   │            │  │
│  │     │ total_chars > 200000 & 距上次 > 5轮?                 │            │  │
│  │     │  → 保存 transcript → API 生成摘要 → 替换 messages    │            │  │
│  │     └──────────────────────────────────────────────────────┘            │  │
│  │     ┌──────────────────────────────────────────────────────┐            │  │
│  │     │ client.messages.create(model, system, messages, tools)│            │  │
│  │     └──────────────────┬───────────────────────────────────┘            │  │
│  │                        │                                                │  │
│  │              stop_reason == "tool_use"?                                  │  │
│  │              ┌─ No → 打印文本 → break                                   │  │
│  │              └─ Yes ──────────────────────┐                             │  │
│  │                                           ▼                             │  │
│  │     ┌──────────────────────────────────────────────────────┐            │  │
│  │     │ 遍历 response.content 中的 tool_use block            │            │  │
│  │     │  → call_tool(tool_name, tool_input)                  │            │  │
│  │     │  → 收集 tool_result                                  │            │  │
│  │     │  → write_report? 触发质检 hook → 注入修复指令        │            │  │
│  │     └──────────────────────────────────────────────────────┘            │  │
│  │     messages.append({role:"user", content: tool_results})               │  │
│  │     round_count += 1                                                    │  │
│  └─────────────────────────────────────────────────────────────────────────┘  │
│                                                                               │
│  工具分发表 (TOOL_HANDLERS, 16个)        工具定义列表 (ALL_TOOLS)             │
│  ┌──────────────────────────────┐       ┌──────────────────────────────┐      │
│  │ read_file       → file_tools │       │ FILE_TOOLS                   │      │
│  │ write_file      → file_tools │       │ SKILL_TOOLS                  │      │
│  │ write_report    → file_tools │       │ SPAWN_TOOLS                  │      │
│  │ list_files      → file_tools │       │ MEMORY_TOOLS                 │      │
│  │ list_skills     → skill_mgr  │       │ BACKGROUND_TOOLS             │      │
│  │ load_skill      → skill_mgr  │       │ TODO_TOOLS                   │      │
│  │ spawn_subagents → handler    │       └──────────────────────────────┘      │
│  │ memory_store    → memory     │                                             │
│  │ memory_retrieve → memory     │                                             │
│  │ memory_list     → memory     │                                             │
│  │ memory_fresh    → memory     │                                             │
│  │ create_task     → todo_mgr   │                                             │
│  │ update_task     → todo_mgr   │                                             │
│  │ get_all_tasks   → todo_mgr   │                                             │
│  │ run_bg_task     → handler    │                                             │
│  │ check_bg_task   → handler    │                                             │
│  └──────────────────────────────┘                                             │
└───────────────────────────────────────────────────────────────────────────────┘
         │                              │                            │
         ▼                              ▼                            ▼
┌─────────────────┐          ┌──────────────────┐         ┌──────────────────────┐
│  sub_agent.py   │          │  tools/           │         │  外部依赖             │
│  SubAgent       │          │  file_tools.py    │         │  Anthropic API       │
│   .run()        │          │  todo_manager.py  │         │  .env (API Key)      │
│   ._call_tool() │          │  skill_manager.py │         │  knowledge.json      │
│                 │          │  memory_tools.py  │         │  task_graph.json     │
│  run_subagents_ │          │  quality_check.py │         └──────────────────────┘
│  parallel()     │          │  context_compress │
└─────────────────┘          │  background_tasks │
         │                   └──────────────────┘
         ▼
┌─────────────────┐
│  ThreadPool     │
│  Executor       │
│  并行执行N个     │
│  SubAgent       │
└─────────────────┘

                    ┌──────────────────────────────────────────┐
                    │  eval_framework.py（独立评估工具）        │
                    │                                          │
                    │  input: resume + jd + report             │
                    │  → eval_hallucination (LLM Judge)        │
                    │  → eval_coverage      (LLM Judge)        │
                    │  → eval_score_dev     (LLM Judge)        │
                    │  → compute_composite                      │
                    │  output: EvalReport (JSON)               │
                    │                                          │
                    │  --batch 模式: 扫描 output/reports/      │
                    │  自动匹配 JD+简历，批量评估+汇总表       │
                    └──────────────────────────────────────────┘
```

---

## 2. 文件职责说明

| 文件 | 一句话职责 |
|------|-----------|
| [main.py](../main.py) | 入口文件，外层 while 循环接收用户输入，分发斜杠命令或调用 agent_loop |
| [agent.py](../agent.py) | 父 Agent 核心循环（~330行），注册工具，驱动 LLM → 工具调用 → 结果回注的闭环，含质检 hook |
| [sub_agent.py](../sub_agent.py) | 子代理实现，拥有独立 messages 和 system prompt，通过 ThreadPoolExecutor 并行执行 |
| [tools/file_tools.py](../tools/file_tools.py) | 文件读写工具，含路径纠错、LaTeX 解析、报告路径生成（md5 确定性命名） |
| [tools/skill_manager.py](../tools/skill_manager.py) | 技能文档加载器，从 skills/ 目录按需读取 .md 技能模板 |
| [tools/memory_tools.py](../tools/memory_tools.py) | 跨会话记忆系统，JSON 文件 KV 存储，支持新鲜度检查（30天过期） |
| [tools/todo_manager.py](../tools/todo_manager.py) | 任务规划管理器，支持创建/更新/查询任务，持久化到 JSON（已暴露给 LLM） |
| [tools/quality_check.py](../tools/quality_check.py) | 报告质检模块，封装 eval_framework 调用，输出通过/未通过及问题列表 |
| [tools/context_compress.py](../tools/context_compress.py) | 上下文压缩模块，micro_compact（分级清理）+ auto_compact（LLM 摘要+transcript 持久化） |
| [tools/background_tasks.py](../tools/background_tasks.py) | 后台异步任务，threading.Thread 执行 SubAgent + 写文件 + 质检，状态轮询 |
| [eval_framework.py](../eval_framework.py) | 评估框架，LLM-as-Judge 评估报告质量（幻觉率、覆盖率、评分合理性），支持单条和批量模式 |
| [skills/jd_analysis.md](../skills/jd_analysis.md) | JD 分析技能 Prompt 模板，指导 LLM 提取结构化 JD 信息 |
| [skills/resume_match.md](../skills/resume_match.md) | 简历匹配技能 Prompt 模板，指导 LLM 对比简历与 JD 输出匹配报告 |
| [skills/report_template.md](../skills/report_template.md) | 报告格式模板，定义分析报告的章节结构 |
| [data/prompts/lead_prompt.txt](../data/prompts/lead_prompt.txt) | 父 Agent 系统提示词，定义工具使用规则和工作流 |
| [data/prompts/compact_prompt.txt](../data/prompts/compact_prompt.txt) | 上下文压缩提示词，要求 LLM 输出 7 个固定字段的结构化摘要 |
| [.env](../.env) | 环境变量：ANTHROPIC_API_KEY、ANTHROPIC_BASE_URL、MODEL_ID |

---

## 3. 核心功能调用链

### 3.1 Agent 主循环

```
main()
 └→ session_id = datetime.now().strftime("%Y%m%d_%H%M%S")  # 会话 ID
    while True:
      input("用户: ")
      │
      ├─ 以 "/" 开头 → handle_command(user_input)
      │    ├─ /read    → read_file(path) → 打印内容
      │    ├─ /memory  → memory_list() → 遍历打印
      │    ├─ /tasks   → get_all_tasks() → 遍历打印
      │    ├─ /skills  → list_skills() → 遍历打印
      │    ├─ /clear_memory → memory_manager._save({}) → 清空
      │    └─ /clear_history → conversation_history = [] → 清空
      │
      └─ 普通文本 → agent_loop(user_input, conversation_history, session_id)
           │
           ① todo_manager.tasks = {}  # 重置任务
           ② 正则提取 current_resume_path:
              match = re.search(r'(?:data/\S*/)?(resume\S*\.txt)', user_input)
              current_resume_path = f"data/{match.group(1)}" if match else "data/resume/resume.txt"
           ③ messages = [{role:"user", content: user_input + 系统注入（简历路径+日期）}]
           ④ while round_count <= MAX_ROUNDS(30):
              │
              ├─ micro_compact(messages) 按工具分级清理旧 tool_result
              ├─ [压缩检查] total_chars > 200000 且距上次压缩 > 5轮?
              │   └→ Yes: 保存 transcript → 调 API 生成摘要 → messages = [摘要+保留段]
              │
              ├─ client.messages.create(model, system=lead_prompt, messages, tools=ALL_TOOLS)
              │
              ├─ response.stop_reason != "tool_use"?
              │   └→ Yes: 打印文本块 → 写入对话记录文件 → break（退出循环）
              │
              ├─ 遍历 response.content 中 tool_use block:
              │   └→ call_tool(tool_name, tool_input) → 收集 results
              │
              ├─ [质检 hook] tool_name == "write_report"?
              │   └→ random() < QC_SAMPLE_RATE? → quality_check_report()
              │       ├→ passed: 打印通过
              │       └→ 未通过: 注入修复指令到 tool_result（含 read_file 要求+禁止列表）
              │
              ├─ messages.append({role:"user", content: results})
              │
              └─ round_count += 1 → 回到 while round_count <= MAX_ROUNDS
           ⑤ else: round_count > MAX_ROUNDS → 打印警告，退出循环
```

### 3.2 工具调用机制

```
LLM 返回 response (stop_reason="tool_use")
 │
 ▼
遍历 response.content
 │
 ├─ block.type == "text"    → 跳过（中间文本）
 ├─ block.type == "tool_use" → 进入调用流程
      │
      ├─ tool_name = block.name        # 如 "read_file"
      ├─ tool_input = block.input      # 如 {"file_path": "data/resume/resume.txt"}
      │
      ├─ 打印: [→ 调用工具: tool_name] 参数: {前30字符}
      │
      ├─ call_tool(tool_name, tool_input)
      │   │
      │   ├─ handler = TOOL_HANDLERS.get(tool_name)  # Dispatch Map 查找
      │   ├─ handler 存在?
      │   │   ├─ Yes → result = handler(**tool_input)  # 解参调用
      │   │   └─ No  → result = "错误: 未知工具"
      │   ├─ result is None? → "工具执行完成，无返回内容"
      │   └─ return str(result)
      │
      ├─ [质检 hook] tool_name == "write_report"?
      │   ├→ report_path = raw_tool_result.strip()
      │   ├→ 按 QC_SAMPLE_RATE 抽样
      │   ├→ quality_check_report(report_path, jd_path, resume_path)
      │   │   ├→ passed: 打印 [✅ 质检通过 | 综合分=xxx]
      │   │   └→ 未通过: tool_result += 修复指令（含问题详情+禁止列表）
      │   └→ retry_counts[report_path] += 1
      │
      ├─ 打印: [✓ tool_name] {前30字符}
      │
      └─ results.append({
            "type": "tool_result",
            "tool_use_id": block.id,    # 关联到原始 tool_use block
            "content": tool_result
         })
 │
 ▼
messages.append({role:"user", content: results})   # 回注给 LLM
```

### 3.3 write_report 工具（报告写入）

```
LLM 调用 write_report(jd_file_path, resume_file_path, content)
 │
 ▼
write_report(jd_file_path, resume_file_path, content)
 │
 ├→ real_path = resolve_report_path(jd_file_path, resume_file_path)
 │   ├→ jd_stem = Path(jd_file_path).stem          # 如 "jd1"
 │   ├→ resume_stem = Path(resume_file_path).stem   # 如 "resume"
 │   ├→ short_id = md5(f"{jd_stem}_{resume_stem}")[:5]  # 确定性哈希
 │   └→ return f"output/reports/{jd_stem}_{resume_stem}_{short_id}.md"
 │       # 如 "output/reports/jd1_resume_a3f2b.md"
 │
 └→ write_file(real_path, content)
     ├→ os.makedirs(dirname)
     └→ open(file_path, 'w').write(content)
```

**设计要点**：相同 jd + 简历 组合始终生成相同路径，覆盖写入，避免 UUID 导致的重复文件。

### 3.4 子代理并行

```
LLM 调用 spawn_subagents(tasks=[{task, context}, ...])
 │
 ▼
spawn_subagents_handler(tasks)
 │
 ├─ run_subagents_parallel(tasks)
 │   │
 │   ├─ ThreadPoolExecutor(max_workers=len(tasks))
 │   │
 │   ├─ 对每个 task 并行执行:
 │   │   └→ run_single_agent(task_dict)
 │   │       ├→ SubAgent(task, context).__init__()
 │   │       │   └→ 构建 sub_prompt（含任务描述+上下文+反幻觉约束）
 │   │       └→ sub_agent.run()
 │   │           ├→ messages = [{role:"user", content:"请开始执行任务"}]
 │   │           └→ while round_count < MAX_ROUNDS(10):
 │   │               ├→ client.messages.create(model, sub_prompt, messages, SUB_TOOLS)
 │   │               │   SUB_TOOLS = [read_file, load_skill]（不含 write_file）
 │   │               ├→ stop_reason != "tool_use"?
 │   │               │   └→ Yes: 提取 text blocks → return summary
 │   │               └→ 遍历 tool_use → _call_tool() → 回注 results
 │   │           ⚠️ MAX_ROUNDS 耗尽 → 返回最后一条 assistant 消息
 │   │
 │   └→ as_completed(future) → 收集所有 summary → return summaries
 │   ⚠️ 注意: as_completed 按完成顺序返回，非提交顺序
 │
 ├─ combined = "\n\n========================================\n\n".join(summaries)
 │
 └→ return combined（返回给 LLM）
```

### 3.5 上下文压缩（两级策略）

```
第一级: micro_compact(messages) — 每轮执行，按工具分级压缩
  工具分级规则 (TOOL_TIERS):
    immediate : write_report, write_file, memory_store, update_task_status, create_task
                → 执行完结论已持久化，立即替换为占位符
    counted   : read_file, load_skill
                → 内容有价值，引用超过 COUNTED_MAX_REFS(2) 次后压缩
    summarize : spawn_subagents
                → 内容很长，只保留尾部 SUMMARIZE_KEEP_LINES(20) 行结论
    recent    : 其他工具（默认策略）
                → 最近 KEEP_RECENT(3) 条保留，旧的替换为占位符

  占位符格式: "[Compacted: {tool_name} → {内容前60字符}]"

第二级: auto_compact(messages, client, model) — 条件触发
  触发条件:
    total_chars = sum(len(str(m)) for m in messages)
    total_chars > COMPACT_THRESHOLD(200000)  AND  (round_count - last_compact_round) > 5

  执行流程:
  ① 保存完整对话到 TRANSCRIPT_DIR(.transcripts/) 下的 JSONL 文件
     文件名: transcript_{timestamp}.jsonl
  ② 按消息对象切分（非字符截断）:
     keep_count = max(6, len(messages) // 3)   # 保留最后 1/3，最少 6 条
     to_summarize = messages[:-keep_count]      # 前 2/3 送去摘要
     to_keep = messages[-keep_count:]           # 后 1/3 保留原文
  ③ 调用 LLM 生成结构化摘要:
     client.messages.create(model, messages=[compact_prompt + summarize_text], max_tokens=2048)
  ④ 提取 response 中的 text block → summary
  ⑤ messages = [摘要消息] + to_keep
     摘要消息: "[以下是早期对话的结构化摘要，完整记录见：{transcript_path}]\n\n{summary}"
  ⑥ last_compact_round = round_count

压缩模板字段:
  【任务目标】当前用户要求做什么
  【已读取文件】所有已读取的文件路径
  【已完成步骤】已完成的操作
  【子代理结果】每个子代理的核心结论
  【已写入文件】写入的文件路径
  【下一步计划】还需要做什么
  【关键数据】重要数值、匹配度、结论
```

### 3.6 任务持久化（已暴露给 LLM）

```
create_task / update_task_status / get_all_tasks 已注册到 TOOL_HANDLERS，
LLM 可通过工具调用直接使用任务管理功能。

创建任务:
  todo_manager.create_task(description, depends_on)
   ├→ task_id = uuid.uuid4()[:8]
   ├→ Task(id, description, status=PENDING, depends_on)
   ├→ self.tasks[task_id] = task
   └→ _save_to_file() → json.dump → tasks/task_graph.json

更新状态:
  todo_manager.update_task_status(task_id, status)
   ├→ 校验 task_id 存在、status 有效
   ├→ self.tasks[task_id].status = TaskStatus(status)
   └→ _save_to_file()

查询任务:
  todo_manager.get_all_tasks()
   ├→ _load_from_file()  # 每次从磁盘重新加载
   └→ return [task.to_dict() for task in self.tasks.values()]
```

### 3.7 记忆系统

```
存入记忆:
  memory_manager.store(key, content)
   ├→ data = _load()                      # 读取 memory/knowledge.json
   ├→ data[key] = {content, timestamp}    # 写入/覆盖
   └→ _save(data)                         # json.dump 回写文件

检索记忆:
  memory_manager.retrieve(key)
   ├→ data = _load()
   └→ data.get(key)  # 存在返回 {content, timestamp}，不存在返回 None

列出所有记忆:
  memory_manager.retrieve_all()
   ├→ data = _load()
   └→ return [{key, content, timestamp} for each entry]

新鲜度检查:
  memory_manager.check_freshness(key, max_days=30)
   ├→ key 不存在? → return True (需要更新)
   ├→ timestamp 为空? → return True
   ├→ datetime.now() - timestamp > timedelta(days=max_days)?
   │   ├→ Yes → return True  (过期)
   │   └→ No  → return False (新鲜)
   └→ 工具层包装: return {key, needs_update: bool, max_days}
```

### 3.8 后台任务

```
提交任务:
  LLM 调用 run_background_task(task_description, task_id, jd_file_path, resume_file_path)
   → run_background_task_handler(...)
      │
      ├→ report_path = resolve_report_path(jd_file_path, resume_file_path)
      │   └→ md5 哈希确定性生成路径
      │
      ├→ 定义 _run_task() 闭包:
      │   ├→ background_tasks[task_id]["status"] = "running"
      │   ├→ 构建 context（文件路径提示 + 写文件指令）
      │   ├→ SubAgent(task_description, context).run() → result
      │   ├→ write_file(report_path, result)
      │   ├→ quality_check_report(report_path, jd_file_path, resume_file_path)
      │   ├→ 更新 background_tasks[task_id] = {status:"done", result, report_path}
      │   └→ todo_manager.update_task_status(task_id, "done")
      │
      ├→ thread = threading.Thread(target=_run_task, daemon=True)
      ├→ background_tasks[task_id] = {thread, status:"submitted", result:None}
      ├→ thread.start()
      └→ return "任务已提交到后台执行: {task_id}"

查询状态:
  LLM 调用 check_background_task(task_id)
   → check_background_task_handler(task_id)
      ├→ task_id 不存在? → return {"error": "任务不存在"}
      └→ return {task_id, status, result, report_path}

状态流转:
  submitted → running → done
                    └→ error
```

### 3.9 报告质检（Quality Check Hook）

```
触发时机: agent.py 检测到 tool_name == "write_report" 时
抽样率: QC_SAMPLE_RATE（默认 1.0，生产建议 0.3）

质检流程:
  ① report_path = raw_tool_result.strip()    # write_report 返回的实际路径
  ② random.random() < QC_SAMPLE_RATE?
     └→ No: 跳过质检
  ③ quality_check_report(report_path, jd_path, resume_path)
     │
     ├→ EvalInput(resume_text, jd_text, report_text)
     ├→ evaluate(sample) → EvalReport
     │   ├→ hallucination: 加权幻觉率（5类加权）
     │   ├→ coverage: 关键信息覆盖率（fully/mentioned/missing）
     │   └→ score_dev: 评分合理性（Agent vs Judge ±15分）
     │
     ├→ 通过条件:
     │   ├→ weighted_rate <= HALLUCINATION_THRESHOLD(0.35)
     │   └→ composite_score >= QUALITY_THRESHOLD(60)
     │
     └→ 保存 eval 结果到 output/evals/{报告名}_eval.json

质检未通过时的修复机制:
  ① retry_counts[report_path] += 1
  ② 超过 MAX_REPORT_RETRY(2) 次? → 保留当前报告，不再重试
  ③ 未超过 → tool_result 注入修复指令:
     - 要求先 read_file 读取简历原文（resume_path_for_qc）
     - 要求 read_file 读取当前报告原文
     - 列出具体问题（幻觉项/缺失项/评分偏差）
     - 要求以简历原文为唯一事实来源
     - 要求重新检查教育经历时间逻辑和证书/技能是否遗漏
     - 禁止列表: 不新增简历中不存在的信息/不保留已识别的幻觉/不自由扩写
  ④ LLM 按指令定点修复 → 调用 write_report 重新提交
  ⑤ 重新触发质检，循环最多 2 次
```

### 3.10 反幻觉约束系统（Anti-Hallucination Constraints）

```
多层级约束规则，降低报告幻觉率:

系统级约束 (lead_prompt.txt):
  ① 事实约束规则（最高优先级）:
     - 所有关于候选人的内容必须有简历原文依据或可直接推导
     - 禁止添加简历中不存在的项目、职责、技术栈、证书、分数
     - 禁止将模糊描述扩写为具体业务场景
     - 禁止使用"未提及"、"缺失"等描述，除非已完整读取简历全文

  ② 时间逻辑规则（判断在读状态时必须使用）:
     - current_date < 入学时间 → 状态 = 未入学（不得称为"在读"）
     - 入学时间 ≤ current_date ≤ 毕业时间 → 状态 = 在读
     - current_date > 毕业时间 → 状态 = 已毕业
     - 禁止将未来学历描述为"在读"

子代理级约束 (sub_agent.py):
  ① 描述技能时严格使用简历原文的程度词（掌握/熟悉/了解）
  ② 禁止升级为"精通"、"擅长"、"深度掌握"等更强表述
  ③ 判断"在读"状态时必须基于当前日期
  ④ 判断"是否缺失"前必须完整检查整个简历内容
  ⑤ 禁止在未确认全文的情况下生成"未提及"、"缺失"

修复级约束 (agent.py tool_result):
  质检未通过时，修复提示词要求:
  ① 所有修改必须以简历原文为唯一事实来源
  ② 禁止新增简历中不存在的信息
  ③ 必须重新检查教育经历时间逻辑
  ④ 必须重新检查证书/技能是否遗漏
  ⑤ 仅允许修改错误内容，不得自由扩写
```

### 3.11 对话记录持久化

```
每次对话结束时，将完整回复写入文件:

触发时机: response.stop_reason != "tool_use"（即最终回复时）
文件路径: output/final/{session_id}_对话记录.txt
session_id: 程序启动时生成，格式为 YYYYMMDD_HHMMSS，整个会话期间保持不变

文件格式:
  ==================================================
  【第 X 次对话】
  【用户输入】{用户输入内容}
  ==================================================
  {Agent 完整回复}

设计要点:
  - 使用追加模式（"a"），同一会话的所有对话追加到同一文件
  - session_id 在 main.py 中生成，传递给 agent_loop
  - 终端只显示前 200 字符，完整内容写入文件
```

### 3.10 评估框架（eval_framework.py）

```
独立于 Agent 主循环的质量评估工具，基于 LLM-as-Judge 模式。

评估三个核心指标:
  ① 幻觉率 (权重 40%)
     ├→ HALLUCINATION_PROMPT: 让 Judge 从报告中逐条提取声明，对照简历判断是否有依据
     ├→ 5 种幻觉类型: 凭空捏造(1.0) / 身份推断错误(1.0) / 程度词夸大(0.3) / 主观评价无据(0.2)
     ├→ 输出: 简单幻觉率 + 加权幻觉率
     └→ parse 失败 → evaluation_failed=True，不参与综合分计算

  ② 关键信息覆盖率 (权重 40%)
     ├→ COVERAGE_PROMPT: 让 Judge 从 JD 提取关键要求，判断报告覆盖深度
     ├→ 三级分类: fully_covered / mentioned / missing（仅 fully 计入覆盖率）
     └→ parse 失败 → evaluation_failed，综合分中权重重新分配

  ③ 评分合理性 (权重 20%)
     ├→ _extract_score: 从报告中正则提取分数（0-100）
     ├→ SCORE_REASONABLENESS_PROMPT: Judge 独立看 JD+简历打分，判断 Agent 分数是否合理
     └→ 判定标准: Agent 分数在 Judge 分数 ±15 分以内为合理

综合分计算:
  正常: (1-weighted_rate)×40 + coverage_rate×40 + reasonable×20
  覆盖率失败: (1-weighted_rate)×60 + reasonable×40
  幻觉检测失败: composite_score = -1（不可信）

单条评估:
  python eval_framework.py --resume data/resume/resume.txt --jd data/jd/jd1.txt --report output/reports/jd1_xxx.md

批量评估:
  python eval_framework.py --batch
  ├→ 扫描 output/reports/ 下所有 .md 文件
  ├→ 从文件名 {jd名}_{简历名}_{hash5}.md 解析来源
  ├→ 自动匹配 data/jd/*.txt 和 data/resume*.txt
  ├→ 逐一评估，保存到 output/evals/{名称}_eval.json
  └→ 打印汇总表（含各指标和平均综合分）
```

---

## 4. 已知问题和潜在 Bug

### 4.1 设计层面

| 问题 | 位置 | 说明 |
|------|------|------|
| run_background_task_handler 硬编码流程 | background_tasks.py | handler 内部固定了"用 SubAgent + 写文件"的执行路径，不可由 LLM 配置 |
| SubAgent 工具权限隔离（设计决策） | sub_agent.py `SUB_TOOLS` | 子代理仅含 read_file + load_skill，无写文件能力，写文件决策权归父代理，防止子代理失控写入 |

### 4.2 潜在 Bug

| 问题 | 位置 | 说明 |
|------|------|------|
| 子代理顺序不确定 | sub_agent.py `as_completed` | `as_completed` 按完成顺序返回，非提交顺序，导致 `summaries` 列表顺序与 `tasks` 不一致 |
| 全局单例 TodoManager 重置竞争 | agent.py + todo_manager.py | `todo_manager` 是模块级全局单例，`agent_loop` 直接操作 `.tasks = {}` 存在线程安全问题（后台任务线程可能同时读写） |
| 后台任务 thread 引用未清理 | background_tasks.py `background_tasks` | 字典持有 Thread 引用，任务完成后线程对象不会被 GC，长时间运行会积累 |
| background_tasks 无持久化 | background_tasks.py | 后台任务状态仅存在内存，进程重启后丢失，与 todo_manager 的持久化设计不一致 |
| compact_prompt 截取策略存在信息丢失风险 | context_compress.py | `summarize_text[:100000]` 截取末尾 100000 字符，早期对话内容可能被截断丢失，依赖 transcript 持久化兜底 |
| memory_check_freshness 返回值语义反转 | memory_tools.py | 返回 `needs_update: True` 表示"过期需要更新"，语义上容易与"数据新鲜"混淆 |
| write_file 路径分隔符处理 | file_tools.py | `file_path.replace("\\", "/")` 将反斜杠统一为正斜杠，但 `os.path.dirname` 在 Windows 上可能产生空字符串（如路径为纯文件名时），导致 `makedirs` 失败 |
| QC_SAMPLE_RATE 仍为 1.0 | quality_check.py | 测试值，生产环境应调回 0.3 |

---

## 5. 全局变量和单例对象

### 5.1 agent.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `MAX_ROUNDS` | `int` (30) | 主 Agent 最大对话轮次，防止无限循环 |
| `Model` | `str` | 模型 ID，从 `.env` 的 `MODEL_ID` 读取 |
| `lead_prompt` | `str` | 父 Agent 系统提示词，定义工具使用规则和工作流 |
| `SPAWN_TOOLS` | `list[dict]` | spawn_subagents 工具的 API 定义 |
| `TOOL_HANDLERS` | `Dict[str, Callable]` | 工具名→处理函数的 Dispatch Map，共 16 个条目 |
| `ALL_TOOLS` | `list[ToolParam]` | 合并后的完整工具定义列表，传给 Anthropic API |

### 5.2 sub_agent.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `Model` | `str` | 子代理模型 ID，同 agent.py，重复读取 .env |
| `MAX_ROUNDS` | `int` (10) | 子代理最大对话轮次，防止无限循环 |
| `SUB_TOOLS` | `list[dict]` | 子代理可用工具定义，仅含 read_file + load_skill |
| `TOOL_HANDLERS` | `Dict[str, Callable]` | 子代理工具分发表，仅含 2 个条目 |

### 5.3 tools/file_tools.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `KNOWN_PREFIXES` | `list[str]` | 路径纠错已知前缀列表，用于 resolve_path 自动补全 |
| `FILE_TOOLS` | `list[dict]` | 文件操作工具 API 定义（read_file, write_file, write_report, list_files） |

### 5.4 tools/todo_manager.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `todo_manager` | `TodoManager` | 全局任务管理器单例，持久化到 tasks/task_graph.json |
| `TODO_TOOLS` | `list[dict]` | 任务管理工具 API 定义（create_task, update_task_status, get_all_tasks） |

### 5.5 tools/skill_manager.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `skill_manager` | `SkillManager` | 全局技能管理器单例，从 skills/ 目录读取 .md 文件 |
| `SKILL_TOOLS` | `list[dict]` | 技能管理工具 API 定义（list_skills, load_skill） |

### 5.6 tools/memory_tools.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `memory_manager` | `MemoryManager` | 全局记忆管理器单例，持久化到 memory/knowledge.json |
| `MEMORY_TOOLS` | `list[dict]` | 记忆工具 API 定义（memory_store, memory_retrieve, memory_list, memory_check_freshness） |

### 5.7 tools/quality_check.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `MAX_REPORT_RETRY` | `int` (2) | 报告质检最大重试次数 |
| `QUALITY_THRESHOLD` | `int` (60) | 综合分通过阈值（满分 100） |
| `HALLUCINATION_THRESHOLD` | `float` (0.35) | 加权幻觉率通过阈值 |
| `QC_SAMPLE_RATE` | `float` (1.0) | 质检抽样率（测试值，生产建议 0.3） |

### 5.8 tools/context_compress.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `KEEP_RECENT` | `int` (3) | micro_compact recent 策略保留的最近 tool_result 数量 |
| `COMPACT_THRESHOLD` | `int` (200000) | auto_compact 触发阈值（字符数） |
| `TRANSCRIPT_DIR` | `Path` (".transcripts") | auto_compact 持久化对话记录的目录 |
| `TOOL_TIERS` | `Dict[str, str]` | 工具分级规则，决定 micro_compact 压缩策略 |
| `COUNTED_MAX_REFS` | `int` (2) | counted 类工具允许的最大保留次数 |
| `SUMMARIZE_KEEP_LINES` | `int` (20) | summarize 类工具保留的尾部行数 |

### 5.9 tools/background_tasks.py

| 名称 | 类型 | 说明 |
|------|------|------|
| `background_tasks` | `Dict[str, Dict]` | 后台任务运行时状态存储（内存态），key 为 task_id |
| `BACKGROUND_TOOLS` | `list[dict]` | run_background_task + check_background_task 工具定义 |
