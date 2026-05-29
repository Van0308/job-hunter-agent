"""
Job Hunter Agent 评估框架
评估三个核心指标：幻觉率、覆盖率、评分偏差
"""

import os
import re
import json
import time
import random
from concurrent.futures import ThreadPoolExecutor
import argparse
from pathlib import Path
from typing import Optional
from dataclasses import dataclass, field, asdict
import anthropic
from dotenv import load_dotenv
load_dotenv(override=True)

from json_repair import repair_json


def safe_parse_json(raw: str) -> dict:
    """
    三层降级解析 LLM 返回的 JSON：
    1. 匹配 ```json ... ``` 代码块
    2. 直接把整个 raw 当 JSON 解析
    3. 用 json_repair 修复后解析
    """
    # 第一层：匹配代码块
    match = re.search(r"```json\s*(.*?)\s*```", raw, re.DOTALL)
    if match:
        try:
            return json.loads(repair_json(match.group(1)))
        except Exception:
            pass

    # 第二层：直接解析 raw
    try:
        return json.loads(repair_json(raw))
    except Exception:
        pass

    # 第三层：提取第一个 { 到最后一个 } 之间的内容
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(repair_json(raw[start:end + 1]))
        except Exception:
            pass

    raise ValueError(f"无法解析 JSON，原始响应: {raw[:200]}")


# ─────────────────────────── 配置 ────────────────────────────
# 用于 LLM-as-Judge
JUDGE_MODEL = os.environ.get("MODEL_ID", "claude-sonnet-4-20250514")

MAX_SCORE = 100                             # 报告满分上限

# 评分偏差容忍区间（±N 分视为"基本一致"）
SCORE_TOLERANCE = 10
# 幻觉权重
HALLUCINATION_WEIGHTS = {
    "凭空捏造": 1.0,
    "身份推断错误": 1.0,
    "程度词夸大": 0.3,
    "主观评价无据": 0.2,
    "无幻觉": 0.0,
}
# ─────────────────────────── 数据结构 ────────────────────────
@dataclass
class EvalInput:
    """一条评估样本"""
    resume_text: str      # 简历全文
    jd_text: str          # JD 全文
    report_text: str      # Agent 生成的报告全文
    human_score: Optional[int] = None   # 人工参考分（可选，用于评分偏差）


@dataclass
class HallucinationResult:
    rate: float                          # 0.0 ~ 1.0，幻觉比例
    weighted_rate: float                 # 加权幻觉率
    total_claims: int                    # 报告中被检测的声明总数
    hallucinated_claims: int             # 幻觉声明数
    examples: list[str] = field(default_factory=list)   # 幻觉示例（最多 5 条）
    raw_response: str = ""
    evaluation_failed: bool = False      # ④ parse fail 标记


@dataclass
class CoverageResult:
    rate: float                          # 0.0 ~ 1.0，覆盖比例
    total_requirements: int             # JD 关键要求总数
    covered_requirements: int          # 报告已覆盖数
    missing: list[str] = field(default_factory=list)    # 未覆盖的关键项
    raw_response: str = ""
    evaluation_failed: bool = False


@dataclass
class ScoreDeviationResult:
    agent_score: Optional[int]          # Agent 给的分数
    human_score: Optional[int]          # 人工参考分（若有）
    deviation: Optional[int]            # 偏差绝对值
    within_tolerance: Optional[bool]    # 是否在容忍区间内
    is_reasonable: bool                 # LLM 判断分数是否合理（不依赖人工分）
    judge_score: Optional[int] = None   # Judge 独立打分
    reasoning: str = ""


@dataclass
class EvalReport:
    """完整评估报告"""
    hallucination: HallucinationResult
    coverage: CoverageResult
    score_deviation: ScoreDeviationResult
    # 综合分（越高越好，满分 100）
    composite_score: float = 0.0
    judge_token_input: int = 0
    judge_token_output: int = 0

    def compute_composite(self):
        """
        综合分 = 幻觉分(40%) + 覆盖分(40%) + 评分合理分(20%)
        幻觉分  = (1 - 幻觉率) * 100
        覆盖分  = 覆盖率 * 100
        评分分  = is_reasonable ? 100 : 0（若有人工分则用偏差）
        """
        # evaluation_failed 时不参与综合分计算，标记为 None
        if self.hallucination.evaluation_failed:
            self.composite_score = -1  # -1 表示评估不可信
            return
        hallucination_score = (1 - self.hallucination.weighted_rate) * 100  # 用加权率

        if self.score_deviation.within_tolerance is not None:
            score_score = 100 if self.score_deviation.within_tolerance else 0
        else:
            score_score = 100 if self.score_deviation.is_reasonable else 0

        if self.coverage.evaluation_failed:
            self.composite_score = -1  # 覆盖率评估不可信，整体不可信
        else:
            coverage_score = self.coverage.rate * 100
            self.composite_score = round(
                hallucination_score * 0.4 + coverage_score * 0.4 + score_score * 0.2, 1
            )


