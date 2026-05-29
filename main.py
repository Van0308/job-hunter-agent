"""主入口文件 - Job Hunter Agent"""

import os
import json
import time
from datetime import datetime
from agent import agent_loop
from tools.file_tools import read_file
from tools.memory_tools import memory_list, memory_manager
from tools.todo_manager import get_all_tasks
from tools.skill_manager import list_skills

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def handle_command(user_input: str):
    """处理斜杠命令"""
    parts = user_input.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1] if len(parts) > 1 else ""

    if cmd == "/help":
        print("可用命令：")
        print("  /read <路径>        读取并打印文件内容")
        print("  /memory             查看所有记忆")
        print("  /tasks              查看任务列表")
        print("  /skills             查看技能列表")
        print("  /clear_memory       清空记忆库")
        print("  /clear_output       清空所有产出（报告/评估/统计/对话记录/记忆/任务）")
        print("  /clear_history      清空对话历史")
        print("  /help               显示帮助")
        print("  quit / q            退出程序")

    elif cmd == "/read":
        if not arg:
            print("用法：/read <文件路径>")
            return
        content = read_file(arg)
        if content is None:
            print(f"无法读取文件: {arg}")
        else:
            print(content)

    elif cmd == "/memory":
        memories = memory_list()
        if not memories:
            print("记忆库为空")
        else:
            for m in memories:
                print(f"[{m['key']}] {m['timestamp']}")
                print(f"  {m['content'][:100]}...")
                print()

    elif cmd == "/tasks":
        tasks = get_all_tasks()
        if not tasks:
            print("任务列表为空")
        else:
            for t in tasks:
                print(f"[{t['id']}] {t['status']} - {t['description']}")

    elif cmd == "/skills":
        skills = list_skills()
        if not skills:
            print("没有可用技能")
        else:
            for s in skills:
                print(f"  - {s}")

    elif cmd == "/clear_memory":
        memory_manager._save({})
        print("记忆库已清空")

    elif cmd == "/clear_output":
        dirs_to_clean = [
            os.path.join(BASE_DIR, "output", "reports"),
            os.path.join(BASE_DIR, "output", "evals"),
            os.path.join(BASE_DIR, "output", "final"),
            os.path.join(BASE_DIR, "output", "stats"),
            os.path.join(BASE_DIR, ".transcripts"),
        ]
        files_to_clean = [
            os.path.join(BASE_DIR, "tasks", "task_graph.json"),
            os.path.join(BASE_DIR, "memory", "knowledge.json"),
        ]

        total = 0
        for d in dirs_to_clean:
            if os.path.isdir(d):
                for f in os.listdir(d):
                    fp = os.path.join(d, f)
                    if os.path.isfile(fp):
                        os.remove(fp)
                        total += 1

        for fp in files_to_clean:
            if os.path.isfile(fp):
                if fp.endswith("task_graph.json"):
                    with open(fp, "w", encoding="utf-8") as f:
                        json.dump({"tasks": []}, f, ensure_ascii=False, indent=2)
                elif fp.endswith("knowledge.json"):
                    with open(fp, "w", encoding="utf-8") as f:
                        json.dump({}, f)
                total += 1

        print(f"已清空所有产出（{total} 项）")

    else:
        print(f"未知命令: {cmd}，输入 /help 查看可用命令")


def main():
    """主函数 - 接收用户输入并调用 agent_loop"""
    print("Job Hunter Agent 已启动")
    print("输入 'quit' 或 'q' 退出，输入 /help 查看命令")
    print("-" * 50)

    conversation_history = []  # 新增：跨轮次对话历史
    session_id = datetime.now().strftime("%Y%m%d_%H%M%S")  # 会话 ID，整个运行期间保持不变

    while True:
        try:
            user_input = input("\n用户: ").strip()
            if not user_input:
                continue
            if user_input.lower() in ['quit', 'q']:
                print("再见！")
                break
            if user_input.startswith("/"):
                if user_input.strip() == "/clear_history":
                    conversation_history = []
                    print("对话历史已清空")
                else:
                    handle_command(user_input)
                continue
            # 调用 agent_loop 处理用户输入
            print("Job Hunter Agent: 收到输入，开始处理...")
            t_start = time.time()
            conversation_history = agent_loop(user_input, conversation_history, session_id)  # 改动：传入并接收历史
            elapsed = time.time() - t_start
            print(f"\n⏱️  本次耗时: {elapsed:.1f}s")

        except KeyboardInterrupt:
            print("\n\n已中断")
            break
        except Exception as e:
            print(f"错误: {e}")


if __name__ == "__main__":
    main()
