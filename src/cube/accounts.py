"""真人账号与 Web 会话（执行计划 v1.2 §10.9.2）。

设计要点，都是踩过坑才定下来的：

- **不新建第二份员工档案**。真人账号只是附着在既有 human Actor 上的登录方式，
  员工档案仍然是 actors 这一张表。
- **密码用 Argon2id 编码哈希**，自带盐与参数。机器令牌那套 HMAC 快速哈希
  是为「高熵随机串」设计的，拿来存人选的密码等于几乎不设防。
- **登录名规范化后唯一**，大小写与首尾空格不区分。企业实例内唯一，
  登录请求不能选择或伪造组织——组织从实际 Actor 派生。
- **会话可撤销**：库里只存高熵随机会话值的哈希，明文只写 HttpOnly Cookie，
  不放 localStorage、不放 URL、不进返回 JSON。
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import text

from .auth import CubeError, Principal, hash_token, is_active_actor_in_org, new_id, require_org

# Argon2id 参数：OWASP 第二档（m=64MiB, t=3, p=4）。编码进哈希串，可随机器升级。
_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)

MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
# 连续失败限制在该账号本身，不构建任何外部风控系统。
MAX_FAILED_ATTEMPTS = 8
LOCK_MINUTES = 10

# 登录失败统一提示，不区分「账号不存在」和「密码错」。
_UNIFIED_LOGIN_FAILURE = "登录名或密码不正确"

_LOGIN_NAME_RE = re.compile(r"^[\w.\-]{3,64}$", re.UNICODE)


def normalize_login_name(raw: str) -> str:
    """NFKC + 去首尾空格 + 小写。避免「LinFeng / linfeng / linfeng 」是两个账号。"""
    name = unicodedata.normalize("NFKC", raw or "").strip().lower()
    if not name:
        raise CubeError("INVALID_ARGUMENT", "登录名不能为空")
    if len(name) > 64:
        raise CubeError("INVALID_ARGUMENT", "登录名过长")
    if not _LOGIN_NAME_RE.match(name):
        raise CubeError(
            "INVALID_ARGUMENT",
            "登录名只能包含中英文、数字、下划线、点和连字符，长度 3—64",
        )
    return name


def validate_password(raw: str) -> str:
    """长度 8—128，允许中文和空格，不做字符组合规则、不截断。"""
    pw = raw if raw is not None else ""
    if len(pw) < MIN_PASSWORD_LEN:
        raise CubeError("INVALID_ARGUMENT", f"密码至少 {MIN_PASSWORD_LEN} 位")
    if len(pw) > MAX_PASSWORD_LEN:
        raise CubeError("INVALID_ARGUMENT", f"密码最多 {MAX_PASSWORD_LEN} 位")
    return pw


def hash_password(raw: str) -> str:
    return _hasher.hash(validate_password(raw))


def _verify_password(stored_hash: str | None, candidate: str) -> bool:
    if not stored_hash:
        return False
    try:
        return _hasher.verify(stored_hash, candidate or "")
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


# 账号不存在时也走一次等强度的哈希验证，让「不存在」和「密码错」耗时接近，
# 避免登录接口变成账号枚举器。
_DUMMY_ARGON2_HASH = _hasher.hash("dummy-password-for-timing-equalisation")


# ============================================================ 账号


def create_human_account(
    conn: Any,
    principal: Principal,
    actor_id: str,
    login_name: str,
    password: str,
    browser_admin: bool = False,
    must_change_pw: bool = True,
) -> dict:
    """为既有 human Actor 建立登录账号。组织从实际 Actor 派生，不接受请求体指定。"""
    login = normalize_login_name(login_name)
    pw_hash = hash_password(password)

    row = conn.execute(
        text("SELECT organization_id, kind FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "身份不存在")
    require_org(conn, principal, row.organization_id)
    if row.kind != "human":
        raise CubeError("INVALID_ARGUMENT", "只有真人身份才有账号；独立 AI 用机器凭据")

    dup = conn.execute(
        text("SELECT actor_id FROM human_accounts WHERE login_name = :l"), {"l": login}
    ).one_or_none()
    if dup is not None:
        raise CubeError("CONFLICT", "登录名已存在")

    account_id = new_id("acct")
    conn.execute(
        text(
            """
            INSERT INTO human_accounts
                (account_id, actor_id, login_name, password_hash, enabled,
                 must_change_pw, browser_admin)
            VALUES (:i, :a, :l, :h, TRUE, :m, :adm)
            """
        ),
        {"i": account_id, "a": actor_id, "l": login, "h": pw_hash,
         "m": must_change_pw, "adm": browser_admin},
    )
    # 账号一建立就撤销这个人此前可能存在的所有旧会话，防止「建号即接管」。
    revoke_sessions_for_actor(conn, actor_id)
    return {"account_id": account_id, "actor_id": actor_id, "login_name": login}


def set_password(
    conn: Any,
    principal: Principal,
    actor_id: str,
    new_password: str,
    clear_must_change: bool = True,
) -> dict:
    """设置/重置密码。密码不返显；改密与重置都撤销该账号原有 Web 会话。"""
    pw_hash = hash_password(new_password)
    row = conn.execute(
        text("SELECT account_id FROM human_accounts WHERE actor_id = :a"), {"a": actor_id}
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "该身份尚未开通账号")
    conn.execute(
        text(
            """
            UPDATE human_accounts
            SET password_hash = :h, must_change_pw = :m, failed_attempts = 0,
                locked_until = NULL, updated_at = now()
            WHERE actor_id = :a
            """
        ),
        {"h": pw_hash, "m": not clear_must_change, "a": actor_id},
    )
    revoke_sessions_for_actor(conn, actor_id)
    return {"actor_id": actor_id, "sessions_revoked": True}


def change_own_password(
    conn: Any, principal: Principal, old_password: str, new_password: str
) -> dict:
    """本人改密：必须先验旧密码。成功后撤销旧会话（含当前这一把）。"""
    row = conn.execute(
        text("SELECT account_id, password_hash FROM human_accounts WHERE actor_id = :a"),
        {"a": principal.actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "尚未开通账号")
    if not _verify_password(row.password_hash, old_password):
        raise CubeError("INVALID_ARGUMENT", "原密码不正确")
    if _verify_password(row.password_hash, new_password):
        # 新旧相同不能算「改密成功」：否则会静默清掉 must_change_pw、
        # 重写哈希、撤销会话，让用户以为换过了而其实没换。
        # 必须在任何写库动作之前拒绝，三样都保持原样。
        raise CubeError("INVALID_ARGUMENT", "新密码不能与原密码相同")
    pw_hash = hash_password(new_password)
    conn.execute(
        text(
            """
            UPDATE human_accounts
            SET password_hash = :h, must_change_pw = FALSE, failed_attempts = 0,
                locked_until = NULL, updated_at = now()
            WHERE account_id = :acc
            """
        ),
        {"h": pw_hash, "acc": row.account_id},
    )
    revoke_sessions_for_actor(conn, principal.actor_id)
    return {"actor_id": principal.actor_id, "sessions_revoked": True}


# ============================================================ 会话


# ---------------------------------------------------------------- 登录安全事件
# 失败态记账（失败计数 / 锁定 / 失败审计）必须走**独立事务**。
# 业务事务的约定是「一个动作一个事务、抛错整单回滚」，而登录失败本来就要抛
# UNAUTHORIZED；把计数写在同一事务里，它会随异常一起被撤销 —— 计数永远归零、
# 锁定永远不生效（MiniMax #6887882788 隔离复现的真实缺陷）。
# 这里不改造 transaction()、不做全局事务变更、不扩建审计平台，只复用既有
# audit_events 表；其他业务失败仍照常回滚。

def _login_audit(conn: Any, organization_id: str, actor_id: str, action: str,
                 account_id: str, detail: dict, session_id: str | None = None) -> None:
    """登录安全事件只记非敏感元数据：不存密码、令牌、会话明文或凭据。"""
    import json

    conn.execute(
        text(
            "INSERT INTO audit_events "
            "(audit_id, organization_id, actor_id, action, target_id, detail, "
            " credential_id, session_id, auth_method, connection_name) "
            "VALUES (:aid, :oid, :actor, :action, :target, CAST(:detail AS jsonb), "
            "        NULL, :sess, 'password', NULL)"
        ),
        {"aid": new_id("aud"), "oid": organization_id, "actor": actor_id,
         "action": action, "target": account_id,
         "detail": json.dumps(detail, ensure_ascii=False), "sess": session_id},
    )


def record_login_failure(engine: Any, login_name: str) -> None:
    """登录失败计数 / 锁定 / 失败审计：**独立事务** + 单语句原子自增。

    并发错密不丢计数（PG 行锁 + `failed_attempts + 1` 表达式引用旧值）；
    已在锁期内不刷新 locked_until，避免无限延长锁定。
    未知账号没有可归属的 actor/organization，统一错误且不写库 —— 不制造
    账号枚举面，也不为了留痕去造系统身份。
    """
    try:
        login = normalize_login_name(login_name)
    except CubeError:
        return
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT h.account_id, h.actor_id, a.organization_id "
                 "FROM human_accounts h JOIN actors a ON a.actor_id = h.actor_id "
                 "WHERE h.login_name = :l FOR UPDATE OF h"),
            {"l": login},
        ).one_or_none()
        if row is None:
            return
        updated = conn.execute(
            text("UPDATE human_accounts SET "
                 "  failed_attempts = failed_attempts + 1, "
                 "  locked_until = CASE "
                 "    WHEN locked_until > now() THEN locked_until "
                 "    WHEN failed_attempts + 1 >= :mx "
                 "         THEN now() + make_interval(mins => :mins) "
                 "    ELSE locked_until END, "
                 "  updated_at = now() "
                 "WHERE account_id = :acc "
                 "RETURNING failed_attempts, locked_until"),
            {"mx": MAX_FAILED_ATTEMPTS, "mins": LOCK_MINUTES,
             "acc": row.account_id},
        ).one()
        _login_audit(conn, row.organization_id, row.actor_id, "login_failed",
                     row.account_id,
                     {"reason": "bad_password", "attempts": int(updated[0]),
                      "locked": bool(updated[1])})


def login(
    conn: Any, principal: Principal | None, login_name: str, password: str,
    ttl_hours: int = 8, pepper: str = "",
) -> dict:
    """用户名密码登录。返回 (本人信息, 会话明文值)。

    明文会话值只在这里出现一次，由调用方写进 HttpOnly Cookie；
    之后任何接口都取不回来。
    """
    login = normalize_login_name(login_name)
    row = conn.execute(
        text(
            """
            SELECT h.account_id, h.actor_id, h.password_hash, h.enabled,
                   h.failed_attempts, h.locked_until,
                   a.organization_id, a.kind, a.active, a.name
            FROM human_accounts h
            JOIN actors a ON a.actor_id = h.actor_id
            WHERE h.login_name = :l
            """
        ),
        {"l": login},
    ).one_or_none()

    if row is None:
        # 不区分「不存在」和「密码错」：统一提示，避免变成账号枚举接口。
        # 这里仍然走一次哈希验证，让「账号不存在」和「密码错」的耗时接近。
        _verify_password(_DUMMY_ARGON2_HASH, password)
        raise CubeError("UNAUTHORIZED", _UNIFIED_LOGIN_FAILURE)

    now = datetime.now(timezone.utc)
    if row.locked_until is not None and row.locked_until > now:
        raise CubeError("UNAUTHORIZED", _UNIFIED_LOGIN_FAILURE)
    if not row.enabled:
        raise CubeError("FORBIDDEN", "账号已停用，请联系管理员")
    if not row.active:
        raise CubeError("FORBIDDEN", "身份已停用，请联系管理员")

    if not _verify_password(row.password_hash, password):
        # 失败计数**不在这里写**：本事务马上要因抛错回滚，写了也会被撤销。
        # API 层捕获 UNAUTHORIZED 后调 record_login_failure，用独立事务提交
        # 计数、锁定与失败审计；业务事务仍保持「失败整单回滚」的既有语义。
        raise CubeError("UNAUTHORIZED", _UNIFIED_LOGIN_FAILURE)

    conn.execute(
        text("UPDATE human_accounts SET failed_attempts = 0, locked_until = NULL, "
             "updated_at = now() WHERE account_id = :acc"),
        {"acc": row.account_id},
    )

    plain_session = secrets.token_urlsafe(32)
    session_id = new_id("sess")
    expires_at = now + timedelta(hours=max(1, ttl_hours))
    conn.execute(
        text(
            """
            INSERT INTO browser_sessions
                (session_id, account_id, actor_id, session_hash, expires_at)
            VALUES (:s, :acc, :actor, :h, :e)
            """
        ),
        {"s": session_id, "acc": row.account_id, "actor": row.actor_id,
         "h": hash_token(plain_session, pepper), "e": expires_at},
    )
    # 成功审计与会话写入同一事务：登录成功不会抛错，因此不会被回滚。
    _login_audit(conn, row.organization_id, row.actor_id, "login_succeeded",
                 row.account_id, {"attempts_reset": True}, session_id=session_id)
    return {
        "session_token": plain_session,
        "session_id": session_id,
        "expires_at": expires_at,
        "account": {
            "actor_id": row.actor_id,
            "account_id": row.account_id,
            "login_name": login,
            "name": row.name,
            "kind": row.kind,
            "organization_id": row.organization_id,
        },
    }


def revoke_session(conn: Any, principal: Principal, session_id: str) -> dict:
    row = conn.execute(
        text("SELECT session_id FROM browser_sessions WHERE session_id = :s AND actor_id = :a"),
        {"s": session_id, "a": principal.actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "会话不存在")
    conn.execute(
        text("UPDATE browser_sessions SET revoked_at = now() WHERE session_id = :s"),
        {"s": session_id},
    )
    return {"session_id": session_id, "revoked": True}


def revoke_sessions_for_actor(conn: Any, actor_id: str) -> int:
    res = conn.execute(
        text("UPDATE browser_sessions SET revoked_at = now() "
             "WHERE actor_id = :a AND revoked_at IS NULL"),
        {"a": actor_id},
    )
    return res.rowcount or 0


def account_view(conn: Any, actor_id: str) -> dict:
    """本人在 /v1/auth/me 看到的非敏感信息。不含密码哈希、会话值、机器凭据。"""
    row = conn.execute(
        text(
            """
            SELECT h.account_id, h.login_name, h.enabled, h.must_change_pw, h.browser_admin,
                   a.organization_id, a.kind, a.active, a.name, a.capability,
                   a.avatar_evidence_id
            FROM human_accounts h
            JOIN actors a ON a.actor_id = h.actor_id
            WHERE h.actor_id = :a
            """
        ),
        {"a": actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "尚未开通账号")
    return {
        "account_id": row.account_id,
        "actor_id": actor_id,
        "login_name": row.login_name,
        "name": row.name,
        "kind": row.kind,
        "organization_id": row.organization_id,
        "enabled": row.enabled,
        "active": row.active,
        "must_change_password": row.must_change_pw,
        "browser_admin": row.browser_admin,
        "capability": row.capability,
        # 有没有上传头像（2026-11-28）：网页「我的」页据此显示
        # 「上传头像 / 换一张头像」和「移除头像」两个按钮。
        # ★ 少了这个字段，上传后按钮不变、移除按钮永远不出现。
        "has_avatar": bool(row.avatar_evidence_id),
    }


__all__ = [
    "MIN_PASSWORD_LEN", "MAX_PASSWORD_LEN",
    "normalize_login_name", "validate_password", "hash_password",
    "create_human_account", "set_password", "change_own_password",
    "login", "revoke_session", "revoke_sessions_for_actor", "account_view",
]
