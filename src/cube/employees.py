"""员工名册与项目资格（执行计划 v1.2 §10.9.2-1 / §10.9.3-3、§10.9.3-4）。

边界钉死这几条：

- 员工**沿用 actors**，不新建 HR 表，也不新建第二份员工档案。
- 停用不是物理删除：历史提交与审核署名一律保留，改的是 `active` 与账号 `enabled`。
- **删除**（v1.1.0）只允许用于「无业务关联的误建员工」，而且是**软删**：
  置 `active = FALSE` + `deleted_at`，不物理删成果/审核/审计，保留最小身份墓碑。
  已有任务/成果/审核记录的只能停用、保留历史。
- 防锁死：不能停用/删除自己，也不能停用/删除最后一个有效浏览器管理员
  （同一事务加锁检查）。
- 入职不扩权：只往 `project_memberships` / `access_grants` 写既有枚举里的角色，
  不因为人进了公司就自动拿到全项目读权。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from . import accounts as accounts_mod
from .auth import (
    CubeError,
    Principal,
    audit,
    new_id,
    require_browser_admin,
    require_org,
)

VALID_KINDS = ("human", "agent")
VALID_PROJECT_ROLES = ("owner", "manager", "member", "viewer")


def _iso(value: Any) -> str | None:
    """数据库时间列不能直接进 JSONResponse，统一转 ISO 8601 字符串。"""
    return value.isoformat() if value is not None else None


def _employee_row(conn: Any, organization_id: str, actor_id: str) -> Any:
    """读一个员工。**已删除的身份一律当作不存在**：删除对用户表现为从名单移除。"""
    return conn.execute(
        text(
            """
            SELECT a.actor_id, a.name, a.kind, a.active, a.capability,
                   a.avatar_evidence_id,
                   h.login_name, h.enabled AS account_enabled,
                   h.browser_admin, h.must_change_pw
            FROM actors a
            LEFT JOIN human_accounts h ON h.actor_id = a.actor_id
            WHERE a.organization_id = :o AND a.actor_id = :a AND a.deleted_at IS NULL
            """
        ),
        {"o": organization_id, "a": actor_id},
    ).one_or_none()


def _deleted_at(conn: Any, organization_id: str, actor_id: str) -> Any:
    """这个身份是否已被删除（返回 deleted_at，未删/不存在返回 None）。"""
    return conn.execute(
        text("SELECT deleted_at FROM actors "
             "WHERE organization_id = :o AND actor_id = :a"),
        {"o": organization_id, "a": actor_id},
    ).scalar()


def _view(conn: Any, row: Any, include_workstations: bool = True) -> dict:
    out = {
        "actor_id": row.actor_id,
        "name": row.name,
        "kind": row.kind,
        "active": row.active,
        "capability": row.capability,
        "login_name": row.login_name,
        "account_enabled": row.account_enabled,
        "browser_admin": row.browser_admin,
        "must_change_password": row.must_change_pw,
        # 有没有上传头像（2026-11-28）：前端据此决定画图还是画首字，
        # 免得名单里每个人都白拉一次 404 才知道有没有图。
        "has_avatar": bool(getattr(row, "avatar_evidence_id", None)),
    }
    if include_workstations:
        rows = conn.execute(
            text(
                """
                SELECT w.workstation_id, w.name
                FROM workstation_assignments wa
                JOIN workstations w ON w.workstation_id = wa.workstation_id
                WHERE wa.actor_id = :a AND wa.revoked_at IS NULL
                ORDER BY w.name
                """
            ),
            {"a": row.actor_id},
        ).all()
        out["workstations"] = [
            {"workstation_id": r.workstation_id, "name": r.name} for r in rows
        ]
        prows = conn.execute(
            text(
                """
                SELECT p.project_id, p.name, pm.role, p.created_at
                FROM project_memberships pm
                JOIN projects p ON p.project_id = pm.project_id
                WHERE pm.actor_id = :a AND pm.revoked_at IS NULL
                ORDER BY p.name
                """
            ),
            {"a": row.actor_id},
        ).all()
        # 带 created_at：同名项目靠真实创建日期与短编号区分，不自动合并也不改名。
        out["projects"] = [
            {"project_id": r.project_id, "name": r.name, "role": r.role,
             "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in prows
        ]
        # 连接摘要只给名称/状态/ID，绝不含哈希或明文
        crows = conn.execute(
            text(
                """
                SELECT id, connection_name, connection_kind, issued_at, expires_at, revoked_at
                FROM credentials
                WHERE actor_id = :a
                ORDER BY issued_at DESC
                """
            ),
            {"a": row.actor_id},
        ).all()
        # 过期判定**必须跟现在比**。
        # 原来只要「有到期日」就算 expired：一周后才到期、现在明明还能用的连接，
        # 在员工详情里被说成「已过期」（实测：到期 2026-11-05 的连接显示已过期）。
        # 「我的 → 工具连接」那边一直是对的（employees.py:832 那份按 now() 判），
        # 两处口径必须一致，不能一边说有效一边说过期。
        now = datetime.now(timezone.utc)
        out["connections"] = [
            {
                "credential_id": r.id,
                "connection_name": r.connection_name,
                "connection_kind": r.connection_kind,
                "status": "revoked" if r.revoked_at is not None
                          else ("expired" if (r.expires_at is not None and r.expires_at <= now)
                                else "active"),
                "expires_at": _iso(r.expires_at),
            }
            for r in crows
        ]
    return out


def list_employees(conn: Any, principal: Principal, include_inactive: bool = True) -> dict:
    require_browser_admin(principal)
    sql = """
        SELECT a.actor_id, a.name, a.kind, a.active, a.capability,
               a.avatar_evidence_id,
               h.login_name, h.enabled AS account_enabled,
               h.browser_admin, h.must_change_pw
        FROM actors a
        LEFT JOIN human_accounts h ON h.actor_id = a.actor_id
        WHERE a.organization_id = :o AND a.deleted_at IS NULL
    """
    if not include_inactive:
        sql += " AND a.active = TRUE"
    sql += " ORDER BY a.kind, a.name"
    rows = conn.execute(text(sql), {"o": principal.organization_id}).all()
    out = []
    for r in rows:
        item = _view(conn, r)
        # 列表上那一列「进行中」必须是真的数。以前列表不带这个字段，
        # 前端只能显示「—」，一整列都是占位符，等于没有这一列。
        item["open_tasks"] = _open_tasks(conn, r.actor_id)
        out.append(item)
    return {"employees": out}


def _open_tasks(conn: Any, actor_id: str) -> int:
    """这个人手上还没结的活：他是有效负责人，且任务还没完成/取消。"""
    return conn.execute(
        text(
            """
            SELECT count(*) FROM task_assignments ta
            JOIN tasks t ON t.task_id = ta.task_id
            WHERE ta.actor_id = :a AND ta.role = 'responsible' AND ta.revoked_at IS NULL
              AND t.status IN ('ready', 'in_progress', 'review')
            """
        ),
        {"a": actor_id},
    ).scalar_one()


def get_employee(conn: Any, principal: Principal, actor_id: str) -> dict:
    require_browser_admin(principal)
    row = _employee_row(conn, principal.organization_id, actor_id)
    if row is None:
        raise CubeError("NOT_FOUND", "员工不存在")
    out = _view(conn, row)
    out["open_tasks"] = _open_tasks(conn, actor_id)
    # UX17：删除资格**明确判定**给前端，不要让页面上的人猜。
    # 「有业务记录 → 只能停用」是既有服务端规则，这里只是把判定结果如实带出去；
    # 服务端最终校验保留，前端禁用**不替代**它。
    refs = _business_references(conn, actor_id)
    out["deletable"] = not refs
    out["delete_blocked_by"] = refs
    return out


def create_employee(
    conn: Any,
    principal: Principal,
    name: str,
    kind: str,
    capability: str | None = None,
    login_name: str | None = None,
    temp_password: str | None = None,
    browser_admin: bool = False,
) -> dict:
    """登记新员工。真人可同时建登录账号；独立 AI 不设密码。"""
    require_browser_admin(principal)
    if kind not in VALID_KINDS:
        raise CubeError("INVALID_ARGUMENT", "kind 只能是 human 或 agent")
    clean_name = (name or "").strip()
    if not clean_name:
        raise CubeError("INVALID_ARGUMENT", "姓名不能为空")
    if len(clean_name) > 64:
        raise CubeError("INVALID_ARGUMENT", "姓名过长")

    if kind == "human" and login_name and not temp_password:
        # 不给默认密码：随机生成一个管理员自己都不知道的密码，等于建了一个
        # 谁都登不进去的死账号。§10.9.2「不把无密码账户自动设默认密码」。
        raise CubeError("INVALID_ARGUMENT", "为真人开通账号时必须给一次性初始密码")
    if kind == "agent" and (temp_password or login_name):
        raise CubeError("INVALID_ARGUMENT", "独立 AI 不设密码，用机器凭据接入")
    # 管理员标志不能由普通成员自报，也不接受在创建普通员工时开门户管理员。
    admin_flag = bool(browser_admin)

    actor_id = new_id("actor")
    conn.execute(
        text(
            """
            INSERT INTO actors (actor_id, organization_id, kind, name, active, capability)
            VALUES (:a, :o, :k, :n, TRUE, :cap)
            """
        ),
        {"a": actor_id, "o": principal.organization_id, "k": kind, "n": clean_name,
         "cap": (capability or "").strip() or None},
    )
    # 新员工默认给一个组织级 member 角色，这样他在项目发布时能成为项目成员。
    # 这不是「入职即给全项目读权」，项目权限仍要按项目逐个授予。
    conn.execute(
        text(
            """
            INSERT INTO access_grants (grant_id, actor_id, organization_id, role, granted_by)
            VALUES (:g, :a, :o, 'member', :by) ON CONFLICT DO NOTHING
            """
        ),
        {"g": f"grant-{actor_id}-member", "a": actor_id,
         "o": principal.organization_id, "by": principal.actor_id},
    )

    account = None
    if kind == "human" and login_name:
        # 管理员为本公司真人设置一次性临时密码并标「须改密」。
        # 密码只在本函数内部走 Argon2id，不返显、不入审计正文。
        account = accounts_mod.create_human_account(
            conn, principal, actor_id, login_name,
            temp_password,
            browser_admin=admin_flag,
            must_change_pw=True,
        )

    audit(conn, principal, "create_employee", actor_id,
          {"kind": kind, "name": clean_name, "has_account": account is not None})
    row = _employee_row(conn, principal.organization_id, actor_id)
    return _view(conn, row)


def update_employee(
    conn: Any,
    principal: Principal,
    actor_id: str,
    name: str | None = None,
    capability: str | None = None,
    active: bool | None = None,
) -> dict:
    """改名、改能力、启用/停用。停用保留全部历史署名。"""
    require_browser_admin(principal)
    row = _employee_row(conn, principal.organization_id, actor_id)
    if row is None:
        # 已被删除的身份在名单里已经不存在了，但要说清为什么不能「重新启用」复活它。
        if _deleted_at(conn, principal.organization_id, actor_id) is not None:
            raise CubeError(
                "FORBIDDEN",
                "该员工已被删除，不能再修改或重新启用；历史记录保留在审计里",
            )
        raise CubeError("NOT_FOUND", "员工不存在")

    if name is not None:
        clean = name.strip()
        if not clean:
            raise CubeError("INVALID_ARGUMENT", "姓名不能为空")
        conn.execute(text("UPDATE actors SET name = :n WHERE actor_id = :a"),
                     {"n": clean, "a": actor_id})
    if capability is not None:
        conn.execute(text("UPDATE actors SET capability = :c WHERE actor_id = :a"),
                     {"c": capability.strip() or None, "a": actor_id})

    if active is not None and bool(active) != bool(row.active):
        if not active:
            _assert_can_deactivate(conn, principal, actor_id)
        conn.execute(text("UPDATE actors SET active = :v WHERE actor_id = :a"),
                     {"v": bool(active), "a": actor_id})
        if not active:
            # 停用真人：账号与会话立即失效，机器连接也一并失效。
            # 撤销的是「访问能力」，历史记录一律保留。
            conn.execute(text("UPDATE human_accounts SET enabled = FALSE, updated_at = now() "
                              "WHERE actor_id = :a"), {"a": actor_id})
            accounts_mod.revoke_sessions_for_actor(conn, actor_id)
            conn.execute(text("UPDATE credentials SET revoked_at = now() "
                              "WHERE actor_id = :a AND revoked_at IS NULL"), {"a": actor_id})
        else:
            # 重新启用**不恢复**此前已撤销的会话和连接。
            # 否则「停用—重启」就等于把所有旧钥匙复活一遍。
            conn.execute(text("UPDATE human_accounts SET enabled = TRUE, updated_at = now() "
                              "WHERE actor_id = :a"), {"a": actor_id})

    audit(conn, principal, "update_employee", actor_id,
          {"active": active, "name": name is not None, "capability": capability is not None})
    return _view(conn, _employee_row(conn, principal.organization_id, actor_id))


def _assert_can_deactivate(conn: Any, principal: Principal, actor_id: str,
                           verb: str = "停用") -> None:
    """§10.10 C6：不能停用/删除自己或最后一个有效浏览器管理员。同一事务加锁检查。

    `verb` 只影响提示措辞（停用 / 删除），判定逻辑完全一样。
    """
    if actor_id == principal.actor_id:
        raise CubeError("FORBIDDEN", f"不能{verb}自己；请让另一位管理员操作")

    # 加锁读，避免两个管理员并发停用彼此之后一个都不剩
    conn.execute(
        text("SELECT account_id FROM human_accounts WHERE actor_id = :a FOR UPDATE"),
        {"a": actor_id},
    ).one_or_none()
    target = _employee_row(conn, principal.organization_id, actor_id)
    if target is None:
        raise CubeError("NOT_FOUND", "员工不存在")
    if not target.browser_admin:
        return

    remaining = conn.execute(
        text(
            """
            SELECT count(*) FROM human_accounts h
            JOIN actors a ON a.actor_id = h.actor_id
            WHERE a.organization_id = :o AND h.browser_admin = TRUE AND h.enabled = TRUE
              AND a.active = TRUE AND a.deleted_at IS NULL AND h.actor_id <> :a
            """
        ),
        {"o": principal.organization_id, "a": actor_id},
    ).scalar_one()
    if remaining == 0:
        raise CubeError("FORBIDDEN", f"不能{verb}最后一个网页管理员，否则没人能再管员工")


# ---------------------------------------------------------------- 删除（v1.1.0）
#
# Owner 已明确：**无业务关联的误建员工允许删除；已有任务/成果/审核记录的只允许停用**。
#
# ── v1.1.0 补修：把「业务历史」判定收窄 ──────────────────────────────
#
# 旧口径把代理关系、工位承担、知识授权和**任何** audit_events 都算成业务历史，
# 于是「仅误建后配置过工位/连接、或只读接入留下审计」的身份**永远不能删除**。
#
# 新口径按一条线切：**他本人有没有在公司里产出过东西**。
#
#   A. 算业务历史 → 拒绝删除，提示改用「停用」：
#      他当过项目负责人/成员、写过草案、被派过活、问过答过问题、
#      交过成果、审过成果与计划、写/提过知识。
#   B. 不算业务历史 → 不阻止删除：
#      初始化、权限授予、工具连接、工位承担、知识空间容器、
#      以及**纯追溯**的审计记录。
#
# 重要：B 类记录**照样保留、照样不 CASCADE**。这里删掉的只是
# 「阻止删除」这条判定，不是数据本身。
#
# 特别地：
# - task_assignments 只要有**任何**行就算业务引用，含已 revoked 的
#   ——曾经被派过活，就说明这个身份在公司的历史里有位置，只能停用。
# - audit_events 只作**追溯事实**：仅登录 / 只读接入 / 配置留下的审计
#   不升级成业务产出，否则「只读接入过」的误建员工永远删不掉。
# - 所有 granted_by / appointed_by / acting_for 侧都是
#   **他给别人授权或代表别人**，属于配置与代理，不是他本人产出。
# - 一建号就自动长出来的东西继续不算：
#   credentials / access_grants / human_accounts / browser_sessions /
#   external_identities / idempotency_receipts

# (表名, 列名)。列名写死，避免把同名的别的列算进来。
#
# A. 算业务历史：他本人产出了东西。
_BUSINESS_REFERENCES: tuple[tuple[str, str], ...] = (
    # ── 项目层：他领过 / 建过 ──
    ("projects", "owner_actor_id"),
    ("project_memberships", "actor_id"),
    ("project_drafts", "owner_actor_id"),
    # ── 任务层：他干过、问过、答过 ──
    ("tasks", "assigned_actor_id"),
    ("task_assignments", "actor_id"),
    ("task_questions", "asked_by"),
    ("task_questions", "answered_by"),
    ("task_progress_notes", "actor_id"),
    # ── 成果层：他交过、审过 ──
    ("personal_notes", "owner_actor_id"),
    ("evidence_objects", "uploaded_by"),
    ("submissions", "submitted_by"),
    ("reviews", "reviewer_actor_id"),
    ("plan_reviews", "reviewer_actor_id"),
    ("task_change_drafts", "author_actor_id"),
    ("task_change_drafts", "reviewer_actor_id"),
    # ── 知识层：他写过知识、审过知识 ──
    ("knowledge_items", "owner_actor_id"),
    ("knowledge_versions", "proposed_by"),
    ("knowledge_reviews", "reviewer_actor_id"),
)

# B. 不算业务历史：配置、初始化、容器与纯追溯事实。
_CONFIG_REFERENCES: tuple[tuple[str, str], ...] = (
    # 代理关系 = 配置（谁代表谁）
    ("agent_delegations", "agent_actor_id"),
    ("agent_delegations", "human_actor_id"),
    # 工位承担 = 工位配置（他被排到哪个工位上）
    ("workstation_assignments", "actor_id"),
    ("workstation_assignments", "granted_by"),
    # 知识授权 = 授权配置（谁被授权读/确认/撤回）
    ("knowledge_grants", "actor_id"),
    ("knowledge_grants", "granted_by"),
    # 知识空间 = 容器（真正的产出由上面 knowledge_* 三条判定）
    ("knowledge_spaces", "owner_actor_id"),
    # 审计 = 纯追溯事实（仅登录 / 只读 / 配置留下的记录不算业务产出）
    ("audit_events", "actor_id"),
    # 公司初始化记录
    ("company_setup", "updated_by"),
    # 「他给别人授权或代表别人」：配置与代理，不是他本人产出
    ("project_memberships", "granted_by"),
    ("task_assignments", "granted_by"),
    ("reviews", "acting_for"),
    ("plan_reviews", "acting_for"),
    # 总控任命 = 角色任命（当前负责人是谁），不是业务产出
    ("org_leads", "actor_id"),
    ("org_leads", "appointed_by"),
)

# 判定全集 = A ∪ B。
#
# 这份并集是**判定全集**：任何一条 (表, 列) 都必须落在这两份清单之一。
# 不允许「把没列出的引用一律当成不阻塞」——那等于用漏判换通过。
# 下面两个断言把这条纪律钉在 import 期：清单变了、或者两份清单有重叠，
# 都会当场失败，而不是等到线上才发现某个引用被静默放过。
_REFERENCE_UNIVERSE: frozenset[tuple[str, str]] = frozenset(
    _BUSINESS_REFERENCES + _CONFIG_REFERENCES
)

# v1.1.0 补修之前的判定全集（旧口径）。
# 补修只允许**重新分类**，不允许增删判定对象。
_LEGACY_REFERENCE_UNIVERSE: frozenset[tuple[str, str]] = frozenset({
    ("agent_delegations", "agent_actor_id"),
    ("agent_delegations", "human_actor_id"),
    ("project_memberships", "actor_id"),
    ("project_memberships", "granted_by"),
    ("projects", "owner_actor_id"),
    ("project_drafts", "owner_actor_id"),
    ("workstation_assignments", "actor_id"),
    ("workstation_assignments", "granted_by"),
    ("tasks", "assigned_actor_id"),
    ("task_assignments", "actor_id"),
    ("task_assignments", "granted_by"),
    ("task_questions", "asked_by"),
    ("task_questions", "answered_by"),
    ("task_progress_notes", "actor_id"),
    ("personal_notes", "owner_actor_id"),
    ("evidence_objects", "uploaded_by"),
    ("knowledge_spaces", "owner_actor_id"),
    ("knowledge_items", "owner_actor_id"),
    ("knowledge_versions", "proposed_by"),
    ("knowledge_grants", "actor_id"),
    ("knowledge_grants", "granted_by"),
    ("knowledge_reviews", "reviewer_actor_id"),
    ("submissions", "submitted_by"),
    ("reviews", "reviewer_actor_id"),
    ("reviews", "acting_for"),
    ("audit_events", "actor_id"),
    ("company_setup", "updated_by"),
    ("org_leads", "actor_id"),
    ("org_leads", "appointed_by"),
    ("plan_reviews", "reviewer_actor_id"),
    ("plan_reviews", "acting_for"),
    ("task_change_drafts", "author_actor_id"),
    ("task_change_drafts", "reviewer_actor_id"),
})

assert len(_BUSINESS_REFERENCES) + len(_CONFIG_REFERENCES) == len(_REFERENCE_UNIVERSE), (
    "业务引用与配置引用两份清单有重叠：同一个 (表, 列) 不能同时算与不算业务历史"
)
assert _REFERENCE_UNIVERSE == _LEGACY_REFERENCE_UNIVERSE, (
    "引用判定全集变了：新增或删除 (表, 列) 必须同时说明它算不算业务历史"
)

# 表 → 人话标签：告诉用户「是哪一类引用挡住了删除」，而不是丢一串表名。
_REFERENCE_LABELS: dict[str, str] = {
    "agent_delegations": "代理关系",
    "project_memberships": "项目成员资格",
    "projects": "项目归属",
    "project_drafts": "计划草案",
    "workstation_assignments": "工位承担",
    "tasks": "任务点名",
    "task_assignments": "任务分工",
    "task_questions": "任务提问",
    "task_progress_notes": "任务进展",
    "personal_notes": "个人便签",
    "evidence_objects": "成果文件",
    "knowledge_spaces": "知识空间",
    "knowledge_items": "知识条目",
    "knowledge_versions": "知识候选",
    "knowledge_grants": "知识授权",
    "knowledge_reviews": "知识审核",
    "submissions": "成果提交",
    "reviews": "审核记录",
    "audit_events": "操作审计",
    "company_setup": "公司初始化记录",
    "org_leads": "总控任命",
    "plan_reviews": "计划审核",
    "task_change_drafts": "要求变更草案",
}


def _business_references(conn: Any, actor_id: str) -> list[str]:
    """这个身份还有哪些**业务历史**引用（返回去重后的中文标签）。

    只查 `_BUSINESS_REFERENCES`：那是「他本人产出过东西」的清单。
    `_CONFIG_REFERENCES`（配置 / 初始化 / 容器 / 纯追溯审计）**不查**——
    它们不阻止删除，但记录本身照样保留、照样不 CASCADE。

    表名与列名来自模块内写死的常量，不是外部输入；
    这里拼进 SQL 只是为了少写十几条几乎一样的查询。
    """
    labels: list[str] = []
    for table, column in _BUSINESS_REFERENCES:
        # 本人空间内的便签随员工删除。旧 AI 便签及共享业务仍按原规则保留。
        extra = " AND space_id IS NULL" if table == "personal_notes" else ""
        n = conn.execute(
            text(f"SELECT count(*) FROM {table} WHERE {column} = :a{extra}"), {"a": actor_id}
        ).scalar_one()
        if n:
            label = _REFERENCE_LABELS.get(table, table)
            if label not in labels:
                labels.append(label)
    return labels


def delete_employee(conn: Any, principal: Principal, actor_id: str) -> dict:
    """删除一个**没有业务历史**的误建员工。

    「没有业务历史」= 这个身份**本人没有在公司里产出过东西**
    （没领过项目、没干过活、没交过成果、没审过、没写过知识）。
    只有初始化 / 权限授予 / 工具连接 / 工位承担 / 只读审计的**不阻止删除**，
    详见本模块 `_BUSINESS_REFERENCES` 与 `_CONFIG_REFERENCES` 的注释。

    删除是**软删**：
    - `actors.active = FALSE`、`actors.deleted_at = now()`；
    - 账号禁用、会话失效、机器连接撤销（旧连接立刻失效）；
    - 成果/审核/审计**一行不删**，只保留最小身份墓碑（姓名/类型/组织）与操作审计；
    - 名单里不再出现，且**不能靠重新启用复活**（停用仍可重新启用）。

    重复删除同一身份是幂等的：原样返回，不改状态，也不牵连别的身份。
    """
    require_browser_admin(principal)
    row = conn.execute(
        text("SELECT actor_id, name, kind, organization_id, deleted_at FROM actors "
             "WHERE actor_id = :a AND organization_id = :o FOR UPDATE"),
        {"a": actor_id, "o": principal.organization_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "员工不存在")
    if row.deleted_at is not None:
        # 已经删过了：幂等返回，绝不牵连别的身份。
        return {"actor_id": actor_id, "deleted_at": _iso(row.deleted_at)}

    # 防锁死与最后一个管理员保护：与停用同一套判定，只换措辞。
    _assert_can_deactivate(conn, principal, actor_id, verb="删除")

    refs = _business_references(conn, actor_id)
    if refs:
        # 有业务关联 → 只能停用。**不自动停用**：是「删」还是「停」由人决定。
        raise CubeError(
            "CONFLICT",
            f"这个员工已有业务记录（{'、'.join(refs)}），不能删除；"
            "请改用「停用」——停用会保留全部历史，只收回访问能力",
        )

    conn.execute(text("UPDATE actors SET active = FALSE, deleted_at = now() "
                      "WHERE actor_id = :a"), {"a": actor_id})
    from . import review_work as _rw_rel
    _rw_rel.release_actor_claims(conn, principal.organization_id, actor_id, "actor_deactivated")
    # 访问能力立即失效：账号、会话、机器连接。
    conn.execute(text("UPDATE human_accounts SET enabled = FALSE, updated_at = now() "
                      "WHERE actor_id = :a"), {"a": actor_id})
    accounts_mod.revoke_sessions_for_actor(conn, actor_id)
    conn.execute(text("UPDATE credentials SET revoked_at = now() "
                      "WHERE actor_id = :a AND revoked_at IS NULL"), {"a": actor_id})

    deleted_at = conn.execute(text("SELECT deleted_at FROM actors WHERE actor_id = :a"),
                              {"a": actor_id}).scalar_one()
    from .personal import delete_employee_space

    removed = delete_employee_space(conn, principal.organization_id, actor_id)
    audit(conn, principal, "delete_employee", actor_id,
          {"name": row.name, "kind": row.kind, "personal_spaces_deleted": removed})
    return {"actor_id": actor_id, "deleted_at": _iso(deleted_at)}


# ---------------------------------------------------------------- 项目资格


def add_project_member(
    conn: Any, principal: Principal, project_id: str, actor_id: str, role: str
) -> dict:
    """授予项目资格。只由既有有权项目管理者或本公司管理员操作。

    入职**不**因此扩权：这里写的就是 project_memberships 既有语义，
    角色限既有枚举，目标必须是同公司、启用中的员工。
    """
    if role not in VALID_PROJECT_ROLES:
        raise CubeError("INVALID_ARGUMENT", "项目角色只能是 " + "/".join(VALID_PROJECT_ROLES))

    proj = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)

    _assert_can_manage_project(conn, principal, project_id)

    target = conn.execute(
        text("SELECT active, deleted_at FROM actors WHERE actor_id = :a AND organization_id = :o"),
        {"a": actor_id, "o": proj.organization_id},
    ).one_or_none()
    if target is None:
        raise CubeError("FORBIDDEN", "目标员工不属本公司")
    if target.deleted_at is not None:
        raise CubeError("FORBIDDEN", "目标员工已删除")
    if not target.active:
        raise CubeError("FORBIDDEN", "目标员工已停用")

    conn.execute(
        text(
            """
            INSERT INTO project_memberships (project_id, actor_id, role, granted_by, revoked_at)
            VALUES (:p, :a, :r, :by, NULL)
            ON CONFLICT (project_id, actor_id)
            DO UPDATE SET role = EXCLUDED.role, granted_by = EXCLUDED.granted_by,
                          revoked_at = NULL
            """
        ),
        {"p": project_id, "a": actor_id, "r": role, "by": principal.actor_id},
    )
    audit(conn, principal, "add_project_member", project_id,
          {"actor_id": actor_id, "role": role})
    return {"project_id": project_id, "actor_id": actor_id, "role": role}


def revoke_project_member(conn: Any, principal: Principal, project_id: str, actor_id: str) -> dict:
    require_browser_admin(principal)
    proj = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)
    _assert_can_manage_project(conn, principal, project_id)
    conn.execute(
        text("UPDATE project_memberships SET revoked_at = now() "
             "WHERE project_id = :p AND actor_id = :a AND revoked_at IS NULL"),
        {"p": project_id, "a": actor_id},
    )
    audit(conn, principal, "revoke_project_member", project_id, {"actor_id": actor_id})
    return {"project_id": project_id, "actor_id": actor_id, "revoked": True}


def _assert_can_manage_project(conn: Any, principal: Principal, project_id: str) -> None:
    """既有项目管理者，或本公司网页管理员（机器管理员语义另走机器接口）。"""
    if principal.auth_method == "browser_session" and principal.browser_admin:
        return
    if principal.is_admin:
        return
    role = conn.execute(
        text("SELECT role FROM project_memberships "
             "WHERE project_id = :p AND actor_id = :a AND revoked_at IS NULL"),
        {"p": project_id, "a": principal.actor_id},
    ).scalar()
    if role not in ("owner", "manager"):
        raise CubeError("FORBIDDEN", "只有项目负责人或本公司管理员能管理人员")


# ---------------------------------------------------------------- 工具连接（网页管理员入口）


def issue_connection(
    conn: Any,
    principal: Principal,
    actor_id: str,
    connection_name: str | None = None,
    expires_at: str | None = None,
) -> dict:
    """网页管理员为本公司启用中的员工签发一条**非管理员**工具连接。

    定点裁决 R3：原 /credentials 只认 Bearer（§10.10 C3 的正确取舍），
    但那让「账号密码登录 → 完成接入」这条链断在最后一步。本入口是浏览器
    专用入口，各自校验自己的真实授权，底层铸造复用 service.mint_credential。

    连接类型由**目标员工类型**决定，不由请求体指定：
    真人 → human_tool（他本人的某个工具，不是新员工）；
    独立 AI → agent。
    明文只在这一次响应返回，之后任何接口都取不回。
    """
    require_browser_admin(principal)

    name = (connection_name or "").strip()
    if not name:
        raise CubeError("INVALID_ARGUMENT", "请给这个连接起个名字，方便以后区分是哪台工具")
    if len(name) > 64:
        raise CubeError("INVALID_ARGUMENT", "连接名称过长")

    target = conn.execute(
        text("SELECT organization_id, kind, active, deleted_at FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if target is None or target.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "目标员工不属本公司")
    if target.deleted_at is not None:
        raise CubeError("FORBIDDEN", "目标员工已删除，不能再给他发连接")
    if not target.active:
        raise CubeError("FORBIDDEN", "目标员工已停用，不能再给他发连接")

    from .service import _validate_expires_at, mint_credential

    _validate_expires_at(expires_at)
    kind = "human_tool" if target.kind == "human" else "agent"
    return mint_credential(conn, principal, actor_id, expires_at, name, kind)


def revoke_connection(conn: Any, principal: Principal, actor_id: str, credential_id: str) -> dict:
    """网页管理员撤销某员工的一条工具连接。

    必须确认这条凭据**确实属于该员工且属本公司**——否则拿别人的
    credential_id 就能撤掉机器管理员凭据。管理员凭据一律拒撤。
    """
    require_browser_admin(principal)

    row = conn.execute(
        text(
            "SELECT c.actor_id, c.is_admin, c.revoked_at, a.organization_id "
            "FROM credentials c JOIN actors a ON a.actor_id = c.actor_id "
            "WHERE c.id = :c"
        ),
        {"c": credential_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "连接不存在")
    if row.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "该连接不属本公司")
    if row.actor_id != actor_id:
        raise CubeError("FORBIDDEN", "该连接不属于这个员工")
    if row.is_admin:
        raise CubeError("FORBIDDEN", "不能从网页撤销机器管理员凭据")
    if row.revoked_at is not None:
        return {"credential_id": credential_id, "already_revoked": True}

    conn.execute(text("UPDATE credentials SET revoked_at = now() WHERE id = :c"),
                 {"c": credential_id})
    # 撤销连接只撤这一把钥匙，不停用真人本人（§10.9.2-6 明确要求）。
    audit(conn, principal, "revoke_connection", credential_id,
          {"target_actor": actor_id})
    return {"credential_id": credential_id, "revoked": True}


def assign_workstations(conn: Any, principal: Principal, actor_id: str,
                        workstation_ids: list[str]) -> dict:
    """给员工分配工位（可多选）。复用既有工位指派判定与审计。"""
    require_browser_admin(principal)
    from . import workstation as ws_mod

    assigned, skipped = [], []
    for wid in workstation_ids or []:
        res = ws_mod.assign_workstation(conn, principal, wid, actor_id)
        (assigned if not res.get("already") else skipped).append(wid)
    return {"actor_id": actor_id, "assigned": assigned, "already": skipped}


def revoke_workstations(conn: Any, principal: Principal, actor_id: str,
                        workstation_ids: list[str]) -> dict:
    require_browser_admin(principal)
    from . import workstation as ws_mod

    revoked = []
    for wid in workstation_ids or []:
        res = ws_mod.revoke_workstation(conn, principal, wid, actor_id)
        if res.get("revoked"):
            revoked.append(wid)
    return {"actor_id": actor_id, "revoked": revoked}


# ---------------------------------------------------------------- 本人工具连接（自助入口）

def list_my_connections(conn: Any, principal: Principal) -> dict:
    """列出**当前登录者本人**的工具连接，逐条给出真实验证状态。

    为什么要有这个入口：此前「我的」页只有「生成/复制指令」，没有本人连接清单，
    老板要管自己的连接只能绕进员工名单再找自己。走管理名单不是本人自助路径。

    边界钉死：
    - 只读本人自己的连接，**不读别人的**，也不暴露任何别的员工的状态；
    - 每条连接**各自**判验证状态，不做「一把通则全部通」的归纳；
    - 「已签发」不等于「已验证」：只有这把凭据自己用 Bearer 动过手才算验证；
    - 机器管理员凭据不是「某人的工具接入」，不进这份清单；
    - 不含哈希、不含明文。

    **读自己名下的连接不构成越权**，所以这里**不额外限制认证方式**
    （既有行为：网页会话与机器凭据都能读自己的清单）——
    101 号只新增了「自助签发」，没有把既有读/撤路径收紧。
    """
    from .setup import BEARER_ACTIVITY_ACTIONS

    rows = conn.execute(
        text(
            "SELECT c.id, c.connection_name, c.connection_kind, c.is_admin, "
            "       c.issued_at, c.expires_at, c.revoked_at, "
            "  (SELECT count(*) FROM audit_events e "
            "     WHERE e.credential_id = c.id AND e.auth_method = 'bearer' "
            "       AND e.action = ANY(:acts)) AS activity "
            "FROM credentials c WHERE c.actor_id = :a ORDER BY c.issued_at DESC"
        ),
        {"a": principal.actor_id, "acts": list(BEARER_ACTIVITY_ACTIONS)},
    ).all()

    now = datetime.now(timezone.utc)
    out = []
    for c in rows:
        if c.connection_kind not in ("human_tool", "agent"):
            # 机器管理员凭据是运维身份，不是「某个人或某个 AI 的工具接入」。
            continue
        revoked = c.revoked_at is not None
        expired = (not revoked) and c.expires_at is not None and c.expires_at <= now
        if revoked:
            status = "revoked"
        elif expired:
            status = "expired"
        elif (c.activity or 0) > 0:
            status = "verified"
        else:
            status = "issued_unverified"
        out.append({
            "credential_id": c.id,
            "connection_name": c.connection_name,
            "connection_kind": c.connection_kind,
            "status": status,
            "activity": int(c.activity or 0),
            "issued_at": _iso(c.issued_at),
            "revoked_at": _iso(c.revoked_at),
            "expires_at": _iso(c.expires_at),
        })
    live = [x for x in out if x["status"] in ("verified", "issued_unverified")]
    return {
        "actor_id": principal.actor_id,
        "connections": out,
        "live_count": len(live),
        "verified_count": sum(1 for x in live if x["status"] == "verified"),
    }


def issue_my_connection(
    conn: Any,
    principal: Principal,
    connection_name: str | None = None,
    expires_at: str | None = None,
) -> dict:
    """**本人自助**签发一把属于自己的 AI 工具连接。

    解决的断点：此前「账号密码登录 → 完成接入」这条链**断在最后一步**——
    网页管理员能替员工签连接，但员工自己在「我的」页点不了；
    于是新同事入职必须先找管理员，第一台工具接不上。

    边界钉死（**只放宽这一条，不放宽别的**）：

    - **只能签给自己**：目标身份固定为当前登录者，**请求体不接受 actor_id**
      （不接受就是不给别人签的入口，不是「传了就忽略」）。
    - **必须网页登录**：`auth_method` 必须是 `browser_session`。
      机器 Bearer 走这条路等于「AI 自己给自己无限发钥匙」——不开放。
    - **必须已完成改密**：`must_change_pw` 为真时整条业务接口已被上层拒绝
      （`_MUST_CHANGE_ALLOWED` 白名单之外一律 FORBIDDEN），这里再钉一次，
      不依赖上层顺序。
    - **连接类型由本人身份决定**：真人 → `human_tool`（他本人的某个工具，
      **不是新员工**）；独立 AI → `agent`。
    - **不增加任何权限**：`mint_credential` 写出的凭据 `is_admin=FALSE`，
      **不写 access_grants / workstation_assignments / project_memberships**——
      自助签发一把钥匙，**不给人加工位、项目权或管理员权**。
    - 管理员**仍然**可以通过 `issue_connection` 给别人签发，这条不受影响。

    明文只在这一次响应返回，之后任何接口都取不回。
    """
    if principal.auth_method != "browser_session":
        raise CubeError(
            "FORBIDDEN",
            "自助签发只认网页登录会话：机器凭据不能给自己签连接",
        )
    if principal.must_change_pw:
        raise CubeError(
            "FORBIDDEN",
            "请先修改初始密码，再生成自己的工具接入指令",
        )

    name = (connection_name or "").strip()
    if not name:
        raise CubeError("INVALID_ARGUMENT", "请给这个连接起个名字，方便以后区分是哪台工具")
    if len(name) > 64:
        raise CubeError("INVALID_ARGUMENT", "连接名称过长")

    target = conn.execute(
        text("SELECT organization_id, kind, active, deleted_at FROM actors WHERE actor_id = :a"),
        {"a": principal.actor_id},
    ).one_or_none()
    if target is None or target.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "身份不属本公司")
    if target.deleted_at is not None or not target.active:
        raise CubeError("FORBIDDEN", "账号已停用或删除，不能再签发连接")

    from .service import _validate_expires_at, mint_credential

    _validate_expires_at(expires_at)
    kind = "human_tool" if target.kind == "human" else "agent"
    result = mint_credential(conn, principal, principal.actor_id, expires_at, name, kind)
    # 自助签发在审计里留痕，便于事后分清「自己签的」与「管理员代签的」。
    audit(conn, principal, "issue_connection_self", result["credential_id"],
          {"connection_name": name, "connection_kind": kind, "expires_at": expires_at})
    return result


def revoke_my_connection(conn: Any, principal: Principal, credential_id: str) -> dict:
    """撤销**当前登录者本人**的一把工具连接。

    只撤这一把钥匙，不停用本人账号，也不碰别人的连接或机器管理员凭据。
    判定与既有 `revoke_connection` 一致，只是**主体固定为当前登录者**，
    因此不需要网页管理员权限——但也因此只能撤自己的。

    **读/撤自己名下的连接不构成越权**，所以这里**不额外限制认证方式**
    （既有行为）——101 号只新增了「自助签发」，没有把既有路径收紧。
    """
    row = conn.execute(
        text(
            "SELECT c.actor_id, c.is_admin, c.revoked_at, a.organization_id "
            "FROM credentials c JOIN actors a ON a.actor_id = c.actor_id "
            "WHERE c.id = :c"
        ),
        {"c": credential_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "连接不存在")
    if row.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "该连接不属本公司")
    if row.actor_id != principal.actor_id:
        raise CubeError("FORBIDDEN", "只能撤销自己的连接")
    if row.is_admin:
        raise CubeError("FORBIDDEN", "不能从网页撤销机器管理员凭据")
    if row.revoked_at is not None:
        return {"credential_id": credential_id, "already_revoked": True}

    conn.execute(text("UPDATE credentials SET revoked_at = now() WHERE id = :c"),
                 {"c": credential_id})
    audit(conn, principal, "revoke_connection", credential_id,
          {"target_actor": principal.actor_id, "self_service": True})
    return {"credential_id": credential_id, "revoked": True}


__all__ = [
    "list_employees", "get_employee", "create_employee", "update_employee",
    "delete_employee",
    "add_project_member", "revoke_project_member",
    "issue_connection", "revoke_connection",
    "list_my_connections", "issue_my_connection", "revoke_my_connection",
    "assign_workstations", "revoke_workstations",
    "VALID_KINDS", "VALID_PROJECT_ROLES",
]
