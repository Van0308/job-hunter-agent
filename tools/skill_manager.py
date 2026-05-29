"""技能管理模块"""

import os
from typing import List, Dict, Any, Optional


class SkillManager:
    """技能管理器"""

    def __init__(self, skills_dir: str = "./skills"):
        """
        初始化技能管理器

        Args:
            skills_dir: skills 目录路径，默认 ./skills
        """
        self.skills_dir = skills_dir

        # 确保目录存在
        if not os.path.exists(self.skills_dir):
            os.makedirs(self.skills_dir, exist_ok=True)

    def list_skills(self) -> List[str]:
        """
        列出 skills 目录下所有 md 文件名

        Returns:
            md 文件名列表（不含路径）
        """
        try:
            if not os.path.exists(self.skills_dir):
                return []

            skills = []
            for filename in os.listdir(self.skills_dir):
                if filename.endswith('.md'):
                    skills.append(filename)
            return sorted(skills)
        except Exception as e:
            print(f"列出技能失败: {e}")
            return []

    def load_skill(self, skill_name: str) -> Optional[str]:
        """
        读取指定技能文档内容（自动补全后缀和模糊匹配）

        Args:
            skill_name: 技能文件名（如 'jd_analysis' 或 'jd_analysis.md'）

        Returns:
            技能文档内容字符串，失败返回 None
        """
        try:
            # 如果没有 .md 后缀，自动补全
            if not skill_name.endswith('.md'):
                skill_name += '.md'

            # 构建完整路径
            file_path = os.path.join(self.skills_dir, skill_name)

            # 直接匹配
            if os.path.exists(file_path):
                with open(file_path, 'r', encoding='utf-8') as f:
                    return f.read()

            # 模糊匹配：检查文件名是否包含关键词
            available = self.list_skills()
            for s in available:
                if skill_name.replace('.md', '') in s.replace('.md', ''):
                    fuzzy_path = os.path.join(self.skills_dir, s)
                    with open(fuzzy_path, 'r', encoding='utf-8') as f:
                        return f.read()

            return None
        except Exception as e:
            print(f"加载技能失败: {e}")
            return None


# 创建全局实例
skill_manager = SkillManager()


# 工具处理函数（参数名必须与工具定义的 input_schema 字段名完全一致）
def list_skills() -> List[str]:
    """
    列出技能工具处理函数

    Returns:
        md 文件名列表
    """
    return skill_manager.list_skills()


def load_skill(skill_name: str) -> Optional[str]:
    """
    加载技能工具处理函数

    Args:
        skill_name: 技能文件名

    Returns:
        技能文档内容字符串
    """
    return skill_manager.load_skill(skill_name)


# Anthropic API 工具定义列表
SKILL_TOOLS = [
    {
        "name": "list_skills",
        "description": "列出 skills 目录下所有 md 文件名",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "load_skill",
        "description": "读取指定技能文档内容",
        "input_schema": {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "技能文件名（如 'jd_analysis.md'）"
                }
            },
            "required": ["skill_name"]
        }
    }
]
