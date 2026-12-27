"""工位：公司的长期职责与工作能力。

核心约束（Owner 明确）：
- **同一套员工、工位和任务事实，不按真人与 AI 分成两套系统。**
  工位不看 kind，人和 AI 都通过 actor_id 关联。
- 工位可以由多名员工承担，也可以更换员工。
- 换人后新的有权员工必须能接续：看到历史进展、历史成果、工位规范。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from . import capabilities
from .auth import CubeError, Principal, audit, is_org_member, new_id, require_org, require_org_admin


# ---------------------------------------------------------------- 工位档案


def create_workstation(conn: Any, principal: Principal, name: str, responsibility: str,
                       work_standard: str | None = None, skills: list[str] | None = None,
                       knowledge_entry: str | None = None,
                       template_key: str | None = None) -> dict:
    """建工位。

    `template_key` 标记这个工位由哪个**工位模板**落库而来（可空）。
    库里对 (organization_id, template_key) 建了部分唯一索引，
    所以「反复确认同一模板」在并发下也只会建出一个工位。
    """
    require_org_admin(principal, "建立工位")
    wid = new_id("ws")
    import json

    if template_key:
        # 模板落库走 ON CONFLICT DO NOTHING：并发确认同一模板时，
        # 由 (organization_id, template_key) 的部分唯一索引挡住第二条，
        # 而不是抛 IntegrityError 把整个事务带崩（PG 里事务一旦报错就整体中止）。
        conn.execute(
            text(
                """
                INSERT INTO workstations
                    (workstation_id, organization_id, name, responsibility,
                     work_standard, skills, knowledge_entry, template_key)
                VALUES (:w, :o, :n, :r, :s, CAST(:k AS jsonb), :e, :t)
                ON CONFLICT (organization_id, template_key) WHERE template_key IS NOT NULL
                DO NOTHING
                """
            ),
            {"w": wid, "o": principal.organization_id, "n": name, "r": responsibility,
             "s": work_standard, "k": json.dumps(skills or [], ensure_ascii=False),
             "e": knowledge_entry, "t": template_key},
        )
        existing = conn.execute(
            text("SELECT workstation_id, name FROM workstations "
                 "WHERE organization_id = :o AND template_key = :t"),
            {"o": principal.organization_id, "t": template_key},
        ).one_or_none()
        if existing.workstation_id != wid:
            return {"workstation_id": existing.workstation_id, "name": existing.name,
                    "template_key": template_key, "created": False}
        audit(conn, principal, "create_workstation", wid,
              {"name": name, "template_key": template_key})
        return {"workstation_id": wid, "name": name, "template_key": template_key,
                "created": True}

    conn.execute(
        text(
            """
            INSERT INTO workstations
                (workstation_id, organization_id, name, responsibility,
                 work_standard, skills, knowledge_entry, template_key)
            VALUES (:w, :o, :n, :r, :s, CAST(:k AS jsonb), :e, :t)
            """
        ),
        {"w": wid, "o": principal.organization_id, "n": name, "r": responsibility,
         "s": work_standard, "k": json.dumps(skills or [], ensure_ascii=False),
         "e": knowledge_entry, "t": template_key},
    )
    audit(conn, principal, "create_workstation", wid,
          {"name": name, "template_key": template_key})
    return {"workstation_id": wid, "name": name, "template_key": template_key, "created": True}


def update_workstation(
    conn: Any, principal: Principal, workstation_id: str,
    name: str | None = None, responsibility: str | None = None,
    work_standard: str | None = None, skills: list[str] | None = None,
    knowledge_entry: str | None = None,
) -> dict:
    """修订工位档案。

    工位的工作标准是 AI 员工接单后必读的约束——真实实测里发现，
    「信息不足要先提问、不要猜着做」这类要求如果写不进去，
    AI 就只会猜完再交，不会走提问渠道。而工位一旦建好就不能改，
    等于写错一次就永远错在这里，所以修订能力是必需的。

    只传要改的字段；不传的保持原样。work_standard 传空字符串表示清空。
    """
    require_org_admin(principal, "修订工位档案")

    row = conn.execute(
        text("SELECT organization_id, active FROM workstations WHERE workstation_id = :w"),
        {"w": workstation_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "工位不存在")
    require_org(conn, principal, row.organization_id)
    if not row.active:
        raise CubeError("INVALID_TRANSITION", "已停用工位不可修订")

    import json

    sets, params = [], {"w": workstation_id}
    # changed 要报**规范字段名**，不是 SQL 占位参数名（n/r/s/k/e）。
    # 占位符名只是绑定用的内部代号，报给调用方与审计没有意义——
    # 审计里写 "fields": ["n"] 谁都看不懂改的是哪一项。
    changed_fields: list[str] = []
    if name is not None:
        sets.append("name = :n"); params["n"] = name; changed_fields.append("name")
    if responsibility is not None:
        sets.append("responsibility = :r"); params["r"] = responsibility
        changed_fields.append("responsibility")
    if work_standard is not None:
        sets.append("work_standard = :s"); params["s"] = work_standard
        changed_fields.append("work_standard")
    if skills is not None:
        sets.append("skills = CAST(:k AS jsonb)")
        params["k"] = json.dumps(skills, ensure_ascii=False)
        changed_fields.append("skills")
    if knowledge_entry is not None:
        sets.append("knowledge_entry = :e"); params["e"] = knowledge_entry
        changed_fields.append("knowledge_entry")

    if not sets:
        raise CubeError("INVALID_TRANSITION", "没有要修订的字段")

    conn.execute(text(f"UPDATE workstations SET {', '.join(sets)} WHERE workstation_id = :w"),
                 params)
    # 返回的 updated 与**本次新增审计**的 fields 用同一份口径（规范字段名）。
    changed = sorted(set(changed_fields))
    audit(conn, principal, "update_workstation", workstation_id, {"fields": changed})
    return {"workstation_id": workstation_id, "updated": changed}


def _holder_details(conn: Any, workstation_id: str) -> list[dict]:
    # 工位的承担人：编号 + 姓名 + 是人还是 AI。
    #
    # 编号是给机器看的，姓名才是给人看的（与任务视图里的 current_holder_names 同一口径）：
    # 只给编号的话，总控看到「执行工位由 knowledge-admin-agent 承担」，认不出是谁。
    rows = conn.execute(
        text("SELECT wa.actor_id, a.name AS actor_name, a.kind AS actor_kind "
             "FROM workstation_assignments wa "
             "LEFT JOIN actors a ON a.actor_id = wa.actor_id "
             "WHERE wa.workstation_id = :w AND wa.revoked_at IS NULL "
             "ORDER BY wa.granted_at"),
        {"w": workstation_id},
    ).all()
    return [{"actor_id": r.actor_id,
             "name": r.actor_name or r.actor_id,
             "kind": r.actor_kind} for r in rows]


def list_workstations(conn: Any, principal: Principal) -> dict:
    """当前身份有权看到的工位：自己承担的，或与自己无关但同企业的公开工位。"""
    rows = conn.execute(
        text(
            """
            SELECT w.workstation_id, w.name, w.responsibility, w.work_standard,
                   w.skills, w.knowledge_entry, w.active, w.template_key,
                   (SELECT count(*) FROM workstation_assignments a
                     WHERE a.workstation_id = w.workstation_id AND a.revoked_at IS NULL
                   ) AS holder_count,
                   EXISTS (SELECT 1 FROM workstation_assignments a2
                            WHERE a2.workstation_id = w.workstation_id
                              AND a2.actor_id = :aid AND a2.revoked_at IS NULL
                   ) AS mine
            FROM workstations w
            WHERE w.organization_id = :oid AND w.active = TRUE
            ORDER BY w.created_at
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id},
    ).all()
    out = []
    for r in rows:
        details = _holder_details(conn, r.workstation_id)
        out.append({
            "workstation_id": r.workstation_id, "name": r.name,
            "responsibility": r.responsibility, "work_standard": r.work_standard,
            "skills": r.skills or [], "knowledge_entry": r.knowledge_entry,
            "template_key": r.template_key,
            "holder_count": r.holder_count, "mine": bool(r.mine),
            "holders": [d["actor_id"] for d in details],
            # 承担人的姓名与真人/AI 区分（新增字段，不动原有 holders）
            "holder_details": details,
        })
    return {"workstations": out}


