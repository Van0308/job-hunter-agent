"""子代理模块 - 实现 s04 子代理机制"""

import os
import random
import time
import anthropic
from datetime import datetime
from typing import List, Dict, Any, Callable, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

from tools.file_tools import read_file
from tools.qc_hook import write_report_and_check
from tools.todo_manager import todo_manager
from token_tracker import TokenTracker

from dotenv import load_dotenv
load_dotenv(override=True)

Model = os.environ['MODEL_ID']
MAX_ROUNDS = 10


def get_anthropic_client() -> anthropic.Anthropic:
    base_url = os.getenv("ANTHROPIC_BASE_URL")
    return anthropic.Anthropic(base_url=base_url)


SUB_TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件内容",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "文件路径"
                }
            },
            "required": ["file_path"]
        }
    },
    {
        "name": "write_report",
        "description": "将分析报告写入文件，系统会自动质检",
        "input_schema": {
            "type": "object",
            "properties": {
                "jd_file_path": {
                    "type": "string",
                    "description": "JD 文件路径（如 data/jd/jd1.txt）"
                },
                "resume_file_path": {
                    "type": "string",
                    "description": "简历文件路径（如 data/resume/resume.txt）"
                },
                "content": {
                    "type": "string",
                    "description": "报告内容（Markdown 格式）"
                }
            },
            "required": ["jd_file_path", "resume_file_path", "content"]
        }
    }
]

TOOL_HANDLERS: Dict[str, Callable] = {
    "read_file": read_file,
}


class SubAgent:
    """子代理类"""

    def __init__(self, task: str, context: str, worker_id: str = "",
                 current_date: str = "",
                 jd_path: str = "", resume_path: str = ""):
        self.task = task
        self.context = context
        self.worker_id = worker_id or "unknown"
        self.messages: List[Dict[str, Any]] = []
        self.retry_counts: Dict[str, int] = {}
        self.jd_path = jd_path
        self.resume_path = resume_path
        self.task_done = False
        self.must_check_paths: set = set()
        self.exhausted_paths: set = set()

        # ── 改动：用 TokenTracker 替换原来的 token_input/token_output/_judge_stats ──
        # worker 角色记录自身 LLM 调用，judge 角色记录质检 LLM 调用
        self.tracker = TokenTracker()

        if not current_date:
            current_date = datetime.now().strftime("%Y-%m-%d")

        self.sub_prompt = f"""你是一个子代理，负责执行特定任务。

任务描述：{self.task}

上下文内容：
{self.context}

当前日期：{current_date}

═══════════════════════════════════════════════════════════════
【重要约束，必须严格遵守】
═══════════════════════════════════════════════════════════════
1. 简历全文、JD全文、报告模板已在上下文中预加载，禁止重复读取这三个文件。如需读取其他文件（如技能文档、参考资料）可以调用 read_file
2. 直接分析并调用 write_report 写入报告，参数使用上下文中指定的 jd_file_path 和 resume_file_path
3. 质检由系统自动执行，如有问题系统会自动触发修复流程
4. 描述候选人技能时，严格使用简历原文的程度词（掌握/熟悉/了解），禁止升级为"精通"、"擅长"、"深度掌握"等更强表述
5. 所有关于候选人的声明必须有简历原文依据，不得推断或补充简历未写明的内容
6. 学历、在读状态、毕业时间等信息严格照搬简历原文，不得自行推断当前身份
7. 匹配度评分必须给出0-100的整数，并说明评分依据
8. 报告中涉及日期、毕业时间、在读状态等信息，必须基于当前日期（{current_date}）进行时序判断

请根据任务描述和上下文内容，完成任务并将任务进行总结返回结果。"""

    def run(self) -> str:
        try:
            client = get_anthropic_client()

            self.messages = [
                {"role": "user", "content": "请开始执行任务"}
            ]

            round_count = 0
            while round_count < MAX_ROUNDS:
                if self.task_done:
                    break

                round_count += 1
                response = client.messages.create(
                    model=Model,
                    system=self.sub_prompt,
                    messages=self.messages,
                    tools=SUB_TOOLS,
                    max_tokens=8192,
                )

                # ── 改动：通过 tracker 记录，role="worker" ──
                self.tracker.add(response, role="worker")

                self.messages.append({"role": "assistant", "content": response.content})

                block_types = [f"{b.type}({b.name})" if b.type == "tool_use" else b.type
                               for b in response.content]
                print(f"[Worker-{self.worker_id}] Round {round_count}: "
                      f"stop={response.stop_reason}, blocks={block_types}")

                has_tool_use = any(block.type == "tool_use" for block in response.content)
                if not has_tool_use:
                    summary_parts = [block.text for block in response.content if block.type == "text"]
                    return "\n".join(summary_parts) if summary_parts else "任务完成"

                results = []
                for block in response.content:
                    if block.type == "tool_use":
                        tool_result = self._call_tool(block.name, block.input)
                        results.append({
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": tool_result
                        })

                if results:
                    self.messages.append({"role": "user", "content": results})

            for msg in reversed(self.messages):
                if msg["role"] == "assistant":
                    for block in msg["content"]:
                        if hasattr(block, "type") and block.type == "text":
                            return block.text
            return "子代理达到最大轮次限制，未能完成任务"

        except Exception as e:
            return f"子代理执行错误: {e}"

    def _call_tool(self, tool_name: str, tool_input: Dict[str, Any]) -> str:
        try:
            if tool_name == "read_file":
                file_path = tool_input.get("file_path", "")
                if (file_path == self.resume_path or
                    file_path == self.jd_path or
                    file_path.startswith("data/jd/")):
                    return f"[已拦截] {file_path} 已在上下文中预加载，直接使用上下文中的内容即可"
                handler = TOOL_HANDLERS.get("read_file")
                if handler:
                    result = handler(**tool_input)
                    return str(result) if result is not None else "文件内容为空"
                return f"错误: 未知工具 {tool_name}"

            if tool_name == "write_report":
                time.sleep(random.uniform(0, 2))
                # ── 改动：把 tracker 传给 qc_hook，judge token 直接写入 tracker ──
                result, passed = write_report_and_check(
                    jd_file_path=tool_input["jd_file_path"],
                    resume_file_path=tool_input["resume_file_path"],
                    content=tool_input["content"],
                    retry_counts=self.retry_counts,
                    worker_id=self.worker_id,
                    must_check_paths=self.must_check_paths,
                    exhausted_paths=self.exhausted_paths,
                    tracker=self.tracker,   # ← 传 tracker，不再传裸字典
                )
                if passed or result.startswith("output/"):
                    self.task_done = True
                return result

            handler = TOOL_HANDLERS.get(tool_name)
            if handler:
                result = handler(**tool_input)
                if result is None:
                    return f"工具 {tool_name} 执行完成，无返回内容"
                return str(result)
            else:
                return f"错误: 未知工具 {tool_name}"

        except Exception as e:
            return f"工具执行错误: {e}"