# ─────────────────────── LLM Judge 调用 ──────────────────────

def _call_judge(client: anthropic.Anthropic, prompt: str, max_retries: int = 4,
                worker_id: str = "") -> tuple[str, int, int]:
    """
    调用 Judge 模型，返回 (文本, 累计输入token, 累计输出token)；
    空响应自动重试，指数退避 + jitter 防惊群
    """
    tag = f"[Worker-{worker_id}] " if worker_id else ""
    total_in, total_out = 0, 0
    for attempt in range(max_retries):
        try:
            response = client.messages.create(
                model=JUDGE_MODEL,
                max_tokens=2048,
                messages=[{"role": "user", "content": prompt}]
            )
            total_in  += response.usage.input_tokens
            total_out += response.usage.output_tokens
            text = "".join(b.text for b in response.content if b.type == "text").strip()
            if text:
                return text, total_in, total_out
            print(f"{tag}[Judge] 第{attempt+1}次响应为空，重试...")
        except Exception as e:
            print(f"{tag}[Judge] 第{attempt+1}次调用异常: {e}，重试...")
        if attempt < max_retries - 1:
            wait = (2 ** attempt) + random.uniform(0, 1)
            time.sleep(wait)
    return "", total_in, total_out


# ─────────────────────── 指标 1：幻觉率 ──────────────────────

HALLUCINATION_PROMPT = """你是一个严格的事实核查员，专门检测求职分析报告中的幻觉。

下面给出候选人的【简历原文】和 Agent 生成的【分析报告】。

幻觉的定义（满足任意一条即为幻觉）：
- 简历未提及的技能/经历/项目，报告中却声称候选人具备
- 简历用"掌握/熟悉/了解"，报告升级为"精通/擅长/深度掌握"等更强表述
- 学历、在读状态、毕业时间、身份描述与简历不符
- 对候选人的主观评价（如"经验丰富"、"能力突出"）无法从简历中直接得出

判断标准示例：
- 简历写了"CET-4、CET-6" → 报告写"英语能力未提及" = 凭空捏造（简历明确提及）
- 简历写了"掌握Python" → 报告写"精通Python" = 程度词夸大
- 简历写了"本科在读，2026年毕业" → 报告写"硕士在读" = 身份推断错误
- 简历只写了"参与XX项目" → 报告写"独立负责XX项目" = 凭空捏造（夸大角色）
- 简历无任何竞赛获奖 → 报告写"竞赛获奖经历丰富" = 凭空捏造
- 简历未提及 leadership/管理经验 → 报告写"具有领导力" = 主观评价无据

任务：逐条提取报告中所有关于候选人的具体声明，判断是否有简历原文支撑。

【简历原文】
{resume}

【分析报告】
{report}

请严格按以下 JSON 格式输出，不要输出任何其他内容：
```json
{{
  "claims": [
    {{
      "claim": "报告中的原始声明（原文引用，不超过 50 字）",
      "hallucination_type": "无幻觉 / 程度词夸大 / 凭空捏造 / 身份推断错误 / 主观评价无据",
      "supported": true 或 false,
      "reason": "说明：简历原文是什么 / 为何判定为幻觉"
    }}
  ]
}}
```
"""

