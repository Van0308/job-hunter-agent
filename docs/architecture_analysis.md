# Job Hunter Agent 架构与功能拆解报告

> 更新时间：2026-05-20

## 一、项目总览

基于 Anthropic Claude API 的求职分析 Agent，采用**父子 Agent 架构**，核心功能是分析 JD 与简历的匹配度并生成结构化评估报告。

代码规模：Python 代码 ~3580 行（含提示词和技能文档）

```
┌─────────────────────────────────────────────────────────────┐
│                      main.py (147行)                        │
│                    while 循环 + 斜杠命令                     │
└─────────────────────────────┬───────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────┐
│                    agent.py (430行)                          │
│              agent_loop() - 驱动 LLM → 工具调用 闭环          │
│              SessionContext 会话隔离                         │
│              TokenTracker 统一 token 统计                    │
│              session_handlers 闭包注入                       │
└──────────┬──────────────────────────────┬───────────────────┘
           │                              │
     ┌─────▼──────┐              ┌────────▼────────┐
     │ 单JD同步    │              │ 多JD同步         │
     │ while循环   │              │ orchestrator     │
     │ MAX_ROUNDS  │              │ .run() 等待完成  │
     │ =30         │              │                  │
     └─────┬──────┘              └────────┬────────┘
           │                              │
           │                    ┌─────────▼─────────┐
           │                    │ ThreadPoolExecutor │
           │                    │ SubAgent × N 并行  │
           │                    │ 随机延迟0~2s打散   │
           │                    │ 各自持有 TokenTracker│
           │                    └─────────┬─────────┘
           │                              │
        ┌──▼──────────────────────────────▼──┐
        │      qc_hook.py (171行)            │
        │   write_report_and_check()         │
        │   接收 tracker 写入 judge token     │
        └───────────────┬────────────────────┘
                        │
              ┌─────────▼─────────┐
              │ quality_check.py  │
              │ Semaphore(2) 限流 │
              │ 串行化 Judge 调用  │
              └─────────┬─────────┘
                        │
              ┌─────────▼─────────┐
              │ eval_framework.py │
              │ 指数退避+jitter   │
              │ worker_id 日志链  │
              └───────────────────┘

              ┌───────────────────┐
              │ token_tracker.py  │
              │ lead/worker/judge │
              │ 三角色 token 累加  │
              │ worker_details    │
              │ 按子代理分拆统计   │
              │ 线程安全 + 会话累加│
              └───────────────────┘
```

---

## 二、各模块职责

### 1. 入口层 - `main.py`（147行）

| 职责 | 实现 |
|------|------|
| 用户交互循环 | `while True` + `input()` |
| 斜杠命令分发 | `handle_command()` 函数 |
| 对话历史管理 | `conversation_history` 列表跨轮次传递 |
| 会话标识 | `session_id = datetime.now().strftime("%Y%m%d_%H%M%S")` |

支持的斜杠命令：`/read`、`/memory`、`/tasks`、`/skills`、`/clear_memory`、`/clear_output`、`/clear_history`、`/help`

---

### 2. 核心调度层 - `agent.py`（430行）

| 职责 | 实现 |
|------|------|
| Agent 主循环 | `agent_loop()` 函数，`while round_count <= MAX_ROUNDS(30)` |
| 工具分发 | Dispatch Map：静态 `TOOL_HANDLERS` + 会话级 `session_handlers`（闭包） |
| 多JD路由 | 代码级短路：`len(ctx.jd_paths) > 1` → 逐个检查缓存 → `orchestrator.run()` 只分析未缓存的 |
| 缓存短路 | 代码级：单JD + memory 命中 → 打印报告路径，直接返回（不调 LLM，不存 stats） |
| 质检 Hook | `write_report` 调用走 `qc_hook.write_report_and_check`，传入 tracker |
| Token 统计 | `TokenTracker` 统一收集 lead/worker/judge token，`_save_compress_stats` 打印 + 落盘 |

**SessionContext**：
```python
@dataclass
class SessionContext:
    session_id: str
    jd_paths: List[str] = field(default_factory=list)
    resume_path: str = "data/resume/resume.txt"
```

**session_handlers 构建**（agent_loop 内部）：
```python
session_handlers = {
    **TOOL_HANDLERS,                                # 静态工具（13个）
    "spawn_subagents": _make_spawn_handler(ctx, tracker), # 闭包捕获 ctx + tracker
}
```

