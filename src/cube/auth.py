"""身份、委托、撤销与数据域隔离。

硬约束（冻结计划 §2 T02）：
- 真实操作者由后端凭据确定，请求体不得自报 actor_id / 角色 / 范围；
- AI 代理必须保留代表人和自身身份；
- 撤销与过期立即生效；
- 个人域与公司域按身份和存储查询双重控制。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text


class CubeError(Exception):
    """业务失败。code 对应冻结计划 §2.1 的错误语义。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def hash_token(token: str, pepper: str) -> str:
    """令牌只存安全哈希；明文只在签发时提供一次。"""
    return hmac.new(pepper.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_token(pepper: str) -> tuple[str, str]:
    """返回 (明文令牌, 令牌哈希)。明文只在这里出现一次。"""
    plain = secrets.token_urlsafe(32)
    return plain, hash_token(plain, pepper)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class Principal:
    """由有效凭据解析出的真实身份。请求体不能构造它。"""

    actor_id: str
    organization_id: str
    kind: str
    is_admin: bool
    # AI 代理的代表关系链；真人身份为空
    delegation_id: str | None = None
    acting_for: str | None = None
    # ── 真实认证来源（执行计划 v1.2 §10.9.2-7 / §10.10 C1）────────────────
    # 必须能回答「这次是谁、用哪一把钥匙进来的」。两把钥匙的 id 互斥：
    # Bearer 填 credential_id，Cookie 填 session_id，不允许同时有值。
    auth_method: str = "bearer"          # bearer | browser_session
    credential_id: str | None = None
    session_id: str | None = None
    connection_name: str | None = None
    # Web 管理员权只来自 human_accounts.browser_admin 的**当前值**，
    # 绝不从 credentials.is_admin 推导，反向也不推导。
    browser_admin: bool = False
    account_id: str | None = None
    must_change_pw: bool = False


def resolve_principal(conn: Any, token: str | None, pepper: str) -> Principal:
    """凭据 → 真实身份。无效 / 过期 / 已撤销一律 UNAUTHORIZED。"""
    if not token:
        raise CubeError("UNAUTHORIZED", "缺少访问凭据")

    row = conn.execute(
        text(
            """
            SELECT c.id, c.actor_id, c.is_admin, c.expires_at, c.revoked_at,
                   c.connection_name,
                   a.organization_id, a.kind, a.active
            FROM credentials c
            JOIN actors a ON a.actor_id = c.actor_id
            WHERE c.token_hash = :th
            """
        ),
        {"th": hash_token(token, pepper)},
    ).one_or_none()

    if row is None:
        raise CubeError("UNAUTHORIZED", "凭据无效")
    if row.revoked_at is not None:
        raise CubeError("UNAUTHORIZED", "凭据已撤销")
    if row.expires_at is not None and row.expires_at <= datetime.now(timezone.utc):
        raise CubeError("UNAUTHORIZED", "凭据已过期")
    if not row.active:
        raise CubeError("UNAUTHORIZED", "身份已停用")

    # AI 代理：解析有效委托链，保留自身身份与代表人
    delegation_id = acting_for = None
    if row.kind == "agent":
        d = conn.execute(
            text(
                """
                SELECT delegation_id, human_actor_id
                FROM agent_delegations
                WHERE agent_actor_id = :aid AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > now())
                ORDER BY granted_at DESC NULLS LAST
                LIMIT 1
                """
            ),
            {"aid": row.actor_id},
        ).one_or_none()
        if d is not None:
            delegation_id, acting_for = d.delegation_id, d.human_actor_id

    return Principal(
        actor_id=row.actor_id,
        organization_id=row.organization_id,
        kind=row.kind,
        is_admin=bool(row.is_admin),
        delegation_id=delegation_id,
        acting_for=acting_for,
        auth_method="bearer",
        credential_id=row.id,
        connection_name=row.connection_name,
    )


def resolve_session_principal(conn: Any, session_token: str | None, pepper: str) -> Principal:
    """Web Cookie → 真实身份。

    每次请求都**重新关联** browser_sessions + human_accounts + actors 并逐项检查：
    会话是否过期/撤销、账号是否 enabled、身份是否 active、browser_admin 的当前值。
    任何一项不满足立刻 401，不在旧会话里缓存权限（v1.2 §10.9.2-4 / §10.10 C2）。
    """
    if not session_token:
        raise CubeError("UNAUTHORIZED", "缺少会话")

    row = conn.execute(
        text(
            """
            SELECT s.session_id, s.account_id, s.expires_at, s.revoked_at,
                   h.actor_id, h.enabled, h.browser_admin, h.must_change_pw,
                   a.organization_id, a.kind, a.active
            FROM browser_sessions s
            JOIN human_accounts h ON h.account_id = s.account_id
            JOIN actors a ON a.actor_id = s.actor_id
            WHERE s.session_hash = :sh
            """
        ),
        {"sh": hash_token(session_token, pepper)},
    ).one_or_none()

    if row is None:
        raise CubeError("UNAUTHORIZED", "会话无效")
    if row.revoked_at is not None:
        raise CubeError("UNAUTHORIZED", "会话已撤销")
    if row.expires_at <= datetime.now(timezone.utc):
        raise CubeError("UNAUTHORIZED", "会话已过期")
    if not row.enabled:
        raise CubeError("UNAUTHORIZED", "账号已停用")
    if not row.active:
        raise CubeError("UNAUTHORIZED", "身份已停用")

    return Principal(
        actor_id=row.actor_id,
        organization_id=row.organization_id,
        kind=row.kind,
        # 机器 is_admin 与浏览器管理权分离：Web 会话的 is_admin 恒为 False。
        is_admin=False,
        auth_method="browser_session",
        session_id=row.session_id,
        credential_id=None,
        account_id=row.account_id,
        browser_admin=bool(row.browser_admin),
        must_change_pw=bool(row.must_change_pw),
    )


def require_browser_admin(principal: Principal) -> None:
    """Web 员工/账号管理只认 browser_session + 实时 browser_admin。

    §10.10 C3：管理权来源分离。持合法机器 Bearer 不因此获得浏览器管理权，
    反过来 browser_admin 也不生成机器管理员凭据。
    """
    if principal.auth_method != "browser_session":
        raise CubeError("FORBIDDEN", "员工与账号管理只认网页登录的管理员会话")
    if not principal.browser_admin:
        raise CubeError("FORBIDDEN", "需要网页管理员权限")


def is_org_admin(principal: Principal) -> bool:
    """本公司管理权：合法 Web 会话且**实时** browser_admin，或既有合法机器管理员。

    定点裁决 R2 要求工位管理这条路径也能被网页管理员走通。之前的实现只判
    `principal.is_admin`，而 `resolve_session_principal` 明确把浏览器会话的
    `is_admin` 置为 False，于是网页管理员点一下就是 403——按钮加了也白加。

    这里**不**改浏览器 Principal.is_admin（那会让浏览器会话继承机器管理员语义，
    正是 §10.10 C3 要切断的推导路径），也不伪造 Bearer。两个来源各自独立判定：
      - Web：auth_method=browser_session 且 browser_admin 当前为真；
      - 机器：凭据 is_admin，仍只看 credentials 本身。
    """
    if principal.auth_method == "browser_session":
        return bool(principal.browser_admin)
    return bool(principal.is_admin)


def require_org_admin(principal: Principal, what: str = "该操作") -> None:
    if not is_org_admin(principal):
        raise CubeError("FORBIDDEN", f"只有本公司管理员能{what}")


def has_role(conn: Any, actor_id: str, organization_id: str, role: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1 FROM access_grants
            WHERE actor_id = :aid AND organization_id = :oid
              AND role = :role AND revoked_at IS NULL
            LIMIT 1
            """
        ),
        {"aid": actor_id, "oid": organization_id, "role": role},
    ).one_or_none()
    return row is not None


def is_project_member(conn: Any, actor_id: str, project_id: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1 FROM project_memberships
            WHERE actor_id = :aid AND project_id = :pid AND revoked_at IS NULL
            LIMIT 1
            """
        ),
        {"aid": actor_id, "pid": project_id},
    ).one_or_none()
    return row is not None


