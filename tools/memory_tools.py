"""跨会话知识库记忆模块"""

import os
import json
import threading
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional


class MemoryManager:
    """记忆管理器"""

    def __init__(self, memory_file: str = "memory/knowledge.json"):
        """
        初始化记忆管理器

        Args:
            memory_file: 知识库文件路径,默认 memory/knowledge.json
        """
        self.memory_file = memory_file
        self._lock = threading.Lock()
        self._ensure_file()

    def _ensure_file(self):
        """确保记忆文件存在"""
        if not os.path.exists(self.memory_file):
            self._save({})

    def _load(self) -> Dict[str, Any]:
        """加载记忆数据"""
        try:
            with open(self.memory_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self, data: Dict[str, Any]):
        """保存记忆数据"""
        with open(self.memory_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def store(self, key: str, content: str) -> Dict[str, Any]:
        """
        存入记忆,同时记录时间戳

        Args:
            key: 记忆键名
            content: 记忆内容

        Returns:
            存入的记忆信息
        """
        with self._lock:
            data = self._load()
            data[key] = {
                "content": content,
                "timestamp": datetime.now().isoformat()
            }
            self._save(data)
            return data[key]

    def retrieve(self, key: str) -> Optional[Dict[str, Any]]:
        """
        检索指定key的记忆

        Args:
            key: 记忆键名

        Returns:
            记忆信息字典(含内容和时间戳),不存在返回 None
        """
        data = self._load()
        return data.get(key)

    def retrieve_all(self) -> List[Dict[str, Any]]:
        """
        返回所有记忆的key列表和时间戳

        Returns:
            记忆信息列表,每项包含 key、content、timestamp
        """
        data = self._load()
        result = []
        for key, value in data.items():
            result.append({
                "key": key,
                "content": value.get("content", ""),
                "timestamp": value.get("timestamp", "")
            })
        return result

    def check_freshness(self, key: str, max_days: int = 30) -> bool:
        """
        检查记忆是否过期

        Args:
            key: 记忆键名
            max_days: 最大有效期(天),默认30天

        Returns:
            True 表示需要更新(过期或不存在),False 表示仍然新鲜
        """
        data = self._load()
        if key not in data:
            return True

        timestamp_str = data[key].get("timestamp", "")
        if not timestamp_str:
            return True

        try:
            timestamp = datetime.fromisoformat(timestamp_str)
            age = datetime.now() - timestamp
            return age > timedelta(days=max_days)
        except Exception:
            return True

    def delete(self, key: str) -> bool:
        """
        删除指定记忆

        Args:
            key: 记忆键名

        Returns:
            是否删除成功
        """
        with self._lock:
            data = self._load()
            if key in data:
                del data[key]
                self._save(data)
                return True
            return False


# 创建全局实例
memory_manager = MemoryManager()


# 工具处理函数(参数名必须与工具定义的 input_schema 字段名完全一致)
def memory_store(key: str, content: str) -> Dict[str, Any]:
    """memory_store 工具处理函数"""
    return memory_manager.store(key, content)


def memory_retrieve(key: str) -> Optional[Dict[str, Any]]:
    """memory_retrieve 工具处理函数"""
    result = memory_manager.retrieve(key)
    if result is None:
        return {"error": f"记忆 {key} 不存在"}
    return {"key": key, "content": result.get("content"), "timestamp": result.get("timestamp")}


def memory_list() -> List[Dict[str, Any]]:
    """memory_list 工具处理函数"""
    return memory_manager.retrieve_all()


def memory_check_freshness(key: str, max_days: int = 30) -> Dict[str, Any]:
    """memory_check_freshness 工具处理函数"""
    is_stale = memory_manager.check_freshness(key, max_days)
    return {"key": key, "needs_update": is_stale, "max_days": max_days}



# Anthropic API 工具定义列表
MEMORY_TOOLS = [
    {
        "name": "memory_store",
        "description": "存入记忆,同时记录时间戳",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "记忆键名"
                },
                "content": {
                    "type": "string",
                    "description": "记忆内容"
                }
            },
            "required": ["key", "content"]
        }
    },
    {
        "name": "memory_retrieve",
        "description": "检索指定key的记忆,返回内容和时间戳",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "记忆键名"
                }
            },
            "required": ["key"]
        }
    },
    {
        "name": "memory_list",
        "description": "列出所有记忆的key和时间戳",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "memory_check_freshness",
        "description": "检查记忆是否过期",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "记忆键名"
                },
                "max_days": {
                    "type": "integer",
                    "description": "最大有效期(天),默认30"
                }
            },
            "required": ["key"]
        }
    }
]
