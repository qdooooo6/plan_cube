"""C 组｜非文本成果原件：登记、类型判定、受控读取。

合同来源：执行计划 §10.17.1「C｜标准 MCP 取得原件，与实际内容审核分开验」。

三条硬纪律：

1. **类型靠文件签名，不靠扩展名。** 扩展名只用来做**一致性检查**——
   文件名说自己是 png、字节签名却不是 PNG，直接拒绝登记；
   认不出来的类型给**未知标记**，不拿后缀冒充「已验类型」。
2. **不重编码、不压缩、不转换。** 返回给客户端的就是原件那串字节；
   **不拆二进制成文本**，也不用 UTF-8 offset 去切 PDF。
3. **不新建下载平台。** 只补登记字段与既有受控读取；
   不做逐厂商适配、不做 OCR／缩略图／RAG、不新增凭据、不收费。

**「取得原件」≠「内容已理解」。** 取件成功只说明字节到手且哈希对得上，
不代表这份图片/PDF 已经被谁看懂、验收过。
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from .auth import CubeError

# MCP 原件单次上限（**base64 之前**计原始字节）
MAX_ORIGINAL_BYTES = 5 * 1024 * 1024  # 兜底值；实际取 app_settings.evidence.max_original_bytes（5 MiB）

# HTTP 非文本整件下载上限。只用于本轮非文本原件整件下载，
# **不套到**旧纯文本下载／大文本分段续读上，避免回归。
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MiB

# 本轮首批支持的原件类型。其余类型**明确不支持**新原件工具。
SUPPORTED_ORIGINAL_MIMES = ("image/png", "image/jpeg", "application/pdf")

# P2-3：Office Open XML 走**服务端文字抽取**（不是二进制内容块）。
# 二进制边界不变（仍 5 MiB），抽取结果有字符上限并明确标注截断。
TEXT_EXTRACT_MIMES = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
)

# 未知标记：既没登记、签名也认不出来。
MIME_UNKNOWN = "application/octet-stream"

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SIG = b"\xff\xd8\xff"
_PDF_SIG = b"%PDF-"

_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def detect_mime(content: bytes) -> str | None:
    """按**文件签名**判定类型；认不出来返回 None（不猜、不用扩展名顶替）。

    ZIP 容器不直接当成 Office：必须看到 `word/document.xml` 或 `xl/workbook.xml`
    才算 DOCX/XLSX，普通 zip 仍是未知类型。
    """
    if not content:
        return None
    if content.startswith(_PNG_SIG):
        return "image/png"
    if content.startswith(_JPEG_SIG):
        return "image/jpeg"
    if content.startswith(_PDF_SIG):
        return "application/pdf"
    if content.startswith(b"PK\x03\x04"):
        from . import doctext

        return doctext.sniff(content)
    return None


def extension_mime(filename: str) -> str | None:
    """按**扩展名**声明的类型（只用于一致性检查，不作为「已验类型」）。"""
    ext = PurePosixPath(filename or "").suffix.lower()
    return _EXT_TO_MIME.get(ext)


def register_original(filename: str, content: bytes) -> tuple[str, str]:
    """登记原件时算出 **(原文件名, MIME)**。

    - 原文件名：调用方给的**安全单段名**（不是磁盘路径）。
    - MIME：**优先按文件签名**；二进制认不出、但能解成 UTF-8 → `text/plain`；
      再认不出 → **未知标记** `application/octet-stream`。
    - 一致性检查：文件名声明 png/jpeg/pdf，而字节签名对不上 → **明确拒绝**，
      不让「改了后缀的假类型」混进登记。
    """
    from .evidence import safe_filename

    safe_name = safe_filename(filename)
    detected = detect_mime(content)
    declared = extension_mime(safe_name)

    if declared and detected and declared != detected:
        raise CubeError(
            "INVALID_ARGUMENT",
            f"文件名声明的类型是 {declared}，但文件内容的实际特征是 {detected}，"
            "两者不一致，已拒绝登记；请改成正确的文件，或去掉误导性的后缀。",
        )
    if declared and not detected:
        raise CubeError(
            "INVALID_ARGUMENT",
            f"文件名声明是 {declared}，但文件内容没有这种格式的特征；"
            "不能只靠扩展名登记类型，已拒绝登记。",
        )

    if detected:
        return safe_name, detected
    try:
        content.decode("utf-8")
        return safe_name, "text/plain"
    except UnicodeDecodeError:
        return safe_name, MIME_UNKNOWN


def resolve_mime(stored_mime: str | None, content: bytes | None = None) -> tuple[str, str]:
    """读原件时定 MIME，并**如实说明来源**。

    返回 `(mime, source)`：

    - `registered`：登记时按签名写入的；
    - `signature`：历史行没有登记值，这里**按签名识别**——
      这是**标注来源**的识别，**不叫「原已登记」**；
    - `unknown`：既没登记、签名也认不出 → 未知标记。
    """
    if stored_mime:
        return stored_mime, "registered"
    if content is not None:
        detected = detect_mime(content)
        if detected:
            return detected, "signature"
        try:
            content.decode("utf-8")
            return "text/plain", "signature"
        except UnicodeDecodeError:
            return MIME_UNKNOWN, "unknown"
    return MIME_UNKNOWN, "unknown"


def is_supported_original(mime: str) -> bool:
    """本轮新原件工具支持的类型。"""
    return mime in SUPPORTED_ORIGINAL_MIMES


def is_extractable_document(mime: str) -> bool:
    """Office 文档是否走服务端文字抽取（P2-3）。"""
    return mime in TEXT_EXTRACT_MIMES


def resource_uri(submission_id: str, evidence_version: int) -> str:
    """PDF 的**受控逻辑标识**：由提交 ID + 证据版本拼成。

    **不泄漏磁盘路径**，也不接受外部拼的 URI；
    客户端拿到的这个标识只能用于指认「这次取的是哪一份原件」。
    """
    return f"cube://submission/{submission_id}/evidence/{int(evidence_version)}"


def ascii_fallback_name(original_filename: str | None, evidence_id: str) -> str:
    """给 `Content-Disposition` 的 ASCII 兜底文件名（中文名走 `filename*`）。"""
    name = (original_filename or "").strip()
    if not name:
        return evidence_id
    safe = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "._-")) else "_"
                   for ch in name)
    safe = safe.strip("._-") or evidence_id
    return safe[:80]