def has_project_assignment(conn: Any, actor_id: str, project_id: str) -> bool:
    """这个身份在项目里**有没有活**（有效分工）。

    「成员资格」与「实际参与」是两件事：
    `publish_draft` 会把**未点名工位任务的有效承担者**自动补进 `project_memberships`，
    于是持有某工位的真人会**零分工**地成为项目成员——
    成员资格因此不等于参与。
    这里判定的是**真正的参与**：在这个项目里有一条未撤销的分工记录
    （responsible / reviewer），或有一条任务被点名给他。

    只用于**读可见性**；写路径仍用 `is_project_member`。
    """
    row = conn.execute(
        text(
            """
            SELECT 1
            FROM task_assignments ta
            JOIN tasks t ON t.task_id = ta.task_id
            JOIN milestones m ON m.milestone_id = t.milestone_id
            WHERE m.project_id = :pid AND ta.actor_id = :aid
              AND ta.revoked_at IS NULL
            LIMIT 1
            """
        ),
        {"aid": actor_id, "pid": project_id},
    ).one_or_none()
    if row is not None:
        return True
    named = conn.execute(
        text(
            """
            SELECT 1
            FROM tasks t
            JOIN milestones m ON m.milestone_id = t.milestone_id
            WHERE m.project_id = :pid AND t.assigned_actor_id = :aid
            LIMIT 1
            """
        ),
        {"aid": actor_id, "pid": project_id},
    ).one_or_none()
    return named is not None


