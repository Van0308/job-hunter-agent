# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

基于 Anthropic Claude API 的求职分析 Agent，分析 JD 与简历匹配度，生成结构化评估报告。采用父子 Agent 架构，支持并行分析、跨会话记忆、上下文压缩。

核心原则：**固定的行为用代码固定，不依赖 prompt 约束**。

## Architecture

### Core Components

```
main.py (147行)           入口层：while 循环 + 斜杠命令分发
  └─ agent.py (430行)     调度层：agent_loop 驱动 LLM ↔ 工具闭环
       ├─ 单 JD → while 循环同步执行
       ├─ 多 JD → orchestrator.run() 同步等待
       └─ 缓存命中 → 代码级短路直接返回
```

| 文件 | 行数 | 职责 |
|------|------|------|
| `main.py` | 147 | 入口，while 循环 + 斜杠命令 + 对话历史管理 |
| `agent.py` | 430 | Agent 核心循环，SessionContext + Dispatch Map + 闭包注入 + 质检 hook |
| `sub_agent.py` | 274 | 子代理：独立 LLM 循环，read_file + write_report 工具，task_done 控制终止 |
| `orchestrator.py` | 94 | 预读共享资源（简历、JD、模板），`run()` 同步执行并返回汇总 |
| `eval_framework.py` | 770 | LLM-as-Judge 评估：幻觉率+覆盖率合并调用 + 评分偏差并行执行，正则提取 Agent 分数，指数退避重试，worker_id 日志链 |
| `token_tracker.py` | 288 | 统一 token 统计容器：lead/worker/judge 三角色累加 + worker_details 按子代理分拆，线程安全，会话级累加 |

### Tools System

| 文件 | 行数 | 职责 |
|------|------|------|
| `tools/file_tools.py` | 251 | 文件读写、路径纠错、LaTeX 解析、md5 确定性报告路径 |
| `tools/skill_manager.py` | 133 | 技能文档加载器，skills/ 目录 .md 文件 |
| `tools/memory_tools.py` | 228 | 跨会话记忆 KV 存储，30天过期，线程安全 |
| `tools/todo_manager.py` | 351 | 任务持久化（tasks/task_graph.json），所有公共方法线程安全 |
| `tools/quality_check.py` | 135 | 报告质检：封装 eval_framework，Semaphore(2) 限流，50% 抽样，worker_id 日志链 |
| `tools/qc_hook.py` | 171 | 质检统一入口，lead agent 和 worker 共用，实例级状态隔离，接收 TokenTracker |
| `tools/context_compress.py` | 247 | micro_compact（逐轮分级清理）+ auto_compact（LLM 摘要 + transcript） |

### Skills System
- `skills/jd_analysis.md`: JD 分析技能模板（基本信息、技能、方向、关键词、隐含要求）
- `skills/resume_match.md`: 简历匹配技能模板（对比简历与 JD 输出匹配报告）
- `skills/report_template.md`: 报告格式模板（定义分析报告的章节结构）

### Data Structure
- `data/jd/`: JD 文件（jd1.txt ~ jd6.txt）
- `data/resume/`: 候选人简历（resume.txt, resume1.txt ~ resume6.txt）
- `data/prompts/`: 提示词文件（lead_prompt.txt, compact_prompt.txt）
- `memory/knowledge.json`: 跨会话记忆存储（JSON KV）
- `tasks/task_graph.json`: 任务图持久化
- `output/reports/`: 分析报告（格式：{jd}_{resume}_{md5前5位}.md）
- `output/evals/`: 质检输出的 JSON 评估结果
- `output/final/`: 对话记录（格式：{session_id}_对话记录.txt）
- `output/stats/`: token 统计 + 压缩统计（格式：{session_id}_tokens.json）
- `.transcripts/`: auto_compact 完整对话记录（JSONL）

## Key Design Decisions

