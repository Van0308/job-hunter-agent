# Job Hunter Agent

一个从零实现的求职分析 Agent，不使用任何 Agent 框架。输入 JD 和简历，自动分析匹配度，生成报告，存入知识库。

## 技术亮点

- **手写 Agent 循环**：不依赖 LangChain 等框架，直接调用 Anthropic API 实现完整的 Agent 工具调用闭环
- **核心机制**：工具调用（Dispatch Map）、任务规划（TodoManager）、子代理并行、技能按需加载、上下文压缩、任务持久化、后台任务、跨会话记忆

## 项目结构

```
job-hunter-agent/
├── main.py                     # 入口文件，外层 while 循环接收用户输入
├── agent.py                    # 父 Agent 核心循环，工具注册与调度
├── sub_agent.py                # 子代理实现，支持并行执行
├── tools/
│   ├── __init__.py
│   ├── file_tools.py           # 文件读写工具（read_file, write_file, list_files）
│   ├── todo_manager.py         # 任务规划管理器，支持持久化
│   ├── skill_manager.py        # 技能按需加载管理器
│   └── memory_tools.py         # 跨会话知识库记忆系统
├── skills/
│   ├── jd_analysis.md          # JD 分析技能定义
│   └── resume_match.md         # 简历匹配技能定义
├── data/
│   ├── jd/                     # JD 文件目录
│   │   ├── jd1.txt
│   │   ├── jd2.txt
│   │   └── jd3.txt
│   └── resume.txt              # 候选人简历（LaTeX 格式）
├── memory/
│   └── knowledge.json          # 跨会话记忆存储
├── tasks/
│   └── task_graph.json         # 任务持久化存储
├── output/
│   └── reports/                # 生成的分析报告
└── .env                        # 环境变量配置
```

## 快速开始

### 环境要求

- Python 3.10+

### 安装依赖

```bash
pip install anthropic python-dotenv
```

### 配置环境变量

创建 `.env` 文件：

```
ANTHROPIC_BASE_URL=your_api_base_url
MODEL_ID=your_model_id
ANTHROPIC_API_KEY=your_api_key
```

### 运行

```bash
python main.py
```
单jd 分析
输入：根据data/jd/jd1.txt 分析data/resume/resume.txt
多jd 分析
输入：根据data/jd/jd1.txt 、data/jd/jd2.txt 、data/jd/jd3.txt 分析data/resume/resume.txt

输入 `quit` 或 `q` 退出。

## 核心架构

```
用户输入
   │
   ▼
┌─────────────────────────────────────┐
│           父 Agent (agent.py)       │
│  ┌─────────────────────────────┐    │
│  │  1. 记忆检查                │    │
│  │     memory_list → 命中?     │    │
│  │     ├─ 是 → 直接返回历史    │    │
│  │     └─ 否 → 继续分析        │    │
│  │  2. 任务拆解                │    │
│  │     create_task × N         │    │
│  │  3. 技能加载                │    │
│  │     load_skill              │    │
│  │  4. 子代理分发              │    │
│  │     spawn_subagents         │    │
│  └──────────────┬──────────────┘    │
└─────────────────┼───────────────────┘
                  │
    ┌─────────────┼─────────────┐
    ▼             ▼             ▼
┌────────┐  ┌────────┐  ┌────────┐
│子代理 1 │  │子代理 2 │  │子代理 3 │
│技能匹配 │  │项目相关 │  │差距建议 │
└────┬───┘  └────┬───┘  └────┬───┘
     └───────────┼───────────┘
                 ▼
    ┌────────────────────────┐
    │  汇总结果 → 生成报告   │
    │  write_file → 报告.md  │
    │  memory_store → 记忆库  │
    └────────────────────────┘
```

## 模块设计说明

### Agent 循环（agent.py）

核心的 `while True` 循环驱动整个系统。每次迭代调用 Claude API，检查响应中是否包含 `tool_use` 块，有则执行工具并将结果追加到 `messages`，无则退出循环。通过 `messages` 列表持续累积对话历史，实现多轮工具调用。上下文超过阈值时自动压缩，避免 token 溢出。

### TodoManager（tools/todo_manager.py）

将复杂任务拆解为可追踪的步骤，每个任务有状态（pending/in_progress/done）和依赖关系。每次操作后自动持久化到 JSON 文件，支持跨会话恢复。配合 rounds_since_todo 计数器，超过 3 轮未更新任务状态时自动提醒。

### SubAgent（sub_agent.py）

独立的子代理，拥有自己的 `messages` 列表和系统提示词，不共享父代理上下文。只有 FILE_TOOLS，没有 spawn 工具，防止无限递归。通过 `ThreadPoolExecutor` 实现多子代理并行执行，所有子代理完成后再汇总结果返回父代理。

### SkillManager（tools/skill_manager.py）

按需加载 `skills/` 目录下的技能文档。大模型在执行分析前先调用 `list_skills` 查看可用技能，再调用 `load_skill` 加载具体技能的 Prompt 模板。这样不需要把所有技能说明塞进 system_prompt，节省 token 并保持指令清晰。

### MemoryManager（tools/memory_tools.py）

基于 JSON 文件的跨会话记忆系统。每次完成 JD 分析后自动存入记忆，key 为 `公司名_岗位名`。下次遇到相同 JD 时，先检查记忆是否过期（默认 30 天），未过期则直接返回历史结果，避免重复分析。

### 上下文压缩（agent.py）

当 `messages` 总字符数超过阈值时，调用 Claude API 将历史对话压缩为结构化摘要（任务目标、已完成步骤、下一步计划、关键结果）。压缩后替换原 `messages`，保留最近的上下文。加入冷却机制，压缩后至少间隔 5 轮才再次触发，避免频繁压缩影响性能。

### 后台任务（agent.py）

通过 `threading.Thread` 将耗时任务（如多子代理并行分析）放到后台执行，立即返回提交确认。执行完成后自动写入报告文件并更新任务状态为 done。用户可通过 `check_background_task` 随时查询进度和报告路径。