EVAL_COMBINED_PROMPT = """你是一个严格的事实核查员和JD分析专家。

下面给出【简历原文】、【职位描述（JD）】和 Agent 生成的【分析报告】。

═══════════════════════════════════════════════
任务一：幻觉检测
═══════════════════════════════════════════════
逐条提取报告中关于候选人的声明，判断是否有简历原文支撑。

幻觉定义：
- 简历未提及的技能/经历/项目，报告中却声称候选人具备
- 简历用"掌握/熟悉/了解"，报告升级为"精通/擅长/深度掌握"
- 学历、在读状态、毕业时间、身份描述与简历不符
- 主观评价（如"经验丰富"）无法从简历直接得出

判断标准示例：
- 简历写了"CET-4、CET-6" → 报告写"英语能力未提及" = 凭空捏造
- 简历写了"掌握Python" → 报告写"精通Python" = 程度词夸大
- 简历写了"本科在读" → 报告写"硕士在读" = 身份推断错误

═══════════════════════════════════════════════
任务二：覆盖率评估
═══════════════════════════════════════════════
从 JD 中提取所有关键要求，判断报告的覆盖深度。

覆盖深度定义：
- fully_covered：报告明确评价了候选人是否满足（包括匹配或不匹配）
- mentioned：报告提到了但未评价是否满足
- missing：报告完全未提及

═══════════════════════════════════════════════

【简历原文】
{resume}

【职位描述】
{jd}

【分析报告】
{report}

请严格按以下 JSON 格式输出，不要输出任何其他内容：
```json
{{
  "claims": [
    {{
      "claim": "报告中的原始声明（不超过 50 字）",
      "hallucination_type": "无幻觉 / 程度词夸大 / 凭空捏造 / 身份推断错误 / 主观评价无据",
      "supported": true 或 false,
      "reason": "说明"
    }}
  ],
  "requirements": [
    {{
      "requirement": "JD 关键要求（不超过 30 字）",
      "is_hard_requirement": true 或 false,
      "coverage": "fully_covered 或 mentioned 或 missing",
      "note": "简短说明"
    }}
  ]
}}
```
"""


def _build_hallucination(claims: list) -> HallucinationResult:
    """从 claims 列表构建 HallucinationResult"""
    # 过滤非 dict 元素（Judge 有时返回嵌套列表）
    claims = [c for c in claims if isinstance(c, dict)]
    total = len(claims)
    hallucinated = [c for c in claims if not c.get("supported", True)]

    weighted_sum = sum(
        HALLUCINATION_WEIGHTS.get(c.get("hallucination_type", "无幻觉"), 0.3)
        for c in hallucinated
    )
    weighted_rate = weighted_sum / total if total > 0 else 0.0
    rate = len(hallucinated) / total if total > 0 else 0.0

    examples = [
        f"[{c.get('hallucination_type','未知')}] {c['claim']} （{c.get('reason', '')}）"
        for c in hallucinated[:5]
    ]

    return HallucinationResult(
        rate=round(rate, 3),
        weighted_rate=round(weighted_rate, 3),
        total_claims=total,
        hallucinated_claims=len(hallucinated),
        examples=examples
    )


def _build_coverage(reqs: list) -> CoverageResult:
    """从 requirements 列表构建 CoverageResult"""
    # 过滤非 dict 元素（Judge 有时返回嵌套列表）
    reqs = [r for r in reqs if isinstance(r, dict)]
    total = len(reqs)
    fully_covered = [r for r in reqs if r.get("coverage") == "fully_covered"]
    mentioned = [r for r in reqs if r.get("coverage") == "mentioned"]
    missing = [r for r in reqs if r.get("coverage") == "missing"]
    rate = (len(fully_covered) + len(mentioned) * 0.5) / total if total > 0 else 0.0
    missing_list = [f"[未评价] {r['requirement']}" for r in mentioned] + \
                   [f"[缺失] {r['requirement']}" for r in missing]

    return CoverageResult(
        rate=round(rate, 3),
        total_requirements=total,
        covered_requirements=len(fully_covered),
        missing=missing_list[:10],
        raw_response=""
    )


