"""Orchestrator - 预读共享资源，调度子代理"""

from datetime import datetime
from pathlib import Path
from tools.file_tools import read_file
from tools.skill_manager import load_skill
from tools.todo_manager import todo_manager
from sub_agent import run_subagents_parallel
from token_tracker import TokenTracker


class Orchestrator:
    def __init__(self, resume_path: str):
        self.resume_path = resume_path
        self.resume_content = read_file(resume_path) or ""
        self.report_template = load_skill("report_template.md") or ""

    def build_tasks(self, raw_tasks: list) -> list:
        current_date = datetime.now().strftime("%Y-%m-%d")
        enriched = []
        for i, t in enumerate(raw_tasks):
            jd_path = t.get("jd_path", "")
            jd_stem = Path(jd_path).stem if jd_path else f"task{i}"
            jd_content = read_file(jd_path) or "" if jd_path else ""
            enriched.append({
                "task": t["task"],
                "jd_path": jd_path,
                "resume_path": self.resume_path,
                "worker_id": jd_stem,
                "current_date": current_date,
                "context": f"""
【简历全文（已预加载，禁止再调用read_file读简历）】
{self.resume_content}

【JD全文（已预加载，禁止再调用read_file读JD）】
{jd_content}

【报告模板（已预加载）】
{self.report_template}

【你的任务】
{t["task"]}

调用write_report时，参数必须使用以下值：
- jd_file_path: {jd_path}
- resume_file_path: {self.resume_path}
"""
            })
        return enriched

    def run(self, raw_tasks: list) -> tuple:
        """
        同步运行所有子代理，等待全部完成后返回。

        Returns:
            (result_text, tracker)
            result_text : 各子代理完成情况的文字汇总
            tracker     : 汇总了所有子代理 worker + judge token 的 TokenTracker
        """
        tasks = self.build_tasks(raw_tasks)
        task_ids = []
        for t in tasks:
            task_dict = todo_manager.create_task(
                description=t["task"],
                execution_mode="sync",          # ← 改为 sync，语义更准确
                jd_path=t["jd_path"],
                resume_path=self.resume_path,
            )
            task_ids.append(task_dict["id"])

        # ── 改动：run_subagents_parallel 现在返回 TokenTracker ──
        _, merged_tracker = run_subagents_parallel(tasks)

        lines = ["子代理任务完成汇总："]
        for tid in task_ids:
            task = todo_manager.get_task(tid)
            if task:
                jd = task.get("jd_path", "?")
                status = task.get("status", "?")
                result = task.get("result", "")
                if status == "done":
                    lines.append(
                        f"- {jd} + {self.resume_path} → 质检通过，{result}。"
                        f"报告已写入，直接汇报即可。"
                    )
                else:
                    lines.append(
                        f"- {jd} + {self.resume_path} → 质检未通过，{result}。"
                        f"报告已写入但质量不达标，直接向用户说明即可，不要重写报告。"
                    )
            else:
                lines.append(f"- 任务 {tid} 状态未知")

        return "\n".join(lines), merged_tracker
