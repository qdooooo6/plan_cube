"""N3｜超时先查询，再按原编号接着干（执行计划 v1.3 §10.12.5）。

两条硬规则：
1. 固定白名单恰为合同列的 10 个动作；白名单外一律 NOT_FOUND 且**不查库**。
2. `unconfirmed` 只表示"没有查到已完成记录"——既不算失败，也不算成功。
   旧无指纹收据按 §10.12.2.E 处理：有当前权限的 GET 仍返回 completed 但标 legacy=true，
   写路径遇同键旧行一律 CONFLICT 并提示先 GET 确认，绝不静默新建或换编号。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, audit
from .planning import RECEIPT_ACTIONS

# 收据 action → 结果对象类型，用于把 result_id 说清楚
_TARGET_TYPE = {
    "create_draft": "project_draft",
    "edit_draft": "project_draft",
    "set_draft_reviewer": "project_draft",
    "publish_draft": "project",
    "review_plan": "plan_review",
    "claim_task": "task",
    "submit_result": "submission",
    "create_project_change": "task_change",
    "edit_project_change": "task_change",
    "apply_project_change": "task_change",
    # v1.2.8 §10.17.1 A 组新增四个动作。
    "void_draft": "project_draft",
    "void_project_change": "task_change",
    "archive_project": "project",
    "restore_project": "project",
}


def get_my_operation_receipt(conn: Any, principal: Principal, idempotency_key: str,
                             action: str) -> dict:
    """按**本人**的真实身份查这一个回执。

    不接受替别人查的 actor 参数：查的是 `principal.actor_id`，
    不是调用方传进来的任何东西。白名单外的 action 连库都不碰。
    """
    if action not in RECEIPT_ACTIONS:
        raise CubeError("NOT_FOUND", "未知的操作类型")
    if not (idempotency_key or "").strip():
        raise CubeError("INVALID_ARGUMENT", "缺少请求编号")

    row = conn.execute(
        text(
            "SELECT idempotency_key, action, result_id, created_at, request_fingerprint "
            "FROM idempotency_receipts "
            "WHERE idempotency_key = :k AND actor_id = :a AND action = :act "
            "AND organization_id = :o"
        ),
        {"k": idempotency_key, "a": principal.actor_id, "act": action,
         "o": principal.organization_id},
    ).one_or_none()

    if row is None:
        # 明确区分「没查到」和「失败/成功」
        return {"state": "unconfirmed", "action": action,
                "message": "没有查到该请求编号的已完成记录；这不代表失败，也不代表成功。"
                           "请按对象 ID 读回确认，或用同一编号重试。"}

    # 返回结果坐标前，复查当前权限：撤权/停用仍然失效
    if not _can_read_result(conn, principal, action, row.result_id):
        raise CubeError("FORBIDDEN", "当前身份已无权读取该结果")

    legacy = row.request_fingerprint is None
    audit(conn, principal, "get_operation_receipt", row.result_id,
          {"action": action, "legacy": legacy})
    return {
        "state": "completed",
        "action": action,
        "target_type": _TARGET_TYPE.get(action, "unknown"),
        "result_id": row.result_id,
        "idempotency_key": row.idempotency_key,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "legacy": legacy,
        "message": ("这是没有指纹的旧回执，只能确认历史上存在；"
                    "请先读回该对象确认是不是你要的那一次，再决定是否用同编号重试。"
                    if legacy else "按同一请求编号重试会回放同一结果，不会产生第二份。"),
    }


def _can_read_result(conn: Any, principal: Principal, action: str, result_id: str | None) -> bool:
    """结果坐标只给**当前**仍有权读关联对象的人。

    执行计划 v1.3 §10.12.5 第二条：「返回结果坐标/内容前复查当前相关草案/变更/项目/任务权限，
    撤权/停用仍失效；不因能猜编号读别人结果。源码既有 A/B 范围保留。」

    **查自己历史动作 ≠ 仍有权读它关联的对象；历史署名不构成授权。**
    原实现只按历史署名判（`plan_reviews.reviewer_actor_id` /
    `task_change_drafts.author_actor_id`），于是：
    - 原 Reviewer 被改派后，他在那条历史审核行上的署名仍让他读得到坐标；
    - 项目管理权被撤销后，原管理者/原作者仍读得到自己那条历史变更回执。

    现在按**当前**权限判：
    - 草案：草案作者 / 现有有权管理者（企业管理员或 project_publisher）/ **当前指定 Reviewer**
    - 变更：**当前合法管理者**（项目的 owner/manager）/ **当前指定 Reviewer**
    - 任务/成果：沿用现有可读授权（项目成员等），**不扩大可见性**
    - 项目：沿用现有可读授权（项目成员）
    """
    from .auth import is_project_member, project_role, require_org

    if not result_id:
        return False
    try:
        if action in ("create_draft", "edit_draft", "set_draft_reviewer", "void_draft"):
            return _can_read_draft(conn, principal, result_id)
        if action == "publish_draft":
            row = conn.execute(text("SELECT organization_id FROM projects "
                                    "WHERE project_id = :p"), {"p": result_id}).one_or_none()
            if row is None:
                return False
            require_org(conn, principal, row.organization_id)
            return principal.is_admin or is_project_member(conn, principal.actor_id, result_id)
        if action in ("create_project_change", "edit_project_change", "apply_project_change",
                      "void_project_change"):
            return _can_read_change(conn, principal, result_id)
        if action in ("archive_project", "restore_project"):
            # 归档／恢复的坐标只给**当前**仍有权管这个项目的人。
            # 历史署名不构成授权：被撤销管理权的人不得读自己那条历史回执。
            row = conn.execute(text("SELECT organization_id FROM projects "
                                    "WHERE project_id = :p"), {"p": result_id}).one_or_none()
            if row is None:
                return False
            require_org(conn, principal, row.organization_id)
            if principal.is_admin:
                return True
            return project_role(conn, principal.actor_id, result_id) in ("owner", "manager")
        if action == "review_plan":
            return _can_read_review(conn, principal, result_id)
        if action in ("claim_task", "submit_result"):
            # 任务/成果：沿现有可读判定，不新增可见性
            from .service import _load_task, _project_id_of_task
            from .auth import project_role

            if action == "claim_task":
                row = conn.execute(text("SELECT milestone_id FROM tasks WHERE task_id = :t"),
                                   {"t": result_id}).one_or_none()
                if row is None:
                    return False
                return is_project_member(conn, principal.actor_id,
                                         _project_id_of_task_from_milestone(conn,
                                                                          row.milestone_id))
            row = conn.execute(text("SELECT t.milestone_id, s.submitted_by, t.organization_id "
                                    "FROM submissions s JOIN tasks t ON t.task_id = s.task_id "
                                    "WHERE s.submission_id = :s"), {"s": result_id}).one_or_none()
            if row is None:
                return False
            require_org(conn, principal, row.organization_id)
            return (principal.is_admin or principal.actor_id == row.submitted_by
                    or is_project_member(
                        conn, principal.actor_id,
                        _project_id_of_task_from_milestone(conn, row.milestone_id)))
    except CubeError:
        return False
    return False


# ============================================================ 三个 _can_read_* 为什么不合并
# 2026-11-27 实测对比后决定保留三份。**看着像，其实是三种规则**：
#
#   _can_read_draft   认「作者本人」+ project_publisher 角色 + 当前指定 Reviewer
#   _can_read_change  **不认作者**（撤权后原作者不得读历史回执）+ 项目 owner/manager
#   _can_read_review  按被审对象**当前**资格分派给上面两个
#
# draft 认作者、change 不认作者 —— 这是刻意的安全边界，不是笔误：
# 项目管理权被撤销后，原作者不应该还能读自己那条历史回执；
# 但草案是作者自己的草稿，撤权不影响他读自己的草稿。
#
# 合并会磨平这道边界：合成「认作者」→ 被撤权的人能读变更（越权）；
# 合成「不认作者」→ 草案作者看不到自己的草案（明显错）。
#
# 真正重复的只有 4 行（查行→不存在返 False→require_org→管理员返 True），
# 而每个函数的 SQL 字段不同（draft 要 owner、change 要 project_id、
# review 要 source_type/source_id），抽公共函数要传 3 个参数，反而更难读。
#
# 结论：不合并。要动它之前先读这段。


def _can_read_draft(conn: Any, principal: Principal, draft_id: str) -> bool:
    """草案的当前读取资格：作者 / 现有有权管理者 / **当前指定 Reviewer**。

    「当前指定 Reviewer」看的是 `project_drafts.reviewer_actor_id` 的**当前值**——
    改派会覆盖这一列，所以被改派的人不再靠历史审核行上的署名获得读取权。
    """
    from .auth import has_role, require_org

    row = conn.execute(
        text("SELECT organization_id, owner_actor_id, reviewer_actor_id FROM project_drafts "
             "WHERE draft_id = :d"), {"d": draft_id}).one_or_none()
    if row is None:
        return False
    require_org(conn, principal, row.organization_id)
    if principal.is_admin:
        return True
    if principal.actor_id == row.owner_actor_id:
        return True
    if has_role(conn, principal.actor_id, row.organization_id, "project_publisher"):
        return True
    return bool(row.reviewer_actor_id) and principal.actor_id == row.reviewer_actor_id


def _can_read_change(conn: Any, principal: Principal, change_id: str) -> bool:
    """变更的当前读取资格：**当前合法管理者** / **当前指定 Reviewer**。

    历史作者署名本身**不构成**授权：项目管理权被撤销后，原作者不得再读自己那条历史回执。
    `task_change_drafts.reviewer_actor_id` 是**当前**指定人（改派会覆盖它）。
    """
    from .auth import project_role, require_org

    row = conn.execute(
        text("SELECT organization_id, project_id, reviewer_actor_id FROM task_change_drafts "
             "WHERE change_id = :c"), {"c": change_id}).one_or_none()
    if row is None:
        return False
    require_org(conn, principal, row.organization_id)
    if principal.is_admin:
        return True
    if row.reviewer_actor_id and principal.actor_id == row.reviewer_actor_id:
        return True
    return project_role(conn, principal.actor_id, row.project_id) in ("owner", "manager")


def _can_read_review(conn: Any, principal: Principal, review_id: str) -> bool:
    """审核回执：按**被审对象当前**的读取资格判，不按这条历史审核的署名判。

    原 Reviewer 被改派后，他在历史 `plan_reviews` 行上的署名不再构成授权；
    但如果他另有独立且合法的当前读取资格（例如仍是另一个对象的指定 Reviewer、
    或仍是项目管理者），对照仍应通过。
    """
    row = conn.execute(
        text("SELECT organization_id, source_type, source_id FROM plan_reviews "
             "WHERE review_id = :r"), {"r": review_id}).one_or_none()
    if row is None:
        return False
    from .auth import require_org
    require_org(conn, principal, row.organization_id)
    if row.source_type == "project_draft":
        return _can_read_draft(conn, principal, row.source_id)
    if row.source_type == "task_change":
        return _can_read_change(conn, principal, row.source_id)
    return False


def _project_id_of_task_from_milestone(conn: Any, milestone_id: str) -> str:
    row = conn.execute(text("SELECT project_id FROM milestones WHERE milestone_id = :m"),
                       {"m": milestone_id}).one_or_none()
    return row.project_id if row is not None else ""