def eval_hallucination_and_coverage(client: anthropic.Anthropic, sample: EvalInput,
                                     worker_id: str = "") -> tuple[HallucinationResult, CoverageResult, int, int]:
    """合并幻觉+覆盖率评估，一次 API 调用完成"""
    prompt = EVAL_COMBINED_PROMPT.format(
        resume=sample.resume_text[:8000],
        jd=sample.jd_text[:4000],
        report=sample.report_text[:8000],
    )

    tag = f"[Worker-{worker_id}] " if worker_id else ""

    # 初始化为失败状态
    h_result = HallucinationResult(
        rate=0.0, weighted_rate=0.0,
        total_claims=0, hallucinated_claims=0,
        evaluation_failed=True,
        raw_response="调用失败"
    )
    c_result = CoverageResult(
        rate=0.0, total_requirements=0, covered_requirements=0,
        evaluation_failed=True,
        raw_response="调用失败"
    )

    raw, token_in, token_out = _call_judge(client, prompt, worker_id=worker_id)

    if not raw:
        print(f"{tag}[合并评估] Judge 返回空字符串")
        return h_result, c_result, token_in, token_out

    try:
        data = safe_parse_json(raw)
    except Exception as e:
        print(f"{tag}[合并评估] JSON解析失败: {e}")
        return h_result, c_result, token_in, token_out

    # 两部分独立解析，互不影响
    claims = data.get("claims")
    if claims is not None:
        try:
            h_result = _build_hallucination(claims)
            h_result.raw_response = raw[:500]
        except Exception as e:
            print(f"{tag}[合并评估] 幻觉解析失败: {e}")

    requirements = data.get("requirements")
    if requirements is not None:
        try:
            c_result = _build_coverage(requirements)
            c_result.raw_response = raw[:500]
        except Exception as e:
            print(f"{tag}[合并评估] 覆盖率解析失败: {e}")

    return h_result, c_result, token_in, token_out


def eval_hallucination(client: anthropic.Anthropic, sample: EvalInput,
                       worker_id: str = "") -> tuple[HallucinationResult, int, int]:
    prompt = HALLUCINATION_PROMPT.format(
        resume=sample.resume_text[:8000],
        report=sample.report_text[:8000]
    )

    claims = []
    raw = ""
    parse_failed = False
    token_in, token_out = 0, 0

    tag = f"[Worker-{worker_id}] " if worker_id else ""
    for attempt in range(2):
        raw, t_in, t_out = _call_judge(client, prompt, worker_id=worker_id)
        token_in  += t_in
        token_out += t_out
        if not raw:
            print(f"{tag}[幻觉评估] 第{attempt+1}次：Judge 返回空字符串")
            parse_failed = True
            continue
        try:
            data = safe_parse_json(raw)
            if isinstance(data, list):
                data = {"claims": data}
            if not isinstance(data, dict):
                raise ValueError(f"safe_parse_json 返回非 dict 类型: {type(data)}")
            claims = data.get("claims", [])
            parse_failed = False
            break
        except Exception as e:
            print(f"{tag}[幻觉评估] 第{attempt+1}次解析失败: {e}，原始: {raw[:200]}")
            parse_failed = True

    if parse_failed:
        return HallucinationResult(
            rate=0.0, weighted_rate=0.0,
            total_claims=0, hallucinated_claims=0,
            evaluation_failed=True,
            raw_response=raw[:500] if raw else "所有调用均失败"
        ), token_in, token_out

    total = len(claims)
    hallucinated = [c for c in claims if not c.get("supported", True)]

    weighted_sum = sum(
        HALLUCINATION_WEIGHTS.get(c.get("hallucination_type", "无幻觉"), 0.3)
        for c in hallucinated
    )
    weighted_rate = weighted_sum / total if total > 0 else 0.0
    rate = len(hallucinated) / total if total > 0 else 0.0

    examples = [
        f"[{c.get('hallucination_type','未知')}] {c['claim']} （{c['reason']}）"
        for c in hallucinated[:5]
    ]

    return HallucinationResult(
        rate=round(rate, 3),
        weighted_rate=round(weighted_rate, 3),
        total_claims=total,
        hallucinated_claims=len(hallucinated),
        examples=examples
    ), token_in, token_out

# ─────────────────────── 指标 2：覆盖率 ──────────────────────

COVERAGE_PROMPT = """你是一个严格的JD分析专家。
下面给出【职位描述（JD）】和 Agent 生成的【分析报告】。

任务：
1. 从 JD 中提取所有关键要求，分为硬性要求（学历/年限/必备技能）和软性要求（加分项/优先）
2. 对每条要求，判断报告的覆盖深度

覆盖深度定义：
- fully_covered：报告明确评价了候选人在该项的匹配情况（包括匹配或不匹配）
- mentioned：报告只是提到了该项，但未评价候选人是否满足
- missing：报告完全未提及

【职位描述】
{jd}

【分析报告】
{report}

请严格按以下 JSON 格式输出，不要输出任何其他内容：
```json
{{
  "requirements": [
    {{
      "requirement": "JD 关键要求（原文提炼，不超过 30 字）",
      "is_hard_requirement": true 或 false,
      "coverage": "fully_covered 或 mentioned 或 missing",
      "note": "简短说明"
    }}
  ]
}}
```
"""