# 能力件类型的中文标签。**类型本身是自由文本**（capabilities.capability_type 是 TEXT
# 不是 enum），加新类型不用改表结构，也不用改这里——这里只是给常见类型一个好看的名字。
CAPABILITY_TYPE_LABELS = {
    "duty": "职责",
    "method": "方法/SOP",
    "tool": "技能/工具",
    "flow": "执行流程",
    "check": "交前自检",
    "knowledge": "知识入口",
}


def _load_capabilities(conn: Any, principal: Principal, workstation_id: str) -> list[dict]:
    """读这个工位引用的全部能力件（按挂载顺序），一次查完。

    **为什么一次查完而不是让 AI 分别调 N 个接口**：
    一个工位挂 8 条能力，AI 分别调就是 8 次往返，慢且容易漏。
    这里用一条 JOIN 查完，拼进同一个返回体——AI 侧只调一次 read_workstation。

    只返回当前有效的本企业能力件。引用知识时，按读取人的知识权限返回正文及版本。
    """
    rows = conn.execute(
        text(
            """
            SELECT c.capability_id, c.capability_type, c.title, c.body,
                   c.version, c.notes, c.stable_key, c.platform_code, c.knowledge_item_id, wc.position
            FROM workstation_capabilities wc
            JOIN capabilities c ON c.capability_id = wc.capability_id
            WHERE wc.workstation_id = :w AND c.organization_id = :o AND c.active = TRUE
            ORDER BY wc.position, c.title
            """
        ),
        {"w": workstation_id, "o": principal.organization_id},
    ).all()
    out = []
    for r in rows:
        item = {
            "capability_id": r.capability_id,
            "stable_key": r.stable_key,
            "source": "platform" if r.platform_code else "enterprise",
            "type": r.capability_type,
            "type_label": CAPABILITY_TYPE_LABELS.get(r.capability_type, r.capability_type),
            "title": r.title,
            "body": r.body,
            "version": r.version,
            "notes": r.notes,
            "position": float(r.position) if r.position is not None else 0.0,
        }
        if r.knowledge_item_id:
            item.update(capabilities.workstation_content(conn, principal, r.knowledge_item_id))
        out.append(item)
    return out


