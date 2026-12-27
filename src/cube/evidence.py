"""成果证据：受控文件存储 + 内容哈希 + 归属校验。

硬约束（冻结计划 §2.4）：物理文件单独保存，数据库保存来源/hash/权限元数据。

安全说明（独立复核 #468 SEC-02 / SEC-05 后重写）：

原来的两道防线都有问题——
1. 落盘取 basename，但数据库里存的 `storage_path` 是调用方给的原始 filename，
   于是「落盘安全、记录不安全」：上传 `../../org-b-secret/ev-X/t.txt` 时，
   磁盘上写的是 basename，读的时候却按原始路径拼。
2. 读取用 `str(target).startswith(str(base))` 做前缀校验。
   这是字符串前缀，不是路径边界：base=`/data/org-a` 时，
   `/data/org-a-secret/...` 同样以 `/data/org-a` 开头，直接绕过。

现在：落盘名与入库路径用**同一个**清洗结果；读取用结构化路径边界判断，
并且要求文件必须落在 `base/<evidence_id>/` 这一个目录内。

v1.2.2（F1｜大成果 MCP 正文无续读）：读取层新增**受控分段**能力。
分段**不放松任何一道校验**——编号格式、路径形状、目录边界、存在性、整篇哈希
全都照旧执行；只把「一次返回多少字节」从「要么全文、要么拒绝」改成
「有界的一段 + 续读位置」。单次上限仍然在（_MAX_CHUNK_BYTES）。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from pathlib import Path, PurePosixPath

from .auth import CubeError

# 文件名里不允许出现的字符（含 Windows/Unix 两种分隔符与控制字符）
_FORBIDDEN = re.compile(r'[\x00-\x1f<>:"|?*\\/]')
# 只留常见的安全字符集之外的都编码为下划线；保留中文
_DANGEROUS_NAMES = {"", ".", ".."}
_MAX_NAME = 120

# 分段读取时**单次返回**的字节上限（硬上限）。
# 分段不是「取消大小限制」：一次仍然只给这么多，多了要按 next_offset 续读。
_MAX_CHUNK_BYTES = 524288  # 512 KiB


def safe_filename(raw: str) -> str:
    """把调用方给的文件名压成**单段**安全名。

    危险文件名（路径穿越、空名、`.` / `..`、控制字符、Windows 保留符）
    一律明确拒绝，不做「悄悄改掉」——调用方需要知道自己传错了什么。
    """
    name = unicodedata.normalize("NFKC", raw or "").strip()
    name = name.replace("\n", " ").replace("\r", " ")
    if name in _DANGEROUS_NAMES:
        raise CubeError("INVALID_ARGUMENT", "文件名不能为空，也不能是 . 或 ..")
    if _FORBIDDEN.search(name):
        raise CubeError("INVALID_ARGUMENT", "文件名不得包含路径分隔符或控制字符")
    if len(name) > _MAX_NAME:
        name = name[:_MAX_NAME]
    # 只允许 basename：即便前面又混进了别的分隔符，这里也不会留下多段
    name = PurePosixPath(name).name
    if name in _DANGEROUS_NAMES:
        raise CubeError("INVALID_ARGUMENT", "文件名不合法")
    return name


def store_evidence(root: str, organization_id: str, filename: str, content: bytes) -> tuple[str, str, int, str]:
    """返回 (evidence_id, sha256, byte_size, storage_path)。

    storage_path 由**本函数**生成并原样返回给调用方入库，
    保证「落盘用的路径」和「记录的路径」永远是同一个，不给两者不一致留机会。
    """
    safe_name = safe_filename(filename)
    digest = hashlib.sha256(content).hexdigest()
    evidence_id = f"ev-{uuid.uuid4().hex[:16]}"
    org_dir = Path(root) / organization_id / evidence_id
    org_dir.mkdir(parents=True, exist_ok=True)

    target = org_dir / safe_name
    # 只允许直接写在 evidence_id 目录下的一个文件，不允许子目录
    if target.parent != org_dir or target.name != safe_name:
        raise CubeError("INVALID_ARGUMENT", "文件名不合法")
    target.write_bytes(content)
    return evidence_id, digest, len(content), f"{evidence_id}/{safe_name}"


def _resolve_target(root: str, organization_id: str, evidence_id: str,
                    storage_path: str) -> Path:
    """路径安全四层校验的前三层 + 存在性。判定与原 read_evidence **逐字一致**。

    单独抽出来，是为了让「整篇读取」与「分段读取」走**同一套**路径安全检查，
    不给分段留一条更松的旁路。
    """
    # ① evidence_id 必须是本系统生成的格式，不接受外部拼出来的
    if not re.fullmatch(r"ev-[0-9a-f]{16}", evidence_id or ""):
        raise CubeError("FORBIDDEN", "证据编号不合法")

    base = (Path(root) / organization_id).resolve()
    # ② 只认 "<evidence_id>/<单段文件名>" 这一种形状
    rel = PurePosixPath(storage_path or "")
    if len(rel.parts) != 2 or rel.parts[0] != evidence_id:
        raise CubeError("FORBIDDEN", "证据路径不合法")

    target = (base / rel).resolve()
    # ③ 结构化边界判断：`/data/org-a-secret` 不是 `/data/org-a` 的子目录
    if base != target and base not in target.parents:
        raise CubeError("FORBIDDEN", "证据路径越界")
    # ④ 必须在 base/<evidence_id>/ 之内
    ev_dir = (base / evidence_id).resolve()
    if target.parent != ev_dir:
        raise CubeError("FORBIDDEN", "证据路径越界")
    # ⑤ 文件必须真的在
    if not target.is_file():
        raise CubeError("NOT_FOUND", "证据文件不存在")
    return target


def _assert_hash(data: bytes, expected_hash: str | None) -> None:
    """哈希校验：算的是**实际读出来的字节**的 sha256。

    expected_hash 为 None 时不校验（原行为）；分段读取也走这一条，
    校验的永远是**整篇**，不是某一段。
    """
    if expected_hash is None:
        return
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_hash:
        raise CubeError(
            "EVIDENCE_TAMPERED",
            "成果文件内容与登记时的哈希不一致，已拒绝返回；请联系管理员核对",
        )


def _slice_bounds(total: int, offset: int, max_bytes: int | None) -> tuple[int, int]:
    """算出本段在整篇里的字节区间 [start, end)。"""
    try:
        start = int(offset)
    except (TypeError, ValueError):
        raise CubeError("INVALID_ARGUMENT", "offset 必须是整数")
    if start < 0:
        raise CubeError("INVALID_ARGUMENT", "offset 不能为负数")
    if start > total:
        raise CubeError("INVALID_ARGUMENT", f"offset 超出成果长度（全文 {total} 字节）")
    if max_bytes is None:
        limit = _MAX_CHUNK_BYTES
    else:
        try:
            limit = int(max_bytes)
        except (TypeError, ValueError):
            raise CubeError("INVALID_ARGUMENT", "max_bytes 必须是整数")
    limit = max(1, min(limit, _MAX_CHUNK_BYTES))
    end = min(total, start + limit)
    return start, end


def _read_segment(target: Path, expected_hash: str | None, offset: int,
                  max_bytes: int | None) -> tuple[bytes, int, int, int, bool]:
    """读出本段字节。

    整篇读出来算 sha256（篡改检测覆盖**全篇**，不因分段而放松），
    再切出本段。返回 (本段字节, start, end, total, 整篇是否合法 UTF-8 文本)。
    """
    data = target.read_bytes()
    _assert_hash(data, expected_hash)
    total = len(data)
    start, end = _slice_bounds(total, offset, max_bytes)
    try:
        data.decode("utf-8")
        is_text = True
    except UnicodeDecodeError:
        is_text = False
    return data[start:end], start, end, total, is_text


def read_evidence(root: str, organization_id: str, evidence_id: str, storage_path: str,
                  expected_hash: str | None = None,
                  max_bytes: int | None = None,
                  offset: int | None = None) -> bytes:
    """读取已登记成果的内容。

    四层校验，任何一层不过就拒绝：
    1. evidence_id 必须是本系统生成的格式，不接受外部拼出来的；
    2. resolve 后的路径必须**在**本组织目录下（结构化判断，不是字符串前缀）；
    3. 必须落在 `base/<evidence_id>/` 这一个目录内，且就是登记的那个文件；
    4. 读出来算**实际字节的 sha256**，与登记哈希不一致就拒——
       落盘被改动后不能还拿旧哈希当原件发出去。

    max_bytes：最小有界读取。超过上限就不给全文，明确说超限，
    不为「读全文」新建文档解析平台。

    offset：**可选**分段读取，默认关闭。
      · offset 为 None（默认）：行为与从前**逐字一致**——
        ≤上限返回全文；超上限按 max_bytes 拒绝（同一句拒绝语义）。
      · offset 为整数：进入分段模式。此时 max_bytes 不再用于「整篇拒绝」，
        改为**本次返回多少字节**的上限，并受 _MAX_CHUNK_BYTES 硬上限约束；
        哈希校验仍然覆盖**整个文件**。返回的是本段字节。
    """
    target = _resolve_target(root, organization_id, evidence_id, storage_path)

    if offset is None:
        if max_bytes is not None and target.stat().st_size > max_bytes:
            raise CubeError(
                "UNSUPPORTED_EVIDENCE",
                f"成果文件超过 {max_bytes} 字节上限，当前不提供全文读取；"
                "可以按 offset 分段续读（单次返回有上限，按返回的 next_offset 继续），"
                "或在网页上人工核对原件。",
            )
        data = target.read_bytes()
        _assert_hash(data, expected_hash)
        return data

    chunk, _start, _end, _total, _is_text = _read_segment(
        target, expected_hash, offset, max_bytes)
    return chunk


def peek_evidence_head(root: str, organization_id: str, evidence_id: str,
                       storage_path: str, size: int = 16) -> bytes:
    """读原件**头部若干字节**（走同一套路径安全四层校验）。

    用途：下载前判断「这是不是首批支持的二进制类型」，
    以便对**非文本整件下载**给出上限，对**旧纯文本下载**保持原样。
    只读头部，不整篇读进内存。
    """
    target = _resolve_target(root, organization_id, evidence_id, storage_path)
    with target.open("rb") as fh:
        return fh.read(max(0, int(size)))


def read_evidence_chunk(root: str, organization_id: str, evidence_id: str,
                        storage_path: str, expected_hash: str | None = None,
                        offset: int = 0, max_bytes: int | None = None) -> dict:
    """受控分段读取：一次只返回**有界的一段**，并带出总长与续读位置。

    返回：
        {"data": bytes,            # 本段字节
         "offset": int,            # 本段起点
         "returned_bytes": int,    # 本段字节数
         "total_bytes": int,       # 全文字节数
         "next_offset": int | None,# 下一段起点；没有下一段时为 None
         "has_more": bool,         # 还有没有下一段
         "is_text": bool}          # 整篇是不是合法 UTF-8 文本

    与整篇读取走**同一套**路径安全检查；哈希校验覆盖**整个文件**。
    单次返回字节数有硬上限（_MAX_CHUNK_BYTES），调用方给的 max_bytes 只能更小。
    """
    target = _resolve_target(root, organization_id, evidence_id, storage_path)
    chunk, start, end, total, is_text = _read_segment(
        target, expected_hash, offset, max_bytes)
    return {
        "data": chunk,
        "offset": start,
        "returned_bytes": len(chunk),
        "total_bytes": total,
        "next_offset": end if end < total else None,
        "has_more": end < total,
        "is_text": is_text,
    }
