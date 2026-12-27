"""项目日志：项目级时间线（一条流水，按时间倒序读）。

**为什么要有这个模块**（2026-11-29 定，实测缺口）：
  现在只有两种记录：
    · task_progress_notes —— 按任务纵向，「这条活怎么做的」；
    · audit_events        —— 「谁对系统做了什么动作」，机器事实。
  项目这一层没有一条按时间排的流水。接手的 AI 只能把几十条任务挨个点开自己拼，
  拼得出「开始了/完成了」，**拼不出「为什么换方向、为什么卡住」** ——
  而那正是接手的人最需要的东西。

**与审计的分工（不要混）**：
  · 审计：机器动作，只增不改，给人追责用；
  · 日志：这件事的经过与下一步，人和系统都写，同样只增不改（触发器强制）。

**为什么只存文字、不存结构化决策**：
  决策的真实内容是「当时怎么想的」，把它拆成字段会被拆散；
  这里存一行文字 + 一个「下一步」，够接手的人看懂，也不逼着人填表。

**谁能写**：能看到这个项目的人（项目成员 + 有分工的人），与读任务同一套判定。
**谁能读**：同上。不看项目的人读不到。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, new_id, require_org

# 允许的种类。**封闭取值**：写错会被拒，不要靠猜。
#   status   系统记：任务开始/完成/被退回/提交
#   delivery 系统记：交了成果、交付了什么
#   review   系统记：谁审的、结论
#   decision 人写：定了什么（含为什么、否掉了什么）
#   blocker  人写：卡在哪
#   risk     人写：有什么风险
#   next     人写：下一步谁干什么
KINDS = ("status", "delivery", "review", "decision", "blocker", "risk", "next")

# 系统自己记的三种，人不能冒充。
SYSTEM_KINDS = ("status", "delivery", "review")

# 一条日志正文的长度上限。
# 为什么有上限：日志是给人（和 AI）扫一遍就抓住重点的东西，
# 一篇长文塞进来就不叫流水了 —— 长内容该写进展或成果正文。
MAX_BODY = 200


def _project_of_task(conn: Any, task_id: str) -> str | None:
    return conn.execute(
        text("SELECT m.project_id FROM tasks t "
             "JOIN milestones m ON m.milestone_id = t.milestone_id "
             "WHERE t.task_id = :t"),
        {"t": task_id},
    ).scalar()


def _assert_can_write(conn: Any, principal: Principal, project_id: str,
                      task_id: str | None) -> None:
    """**谁执行谁写**（Owner 2026-11-29 定）。

    两条口径，按有没有挂任务分：

    · **挂在某条任务上的日志**（干活时记的决定/卡点/风险/下一步）：
      只有**这条任务当前的负责人**能写。别人替写等于替他叙述自己干过什么，
      事后追责追不出来。管理员可代写（留痕里是他的名字）。
    · **项目级的日志**（整个项目的方向、风险）：只有**项目负责人**
      （owner/manager）或管理员能写。

    为什么不再用「能看到项目就能写」：那等于让旁观者往执行记录里写话，
    日志就不再是「执行过程的记录」，而变成第二块公告板。
    """
    from .auth import is_org_admin, project_role

    org = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).scalar()
    if org is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, org)
    if is_org_admin(principal):
        return

    if task_id:
        ok = conn.execute(
            text("SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
                 "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"),
            {"t": task_id, "a": principal.actor_id},
        ).one_or_none()
        if ok is None:
            raise CubeError(
                "FORBIDDEN",
                "只有这条任务当前的负责人能写它的日志（谁执行谁写）。"
                "项目级的日志请由项目负责人写。",
            )
        return

    if project_role(conn, principal.actor_id, project_id) not in ("owner", "manager"):
        raise CubeError(
            "FORBIDDEN",
            "项目级的日志只有项目负责人能写。要记某条任务上的事，请带上 task_id。",
        )


def _assert_can_see_project(conn: Any, principal: Principal, project_id: str) -> None:
    """读/写日志的门槛：能看到这个项目。与读任务详情同一套判定，不另造。

    复用 service.can_view_project —— 那里已经是「成员资格 + 真实分工」的组合判定，
    这里再写一套必然漂移。
    """
    from .service import can_view_project

    org = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).scalar()
    if org is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, org)
    if not can_view_project(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，或在该项目没有分工")


def append(conn: Any, principal: Principal, project_id: str, kind: str,
           body: str, next_step: str | None = None,
           task_id: str | None = None) -> dict:
    """人写一条日志。**必须带下一步**（这条规则是 Owner 定的）。

    为什么必须带下一步：
      接手的人读日志，最想知道的是「我现在该干什么」。
      只记「发生了什么」的日志，读完了还得去问人 —— 那就等于没解决交接问题。
      所以「下一步」不是可选补充，是这条日志的必需部分。
    """
    clean_kind = (kind or "").strip()
    if clean_kind not in KINDS:
        raise CubeError(
            "INVALID_ARGUMENT",
            f"日志种类只能是 {KINDS}，现在写的是「{kind}」",
        )
    if clean_kind in SYSTEM_KINDS:
        raise CubeError(
            "INVALID_ARGUMENT",
            f"「{clean_kind}」是系统自动记的，不能由人代写；"
            "人要写请用 decision（定了什么）/ blocker（卡在哪）/ risk（风险）/ next（下一步）",
        )
    text_body = (body or "").strip()
    if not text_body:
        raise CubeError("INVALID_ARGUMENT", "日志正文不能为空")
    if len(text_body) > MAX_BODY:
        raise CubeError("INVALID_ARGUMENT",
                        f"日志正文最多 {MAX_BODY} 字，现在 {len(text_body)} 字")
    nxt = (next_step or "").strip()
    if not nxt:
        raise CubeError(
            "INVALID_ARGUMENT",
            "日志必须写「下一步」（谁、做什么）。只记发生了什么，接手的人还得回来问人。",
        )
    if len(nxt) > MAX_BODY:
        raise CubeError("INVALID_ARGUMENT",
                        f"「下一步」最多 {MAX_BODY} 字，现在 {len(nxt)} 字")

    _assert_can_write(conn, principal, project_id, task_id)
    if task_id:
        if _project_of_task(conn, task_id) != project_id:
            raise CubeError("INVALID_ARGUMENT", "这条任务不属于该项目")

    log_id = new_id("plog")
    conn.execute(
        text(
            "INSERT INTO project_logs (log_id, organization_id, project_id, task_id, "
            "actor_id, kind, body, next_step, by_system) "
            "VALUES (:l, :o, :p, :t, :a, :k, :b, :n, FALSE)"
        ),
        {"l": log_id, "o": principal.organization_id, "p": project_id,
         "t": task_id, "a": principal.actor_id, "k": clean_kind,
         "b": text_body, "n": nxt},
    )
    return {"log_id": log_id, "kind": clean_kind, "body": text_body,
            "next_step": nxt, "by_system": False}


def append_system(conn: Any, organization_id: str, project_id: str,
                  kind: str, body: str, actor_id: str,
                  task_id: str | None = None,
                  next_step: str | None = None) -> str | None:
    """系统记一条（任务开始/完成/退回/提交/审核结论）。

    设计取舍：系统记的东西**不要求下一步**。
    理由：下一步是人的意图，机器编不出来；硬填会变成一句废话占位。
    人的意图由人用 next 那条写。
    """
    if kind not in SYSTEM_KINDS:
        raise CubeError("INVALID_ARGUMENT", f"系统只能记 {SYSTEM_KINDS}，收到「{kind}」")
    if not project_id or not organization_id:
        return None
    log_id = new_id("plog")
    conn.execute(
        text(
            "INSERT INTO project_logs (log_id, organization_id, project_id, task_id, "
            "actor_id, kind, body, next_step, by_system) "
            "VALUES (:l, :o, :p, :t, :a, :k, :b, :n, TRUE)"
        ),
        {"l": log_id, "o": organization_id, "p": project_id, "t": task_id,
         "a": actor_id, "k": kind, "b": body[:MAX_BODY], "n": next_step},
    )
    return log_id


def _row_out(r: Any) -> dict:
    return {
        "log_id": r.log_id,
        "kind": r.kind,
        "body": r.body,
        "next_step": r.next_step,
        "by_system": bool(r.by_system),
        "task_id": r.task_id,
        "task_title": r.task_title,
        "actor_id": r.actor_id,
        "actor_name": r.actor_name,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


_SELECT = (
    "SELECT l.log_id, l.kind, l.body, l.next_step, l.by_system, l.task_id, "
    "       t.title AS task_title, l.actor_id, a.name AS actor_name, l.created_at "
    "FROM project_logs l "
    "LEFT JOIN tasks t ON t.task_id = l.task_id "
    "LEFT JOIN actors a ON a.actor_id = l.actor_id "
)


def recent(conn: Any, principal: Principal, project_id: str, limit: int = 20) -> dict:
    """按时间倒序读最近 N 条（新→旧）。接手的人先看这个。

    **同时给总数**（total）：弹窗里要能说清「一共多少条、现在显示多少条」，
    否则只给 20 条，人会以为这个项目就这么多日志。
    """
    _assert_can_see_project(conn, principal, project_id)
    n = max(1, min(int(limit or 20), 200))
    rows = conn.execute(
        text(_SELECT + "WHERE l.project_id = :p ORDER BY l.created_at DESC LIMIT :n"),
        {"p": project_id, "n": n},
    ).all()
    total = conn.execute(
        text("SELECT count(*) FROM project_logs WHERE project_id = :p"),
        {"p": project_id},
    ).scalar_one()
    return {"project_id": project_id, "limit": n, "total": int(total),
            "logs": [_row_out(r) for r in rows]}




def for_task(conn: Any, project_id: str | None, limit: int = 5) -> list[dict]:
    """给任务详情附带的最近几条（**不做权限判定**，调用方已经判过）。

    为什么不做权限：get_task 已经把这套判定跑完了（成员资格 + 分工），
    这里再判一次会变成两套口径；参数只给 project_id，不给 principal，
    就是为了让它没法被误当成公开接口用。
    """
    if not project_id:
        return []
    rows = conn.execute(
        text(_SELECT + "WHERE l.project_id = :p ORDER BY l.created_at DESC LIMIT :n"),
        {"p": project_id, "n": max(1, min(int(limit or 5), 50))},
    ).all()
    return [_row_out(r) for r in rows]