def get_workstation(conn: Any, principal: Principal, workstation_id: str) -> dict:
    """读工位档案 + 它引用的全部能力件正文。

    **对外结构保持兼容**：原有字段一个没删、一个没改名，只是**新增**了
    `capabilities`（能力件列表，含正文）与 `instruction`（一句明确指令）。
    所以原来调这个接口的 AI 一行都不用改，仍能读到 responsibility / work_standard /
    skills / knowledge_entry；新加的字段它自然会看到。

    **为什么不在缓存里做**：读工位是开工读一次，不是高频轮询。
    加缓存只会引入「改了能力件但读到的还是旧的」这类问题。将来真慢了再加，
    加缓存不影响这里的对外签名。
    """
    r = conn.execute(
        text(
            """
            SELECT workstation_id, organization_id, name, responsibility,
                   work_standard, skills, knowledge_entry, template_key
            FROM workstations WHERE workstation_id = :w AND active = TRUE
            """
        ),
        {"w": workstation_id},
    ).one_or_none()
    if r is None:
        raise CubeError("NOT_FOUND", "工位不存在")
    require_org(conn, principal, r.organization_id)
    details = _holder_details(conn, workstation_id)
    caps = _load_capabilities(conn, principal, workstation_id)

    instruction = (
        "开工前先读本工位能力件（下面 capabilities 里的正文），按本工位标准执行。"
        "这些能力是本岗位当前有效的做法；如果与任务合同冲突，以任务合同为准，"
        "并可在进展里说明冲突点。"
    ) if caps else (
        "本工位当前没有挂任何能力件。按任务合同与工作指南的一般规则执行；"
        "如需补充本岗位做法，可在任务进展里提出。"
    )

    return {
        # ---- 原有字段，一个不改（保证对外兼容）----
        "workstation_id": r.workstation_id, "name": r.name,
        "responsibility": r.responsibility, "work_standard": r.work_standard,
        "skills": r.skills or [], "knowledge_entry": r.knowledge_entry,
        "template_key": r.template_key,
        "holders": [d["actor_id"] for d in details],
        # 同上：工位详情也要给姓名与真人/AI 区分
        "holder_details": details,
        # ---- 新增字段 ----
        "capabilities": caps,
        "capability_count": len(caps),
        "instruction": instruction,
    }


# ---------------------------------------------------------------- 工位与员工


