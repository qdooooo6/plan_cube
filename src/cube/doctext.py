"""Office 文档的受控文字抽取（P2-3）。

范围（**只做审核需要的最小能力，不建文档系统**）：

- 识别并抽取 **DOCX** 的文字（段落、表格单元格按文档顺序）；
- 识别并抽取 **XLSX** 的文字与单元格值（共享字符串 / 内联字符串 / 缓存值）；
- 不做：OCR、版式还原、图片/图表内容、公式重算、宏执行、转码、写回。

边界：

1. **只在内存里读**，不落盘、不改原件、不重编码；
2. 只接受 Office Open XML 容器（zip）里**确实存在对应部件**的文件，
   普通 zip 不冒充 Word/Excel；
3. 有明确上限：条目数、单条目解压字节、总解压字节、抽取字符数；
   超限**明确报错或明确截断**，不静默返回半份内容冒充全文；
4. 「抽到文字」≠「内容已被理解」：调用方要自己判断内容与验收标准是否一致。

已知局限（如实，写进返回与指南）：

- DOCX 的页眉/页脚、批注、脚注、文本框不保证覆盖；
- XLSX 的日期可能以序列号出现，公式取**缓存值**不重算，图表/图片不抽取；
- 扫描版 PDF 不在本模块范围（没有 OCR）。
"""

from __future__ import annotations

import io
import zipfile
import xml.etree.ElementTree as ET
from typing import Any

from .auth import CubeError

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# 容器级上限：防压缩炸弹与超大部件
MAX_ZIP_ENTRIES = 2000
MAX_TOTAL_UNCOMPRESSED = 64 * 1024 * 1024
MAX_ENTRY_BYTES = 16 * 1024 * 1024

# 抽取上限：返回给模型的正文有界，超出明确标注截断
MAX_TEXT_CHARS = 200_000
MAX_CELL_CHARS = 2_000

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PR = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _is_zip(content: bytes) -> bool:
    return content[:4] == b"PK\x03\x04"


def sniff(content: bytes) -> str | None:
    """按**容器内部件**识别 docx/xlsx；认不出来返回 None（普通 zip 不冒充）。"""
    if not content or not _is_zip(content):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            names = set(z.namelist())
    except (zipfile.BadZipFile, OSError):
        return None
    if "word/document.xml" in names:
        return DOCX_MIME
    if "xl/workbook.xml" in names:
        return XLSX_MIME
    return None


def _guarded_zip(content: bytes) -> zipfile.ZipFile:
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
    except (zipfile.BadZipFile, OSError) as exc:
        raise CubeError("UNSUPPORTED_EVIDENCE", "这个文件不是可读的 Office 容器（zip 损坏）。") from exc

    infos = z.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        z.close()
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            f"这个 Office 文件包含 {len(infos)} 个部件，超过审核抽取上限 "
            f"{MAX_ZIP_ENTRIES}；请在网页下载后人工核对。",
        )
    total = sum(max(0, i.file_size) for i in infos)
    if total > MAX_TOTAL_UNCOMPRESSED:
        z.close()
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            f"这个 Office 文件解压后约 {total} 字节，超过审核抽取上限 "
            f"{MAX_TOTAL_UNCOMPRESSED} 字节；请在网页下载后人工核对。",
        )
    return z


def _read_entry(z: zipfile.ZipFile, name: str,
                limit: int = MAX_ENTRY_BYTES) -> bytes:
    try:
        info = z.getinfo(name)
    except KeyError as exc:
        raise CubeError("UNSUPPORTED_EVIDENCE", f"Office 文件缺少部件：{name}") from exc
    if info.file_size > limit:
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            f"Office 部件 {name} 解压后 {info.file_size} 字节，超过抽取上限 {limit}。",
        )
    with z.open(name) as fh:
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise CubeError("UNSUPPORTED_EVIDENCE", f"Office 部件 {name} 超过抽取上限 {limit}。")
    return data


