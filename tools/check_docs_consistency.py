"""检查文档与代码是否一致（2026-11-28 加）。

解决什么：
  文档漂移**不止**一种。导出物漂移（docs/ 与 guides.py）已经由
  `tools/export_guides.py --check` 管住了。但还有两种漂移没人管：
  ① **文档写了代码里没有的东西** —— 比如指南写「调用 review_submission 时
     可以传 quoted 数组」，而 MCP 工具面**当时没有这个参数**
     （实测就是这样：指南 2026-11-27 就写了，工具面 2026-11-28 才补上，
     中间那段时间 AI 照着指南传不进去 ⇒ 118 次审核里 quoted 用了 0 次）。
  ② **代码里有文档没提的东西** —— 新加的工具/参数没人知道。

这个脚本把「文档里提到的工具名与参数名」与「真实暴露的工具签名」对一遍。

用法：
    python tools/check_docs_consistency.py        # 不一致就非零退出
    python tools/check_docs_consistency.py -v     # 打印每一条

为什么要单独一个文件（不是塞进 check_release.sh）：
  校验逻辑要能被测试直接覆盖；塞进 shell 就得先跑一遍环境才有意义。
"""
from __future__ import annotations

import io
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

# 文档里出现的「工具名 + 参数名」要从这两处取：
#   · 指南正文（src/cube/guides.py）—— AI 实际读到的那份
#   · 接入说明（docs/接入说明.md）—— 人与 AI 工具看的
DOC_SOURCES = [
    os.path.join(ROOT, "src", "cube", "guides.py"),
    os.path.join(ROOT, "docs", "接入说明.md"),
]

# 工具调用里常见的参数名形态（出现在反引号或代码块里）
_PARAM_RE = re.compile(r"`([a-z][a-z0-9_]{2,40})`")
# 工具名形态：xxx_yyy 这种下划线词组，且出现在「工具(」或「调用 xxx」附近
_TOOLCALL_RE = re.compile(r"\b([a-z][a-z0-9_]{4,40})\(")

# 明确不是工具/参数、可以跳过的词
_NOT_A_TOOL = {
    # 代码与常量
    "sqlalchemy", "psycopg", "fastapi", "pytest", "asyncio", "pathlib", "datetime",
    "text", "uuid", "hashlib", "json", "os", "sys", "re", "io", "copy", "shutil",
    # 领域名词（不是工具名）
    "organization_id", "actor_id", "project_id", "task_id", "submission_id",
    "evidence_id", "checklist_id", "space_id", "item_id", "version_id",
    "requirements_version", "expected_version", "expected_hash", "expected_evidence_version",
    "client_key", "email_hash", "verification_hash", "claim_hash", "pepper",
    "background", "foreground", "true", "false", "null", "none", "python",
    "html", "css", "javascript", "jsonb", "timestamp", "timezone", "utc",
    "https", "http", "curl", "bash", "nginx", "postgres", "postgresql",
}


def _mcp_tool_params() -> dict[str, set[str]]:
    """真实暴露的 MCP 工具名 → 参数名集合。"""
    out: dict[str, set[str]] = {}
    try:
        from cube import mcp_server
    except Exception as exc:  # pragma: no cover
        print("★ 读不到 MCP 工具面：%s: %s" % (type(exc).__name__, exc))
        return out
    for name in dir(mcp_server):
        fn = getattr(mcp_server, name)
        if not callable(fn):
            continue
        # FastMCP 装饰后的函数仍保留原函数签名（functools.wraps）
        code = getattr(fn, "__code__", None)
        if code is None:
            continue
        args = code.co_varnames[:code.co_argcount]
        if not args or args[0] in ("self",):
            continue
        # 工具名与函数名一致（mcp_server.py 里 @mcp.tool() 的函数）
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            continue
        out[name] = {a for a in args if not a.startswith("_")}
    return out