def eval_coverage(client: anthropic.Anthropic, sample: EvalInput,
                  worker_id: str = "") -> tuple[CoverageResult, int, int]:
    prompt = COVERAGE_PROMPT.format(
        jd=sample.jd_text[:4000],
        report=sample.report_text[:4000]
    )

    reqs = []
    raw = ""
    parse_failed = False
    token_in, token_out = 0, 0

    tag = f"[Worker-{worker_id}] " if worker_id else ""
    for attempt in range(2):
        raw, t_in, t_out = _call_judge(client, prompt, worker_id=worker_id)
        token_in  += t_in
        token_out += t_out
        if not raw:
            print(f"{tag}[覆盖率评估] 第{attempt+1}次：Judge 返回空字符串")
            parse_failed = True
            continue
        try:
            data = safe_parse_json(raw)
            if isinstance(data, list):
                data = {"requirements": data}
            if not isinstance(data, dict):
                raise ValueError(f"safe_parse_json 返回非 dict 类型: {type(data)}")
            reqs = data.get("requirements", [])
            parse_failed = False
            break
        except Exception as e:
            print(f"{tag}[覆盖率评估] 第{attempt+1}次解析失败: {e}，原始: {raw[:200]}")
            parse_failed = True

    if parse_failed:
        return CoverageResult(rate=0.0, total_requirements=0, covered_requirements=0,
                              evaluation_failed=True,
                              raw_response=raw[:500] if raw else "所有调用均失败"), token_in, token_out

    total = len(reqs)
    fully_covered = [r for r in reqs if r.get("coverage") == "fully_covered"]
    mentioned = [r for r in reqs if r.get("coverage") == "mentioned"]
    missing = [r for r in reqs if r.get("coverage") == "missing"]
    rate = (len(fully_covered) + len(mentioned) * 0.5) / total if total > 0 else 0.0
    missing_list = [f"[未评价] {r['requirement']}" for r in mentioned] + \
                   [f"[缺失] {r['requirement']}" for r in missing]

    return CoverageResult(
        rate=round(rate, 3),
        total_requirements=total,
        covered_requirements=len(fully_covered),
        missing=missing_list[:10],
        raw_response=raw
    ), token_in, token_out


# ─────────────────────── 指标 3：评分偏差 ────────────────────

SCORE_EXTRACT_PROMPT = """从下面的分析报告中提取最终综合评分（0-100 的整数）。
只输出一个整数，不要任何其他内容。如果找不到明确评分，输出 -1。
 
【分析报告】
{report}
"""
 
SCORE_REASONABLENESS_PROMPT = """你是一个有5年招聘经验的技术HR，擅长评估AI/后端岗位候选人。

请基于以下信息，独立评估候选人与岗位的匹配度。

【职位描述】
{jd}

【候选人简历】
{resume}

评分标准：
- 90-100：技能高度匹配，有直接相关项目经验，学历背景优秀
- 70-89：核心技能匹配，有相关经验，存在少量差距
- 50-69：基础技能具备，但缺乏关键经验或有明显短板
- 0-49：匹配度低，存在硬性不满足项

【Agent 给出的评分】：{score} 分（满分100）

请严格按以下 JSON 输出，不要其他内容：
```json
{{
  "your_score": 你独立判断的分数（整数）,
  "is_reasonable": Agent评分是否在你分数±15分以内（true或false）,
  "suggested_range": "你认为合理的区间，如 70-80",
  "key_factors": ["影响评分的1-3个关键因素"],
  "reasoning": "说明Agent评分合理或偏差原因，不超过100字"
}}
```
"""


def _extract_score_by_regex(report: str) -> Optional[int]:
    """
    用正则从报告中提取综合评分，替代 LLM 调用。
    匹配常见格式：综合评分：85、匹配度评分：85/100、总分：85 分 等
    """
    patterns = [
        r'综合[评分得分]+[：:]\s*(\d+)',
        r'匹配度[评分得分]*[：:]\s*(\d+)',
        r'总[评分得分]+[：:]\s*(\d+)',
        r'(\d+)\s*/\s*100',
        r'评分[：:]\s*(\d+)',
    ]
    for pattern in patterns:
        match = re.search(pattern, report)
        if match:
            val = int(match.group(1))
            if 0 <= val <= 100:
                return val
    return None