def run_subagents_parallel(tasks: List[Dict[str, str]]) -> Tuple[List[str], TokenTracker]:
    """
    并行运行多个子代理。

    Returns:
        (summaries, merged_tracker)
        merged_tracker 汇总了所有子代理的 worker + judge token 消耗。
    """
    summaries = []
    # 主线程持有的汇总 tracker，子线程完成后 merge 进来
    merged_tracker = TokenTracker()

    def run_single_agent(task_dict: Dict[str, str]) -> Tuple[str, TokenTracker]:
        task = task_dict.get("task", "")
        context = task_dict.get("context", "")
        worker_id = task_dict.get("worker_id", "")
        current_date = task_dict.get("current_date", "")
        jd_path = task_dict.get("jd_path", "")
        resume_path = task_dict.get("resume_path", "")

        print(f"\n[Worker-{worker_id}] 启动: {task[:50]}")

        task_obj = todo_manager.find_task_by_files(jd_path, resume_path)
        if task_obj:
            todo_manager.update_task_status(task_obj.id, "in_progress")

        sub_agent = SubAgent(task, context, worker_id=worker_id,
                             current_date=current_date,
                             jd_path=jd_path,
                             resume_path=resume_path)
        summary = sub_agent.run()

        print(f"[Worker-{worker_id}] 完成")
        # ── 改动：直接返回子agent的 tracker，不再返回裸字典 ──
        return f"【子代理任务】{task}\n\n{summary}", sub_agent.tracker

    with ThreadPoolExecutor(max_workers=min(len(tasks), 5)) as executor:
        future_to_task = {
            executor.submit(run_single_agent, task): task
            for task in tasks
        }

        for future in as_completed(future_to_task):
            try:
                summary, agent_tracker = future.result()
                summaries.append(summary)
                # ── 改动：merge 子agent的 tracker，线程安全由 tracker 内部锁保证 ──
                merged_tracker.merge_worker(agent_tracker)
            except Exception as e:
                summaries.append(f"任务执行错误: {e}")

    return summaries, merged_tracker
