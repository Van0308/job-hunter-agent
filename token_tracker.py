"""Token 统计模块 - 统一收集所有角色的 token 消耗"""

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional


@dataclass
class TokenTracker:
    """
    统一 token 统计容器。

    角色划分：
    - lead  : 主 agent（agent_loop 里的每轮 LLM 调用）
    - worker: 子 agent（SubAgent.run 里的每轮 LLM 调用）
    - judge : 质检 LLM（eval_framework 里的所有 Judge 调用）

    压缩统计：
    - worker_details: 按 worker_id 记录每个子代理的上下文压缩情况
    - lead 的压缩统计由 agent.py 通过 sync_compress_stats 同步

    使用方式：
        tracker = TokenTracker()
        tracker.add(response, role="lead")               # 主agent每轮调用后
        tracker.add_compress_chars("jd1", before, after)  # 子agent每轮调用后
        tracker.merge_worker(other_tracker)               # 汇总子agent
        tracker.print_summary()                           # 最终打印
    """

    # 主 agent
    lead_input: int = 0
    lead_output: int = 0

    # 子 agent（所有 worker 累加）
    worker_input: int = 0
    worker_output: int = 0

    # 质检 judge（所有质检 LLM 调用累加）
    judge_input: int = 0
    judge_output: int = 0

    # 上下文压缩统计（字符数）
    # lead 的压缩统计
    uncompressed_chars: int = 0
    compressed_chars: int = 0
    micro_chars_saved: int = 0

    # 按 worker_id 记录各子代理的压缩情况
    # 例: {"jd1": {"uncompressed": 12000, "compressed": 11500, "micro_saved": 500}}
    worker_details: Dict[str, Dict[str, int]] = field(default_factory=dict)

    # 线程安全锁（并行子agent写入时使用）
    _lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)

    def add(self, response, role: str = "lead") -> None:
        """
        从 Anthropic response 对象中提取并累加 token。

        Args:
            response: client.messages.create() 的返回值
            role: "lead" | "worker" | "judge"
        """
        in_tokens = response.usage.input_tokens
        out_tokens = response.usage.output_tokens

        with self._lock:
            if role == "lead":
                self.lead_input += in_tokens
                self.lead_output += out_tokens
            elif role == "worker":
                self.worker_input += in_tokens
                self.worker_output += out_tokens
            elif role == "judge":
                self.judge_input += in_tokens
                self.judge_output += out_tokens
            else:
                raise ValueError(f"未知 role: {role}，只允许 lead / worker / judge")

    def add_judge_raw(self, input_tokens: int, output_tokens: int) -> None:
        """
        直接按 token 数量累加 judge 消耗（eval_framework 内部使用）。
        """
        with self._lock:
            self.judge_input += input_tokens
            self.judge_output += output_tokens

    def add_compress_chars(self, worker_id: str, chars_before: int, chars_after: int) -> None:
        """
        记录某轮对话的压缩前后字符数，按 worker_id 分类存储。

        Args:
            worker_id: 子代理 ID（如 "jd1"），主 agent 用 "lead"
            chars_before: 压缩前字符数
            chars_after: 压缩后字符数
        """
        saved = chars_before - chars_after
        with self._lock:
            if worker_id not in self.worker_details:
                self.worker_details[worker_id] = {
                    "uncompressed": 0, "compressed": 0, "micro_saved": 0
                }
            detail = self.worker_details[worker_id]
            detail["uncompressed"] += chars_before
            detail["compressed"] += chars_after
            detail["micro_saved"] += saved

    def sync_compress_stats(self, stats: dict) -> None:
        """
        从 compress_stats 字典同步 lead 的压缩统计到 tracker。
        agent.py 在 while 循环结束后调用。
        """
        with self._lock:
            self.uncompressed_chars += stats.get("llm_chars_uncompressed_total", 0)
            self.compressed_chars += stats.get("llm_chars_total", 0)
            self.micro_chars_saved += stats.get("micro_chars_saved", 0)

    def merge_worker(self, other: "TokenTracker") -> None:
        """
        将另一个 TokenTracker 的 worker + judge + 压缩统计合并进来。
        用于主 agent 汇总子 agent 的结果。

        注意：只合并 worker、judge 和压缩统计，不合并 lead，
        避免子 agent 内部的 lead 调用被重复计入。
        """
        with self._lock:
            self.worker_input += other.worker_input
            self.worker_output += other.worker_output
            self.judge_input += other.judge_input
            self.judge_output += other.judge_output
            # 合并各 worker 的压缩统计
            for wid, detail in other.worker_details.items():
                if wid not in self.worker_details:
                    self.worker_details[wid] = {
                        "uncompressed": 0, "compressed": 0, "micro_saved": 0
                    }
                for key in ("uncompressed", "compressed", "micro_saved"):
                    self.worker_details[wid][key] += detail.get(key, 0)

    @property
    def lead_total(self) -> int:
        return self.lead_input + self.lead_output

    @property
    def worker_total(self) -> int:
        return self.worker_input + self.worker_output

    @property
    def judge_total(self) -> int:
        return self.judge_input + self.judge_output

    @property
    def grand_total(self) -> int:
        return self.lead_total + self.worker_total + self.judge_total

    @property
    def total_uncompressed(self) -> int:
        """所有来源的压缩前总字符数（lead + workers）"""
        worker_total = sum(d.get("uncompressed", 0) for d in self.worker_details.values())
        return self.uncompressed_chars + worker_total

    @property
    def total_compressed(self) -> int:
        """所有来源的压缩后总字符数（lead + workers）"""
        worker_total = sum(d.get("compressed", 0) for d in self.worker_details.values())
        return self.compressed_chars + worker_total

    @property
    def total_micro_saved(self) -> int:
        """所有来源的 micro_compact 节省总字符数"""
        worker_total = sum(d.get("micro_saved", 0) for d in self.worker_details.values())
        return self.micro_chars_saved + worker_total

    def print_summary(self) -> None:
        """打印 token 消耗汇总，任务结束时调用。"""
        print("\n" + "=" * 50)
        print("📊  Token 消耗汇总")
        print("=" * 50)
        print(f"  Lead   : 输入 {self.lead_input:>8}  + 输出 {self.lead_output:>7}  = {self.lead_total:>8}")
        if self.worker_total > 0:
            print(f"  Workers: 输入 {self.worker_input:>8}  + 输出 {self.worker_output:>7}  = {self.worker_total:>8}")
        if self.judge_total > 0:
            print(f"  Judge  : 输入 {self.judge_input:>8}  + 输出 {self.judge_output:>7}  = {self.judge_total:>8}")
        print(f"  {'—'*44}")
        print(f"  合计   : 输入 {self.lead_input + self.worker_input + self.judge_input:>8}"
              f"  + 输出 {self.lead_output + self.worker_output + self.judge_output:>7}"
              f"  = {self.grand_total:>8}")

        # 压缩节省统计
        uncompressed = self.total_uncompressed
        compressed = self.total_compressed
        micro_saved = self.total_micro_saved

        if uncompressed > 0:
            saved_chars = uncompressed - compressed
            saved_rate = saved_chars / uncompressed if uncompressed > 0 else 0
            saved_tokens_est = saved_chars // 4  # 1 token ≈ 4 字符
            print(f"\n  🧹 上下文压缩节省:")
            print(f"     压缩前: {uncompressed:>10} 字符  →  压缩后: {compressed:>10} 字符")
            print(f"     节省:   {saved_chars:>10} 字符  ({saved_rate:.1%})")
            print(f"     估算节省 token: ~{saved_tokens_est}")
            if micro_saved > 0:
                print(f"     其中 micro_compact 节省: {micro_saved} 字符")
        elif micro_saved > 0:
            print(f"\n  🧹 micro_compact 节省: {micro_saved} 字符")

        print("=" * 50)

    def load_existing(self, session_id: str) -> None:
        """
        从已有 stats 文件中累加旧数据到当前 tracker。
        用于 print_summary 前，确保显示的是会话累计值。
        """
        out_path = Path("output/stats") / f"{session_id}_tokens.json"
        if not out_path.exists():
            return
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return

        with self._lock:
            self.lead_input += int(data.get("lead_input", 0))
            self.lead_output += int(data.get("lead_output", 0))
            self.worker_input += int(data.get("worker_input", 0))
            self.worker_output += int(data.get("worker_output", 0))
            self.judge_input += int(data.get("judge_input", 0))
            self.judge_output += int(data.get("judge_output", 0))
            self.uncompressed_chars += int(data.get("uncompressed_chars", 0))
            self.compressed_chars += int(data.get("compressed_chars", 0))
            self.micro_chars_saved += int(data.get("micro_chars_saved", 0))
            # 累加 worker_details
            old_details = data.get("worker_details", {})
            for wid, detail in old_details.items():
                if wid not in self.worker_details:
                    self.worker_details[wid] = {
                        "uncompressed": 0, "compressed": 0, "micro_saved": 0
                    }
                for key in ("uncompressed", "compressed", "micro_saved"):
                    self.worker_details[wid][key] += int(detail.get(key, 0))

    def to_dict(self) -> dict:
        """序列化为字典，用于落盘或传参。"""
        return {
            "lead_input": self.lead_input,
            "lead_output": self.lead_output,
            "worker_input": self.worker_input,
            "worker_output": self.worker_output,
            "judge_input": self.judge_input,
            "judge_output": self.judge_output,
            "lead_total": self.lead_total,
            "worker_total": self.worker_total,
            "judge_total": self.judge_total,
            "grand_total": self.grand_total,
            "uncompressed_chars": self.uncompressed_chars,
            "compressed_chars": self.compressed_chars,
            "micro_chars_saved": self.micro_chars_saved,
            "worker_details": dict(self.worker_details),
        }

    # save() 中需要累加的压缩统计字段（同一 session 内多次 query 累加）
    _CUMULATIVE_KEYS = {
        "micro_chars_saved", "tool_result_chars_total", "micro_compact_count",
        "auto_chars_before", "auto_chars_summary", "auto_saved_chars",
        "auto_api_input_tokens", "auto_api_output_tokens", "auto_compact_count",
        "auto_compact_failed",
    }

    def save(self, session_id: str, extra: Optional[dict] = None) -> Path:
        """
        将 token 统计写入 output/stats/{session_id}_tokens.json。
        extra 中的累计型字段会读取旧文件值进行累加，而非覆盖。

        Args:
            session_id: 会话 ID，用于文件命名
            extra: 附加字段，合并写入同一文件

        Returns:
            写入的文件路径
        """
        stats_dir = Path("output/stats")
        stats_dir.mkdir(parents=True, exist_ok=True)
        out_path = stats_dir / f"{session_id}_tokens.json"

        data = self.to_dict()

        # 读取旧文件中的累计型字段值，用于累加 / carry-forward
        old_cumulative = {}
        if out_path.exists():
            try:
                with open(out_path, "r", encoding="utf-8") as f:
                    old_data = json.load(f)
                old_cumulative = {k: old_data.get(k, 0) for k in self._CUMULATIVE_KEYS}
            except Exception:
                pass

        # 累加：旧值 + 当前值（当前值可能为 0 或不存在）
        for k in self._CUMULATIVE_KEYS:
            old_val = old_cumulative.get(k, 0)
            new_val = extra.get(k, 0) if extra and isinstance(extra.get(k), (int, float)) else 0
            if old_val or new_val:
                data[k] = old_val + new_val

        # 非累计型字段直接覆盖
        if extra:
            for k, v in extra.items():
                if k not in self._CUMULATIVE_KEYS:
                    data[k] = v

        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        return out_path