### Dispatch Map + 闭包注入
静态工具注册在模块级 `TOOL_HANDLERS`（13个），需要会话上下文的 `spawn_subagents` 在 `agent_loop` 内通过 `_make_spawn_handler(ctx, tracker)` 闭包工厂创建，合并为 `session_handlers`。`call_tool()` 优先使用 `session_handlers`，回退到 `TOOL_HANDLERS`。

### SessionContext 会话隔离
`SessionContext` dataclass（session_id、jd_paths、resume_path）在 `agent_loop` 内部创建，替代模块级全局变量。所有会话状态通过 context 传递，支持多会话并行。

### 多 JD 代码级路由
不依赖 LLM 决策：`len(ctx.jd_paths) > 1` → 直接调用 `orchestrator.run()` 同步等待所有子代理完成，再由 Lead Agent 汇总结果。单 JD 走正常 while 循环同步执行。缓存命中也是代码级短路。

### SubAgent 工具权限隔离
子代理仅拥有 read_file + write_report 两个工具。write_report 通过 `qc_hook.write_report_and_check` 统一质检。质检结果（passed/fix_prompt/forced_stop）由 `task_done` 标志控制子代理终止。子代理 prompt 约束禁止重复读取预加载文件。

### 质检实例级隔离（qc_hook.py）
`write_report_and_check` 接收调用方持有的 `must_check_paths` 和 `exhausted_paths` 集合。SubAgent 实例持有自己的集合（实例属性），Lead Agent 在 `agent_loop` 内创建本地集合。无模块级全局状态，避免后台线程与新一轮对话的竞态。

**返回值语义**：
```
passed=True  → 任务完成（质检通过或跳过），result 是报告路径
passed=False → result 是修复提示（需重试，带 [待修复] 前缀）或报告路径（重试耗尽）
```

**修复提示词约束**：fix_prompt 包含 7 条修复规则，特别强调：
- 先补充覆盖不足的部分，再修复幻觉内容
- 修复幻觉时不得删除已有正确内容
- 覆盖率不足时不得删除已有的覆盖率段落

### 两级上下文压缩
- **micro_compact**: 每轮执行，按工具分级压缩（immediate/counted/summarize/recent 四级策略）
- **auto_compact**: 条件触发（total_chars > 30000 且距上次 > 5轮），前2/3摘要 + 后1/3保留，完整记录保存到 .transcripts/

### 评估框架优化
- **合并 Judge 调用**：`eval_hallucination_and_coverage` 一次调用同时输出幻觉率和覆盖率，Judge API 从 3 次降到 2 次
- **Judge 并行化**：合并调用与评分偏差调用通过 `ThreadPoolExecutor` 并行执行，质检延迟降 ~40%
- **正则提取分数**：`_extract_score_by_regex` 替代 LLM 提取 Agent 分数，省 ~3000 token/次
- **JSON 解析容错**：`_build_hallucination` / `_build_coverage` 过滤非 dict 元素，防止 Judge 返回嵌套列表崩溃

### 确定性报告路径
`resolve_report_path` 使用 `md5(jd_stem + resume_stem)[:5]` 作为文件名后缀，相同 JD+简历组合始终生成相同路径，覆盖写入。

### 反幻觉约束（多层级）
- **系统级**（lead_prompt.txt）：事实约束规则 + 时间逻辑规则（判断"在读"必须基于当前日期）
- **子代理级**（sub_agent.py sub_prompt）：禁止升级程度词 + 禁止推断未写明内容 + 时序判断规则 + 禁止重复读取预加载文件

### TodoManager 线程安全
所有公共方法（create_task, update_task_status, update_task_result, find_task_by_files, get_task, get_all_tasks, reset）使用 `threading.Lock` 保护。内部方法 `_save_to_file_unlocked` 在锁内调用避免死锁。

### MemoryManager 线程安全
`store` 和 `delete` 方法使用 `threading.Lock` 保护读-改-写序列。