def assign_workstation(conn: Any, principal: Principal, workstation_id: str,
                       actor_id: str, note: str | None = None) -> dict:
    """让某个员工（人或 AI）承担某工位。允许一人多岗、一岗多人。"""
    require_org_admin(principal, "指派工位")
    ws = conn.execute(
        text("SELECT organization_id FROM workstations WHERE workstation_id = :w"),
        {"w": workstation_id},
    ).one_or_none()
    if ws is None:
        raise CubeError("NOT_FOUND", "工位不存在")
    require_org(conn, principal, ws.organization_id)

    target = conn.execute(
        text("SELECT organization_id, active FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if target is None or not target.active:
        raise CubeError("FORBIDDEN", "该员工不存在或已停用")
    if target.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能把工位指派给其他企业的身份")

    already = conn.execute(
        text("SELECT assignment_id FROM workstation_assignments "
             "WHERE workstation_id = :w AND actor_id = :a AND revoked_at IS NULL"),
        {"w": workstation_id, "a": actor_id},
    ).first()
    if already is not None:
        return {"workstation_id": workstation_id, "actor_id": actor_id,
                "already": True}

    conn.execute(
        text(
            """
            INSERT INTO workstation_assignments
                (assignment_id, workstation_id, actor_id, organization_id, granted_by, note)
            VALUES (:g, :w, :a, :o, :by, :n)
            """
        ),
        {"g": new_id("wsa"), "w": workstation_id, "a": actor_id,
         "o": principal.organization_id, "by": principal.actor_id, "n": note},
    )
    audit(conn, principal, "assign_workstation", workstation_id, {"actor_id": actor_id})
    return {"workstation_id": workstation_id, "actor_id": actor_id}


def revoke_workstation(conn: Any, principal: Principal, workstation_id: str,
                       actor_id: str) -> dict:
    require_org_admin(principal, "更换工位承担人")
    # 归属与启用检查要补齐：原来只 UPDATE，既没确认工位属本公司，
    # 也没确认被撤销的对象是本公司的在职员工——传个外企业的 actor_id
    # 就会静默执行一条改不到任何行的 UPDATE。
    ws = conn.execute(
        text("SELECT organization_id FROM workstations WHERE workstation_id = :w"),
        {"w": workstation_id},
    ).one_or_none()
    if ws is None:
        raise CubeError("NOT_FOUND", "工位不存在")
    require_org(conn, principal, ws.organization_id)
    target = conn.execute(
        text("SELECT organization_id, active FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if target is None or target.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "该员工不属本公司")
    n = conn.execute(
        text("UPDATE workstation_assignments SET revoked_at = now() "
             "WHERE workstation_id = :w AND actor_id = :a AND revoked_at IS NULL"),
        {"w": workstation_id, "a": actor_id},
    ).rowcount
    if n:
        from . import review_work as _rw_rel
        _rw_rel.release_actor_claims(conn, principal.organization_id, actor_id, "workstation_revoked", "knowledge_candidate")
    audit(conn, principal, "revoke_workstation", workstation_id, {"actor_id": actor_id})
    return {"workstation_id": workstation_id, "actor_id": actor_id, "revoked": n}


def my_workstations(conn: Any, principal: Principal) -> dict:
    """我当前承担哪些工位。AI 接单前先读这里。"""
    rows = conn.execute(
        text(
            """
            SELECT w.workstation_id, w.name, w.responsibility, w.work_standard,
                   w.skills, w.knowledge_entry, w.template_key, a.granted_at
            FROM workstation_assignments a
            JOIN workstations w ON w.workstation_id = a.workstation_id
            WHERE a.actor_id = :aid AND a.revoked_at IS NULL AND w.active = TRUE
            ORDER BY a.granted_at
            """
        ),
        {"aid": principal.actor_id},
    ).all()
    return {
        "workstations": [
            {"workstation_id": r.workstation_id, "name": r.name,
             "responsibility": r.responsibility, "work_standard": r.work_standard,
             "skills": r.skills or [], "knowledge_entry": r.knowledge_entry,
             # P2：AI 要能看到角色 SOP 是按哪个模板键生效的；
             # 自定义工位该字段为 None，表示只有通用规则 + 工位自身规范。
             "template_key": r.template_key,
             "since": r.granted_at.isoformat() if r.granted_at else None}
            for r in rows
        ]
    }


def workstation_of_task(conn: Any, task_row: Any) -> dict | None:
    """任务绑定的工位规范。AI 领取任务时必须一并读到。"""
    if not task_row.workstation_id:
        return None
    r = conn.execute(
        text(
            """
            SELECT workstation_id, name, responsibility, work_standard,
                   skills, knowledge_entry
            FROM workstations WHERE workstation_id = :w AND active = TRUE
            """
        ),
        {"w": task_row.workstation_id},
    ).one_or_none()
    if r is None:
        return None
    holders = conn.execute(
        text("SELECT wa.actor_id, a.name AS actor_name FROM workstation_assignments wa "
             "LEFT JOIN actors a ON a.actor_id = wa.actor_id "
             "WHERE wa.workstation_id = :w AND wa.revoked_at IS NULL"),
        {"w": r.workstation_id},
    ).all()
    return {
        "workstation_id": r.workstation_id, "name": r.name,
        "responsibility": r.responsibility, "work_standard": r.work_standard,
        "skills": r.skills or [], "knowledge_entry": r.knowledge_entry,
        "current_holders": [h.actor_id for h in holders],
        # 姓名给人看，编号给程序用。工位里的人被界面直接点名，
        # 只给 actor_id 的话用户看到的是一串机器编号。
        "current_holder_names": [h.actor_name or h.actor_id for h in holders],
    }


def handover_workstation(conn: Any, principal: Principal, workstation_id: str,
                         from_actor: str, to_actor: str) -> dict:
    """工位交接：撤销旧承担人、确保新承担人，并补齐他接续所需的必要项目资格。

    交接**不删除任何任务进展与成果**——新员工接手后要能读到全部历史，
    这是「换人不丢公司知识」的前提。

    独立评审 H1/H2（HTTP 200 但接手人仍读不到任务）的两处根因都在这里，已修：

    - **H1**：必要项目资格的补录原来整段写在 `if exists is None:` 里。
      接手人**早就承担这个工位**时（exists 不是 None），那段根本不执行，
      于是交接返回 200，他的项目资格还是 revoked、任务还是 403。
    - **H2**：补录用 `ON CONFLICT DO NOTHING`。接手人虽然没承担这个工位，
      但项目成员表里**已有一条 revoked 行**时，冲突让语句什么都不做，
      那条 revoked 行原样留着——同样是 200 + 读不到任务。

    修法（不新增接口、不新建模型，沿用 (project_id, actor_id) 现有唯一键）：
    - 接手人的身份校验独立于「是否新增承担关系」，先验同企业且启用；
    - 补录移出 `if exists is None`，两种情况都在这次明确交接里执行；
    - 改为「**只更新已撤销行**」的最小 UPSERT：无行则插入有效 member；
      已撤销则恢复为必要普通 member 并记录本次授权人；
      **仍有效的行一律不碰**，不会把 owner/manager/viewer 抹成 member。
    - 只取这个工位**实际有任务**的项目，不顺手扩到本公司其他项目。

    普通 `assign_workstation` / 网页「保存工位分工」**不**触发任何项目资格恢复：
    只有有真实来源的管理员明确交接才补。
    """
    require_org_admin(principal, "交接工位")
    ws = conn.execute(
        text("SELECT organization_id FROM workstations WHERE workstation_id = :w"),
        {"w": workstation_id},
    ).one_or_none()
    if ws is None:
        raise CubeError("NOT_FOUND", "工位不存在")
    require_org(conn, principal, ws.organization_id)

    # 接手人校验独立于是否新增承担关系，且**先于**任何写操作——
    # 校验不过就整单回滚，不能出现「先撤了旧人、交接却失败」的半成功。
    target = conn.execute(
        text("SELECT organization_id, active FROM actors WHERE actor_id = :a"),
        {"a": to_actor},
    ).one_or_none()
    if target is None:
        raise CubeError("FORBIDDEN", "接手人不存在")
    if target.organization_id != ws.organization_id:
        raise CubeError("FORBIDDEN", "接手人不属于本企业")
    if not target.active:
        raise CubeError("FORBIDDEN", "接手人已停用")

    revoked = conn.execute(
        text("UPDATE workstation_assignments SET revoked_at = now() "
             "WHERE workstation_id = :w AND actor_id = :a AND revoked_at IS NULL"),
        {"w": workstation_id, "a": from_actor},
    ).rowcount

    if revoked:
        from . import review_work as _rw_rel
        _rw_rel.release_actor_claims(conn, ws.organization_id, from_actor, "workstation_handover", "knowledge_candidate")
    exists = conn.execute(
        text("SELECT 1 FROM workstation_assignments "
             "WHERE workstation_id = :w AND actor_id = :a AND revoked_at IS NULL"),
        {"w": workstation_id, "a": to_actor},
    ).first()
    added = False
    if exists is None:
        conn.execute(
            text(
                """
                INSERT INTO workstation_assignments
                    (assignment_id, workstation_id, actor_id, organization_id, granted_by, note)
                VALUES (:g, :w, :a, :o, :by, :n)
                """
            ),
            {"g": new_id("wsa"), "w": workstation_id, "a": to_actor,
             "o": principal.organization_id, "by": principal.actor_id,
             "n": f"自 {from_actor} 交接"},
        )
        added = True

    # 必要项目资格：放在承担关系分支之外（H1）。
    # 项目集合只来自这个工位实际任务 → 里程碑 → 项目，不给无关项目。
    # 「只更新已撤销行」的 UPSERT（H2）：
    #   · 无行            → 插入有效 member，granted_by = 本次有权管理员
    #   · 有已撤销行      → 恢复为必要普通 member（不恢复历史 owner/manager 高权）
    #   · 有仍有效的行    → WHERE 不成立，保持原 role/granted_by 不动
    restored = conn.execute(
        text(
            """
            INSERT INTO project_memberships (project_id, actor_id, role, granted_by)
            SELECT DISTINCT m.project_id, :a, 'member', :by
            FROM tasks t
            JOIN milestones m ON m.milestone_id = t.milestone_id
            WHERE t.workstation_id = :w
            ON CONFLICT (project_id, actor_id) DO UPDATE
               SET revoked_at = NULL, role = 'member', granted_by = :by
             WHERE project_memberships.revoked_at IS NOT NULL
            """
        ),
        {"a": to_actor, "w": workstation_id, "by": principal.actor_id},
    ).rowcount

    # 交接后新员工要能看到旧员工在这个工位下做过什么。
    # 注意：SELECT DISTINCT 时 ORDER BY 的列必须出现在选择列表里，否则 PG 报错。
    carried = conn.execute(
        text(
            """
            SELECT DISTINCT t.task_id, t.title, t.created_at
            FROM tasks t
            JOIN task_progress_notes pn ON pn.task_id = t.task_id AND pn.actor_id = :a
            WHERE t.workstation_id = :w
            ORDER BY t.created_at DESC
            """
        ),
        {"w": workstation_id, "a": from_actor},
    ).all()

    # 交接还要落到**分工**上：接手人接手的是旧人做过的那些活，
    # 只补项目成员资格不够——读权限按「真实分工」判定时，接手人仍会被当成
    # 零分工的工位承担人，读不到已由别人领走或在办的任务。
    # 这里给旧人在这个工位上留过进展的任务补一条 collaborator 分工：
    # 范围＝交接人真正做过的那批活，不顺手扩到工位上的全部任务。
    handed_over = 0
    for c in carried:
        ins = conn.execute(
            text(
                """
                INSERT INTO task_assignments (task_id, actor_id, role, granted_by)
                SELECT :t, :a, 'collaborator', :by
                WHERE NOT EXISTS (
                    SELECT 1 FROM task_assignments
                    WHERE task_id = :t AND actor_id = :a AND role = 'collaborator'
                      AND revoked_at IS NULL)
                """
            ),
            {"t": c.task_id, "a": to_actor, "by": principal.actor_id},
        )
        handed_over += ins.rowcount or 0

    audit(conn, principal, "handover_workstation", workstation_id,
          {"from": from_actor, "to": to_actor,
           "projects_restored": restored, "assignment_added": added,
           "tasks_handed_over": handed_over})
    return {
        "workstation_id": workstation_id,
        "from": from_actor, "to": to_actor,
        "revoked": revoked, "assigned": added,
        "projects_restored": restored,
        "tasks_handed_over": handed_over,
        "carried_over_tasks": [{"task_id": c.task_id, "title": c.title} for c in carried],
        "note": "历史进展与成果均保留，新承担人可继续接手",
    }
