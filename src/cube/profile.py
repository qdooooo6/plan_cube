"""个人资料：显示名与头像（Owner 2026-11-28 口径：只有本人能改自己的）。

★ 为什么单开一个模块（不塞进 employees.py）：
  employees.py 里所有写操作都要求 `require_browser_admin`（网页管理员），
  而本模块的口径**相反** —— 「只有本人能改自己的，管理员也不能代改」。
  两种口径混在一个文件里，后人会顺手给管理员开个口子 ⇒ 单开。

★ 为什么复用现成的上传通道（不另造一套并行通道）：
  - 落盘：`evidence.store_evidence`（安全单段文件名 + 目录边界 + 哈希）
  - 类型判定：`originals.register_original`（**按文件签名**，不靠扩展名冒充）
  - 元数据：`evidence_objects` 表（企业隔离 + 上传者 + 哈希 + MIME）
  ⇒ 头像只是「一张受控存下来的图片」，**存法与成果原件完全一致**，
    权限判定与路径安全直接继承现成的那套，不重复实现、不重复出错。

★ 权限口径（Owner 2026-11-27 已定，非待定）：
  **只有本人能改自己的显示名与头像；他人（含企业超管）都不能代改。**
  「要看就去问本人」。

判据：AC4「只有本人能改自己的显示名与头像；他人（含企业超管）改不了别人的头像」
⇒ 这里的实现是**服务端强制**，不靠前端不给入口。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, is_active_actor_in_org, require_org

# ── 上传约束（写死在合同里，前端提示与服务端判定用同一份）────────────────────
# 大小上限：2 MiB。头像是**显示用**的小图，2 MiB 足够且不会撑爆证据根。
#   ★ 上限与白名单必须**只在这里有一份** —— 前端提示、接口报错、文档都从这里取，
#     否则三处各写一个数字，改一处就对不上（Owner 11-26 口径：写死的具体值要对得上）。
MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MiB
# 格式白名单：**扩展名与 MIME 都要判**。
#   ★ 扩展名收 .png / .jpg / .jpeg 三种（用户常见的 .jpg 不能被拒），
#     但真正判类型靠**文件签名**（register_original），扩展名只是一致性检查。
AVATAR_EXTENSIONS = (".png", ".jpg", ".jpeg")
AVATAR_MIMES = ("image/png", "image/jpeg")

# 报错文案（前端直接显示这几句，验收第 3 条要能对上）
ERR_TOO_LARGE = "头像文件不能超过 2 MiB（当前 %.1f MiB）"
ERR_BAD_FORMAT = "头像只支持 PNG 或 JPEG 格式"
ERR_NOT_IMAGE = "这个文件的内容不是图片（按文件签名判断，不看扩展名）"
ERR_EXT_MISMATCH = "扩展名与文件内容对不上（扩展名说 %s，内容是 %s）"


def _require_self(principal: Principal, actor_id: str) -> None:
    """只允许本人操作自己的资料。

    ★ 管理员**也不行**（Owner 2026-11-27 已定）。
      这里刻意不查管理员角色位 —— 加了就等于给管理员开后门。

    ★ 为什么接口接受 actor_id 参数（默认自己）而不是压根不给：
      「管理员能不能代改」是合同里的一条验收（AC4）。
      如果压根没有「改别人」的入口，这条验收就没法**测**（只能靠嘴说）。
      ⇒ 接受参数 + 这里一律拒 ⇒ 行为可测、语义明确。
    """
    if principal.actor_id != actor_id:
        raise CubeError(
            "FORBIDDEN",
            "只能修改自己的资料；他人的资料要请本人改（管理员也不能代改）",
        )


def _avatar_row(conn: Any, principal: Principal, actor_id: str):
    row = conn.execute(
        text("SELECT actor_id, organization_id, name, avatar_evidence_id "
             "FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "身份不存在")
    if row.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能操作别的企业的身份")
    if not is_active_actor_in_org(conn, actor_id, principal.organization_id):
        raise CubeError("FORBIDDEN", "该身份已停用或删除")
    return row


def avatar_info(conn: Any, principal: Principal, actor_id: str | None = None) -> dict:
    """读某人的头像信息。

    actor_id 省略 = 读自己的（本人）。
    读别人时只拿公开的头像引用，不给别人的存储路径。
    """
    target = actor_id or principal.actor_id
    row = conn.execute(
        text("SELECT actor_id, organization_id, name, avatar_evidence_id "
             "FROM actors WHERE actor_id = :a"),
        {"a": target},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "身份不存在")
    if row.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能读别的企业的身份")
    out = {"actor_id": row.actor_id, "name": row.name,
           "has_avatar": bool(row.avatar_evidence_id),
           "avatar_evidence_id": row.avatar_evidence_id,
           "max_bytes": MAX_AVATAR_BYTES,
           "extensions": list(AVATAR_EXTENSIONS)}
    if row.avatar_evidence_id:
        ev = conn.execute(
            text("SELECT storage_path, mime_type, byte_size FROM evidence_objects "
                 "WHERE evidence_id = :e AND organization_id = :o"),
            {"e": row.avatar_evidence_id, "o": row.organization_id},
        ).one_or_none()
        if ev is not None:
            out["avatar_mime"] = ev.mime_type
            out["avatar_bytes"] = ev.byte_size
    return out


def update_display_name(conn: Any, principal: Principal, name: str,
                        actor_id: str | None = None) -> dict:
    """改自己的显示名。

    ★ 与 `employees.update_employee` 的差别：
      那个要网页管理员权限（管别人）；这个**只允许本人**（管自己）。
      两个入口都能改名字，但权限模型相反 ⇒ 这里独立实现，不复用。

    actor_id：省略 = 改自己；传别人的 ⇒ 一律拒（含管理员）。
    """
    target = actor_id or principal.actor_id
    _require_self(principal, target)
    _avatar_row(conn, principal, target)
    clean = (name or "").strip()
    if not clean:
        raise CubeError("INVALID_ARGUMENT", "显示名不能为空")
    if len(clean) > 60:
        raise CubeError("INVALID_ARGUMENT", "显示名不能超过 60 个字符")
    from .auth import audit

    conn.execute(text("UPDATE actors SET name = :n WHERE actor_id = :a"),
                 {"n": clean, "a": target})
    audit(conn, principal, "update_own_display_name", target, {})
    return avatar_info(conn, principal, target)


def upload_avatar(conn: Any, principal: Principal, settings: Any,
                   filename: str, content: bytes,
                   actor_id: str | None = None) -> dict:
    """上传并设置自己的头像。

    ★ 复用现成通道：落盘走 `evidence.store_evidence`，
      类型判定走 `originals.register_original`（**按文件签名**），
      元数据进 `evidence_objects`（企业隔离 + 上传者 + 哈希 + MIME）。
      ⇒ 与成果原件的存法完全一致，不另造并行通道。

    判据（AC1/AC3/AC5）：
      · 上传后**刷新仍在** ⇒ 落盘 + 入库，不是前端缓存
      · 超限 / 错格式 / 非图片 → 明确报错，文案与合同写死的值一致
      · 只有本人能传
    """
    target = actor_id or principal.actor_id
    _require_self(principal, target)
    row = _avatar_row(conn, principal, target)

    # ── 1) 大小 ────────────────────────────────────────────────────────
    if len(content) > MAX_AVATAR_BYTES:
        raise CubeError(
            "INVALID_ARGUMENT",
            ERR_TOO_LARGE % (len(content) / 1024 / 1024),
        )
    if not content:
        raise CubeError("INVALID_ARGUMENT", "头像文件是空的")

    # ── 2) 扩展名（一致性检查的一半）────────────────────────────────────
    from pathlib import PurePosixPath

    ext = PurePosixPath(filename or "").suffix.lower()
    if ext not in AVATAR_EXTENSIONS:
        raise CubeError("INVALID_ARGUMENT", ERR_BAD_FORMAT)

    # ── 3) 内容判定（**按文件签名**，不靠扩展名冒充）────────────────────
    from . import originals as _orig

    mime = _orig.detect_mime(content)
    if mime not in AVATAR_MIMES:
        raise CubeError("INVALID_ARGUMENT", ERR_NOT_IMAGE)
    ext_mime = _orig.extension_mime(filename)
    if ext_mime and ext_mime != mime:
        raise CubeError("INVALID_ARGUMENT", ERR_EXT_MISMATCH % (ext, mime))

    # ── 4) 落盘 + 入库（复用现成通道）──────────────────────────────────
    from . import evidence as _ev

    evidence_id, digest, size, rel = _ev.store_evidence(
        settings.evidence_root, row.organization_id, filename, content)
    original_filename, mime_type = _orig.register_original(filename, content)
    conn.execute(
        text(
            """
            INSERT INTO evidence_objects
                (evidence_id, organization_id, uploaded_by, content_hash, byte_size,
                 storage_path, original_filename, mime_type)
            VALUES (:id, :oid, :aid, :hash, :size, :path, :fname, :mime)
            """
        ),
        {"id": evidence_id, "oid": row.organization_id, "aid": principal.actor_id,
         "hash": digest, "size": size, "path": rel,
         "fname": original_filename, "mime": mime_type},
    )

    # ── 5) 换掉旧头像（旧的留档，不删证据）─────────────────────────────
    old = row.avatar_evidence_id
    conn.execute(
        text("UPDATE actors SET avatar_evidence_id = :e WHERE actor_id = :a"),
        {"e": evidence_id, "a": target},
    )

    from .auth import audit

    audit(conn, principal, "upload_avatar", target,
          {"evidence_id": evidence_id, "bytes": size, "mime": mime_type,
           "replaced": bool(old)})
    out = avatar_info(conn, principal, target)
    out["replaced"] = bool(old)
    return out


def read_avatar_bytes(conn: Any, principal: Principal, actor_id: str,
                       settings: Any) -> tuple[bytes, str]:
    """读某人的头像字节（给 HTTP 图片接口用）。

    ★ 权限与**成果原件不一样**，这是故意的：
      成果原件是交付物，权限严格（只有相关人）；
      头像是**个人资料里的公开形象**，同企业的人应该都能看到
      （不然同事列表里全是空白头像，达不到辨识目的）。
      ⇒ 判定只有一条：**同企业**。跨企业一律拒。
      ⇒ 仍然走受控读取（路径边界 + 哈希校验），**不裸发文件**。
    """
    row = conn.execute(
        text("SELECT a.actor_id, a.organization_id, a.avatar_evidence_id, "
             "     e.storage_path, e.mime_type, e.byte_size, e.content_hash "
             "FROM actors a "
             "LEFT JOIN evidence_objects e ON e.evidence_id = a.avatar_evidence_id "
             "  AND e.organization_id = a.organization_id "
             "WHERE a.actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "身份不存在")
    if row.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能读别的企业的身份")
    if not row.avatar_evidence_id or not row.storage_path:
        raise CubeError("NOT_FOUND", "该身份没有头像")

    from . import evidence as _ev

    data = _ev.read_evidence(settings.evidence_root, row.organization_id,
                              row.avatar_evidence_id, row.storage_path,
                              expected_hash=row.content_hash)
    return data, (row.mime_type or "image/png")


def remove_avatar(conn: Any, principal: Principal,
                  actor_id: str | None = None) -> dict:
    """移除自己的头像（回到首字+色号）。"""
    target = actor_id or principal.actor_id
    _require_self(principal, target)
    row = _avatar_row(conn, principal, target)
    conn.execute(
        text("UPDATE actors SET avatar_evidence_id = NULL WHERE actor_id = :a"),
        {"a": target},
    )
    from .auth import audit

    audit(conn, principal, "remove_avatar", target,
          {"had_avatar": bool(row.avatar_evidence_id)})
    return avatar_info(conn, principal, target)