### Semaphore 限流（quality_check.py）
`threading.Semaphore(2)` 限制同时执行质检的 Worker 数量。多个 SubAgent 并行写报告时，质检被串行化为最多 2 个并发，防止 Judge LLM API 被同时冲击导致空响应。

### 指数退避 + jitter（eval_framework.py）
`_call_judge` 在 Judge 响应为空或异常时进行重试（最多 4 次），等待时间 `2^attempt + random(0,1)` 秒。指数退避防止重试风暴，jitter 防止多个 Worker 同时重试（惊群效应）。

### worker_id 日志链
`worker_id` 从 orchestrator → SubAgent → qc_hook → quality_check → evaluate → _call_judge 全链路传递。orchestrator 的 `build_tasks` 将 `worker_id = jd_stem`（如 "jd3"）注入任务上下文，每个日志行前缀 `[Worker-{id}]` 可清晰追踪并行任务的质检流程。

### 并发打散随机延迟（sub_agent.py）
SubAgent 在调用 `write_report` 前随机等待 0~2 秒（`time.sleep(random.uniform(0, 2))`），打散多个 Worker 的质检触发时间点，降低 Semaphore 竞争和 Judge API 并发压力。

### TokenTracker 统一统计
`token_tracker.py` 是 `dataclass`，内含 6 个计数器（lead/worker/judge 各 input/output）+ `worker_details` 按子代理分拆压缩统计 + 1 把 `threading.Lock`。角色划分：
- **lead**：`agent_loop` 里每轮 LLM 调用后 `tracker.add(response, "lead")`
- **worker**：SubAgent 每轮 LLM 调用后 `self.tracker.add(response, "worker")`
- **judge**：质检时 `qc_hook` 调用 `tracker.add_judge_raw(in, out)`，数据来源是 `eval_result["judge_token_input/output"]`

**压缩统计**：`add_compress_chars(worker_id, chars_before, chars_after)` 按 worker_id 分类记录压缩前后字符数。lead 用 `"lead"` 作为 worker_id，子代理不压缩（不调用此方法）。

**会话级累加**：`save()` 只写入 JSON，不读磁盘。`load_existing(session_id)` 在 `print_summary` 前读取旧 stats 并累加到当前 tracker，确保打印的是会话累计值。

**流转链路**：SubAgent.tracker → `run_subagents_parallel` merge → `orchestrator.run` 返回 → `agent_loop` merge 进 lead tracker → `_save_compress_stats` 打印 + 落盘。

## 工具清单（14个）

### Lead Agent 工具（13个静态 + 1个闭包）
| 工具名 | 模块 | 功能 |
|--------|------|------|
| `read_file` | file_tools | 读取文件（含路径纠错、LaTeX 解析） |
| `write_file` | file_tools | 写入文件 |
| `write_report` | file_tools | 写入分析报告（经 qc_hook 质检） |
| `list_files` | file_tools | 列出目录文件 |
| `list_skills` | skill_manager | 列出可用技能 |
| `load_skill` | skill_manager | 加载技能文档 |
| `spawn_subagents` | agent.py 闭包 | 派生子代理并行执行（捕获 SessionContext） |
| `memory_store` | memory_tools | 存入记忆 |
| `memory_retrieve` | memory_tools | 检索记忆 |
| `memory_list` | memory_tools | 列出所有记忆 |
| `memory_check_freshness` | memory_tools | 检查记忆新鲜度 |
| `create_task` | todo_manager | 创建任务 |
| `update_task_status` | todo_manager | 更新任务状态 |
| `get_all_tasks` | todo_manager | 获取所有任务 |

### SubAgent 工具（2个）
| 工具名 | 模块 | 功能 |
|--------|------|------|
| `read_file` | file_tools | 读取文件（预加载文件会被拦截） |
| `write_report` | file_tools | 写入分析报告（经 qc_hook 质检） |

## Agent 循环流程

