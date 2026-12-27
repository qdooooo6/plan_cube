#!/usr/bin/env python3
"""部署指纹落戳：把「实际部署构建」的 commit 与内容哈希写到产品根。

为什么单独一步、不在 /health 里实时算：
  /health 在**运行时**被调用，那时的工作树可能被改过（热修、手工编辑），
  直接 `git rev-parse HEAD` 会伪标一个和线上代码不一致的 commit。
  所以**部署那一刻**由本脚本算出真实 commit + 内容哈希，落成一个文件；
  /health 只读这个部署时写好的值，不碰 git。落戳文件在 .gitignore 里，
  不进仓库、不随代码漂移。

依赖：fingerprint.py（复用同一套 LF 归一的内容哈希算法，保证 /health 回读的值
与 scripts/fingerprint.py 的 tree_sha256 是同一个算法、同一口径）。

用法（install_instance.sh 在 pip install 之后自动调）：
    python scripts/stamp_build.py
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fingerprint as fp  # noqa: E402


def main() -> int:
    repo = fp._repo_root()
    product = fp._product_root()

    # commit 与 tag：只在**是 git 仓库**时才有。没有 git 的交付包
    # （客户拿到的 tar / git archive 包不带 .git）不能因此失败 ——
    # 落戳的意义是「记下这版是什么」，不是「必须有 git」。
    # 没有 git 时如实写无 git 的标记；内容哈希（tree_sha256）照样算得出，
    # 那个才是**版本可核验**的硬凭据（逐文件内容哈希，与 git 无关）。
    has_git = fp._has_git(repo)
    commit = "no-git"
    version = "0.1.0"
    if has_git:
        try:
            commit = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=repo, text=True,
                stderr=subprocess.DEVNULL).strip()
        except Exception:
            commit = "unknown"
        # 发布版本号：取最近的 tag（v1.2.0 这种）。拿不到就如实写 untagged，
        # 不猜、不拿 commit 前几位冒充版本号——报一个解析不出来的号等于报假版本。
        try:
            tag = subprocess.run(
                ["git", "describe", "--tags", "--abbrev=0"],
                cwd=repo, capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            if tag:
                version = tag
        except Exception:
            pass
    else:
        # 没有 git：从产品代码里的版本常量取发布版本号（同一个来源，不写第二份）
        try:
            init = product / "src" / "cube" / "__init__.py"
            for line in init.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("__version__"):
                    version = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
        except Exception:
            pass

    rows: list[tuple[str, str, int]] = []
    for rel in fp._tracked_files(repo, product):
        # 注意：fp._tracked_files 返回的是**产品相对路径**（2026-11-28 改的，
        # 为了让不同检出布局下指纹一致）。所以要用 product / rel 读文件，
        # 不是 repo / rel —— 后者在 2.1 公司仓库那种深层布局下会读错地方。
        data = (product / rel).read_bytes().replace(b"\r\n", b"\n")  # LF 归一
        rows.append((rel, hashlib.sha256(data).hexdigest(), len(data)))
    rows.sort()
    manifest = "".join(f"{r}\t{h}\t{n}\n" for r, h, n in rows).encode("utf-8")
    tree = hashlib.sha256(manifest).hexdigest()

    stamp = {
        "commit": commit,
        # 是否有 git 仓库：没有 git 的交付包 commit 记 "no-git"，
        # 但 tree_sha256 照样是硬凭据（逐文件内容哈希，与 git 无关）。
        "git_repo": bool(has_git),
        # 发布版本号（来自 git tag）。与代码里的 __version__ 由 ops/check_release.sh 校验。
        "version": version,
        # 部署那一刻的时间戳：这版是什么时候上的，必须可查。
        "stamped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tree_sha256": tree,
        "files": len(rows),
        "stamped_by": "scripts/stamp_build.py",
    }
    out = product / "_build_stamp.json"
    out.write_text(json.dumps(stamp, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"STAMPED {out} commit={commit} version={version} tree_sha256={tree} files={len(rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
