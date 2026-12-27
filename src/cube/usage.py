# -*- coding: utf-8 -*-
"""模型消耗记录：上报 + 汇总。

**只记不限。** 任何写入都不做阈值判断、不拦截、不报警。
先把「花了多少」记下来，跑一段时间拿到真实数字，再决定要不要限额。

**为什么数据来自 AI 工具自己回报**：魔方不代理模型调用，看不到真实消耗。
所以只能记录「报上来的部分」——没报的部分看不到。这一句必须如实，
不许含糊成「魔方统计了全部消耗」。

**为什么不写 audit_events**：消耗记录本身就是数据，而且它是高频写入
（AI 每次签到都可能报一次），写审计会把审计表淹没。
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, is_active_actor_in_org, new_id, require_org


# 允许的来源类型。加新类型不用改表（source 是 TEXT 不是 enum），
# 这里只是给已知来源一个统一名字，方便汇总时分组。
SOURCE_HEARTBEAT = "heartbeat"   # 签到时顺带上报
SOURCE_MANUAL = "manual"         # 单独调一次上报
SOURCE_OTHER = "other"


def _int_or_none(v: Any) -> int | None:
    """把上报的数值转成整数；拿不到就返回 None（不编 0）。

    **为什么不把 None 变成 0**：0 token 和「不知道多少 token」是两件事。
    混成 0 会让汇总的数字失真——看起来消耗很小，其实是没人报。
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float):
        return int(v) if v >= 0 else None
    s = str(v).strip()
    if not s:
        return None
    try:
        n = int(float(s))
        return n if n >= 0 else None
    except (TypeError, ValueError):
        return None


def _dec_or_none(v: Any) -> str | None:
    """金额：存成字符串交给 NUMERIC，拿不到就 None。"""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    if f < 0:
        return None
    return "%.6f" % f


def record_usage(conn: Any, principal: Principal, payload: dict | None = None, *,
                 source: str = SOURCE_MANUAL) -> dict:
    """记一条模型消耗。**不做任何阈值判断、不拦截、不报警。**

    payload 里除 actor_id 外全部可空——AI 工具可能拿不到 token 数，
    但至少要能记下「谁、什么时候、哪次触发」。

    **task_id 会被校验**：如果给了，必须是本企业的任务；
    否则不写（防止把消耗挂到别家的任务上）。
    """
    p = payload or {}
    if not isinstance(p, dict):
        raise CubeError("INVALID_ARGUMENT", "payload 必须是对象")

    src = (p.get("source") or source or SOURCE_MANUAL).strip() or SOURCE_MANUAL

    # task_id 校验：给了就必须是本企业的真实任务，否则宁可丢掉也不写错的。
    task_id = (p.get("task_id") or "").strip() or None
    if task_id:
        ok = conn.execute(
            text("SELECT 1 FROM tasks WHERE task_id = :t AND organization_id = :o"),
            {"t": task_id, "o": principal.organization_id},
        ).one_or_none()
        if ok is None:
            task_id = None

    # credential_id 只在这个连接确实属于本人时才记（不认外部传的任意 id）。
    cred_id = (p.get("credential_id") or "").strip() or None
    if cred_id:
        own = conn.execute(
            text("SELECT 1 FROM credentials WHERE id = :c AND actor_id = :a"),
            {"c": cred_id, "a": principal.actor_id},
        ).one_or_none()
        if own is None:
            cred_id = None

    input_tokens = _int_or_none(p.get("input_tokens"))
    output_tokens = _int_or_none(p.get("output_tokens"))
    explicit_total = _int_or_none(p.get("total_tokens"))
    # 总数：优先用上报的；没报但有输入输出就加起来；都没有就 None（不编 0）。
    if explicit_total is not None:
        total = explicit_total
    elif input_tokens is not None or output_tokens is not None:
        total = (input_tokens or 0) + (output_tokens or 0)
    else:
        total = None

    rid = new_id("usage")
    conn.execute(
        text(
            """
            INSERT INTO model_usage_records
                (record_id, organization_id, actor_id, credential_id, task_id,
                 source, model_name, input_tokens, output_tokens, total_tokens,
                 cost_amount, cost_currency, note)
            VALUES
                (:rid, :oid, :aid, :cid, :tid,
                 :src, :model, :inp, :outp, :tot,
                 CAST(:cost AS NUMERIC), :cur, :note)
            """
        ),
        {
            "rid": rid, "oid": principal.organization_id, "aid": principal.actor_id,
            "cid": cred_id, "tid": task_id, "src": src,
            "model": (p.get("model_name") or "").strip()[:120] or None,
            "inp": input_tokens, "outp": output_tokens, "tot": total,
            "cost": _dec_or_none(p.get("cost_amount")),
            "cur": (p.get("cost_currency") or "CNY").strip()[:8] or "CNY",
            "note": (p.get("note") or "").strip()[:500] or None,
        },
    )
    # **故意不写 audit_events**：消耗记录本身就是数据，高频写审计会把表淹没。

    row = conn.execute(
        text("SELECT record_id, actor_id, source, model_name, input_tokens, "
             "output_tokens, total_tokens, recorded_at "
             "FROM model_usage_records WHERE record_id = :r"), {"r": rid},
    ).one()
    return {
        "record_id": row.record_id,
        "actor_id": row.actor_id,
        "source": row.source,
        "model_name": row.model_name,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "total_tokens": row.total_tokens,
        "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
        "note": "只记录到 AI 工具回报的部分；没报的部分看不到。不做限额拦截。",
    }