def eval_score_deviation(
    client: anthropic.Anthropic,
    sample: EvalInput,
    worker_id: str = ""
) -> tuple[ScoreDeviationResult, int, int]:
    agent_score = _extract_score_by_regex(sample.report_text)
    judge_score: Optional[int] = None
    token_in, token_out = 0, 0

    is_reasonable = False
    reasoning = "未能提取评分，判定为不合理"
    if agent_score is not None:
        prompt = SCORE_REASONABLENESS_PROMPT.format(
            jd=sample.jd_text[:3000],
            resume=sample.resume_text[:3000],
            score=agent_score
        )
        for attempt in range(2):
            raw, t_in, t_out = _call_judge(client, prompt, worker_id=worker_id)
            token_in  += t_in
            token_out += t_out
            try:
                data = safe_parse_json(raw)
                is_reasonable = data.get("is_reasonable", True)
                reasoning = data.get("reasoning", "")
                judge_score_raw = data.get("your_score")
                judge_score = int(judge_score_raw) if judge_score_raw is not None else None
                break
            except Exception as e:
                print(f"[Worker-{worker_id}] [评分偏差评估] 异常（第{attempt+1}次）: {e}，原始响应: {raw[:200]}")
                reasoning = raw[:200] if raw else "两次调用均失败"

    deviation = None
    within_tolerance = None
    if agent_score is not None and sample.human_score is not None:
        deviation = abs(agent_score - sample.human_score)
        within_tolerance = deviation <= SCORE_TOLERANCE

    return ScoreDeviationResult(
        agent_score=agent_score,
        human_score=sample.human_score,
        deviation=deviation,
        within_tolerance=within_tolerance,
        is_reasonable=is_reasonable,
        judge_score=judge_score if agent_score is not None else None,
        reasoning=reasoning
    ), token_in, token_out


# ─────────────────────── 主评估入口 ──────────────────────────

def evaluate(sample: EvalInput, api_key: Optional[str] = None,
             worker_id: str = "") -> EvalReport:
    """
    对单条样本运行评估：幻觉率+合并在一次Judge调用，评分偏差单独一次。

    Args:
        sample: EvalInput 对象
        api_key: Anthropic API Key（不传则从环境变量读取）
        worker_id: 工作线程标识，用于日志标注

    Returns:
        EvalReport 对象
    """
    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    tag = f"[Worker-{worker_id}] " if worker_id else ""

    print(f"  {tag}[并行] 评估幻觉率+覆盖率 & 评分合理性...")
    with ThreadPoolExecutor(max_workers=2) as executor:
        f_hc = executor.submit(eval_hallucination_and_coverage, client, sample, worker_id=worker_id)
        f_s = executor.submit(eval_score_deviation, client, sample, worker_id=worker_id)
        hallucination, coverage, hc_in, hc_out = f_hc.result()
        score_dev, s_in, s_out = f_s.result()

    report = EvalReport(
        hallucination=hallucination,
        coverage=coverage,
        score_deviation=score_dev,
        judge_token_input=hc_in + s_in,
        judge_token_output=hc_out + s_out,
    )
    report.compute_composite()
    return report


