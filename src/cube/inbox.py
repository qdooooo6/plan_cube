"""收件箱流转表：站内事件提醒，不是状态存储。

定位（Owner 2026-11-26 定稿）：
- 收件人都是派到「人」身上的 actor（人的员工身份，或纯 AI 员工身份），
  不区分人/机，不设 recipient_kind 之类的分叉字段。
- 任务状态只存任务表一处，收件箱不存副本，用到时现查。
- 只发**需要动手**的事件。可领的活不逐条发事件（几十条会刷满屏），
  改由 list_items(include_claimable=True) 在同一次读里并列带出——
  「我有哪些活」一处问得全，事件提醒与可领清单两个都不漏。
- 写入必须与产生事件的业务动作在**同一个事务**里完成，要么都成要么都不成。
- 已处理记录保留 30 天后清理；收件箱可重建，不是事实源。
- 本模块**不做任何站外外发**（webhook / 短信 / IM 全不做）。

读取入口只有一处：list_items()。网页和查活接口都调它，不写第二套查询逻辑。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, new_id, require_org

# 首批事件类型（封闭取值）
EVENT_TASK_RETURNED = "task_returned"            # 任务被退回 → 执行方
EVENT_QUESTION_ASKED = "question_asked"          # 有人提问等我答 → 有权答复者
EVENT_SUBMISSION_PENDING = "submission_pending"  # 成果待我审 → reviewer
EVENT_PLAN_PENDING = "plan_pending"              # 计划或变更待我审 → 指定审核人
EVENT_TASK_HANDOVER = "task_handover"            # 任务交接给我 → 新责任人
# 评审通过后的下一步：谁负责应用/发布，就落到谁头上（落到作者，不是审核人）
EVENT_CHANGE_READY_TO_APPLY = "change_ready_to_apply"   # 变更评审通过，等我应用 → 作者
EVENT_PLAN_READY_TO_PUBLISH = "plan_ready_to_publish"   # 计划评审通过，等我发布 → 计划负责人
EVENT_TASK_CANCELLED = "task_cancelled"          # 我的任务被取消 → 原责任人
EVENT_TASK_ASSIGNED = "task_assigned"            # 点名把任务派给我 → 被点名的人
# 我提的问题被答复了 → 提问人。
# 原先只关掉「等我答」的提醒，提问人自己永远不知道答案已经下来了，
# 于是「推回给人裁决」这件事在提问人那边仍然是悬空的——
# 他以为没人理，实际答案早就在任务里了。
EVENT_QUESTION_ANSWERED = "question_answered"    # 我的提问被答复 → 提问人

# Owner 2026-11-26 定死：只要有接收人就必须进收件箱，不做「自己派给自己就不发」的例外。
EVENT_SUBMISSION_ACCEPTED = "submission_accepted"    # 我的成果通过了 → 提交人
EVENT_KNOWLEDGE_CONFIRMED = "knowledge_confirmed"    # 我提的知识被采纳 → 提案人
EVENT_KNOWLEDGE_REJECTED = "knowledge_rejected"      # 我提的知识没被采纳 → 提案人
EVENT_CHANGE_APPLIED = "change_applied"              # 变更已生效，我的任务被改了 → 责任人
# 等提交超时（2026-11-27 加）：我领了活但超时还没交 → 执行方自己。
# **为什么发给执行方不发给审核人**：审核人已经在待办里看到「谁在等我、等了多久」，
# 不需要再收一条；真正该被提醒的是那个卡住的人。
EVENT_AWAITING_SUBMIT_OVERDUE = "awaiting_submit_overdue"

EVENT_TYPES = (
    EVENT_TASK_RETURNED,
    EVENT_QUESTION_ASKED,
    EVENT_SUBMISSION_PENDING,
    EVENT_PLAN_PENDING,
    EVENT_TASK_HANDOVER,
    EVENT_CHANGE_READY_TO_APPLY,
    EVENT_PLAN_READY_TO_PUBLISH,
    EVENT_TASK_CANCELLED,
    EVENT_TASK_ASSIGNED,
    EVENT_QUESTION_ANSWERED,
    EVENT_SUBMISSION_ACCEPTED,
    EVENT_KNOWLEDGE_CONFIRMED,
    EVENT_KNOWLEDGE_REJECTED,
    EVENT_CHANGE_APPLIED,
    EVENT_AWAITING_SUBMIT_OVERDUE,
)

# ── 「要我现在动手」的事件类型（2026-11-28 加）───────────────────────────
#
# 为什么需要这个分类（独立评审 2026-11-28 实测）：
#   收件箱里 unread 混着两类东西：
#     ① **要动手的**：成果等我审、有人提问等我答、变更等我应用、活儿被退回……
#     ② **不用动手的**：我的提问被答复了、我的成果通过了、我提的知识被采纳……
#   ② 类是**结果回执**——知道了就完了，不需要再做任何动作。
#   但它们同样占 unread，于是「待审类 0 条」时收件箱看起来是空的，
#   审核人只能去扫全库才知道有事等着自己。
#   ⇒ 不是「收件箱不该发回执」（2026-11-26 Owner 定死「只要有接收人就必须进收件箱」），
#     而是**读的时候要能一眼分出哪些要动手**。
#
# 这个集合是**唯一事实源**：list_items 的 only_actionable 用它，
# 网页的「要动手」筛选也用它。谁新增事件类型，都要在这里表态要不要算「要动手」。
ACTIONABLE_EVENT_TYPES = frozenset({
    EVENT_TASK_RETURNED,        # 我的活儿被退回了，要改
    EVENT_QUESTION_ASKED,       # 有人提问等我答
    EVENT_SUBMISSION_PENDING,    # 成果等我审
    EVENT_PLAN_PENDING,          # 计划/变更等我审
    EVENT_TASK_HANDOVER,         # 活儿交接给我了
    EVENT_CHANGE_READY_TO_APPLY, # 变更通过了，等我应用
    EVENT_PLAN_READY_TO_PUBLISH, # 计划通过了，等我发布
    EVENT_TASK_ASSIGNED,         # 新活儿分给我了
    EVENT_AWAITING_SUBMIT_OVERDUE,  # 我领的活儿超时了，要交
})
# 不在上面的就是**结果回执**（知道了就完了，不用再动手）：
#   question_answered / submission_accepted / knowledge_confirmed /
#   knowledge_rejected / change_applied / task_cancelled

# 明确不发的事件（写在这里是为了让后来人不要顺手加）：
# 「有新活可以领」不进收件箱——几十条一起发会刷满屏，那是查活接口的事。

STATE_UNREAD = "unread"
STATE_READ = "read"
STATE_DONE = "done"
STATE_EXPIRED = "expired"

UNREAD_PREVIEW_LIMIT = 10      # 兜底值；实际取 app_settings.inbox.unread_preview
DONE_RETENTION_DAYS = 30        # 兜底值；实际取 app_settings.inbox.done_retention_days


def _dedupe_key(event_type: str, task_id: str | None, subject_id: str,
                recipient_actor_id: str | None = None,
                version: int | str | None = None) -> str:
    """同一事件**对同一个人**重复触发只留一条。

    键 = 事件类型 + 任务 + 主体 + **收件人** + **版本（可选）**。

    **2026-11-27 修：原来不含收件人，导致「一条事件发多人」只有第一个人收到。**
    实测：同一公告发给两个 AI，`knowledge-admin-agent` 承担了 3 个工位却一条都没收到 ——
    因为 `actor-7c0876...` 先插入了同一 dedupe_key，第二条被 ON CONFLICT 吞掉。

    影响面比公告大：一件成果待审、一个提问有多个有权答复人时，
    只有第一个收到，其余人永远不知道有事等他 ——
    这直接违背「收件箱是唯一通知出口」这条规则。

    语义修正后仍是「同一事件对同一个人只留一条」，但不再跨人误吞。

    **2026-11-28 加：版本维度（version）。**
    为什么需要：变更/计划**改稿**后要重新通知审核人「又改了一版，请重审」，
    但主体（change_id / draft_id）没变 ⇒ 旧键命中 ⇒ 新通知被 ON CONFLICT 吞掉
    ⇒ 审核人收不到重审提醒（实测：同一变更 v1→v3 只发了 1 条事件）。
    这让「收件箱是唯一入口」在「对象改稿」这个场景上不成立。
    ⇒ 传 version 时，键里带上版本 ⇒ 每一版各留一条。
    **不要给所有事件都加版本**：成果提交那种「同一份成果重复提交」应该只提醒一次，
    那种场景不传 version，行为不变。
    """
    ver = f"|v{version}" if version not in (None, "") else ""
    return f"{event_type}|{task_id or '-'}|{subject_id}|{recipient_actor_id or '-'}{ver}"


def emit(
    conn: Any,
    *,
    organization_id: str,
    recipient_actor_id: str,
    event_type: str,
    project_id: str,
    task_id: str,
    subject_type: str,
    subject_id: str,
    summary: str,
    milestone_id: str | None = None,
    version: int | str | None = None,
) -> str | None:
    """写一条收件箱事件。**必须在业务动作的同一事务里调用**。

    幂等：同一 (event_type, task_id, subject_id) 重复调用只留一条。
    返回 item_id；若已存在则返回 None（表示没新增）。
    """
    if event_type not in EVENT_TYPES:
        raise CubeError("INVALID_ARGUMENT", f"未知的收件箱事件类型：{event_type}")
    if not recipient_actor_id:
        return None
    key = _dedupe_key(event_type, task_id, subject_id, recipient_actor_id, version)
    item_id = new_id("inb")
    row = conn.execute(
        text(
            """
            INSERT INTO inbox_items
                (item_id, organization_id, recipient_actor_id, event_type,
                 project_id, milestone_id, task_id, subject_type, subject_id,
                 summary, state, dedupe_key)
            VALUES
                (:item_id, :org, :recipient, :event_type,
                 :project_id, :milestone_id, :task_id, :subject_type, :subject_id,
                 :summary, :state, :dedupe_key)
            ON CONFLICT (dedupe_key) DO NOTHING
            RETURNING item_id
            """
        ),
        {
            "item_id": item_id,
            "org": organization_id,
            "recipient": recipient_actor_id,
            "event_type": event_type,
            "project_id": project_id,
            "milestone_id": milestone_id,
            "task_id": task_id,
            "subject_type": subject_type,
            "subject_id": subject_id,
            "summary": summary,
            "state": STATE_UNREAD,
            "dedupe_key": key,
        },
    ).first()
    return row[0] if row else None


def list_items(
    conn: Any,
    principal: Principal,
    *,
    project_id: str | None = None,
    state: str | None = STATE_UNREAD,
    limit: int | None = None,
    offset: int = 0,
    include_claimable: bool = False,
    event_type: str | list[str] | None = None,
    only_actionable: bool = False,
) -> dict:
    """读取我的收件箱。**这是唯一读入口**：网页和查活接口都调它。

    默认只返回未读（网页与查活都是这个默认）；按项目过滤；分页不重不漏。
    每行都带 project_id 与 task_id，能直接跳到任务；项目名与任务标题联查带出。

    include_claimable=True 时额外带出「可以领的活」（claimable 键）。
    为什么不每条都发事件：几十条一起发会刷满屏，事件流水会被冲掉。
    但「我有哪些活」必须一处问得到，所以同一次读里并列给出——
    事件是提醒，可领的活是清单，两个都不许漏。

    **event_type**（可选）：只看某几类事件。传字符串或字符串列表。
    **only_actionable**（可选）：只要「要我现在动手」的（见 ACTIONABLE_EVENT_TYPES），
    把结果回执（提问被答复、成果已通过…）滤掉。
    为什么需要（2026-11-28 独立评审实测）：unread 里混着要动手的与只是回执的，
    待审类 0 条时收件箱看起来是空的，人只能去扫全库才知道有事等着自己。
    ⇒ 不是「回执不该进收件箱」（Owner 2026-11-26 定死「只要有接收人就必须进收件箱」），
      而是**读的时候要能一眼分出哪些要动手**。
    """
    where = ["i.organization_id = :oid", "i.recipient_actor_id = :aid"]
    params: dict[str, Any] = {
        "oid": principal.organization_id,
        "aid": principal.actor_id,
    }
    if state:
        where.append("i.state = :state")
        params["state"] = state
    if project_id:
        where.append("i.project_id = :pid")
        params["pid"] = project_id
    if event_type:
        types = [event_type] if isinstance(event_type, str) else list(event_type)
        if types:
            where.append("i.event_type = ANY(:ets)")
            params["ets"] = types
    if only_actionable:
        where.append("i.event_type = ANY(:actionable)")
        params["actionable"] = sorted(ACTIONABLE_EVENT_TYPES)

    where_sql = " AND ".join(where)
    total = conn.execute(
        text(f"SELECT count(*) FROM inbox_items i WHERE {where_sql}"), params
    ).scalar()

    if limit is None:
        # 配置化：取 app_settings，表不可用时退回 UNREAD_PREVIEW_LIMIT（与原行为一致）
        from . import config_store as _cfg
        lim = _cfg.get_int(conn, principal.organization_id,
                            "inbox.unread_preview", UNREAD_PREVIEW_LIMIT)
    else:
        lim = int(limit)
    params["lim"] = lim
    params["off"] = int(offset)
    rows = conn.execute(
        text(
            f"""
            SELECT i.item_id, i.event_type, i.project_id, i.milestone_id, i.task_id,
                   i.subject_type, i.subject_id, i.summary, i.state,
                   i.created_at, i.read_at, i.done_at, i.done_by, i.done_action,
                   i.recipient_actor_id,
                   p.name AS project_name, t.title AS task_title
            FROM inbox_items i
            LEFT JOIN projects p ON p.project_id = i.project_id
            LEFT JOIN tasks t ON t.task_id = i.task_id
            WHERE {where_sql}
            ORDER BY i.created_at DESC
            LIMIT :lim OFFSET :off
            """
        ),
        params,
    ).all()

    items = [
        {
            "item_id": r.item_id,
            "event_type": r.event_type,
            "project_id": r.project_id,
            "project_name": r.project_name,
            "milestone_id": r.milestone_id,
            "task_id": r.task_id,
            "task_title": r.task_title,
            "subject_type": r.subject_type,
            "subject_id": r.subject_id,
            # 收件人是谁（2026-11-28 补）：
            # 返回体原来没有这一项 ⇒ 收件人只能靠 subject 反推，
            # 评审时没法直接证明「这条是发给我的」。
            "recipient_actor_id": r.recipient_actor_id,
            "summary": r.summary,
            "state": r.state,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "read_at": r.read_at.isoformat() if r.read_at else None,
            "done_at": r.done_at.isoformat() if r.done_at else None,
            "done_by": r.done_by,
            "done_action": r.done_action,
        }
        for r in rows
    ]
    out = {"items": items, "count": len(items), "total": int(total or 0),
           "limit": lim, "offset": int(offset)}
    if include_claimable:
        # 延迟导入：service 反向依赖本模块，放在函数里避免循环导入。
        from . import service as _svc
        wl = _svc.my_worklist_filtered(conn, principal)
        claimable = wl.get("claimable") or []
        blocked = wl.get("blocked") or []
        out["claimable"] = claimable
        out["claimable_total"] = len(claimable)
        # 待前置/待补准备的任务单列，不算可领取、不进入可办总数；可见阻塞原因与解除条件。
        out["blocked_tasks"] = blocked
        out["blocked_total"] = len(blocked)
        out["all_todo_total"] = int(total or 0) + len(claimable)
    return out


def _load_mine(conn: Any, principal: Principal, item_id: str) -> Any:
    row = conn.execute(
        text("SELECT item_id, organization_id, recipient_actor_id, state "
             "FROM inbox_items WHERE item_id = :i"),
        {"i": item_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "收件箱条目不存在")
    require_org(conn, principal, row.organization_id)
    if row.recipient_actor_id != principal.actor_id:
        raise CubeError("FORBIDDEN", "只能处理发给自己的收件箱条目")
    return row


def mark_read(conn: Any, principal: Principal, item_id: str) -> dict:
    """标记已读。已读与已处理分开记时间。"""
    row = _load_mine(conn, principal, item_id)
    if row.state == STATE_UNREAD:
        conn.execute(
            text("UPDATE inbox_items SET state = :s, read_at = now() "
                 "WHERE item_id = :i AND read_at IS NULL"),
            {"s": STATE_READ, "i": item_id},
        )
    return {"item_id": item_id, "state": STATE_READ if row.state == STATE_UNREAD else row.state}


def mark_done(conn: Any, principal: Principal, item_id: str,
              done_action: str | None = None) -> dict:
    """标记已处理（含处理动作简述）。已读与已处理分开记时间。"""
    _load_mine(conn, principal, item_id)
    conn.execute(
        text(
            "UPDATE inbox_items SET state = :s, done_at = now(), done_by = :by, "
            "done_action = :act, "
            "read_at = COALESCE(read_at, now()) WHERE item_id = :i"
        ),
        {"s": STATE_DONE, "by": principal.actor_id, "act": done_action, "i": item_id},
    )
    return {"item_id": item_id, "state": STATE_DONE, "done_action": done_action}


def resolve_by_subject(conn: Any, *, subject_type: str, subject_ids: list[str],
                       done_action: str,
                       event_types: list[str] | None = None) -> int:
    """**事件已被处理掉了** —— 把对应事件就地关成 done。

    为什么必须有这个：收件箱只是「提醒我该动手了」，动作一旦发生，这条提醒就该消失。
    只写不关，会让同一件事一直挂在未读里，提醒系统自己变成噪音（实测过：审完三条成果后，
    三条 submission_pending 还全挂着 unread）。

    与业务动作**同事务**调用，要么都成要么都不成。
    返回被关掉的条数（幂等：已 done 的不重复计）。

    ★ event_types（2026-11-28 加）：**限定只关哪几类通知**。
      为什么必须加（这是本轮挖出的真缺陷）：
      原来只按「对象」匹配（subject_type + subject_id）⇒
      评审通过时关「等我审」那条，会**顺手把同一对象下的「等我应用」也关了**
      （记成「已通过」）。等真去应用时，那条已经是 done 状态，
      关不掉、标签也改不了 ⇒ 卡上那条「应用后 done_action 记『已应用』」
      在多次评审的对象上**永远不成立**。
      实测（2026-11-28 现役）：chg-bc1802de86b345e8 被 accept 三次，
      它的 change_ready_to_apply 事件 done_action 停在「已通过」，
      而 apply 审计在 23:09:58 —— 标签与事实不符。
      ⇒ 现在按类型精确关：评审只关 plan_pending，应用只关 change_ready_to_apply。
      不传 event_types 时保持原行为（关该对象下全部）—— 向后兼容。
    """
    if not subject_ids:
        return 0
    sql = (
        "UPDATE inbox_items SET state = :done, done_at = now(), "
        "done_action = :act, read_at = COALESCE(read_at, now()) "
        "WHERE subject_type = :st AND subject_id = ANY(:ids) "
        "AND state <> :done"
    )
    params: dict[str, Any] = {
        "done": STATE_DONE, "act": done_action,
        "st": subject_type, "ids": list(subject_ids),
    }
    if event_types:
        sql += " AND event_type = ANY(:ets)"
        params["ets"] = list(event_types)
    sql += " RETURNING item_id"
    rows = conn.execute(text(sql), params).all()
    return len(rows)


def resolve_task_events(conn: Any, *, task_id: str, event_types: list[str],
                        done_action: str) -> int:
    """按任务关事件：用于「这条任务上的某类提醒已无意义」。

    典型：任务被退回了 → 之前「成果等我审」就作废了，要关掉。
    """
    if not event_types:
        return 0
    rows = conn.execute(
        text(
            "UPDATE inbox_items SET state = :done, done_at = now(), "
            "done_action = :act, read_at = COALESCE(read_at, now()) "
            "WHERE task_id = :t AND event_type = ANY(:ets) "
            "AND state <> :done RETURNING item_id"
        ),
        {"done": STATE_DONE, "act": done_action, "t": task_id,
         "ets": list(event_types)},
    ).all()
    return len(rows)


def emit_awaiting_submit_overdue(conn: Any, principal: Principal, *,
                                  task: Any, recipient_actor_id: str,
                                  waited_hours: float, project_id: str | None,
                                  timeout_hours: int) -> str | None:
    """发「你领的活超时还没交」提醒。**去重靠 emit 自带的幂等机制。**

    为什么不用自己查一遍去重：`emit` 本身就按
    `(event_type, task_id, subject_id)` 派生 dedupe_key，
    重复调用只保留一条、返回 None。自己再查一遍是多余的，
    而且容易把字段名写错（第一版就猜错成 event_id，实际主键是 item_id）。

    **但要注意一个真实边界**：emit 的幂等是「永远只留一条」，
    不是「未处理时才留一条」。也就是说，执行方看完了、处理掉了这条提醒，
    之后又拖了很久，**不会再发第二条**。
    这是有意的取舍：超时提醒是「提醒一次」而不是「每小时催」。
    真要反复催，应该由人去看待办里的 waited_hours，不是靠刷收件箱。

    返回 item_id；已存在（幂等命中）时返回 None。
    """
    return emit(
        conn, organization_id=task.organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=EVENT_AWAITING_SUBMIT_OVERDUE,
        project_id=project_id or "",
        task_id=task.task_id,
        subject_type="task", subject_id=task.task_id,
        summary="你领的这条活儿已经等了 %.1f 小时还没交（阈值 %d 小时）：%s"
                % (waited_hours, timeout_hours, (task.title or "")[:40]),
    )


def resolve_by_subject_recipient(conn: Any, *, subject_type: str, subject_id: str,
                                task_id: str | None, event_types: list[str],
                                done_action: str) -> int:
    """按「接收人 + 任务 + 事件类型」精确关闭提醒。

    与现有两个的区别：
      - `resolve_by_subject` 只看 subject_type/subject_id，不看任务也不看接收人；
      - `resolve_task_events` 只看 task_id，不看接收人；
    同一个任务可能给多个人发过同一类提醒（协作、交接），
    只该关「发给我自己那条」，别人的那条对他还有意义。
    """
    if not event_types:
        return 0
    params = {"done": STATE_DONE, "act": done_action, "st": subject_type,
              "sid": subject_id, "ets": list(event_types)}
    sql = ("UPDATE inbox_items SET state = :done, done_at = now(), "
           "done_action = :act, read_at = COALESCE(read_at, now()) "
           "WHERE subject_type = :st AND subject_id = :sid "
           "AND event_type = ANY(:ets) AND state <> :done")
    if task_id is not None:
        sql += " AND task_id = :tid"
        params["tid"] = task_id
    sql += " RETURNING item_id"
    rows = conn.execute(text(sql), params).all()
    return len(rows)


def cleanup(conn: Any, principal: Principal | None = None,
            retention_days: int | None = None) -> dict:
    """清理：已完成且超过 30 天的记录删除；过期行标 expired。

    可重复执行的幂等动作。

    保留天数默认从 app_settings.inbox.done_retention_days 取；
    表不可用时退回 DONE_RETENTION_DAYS（与原行为一致）。
    """
    if retention_days is None:
        from . import config_store as _cfg
        retention_days = _cfg.get_int(conn, principal.organization_id,
                                      "inbox.done_retention_days",
                                      DONE_RETENTION_DAYS)
    expired = conn.execute(
        text(
            "UPDATE inbox_items SET state = :exp "
            "WHERE state IN (:unread, :read) AND expires_at IS NOT NULL "
            "AND expires_at < now() RETURNING item_id"
        ),
        {"exp": STATE_EXPIRED, "unread": STATE_UNREAD, "read": STATE_READ},
    ).all()
    deleted = conn.execute(
        text(
            "DELETE FROM inbox_items WHERE state = :done "
            "AND done_at IS NOT NULL AND done_at < now() - make_interval(days => :d) "
            "RETURNING item_id"
        ),
        {"done": STATE_DONE, "d": int(retention_days)},
    ).all()
    return {"expired": len(expired), "deleted": len(deleted)}


def emit_task_returned(conn: Any, principal: Principal, *, task: Any,
                       responsible_actor_id: str | None, project_id: str,
                       review_id: str, reason: str | None) -> None:
    """任务被退回 → 发给执行方。"""
    if not responsible_actor_id:
        return
    emit(
        conn,
        organization_id=task.organization_id,
        recipient_actor_id=responsible_actor_id,
        event_type=EVENT_TASK_RETURNED,
        project_id=project_id,
        milestone_id=getattr(task, "milestone_id", None),
        task_id=task.task_id,
        subject_type="review",
        subject_id=review_id,
        summary=f"任务被退回：{task.title}" + (f"（{reason}）" if reason else ""),
    )


def emit_submission_pending(conn: Any, principal: Principal, *, task: Any,
                            reviewer_ids: list[str], project_id: str,
                            submission_id: str) -> None:
    """成果待我审 → 发给该任务的审核人。"""
    for rid in reviewer_ids:
        emit(
            conn,
            organization_id=task.organization_id,
            recipient_actor_id=rid,
            event_type=EVENT_SUBMISSION_PENDING,
            project_id=project_id,
            milestone_id=getattr(task, "milestone_id", None),
            task_id=task.task_id,
            subject_type="submission",
            subject_id=submission_id,
            summary=f"成果等我审：{task.title}",
        )


def emit_question_answered(conn: Any, principal: Principal, *, task: Any,
                             recipient_actor_id: str, project_id: str,
                             question_id: str, question: str, answer: str) -> None:
    """我的提问被答复了 → 发给提问人。

    为什么必须发这一条：answer_question 原来只把「等我答」的提醒关掉，
    提问人自己没有任何渠道知道答案已经下来了。他提的问题往往就是他被卡住的地方，
    看不到答复就只能反复问或者干脆停在那儿——「推回给人裁决」等于白推。
    """
    brief = (question or "").strip().replace("\n", " ")
    if len(brief) > 40:
        brief = brief[:40] + "…"
    ans = (answer or "").strip().replace("\n", " ")
    if len(ans) > 60:
        ans = ans[:60] + "…"
    emit(
        conn,
        organization_id=task.organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=EVENT_QUESTION_ANSWERED,
        project_id=project_id,
        milestone_id=getattr(task, "milestone_id", None),
        task_id=task.task_id,
        subject_type="question",
        subject_id=question_id,
        summary=f"我的提问已答复：{task.title}｜问：{brief}｜答：{ans}",
    )


def emit_question_asked(conn: Any, principal: Principal, *, task: Any,
                        recipient_ids: list[str], project_id: str,
                        question_id: str, question: str) -> None:
    """有人提问等我答 → 发给有权答复者。"""
    brief = (question or "").strip().replace("\n", " ")
    if len(brief) > 60:
        brief = brief[:60] + "…"
    for rid in recipient_ids:
        emit(
            conn,
            organization_id=task.organization_id,
            recipient_actor_id=rid,
            event_type=EVENT_QUESTION_ASKED,
            project_id=project_id,
            milestone_id=getattr(task, "milestone_id", None),
            task_id=task.task_id,
            subject_type="question",
            subject_id=question_id,
            summary=f"有人提问等我答：{task.title}｜{brief}",
        )


def emit_task_handover(conn: Any, principal: Principal, *, task: Any,
                       to_actor: str, project_id: str) -> None:
    """任务交接给我 → 发给新责任人。"""
    emit(
        conn,
        organization_id=task.organization_id,
        recipient_actor_id=to_actor,
        event_type=EVENT_TASK_HANDOVER,
        project_id=project_id,
        milestone_id=getattr(task, "milestone_id", None),
        task_id=task.task_id,
        subject_type="assignment",
        subject_id=to_actor,
        summary=f"任务交接给我：{task.title}",
    )


def emit_plan_pending(conn: Any, principal: Principal, *, organization_id: str,
                      reviewer_actor_id: str, project_id: str,
                      source_type: str, source_id: str, summary: str,
                      version: int | str | None = None) -> None:
    """计划或变更待我审 → 发给指定审核人。

    这类对象没有 task_id，用 source_id 当任务维度为空（dedupe 用 '-'）。

    **version（可选）**：计划/变更**改稿**时传当前版本号 ⇒ 每一版各留一条事件
    ⇒ 审核人能收到「又改了一版，请重审」。
    不传则是旧行为（同一对象只留一条）。
    """
    emit(
        conn,
        organization_id=organization_id,
        recipient_actor_id=reviewer_actor_id,
        event_type=EVENT_PLAN_PENDING,
        project_id=project_id,
        milestone_id=None,
        task_id=None,  # 计划/变更不属于某条任务
        subject_type=source_type,
        subject_id=source_id,
        summary=summary,
        version=version,
    )



def emit_task_cancelled(conn: Any, principal: Principal, *, task: Any,
                        recipient_actor_id: str | None, project_id: str,
                        reason: str) -> None:
    """任务被取消 → 发给原责任人。取消是管理动作，但被取消的人必须知道。"""
    if not recipient_actor_id:
        return
    brief = (reason or "").strip().replace(chr(10), " ")
    if len(brief) > 60:
        brief = brief[:60] + "…"
    emit(
        conn,
        organization_id=task.organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=EVENT_TASK_CANCELLED,
        project_id=project_id,
        milestone_id=getattr(task, "milestone_id", None),
        task_id=task.task_id,
        subject_type="task",
        subject_id=task.task_id,
        summary=f"我的任务被取消：{task.title}｜{brief}",
    )


def emit_task_assigned(conn: Any, principal: Principal, *, task: Any,
                       recipient_actor_id: str, project_id: str,
                       role: str = "responsible") -> None:
    """指派给我 → 发给被指派的人。

    只发「点名给我」的：没点名的活不逐条发事件（那会刷屏），
    由 list_items(include_claimable=True) 的可领清单回答。

    role 用来区分派的是执行人还是审核人。这两件事都该真的通知到人：
    原来指派只写审计，被派的人什么也收不到，UI 上点完就以为通知了。
    """
    if role == "reviewer":
        summary = f"我被指派为这条任务的审核人：{task.title}"
    else:
        summary = f"点名派给我的任务：{task.title}"
    emit(
        conn,
        organization_id=task.organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=EVENT_TASK_ASSIGNED,
        project_id=project_id,
        milestone_id=getattr(task, "milestone_id", None),
        task_id=task.task_id,
        subject_type="assignment",
        subject_id=recipient_actor_id,
        summary=summary,
    )


def emit_submission_accepted(conn: Any, principal: Principal, *, task: Any,
                            recipient_actor_id: str | None, project_id: str,
                            review_id: str) -> None:
    """成果通过审核 → 发给提交人。

    以前只有「退回」才发提醒，通过之后执行方什么也收不到，
    只能自己去翻任务才知道过没过。这是静默成功，同样要通知。
    """
    if not recipient_actor_id:
        return
    emit(
        conn,
        organization_id=task.organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=EVENT_SUBMISSION_ACCEPTED,
        project_id=project_id,
        milestone_id=getattr(task, "milestone_id", None),
        task_id=task.task_id,
        subject_type="review",
        subject_id=review_id,
        summary=f"我的成果通过了：{task.title}",
    )


def emit_knowledge_reviewed(conn: Any, principal: Principal, *, organization_id: str,
                            recipient_actor_id: str | None, item_id: str, title: str,
                            version_id: str, accepted: bool,
                            project_id: str | None = None,
                            task_id: str | None = None,
                            reason: str | None = None,
                            resolution: str | None = None) -> None:
    """知识候选被确认或被驳回 → 发给提案人。

    以前提案人提完就再也没消息：被采纳了不知道，被驳回了也不知道，
    等于「提了白提」。两条走同一入口，靠 accepted 分事件类型与文案。
    """
    if not recipient_actor_id:
        return
    if accepted:
        summary = f"我提的知识被采纳：{title}"
    else:
        opinion = (reason or "").strip().rstrip("。；;") or "详见原条目评审记录"
        trace = f"（原条目 {item_id}，版本 {version_id}）"
        if resolution == "supplement":
            summary = f"我提的知识需补正后重提：{title}；评审意见：{opinion}。{trace}请沿原条目补正后重提，等待独立再评。"
        else:
            summary = f"我提的知识未被采纳：{title}；评审意见：{opinion}。{trace}本次候选已结束，历史保留。"
    emit(
        conn,
        organization_id=organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=(EVENT_KNOWLEDGE_CONFIRMED if accepted
                    else EVENT_KNOWLEDGE_REJECTED),
        project_id=project_id,
        task_id=task_id,
        subject_type="knowledge_version",
        subject_id=version_id,
        summary=summary,
    )


def emit_change_applied(conn: Any, principal: Principal, *, organization_id: str,
                        recipient_actor_id: str | None, project_id: str,
                        change_id: str, task_id: str | None,
                        task_title: str | None) -> None:
    """变更已生效、这条任务被改了 → 发给该任务的责任人。

    变更应用会改目标、改分工、改要求，受影响的人原来一点消息都没有，
    只能自己发现「我的任务怎么变了」。
    """
    if not recipient_actor_id:
        return
    what = task_title or "任务"
    emit(
        conn,
        organization_id=organization_id,
        recipient_actor_id=recipient_actor_id,
        event_type=EVENT_CHANGE_APPLIED,
        project_id=project_id,
        task_id=task_id,
        subject_type="change_task",
        subject_id=f"{change_id}|{task_id or '-'}",
        summary=f"变更已生效，我的任务被调整：{what}",
    )
