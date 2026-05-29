"""文件操作工具模块"""

import os
import re
import hashlib
from pathlib import Path
from typing import Optional, List




def resolve_report_path(jd_file_path: str, resume_file_path: str = "data/resume/resume.txt") -> str:
    jd_stem = Path(jd_file_path).stem
    resume_stem = Path(resume_file_path).stem
    short_id = hashlib.md5(f"{jd_stem}_{resume_stem}".encode()).hexdigest()[:5]
    return f"output/reports/{jd_stem}_{resume_stem}_{short_id}.md"

# 项目已知的目录前缀，用于路径纠错
KNOWN_PREFIXES = ["data/jd/", "data/", "skills/", "output/reports/", "output/", "tasks/", "memory/"]


def resolve_path(path: str) -> str:
    """
    路径纠错：如果路径不存在，尝试补全已知前缀
    Args:
        path: 原始路径
    Returns:
        修正后的路径
    """
    # 去掉开头的 ./
    path = path.lstrip("./")

    # 路径存在，直接返回
    if os.path.exists(path):
        return path

    # 文件不存在，尝试路径纠错
    # 尝试补全已知前缀
    for prefix in KNOWN_PREFIXES:
        candidate = os.path.join(prefix, path)
        if os.path.exists(candidate):
            return candidate

    # 返回原始路径，让后续报错处理
    return path


def parse_latex(text: str) -> str:
    """
    解析 LaTeX 文件，提取纯文本内容

    Args:
        text: LaTeX 源文本

    Returns:
        纯文本内容
    """
    # 删除 % 开头的注释行
    text = re.sub(r'%.*', '', text)
    # 删除 \usepackage{}、\documentclass{}、\setlength{} 等环境命令（含可选参数 [...]）
    text = re.sub(r'\\(?:usepackage|documentclass|setlength|newcommand|renewcommand|begin|end|vspace|hspace|hfill|noindent|centering)\s*(?:\[[^\]]*\])?\s*\{[^}]*\}', '', text)
    # 删除 \begin{}、\end{} 带参数的形式
    text = re.sub(r'\\(?:begin|end)\s*\{[^}]*\}', '', text)
    # 删除 \textbf{}、\textit{}、\emph{} 等格式命令，保留花括号内的文字
    text = re.sub(r'\\(?:textbf|textit|emph|text|textrm|textsf|texttt|underline|boldsymbol|mathbf|mathit|mathcal)\s*\{([^}]*)\}', r'\1', text)
    # 删除 \item 等列表命令
    text = re.sub(r'\\item\s*', '', text)
    # 删除 \includegraphics 等命令
    text = re.sub(r'\\includegraphics\s*(?:\[[^\]]*\])?\s*\{[^}]*\}', '', text)
    # 删除 \\ 换行符，替换为空格
    text = text.replace('\\\\', ' ')
    # 删除其他 \command（通用处理）
    text = re.sub(r'\\[a-zA-Z]+\s*', ' ', text)
    # 删除方括号内的格式参数残留：[11pt,a4paper]、[margin=1.5cm]、[itemize] 等
    text = re.sub(r'\[[^\]]*\]', '', text)
    # 删除残留的花括号
    text = re.sub(r'[{}]', '', text)
    # 删除表格列格式定义：@l @r@、|Y|Y|Y| 等
    text = re.sub(r'@[lcr]|@\s*[lcr]|\|[A-Z]\|', '', text)
    # 删除尺寸参数残留：[t]0.75、[t]0.55 等
    text = re.sub(r'^\s*\[t\][\d.]+\s*$', '', text, flags=re.MULTILINE)
    # 删除单独成行的数字
    text = re.sub(r'^\s*[\d.]+\s*$', '', text, flags=re.MULTILINE)
    # 删除 multirow 残留：2*初试成绩、2-6 等
    text = re.sub(r'^\s*\d+[\*\-]\d*', '', text, flags=re.MULTILINE)
    # 删除多余空格
    text = re.sub(r'[ \t]+', ' ', text)
    # 删除每行首尾空格
    text = re.sub(r'^\s+|\s+$', '', text, flags=re.MULTILINE)
    # 删除多余空行，保留单个空行
    text = re.sub(r'\n\s*\n+', '\n\n', text)
    return text.strip()


def read_file(file_path: str) -> Optional[str]:
    """
    读取文件内容（自动修正路径）

    Args:
        file_path: 文件路径

    Returns:
        文件内容字符串，失败返回 None
    """
    try:
        file_path = file_path.replace("\\", "/")
        # 路径自动修正
        file_path = resolve_path(file_path)

        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()
        # 如果是 .tex 文件或内容包含 \documentclass，自动解析 LaTeX
        if file_path.endswith('.tex') or '\\documentclass' in content:
            content = parse_latex(content)
        return content
    except Exception as e:
        print(f"读取文件失败: {e}")
        return None


def write_file(file_path: str, content: str) -> str:
    """
    写入文件内容

    Args:
        file_path: 文件路径
        content: 要写入的内容

    Returns:
        实际写入的文件路径
    """
    file_path = file_path.replace("\\", "/")
    try:
        os.makedirs(os.path.dirname(file_path), exist_ok=True)

        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(content)
        return file_path
    except Exception as e:
        print(f"写入文件失败: {e}")
        return file_path


def write_report(jd_file_path: str, resume_file_path: str, content: str) -> str:
    """写入分析报告，路径由系统自动生成，相同输入始终生成相同路径"""
    real_path = resolve_report_path(jd_file_path, resume_file_path)
    return write_file(real_path, content)


def list_files(directory: str, extension: Optional[str] = None) -> List[str]:
    """
    列出目录下的文件（自动修正路径）

    Args:
        directory: 目录路径
        extension: 文件扩展名过滤（如 '.txt'），None 表示不过滤

    Returns:
        文件路径列表
    """
    try:
        # 路径自动修正
        directory = resolve_path(directory)

        files = []
        for root, dirs, filenames in os.walk(directory):
            for filename in filenames:
                if extension is None or filename.endswith(extension):
                    files.append(os.path.join(root, filename))
        return files
    except Exception as e:
        print(f"列出文件失败: {e}")
        return []



# Anthropic API 工具定义列表
FILE_TOOLS = [
    {
        "name": "read_file",
        "description": "读取文件内容",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "文件路径"
                }
            },
            "required": ["file_path"]
        }
    },
    {
        "name": "write_file",
        "description": "写入文件内容",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "文件路径"
                },
                "content": {
                    "type": "string",
                    "description": "要写入的内容"
                }
            },
            "required": ["file_path", "content"]
        }
    },
    {
        "name": "write_report",
        "description": "将分析报告写入 output/reports/ 目录，文件路径由系统自动生成",
        "input_schema": {
            "type": "object",
            "properties": {
                "jd_file_path": {
                    "type": "string",
                    "description": "JD 文件路径，如 data/jd/jd1.txt"
                },
                "resume_file_path": {
                    "type": "string",
                    "description": "简历文件路径，如 data/resume/resume.txt"
                },
                "content": {
                    "type": "string",
                    "description": "报告内容"
                }
            },
            "required": ["jd_file_path", "resume_file_path", "content"]
        }
    },
    {
        "name": "list_files",
        "description": "列出目录下的文件",
        "input_schema": {
            "type": "object",
            "properties": {
                "directory": {
                    "type": "string",
                    "description": "目录路径"
                },
                "extension": {
                    "type": "string",
                    "description": "文件扩展名过滤（如 '.txt'），不传表示不过滤"
                }
            },
            "required": ["directory"]
        }
    }
]