def _parse_xml(data: bytes, label: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise CubeError("UNSUPPORTED_EVIDENCE", f"Office 部件 {label} 不是合法 XML。") from exc


# ---------------------------------------------------------------- DOCX


def _docx_text(root: ET.Element) -> str:
    """按段落顺序抽 `w:t` 文字；表格单元格里的段落也在文档顺序里。"""
    lines: list[str] = []
    for p in root.iter(f"{_W}p"):
        buf: list[str] = []
        for node in p.iter():
            tag = node.tag
            if tag == f"{_W}t":
                buf.append(node.text or "")
            elif tag == f"{_W}tab":
                buf.append("\t")
            elif tag in (f"{_W}br", f"{_W}cr"):
                buf.append("\n")
        line = "".join(buf).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


# ---------------------------------------------------------------- XLSX


def _shared_strings(z: zipfile.ZipFile) -> list[str]:
    try:
        data = _read_entry(z, "xl/sharedStrings.xml")
    except CubeError:
        return []
    root = _parse_xml(data, "xl/sharedStrings.xml")
    out: list[str] = []
    for si in root.iter(f"{_S}si"):
        out.append("".join(t.text or "" for t in si.iter(f"{_S}t")))
    return out


def _sheet_targets(z: zipfile.ZipFile) -> list[tuple[str, str]]:
    """返回 [(工作表名, 部件路径)]，按工作簿声明顺序。"""
    wb = _parse_xml(_read_entry(z, "xl/workbook.xml"), "xl/workbook.xml")
    rels: dict[str, str] = {}
    try:
        rel_root = _parse_xml(_read_entry(z, "xl/_rels/workbook.xml.rels"),
                              "xl/_rels/workbook.xml.rels")
        for rel in rel_root.iter(f"{_PR}Relationship"):
            rels[rel.get("Id") or ""] = rel.get("Target") or ""
    except CubeError:
        rels = {}

    out: list[tuple[str, str]] = []
    for i, sheet in enumerate(wb.iter(f"{_S}sheet"), start=1):
        name = sheet.get("name") or f"sheet{i}"
        rid = sheet.get(f"{_R}id") or ""
        target = rels.get(rid) or f"worksheets/sheet{i}.xml"
        if not target.startswith("xl/"):
            target = "xl/" + target.lstrip("/")
        out.append((name, target))
    return out


def _cell_value(cell: ET.Element, shared: list[str]) -> str:
    ctype = cell.get("t") or ""
    if ctype == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_S}t"))
    v = cell.find(f"{_S}v")
    if v is None or v.text is None:
        return ""
    raw = v.text
    if ctype == "s":
        try:
            return shared[int(raw)]
        except (ValueError, IndexError):
            return ""
    if ctype == "b":
        return "TRUE" if raw == "1" else "FALSE"
    return raw


def _xlsx_text(z: zipfile.ZipFile) -> tuple[str, int]:
    shared = _shared_strings(z)
    lines: list[str] = []
    sheets = _sheet_targets(z)
    for name, target in sheets:
        lines.append(f"[工作表] {name}")
        try:
            root = _parse_xml(_read_entry(z, target), target)
        except CubeError as exc:
            # 单个工作表读不到：明确写出来，不静默漏表
            lines.append(f"（这个工作表读不出来：{exc.message}）")
            continue
        for row in root.iter(f"{_S}row"):
            cells: list[str] = []
            for cell in row.iter(f"{_S}c"):
                value = _cell_value(cell, shared)
                if value == "":
                    continue
                ref = cell.get("r") or ""
                if len(value) > MAX_CELL_CHARS:
                    value = value[:MAX_CELL_CHARS] + "…（单元格内容已截断）"
                cells.append(f"{ref}={value}" if ref else value)
            if cells:
                lines.append("\t".join(cells))
    return "\n".join(lines), len(sheets)


# ---------------------------------------------------------------- 入口


def extract(content: bytes, mime: str, *,
            max_chars: int = MAX_TEXT_CHARS) -> dict[str, Any]:
    """抽取 DOCX/XLSX 的文字，返回 `{text, chars, truncated, detail}`。

    超过 `max_chars` 时**截断并标记**，调用方必须把 `truncated=True`
    当作「未覆盖全文」，不能据此宣称已审完全部内容。
    """
    if mime not in (DOCX_MIME, XLSX_MIME):
        raise CubeError("UNSUPPORTED_EVIDENCE", f"不抽取这种类型：{mime}")

    z = _guarded_zip(content)
    try:
        if mime == DOCX_MIME:
            root = _parse_xml(_read_entry(z, "word/document.xml"), "word/document.xml")
            text = _docx_text(root)
            detail: dict[str, Any] = {"format": "docx"}
        else:
            text, sheet_count = _xlsx_text(z)
            detail = {"format": "xlsx", "sheets": sheet_count}
    finally:
        z.close()

    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    return {
        "text": text,
        "chars": len(text),
        "truncated": truncated,
        "detail": detail,
    }