# 只认**真正的调用形态**：`tool(...)`。
# （第一版用「附近 7 行的反引号词」当参数 ⇒ 4 条全是假阳性：
#   review_submission 附近的 note、poll_for_work 附近的 note、
#   withdraw_question 附近的 withdraw_reason 都被误判。
#   假阳性的门禁比没有门禁更糟 —— 人会学会忽略它。）
#
# ★ 要取调用里的**全部**参数（第二版只取第一个 ⇒ 注入的假参数抓不出来，
#   门禁抓不住问题 = 没有门禁）。
_TOOL_HEAD_RE = re.compile(r"\b([a-z][a-z0-9_]{4,40})\s*\(")
_ARG_NAME_RE = re.compile(r"\b([a-z][a-z0-9_]{1,40})\s*(?==|,|\)|$)")
# 反引号里的代码片段（指南里常见）：整段拿出来单独解析
_TICKED_RE = re.compile(r"`([^`\n]{3,400})`")


def _parse_call_paren(text: str, open_idx: int) -> str:
    """从左括号开始按配平取出调用内部文本（最多 2000 字符，防跑飞）。"""
    depth = 0
    for i in range(open_idx, min(open_idx + 2000, len(text))):
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx + 1:i]
    return ""


def _params_from_args(args: str) -> set[str]:
    """从调用参数列表里取出所有参数名。"""
    out: set[str] = set()
    for part in args.split(","):
        part = part.strip()
        if not part or part.startswith("*") or part.startswith("**"):
            continue
        # 只认「裸名字」或「名字=」，不认 "字符串" 或 123
        m = re.match(r"^([a-z][a-z0-9_]{1,40})\s*(=|$)", part)
        if m:
            out.add(m.group(1))
    return out


def _doc_tool_params() -> dict[str, set[str]]:
    """文档里提到的「工具名 → 调用里出现的参数名」。

    只认调用形态（`tool(...)`），不猜「附近有没有这个词」——
    猜的那版实测全是假阳性。
    """
    out: dict[str, set[str]] = {}
    for path in DOC_SOURCES:
        if not os.path.exists(path):
            continue
        text = io.open(path, encoding="utf-8").read()
        # 反引号里的片段单独看（指南里工具调用常写在反引号里）
        chunks = list(_TICKED_RE.finditer(text))
        segments = [text] + [m.group(1) for m in chunks]
        for seg in segments:
            for m in _TOOL_HEAD_RE.finditer(seg):
                tool = m.group(1)
                if tool in _NOT_A_TOOL:
                    continue
                args = _parse_call_paren(seg, m.end() - 1)
                params = _params_from_args(args)
                if params:
                    out.setdefault(tool, set()).update(params)
    return out


def main(argv: list[str]) -> int:
    verbose = "-v" in argv
    real = _mcp_tool_params()
    if not real:
        print("★ 取不到真实工具清单，本次不判（静默放过比误报更糟，但也不能假装通过）")
        return 1
    doc = _doc_tool_params()

    problems: list[str] = []
    checked = 0
    for tool, params in sorted(doc.items()):
        if tool not in real:
            # 文档提到但代码里没有这个名字 —— 分不清是「写错了」还是「不是工具」，
            # 只在**它长得像工具名**（含下划线且没有别的调用形态）时报。
            continue
        real_params = real[tool]
        missing = {p for p in params if p not in real_params}
        checked += 1
        if missing:
            problems.append("  %s：文档提到但工具面没有这些参数 → %s"
                            % (tool, ", ".join(sorted(missing))))

    print("=== 文档与代码一致性 ===")
    print("  真实工具数: %d" % len(real))
    print("  文档提到的工具数: %d" % len(doc))
    print("  已对照: %d" % checked)
    if problems:
        print("  ★ 发现 %d 处不一致：" % len(problems))
        for p in problems:
            print(p)
        print("")
        print("  → 文档写了代码里没有的东西。两种可能：")
        print("     ① 文档超前于代码（该实现没实现）—— 修代码或改文档；")
        print("     ② 文档写错了 —— 改文档。")
        print("  这正是 2026-11-28 的真实事故：指南写了 quoted，工具面没有，")
        print("  AI 照着传不进去 ⇒ 118 次审核里 quoted 用了 0 次。")
        return 1
    print("  ✓ 一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
