"""任务规划管理模块"""

import os
import uuid
import json
import threading
from datetime import datetime
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, asdict, field
from enum import Enum


class TaskStatus(Enum):
    """任务状态枚举"""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"


@dataclass
class Task:
    """任务数据类"""
    id: str
    description: str
    status: TaskStatus
    depends_on: List[str]

    execution_mode: str = "sync"
    result: Optional[str] = None
    jd_path: Optional[str] = None
    resume_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            "id": self.id,
            "description": self.description,
            "status": self.status.value,
            "depends_on": self.depends_on,
            "execution_mode": self.execution_mode,
            "result": self.result,
            "jd_path": self.jd_path,
            "resume_path": self.resume_path,
        }


class TodoManager:
    """任务规划管理器"""

    def __init__(self, persist_file: str = "tasks/task_graph.json"):
        """
        初始化任务管理器

        Args:
            persist_file: 持久化文件路径，默认 tasks/task_graph.json
        """
        self.persist_file = persist_file
        self.tasks: Dict[str, Task] = {}
        self.created_at: Optional[str] = None
        self.updated_at: Optional[str] = None
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(self.persist_file), exist_ok=True)
        self._load_from_file()

    def _load_from_file(self):
        """从文件加载任务列表"""
        if not os.path.exists(self.persist_file):
            return

        try:
            with open(self.persist_file, 'r', encoding='utf-8') as f:
                data = json.load(f)

            self.created_at = data.get("created_at")
            self.updated_at = data.get("updated_at")

            for task_data in data.get("tasks", []):
                task = Task(
                    id=task_data["id"],
                    description=task_data["description"],
                    status=TaskStatus(task_data["status"]),
                    depends_on=task_data.get("depends_on", []),
                    execution_mode=task_data.get("execution_mode", "sync"),
                    result=task_data.get("result"),
                    jd_path=task_data.get("jd_path"),
                    resume_path=task_data.get("resume_path"),
                )
                self.tasks[task.id] = task
        except Exception as e:
            print(f"加载任务文件失败: {e}")

    def reset(self):
        """重置所有任务（加锁）"""
        with self._lock:
            self.tasks = {}
            self.created_at = None
            self._save_to_file_unlocked()

    def _save_to_file_unlocked(self):
        """保存任务列表到文件（调用方需自行持锁）"""
        now = datetime.now().isoformat()
        if self.created_at is None:
            self.created_at = now
        self.updated_at = now

        data = {
            "tasks": [task.to_dict() for task in self.tasks.values()],
            "created_at": self.created_at,
            "updated_at": self.updated_at
        }

        with open(self.persist_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def _save_to_file(self):
        """保存任务列表到文件（加锁版本，供外部调用）"""
        with self._lock:
            self._save_to_file_unlocked()

    def create_task(self, description: str, depends_on: Optional[List[str]] = None,
                    execution_mode: str = "sync",
                    jd_path: Optional[str] = None,
                    resume_path: Optional[str] = None) -> Dict[str, Any]:
        """
        创建任务

        Args:
            description: 任务描述
            depends_on: 依赖的任务ID列表
            execution_mode: 执行模式 (sync/async)
            jd_path: JD 文件路径
            resume_path: 简历文件路径

        Returns:
            任务信息字典
        """
        with self._lock:
            task_id = str(uuid.uuid4())[:8]
            task = Task(
                id=task_id,
                description=description,
                status=TaskStatus.PENDING,
                depends_on=depends_on or [],
                execution_mode=execution_mode,
                jd_path=jd_path,
                resume_path=resume_path,
            )
            self.tasks[task_id] = task
            self._save_to_file_unlocked()
            return task.to_dict()

    def update_task_status(self, task_id: str, status: str) -> Dict[str, Any]:
        """
        更新任务状态

        Args:
            task_id: 任务ID
            status: 新状态 (pending/in_progress/done/failed)

        Returns:
            更新后的任务信息字典
        """
        with self._lock:
            if task_id not in self.tasks:
                return {"error": f"任务 {task_id} 不存在"}

            try:
                task_status = TaskStatus(status)
            except ValueError:
                return {"error": f"无效的状态: {status}"}

            self.tasks[task_id].status = task_status
            self._save_to_file_unlocked()
            return self.tasks[task_id].to_dict()

    def update_task_result(self, task_id: str, result: str) -> Dict[str, Any]:
        """
        写入任务执行结果

        Args:
            task_id: 任务ID
            result: 执行结果（结论或质检问题清单）

        Returns:
            更新后的任务信息字典
        """
        with self._lock:
            if task_id not in self.tasks:
                return {"error": f"任务 {task_id} 不存在"}

            self.tasks[task_id].result = result
            self._save_to_file_unlocked()
            return self.tasks[task_id].to_dict()

    def find_task_by_files(self, jd_path: str, resume_path: str) -> Optional[Task]:
        """
        通过 JD 和简历路径精确查找对应 task

        Args:
            jd_path: JD 文件路径
            resume_path: 简历文件路径

        Returns:
            匹配的 Task 对象，不存在返回 None
        """
        with self._lock:
            for task in self.tasks.values():
                if task.jd_path == jd_path and task.resume_path == resume_path:
                    return task
            return None

    def get_all_tasks(self) -> List[Dict[str, Any]]:
        """
        获取所有任务

        Returns:
            所有任务的字典列表
        """
        with self._lock:
            return [task.to_dict() for task in self.tasks.values()]

    def get_pending_tasks(self) -> List[Dict[str, Any]]:
        """
        获取待处理任务

        Returns:
            待处理任务的字典列表
        """
        with self._lock:
            return [
                task.to_dict()
                for task in self.tasks.values()
                if task.status in [TaskStatus.PENDING, TaskStatus.IN_PROGRESS]
            ]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        获取单个任务

        Args:
            task_id: 任务ID

        Returns:
            任务信息字典，不存在返回 None
        """
        with self._lock:
            if task_id in self.tasks:
                return self.tasks[task_id].to_dict()
            return None


# 创建全局实例
todo_manager = TodoManager()


# 工具处理函数（参数名必须与工具定义的 input_schema 字段名完全一致）
def create_task(description: str, depends_on: Optional[List[str]] = None,
                execution_mode: str = "sync",
                jd_path: Optional[str] = None,
                resume_path: Optional[str] = None) -> Dict[str, Any]:
    """
    创建任务工具处理函数

    Args:
        description: 任务描述
        depends_on: 依赖的任务ID列表
        execution_mode: 执行模式 (sync/async)
        jd_path: JD 文件路径
        resume_path: 简历文件路径

    Returns:
        任务信息字典
    """
    return todo_manager.create_task(description, depends_on, execution_mode, jd_path, resume_path)


def update_task_status(task_id: str, status: str) -> Dict[str, Any]:
    """
    更新任务状态工具处理函数

    Args:
        task_id: 任务ID
        status: 新状态 (pending/in_progress/done)

    Returns:
        更新后的任务信息字典
    """
    return todo_manager.update_task_status(task_id, status)


def get_all_tasks() -> List[Dict[str, Any]]:
    """
    获取所有任务工具处理函数

    Returns:
        所有任务的字典列表
    """
    return todo_manager.get_all_tasks()



# Anthropic API 工具定义列表
TODO_TOOLS = [
    {
        "name": "create_task",
        "description": "创建任务",
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "任务描述"
                },
                "depends_on": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "依赖的任务ID列表"
                }
            },
            "required": ["description"]
        }
    },
    {
        "name": "update_task_status",
        "description": "更新任务状态",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "任务ID"
                },
                "status": {
                    "type": "string",
                    "description": "新状态 (pending/in_progress/done/failed)"
                }
            },
            "required": ["task_id", "status"]
        }
    },
    {
        "name": "get_all_tasks",
        "description": "获取所有任务",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    }
]
