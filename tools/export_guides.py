"""把工作指南导出成文件（唯一来源是 guides.py）。

用法：
    python tools/export_guides.py            # 导出（覆盖 docs/ 下那几个文件）
    python tools/export_guides.py --check    # 只检查：文档和 guides.py 是否一致，不一致就非零退出

为什么要有 --check：文档必须**唯一**。手改 docs/ 下的文件会造出第二份真相，
下次导出就覆盖掉，中间这段时间读文档的人看到的是错的。把它挂到发版前跑一次即可。
"""
import os
import sys

sys.path.insert(0, "src")

from cube import guides

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")

HEADER = (
    "<!-- 本文件由 tools/export_guides.py 从 src/cube/guides.py 导出，请勿手改。"
    "要改内容就改 guides.py 再重新导出。 -->\n\n"
)


def role_sop_appendix() -> str:
    parts = ["\n\n---\n\n# 附一：按工位的角色 SOP\n",
             "> AI 实际读指南时，会按它当前承担的有效工位自动追加对应这一段。\n"]
    for key in guides.ROLE_SOP_ORDER:
        body = guides.ROLE_SOPS.get(key) or ""
        label = guides.ROLE_LABELS.get(key) or key
        parts.append(f"\n## {label}（{key}）\n{body}\n")
    return "".join(parts)


def knowledge_sop_appendix() -> str:
    return ("\n\n---\n\n# 附二：知识维护 SOP\n"
            "> 适用对象：知识管理员，以及任何持有效知识授权的身份。\n\n"
            + guides.KNOWLEDGE_MAINT_SOP + "\n")


def build_files() -> dict:
    return {
        "AI-工作指南.md": guides.AI_GUIDE + role_sop_appendix() + knowledge_sop_appendix(),
        "使用指引-管理员.md": guides.HUMAN_ADMIN_GUIDE,
        "使用指引-员工.md": guides.HUMAN_MEMBER_GUIDE,
        # 2026-11-28 纳入导出：这份原先是**手写的独立文件**，
        # 而 guides.py 里已有同一份正文（KNOWLEDGE_MAINT_SOP，
        # AI-工作指南.md 的「附二」就是它）⇒ 仓库里同一件事有两份正文，
        # 改一处忘另一处必然漂移。⇒ 唯一来源收到 guides.py。
        "知识维护SOP.md": ("# 知识维护 SOP（低风险元数据维护 · 重复／过期／冲突 · 例��）\n\n"
                          + guides.KNOWLEDGE_MAINT_SOP + "\n"),
    }


def main(argv: list[str]) -> int:
    check_only = "--check" in argv
    os.makedirs(OUT_DIR, exist_ok=True)
    drift = []
    for name, body in build_files().items():
        path = os.path.join(OUT_DIR, name)
        expected = HEADER + body
        if check_only:
            actual = ""
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    actual = fh.read()
            if actual != expected:
                drift.append(name)
            continue
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(expected)
        print(f"written {path} ({len(body)} chars)")
    if check_only:
        if drift:
            print("文档与 guides.py 不一致（请重新导出，不要手改）：")
            for name in drift:
                print(f"  - {name}")
            return 1
        print(f"docs 与 guides.py 一致（guide version {guides.GUIDE_VERSION}）")
        return 0
    print(f"guide version: {guides.GUIDE_VERSION}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