**三级路由逻辑**（代码级，不依赖 LLM）：
```python
# 1. 单JD缓存命中
if len(ctx.jd_paths) == 1 and "强制重新分析" not in user_input:
    cached = memory_retrieve(memory_key)
    if cached → 打印报告路径，直接返回（不调 LLM，不存 stats）

# 2. 多JD路由
if len(ctx.jd_paths) > 1:
    # 逐个检查缓存，过滤已缓存的 JD
    uncached_jd_paths = []
    cached_summaries = []
    for jd_path in ctx.jd_paths:
        cached = memory_retrieve(memory_key)
        if cached → 加入 cached_summaries
        else → 加入 uncached_jd_paths

    if not uncached_jd_paths → 全部命中，打印路径直接返回
    else → orchestrator.run(uncached_jd_paths) 只分析未缓存的
    → 输出 缓存命中 + 新生成报告路径

# 3. 单JD同步（默认）
while round_count <= MAX_ROUNDS: ...
```

---

### 3. 子代理系统 - `sub_agent.py`（274行）

| 职责 | 实现 |
|------|------|
| 独立 LLM 循环 | `SubAgent` 类，独立 `messages` 和 `system_prompt` |
| 工具 | `read_file` + `write_report`（通过 qc_hook 质检） |
| 并行执行 | `run_subagents_parallel()` 使用 `ThreadPoolExecutor` |
| 任务完成控制 | `task_done` 标志：质检通过或重试耗尽时置 True，下一轮 break |
| QC 状态隔离 | 实例级 `must_check_paths` / `exhausted_paths` |
| 并发打散 | write_report 调用前 `time.sleep(random.uniform(0, 2))` 随机延迟 |
| Token 统计 | 实例级 `TokenTracker`，worker 角色记录 LLM 调用，judge 角色由 qc_hook 写入 |

**SubAgent 工具**：
```python
SUB_TOOLS = ["read_file", "write_report"]
```

**task_done 控制流**：
```
write_report → qc_hook.write_report_and_check()
  passed=True → task_done = True（质检通过或跳过）
  passed=False + result.startswith("output/") → task_done = True（重试耗尽）
  passed=False + fix_prompt → task_done 不变，LLM 下一轮自行修复
```

**预加载拦截**：子代理调用 read_file 时，如果路径是简历、JD 或 data/jd/ 下的文件，直接拦截返回已加载内容，避免重复读取。

**任务状态更新**：
```python
# run_single_agent 内部
todo_manager.update_task_status(task_obj.id, "in_progress")  # 启动时
# qc_hook._update_task 内部
todo_manager.update_task_status(task_id, "done/failed")       # 完成时
```

---

### 4. 调度器 - `orchestrator.py`（94行）

| 职责 | 实现 |
|------|------|
| 预读共享资源 | `__init__` 读取简历全文、JD全文和报告模板 |
| 构建任务上下文 | `build_tasks()` 将简历/模板/JD/当前日期 注入 context |
| 同步执行 | `run()` → `run_subagents_parallel()`，返回汇总结果 + merged_tracker |

**run 流程**：
```python
def run(self, raw_tasks):
    tasks = self.build_tasks(raw_tasks)
    for t in tasks:
        todo_manager.create_task(execution_mode="sync", ...)
    _, merged_tracker = run_subagents_parallel(tasks)
    # 汇总各 task 状态，构建文字总结
    return "\n".join(lines), merged_tracker
```

**build_tasks 注入内容**：
- 简历全文（禁止子代理再读）
- JD全文（禁止子代理再读）
- 报告模板（预加载）
- 当前日期（`current_date`，用于时间逻辑判断）
- 任务描述
- write_report 参数（jd_file_path、resume_file_path）

---

### 5. 质检统一入口 - `tools/qc_hook.py`（171行）

| 职责 | 实现 |
|------|------|
| 统一入口 | `write_report_and_check()` 供 lead agent 和 worker 共用 |
| 实例级状态 | 接收调用方的 `must_check_paths` / `exhausted_paths` 集合 |
| 抽样控制 | `QC_SAMPLE_RATE` 抽样 + `must_check` 强制检查 |
| 重试管理 | `retry_counts` 字典追踪每路径重试次数，`MAX_REPORT_RETRY=2` |
| 任务状态更新 | 通过 `_update_task()` 写入 TodoManager |
| 日志追踪 | `worker_id` 参数传递到 `quality_check_report` |
| Token 统计 | 接收 `tracker: TokenTracker`，质检后 `tracker.add_judge_raw()` 写入 judge token |

