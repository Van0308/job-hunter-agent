"""上下文压缩模块 - micro_compact（逐轮清理）+ auto_compact（LLM 摘要）"""

import json
import time
from pathlib import Path
from typing import Dict, List, Optional

KEEP_RECENT = 3
COMPACT_THRESHOLD = 30000
TRANSCRIPT_DIR = Path(".transcripts")
# ============================================================
# 新增：工具分级规则（替换原来的 PRESERVE_RESULT_TOOLS）
# ============================================================
# immediate : 执行完结论已持久化，立即替换，无需保留原文
# counted   : 内容有价值，但读一次够了，引用超过阈值后压缩
# summarize : 内容很长，只保留尾部结论段
# recent    : 默认策略，最近 KEEP_RECENT 条保留，旧的替换
# 修复：原来 SUMMARIZE_MAX_MESSAGES=100000 是消息条数限制
# 但值设为10万毫无意义（MAX_ROUNDS才30），改为有实际效果的80条
SUMMARIZE_MAX_MSGS = 80

TOOL_TIERS: Dict[str, str] = {
    "write_report":       "counted",  # 质检未通过时需要保留修复提示词和具体问题
    "write_file":         "immediate",
    "memory_store":       "immediate",
    "update_task_status": "immediate",
    "create_task":        "immediate",
    "read_file":          "counted",
    "load_skill":         "counted",

    "spawn_subagents":    "summarize",

}

# 新增：counted 类工具允许的最大保留次数
COUNTED_MAX_REFS = 2
# per-tool 覆盖：质检重试流程中 write_report 需要保留更多历史
COUNTED_MAX_REFS_OVERRIDES: Dict[str, int] = {
    "write_report": 3,
}

# 新增：summarize 类工具保留的尾部行数（结论段）
SUMMARIZE_KEEP_LINES = 20

compact_prompt_path = Path("data/prompts/compact_prompt.txt")
compact_prompt = compact_prompt_path.read_text(encoding="utf-8").strip() if compact_prompt_path.exists() else ""


