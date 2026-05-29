"""质检统一入口 - lead agent 和 worker 共用"""

import json
import random
from pathlib import Path
from typing import Optional, Set

from tools.file_tools import write_report
from tools.quality_check import quality_check_report, QC_SAMPLE_RATE, MAX_REPORT_RETRY
from tools.memory_tools import memory_store
from tools.todo_manager import todo_manager
from token_tracker import TokenTracker


def write_report_and_check(
    jd_file_path: str,
    resume_file_path: str,
    content: str,
    retry_counts: dict,
    worker_id: str = "",
    must_check_paths: Optional[Set[str]] = None,
    exhausted_paths: Optional[Set[str]] = None,
    tracker: Optional[TokenTracker] = None,    # ← 改动：接收 TokenTracker，不再是裸 dict
) -> tuple:
    """
    写报告 + 质检的统一入口。lead agent 和 worker 都调这个。

    Args:
        tracker: TokenTracker 实例，质检 judge 的 token 直接写入它。
                 传 None 表示不关心 token 统计（如单元测试）。

    Returns:
        (result, passed)
        passed=True  → 任务完成（质检通过或跳过），result 是报告路径
        passed=False → 质检失败，result 是修复提示字符串（供 LLM 修复用）
                       或重试耗尽，result 是报告路径（被迫结束）
    """
    tag = f"[Worker-{worker_id}] " if worker_id else ""

    if must_check_paths is None:
        must_check_paths = set()
    if exhausted_paths is None:
        exhausted_paths = set()

    report_path = write_report(jd_file_path, resume_file_path, content)
    memory_key = f"{Path(jd_file_path).stem}_{Path(resume_file_path).stem}"

    # Phase 1: 检查 exhausted / 抽样
    if report_path in exhausted_paths:
        print(f"\n{tag}⏭️ 已超过最大重试次数，跳过质检，保留当前报告")
        _cache_result(memory_key, report_path, jd_file_path, resume_file_path, tag=tag)
        _update_task(jd_file_path, resume_file_path, "failed", issues="重试耗尽，质检仍未通过")
        return report_path, False

    must_check = report_path in must_check_paths
    sampled = random.random() < QC_SAMPLE_RATE

    if not must_check and not sampled:
        print(f"\n{tag}⏭️ 未命中质检抽样，跳过")
        _cache_result(memory_key, report_path, jd_file_path, resume_file_path, tag=tag)
        _update_task(jd_file_path, resume_file_path, "done")
        return report_path, True

    # Phase 2: 质检
    print(f"\n{tag}🔍 开始质检: {report_path}")
    passed, issues, metrics = quality_check_report(
        report_path, jd_file_path, resume_file_path, worker_id=worker_id
    )

    # ── 改动：judge token 写入 tracker，不再写裸 dict ──
    if tracker is not None and metrics:
        tracker.add_judge_raw(
            input_tokens=metrics.get("judge_token_input", 0),
            output_tokens=metrics.get("judge_token_output", 0),
        )

    # Phase 3: 更新状态
    if passed:
        print(f"{tag}✅ 质检通过 | 综合分={metrics.get('composite_score')}")
        must_check_paths.discard(report_path)
        _cache_result(memory_key, report_path, jd_file_path, resume_file_path, metrics, tag=tag)
        _update_task(jd_file_path, resume_file_path, "done", metrics=metrics)
        return report_path, True
    else:
        must_check_paths.add(report_path)
        retry_counts[report_path] = retry_counts.get(report_path, 0) + 1
        current_retry = retry_counts[report_path]
        print(f"{tag}⚠️ 质检未通过 | 第{current_retry}/{MAX_REPORT_RETRY}次重试")

        if current_retry >= MAX_REPORT_RETRY:
            print(f"{tag}⚠️ 超过最大重试次数（{MAX_REPORT_RETRY}次），保留当前报告")
            must_check_paths.discard(report_path)
            exhausted_paths.add(report_path)
            _cache_result(memory_key, report_path, jd_file_path, resume_file_path, tag=tag)
            _update_task(jd_file_path, resume_file_path, "failed", issues=issues)
            return report_path, False

        return _build_fix_prompt(report_path, issues, resume_file_path), False


def _cache_result(
    memory_key: str,
    report_path: str,
    jd_path: str,
    resume_path: str,
    metrics: Optional[dict] = None,
    tag: str = "",
):
    data = {"report_path": report_path, "jd": jd_path, "resume": resume_path}
    if metrics:
        data["composite_score"] = metrics.get("composite_score")
    memory_store(memory_key, json.dumps(data, ensure_ascii=False))
    print(f"{tag}💾 memory 已写入: {memory_key}")


def _update_task(
    jd_path: str,
    resume_path: str,
    status: str,
    metrics: Optional[dict] = None,
    issues: Optional[str] = None,
):
    task = todo_manager.find_task_by_files(jd_path, resume_path)
    if task is None:
        task_dict = todo_manager.create_task(
            description=f"{jd_path} + {resume_path}",
            execution_mode="sync",
            jd_path=jd_path,
            resume_path=resume_path,
        )
        task_id = task_dict["id"]
    else:
        task_id = task.id

    if metrics:
        result = f"质检通过，综合分={metrics.get('composite_score')}"
    elif issues:
        result = issues
    elif status == "failed":
        result = "质检未通过（评估异常，无具体问题清单）"
    else:
        result = None

    if result:
        todo_manager.update_task_result(task_id, result)
    todo_manager.update_task_status(task_id, status)


def _build_fix_prompt(report_path: str, issues: str, resume_path: str) -> str:
    return f"""
[待修复] {report_path}
═══════════════════════════════════════════════════════════════
⚠️ 系统质检未通过，你正在修复一份存在事实错误的报告。
═══════════════════════════════════════════════════════════════

质检发现问题：
{issues}

修复时必须遵守：
1. 所有修改必须以简历原文为唯一事实来源
2. 禁止新增简历中不存在的信息
3. 禁止保留已识别的幻觉内容
4. 必须重新检查教育经历时间逻辑（基于当前日期判断是否"在读"）
5. 必须重新检查证书/技能是否遗漏（完整读取简历全文后再判断）
6. 仅允许修改错误内容，不得自由扩写

【特别注意】如果质检指出"覆盖不足"或"缺失"类问题：
- 不要删除报告中已有的覆盖率相关内容
- 针对缺失的 JD 要求，补充候选人是否满足的评价
- 修复幻觉时不得顺带删除覆盖率正常的段落
- 先修复覆盖率不足，再处理幻觉问题

修复步骤：
1. 先用 read_file 读取简历原文（{resume_path}）
2. 逐条对照质检问题，区分"幻觉类"和"覆盖类"问题
3. 先补充覆盖不足的部分（新增评价段落），再修复幻觉内容
4. 确保修复幻觉时不删除已有正确内容
5. 调用 write_report 重新提交，传入相同的 jd_file_path 和 resume_file_path
"""