**返回值语义**：
```python
return (result, passed)
# passed=True  → 任务完成（质检通过或跳过），result 是报告路径
# passed=False → result 是修复提示（[待修复] 前缀，需重试）或报告路径（重试耗尽）
```

**修复提示词**：fix_prompt 包含 7 条修复规则，特别强调：
- 先补充覆盖不足的部分，再修复幻觉内容
- 修复幻觉时不得删除已有正确内容
- 覆盖率不足时不得删除已有的覆盖率段落

**三阶段流程**：
```
Phase 1: 检查 exhausted → 跳过质检，更新 task=failed
         检查 must_check + 抽样 → 不抽样则跳过
Phase 2: 质检 → quality_check_report()
Phase 3: 更新状态
         passed → 清除 must_check，写 memory，更新 task=done
         failed → 重试次数 < MAX → 构建修复提示，返回 fix_prompt
                → 重试次数 >= MAX → 标记 exhausted，返回报告路径
```

---

### 6. 评估框架 - `eval_framework.py`（770行）

| 职责 | 实现 |
|------|------|
| LLM-as-Judge 评估 | 使用 Claude 作为评估模型 |
| 合并评估 | `eval_hallucination_and_coverage` 一次调用同时输出幻觉率+覆盖率，Judge API 从 3 次降到 2 次 |
| 并行执行 | 合并调用与评分偏差调用通过 `ThreadPoolExecutor` 并行，质检延迟降 ~40% |
| 正则提取分数 | `_extract_score_by_regex` 替代 LLM 提取 Agent 分数，省 ~3000 token/次 |
| 综合分计算 | 加权公式：幻觉分×40% + 覆盖分×40% + 评分分×20%（任一评估失败则综合分=-1，不可信） |
| Judge 空响应重试 | 最多 4 次重试，指数退避 + jitter 防惊群 |
| 格式容错 | isinstance 过滤非 dict 元素，兼容 Judge 返回嵌套列表 |
| 日志追踪 | `worker_id` 参数贯穿所有 eval 函数和 `_call_judge` |

**幻觉类型权重**：
```python
HALLUCINATION_WEIGHTS = {
    "凭空捏造": 1.0, "身份推断错误": 1.0,
    "程度词夸大": 0.3, "主观评价无据": 0.2,
}
```

**质检阈值**（quality_check.py）：
- 综合分 = -1（幻觉/覆盖率任一评估失败）→ 不通过
- 综合分 < 60 → 不通过
- 幻觉率 > 35% → 不通过
- 评分提取失败 → is_reasonable=False，评分维度 0 分
- 评估异常 → 跳过质检（passed=True）

---

### 7. 文件操作工具 - `tools/file_tools.py`（251行）

| 职责 | 实现 |
|------|------|
| 文件读写 | `read_file()`、`write_file()` |
| 路径纠错 | `resolve_path()` 尝试补全已知前缀 |
| LaTeX 解析 | `parse_latex()` 提取 .tex 文件纯文本 |
| 报告路径生成 | `resolve_report_path()` 使用 md5 确定性命名 |

---

### 8. 上下文压缩 - `tools/context_compress.py`（250行）

| 职责 | 实现 |
|------|------|
| 逐轮压缩 (micro) | `micro_compact()` 按工具分级压缩 |
| 智能摘要 (auto) | `auto_compact()` LLM 摘要 + transcript 持久化 |
| 触发阈值 | `COMPACT_THRESHOLD = 30000` 字符 |

**四级压缩策略**：
```python
TOOL_TIERS = {
    "write_report":       "counted",    # 超过引用阈值后压缩（质检重试需保留3次）
    "write_file":         "immediate",  # 立即替换
    "read_file":          "counted",    # 保留最近2次
    "load_skill":         "counted",    # 保留最近2次
    "spawn_subagents":    "summarize",  # 只保留尾部20行结论
    "memory_store":       "immediate",
    "update_task_status": "immediate",
    "create_task":        "immediate",
}
# 未知工具默认 "recent"（保留最近3条）
```