def summarize_usage(conn: Any, principal: Principal, *,
                    group_by: str = "actor", days: int = 30,
                    actor_id: str | None = None,
                    task_id: str | None = None) -> dict:
    """四种汇总口径：按人 / 按天 / 按项目 / 按任务。

    参数：
      group_by: actor | day | project | task
      days: 最近多少天（默认 30）
      actor_id / task_id: 可选过滤

    返回总数与条数，结构稳定，便于以后接页面。
    **合计里的 token 数只统计「有报的」，Token 为 NULL 的那些不计入合计但计入条数**
    —— 这样能看出「有多少条没报 token」，不会把没报的当成 0。
    """
    if group_by not in ("actor", "day", "project", "task"):
        raise CubeError("INVALID_ARGUMENT",
                        "group_by 只能是 actor / day / project / task")
    if days <= 0 or days > 3650:
        raise CubeError("INVALID_ARGUMENT", "days 必须在 1..3650 之间")

    where = ["u.organization_id = :oid",
             "u.recorded_at >= now() - (:days || ' days')::interval"]
    params: dict[str, Any] = {"oid": principal.organization_id, "days": int(days)}
    if actor_id:
        where.append("u.actor_id = :aid")
        params["aid"] = actor_id
    if task_id:
        where.append("u.task_id = :tid")
        params["tid"] = task_id
    w = " AND ".join(where)

    if group_by == "actor":
        sql = f"""
            SELECT u.actor_id AS key, COALESCE(a.name, u.actor_id) AS label,
                   count(*) AS records,
                   sum(u.total_tokens) AS total_tokens,
                   count(*) FILTER (WHERE u.total_tokens IS NULL) AS records_without_tokens
            FROM model_usage_records u
            LEFT JOIN actors a ON a.actor_id = u.actor_id
            WHERE {w}
            GROUP BY u.actor_id, a.name
            ORDER BY total_tokens DESC NULLS LAST
        """
    elif group_by == "day":
        sql = f"""
            SELECT to_char(u.recorded_at::date, 'YYYY-MM-DD') AS key,
                   to_char(u.recorded_at::date, 'YYYY-MM-DD') AS label,
                   count(*) AS records,
                   sum(u.total_tokens) AS total_tokens,
                   count(*) FILTER (WHERE u.total_tokens IS NULL) AS records_without_tokens
            FROM model_usage_records u
            WHERE {w}
            GROUP BY u.recorded_at::date
            ORDER BY u.recorded_at::date DESC
        """
    elif group_by == "project":
        # 任务挂在里程碑上，里程碑挂在项目上 —— 这是现有的层级。
        sql = f"""
            SELECT COALESCE(p.project_id, '(无项目)') AS key,
                   COALESCE(p.name, '(无项目)') AS label,
                   count(*) AS records,
                   sum(u.total_tokens) AS total_tokens,
                   count(*) FILTER (WHERE u.total_tokens IS NULL) AS records_without_tokens
            FROM model_usage_records u
            LEFT JOIN tasks t ON t.task_id = u.task_id
            LEFT JOIN milestones m ON m.milestone_id = t.milestone_id
            LEFT JOIN projects p ON p.project_id = m.project_id
            WHERE {w}
            GROUP BY p.project_id, p.name
            ORDER BY total_tokens DESC NULLS LAST
        """
    else:  # task
        sql = f"""
            SELECT COALESCE(u.task_id, '(未关联任务)') AS key,
                   COALESCE(t.title, '(未关联任务)') AS label,
                   count(*) AS records,
                   sum(u.total_tokens) AS total_tokens,
                   count(*) FILTER (WHERE u.total_tokens IS NULL) AS records_without_tokens
            FROM model_usage_records u
            LEFT JOIN tasks t ON t.task_id = u.task_id
            WHERE {w}
            GROUP BY u.task_id, t.title
            ORDER BY total_tokens DESC NULLS LAST
        """

    rows = conn.execute(text(sql), params).all()
    items = [
        {
            "key": r.key,
            "label": r.label,
            "records": r.records,
            "total_tokens": int(r.total_tokens) if r.total_tokens is not None else 0,
            "records_without_tokens": r.records_without_tokens,
        }
        for r in rows
    ]

    total = conn.execute(
        text(f"""
            SELECT count(*) AS records,
                   COALESCE(sum(u.total_tokens), 0) AS total_tokens,
                   count(*) FILTER (WHERE u.total_tokens IS NULL) AS without
            FROM model_usage_records u WHERE {w}
        """),
        params,
    ).one()

    return {
        "group_by": group_by,
        "days": int(days),
        "records": total.records,
        "total_tokens": int(total.total_tokens or 0),
        # 这一项是关键：有多少条没报 token。不报的不能当成 0。
        "records_without_tokens": total.without,
        "items": items,
        "note": "只记录到 AI 工具回报的部分；没报的部分看不到。不做限额拦截。",
    }