def micro_compact(messages: list, stats: Optional[dict] = None) -> None:
    # ============================================================
    # 新增：构建 tool_id → tool_name 映射（逻辑不变，位置前移复用）
    # ============================================================
    # 遍历消息列表，将tolool_use_id 映射到 tool_name
    # 因为即使同名的工具，ID也是不同的，所以用tool_id做映射
    tool_name_map: Dict[str, str] = {}
    for msg in messages:
        if msg["role"] == "assistant":
            content = msg.get("content", [])
            if isinstance(content, list):
                for block in content:
                    # 兼容两种
                    if hasattr(block, "type") and block.type == "tool_use":
                        tool_name_map[block.id] = block.name
                    elif isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_name_map[block["id"]] = block["name"]
    
    # 收集所有 tool_result
    tool_results = []
    for msg in messages:
        if msg["role"] == "user" and isinstance(msg.get("content"), list):
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    # 这句说明是添加引用，故后续操作都是原地修改
                    tool_results.append(part)

    if not tool_results:
        return
    # 根据规则，将应该保持recent的工具打上标签
    recent_results = [
        r for r in tool_results
        if TOOL_TIERS.get(tool_name_map.get(r.get("tool_use_id", ""), "unknown"), "recent") == "recent"
    ]
    # 取出recent中要保留的工具结果
    recent_keep_ids = {r.get("tool_use_id") for r in recent_results[-KEEP_RECENT:]}

    # 预扫描：找出 counted 类工具最后 COUNTED_MAX_REFS 次的 id（这些要保留）
    counted_keep_ids: set = set()
    counted_by_tool: Dict[str, list] = {}
    for result in tool_results:
        tool_id = result.get("tool_use_id", "")
        tool_name = tool_name_map.get(tool_id, "unknown")
        if TOOL_TIERS.get(tool_name, "recent") == "counted":
            counted_by_tool.setdefault(tool_name, []).append(tool_id)
    for tool_name, ids in counted_by_tool.items():
        max_refs = COUNTED_MAX_REFS_OVERRIDES.get(tool_name, COUNTED_MAX_REFS)
        counted_keep_ids.update(ids[-max_refs:])

    cleared_count = 0
    chars_before = sum(len(r.get("content", "")) for r in tool_results)

    for result in tool_results:
        content = result.get("content", "")

        if isinstance(content, str) and content.startswith("[Compacted:"):
            continue

        tool_id = result.get("tool_use_id", "")
        tool_name = tool_name_map.get(tool_id, "unknown")
        # 为什么是recent，为了通用性。未知的工具，按recent处理即可，既不直接压缩，也能保留。
        tier = TOOL_TIERS.get(tool_name, "recent")

        if tier == "immediate":
            short = content[:60].replace("\n", " ") if isinstance(content, str) else ""
            compacted = f"[Compacted: {tool_name} → {short}]"
            if len(compacted) < len(content):
                result["content"] = compacted
                cleared_count += 1

        elif tier == "counted":
            if tool_id not in counted_keep_ids:
                first_line = content.splitlines()[0][:80] if isinstance(content, str) else ""
                compacted = f"[Compacted: {tool_name} → {first_line}]"
                if len(compacted) < len(content):
                    result["content"] = compacted
                    cleared_count += 1

        elif tier == "summarize":
            if isinstance(content, str) and len(content.splitlines()) > SUMMARIZE_KEEP_LINES:
                lines = content.splitlines()
                tail = "\n".join(lines[-SUMMARIZE_KEEP_LINES:])
                total = len(lines)
                result["content"] = (
                    f"[Compacted: {tool_name}，原始{total}行，保留末尾{SUMMARIZE_KEEP_LINES}行]\n"
                    f"{tail}"
                )
                cleared_count += 1

        else:  
            # 不是recent保留的字段，即较旧的调用，进行压缩
            if tool_id not in recent_keep_ids:
                short = content[:60].replace("\n", " ") if isinstance(content, str) else ""
                compacted = f"[Compacted: {tool_name} → {short}]"
                if len(compacted) < len(content):
                    result["content"] = compacted
                    cleared_count += 1

    if cleared_count > 0:
        chars_after = sum(len(r.get("content", "")) for r in tool_results)
        saved = chars_before - chars_after
        print(f"[🧹 micro_compact] 压缩 {cleared_count} 条，节省 {saved} 字符")
        if stats is not None:
            stats["micro_chars_saved"] = stats.get("micro_chars_saved", 0) + saved
            stats["micro_compact_count"] = stats.get("micro_compact_count", 0) + 1
            stats["tool_result_chars_total"] = stats.get("tool_result_chars_total", 0) + chars_before
    elif stats is not None:
        stats["micro_chars_saved"] = stats.get("micro_chars_saved", 0)
        stats["tool_result_chars_total"] = stats.get("tool_result_chars_total", 0) + chars_before



