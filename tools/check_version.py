# -*- coding: utf-8 -*-
"""校验版本记录是否完备：版本号、tag、变更记录三者必须对齐。

用法：python tools/check_version.py
退出码 0 = 一致；1 = 有问题。

为什么要有这个：
  原来 check_release.sh 只校验「代码版本 vs tag」两个号相等，
  于是出现这种情况：代码写着 1.2.2，tag 也是 v1.2.2，
  但 v1.2.2 之后又提交了 43 次产品代码改动（含新功能），版本号一直没动。
  两个号相等 ≠ 版本记录是真的。

这个脚本补三件事：
  ① tag 之后有 feat（新功能）提交 → 必须升版本，否则报错；
  ② CHANGELOG.md 必须存在，且顶部有当前版本的条目；
  ③ 版本号必须比 tag 新（研发版走在交付版前面）。

为什么做成脚本而不是写进文档：
  写进文档靠人记，人一定忘。做成门禁，忘了就发不出去。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INIT = ROOT / "src" / "cube" / "__init__.py"
CHANGELOG = ROOT / "CHANGELOG.md"

# 哪些提交类型算「改了值得升版本的东西」。
# 只算会被使用者感知的：feat 新功能、fix 修复。
# docs / chore / refactor / test 不强制升版本 —— 否则每次改文档都要升号，人会绕过它。
RELEASE_RELEVANT = ("feat", "fix")


def sh(*args) -> str:
    try:
        return subprocess.check_output(args, cwd=str(ROOT), text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except Exception:
        return ""


def code_version() -> str:
    text = INIT.read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    return m.group(1) if m else ""


def latest_tag() -> str:
    tag = sh("git", "describe", "--tags", "--abbrev=0")
    return tag


def commits_since(tag: str) -> list[tuple[str, str]]:
    """返回 [(类型, 标题)]，按产品代码路径过滤。"""
    if not tag:
        return []
    out = sh("git", "log", "--oneline", "%s..HEAD" % tag, "--", ".")
    rows = []
    for line in out.splitlines():
        m = re.match(r"^[0-9a-f]+\s+(?:(\w+)(?:\([^)]*\))?:\s*)?(.*)$", line)
        if not m:
            continue
        kind = (m.group(1) or "").strip()
        rows.append((kind, m.group(2).strip()))
    return rows


def changelog_has(version: str) -> bool:
    if not CHANGELOG.exists():
        return False
    text = CHANGELOG.read_text(encoding="utf-8")
    return re.search(r"^##\s*v?%s\b" % re.escape(version), text, re.M) is not None


def main() -> int:
    ver = code_version()
    tag = latest_tag()
    tag_ver = tag[1:] if tag.startswith("v") else tag

    problems = []

    if not ver:
        problems.append("读不到 src/cube/__init__.py 里的 __version__")

    # ① tag 之后有没有「值得升版本」的提交
    rows = commits_since(tag) if tag else []
    relevant = [(k, t) for k, t in rows if k in RELEASE_RELEVANT]
    if tag and relevant and ver == tag_ver:
        problems.append(
            "tag %s 之后有 %d 条 feat/fix 提交，但版本号仍是 %s —— 没升版本。"
            " 真正改了东西就该升号，否则说不清线上跑的是哪一版。"
            " 涉及：%s"
            % (tag, len(relevant), ver,
               "；".join(t[:28] for _, t in relevant[:3]) + ("…" if len(relevant) > 3 else ""))
        )

    # ② 版本号必须比 tag 新（研发走在交付前面）
    if tag and ver and ver != tag_ver:
        try:
            a = tuple(int(x) for x in ver.split("."))
            b = tuple(int(x) for x in tag_ver.split("."))
            if a < b:
                problems.append("代码版本 %s 比 tag %s 还旧 —— 研发版必须走在交付版前面"
                                % (ver, tag_ver))
        except ValueError:
            pass

    # ③ CHANGELOG 必须有当前版本的条目
    if ver and not changelog_has(ver):
        problems.append(
            "CHANGELOG.md 里没有 %s 的条目。"
            " 顶部加一节 ## %s，写清「新功能 / 修复 / 内部整理」三类。"
            " 只写会被人感知的事：重构、改名不写；改了行为、界面、约束必须写。"
            % (ver, ver)
        )

    if problems:
        print("FAIL: 版本记录不完备")
        for p in problems:
            print("  - " + p)
        return 1

    print("OK: 版本记录完备（代码 %s / tag %s / tag 后 %d 条提交，其中 %d 条 feat/fix）"
          % (ver, tag or "无", len(rows), len(relevant)))
    return 0


if __name__ == "__main__":
    sys.exit(main())