"""Agent 核心模块 - 实现基础循环"""
import os
import re
import anthropic
from typing import Optional, Dict, Any, List, Callable
from anthropic.types import ToolParam

from tools.file_tools import FILE_TOOLS, read_file, write_file, list_files, write_report
from tools.todo_manager import todo_manager, TODO_TOOLS, create_task, update_task_status, get_all_tasks
from tools.skill_manager import SKILL_TOOLS, list_skills, load_skill
from tools.memory_tools import MEMORY_TOOLS, memory_store, memory_retrieve, memory_list, memory_check_freshness
from orchestrator import Orchestrator
from tools.qc_hook import write_report_and_check
from tools.context_compress import micro_compact, auto_compact, COMPACT_THRESHOLD, TRANSCRIPT_DIR
from token_tracker import TokenTracker   # ← 新增

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(override=True)

MAX_ROUNDS = 30


@dataclass
class SessionContext:
    """会话上下文，隔离模块级全局状态"""
    session_id: str
    jd_paths: List[str] = field(default_factory=list)
    resume_path: str = "data/resume/resume.txt"


def _save_final_text(text: str, session_id: str, round_count: int, user_input: str):
    """将最终回复写入对话记录文件"""
    final_dir = Path("output/final")
    final_dir.mkdir(parents=True, exist_ok=True)
    final_path = final_dir / f"{session_id}_对话记录.txt"
    with open(final_path, "a", encoding="utf-8") as f:
        f.write(f"\n{'='*50}\n")
        f.write(f"【第 {round_count} 次对话】\n")
        f.write(f"【用户输入】{user_input}\n")
        f.write(f"{'='*50}\n")
        f.write(text)
        f.write("\n")
    print(f"\n[💾 完整回复已保存至: {final_path}]")


Model = os.environ['MODEL_ID']


def load_prompt(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


lead_prompt = load_prompt("data/prompts/lead_prompt.txt")


# SPAWN_TOOLS 工具定义
SPAWN_TOOLS = [
    {
        "name": "spawn_subagents",
        "description": "派生多个子代理并行执行任务，返回各子代理的分析结果",
        "input_schema": {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "description": "子代理任务列表",
                    "items": {
                        "type": "object",
                        "properties": {
                            "task": {"type": "string", "description": "任务描述"},
                            "context": {"type": "string", "description": "上下文内容"},
                            "jd_path": {"type": "string", "description": "JD 文件路径"},
                            "resume_path": {"type": "string", "description": "简历文件路径"},
                        },
                        "required": ["task", "context"]
                    }
                }
            },
            "required": ["tasks"]
        }
    }
]


def _make_spawn_handler(ctx: SessionContext, tracker: TokenTracker):
    """
    创建闭包，捕获当前会话的 SessionContext 和 TokenTracker。
    spawn_subagents 工具调用时执行，同步等待所有子agent完成后合并token。
    """
    def handler(tasks: list) -> str:
        orchestrator = Orchestrator(ctx.resume_path)
        # ── 改动：orchestrator.run 返回 TokenTracker，不再是裸字典 ──
        result_text, worker_tracker = orchestrator.run(tasks)
        tracker.merge_worker(worker_tracker)
        return result_text
    return handler


def get_anthropic_client() -> anthropic.Anthropic:
    base_url = os.getenv("ANTHROPIC_BASE_URL")
    return anthropic.Anthropic(base_url=base_url)


# 工具处理器映射表 (Dispatch Map) — 静态工具
TOOL_HANDLERS: Dict[str, Callable] = {
    "read_file": read_file,
    "write_file": write_file,
    "write_report": write_report,
    "list_files": list_files,
    "list_skills": list_skills,
    "load_skill": load_skill,
    "memory_store": memory_store,
    "memory_retrieve": memory_retrieve,
    "memory_list": memory_list,
    "memory_check_freshness": memory_check_freshness,
    "create_task": create_task,
    "update_task_status": update_task_status,
    "get_all_tasks": get_all_tasks,
}

# 合并所有工具定义
ALL_TOOLS: List[ToolParam] = FILE_TOOLS + SKILL_TOOLS + SPAWN_TOOLS + MEMORY_TOOLS + TODO_TOOLS  # type: ignore


def _save_compress_stats(compress_stats: dict, tracker: TokenTracker, session_id: str) -> None:
    """
    将压缩统计 + token 统计一起写入文件并打印。
    compress_stats 包含 auto_compact 的节省数据，通过 extra 合并写入。
    """
    # 累加本次会话之前运行的统计，确保打印的是累计值
    tracker.load_existing(session_id)
    tracker.print_summary()
    # 调试：打印 compress_stats 内容，确认 auto_compact 数据是否在内
    print(f"[🔧 compress_stats 内容: {compress_stats}]")
    saved_path = tracker.save(session_id, extra=compress_stats)
    print(f"[💾 统计已保存: {saved_path}]")