def auto_compact(messages: list, client, model: str, stats: Optional[dict] = None) -> list:
    TRANSCRIPT_DIR.mkdir(exist_ok=True)

    transcript_path = TRANSCRIPT_DIR / f"transcript_{int(time.time())}.jsonl"
    with open(transcript_path, "w", encoding="utf-8") as f:
        for msg in messages:
            f.write(json.dumps(msg, default=str, ensure_ascii=False) + "\n")
    # ============================================================
    # 新增：按消息对象切分，不按字符截断
    # 前 2/3 压缩为摘要，后 1/3 保留原文
    # 最少保留 6 条消息，避免保留段过短
    # ============================================================
    keep_count = max(6, len(messages) // 3)
    # 将messages切分
    # 索引:   0 ................  L-K-1 | L-K ............... L-1
    # 内容:   [  to_summarize (前段)  ] | [  to_keep (后段)    ]
    to_summarize = messages[:-keep_count]
    to_keep = messages[-keep_count:]
    # ============================================================
    # 新增：只把需要摘要的部分序列化送给 LLM
    # 原来是整个 messages 的最后 80000 字符（字符串截断）
    # 现在是完整的前段消息对象序列化，不截断半条消息
    # ============================================================
    # 按消息条数截断，保证每条消息完整
    # 修复：用有实际意义的 SUMMARIZE_MAX_MSGS 截断消息条数
    if len(to_summarize) > SUMMARIZE_MAX_MSGS:
        to_summarize = to_summarize[-SUMMARIZE_MAX_MSGS:]  # 取最近的80条，丢弃更远的历史

    # 空列表无需压缩，直接返回原消息
    if not to_summarize:
        if stats is not None:
            stats["auto_chars_before"] = 0
            stats["auto_chars_summary"] = 0
        return messages

    summarize_text = json.dumps(to_summarize, default=str, ensure_ascii=False)
    chars_before = len(summarize_text)

    # 让大模型进行总结
    try:
        response = client.messages.create(
            model=model,
            messages=[{"role": "user", "content": f"{compact_prompt}\n\n对话历史：\n{summarize_text}"}],
            max_tokens=2048
        )
        summary = next(
            (getattr(block, "text", "") for block in response.content
             if getattr(block, "type", "") == "text"),
            ""
        )
    except Exception as e:
        # LLM 调用失败时，记录失败统计并返回原消息（不丢失 compress_stats）
        print(f"[auto_compact LLM call failed: {e}, skipping compression]")
        if stats is not None:
            stats["auto_compact_failed"] = stats.get("auto_compact_failed", 0) + 1
        return messages
    # ============================================================
    # 新增：摘要消息带 transcript 引用 + 明确标注保留段起始位置
    # 原来：return [{"role": "user", "content": summary}]  ← 整个替换
    # 现在：[摘要消息] + [保留的原始消息]  ← 拼接
    # ============================================================
    summary_msg = {
        "role": "user",
        "content": (
            f"<system_context>\n"
            f"以下是早期对话的压缩摘要，仅供上下文参考，无需响应此消息。\n"
            f"完整记录见：{transcript_path}\n\n"
            f"{summary}\n\n"
            f"以上为历史摘要，以下恢复原始对话记录。\n"
            f"</system_context>"
        )
    }

    # separator_msg：避免 summary_msg(user) 和 to_keep[0](user) 连续两条 user 报错
    separator_msg = {
        "role": "assistant",
        "content": "收到，继续执行任务。"
    }

    chars_summary = len(summary)
    saved = chars_before - chars_summary
    ratio = chars_summary / chars_before if chars_before > 0 else 0
    print(f"[⚡ auto_compact] 压缩 {len(to_summarize)} 条 → 保留 {keep_count} 条，"
          f"节省 {saved} 字符 (保留率 {ratio:.1%}，节省率 {1 - ratio:.1%})")

    if stats is not None:
        stats["auto_chars_before"] = stats.get("auto_chars_before", 0) + chars_before
        stats["auto_chars_summary"] = stats.get("auto_chars_summary", 0) + chars_summary
        stats["auto_saved_chars"] = stats.get("auto_saved_chars", 0) + saved
        stats["auto_compress_ratio"] = round(ratio, 4)
        # auto_compact 本身调用 LLM 的 token 开销
        stats["auto_api_input_tokens"] = stats.get("auto_api_input_tokens", 0) + getattr(response.usage, "input_tokens", 0)
        stats["auto_api_output_tokens"] = stats.get("auto_api_output_tokens", 0) + getattr(response.usage, "output_tokens", 0)
        stats["auto_compact_count"] = stats.get("auto_compact_count", 0) + 1

    # 将历史消息构造成摘要后然后加上to_keep的历史对话
    # 避免出现连续两条消息都是user消息
    if to_keep and to_keep[0].get("role") == "user":
        # 确保 to_keep[0] 是 user 消息，避免 summary_msg 和 to_keep[0] 连续两条 user 报错
        return [summary_msg, separator_msg] + to_keep
    else:
        return [summary_msg] + to_keep