```
用户输入 → main.py 计时开始
  → agent_loop()
  ① 重置 TodoManager，提取 current_resume_path，构建 SessionContext
  ② 创建 TokenTracker，构建 session_handlers（静态工具 + spawn 闭包）
  ③ 路由判断（代码级，不依赖 LLM）：
     - 单 JD + 缓存命中 → 打印报告路径，直接返回（不调 LLM，不存 stats）
     - 多 JD → 逐个检查缓存，过滤已缓存 JD
       - 全部命中 → 打印所有报告路径，直接返回
       - 部分命中 → orchestrator.run() 只分析未缓存的 JD
       - 无命中 → orchestrator.run() 分析全部
     - 单 JD（未命中缓存）→ 进入 while 循环同步执行
  ④ while round_count <= 30:
     micro_compact → auto_compact 条件检查 → LLM API 调用
     → stop_reason == "tool_use"? → call_tool(session_handlers) → 结果回注
     → write_report? → qc_hook 质检 → task_done 控制终止
     → 否则 break 输出文本
  ⑤ tracker.print_summary() + tracker.save() 打印并落盘 token 统计
  ⑥ 返回更新后的对话历史
  → main.py 计时结束，打印 ⏱️ 本次耗时
```

### 多 JD 并行流程
```
agent_loop() 检测到多 JD
  → 逐个检查缓存，构建 uncached_jd_paths + cached_summaries
  → orchestrator.run(uncached_jd_paths)                 # 只分析未缓存的
    → build_tasks(): 预读简历全文 + JD全文 + 报告模板 + worker_id + 当前日期，注入 context
    → todo_manager.create_task() 每个 JD 一条任务
    → run_subagents_parallel()                           # 同步执行
      → ThreadPoolExecutor SubAgent × N 并行
        → write_report 前随机延迟 0~2s（打散并发）
        → qc_hook 质检 → Semaphore(2) 限流
        → _call_judge 指数退避重试（最多4次）
        → todo_manager 更新状态（pending → in_progress → done/failed）
    → 返回 (汇总文本, merged_tracker)
  → tracker.merge_worker(worker_tracker)                 # 合并子代理 token
  → 输出缓存命中 + 新生成报告路径（不调 LLM 总结）
  → tracker.print_summary() + tracker.save()             # 打印并落盘 token 统计
```

## Development Commands

```bash
python main.py                    # 启动 Agent
python eval_framework.py --batch  # 批量评估所有报告
```

### 斜杠命令
- `/read <path>` - 读取文件
- `/memory` - 列出所有记忆
- `/tasks` - 查看任务列表
- `/skills` - 列出可用技能
- `/clear_memory` - 清空记忆
- `/clear_output` - 清空所有产出（报告/评估/统计/对话记录/记忆/任务）
- `/clear_history` - 清空对话历史
- `/help` - 显示帮助

## 关键配置参数

| 参数 | 值 | 说明 |
|------|-----|------|
| `MAX_ROUNDS`（agent.py） | 30 | 主 Agent 最大轮次 |
| `MAX_ROUNDS`（sub_agent.py） | 10 | 子代理最大轮次 |
| `COMPACT_THRESHOLD` | 30000 | auto_compact 触发阈值（字符数） |
| `QC_SAMPLE_RATE` | 0.5 | 质检抽样率（50% 抽样） |
| `MAX_REPORT_RETRY` | 2 | 报告最大重试次数 |
| `QUALITY_THRESHOLD` | 60 | 质检综合分阈值 |
| `HALLUCINATION_THRESHOLD` | 0.35 | 幻觉率阈值 |
| Memory 过期时间 | 30 天 | 记忆新鲜度检查 |

## 测试数据（25 个任务）

| 指标 | 值 |
|------|-----|
| 质检通过率 | 90.9%（10/11） |
| 平均幻觉率 | 7.9%（修复前 24.8%，↓68%） |
| 平均覆盖率 | 71.0% |
| 平均综合分 | 80.1 |
| 首次通过率 | 54.5%（6/11） |
| Judge token 占比 | 40.9% |

## Input/Output Format
始终使用简体中文回复，代码注释也使用中文。