def can_view_project(conn: Any, actor_id: str, project_id: str) -> bool:
    """项目**读可见性**：成员资格 **且** 在这个项目里有活。

    与 `is_project_member` 的差别（2026-11-16 佳姐可见性核查后修正）：
    - `is_project_member` = 「是不是这个项目的成员」→ **写路径**前置
      （派工要求被指派人已是成员），语义**不能改**；
    - 本函数 = 「能不能看见这个项目」→ **读路径**用。

    口径：**有分工才看得到项目**。
    没有分工的成员（工位持有人被自动补进成员表但一条活都没干）
    不再出现在项目列表里，也读不到项目详情。

    例外：**项目负责人 / 管理员恒可见**——他们要看全貌，
    「没有分工」不能变成「看不到自己负责的项目」。
    """
    if not is_project_member(conn, actor_id, project_id):
        return False
    role = project_role(conn, actor_id, project_id)
    if role in ("owner", "manager"):
        return True
    return has_project_assignment(conn, actor_id, project_id)


def is_org_member(conn: Any, actor_id: str, organization_id: str) -> bool:
    """持任一未撤销的组织授权即为组织成员。同一公司不等于无限授权。"""
    row = conn.execute(
        text(
            "SELECT 1 FROM access_grants WHERE actor_id = :aid AND organization_id = :oid "
            "AND revoked_at IS NULL LIMIT 1"
        ),
        {"aid": actor_id, "oid": organization_id},
    ).one_or_none()
    return row is not None


def is_active_actor_in_org(conn: Any, actor_id: str, organization_id: str) -> bool:
    """身份存在、未停用、确属该企业。用于校验被指派/交接对象。"""
    row = conn.execute(
        text(
            "SELECT 1 FROM actors WHERE actor_id = :aid AND organization_id = :oid "
            "AND active = TRUE LIMIT 1"
        ),
        {"aid": actor_id, "oid": organization_id},
    ).one_or_none()
    return row is not None


