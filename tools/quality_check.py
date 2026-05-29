"""报告质检模块 - 基于 LLM-as-Judge 评估报告质量"""

import json
import threading
from pathlib import Path
from datetime import datetime

from eval_framework import EvalInput, evaluate

# 限制并发质检数量，防止多个 Worker 同时冲击 Judge API
_QC_SEMAPHORE = threading.Semaphore(2)

# 评估阈值
MAX_REPORT_RETRY = 2
QUALITY_THRESHOLD = 60
HALLUCINATION_THRESHOLD = 0.35
QC_SAMPLE_RATE = 0.5


def quality_check_report(report_path: str,
                         jd_path: str,
                         resume_path: str,
                         worker_id: str = "") -> tuple[bool, str, dict]:
    """
    报告质量检查

    Returns:
        (是否通过, 问题反馈, eval结果dict)
    """
    with _QC_SEMAPHORE:
        try:
            def read(p):
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()

            sample = EvalInput(
                resume_text=read(resume_path),
                jd_text=read(jd_path),
                report_text=read(report_path)
            )

            report = evaluate(sample, worker_id=worker_id)

            eval_result = {
                "composite_score": report.composite_score,
                "hallucination_rate": None,
                "coverage_rate": None,
                "judge_score": None,
                "agent_score": None,
                "judge_token_input": report.judge_token_input,
                "judge_token_output": report.judge_token_output,
                "timestamp": datetime.now().isoformat()
            }

            if not report.hallucination.evaluation_failed:
                eval_result["hallucination_rate"] = report.hallucination.weighted_rate

            if not report.coverage.evaluation_failed:
                eval_result["coverage_rate"] = report.coverage.rate

            if report.score_deviation.agent_score:
                eval_result["agent_score"] = report.score_deviation.agent_score
                eval_result["judge_score"] = report.score_deviation.judge_score

            issues = []

            # evaluation_failed 时把失败原因写入 issues
            if report.hallucination.evaluation_failed:
                issues.append(
                    f"[幻觉评估失败] {report.hallucination.raw_response[:200] or '两次调用均无有效返回'}"
                )

            if report.coverage.evaluation_failed:
                issues.append(
                    f"[覆盖率评估失败] {report.coverage.raw_response[:200] or '两次调用均无有效返回'}"
                )

            hallucination_failed = False
            if (
                not report.hallucination.evaluation_failed
                and report.hallucination.weighted_rate > HALLUCINATION_THRESHOLD
            ):
                hallucination_failed = True
                issues.append(f"幻觉率偏高（加权{report.hallucination.weighted_rate*100:.0f}%）")
                for ex in report.hallucination.examples[:3]:
                    issues.append(f"- {ex}")

            if (
                not report.coverage.evaluation_failed
                and report.coverage.rate < 0.7
            ):
                issues.append(f"JD关键要求覆盖不足（{report.coverage.rate*100:.0f}%）")
                for m in report.coverage.missing[:3]:
                    issues.append(f"- 缺失：{m}")

            if (
                report.score_deviation.agent_score
                and not report.score_deviation.is_reasonable
            ):
                issues.append(
                    f"评分偏差较大："
                    f"Agent={report.score_deviation.agent_score} "
                    f"Judge={report.score_deviation.judge_score}"
                )

            passed = (
                report.composite_score != -1
                and not hallucination_failed
                and report.composite_score >= QUALITY_THRESHOLD
            )

            eval_dir = Path("output/evals")
            eval_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            eval_path = eval_dir / f"{Path(report_path).stem}_eval_{timestamp}.json"

            with open(eval_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "report_path": report_path,
                        "passed": passed,
                        "issues": issues,
                        "metrics": eval_result
                    },
                    f,
                    ensure_ascii=False,
                    indent=2
                )

            return passed, "\n".join(issues), eval_result

        except Exception as e:
            print(f"[质检异常，拒绝通过: {e}]")
            return False, f"质检异常: {e}", {}
