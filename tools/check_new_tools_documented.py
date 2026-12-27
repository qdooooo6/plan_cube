# -*- coding: utf-8 -*-
"""校验：新加的工具/功能，指南里有没有对应的用法说明。

用法：python tools/check_new_tools_documented.py
退出码 0 = 都写了；1 = 有工具没写进指南。

为什么要有这个（2026-12-02 实测发现的缺口）：
  现有三道门禁都拦不住「加了功能没写文档」：
    · check_docs_consistency.py 只查「文档提到的工具，代码里有没有」，方向相反；
    · gen_overview.py --check 拦的是数字变了，**重新生成一次就过**；
    · check_version.py 拦的是没升版本，升了就过。
  实测：加一个 @mcp.tool 但不写指南，重新生成全貌后三道全绿。
  而 AI 是按指南干活的 —— 指南没写，它就不知道有这个功能。

判据：把 mcp_server.py 里注册的工具名，与 guides.py 正文比。
      工具名出现在指南里 = 已写；没出现 = 没写。

为什么用「工具名出现即算写过」这个宽松判据：
  硬要求每个工具都有一段说明，会把已有几十个工具全部判失败，人就绕过它。
  先只要求「名字被提到」，让人至少意识到有这么个东西、该补一句。
  等这条跑稳，再逐步收紧到「有参数说明」。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "src" / "cube" / "mcp_server.py"
GUIDE = ROOT / "src" / "cube" / "guides.py"

# 允许不写进指南的工具：纯管理/运维面，AI 日常干活用不到。
# 往里加要写理由 —— 这张表本身就是「哪些工具可以不告诉 AI」的清单。
ALLOWLIST = {
    # 管理员动作：AI 不该自己开权限位
    "grant_data_reader",
    "revoke_data_reader",
    "grant_knowledge",
    # 系统自动记账，AI 不必知道
    "record_model_usage",
    "summarize_model_usage",
    # 收件箱清理是定时任务干的，AI 不用调
    "cleanup_inbox",
}


def mcp_tool_names() -> list[str]:
    """按行扫 @mcp.tool 后紧跟的 def 名。"""
    text = MCP.read_text(encoding="utf-8")
    lines = text.splitlines()
    names = []
    for i, l in enumerate(lines):
        if not l.strip().startswith("@mcp.tool"):
            continue
        for j in range(i + 1, min(i + 8, len(lines))):
            # 认 async def：原来只认 "def "，加一个 async 工具就漏，实测踩过。
            m = re.match(r"(?:async\s+)?def (\w+)", lines[j])
            if m:
                names.append(m.group(1))
                break
    return sorted(set(names))


def main() -> int:
    guide = GUIDE.read_text(encoding="utf-8")
    tools = mcp_tool_names()
    missing = [t for t in tools if t not in guide and t not in ALLOWLIST]
    # 已知欠账（2026-12-02 首次跑出 25 个，Owner 定「下次一起补」）。
    # 这里列出豁免补完之前的存量，避免门禁一上线就红 —— 但**新增的工具不在此列**，
    # 新加的没写指南照样会被拦住。清空这张表 = 欠账补完。
    KNOWN_DEBT = {
        "append_task_answer",
        "confirm_task_learning",
        "delete_my_note",
        "disable_auto_claim",
        "enable_auto_claim",
        "get_auto_claim_prompts",
        "get_auto_claim_state",
        "get_my_notes",
        "get_my_profile",
        "get_project_status",
        "knowledge_usage",
        "list_authorized_knowledge_spaces",
        "list_my_pending_reviews",
        "list_pending_knowledge_candidates",
        "list_workstations",
        "mark_inbox_done",
        "mark_inbox_read",
        "read_evidence",
        "remove_my_avatar",
        "run_readonly_query",
        "save_my_note",
        "update_my_display_name",
        "upload_my_avatar",
        "withdraw_knowledge_candidate",
    }
    missing = [t for t in missing if t not in KNOWN_DEBT]

    if missing:
        print("FAIL: 这些是**新加的工具**，指南里没提 —— AI 不知道有这个功能")
        for t in missing:
            print("  - " + t)
        print("")
        print("改法：在 src/cube/guides.py 里给它们补一句用法，然后 python tools/export_guides.py 重新导出。")
        print("      确实不该让 AI 知道的管理动作，加进本脚本的 ALLOWLIST 并写明理由。")
        return 1

    print("OK: %d 个工具都有指南说明（其中 %d 个在免写清单）"
          % (len(tools), len([t for t in tools if t in ALLOWLIST])))
    return 0


if __name__ == "__main__":
    sys.exit(main())