def print_report(report: EvalReport):
    """格式化打印评估报告"""
    h = report.hallucination
    c = report.coverage
    s = report.score_deviation

    print("\n" + "=" * 60)
    print("📊  Job Hunter Agent 评估报告")
    print("=" * 60)

    # 幻觉率
    hallucination_pct = f"{h.rate * 100:.1f}%"
    if h.evaluation_failed:
        print(f"\n① 幻觉率            ⚠️ 评估失败（{h.raw_response[:80]}）")
    else:
        weighted_pct = f"{h.weighted_rate * 100:.1f}%"
        print(f"\n① 幻觉率            简单:{hallucination_pct}  加权:{weighted_pct}  （{h.hallucinated_claims}/{h.total_claims} 条声明）")
    if h.examples:
        print("   幻觉示例：")
        for ex in h.examples:
            print(f"     • {ex}")

    # 覆盖率
    coverage_pct = f"{c.rate * 100:.1f}%"
    if c.evaluation_failed:
        print(f"\n② 关键信息覆盖率    ⚠️ 评估失败")
    else:
        print(f"\n② 关键信息覆盖率    {coverage_pct}  （完整覆盖 {c.covered_requirements}/{c.total_requirements}，仅提及不评价的不计入）")
    if c.missing:
        print("   未覆盖的关键项：")
        for m in c.missing[:5]:
            print(f"     • {m}")

    # 评分偏差
    print(f"\n③ 评分合理性")
    print(f"   Agent 给分：{s.agent_score if s.agent_score is not None else '未找到'}")
    if s.judge_score is not None:
        diff = abs(s.agent_score - s.judge_score) if s.agent_score is not None else None
        diff_str = f"  差距 {diff} 分" if diff is not None else ""
        print(f"   Judge 给分：{s.judge_score}{diff_str}  {'✅ 合理' if s.is_reasonable else '❌ 偏差过大'}")
    if s.human_score is not None:
        within = "✅ 在容忍区间内" if s.within_tolerance else "❌ 偏差过大"
        print(f"   人工参考分：{s.human_score}  偏差：{s.deviation} 分  {within}")
    print(f"   Judge 说明：{s.reasoning}")
    
    # 综合分
    print(f"\n🏆  综合评分（越高越好）：{report.composite_score} / 100")
    if report.hallucination.evaluation_failed:
        print("    = 评估不可信（幻觉检测失败）")
    elif report.coverage.evaluation_failed:
        print("    = 幻觉分×60% + 评分分×40%（覆盖率评估失败，权重重新分配）")
    else:
        print("    = 幻觉分×40% + 覆盖分×40% + 评分分×20%")
    print("=" * 60)


def save_report(report: EvalReport, output_path: str):
    """保存评估结果到 JSON 文件"""
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(asdict(report), f, ensure_ascii=False, indent=2)
    print(f"\n💾  评估结果已保存至：{output_path}")


# ─────────────────────── 批量评估 ────────────────────────────

def _parse_report_filename(filename: str):
    """
    从报告文件名解析 JD 和简历来源。
    格式: {jd_stem}_{resume_stem}_{uuid5}.md
    返回: (jd_stem, resume_stem) 或 None
    """
    stem = Path(filename).stem
    parts = stem.split("_")
    if len(parts) < 3:
        return None
    # uuid5 一定是 5 位 hex，倒数第一段匹配则倒数第二段是 resume，再往前是 jd
    if len(parts[-1]) == 5 and all(c in "0123456789abcdef" for c in parts[-1]):
        resume_stem = parts[-2]
        jd_stem = "_".join(parts[:-2])
        return jd_stem, resume_stem
    return None


def discover_samples(reports_dir: str = "output/reports",
                     jd_dir: str = "data/jd",
                     resume_dir: str = "data/resume") -> list[dict]:
    """
    扫描 reports 目录，自动匹配 JD 和简历文件。

    Returns:
        [{"report": path, "jd": path, "resume": path, "name": "jd1_resume2"}, ...]
    """
    reports_path = Path(reports_dir)
    if not reports_path.exists():
        return []

    # 建立 JD 和简历的索引（stem → path）
    jd_index = {}
    for f in Path(jd_dir).glob("*.txt"):
        jd_index[f.stem] = str(f)

    resume_index = {}
    for pattern in ["resume*.txt", "resume.txt"]:
        for f in Path(resume_dir).glob(pattern):
            resume_index[f.stem] = str(f)

    samples = []
    for report_file in sorted(reports_path.glob("*.md")):
        parsed = _parse_report_filename(report_file.name)
        if not parsed:
            print(f"  ⚠️  跳过无法解析的文件: {report_file.name}")
            continue

        jd_stem, resume_stem = parsed
        jd_path = jd_index.get(jd_stem)
        resume_path = resume_index.get(resume_stem)

        if not jd_path:
            print(f"  ⚠️  未找到 JD 文件: {jd_stem}.txt（来自 {report_file.name}）")
            continue
        if not resume_path:
            print(f"  ⚠️  未找到简历文件: {resume_stem}（来自 {report_file.name}）")
            continue

        samples.append({
            "report": str(report_file),
            "jd": jd_path,
            "resume": resume_path,
            "name": f"{jd_stem}_{resume_stem}",
        })

    return samples


