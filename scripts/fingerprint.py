"""部署指纹：从可信 Git 工作树算出**可复算**的产品内容哈希。

指纹 = commit + 逐个文件按 LF 归一后的 sha256 清单哈希；任意一个字节变了都会变，行尾差异不影响结果。

用法（在仓库任意目录执行，Python 3.12+，无第三方依赖）：
    python scripts/fingerprint.py
输出：commit、产品根、文件数、字节数、清单哈希，以及每文件哈希（--files）。

不读取、不输出任何凭据、令牌、密钥路径；只读 Git 已跟踪的产品文件。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
import subprocess
import sys
from pathlib import Path

# 这些目录不是部署包内容：本地虚拟环境、构建产物、缓存。
# `_build_stamp` 是部署时落戳文件（src/../_build_stamp.json），它本身不该进指纹，
# 否则落戳后重算指纹会把自己算进去、造成循环。
_EXCLUDE_MARKERS = ("/.venv/", "egg-info", "__pycache__", "/.pytest_cache/", "_build_stamp")


def _repo_root() -> Path:
    """仓库根。有 git 用 git 的，没有就退成产品根本身。

    为什么要有退路（2026-11-28 实测）：
      **交付给客户的包不带 .git**（git archive 打的，或 tar 打的）。
      客户拿到的目录不是 git 仓库 ⇒ `git rev-parse` 直接报错
      ⇒ 落戳失败 ⇒ 安装器在「部署指纹落戳」这一步中止
      ⇒ **客户根本装不上**（实测卡在这一步）。
      所以这里不能假设一定有 git。
    """
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            text=True, stderr=subprocess.DEVNULL).strip()
        if out:
            return Path(out)
    except Exception:
        pass
    return _product_root()


def _has_git(repo: Path) -> bool:
    """这个目录是不是一个真的 git 仓库（有 .git 且 git 认它）。"""
    if not (repo / ".git").exists():
        return False
    try:
        subprocess.check_output(["git", "rev-parse", "--show-toplevel"],
                                cwd=repo, text=True,
                                stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def _product_root() -> Path:
    """本文件所在目录的上一级即产品根。"""
    return Path(__file__).resolve().parent.parent


# 无 git 时可用的忽略项：与 .gitignore 的条目对齐，保证独立部署根和仓库内嵌目录算出相同的文件清单。
_GITIGNORE_FALLBACK = (
    "_build_stamp.json", ".venv", ".pytest_cache", ".env", ".pepper",
    ".secrets", "evidence", "_backup", "__pycache__",
    "ops/state",              # 可选运行期目录
    ".env.bak-*",             # 环境文件手工备份
    "*.bak", "*.bak-*",       # 手工备份
    "_candidate_manifest.json",
)


def _ignored_by_gitignore(product: Path, rel: str) -> bool:
    """这个路径会不会被 .gitignore 忽略。

    优先问 git 自己（git check-ignore），问不到再按同一组默认忽略项判断。
    无论从 Git 工作树还是独立部署目录计算，文件清单都必须一致。
    """
    if _has_git(product):
        try:
            r = subprocess.run(["git", "check-ignore", "-q", "--", rel],
                               cwd=product, capture_output=True)
            if r.returncode == 0:
                return True
            if r.returncode == 1:
                return False
        except Exception:
            pass
    name = rel.rsplit("/", 1)[-1]
    for pat in _GITIGNORE_FALLBACK:
        if pat.startswith("*"):
            # 通配规则（如 .env.bak-*、*.bak）：对文件名与整条相对路径都试一次。
            # 少了这一步，`.env.bak-20261128-orgid` 这类「前缀同、后缀不同」的
            # 文件会漏网 ⇒ 交付包比仓库多算文件 ⇒ 两边 tree_sha256 不一致。
            if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat):
                return True
            continue
        if name == pat or rel == pat or rel.startswith(pat + "/"):
            return True
    return False


def _walk_files(product: Path) -> list[str]:
    """没有 git 时：遍历产品目录，取「该被跟踪」的文件（产品相对路径）。

    遍历范围必须覆盖产品根下的一切（子目录 + 根目录文件），不能只扫描部分目录；
    做法是遍历整个产品根，按是否应被跟踪过滤（排除忽略项及 .git、虚拟环境、缓存、证据目录等运行期目录）。
    """
    rows: list[str] = []
    skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".secrets",
                 "evidence", "_backup", ".agents", "node_modules"}
    for dp, dns, fns in os.walk(product):
        dns[:] = [d for d in dns if d not in skip_dirs and not d.endswith(".egg-info")]
        for fn in fns:
            p = Path(dp) / fn
            try:
                rel = p.relative_to(product).as_posix()
            except ValueError:
                continue
            if any(m in rel for m in _EXCLUDE_MARKERS):
                continue
            if _ignored_by_gitignore(product, rel):
                continue
            rows.append(rel)
    return sorted(set(rows))


def _tracked_files(repo: Path, product: Path) -> list[str]:
    """产品树里被 git 跟踪的文件，**路径相对产品根**。

    无论项目位于仓库内嵌目录（例如 `products/plan-cube-community/`）还是独立部署根（例如 `/opt/plan-cube-community/`），清单路径都应相对产品根，保证两种布局下可比。
    没有 .git 的分发包（tar 或归档导出）也要能计算：此时遍历目录并按同一组忽略项过滤，不调用 git ls-files。
    """
    if not _has_git(repo):
        return _walk_files(product)

    try:
        rel = product.relative_to(repo).as_posix()
    except ValueError:
        rel = "."
    raw = subprocess.check_output(["git", "ls-files", "-z", rel], cwd=repo)
    prefix = (rel + "/") if rel not in (".", "") else ""
    rows = []
    for item in raw.split(b"\x00"):
        if not item:
            continue
        p = item.decode("utf-8")
        if any(m in p for m in _EXCLUDE_MARKERS):
            continue
        # 去掉仓库前缀，转成产品相对路径
        if prefix and p.startswith(prefix):
            p = p[len(prefix):]
        rows.append(p)
    return sorted(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", action="store_true", help="逐文件打印哈希")
    args = ap.parse_args()

    repo = _repo_root()
    product = _product_root()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo,
                                     text=True).strip()
    rows: list[tuple[str, str, int]] = []
    for rel in _tracked_files(repo, product):
        # rel 是**产品相对路径**（见 _tracked_files 的说明），所以用 product / rel 读。
        data = (product / rel).read_bytes().replace(b"\r\n", b"\n")  # LF 归一
        rows.append((rel, hashlib.sha256(data).hexdigest(), len(data)))
    rows.sort()
    manifest = "".join(f"{r}\t{h}\t{n}\n" for r, h, n in rows).encode("utf-8")
    tree = hashlib.sha256(manifest).hexdigest()

    print(f"commit: {commit}")
    print(f"product_root: {product.relative_to(repo).as_posix()}")
    print(f"files: {len(rows)}")
    print(f"bytes(LF-normalized): {sum(n for _, _, n in rows)}")
    print(f"tree_sha256: {tree}")
    if args.files:
        for rel, h, n in rows:
            print(f"  {h}  {n:>8}  {rel}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