def call_tool(tool_name: str, tool_input: Dict[str, Any],
              session_handlers: Optional[Dict[str, Callable]] = None) -> str:
    """调用工具函数（Dispatch Map 风格）"""
    try:
        handlers = session_handlers or TOOL_HANDLERS
        handler = handlers.get(tool_name)
        if handler:
            result = handler(**tool_input)
            if result is None:
                return f"工具 {tool_name} 执行完成，无返回内容"
            return str(result)
        else:
            return f"错误: 未知工具 {tool_name}"
    except Exception as e:
        return f"工具执行错误: {e}"


def agent_loop(user_input: str, history: list = None, session_id: Optional[str] = None) -> list:
    """
    Agent 循环 - 处理用户输入并调用 API。

    Returns:
        更新后的完整对话历史
    """
    if history is None:
        history = []

    if session_id is None:
        session_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    todo_manager.reset()

    retry_counts: dict = {}
    qc_must_check: set = set()
    qc_exhausted: set = set()

    resume_match = re.search(r'(?:data/resume/)?(resume\S*\.txt)', user_input)
    current_resume_path = f"data/resume/{resume_match.group(1)}" if resume_match else "data/resume/resume.txt"

    jd_matches = re.findall(r'(?:data/jd/)?(jd\S*\.txt)', user_input)
    ctx = SessionContext(
        session_id=session_id,
        jd_paths=[f"data/jd/{m}" if not m.startswith("data/") else m for m in jd_matches],
        resume_path=current_resume_path,
    )

    current_date = datetime.now().strftime("%Y-%m-%d")

    # ── 改动：TokenTracker 替代 compress_stats 里的 token 字段 ──
    tracker = TokenTracker()

    # compress_stats 仅用于 micro_compact 写入 micro_chars_saved，由 sync_compress_stats 同步到 tracker
    compress_stats = {}

    # 会话级工具处理器（闭包捕获 tracker）
    session_handlers: Dict[str, Callable] = {
        **TOOL_HANDLERS,
        "spawn_subagents": _make_spawn_handler(ctx, tracker),
    }

    messages: List[Dict[str, Any]] = []

    try:
        client = get_anthropic_client()
        system_prompt = lead_prompt.replace("{current_date}", current_date)

        messages = history + [
            {
                "role": "user",
                "content": (
                    f"{user_input}\n\n"
                    f"[系统注入] 当前简历文件：{current_resume_path}\n"
                    f"[系统注入] 当前日期：{current_date}"
                )
            }
        ]

        # ── 缓存命中短路 ──
        if len(ctx.jd_paths) == 1 and "强制重新分析" not in user_input:
            jd_stem = Path(ctx.jd_paths[0]).stem
            resume_stem = Path(current_resume_path).stem
            memory_key = f"{jd_stem}_{resume_stem}"
            cached = memory_retrieve(memory_key)

            if cached and "error" not in cached:
                try:
                    cached_data = json.loads(cached["content"])
                    report_path = cached_data.get("report_path", f"output/reports/{memory_key}_*.md")
                except Exception:
                    report_path = f"output/reports/ 目录，文件名含 {memory_key}"

                created_at = cached.get("timestamp", "未知")
                try:
                    delta = (datetime.now() - datetime.fromisoformat(created_at)).days
                    age_str = f"距今 {delta} 天"
                except Exception:
                    age_str = ""

                summary = (
                    f"该 JD + 简历组合已有分析记录。\n"
                    f"记录创建时间：{created_at}，{age_str}。\n"
                    f"报告路径：{report_path}\n"
                    f'如需重新分析，请说"强制重新分析"。'
                )
                print(f"\n[📦 缓存命中，直接返回]")
                print(f"  {summary}")
                return messages
            else:
                print(f"\n[🔍 缓存查询: {memory_key} → 未命中]")

        # ── 多JD路由：同步等待所有子agent完成 ──
        if len(ctx.jd_paths) > 1:
            # 先逐个检查缓存，过滤掉已有结果的 JD
            uncached_jd_paths = []
            cached_summaries = []
            for jd_path in ctx.jd_paths:
                jd_stem = Path(jd_path).stem
                resume_stem = Path(current_resume_path).stem
                memory_key = f"{jd_stem}_{resume_stem}"
                cached = memory_retrieve(memory_key)
                if cached and "error" not in cached and "强制重新分析" not in user_input:
                    try:
                        cached_data = json.loads(cached["content"])
                        report_path = cached_data.get("report_path", "?")
                    except Exception:
                        report_path = "?"
                    cached_summaries.append(f"- {jd_path} → 缓存命中，报告路径：{report_path}")
                    print(f"\n[📦 缓存命中，跳过分析: {jd_path}]")
                else:
                    uncached_jd_paths.append(jd_path)
                    print(f"\n[🔍 缓存查询: {memory_key} → 未命中]")

            if not uncached_jd_paths:
                # 全部命中缓存 — 直接输出报告路径，不调LLM
                print(f"\n[📦 全部缓存命中，共 {len(cached_summaries)} 个]")
                for line in cached_summaries:
                    print(f"  {line}")
                print('如需重新分析，请说"强制重新分析"。')
                return messages

            jd_count = len(uncached_jd_paths)
            skip_count = len(ctx.jd_paths) - jd_count
            print(f"\n[📋 检测到 {jd_count} 个 JD 需要分析"
                  f"（{skip_count} 个已缓存跳过），启动并行分析（同步等待）]")

            raw_tasks = [
                {
                    "task": f"分析 {jd_path} 与简历 {current_resume_path} 的匹配度，生成完整分析报告",
                    "jd_path": jd_path,
                    "resume_path": current_resume_path,
                }
                for jd_path in uncached_jd_paths
            ]

            orchestrator = Orchestrator(current_resume_path)
            # ── 改动：同步 run，等所有子agent完成，token 合并进 tracker ──
            result_text, worker_tracker = orchestrator.run(raw_tasks)
            tracker.merge_worker(worker_tracker)

            # 直接输出报告路径，不调LLM总结
            new_report_paths = re.findall(r'output/reports/[^\s\n]+\.md', result_text)
            print(f"\n[📋 分析完成] 共 {skip_count} 个缓存 + {jd_count} 个新分析")
            if cached_summaries:
                print("  缓存命中：")
                for line in cached_summaries:
                    print(f"    {line}")
            if new_report_paths:
                print("  新生成报告：")
                for p in new_report_paths:
                    print(f"    output/reports/{Path(p).name}")
            else:
                print(f"  新分析结果已写入 output/reports/ 目录")
            # 多JD路径：compress_stats 始终为空（orchestrator 内部不调 micro/auto_compact）
            # save() 自动从旧文件累加/ carry-forward 累计型字段
            tracker.load_existing(session_id)
            tracker.print_summary()
            saved_path = tracker.save(session_id)
            print(f"[💾 统计已保存: {saved_path}]")
            return messages

        # ── 单JD / 普通对话：主agent自己执行的标准循环 ──
        round_count = 1
        last_compact_round = -5

        while round_count <= MAX_ROUNDS:
            chars_before = sum(len(str(m)) for m in messages)

            micro_compact(messages, compress_stats)
            chars_after = sum(len(str(m)) for m in messages)
            tracker.add_compress_chars("lead", chars_before, chars_after)

            if chars_after > COMPACT_THRESHOLD and (round_count - last_compact_round) > 5:
                print(f"\n[⚡ 当前上下文为: {chars_after} 字符 → 开始进行压缩 ⚡]")
                messages[:] = auto_compact(messages, client, Model, compress_stats)
                last_compact_round = round_count
                print(f"[🔧 auto_compact后 compress_stats: {compress_stats}]")
                print(f"\n[⚡ 压缩完成，transcript 已保存至 {TRANSCRIPT_DIR}]")

            print(f"\n[第 {round_count} 轮对话]")

            response = client.messages.create(
                model=Model,
                system=system_prompt,
                messages=messages,
                tools=ALL_TOOLS,
                max_tokens=4096,
            )

            messages.append({"role": "assistant", "content": response.content})
            tracker.add(response, role="lead")

            if response.stop_reason != "tool_use":
                final_text = ""
                for block in response.content:
                    if block.type == "text":
                        print('————————————————————')
                        print(f"\nAgent: {block.text[:200]}")
                        final_text = block.text

                if final_text:
                    _save_final_text(final_text, session_id, round_count, user_input)
                _save_compress_stats(compress_stats, tracker, session_id)
                break

            results = []
            called_tools = []

            for block in response.content:
                if block.type == "tool_use":
                    tool_name = block.name
                    called_tools.append(tool_name)
                    tool_input = block.input

                    if tool_name == "spawn_subagents":
                        tasks_count = len(tool_input.get("tasks", []))  # type: ignore
                        print(f"\n[→ 调用工具: spawn_subagents] 派生 {tasks_count} 个子代理")
                    else:
                        print(f"\n[→ 调用工具: {tool_name}] 参数: {str(tool_input)[:50]}")

                    if tool_name == "write_report":
                        # ── 改动：传 tracker 而不是 compress_stats ──
                        tool_result, _ = write_report_and_check(
                            jd_file_path=str(tool_input["jd_file_path"]),
                            resume_file_path=str(tool_input["resume_file_path"]),
                            content=str(tool_input["content"]),
                            retry_counts=retry_counts,
                            must_check_paths=qc_must_check,
                            exhausted_paths=qc_exhausted,
                            tracker=tracker,
                        )
                    else:
                        tool_result = call_tool(tool_name, tool_input, session_handlers)

                    print(f"[✓ {tool_name}] {str(tool_result)[:50]}")
                    print("-" * 30)

                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": tool_result
                    })

            messages.append({"role": "user", "content": results})
            round_count += 1
            print(f"[📋 本轮调用: {', '.join(called_tools)}]")

        return messages

    except Exception as e:
        print(f"\n[⚠️ Agent 异常: {e}]")
        _save_compress_stats(compress_stats, tracker, session_id)
        return messages