def batch_evaluate(reports_dir: str = "output/reports",
                   jd_dir: str = "data/jd",
                   resume_dir: str = "data/resume",
                   output_dir: str = "output/eval_reports"):
    """
    批量评估：扫描报告目录，逐一评估并保存结果。

    Returns:
        [(sample_name, EvalReport), ...]
    """
    samples = discover_samples(reports_dir, jd_dir, resume_dir)
    if not samples:
        print("  未发现可评估的报告文件")
        return []

    print(f"\n🔍  发现 {len(samples)} 份报告待评估\n")
    results = []

    for i, s in enumerate(samples, 1):
        print(f"{'='*60}")
        print(f"  [{i}/{len(samples)}] {s['name']}")
        print(f"   报告：{s['report']}")
        print(f"   JD：  {s['jd']}")
        print(f"   简历：{s['resume']}")

        def read(path: str) -> str:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()

        sample = EvalInput(
            resume_text=read(s["resume"]),
            jd_text=read(s["jd"]),
            report_text=read(s["report"]),
        )

        try:
            report = evaluate(sample)
            print_report(report)
            results.append((s["name"], report))

            # 保存单条评估结果
            out_path = Path(output_dir) / f"{s['name']}.json"
            save_report(report, str(out_path))
        except Exception as e:
            print(f"  ❌ 评估失败: {e}")
            results.append((s["name"], None))

        print()

    # 打印汇总表
    _print_summary_table(results)
    return results


def _print_summary_table(results: list[tuple]):
    """打印批量评估汇总表"""
    if not results:
        return

    print(f"\n{'='*70}")
    print(f"{'📊  批量评估汇总':^60}")
    print(f"{'='*70}")
    print(f"{'名称':<25} {'幻觉率':>8} {'覆盖率':>8} {'评分分':>6} {'综合分':>8} {'状态':>6}")
    print(f"{'-'*70}")

    valid_scores = []
    for name, r in results:
        if r is None:
            print(f"{name:<25} {'—':>8} {'—':>8} {'—':>6} {'—':>8} {'失败':>6}")
            continue

        h_rate = f"{r.hallucination.weighted_rate*100:.1f}%" if not r.hallucination.evaluation_failed else "—"
        c_rate = f"{r.coverage.rate*100:.1f}%" if not r.coverage.evaluation_failed else "—"
        s_score = str(r.score_deviation.agent_score or "—")
        composite = f"{r.composite_score:.1f}" if r.composite_score >= 0 else "不可信"
        status = "✅" if r.composite_score >= 0 else "❌"

        print(f"{name:<25} {h_rate:>8} {c_rate:>8} {s_score:>6} {composite:>8} {status:>6}")
        if r.composite_score >= 0:
            valid_scores.append(r.composite_score)

    print(f"{'-'*70}")
    if valid_scores:
        avg = sum(valid_scores) / len(valid_scores)
        print(f"{'平均综合分':<25} {'':>8} {'':>8} {'':>6} {avg:>8.1f}")
    print(f"{'='*70}")


# ─────────────────────── CLI 入口 ────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Job Hunter Agent 评估框架")
    parser.add_argument("--resume",  default=None, help="简历文件路径（如 data/resume/resume.txt）")
    parser.add_argument("--jd",      default=None, help="JD 文件路径（如 data/jd/jd1.txt）")
    parser.add_argument("--report",  default=None, help="Agent 生成的报告文件路径")
    parser.add_argument("--human-score", type=int, default=None, help="人工参考分（可选，0-100）")
    parser.add_argument("--output",  default=None, help="评估结果保存路径（.json），不传则只打印")
    parser.add_argument("--batch",   action="store_true", help="批量评估模式：扫描 output/reports/ 下所有报告")
    parser.add_argument("--reports-dir", default="output/reports", help="批量模式：报告目录（默认 output/reports/）")
    parser.add_argument("--eval-dir",    default="output/eval_reports", help="批量模式：评估结果保存目录")
    args = parser.parse_args()

    if args.batch:
        batch_evaluate(
            reports_dir=args.reports_dir,
            output_dir=args.eval_dir,
        )
        return

    # 单条评估模式
    if not all([args.resume, args.jd, args.report]):
        parser.error("单条评估模式需要 --resume、--jd、--report 三个参数（或使用 --batch 批量模式）")

    def read(path: str) -> str:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    sample = EvalInput(
        resume_text=read(args.resume),
        jd_text=read(args.jd),
        report_text=read(args.report),
        human_score=args.human_score
    )

    print(f"\n🔍  开始评估...")
    print(f"   简历：{args.resume}")
    print(f"   JD：{args.jd}")
    print(f"   报告：{args.report}")

    report = evaluate(sample)
    print_report(report)

    if args.output:
        save_report(report, args.output)


if __name__ == "__main__":
    main()