**auto_compact 机制**：
- 按消息对象切分（前2/3摘要 + 后1/3保留），不按字符截断
- 最少保留 6 条消息
- 完整记录保存到 `.transcripts/transcript_{timestamp}.jsonl`

---

### 9. 跨会话记忆 - `tools/memory_tools.py`（228行）

| 职责 | 实现 |
|------|------|
| KV 存储 | `MemoryManager` 类，JSON 文件存储 |
| 新鲜度检查 | `check_freshness()` 30天过期策略 |
| 线程安全 | `threading.Lock` 保护 store/delete |

---

### 10. 任务规划管理 - `tools/todo_manager.py`（351行）

| 职责 | 实现 |
|------|------|
| 任务持久化 | JSON 文件 `tasks/task_graph.json` |
| 状态管理 | `TaskStatus` 枚举：pending → in_progress → done / failed |
| 线程安全 | 所有公共方法 `threading.Lock` 保护 |
| 文件关联 | `find_task_by_files(jd_path, resume_path)` 精确查找 |
| 重置 | `reset()` 方法：加锁清空 + 持久化 |

---

### 11. 报告质检 - `tools/quality_check.py`（135行）

| 职责 | 实现 |
|------|------|
| 质检阈值 | 综合分=-1（评估失败）/ 幻觉率 > 35% / 综合分 < 60 → 不通过 |
| 重试机制 | 最多重试 2 次（`MAX_REPORT_RETRY`） |
| 抽样率 | `QC_SAMPLE_RATE = 0.5`（50% 抽样） |
| 并发限制 | `threading.Semaphore(2)` 限制同时质检数，防止 Judge API 过载 |
| 日志追踪 | `worker_id` 参数贯穿 quality_check → evaluate → _call_judge |

---

## 三、核心设计模式

---

## 三、核心设计模式

### 1. Dispatch Map + 闭包注入
静态工具注册在模块级 `TOOL_HANDLERS`，需要会话上下文的工具通过 `_make_spawn_handler(ctx)` 闭包工厂创建，合并为 `session_handlers` 传入 `call_tool`。`call_tool` 优先使用 `session_handlers`，回退到 `TOOL_HANDLERS`。

### 2. SessionContext 会话隔离
`SessionContext` dataclass 在 `agent_loop` 内部创建，通过闭包和参数传递，消除模块级全局变量。支持多会话并行测试。

### 3. 多JD代码级路由
检测到多个 JD 时，代码直接调用 `orchestrator.run()` 同步等待所有子代理完成，不经过 LLM 决策。单JD 走正常 while 循环。缓存命中也是代码级短路。

### 4. 质检实例级隔离
`must_check_paths` / `exhausted_paths` 由调用方持有（SubAgent 实例级或 agent_loop 本地），`write_report_and_check` 接收参数，无模块级全局状态。

### 5. 确定性命名
报告路径使用 `md5(jd_stem + resume_stem)` 前5位，相同 JD+简历组合始终生成相同路径，覆盖写入。

### 6. task_done 控制流
子代理通过 `task_done` 标志控制终止时机，避免代码级重试循环。质检逻辑完全由 qc_hook 处理，子代理只关心 `passed` 和 `result`。

### 7. Semaphore 限流
`quality_check.py` 使用 `threading.Semaphore(2)` 限制同时执行质检的 Worker 数量。多个 SubAgent 并行写报告时，质检被串行化为最多 2 个并发，防止 Judge LLM API 被同时冲击导致空响应。

### 8. 指数退避 + jitter
`_call_judge` 在 Judge 响应为空或异常时进行重试（最多 4 次），等待时间 `2^attempt + random(0,1)` 秒。指数退避防止重试风暴，jitter 防止多个 Worker 同时重试（惊群效应）。

### 9. worker_id 日志链
`worker_id` 从 orchestrator → SubAgent → qc_hook → quality_check → evaluate → _call_judge 全链路传递，每个日志行前缀 `[Worker-{id}]` 可清晰追踪是哪个 JD 的质检流程。配合 `build_tasks` 中 `worker_id = jd_stem`（如 "jd3"），实现并行任务的可观测性。

### 10. 并发打散随机延迟
SubAgent 在调用 `write_report` 前随机等待 0~2 秒（`time.sleep(random.uniform(0, 2))`），打散多个 Worker 的质检触发时间点，降低 Semaphore 竞争和 Judge API 并发压力。