def project_role(conn: Any, actor_id: str, project_id: str) -> str | None:
    row = conn.execute(
        text(
            "SELECT role FROM project_memberships "
            "WHERE actor_id = :aid AND project_id = :pid AND revoked_at IS NULL LIMIT 1"
        ),
        {"aid": actor_id, "pid": project_id},
    ).one_or_none()
    return row.role if row is not None else None


def same_delegation_chain(conn: Any, a_actor: str, b_actor: str) -> bool:
    """判断两个 Actor 是否处于同一委托链（用于禁止代理冒充独立审核）。

    含：同人；一方是另一方的代理人；双方是同一人的代理人。

    这里比的是**全部历史委托**，不是当前那一条。
    两次独立复测各踩了同一个坑：
    - 第一轮（#468 SEC-04）：只看未撤销的委托，于是「撤销委托」就能让审核人
      立刻变成看起来独立的身份；
    - 第二轮（报告 A F-02 / B C-5）：只取最后一个委托人，于是「更换委托人」
      同样能让审核人变回独立——先代理执行者的真人，再改代理别人，就可以审核
      并把任务置为 accepted。

    Owner 已确认：不能换个工具名或变更代理关系冒充真正独立。
    所以委托人集合取历史上**曾经存在过**的全部：撤销和改派都只能收回当下的授权，
    抹不掉曾经同链这个事实。
    """
    if a_actor == b_actor:
        return True

    def _humans(actor: str) -> set[str]:
        rows = conn.execute(
            text(
                """
                SELECT DISTINCT human_actor_id FROM agent_delegations
                WHERE agent_actor_id = :aid AND human_actor_id IS NOT NULL
                """
            ),
            {"aid": actor},
        ).all()
        return {r.human_actor_id for r in rows}

    a_kind = conn.execute(
        text("SELECT kind FROM actors WHERE actor_id = :aid"), {"aid": a_actor}
    ).scalar()
    b_kind = conn.execute(
        text("SELECT kind FROM actors WHERE actor_id = :aid"), {"aid": b_actor}
    ).scalar()

    ha, hb = _humans(a_actor), _humans(b_actor)
    # 真人与其（历史上的）任何代理人同链
    if a_kind == "human" and a_actor in hb:
        return True
    if b_kind == "human" and b_actor in ha:
        return True
    # 两个 AI 曾经代表过同一个真人
    if a_kind == "agent" and b_kind == "agent" and (ha & hb):
        return True
    return False


def require_org(conn: Any, principal: Principal, organization_id: str) -> None:
    """数据域隔离：跨组织访问一律 FORBIDDEN，不靠上层过滤。"""
    if principal.organization_id != organization_id:
        raise CubeError("FORBIDDEN", "跨数据域访问被拒绝")


def audit(
    conn: Any,
    principal: Principal,
    action: str,
    target_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """写审计，**必须**带上本次请求的真实认证来源。

    v1.2 §10.10 C1：两个真人工具用同一 Actor、不同凭据时，审计要能区分；
    Web 登录则落真实 session_id。credential_id 与 session_id 互斥，
    历史行允许为空，新请求不得漏填来源。
    """
    import json

    conn.execute(
        text(
            """
            INSERT INTO audit_events
                (audit_id, organization_id, actor_id, delegation_id, action, target_id, detail,
                 credential_id, session_id, auth_method, connection_name)
            VALUES (:aid, :oid, :actor, :del, :action, :target, CAST(:detail AS jsonb),
                    :cred, :sess, :method, :conn)
            """
        ),
        {
            "aid": new_id("aud"),
            "oid": principal.organization_id,
            "actor": principal.actor_id,
            "del": principal.delegation_id,
            "action": action,
            "target": target_id,
            "detail": json.dumps(detail or {}, ensure_ascii=False),
            "cred": principal.credential_id,
            "sess": principal.session_id,
            "method": principal.auth_method,
            "conn": principal.connection_name,
        },
    )
