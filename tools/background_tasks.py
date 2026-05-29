"""后台任务模块 - 异步执行耗时分析任务"""

import threading
from typing import Dict, Any

from tools.file_tools import write_file, resolve_report_path
from tools.todo_manager import todo_manager
from tools.quality_check import quality_check_report
from sub_agent import SubAgent

# 后台任务存储
background_tasks: Dict[str, Dict[str, Any]] = {}

# BACKGROUND_TOOLS 工具定义
BACKGROUND_TOOLS = [
    {
        "name": "run_background_task",
        "description": "将耗时任务放到后台线程异步执行，立即返回任务已提交的确认",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_description": {
                    "type": "string",
                    "description": "任务描述"
                },
                "task_id": {
                    "type": "string",
                    "description": "关联的todo任务ID"
                },
                "jd_file_path": {
                    "type": "string",
                    "description": "JD 文件路径（如 data/jd/jd1.txt），用于自动派生报告文件名"
                },
                "resume_file_path": {
                    "type": "string",
                    "description": "简历文件路径（如 data/resume/resume.txt），不传则使用默认简历"
                }
            },
            "required": ["task_description", "task_id", "jd_file_path"]
        }
    },
    {
        "name": "check_background_task",
        "description": "查询后台任务的当前状态",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "任务ID"
                }
            },
            "required": ["task_id"]
        }
    }
]


def run_background_task_handler(task_description: str, task_id: str, jd_file_path: str, resume_file_path: str = "data/resume/resume.txt") -> str:
    report_path = resolve_report_path(jd_file_path, resume_file_path)
    print(f"[📄 后台任务报告路径: {report_path}]")

    def _run_task():
        try:
            background_tasks[task_id]["status"] = "running"
            context = f"""
你需要完成以下分析任务，直接输出完整的分析报告内容即可，系统会自动保存到文件。

已知文件路径（直接使用，不要自己拼接）：
- 简历文件：{resume_file_path}
- JD 目录：data/jd/

注意：不要调用 write_file，直接输出报告内容。
"""
            sub_agent = SubAgent(task_description, context)
            result = sub_agent.run()
            write_file(report_path, result)
            passed, issues, _ = quality_check_report(report_path, jd_file_path, resume_file_path)

            background_tasks[task_id]["report_path"] = report_path
            background_tasks[task_id]["result"] = result

            if passed:
                print(f"[✅ 后台任务质检通过: {task_id}]")
                todo_manager.update_task_result(task_id, result)
                todo_manager.update_task_status(task_id, "done")
                background_tasks[task_id]["status"] = "done"
            else:
                print(f"[⚠️ 后台任务质检未通过: {task_id} | {issues}]")
                todo_manager.update_task_result(task_id, issues)
                todo_manager.update_task_status(task_id, "failed")
                background_tasks[task_id]["status"] = "failed"
        except Exception as e:
            background_tasks[task_id]["status"] = "error"
            background_tasks[task_id]["result"] = str(e)
            todo_manager.update_task_result(task_id, str(e))
            todo_manager.update_task_status(task_id, "failed")

    thread = threading.Thread(target=_run_task, daemon=True)
    background_tasks[task_id] = {
        "thread": thread,
        "status": "submitted",
        "result": None
    }
    thread.start()

    return f"任务已提交到后台执行: {task_id} - {task_description[:50]}"


def check_background_task_handler(task_id: str) -> Dict[str, Any]:
    if task_id not in background_tasks:
        return {"error": f"任务 {task_id} 不存在"}

    task_info = background_tasks[task_id]
    return {
        "task_id": task_id,
        "status": task_info["status"],
        "result": task_info.get("result"),
        "report_path": task_info.get("report_path")
    }