### 11. TokenTracker 统一统计
`token_tracker.py` 是 `dataclass`，内含 6 个计数器（lead/worker/judge 各 input/output）+ `worker_details` 按子代理分拆压缩统计 + 1 把 `threading.Lock`。角色划分：
- **lead**：`agent_loop` 里每轮 LLM 调用后 `tracker.add(response, "lead")`
- **worker**：SubAgent 每轮 LLM 调用后 `self.tracker.add(response, "worker")`
- **judge**：质检时 `qc_hook` 调用 `tracker.add_judge_raw(in, out)`，数据来源是 `eval_result["judge_token_input/output"]`

**压缩统计**：`add_compress_chars(worker_id, chars_before, chars_after)` 按 worker_id 分类记录压缩前后字符数。lead 用 `"lead"` 作为 worker_id，子代理不压缩（不调用此方法）。

**会话级累加**：`save()` 只写入 JSON，不读磁盘。`load_existing(session_id)` 在 `print_summary` 前读取旧 stats 并累加到当前 tracker，确保打印的是会话累计值。

**流转链路**：SubAgent.tracker → `run_subagents_parallel` merge → `orchestrator.run` 返回 → `agent_loop` merge 进 lead tracker → `_save_compress_stats` 打印 + 落盘。

---

## 四、关键数据流

### 单JD路径（同步）
```
用户输入 → agent_loop()
  ① 构建 SessionContext + session_handlers
  ② 缓存检查 → 命中则打印路径直接返回（不调 LLM，不存 stats）
  ③ while round_count <= 30:
     micro_compact → auto_compact → LLM API
     → tool_use? → call_tool() → 结果回注
     → write_report? → qc_hook 质检 → task_done 控制
     → 否则 break
  ④ tracker.print_summary() + tracker.save()
  ⑤ 返回对话历史
```

### 多JD路径（同步）
```
用户输入 → agent_loop()
  ① 构建 SessionContext + TokenTracker
  ② 逐个检查缓存 → 构建 uncached_jd_paths + cached_summaries
  ③ orchestrator.run(uncached_jd_paths)            # 只分析未缓存的
     → build_tasks(): 预读简历+JD+模板，注入 worker_id/current_date
     → 创建 TodoManager 任务
     → run_subagents_parallel()                     # 同步执行
       → SubAgent × N 并行
         → 各自持有 TokenTracker，worker 角色记录 LLM 调用
         → write_report 前随机延迟 0~2s
         → qc_hook 质检 → Semaphore(2) 限流
         → tracker.add_judge_raw() 写入 judge token
         → todo_manager 更新状态
     → 返回 (汇总文本, merged_tracker)
  ④ tracker.merge_worker(worker_tracker)            # 合并子代理 token
  ⑤ 输出缓存命中 + 新生成报告路径（不调 LLM 总结）
  ⑥ tracker.print_summary() + tracker.save()        # 打印并落盘 token 统计
```

---

## 五、模块依赖关系

```
main.py (147行)
  └── agent.py (430行) — agent_loop
        ├── SessionContext (dataclass)
        ├── TokenTracker (token_tracker.py, 288行)
        ├── orchestrator.py (94行) — Orchestrator
        │     ├── sub_agent.py (274行) — run_subagents_parallel
        │     │     └── SubAgent (独立 LLM 循环，持有 TokenTracker)
        │     │         └── tools/qc_hook.py (171行) — write_report_and_check
        │     └── tools/todo_manager.py (351行) — 任务状态管理
        ├── tools/file_tools.py (251行) — read_file, write_file, write_report, list_files
        ├── tools/skill_manager.py (133行) — list_skills, load_skill
        ├── tools/memory_tools.py (228行) — memory_store, memory_retrieve, ...
        ├── tools/context_compress.py (247行) — micro_compact, auto_compact
        └── tools/qc_hook.py (171行) — write_report_and_check（lead agent 路径）

eval_framework.py (770行)
  └── tools/quality_check.py (135行) — Semaphore(2) 限流，quality_check_report 调用 evaluate
```

---

## 六、工具清单（14个）

### Lead Agent 工具（13个静态 + 1个闭包）

