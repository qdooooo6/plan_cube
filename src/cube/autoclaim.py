"""自动接单：开关 + 查活接口。

Owner 2026-11-26 定稿口径（覆盖此前所有版本）：

1. **开关挂人身上，不存在持有者概念**。没有 holder 字段、没有「一人一持有」。
   任何该 actor 的有效 AI 连接都能开、能关、能查、能领——因为在魔方里
   接单的人是这个人，AI 工具只是替他跑腿。

2. **开和关都只由 AI 工具执行**（auth_method='bearer'）。网页会话一律被拒：
   网页只显示状态、只给两段提示词。
   原因：只有那个负责轮询的 AI 才删得掉自己在本地工具里建的定时任务。
   人在网页点关只会改一个状态字段，AI 那边的定时任务照样每 5 分钟醒来，
   制造「关了却还在空转」的假象。

3. **关闭是两步，顺序固定「先置 off、再删定时任务」**。
   off 之后即使任务还活着也不会领活（无害）；反过来会造出
   「显示 on 但没人轮询」的误导状态。

4. **跨 AI 停止必须如实回报**：只有建那个定时任务的 AI 删得掉它。
   别的 AI 只能说「开关已关，但你原来那台机器的定时任务还在」。

5. **查活接口是唯一查询入口**。它把 service.my_worklist_filtered 包一层薄壳
   （就是 list_my_tasks 背后那个函数），**不重写查询逻辑**。
   无论开关 on 还是 off，都返回完整三样：开关状态 + 待办五组 + 未读收件箱摘要。

6. **开关只影响「要不要自动领活」这一个分支**。
   查询本身永远不被开关阻断——任何实现都不得因为「开关没开」而返回空清单
   或隐藏任务，也不得拦手动 claim_task。

7. 轮询不写 audit_events（审计表已被高频写淹没）；只有开、关各写一条。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, audit, new_id
from . import inbox as inbox_mod

STATE_ON = "on"
STATE_OFF = "off"

# 「查活」返回里未读事件最多带几条
INBOX_PREVIEW_LIMIT = 10      # 兜底值；查活接口读 app_settings.inbox.unread_preview


def _load_switch(conn: Any, principal: Principal) -> Any:
    return conn.execute(
        text(
            "SELECT actor_id, organization_id, state, enabled_at, disabled_at, "
            "disabled_by_actor_id, last_seen_at "
            "FROM auto_claim_switches WHERE actor_id = :a"
        ),
        {"a": principal.actor_id},
    ).one_or_none()


def _state_of(conn: Any, principal: Principal) -> str:
    row = _load_switch(conn, principal)
    return row.state if row is not None else STATE_OFF


def _require_ai_tool(principal: Principal, action: str) -> None:
    """开关只有 AI 工具能改。网页会话一律拒。"""
    if principal.auth_method != "bearer":
        raise CubeError(
            "FORBIDDEN",
            f"{action}只能由你的 AI 工具执行——网页只能看状态。"
            "开关由你的 AI 工具操作，因为只有它能同时管住自己建的定时任务。",
        )


def enable(conn: Any, principal: Principal) -> dict:
    """打开自动接单开关。只接受 AI 工具连接（bearer）。幂等。"""
    _require_ai_tool(principal, "开启自动接单")
    row = _load_switch(conn, principal)
    if row is not None and row.state == STATE_ON:
        return {
            "actor_id": principal.actor_id,
            "state": STATE_ON,
            "already_on": True,
            "note": "开关已经是开的；不重复改任何值",
        }
    if row is None:
        conn.execute(
            text(
                "INSERT INTO auto_claim_switches "
                "(actor_id, organization_id, state, enabled_at) "
                "VALUES (:a, :o, :s, now())"
            ),
            {"a": principal.actor_id, "o": principal.organization_id, "s": STATE_ON},
        )
    else:
        conn.execute(
            text(
                "UPDATE auto_claim_switches SET state = :s, enabled_at = now(), "
                "disabled_at = NULL, disabled_by_actor_id = NULL WHERE actor_id = :a"
            ),
            {"s": STATE_ON, "a": principal.actor_id},
        )
    audit(conn, principal, "enable_auto_claim", principal.actor_id,
          {"connection": principal.credential_id, "auth_method": principal.auth_method})
    return {
        "actor_id": principal.actor_id,
        "state": STATE_ON,
        "already_on": False,
        "note": "开关已开。接下来必须在自己所在的工具里建一个 5 分钟一次的定时任务，"
                "并立刻调一次查活接口验证链路通；三件事都做完才算真的开好。",
    }


def disable(conn: Any, principal: Principal) -> dict:
    """关闭自动接单开关。只接受 AI 工具连接（bearer）。幂等。

    **关闭不设任何锁定**：之后任何该 actor 的有效 AI 连接再调 enable 都能成功开起来。
    这是 AI 崩了之后唯一的恢复方式。
    """
    _require_ai_tool(principal, "关闭自动接单")
    row = _load_switch(conn, principal)
    if row is None:
        conn.execute(
            text(
                "INSERT INTO auto_claim_switches "
                "(actor_id, organization_id, state, disabled_at, disabled_by_actor_id) "
                "VALUES (:a, :o, :s, now(), :by)"
            ),
            {"a": principal.actor_id, "o": principal.organization_id,
             "s": STATE_OFF, "by": principal.actor_id},
        )
    elif row.state != STATE_OFF:
        conn.execute(
            text(
                "UPDATE auto_claim_switches SET state = :s, disabled_at = now(), "
                "disabled_by_actor_id = :by WHERE actor_id = :a"
            ),
            {"s": STATE_OFF, "by": principal.actor_id, "a": principal.actor_id},
        )
    audit(conn, principal, "disable_auto_claim", principal.actor_id,
          {"connection": principal.credential_id, "auth_method": principal.auth_method})

    # 如实说明第二步：本连接删不掉别的机器上的定时任务。
    return {
        "actor_id": principal.actor_id,
        "state": STATE_OFF,
        "already_off": row is not None and row.state == STATE_OFF,
        "step1_done": "开关已置为 off，之后定时任务即使还在也不会领活",
        "step2_required": "还必须删掉你自己在本机工具里建的那个 5 分钟定时任务"
                          "（已不存在也算成功，不要因此报错）",
        "cross_ai_note": "如果这条 disable 是由另一台机器上的 AI 调用的，"
                         "它删不掉原来那台机器上的定时任务——必须回到原来那台再停一次。"
                         "情况就是「开关已关，但原机器的定时任务还在」，不要谎报已全部停止。",
    }


def _pending_reviews_for(conn: Any, principal: Principal) -> list[dict]:
    """「待我审」——以 my_pending（逐条提交 + 排除已撤回 + 排除已审）为准。

    现役有两套独立实现：
      - my_worklist 的 review_pending：按「任务最新一条提交有没有被审过」判；
      - my_pending：按「每一条提交」判，且多两个守卫（排除已撤回、排除已审）。
    合同要求合并到后者。这里**直接调 my_pending**，不再自己写 SQL，
    两个守卫一条都不丢。
    """
    from . import service as _svc
    try:
        res = _svc.my_pending(conn, principal)
    except CubeError:
        return []
    return res.get("pending_reviews") or []


def _sort_for_auto_claim(worklist: dict) -> list[dict]:
    """自动领取顺序：①返工优先 ②其余按前置已满足且创建时间最早。

    worklist 里的 returned / claimable 已经过 my_worklist 的判定，
    这里只负责排序，不改判定口径（保证「查的说有、领的说没有」不发生）。
    """
    out: list[dict] = []
    for item in (worklist.get("returned") or []):
        if not item.get("blocked_by_dependency"):
            out.append({**item, "_pick": "returned"})
    claimable = [x for x in (worklist.get("claimable") or [])
                 if not x.get("blocked_by_dependency")]
    # my_worklist 的 SQL 已按 created_at DESC 排序；「最早优先」要反过来。
    claimable = list(reversed(claimable))
    for item in claimable:
        out.append({**item, "_pick": "claimable"})
    return out


def poll(conn: Any, principal: Principal, auto_claim: bool = False,
         project_id: str | None = None,
         usage: dict | None = None) -> dict:
    """查活接口：**唯一查询入口**。

    一次返回三样，**无论开关 on 还是 off**：
      ① 开关状态（on/off）
      ② 我的待办（复用 service.my_worklist_filtered，就是 list_my_tasks 背后那个函数）
      ③ 未读收件箱事件摘要（最多前 10 条）

    开关**只影响一个分支**：开关 on 且是 AI 工具连接且 auto_claim=True 时，
    按固定顺序自动领取一条。否则不领取，但待办与未读照常全部返回。

    不写 audit_events：这是高频轮询入口，写审计会淹没审计表。
    """
    from . import service as _svc

    state = _state_of(conn, principal)
    if _load_switch(conn, principal) is not None:
        conn.execute(
            text("UPDATE auto_claim_switches SET last_seen_at = now() WHERE actor_id = :a"),
            {"a": principal.actor_id},
        )

    # ② 待办：直接复用现役唯一实现，不重写查询
    worklist = _svc.my_worklist_filtered(conn, principal, project_id=project_id)

    # ②b「待我审」：以 my_pending 为准（两套实现合并到这一处）
    pending_reviews = _pending_reviews_for(conn, principal)
    worklist = dict(worklist)
    worklist["review_pending"] = pending_reviews

    # ③ 未读收件箱摘要
    # 配置化：收件箱预览条数与 inbox.list_items 同源，不再各写一个数
    from . import config_store as _cfg2
    _preview = _cfg2.get_int(conn, principal.organization_id,
                              "inbox.unread_preview", INBOX_PREVIEW_LIMIT)
    unread = inbox_mod.list_items(
        conn, principal, state=inbox_mod.STATE_UNREAD, limit=_preview
    )

    # 等提交超时提醒（2026-11-27）：查活时顺带扫一遍「我领的活超时还没交」。
    # **只发给调用者自己** —— 查活是「我」的接口，不该给别人发通知。
    # **去重**：同任务同人已有未处理的同类提醒就不再发（见 emit 函数）。
    # **失败不阻断**：查活是主线，提醒是附带。
    _overdue_reminded = 0
    try:
        from . import config_store as _cfg_ow
        _ow_hours = _cfg_ow.get_int(conn, principal.organization_id,
                                     "reminder.awaiting_submit_hours", 48)
        _ow_rows = conn.execute(
            text(
                """
                SELECT t.task_id, t.title, t.organization_id,
                       m.project_id,
                       EXTRACT(EPOCH FROM (now() - ta.granted_at)) / 3600.0 AS waited
                FROM tasks t
                JOIN task_assignments ta
                  ON ta.task_id = t.task_id AND ta.role = 'responsible'
                     AND ta.actor_id = :aid AND ta.revoked_at IS NULL
                LEFT JOIN milestones m ON m.milestone_id = t.milestone_id
                WHERE t.organization_id = :o
                  AND t.status = 'in_progress'
                  AND ta.granted_at < now() - (:h || ' hours')::interval
                """
            ),
            {"o": principal.organization_id, "aid": principal.actor_id,
             "h": int(_ow_hours)},
        ).all()
        for _r in _ow_rows:
            _eid = inbox_mod.emit_awaiting_submit_overdue(
                conn, principal, task=_r, recipient_actor_id=principal.actor_id,
                waited_hours=float(_r.waited or 0), project_id=_r.project_id,
                timeout_hours=int(_ow_hours))
            if _eid:
                _overdue_reminded += 1
    except Exception as _ow_e:
        import logging
        logging.getLogger(__name__).warning(
            "等提交超时提醒失败（不影响查活）：%s: %s", type(_ow_e).__name__, _ow_e)

    # 模型消耗记录（2026-11-27）：查活（签到）时可顺带上报。
    # **可选**：不传 usage 就完全跳过，不影响任何现有行为。
    # **只记不限**：这里不做阈值判断、不拦截；上报失败也不影响查活结果
    #   —— 签到是主线，记消耗是附带，不能因为它挂了让 AI 查不到活。
    _usage_result = None
    if usage:
        try:
            from . import usage as _usage_mod
            _usage_result = _usage_mod.record_usage(
                conn, principal, usage, source=_usage_mod.SOURCE_HEARTBEAT)
        except Exception as _e:
            # 不静默：留一条 warning，但不抛错（否则 AI 会因为记账失败查不到活）
            import logging
            logging.getLogger(__name__).warning(
                "签到上报消耗失败（不影响查活）：%s: %s", type(_e).__name__, _e)
            _usage_result = {"recorded": False, "error": "%s: %s" % (type(_e).__name__, _e)}

    claimed = None
    auto_claimed = False
    auto_claim_reason = None
    if auto_claim:
        if principal.auth_method != "bearer":
            auto_claim_reason = "只有 AI 工具连接能自动领取；这次是网页会话，没有自动领取"
        elif state != STATE_ON:
            auto_claim_reason = "开关未开，没有自动领取（待办与未读照常返回，查询不受影响）"
        else:
            candidates = _sort_for_auto_claim(worklist)
            if not candidates:
                auto_claim_reason = "开关已开，但没有可领的活"
            else:
                target = candidates[0]
                try:
                    res = _svc.claim_task(
                        conn, principal, target["task_id"],
                        f"auto-claim-{target['task_id']}-{new_id('k')}",
                    )
                    claimed = {"task_id": target["task_id"],
                               "title": target.get("title"),
                               "pick_reason": target.get("_pick")}
                    auto_claimed = True
                    auto_claim_reason = ("返工的活优先" if target.get("_pick") == "returned"
                                         else "前置已满足且创建时间最早")
                except CubeError as exc:
                    auto_claim_reason = f"尝试领取 {target['task_id']} 失败：{exc.code} {exc.message}"

    # 清掉内部标记，别泄漏到返回里
    for g in ("claimable", "in_progress", "returned", "watching"):
        if isinstance(worklist.get(g), list):
            worklist[g] = [{k: v for k, v in x.items() if k != "_pick"}
                           for x in worklist[g]]

    summary = {
        "claimable": len(worklist.get("claimable") or []),
        "in_progress": len(worklist.get("in_progress") or []),
        "returned": len(worklist.get("returned") or []),
        "review_pending": len(worklist.get("review_pending") or []),
        "watching": len(worklist.get("watching") or []),
        "unread_inbox": int(unread.get("total") or 0),
    }

    return {
        "switch_state": state,
        "last_seen_at": _iso(_load_switch(conn, principal)),
        "auto_claimed": auto_claimed,
        "auto_claim_reason": auto_claim_reason,
        "claimed_task": claimed,
        "worklist": worklist,
        "counts": summary,
        "inbox_unread": unread.get("items") or [],
        "inbox_unread_total": int(unread.get("total") or 0),
        "note": "开关只决定「要不要自动领活」，不影响查询本身。"
                "开关关着也照样能看见全部待办与未读事件。",
        # 只有本次真的上报了消耗才出现这个键（不传 usage 时整个键不出现，
        # 避免给现有调用方增加无意义的 null 字段）。
        **({"usage": _usage_result} if usage else {}),
        # 本次发出几条超时提醒（0 = 没有超时的，或已发过还没处理）
        "overdue_reminded": _overdue_reminded,
    }


def _iso(row: Any) -> str | None:
    if row is None or getattr(row, "last_seen_at", None) is None:
        return None
    return row.last_seen_at.isoformat()


def get_state(conn: Any, principal: Principal) -> dict:
    """只读开关状态（网页看状态用）。"""
    row = _load_switch(conn, principal)
    return {
        "actor_id": principal.actor_id,
        "state": row.state if row is not None else STATE_OFF,
        "enabled_at": row.enabled_at.isoformat() if row and row.enabled_at else None,
        "disabled_at": row.disabled_at.isoformat() if row and row.disabled_at else None,
        "disabled_by_actor_id": row.disabled_by_actor_id if row is not None else None,
        "last_seen_at": row.last_seen_at.isoformat() if row and row.last_seen_at else None,
    }


# 提示词模板：**尽量短**，只负责把用户意图转达给 AI。
# 具体规则（怎么开、怎么停、两步顺序、跨机器停止怎么回报）全在工作指南第十一节，
# 由 AI 自己去读，不在提示词里重复一遍——重复会让用户看到一大段他自己不用懂的话。
#
# 2026-11-27 改名：界面上的这块叫「自动干活」（Owner 定的），
# 「自动接单」是业务词、人看不懂这在干什么。
# 提示词与指南同步改名，否则 AI 读了指南找不到对应的那一节。
# 「关掉自动干活」与「关掉自动接单」都认，兼容用户原来的说法。
PROMPT_ENABLE = "帮我打开「计划魔方社区版」的自动干活。先读一遍计划魔方社区版的工作指南里「自动干活」那一节，按里面的规则做，做完告诉我结果。"

PROMPT_DISABLE = "帮我关掉「计划魔方社区版」的自动干活（也叫「自动接单」）。先读一遍计划魔方社区版的工作指南里「自动干活」那一节，按里面的规则做，做完告诉我结果。"


def get_prompts(conn: Any, principal: Principal) -> dict:
    """返回两段提示词常量（网页「复制提示词」按钮用）。"""
    return {
        "enable_prompt": PROMPT_ENABLE,
        "disable_prompt": PROMPT_DISABLE,
        "note": "开关只能由你的 AI 工具操作，网页点不开；网页只显示状态。",
        "usage": "网页按当前状态只展示一段：没开时给开启提示词；开着时给停止提示词（也可以直接对 AI 说「关掉自动干活」）。",
    }