| 工具名 | 模块 | 功能 | 权限 |
|--------|------|------|------|
| `read_file` | file_tools | 读取文件（含路径纠错、LaTeX 解析） | 父+子 |
| `write_file` | file_tools | 写入文件 | 仅父 |
| `write_report` | file_tools | 写入分析报告（经质检） | 父+子 |
| `list_files` | file_tools | 列出目录文件 | 仅父 |
| `list_skills` | skill_manager | 列出可用技能 | 仅父 |
| `load_skill` | skill_manager | 加载技能文档 | 仅父 |
| `spawn_subagents` | agent.py 闭包 | 派生子代理并行执行 | 仅父 |
| `memory_store` | memory_tools | 存入记忆 | 仅父 |
| `memory_retrieve` | memory_tools | 检索记忆 | 仅父 |
| `memory_list` | memory_tools | 列出所有记忆 | 仅父 |
| `memory_check_freshness` | memory_tools | 检查记忆新鲜度 | 仅父 |
| `create_task` | todo_manager | 创建任务 | 仅父 |
| `update_task_status` | todo_manager | 更新任务状态 | 仅父 |
| `get_all_tasks` | todo_manager | 获取所有任务 | 仅父 |

### SubAgent 工具（2个）

| 工具名 | 模块 | 功能 |
|--------|------|------|
| `read_file` | file_tools | 读取文件（预加载文件会被拦截） |
| `write_report` | file_tools | 写入分析报告（经 qc_hook 质检） |

---

## 七、文件结构

```
job-hunter-agent/
├── main.py                      # 入口文件（147行）
├── agent.py                     # 父 Agent 核心循环 + SessionContext（430行）
├── sub_agent.py                 # 子代理实现（274行）
├── orchestrator.py              # 调度器：预读资源 + 同步执行（94行）
├── eval_framework.py            # 评估框架：LLM-as-Judge（770行）
├── token_tracker.py             # 统一 token 统计容器 + worker_details（288行）
├── CLAUDE.md                    # 项目说明
├── tools/
│   ├── file_tools.py            # 文件读写 + LaTeX 解析（251行）
│   ├── skill_manager.py         # 技能管理（133行）
│   ├── memory_tools.py          # 跨会话记忆，线程安全（228行）
│   ├── todo_manager.py          # 任务管理，线程安全（351行）
│   ├── quality_check.py         # 报告质检 + Semaphore 限流（135行）
│   ├── qc_hook.py               # 质检统一入口，接收 TokenTracker（171行）
│   └── context_compress.py      # 上下文压缩（247行）
├── skills/                      # 技能文档
├── data/
│   ├── jd/                      # JD 文件（jd1.txt ~ jd6.txt）
│   ├── resume*.txt              # 简历文件（resume.txt + resume1~5.txt）
│   └── prompts/                 # 提示词文件
├── memory/                      # 跨会话记忆（knowledge.json）
├── tasks/                       # 任务图（task_graph.json）
├── output/
│   ├── reports/                 # 分析报告
│   ├── evals/                   # 质检输出
│   ├── final/                   # 对话记录
│   └── stats/                   # token 统计 + 压缩统计
└── .transcripts/                # auto_compact 完整对话记录（JSONL）
```

---

## 八、关键配置参数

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

---

## 九、已知问题

### 1. SubAgent fix_prompt 仅针对幻觉，不保护覆盖率
`_build_fix_prompt` 中的修复步骤只引导 LLM 修复幻觉内容。当质检因覆盖率不足而未通过时，SubAgent 修复幻觉可能反而删除覆盖率相关内容，导致修复后覆盖率更低。

### 2. 覆盖率普遍偏低（平均 71%）
报告对 JD 关键要求的覆盖不够完整，部分报告遗漏了软技能、实习时间等要求。这是 prompt 约束和报告模板的综合问题，需要在子代理 prompt 中强调覆盖率要求。

### 3. 评分偏差持续存在
Agent 自评平均比 Judge 低 14.8 分，整体偏保守。这是 LLM 评估风格差异，非 bug。

## 十、测试数据（25 个任务）

| 指标 | 值 |
|------|-----|
| 质检通过率 | 90.9%（10/11） |
| 平均幻觉率 | 7.9%（修复前 24.8%，↓68%） |
| 平均覆盖率 | 71.0% |
| 平均综合分 | 80.1 |
| 首次通过率 | 54.5%（6/11） |
| Judge token 占比 | 40.9% |
| 总 token 消耗 | 847,125 |
| 总耗时 | 683.3s |
