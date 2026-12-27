"""周期工作：按已批准的规则，到点生成下一轮任务组。

为什么单独一个模块（2026-12-03，COMMUNITY-EXAMPLE）：

1. **周期不是任务的属性，是任务的上游。** 一条规则会生成很多轮任务；
   把规则写在任务上，每轮都要复制一遍，改一次规则就得改历史上所有轮次。
   所以规则单独一张表（periodic_works），生成的轮次记在 periodic_rounds。

2. **生成必须复用发布的同一套门禁**，不另写一套。周期入口如果自己拼任务、
   自己校验，迟早会漂移成「周期来的任务可以绕过独立审核」这种漏洞。
   本模块只负责「判定该生成了、生成什么」，落库校验全部走 service 与 changes 的既有函数。

3. **去重靠数据库唯一约束，不靠应用层先查再插。** 并发与重试下
   「先查再插」必然漏；UNIQUE (work_id, slot_at) 是唯一可靠的实现。

4. **按逻辑时间槽推进，不按上次完成时间漂移。** 每天的 09:00 就是 09:00，
   上一轮晚了两小时完成，下一轮不跟着推迟。

5. **离线恢复只处理最新到期槽**，不批量补发积压。补发一堆过期任务是
   制造混乱，不是恢复。漏过的范围记进 note，让人自己判断要不要补。

6. **暂停只阻新轮，在途照常流转。** 与项目归档、任务取消语义不同：
   归档是整件事停下，取消是这一条不做，暂停是「先别再开新轮」。

7. 生成不写高频审计（同 autoclaim 的理由：审计表会被淹没）；
   每条规则每轮写一条项目日志与一条轮次账本。
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text

from .auth import CubeError, Principal, audit, new_id, project_role
from .planning import canonical_json

# 一条规则最多生成多少轮后停止（防手滑写错分钟级规则灌满库）
MAX_ROUNDS_PER_WORK = 5000
# 生成的咨询锁键：所有生成入口串行化，避免两个进程同时判定同一槽
GENERATE_LOCK_KEY = 0x706572696F6469

STATE_ACTIVE = "active"
STATE_PAUSED = "paused"
STATE_STOPPED = "stopped"

# 组内任务「未终结」的状态：只要有一条不是 accepted/cancelled，本轮就算没完
OPEN_STATUSES = ("ready", "in_progress", "review", "blocked")


def _project_org(conn: Any, project_id: str) -> str | None:
    return conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).scalar()


def _require_project_owner(conn: Any, principal: Principal, project_id: str) -> None:
    """周期规则的增删改：项目负责人（owner/manager）或本公司管理员。

    为什么不是「谁都能建」：周期规则会持续生成任务，等于持续派工。
    派工权本来就在项目负责人手里，周期不该开一个绕过它的小门。

    ★ 跨组织隔离先于管理员判定（2026-12-03 评审核出，实测成立）：
      原来 is_admin 直接 return，于是任一组织的管理员凭 project_id / work_id
      就能操作别组织的规则 —— 管理员只是「本企业管理员」，不是跨企业超管。
      data_reader 与 public_api 的既有口径都是「先判组织，再判角色」，
      这里必须一致，不能因为是写入口就松一档。
    """
    org = _project_org(conn, project_id)
    if org is None:
        raise CubeError("NOT_FOUND", "项目不存在。")
    if org != principal.organization_id:
        raise CubeError("FORBIDDEN", "跨数据域访问被拒绝")
    if principal.is_admin:
        return
    if project_role(conn, principal.actor_id, project_id) not in ("owner", "manager"):
        raise CubeError("FORBIDDEN", "周期规则只有项目负责人或本公司管理员能维护。")


def _parse_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise CubeError("INVALID_ARGUMENT",
                        "时区「%s」无效，要写 IANA 名称，例如 Asia/Shanghai。" % name)


def _validate_rule(rule: Any) -> dict:
    """校验周期规则。只认三种形态，其余一律拒——不做任意 cron。

    为什么不支持任意 cron：cron 表达力太强，写错一个字段就是
    「每分钟生成一轮」，而且没法跟人解释它到底什么时候跑。
    三种形态足够覆盖真实经营场景（小时级巡检、每天、每周几天），
    每一种都能一句话说清下次什么时候。
    """
    if not isinstance(rule, dict):
        raise CubeError("INVALID_ARGUMENT", "周期规则必须是对象。")
    kind = (rule.get("kind") or "").strip()
    if kind == "interval":
        minutes = rule.get("minutes")
        if not isinstance(minutes, int) or minutes < 1:
            raise CubeError("INVALID_ARGUMENT", "interval 规则的 minutes 必须是正整数。")
        if minutes > 60 * 24 * 30:
            raise CubeError("INVALID_ARGUMENT", "interval 最长 30 天，更长的请用 daily/weekly。")
        return {"kind": "interval", "minutes": minutes}
    if kind in ("daily", "weekly"):
        tz = (rule.get("tz") or "").strip()
        _parse_tz(tz)
        hhmm = (rule.get("time") or "").strip()
        try:
            hh, mm = [int(x) for x in hhmm.split(":")]
        except Exception:
            raise CubeError("INVALID_ARGUMENT", "time 要写成 HH:MM，例如 09:00。")
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise CubeError("INVALID_ARGUMENT", "time 的时或分超出范围。")
        out = {"kind": kind, "time": "%02d:%02d" % (hh, mm), "tz": tz}
        if kind == "weekly":
            wd = rule.get("weekdays")
            if not isinstance(wd, list) or not wd:
                raise CubeError("INVALID_ARGUMENT",
                                "weekly 规则必须给 weekdays（1=周一 … 7=周日）。")
            try:
                wd = sorted({int(x) for x in wd})
            except Exception:
                raise CubeError("INVALID_ARGUMENT", "weekdays 必须是整数数组。")
            if any(x < 1 or x > 7 for x in wd):
                raise CubeError("INVALID_ARGUMENT", "weekdays 取值是 1-7。")
            out["weekdays"] = wd
        return out
    raise CubeError("INVALID_ARGUMENT",
                    "kind 只支持 interval / daily / weekly，收到「%s」。" % kind)

def _slot_after(rule: dict, after: dt.datetime) -> dt.datetime:
    """给定规则和「上次处理的槽」，算出**严格晚于 after**的下一个槽（UTC）。

    DST 处理：日/周规则按本地墙钟算槽，然后转 UTC 存。
    不存在的本地时刻（春季跳表那小时）顺延到该日第一个合法时刻；
    重复的本地时刻（秋季回拨那小时）只取第一次。
    这样「每天 09:00」在夏令时国家也不会变成 08:00 或跑两次。
    """
    kind = rule["kind"]
    if kind == "interval":
        return after + dt.timedelta(minutes=int(rule["minutes"]))
    tz = _parse_tz(rule["tz"])
    hh, mm = [int(x) for x in rule["time"].split(":")]
    local = after.astimezone(tz)
    # ★ days_ahead 必须从 0 起算（2026-12-03 评审核出，实测成立）。
    #   原来进循环先 +1，候选日永远从「明天」开始 ⇒ 当天还没到的槽被跳过。
    #   后果：恢复时把游标推到 now，若当天 09:00 还没到，那一天就整轮丢掉。
    #   从 0 起算后，当天的候选会参与比较，由末尾的 utc_slot > after 排除已过的。
    days_ahead = -1
    while days_ahead < 400:
        days_ahead += 1
        day = (local + dt.timedelta(days=days_ahead)).date()
        if kind == "weekly" and day.isoweekday() not in rule.get("weekdays", []):
            continue
        candidate = dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
        back = candidate.astimezone(dt.timezone.utc).astimezone(tz)
        if back.replace(tzinfo=None) != candidate.replace(tzinfo=None) or back.fold != 0:
            candidate = back.astimezone(tz) + dt.timedelta(hours=1)
        utc_slot = candidate.astimezone(dt.timezone.utc)
        if utc_slot > after:
            return utc_slot
    raise CubeError("INVALID_ARGUMENT", "周期规则算不出下一个到期时间，请检查规则。")


def _to_utc(value: Any) -> dt.datetime | None:
    """把「带时区的字符串 / datetime」统一成 UTC。不带时区一律拒（不猜）。"""
    if value in (None, ""):
        return None
    if isinstance(value, dt.datetime):
        d = value
    else:
        try:
            d = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    if d.tzinfo is None:
        return None
    return d.astimezone(dt.timezone.utc)


def _validate_spec(spec: Any) -> list[dict]:
    """校验「一轮生成什么」。返回规范化后的任务列表。

    这里只做形状校验，不做业务校验——业务校验必须交给
    service._task_contract_gaps 与 _require_assignable_actor，
    否则周期路径上的规则会和发布路径漂移。
    """
    if not isinstance(spec, dict):
        raise CubeError("INVALID_ARGUMENT", "spec 必须是对象。")
    tasks = spec.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise CubeError("INVALID_ARGUMENT",
                        "spec.tasks 必须是非空数组（一轮至少一条任务）。")
    refs: set[str] = set()
    out: list[dict] = []
    for idx, t in enumerate(tasks):
        if not isinstance(t, dict):
            raise CubeError("INVALID_ARGUMENT", "spec.tasks[%d] 必须是对象。" % idx)
        ref = (t.get("client_ref") or "").strip()
        if not ref:
            raise CubeError("INVALID_ARGUMENT", "spec.tasks[%d] 缺 client_ref。" % idx)
        if ref in refs:
            raise CubeError("INVALID_ARGUMENT", "spec.tasks 里 client_ref 重复：%s" % ref)
        refs.add(ref)
        title = (t.get("title") or "").strip()
        if not title:
            raise CubeError("INVALID_ARGUMENT", "spec.tasks[%d] 缺 title。" % idx)
        goal_type = t.get("goal_type")
        if goal_type is not None and goal_type not in ("delivery", "diagnosis"):
            raise CubeError("INVALID_ARGUMENT",
                            "spec.tasks[%d] 的 goal_type 只能是 delivery（交付型）或 diagnosis（诊断型），收到 %r"
                            % (idx, goal_type))
        out.append(t)
    for t in out:
        deps = t.get("depends_on") or []
        if not isinstance(deps, list):
            raise CubeError("INVALID_ARGUMENT", "%s 的 depends_on 必须是数组。" % t["client_ref"])
        for d in deps:
            if d == t["client_ref"]:
                raise CubeError("INVALID_ARGUMENT", "%s 不能依赖自己。" % t["client_ref"])
            if d not in refs:
                raise CubeError(
                    "INVALID_ARGUMENT",
                    "%s 依赖的 %s 不在本组内。周期组不允许跨组依赖（会造成跨组循环）。"
                    % (t["client_ref"], d))
    # ★ 组内环检测（2026-12-03 评审核出，实测成立）：
    #   原来只查「依赖自己」与「依赖本组外」，不查组内环。
    #   a 依赖 b、b 依赖 a 能通过校验，生成后两条任务互相阻塞，
    #   而「同组最多一轮未终结」会让这条规则从此再也生成不出任何一轮 ——
    #   等于这条规则被永久锁死，还没人看得出原因。
    #   环检测必须在建规则时就拒，不能等生成后才发现。
    graph = {t["client_ref"]: list(t.get("depends_on") or []) for t in out}
    if _has_cycle(graph):
        raise CubeError(
            "INVALID_ARGUMENT",
            "周期组内的依赖存在循环，生成的轮次会互相阻塞：%s。"
            "组内依赖必须是单向的（A 依赖 B，B 就不能依赖 A）。"
            % _cycle_path(graph))
    return out


def _has_cycle(graph: dict[str, list[str]]) -> bool:
    """有向图环检测（三色标记）。节点数很小，递归足够，不需要拓扑排序库。"""
    WHITE, GREY, BLACK = 0, 1, 2
    color = {node: WHITE for node in graph}

    def visit(node: str) -> bool:
        color[node] = GREY
        for nxt in graph.get(node, []):
            if nxt not in color:
                continue
            if color[nxt] == GREY:
                return True
            if color[nxt] == WHITE and visit(nxt):
                return True
        color[node] = BLACK
        return False

    return any(color[n] == WHITE and visit(n) for n in list(graph))


def _cycle_path(graph: dict[str, list[str]]) -> str:
    """找出一个具体的环，用于报错时指名——只说「有环」执行方还得自己找。"""
    WHITE, GREY = 0, 1
    color = {node: WHITE for node in graph}
    stack: list[str] = []

    def visit(node: str) -> list[str] | None:
        color[node] = GREY
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in color:
                continue
            if color[nxt] == GREY:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if color[nxt] == WHITE:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        return None

    for n in list(graph):
        if color[n] == WHITE:
            found = visit(n)
            if found:
                return " → ".join(found)
    return "（无法定位）"


def create_work(conn: Any, principal: Principal, *, project_id: str, milestone_id: str,
                stable_key: str, name: str, rule: dict, first_slot_at: Any,
                spec: dict, round_due_hours: int | None = None,
                ends_at: Any = None) -> dict:
    """建立一条周期规则。幂等：同项目同 stable_key 已存在则直接返回现状。

    幂等为什么必要：宿主定时任务可能重复调用，人也会手滑点两次。
    同一个 stable_key 应该只有一条规则，不该长出两条同时在跑。
    """
    _require_project_owner(conn, principal, project_id)
    org = principal.organization_id
    ms = conn.execute(
        text("SELECT project_id FROM milestones WHERE milestone_id = :m"),
        {"m": milestone_id},
    ).scalar()
    if ms != project_id:
        raise CubeError("INVALID_ARGUMENT", "里程碑不属于该项目。")
    key = (stable_key or "").strip()
    if not key:
        raise CubeError("INVALID_ARGUMENT", "stable_key 不能为空（它是规则的稳定标识）。")
    rule_n = _validate_rule(rule)
    tasks_n = _validate_spec(spec)
    first = _to_utc(first_slot_at)
    if first is None:
        raise CubeError("INVALID_ARGUMENT", "first_slot_at 必须是合法时间（带时区）。")
    ends = _to_utc(ends_at)
    if ends is not None and ends <= first:
        raise CubeError("INVALID_ARGUMENT", "ends_at 必须晚于 first_slot_at。")
    existing = conn.execute(
        text("SELECT work_id, state FROM periodic_works "
             "WHERE project_id = :p AND stable_key = :k"),
        {"p": project_id, "k": key},
    ).one_or_none()
    if existing is not None:
        return {"work_id": existing.work_id, "created": False, "state": existing.state}
    work_id = new_id("pwork")
    conn.execute(
        text(
            "INSERT INTO periodic_works (work_id, organization_id, project_id, milestone_id, "
            "  stable_key, name, rule, first_slot_at, spec, round_due_hours, ends_at, "
            "  state, cursor_slot, created_by) "
            "VALUES (:w, :o, :p, :m, :k, :n, CAST(:r AS jsonb), :f, CAST(:s AS jsonb), "
            "  :due, :ends, 'active', NULL, :by)"
        ),
        {"w": work_id, "o": org, "p": project_id, "m": milestone_id, "k": key,
         "n": (name or key).strip(), "r": canonical_json(rule_n), "f": first,
         "s": canonical_json({"tasks": tasks_n}), "due": round_due_hours,
         "ends": ends, "by": principal.actor_id},
    )
    audit(conn, principal, "create_periodic_work", work_id,
          {"project_id": project_id, "stable_key": key})
    return {"work_id": work_id, "created": True, "state": STATE_ACTIVE}

def _group_open(conn: Any, work_id: str) -> dict | None:
    """上一轮还没终结时返回它，用于「同组最多一轮未终结」。"""
    row = conn.execute(
        text(
            # 只看「真的生成了任务」的轮次（task_ids 非空）。
            # 为什么必须排除空轮：延后与合同缺项也会写一条 bookkeeping 行
            # （task_ids='[]'），它记的是「这一槽没生成及原因」。
            # 若把它算作「上一轮」，延后一次之后下一 tick 会看到空轮、
            # 以为组内没有未终结任务，于是重复生成——同组就会出现两轮并行。
            # 实测踩过：test_open_round_defers_only_that_group 直接抓到。
            "SELECT r.round_id, r.round_no, r.slot_at, r.task_ids "
            "FROM periodic_rounds r "
            "WHERE r.work_id = :w AND r.status = 'generated' "
            "  AND (r.task_ids)::text <> '[]' "
            "ORDER BY r.slot_at DESC LIMIT 1"
        ),
        {"w": work_id},
    ).one_or_none()
    if row is None:
        return None
    ids = row.task_ids or []
    if not ids:
        return None
    placeholders = ", ".join(":t%d" % i for i in range(len(ids)))
    params = {"t%d" % i: v for i, v in enumerate(ids)}
    open_count = conn.execute(
        text("SELECT COUNT(*) FROM tasks WHERE task_id IN (%s) AND status IN (%s)"
             % (placeholders, ", ".join(":s%d" % i for i in range(len(OPEN_STATUSES))))),
        dict(params, **{"s%d" % i: v for i, v in enumerate(OPEN_STATUSES)}),
    ).scalar()
    if open_count and int(open_count) > 0:
        return {"round_id": row.round_id, "round_no": int(row.round_no),
                "slot_at": row.slot_at, "open_tasks": int(open_count)}
    return None


def _project_stopped(conn: Any, project_id: str) -> str | None:
    """项目层面的硬停条件。返回原因字符串表示不能生成，None 表示可以。"""
    row = conn.execute(
        text("SELECT archived_at, expected_end_date FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if row is None:
        return "项目不存在"
    if row.archived_at is not None:
        return "项目已归档"
    if row.expected_end_date is not None:
        today = dt.datetime.now(dt.timezone.utc).date()
        if row.expected_end_date < today:
            return "项目已过预计结束日期"
    return None


def generate_due(conn: Any, principal: Principal, *, now: Any = None,
                 work_id: str | None = None, dry_run: bool = False) -> dict:
    """判定到期并生成下一轮。这是**唯一**的生成入口。

    幂等与并发：
      · 先拿 advisory 事务锁，同一条规则的两处调用串行；
      · 真正去重靠 periodic_rounds 的 UNIQUE(work_id, slot_at)，
        插入冲突就当作「已经有人生成过」，不重复建任务。

    只处理**当前最新到期槽**：
      宿主离线三天再醒来，不会一次补出三天的轮次。它只处理最新那一槽，
      把「漏了哪些」写进 note，让人决定要不要补。补发积压是制造混乱。
    """
    from . import project_log as plog
    from .service import (_collect_task_participants, _grant_project_memberships,
                          _require_assignable_actor, _task_contract_gaps)

    org = principal.organization_id
    now_utc = _to_utc(now) or dt.datetime.now(dt.timezone.utc)

    # 串行化本企业的生成动作，避免两个宿主同时判定同一槽
    conn.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                 {"k": GENERATE_LOCK_KEY})

    where = "WHERE organization_id = :o"
    params: dict[str, Any] = {"o": org}
    if work_id:
        where += " AND work_id = :w"
        params["w"] = work_id
    works = conn.execute(
        text("SELECT work_id, project_id, milestone_id, stable_key, name, rule, "
             "  first_slot_at, spec, round_due_hours, ends_at, state, cursor_slot "
             "  FROM periodic_works " + where + " ORDER BY work_id"),
        params,
    ).all()

    results: list[dict] = []
    for w in works:
        results.append(_generate_one_safely(conn, principal, w, org, now_utc, dry_run))
    return {"ok": True, "now": now_utc.isoformat(), "works": results}


def _generate_one_safely(conn: Any, principal: Principal, w: Any, org: str,
                        now_utc: Any, dry_run: bool) -> dict:
    """**单条规则**的生成，带独立 savepoint。

    为什么必须一条一个 savepoint（2026-12-03 评审核出，实测成立）：
    原来整个 generate_due 在没有 per-rule 边界的情况下跑。任一条规则在生成中途抛异常
    —— 最典型是能力被停用时 freeze_task_inputs 抛 CubeError —— 异常冒泡到调用方，
    而 runner 那边是 with transaction(engine) 整批一个事务，于是本次 tick 里
    **所有已生成的规则全部回滚**。更糟的是这条坏规则每 tick 都会复发，
    结果就是全部周期工作永久瘫痪：一条坏规则锁死整个企业的周期工作。

    savepoint 的回滚只撤销这一条规则做过的事，其它规则照常提交。
    失败原因写进该规则的返回项，`generate_due` 照样成功返回，
    由调用方按 error 字段决定要不要报警 —— 一条规则的错不该表现为整个 tick 失败。
    """
    item: dict[str, Any] = {"work_id": w.work_id, "name": w.name, "state": w.state}
    sp = conn.begin_nested()
    try:
        out = _generate_one(conn, principal, w, org, now_utc, dry_run)
        sp.commit()
        return out
    except Exception as exc:
        sp.rollback()
        # 失败也要把原因落到一个能看见的地方：写一条 note 行（用独立于被回滚的
        # savepoint 之后的语句，保证这条记录不会跟着一起回滚）。
        reason = "%s: %s" % (type(exc).__name__, str(exc)[:300])
        try:
            conn.execute(
                text("INSERT INTO periodic_rounds (round_id, work_id, round_no, slot_at, "
                     "  status, task_ids, note, generated_by) "
                     "VALUES (:r, :w, 0, NOW(), 'generated', '[]'::jsonb, :note, :by) "
                     "ON CONFLICT (work_id, slot_at) DO NOTHING"),
                {"r": new_id("pround"), "w": w.work_id,
                 "note": ("本轮生成失败（已回滚本条规则）：" + reason)[:200],
                 "by": principal.actor_id},
            )
        except Exception:
            pass   # 记失败原因本身再失败，不能盖掉真正的错
        item.update(error="本轮生成失败（已回滚本条规则）：" + reason)
        return item


def _generate_one(conn: Any, principal: Principal, w: Any, org: str,
                  now_utc: Any, dry_run: bool) -> dict:
    """单条规则的生成主体。抛异常由 _generate_one_safely 兜住并回滚。"""
    from . import project_log as plog
    from .service import (_collect_task_participants, _grant_project_memberships,
                          _require_assignable_actor, _task_contract_gaps)
    item: dict[str, Any] = {"work_id": w.work_id, "name": w.name, "state": w.state}
    if w.state != STATE_ACTIVE:
        item.update(skipped="规则非 active（%s）" % w.state)
        return item
    stop = _project_stopped(conn, w.project_id)
    if stop:
        item.update(skipped=stop)
        return item
    rule = w.rule if isinstance(w.rule, dict) else {}
    # 游标为空表示「一轮都没跑过」。此时第一个槽必须**就是 first_slot_at**，
    # 不能拿 first_slot_at 减一秒再往后推 —— 那会把 interval 规则的第一轮
    # 推到 first_slot_at + interval（实测踩过：9:00 首轮变成 9:59:59）。
    # 用一个哨兵值表示「还没跑过」，让下面的选槽逻辑单独处理。
    cursor = w.cursor_slot if w.cursor_slot is not None else "FIRST"
    # 算出「当前最新到期槽」：从游标往后推，只保留最后一个 <= now 的槽
    latest: dt.datetime | None = None
    missed = 0
    probe = cursor
    guard = 0
    while guard < MAX_ROUNDS_PER_WORK:
        guard += 1
        if probe == "FIRST":
            nxt = w.first_slot_at
        else:
            nxt = _slot_after(rule, probe)
        if nxt > now_utc:
            break
        if w.ends_at is not None and nxt > w.ends_at:
            break
        if latest is not None:
            missed += 1
        latest = nxt
        probe = nxt
    if latest is None:
        item.update(skipped="未到下一个到期时间")
        return item
    # ★ dry_run 必须在**任何写分支之前**就短出去（2026-12-03 评审核出，实测成立）。
    #   原来 dry_run 判断放在两条写分支（延后记延后行、合同缺项记缺失行）
    #   之后，于是「预览一次」就把游标推到该槽、账本也写了行 ——
    #   真跑时那个槽已不存在，等于预览把这一轮吃掉了。
    #   预览必须完全只读，这是它唯一的用途。
    # 同组未终结：本轮不生成，记延后
    open_round = _group_open(conn, w.work_id)
    if dry_run:
        item.update(dry_run=True, would_slot=latest.isoformat(),
                    missed_slots=missed,
                    blocked_by=("上一轮第 %d 轮未终结" % open_round["round_no"]
                                if open_round else None))
        return item

    if open_round is not None:
        note = ("上一轮（第 %d 轮，槽 %s）仍有 %d 条任务未终结，本次延后。"
                % (open_round["round_no"], open_round["slot_at"].isoformat(),
                   open_round["open_tasks"]))
        # 延后**不消耗轮次号**：这一槽记的是「没生成及原因」，
        # 不是一次真正的轮次。用同一个 round_no，下次真生成时复用该号，
        # 否则轮次号会跳（第 1 轮之后直接变第 3 轮，人看不懂）。
        # 延后行用 round_no = 0：它记的是「这一槽没成为一轮及原因」，
        # 不是一次真正的轮次。若用正数，下一次真生成算出的
        # MAX(round_no)+1 会被这些占位行顶高，轮次号就跳号
        # （实测踩过：第 1 轮之后直接跳到第 3 轮，人看不懂）。
        conn.execute(
            text("INSERT INTO periodic_rounds (round_id, work_id, round_no, slot_at, "
                 "  status, task_ids, note, generated_by) "
                 "VALUES (:r, :w, 0, :s, 'generated', '[]'::jsonb, :note, :by) "
                 "ON CONFLICT (work_id, slot_at) DO NOTHING"),
            {"r": new_id("pround"), "w": w.work_id,
             "s": latest, "note": note, "by": principal.actor_id},
        )
        conn.execute(
            text("UPDATE periodic_works SET cursor_slot = :s, updated_at = now() "
                 "WHERE work_id = :w"),
            {"s": latest, "w": w.work_id},
        )
        item.update(skipped=note, deferred_round=open_round["round_no"] + 1)
        return item
    # ── 到点了，生成这一轮 ──────────────────────────────────────
    round_no = int(conn.execute(
        text("SELECT COALESCE(MAX(round_no), 0) FROM periodic_rounds "
             "WHERE work_id = :w AND (task_ids)::text <> '[]'"),
        {"w": w.work_id},
    ).scalar() or 0) + 1
    roster = _validate_spec(w.spec or {})
    # 预计结束日期：按本轮完成时限算，没给就默认 72 小时。
    # 为什么默认 72 而不是不填：_task_contract_gaps 要求新任务必填
    # planned_end_date（没有它判断不了超期）。周期任务同样需要这条，
    # 所以给一个明确默认值，而不是让周期路径绕开这道门禁。
    due_hours = int(w.round_due_hours) if w.round_due_hours else 72
    planned_end = (latest + dt.timedelta(hours=due_hours)).date()

    # ★ 形状校验先跑（2026-12-03 评审核出，实测成立）：
    #   acceptance / requirements / inputs 必须是数组。
    #   原来直接把原值传给 canonical_json 落库，传个数字也照写 ——
    #   数据库里就出现 acceptance: 42 这种「合规但不可读」的合同。
    #   发布侧是由 list_shape_gaps 挡的，周期路径必须同一份判定。
    from .planning import list_shape_gaps
    shape_payload = {"milestones": [{"tasks": [
        {"title": t.get("title"),
         "objective": t.get("objective"),
         "requirements": t.get("requirements"),
         "inputs": t.get("inputs"),
         "acceptance": t.get("acceptance"),
         "checklist": t.get("checklist")}
        for t in roster]}]}
    shape_gaps = list_shape_gaps(shape_payload)
    # 业务校验：**逐条**走发布同一份口径。缺项直接整轮不生成，
    # 不能生成一条「看着能跑其实没人能审」的任务。
    gaps: list[str] = list(shape_gaps)
    for spec_t in roster:
        gap, hard = _task_contract_gaps(
            conn, org,
            {"title": spec_t.get("title"),
             "objective": spec_t.get("objective"),
             "requirements": spec_t.get("requirements") or [],
             "acceptance": spec_t.get("acceptance") or [],
             "checklist": spec_t.get("checklist") or [],
             "workstation_id": spec_t.get("workstation_id"),
             "assigned_actor_id": spec_t.get("responsible_actor_id"),
             "reviewer_actor_id": spec_t.get("reviewer_actor_id"),
             "planned_end_date": spec_t.get("planned_end_date") or planned_end.isoformat()},
            "周期规则「%s」第 %d 轮的任务「%s」" % (w.name, round_no, spec_t.get("title")),
        )
        if hard:
            gaps.extend(hard)
        elif gap:
            gaps.append("「%s」：%s" % (spec_t.get("title"), "；".join(gap)))
    if gaps:
        note = "本轮未生成，任务合同不完整：" + " | ".join(gaps)
        conn.execute(
            text("INSERT INTO periodic_rounds (round_id, work_id, round_no, slot_at, "
                 "  status, task_ids, note, generated_by) "
                 "VALUES (:r, :w, 0, :s, 'generated', '[]'::jsonb, :note, :by) "
                 "ON CONFLICT (work_id, slot_at) DO NOTHING"),
            {"r": new_id("pround"), "w": w.work_id, "s": latest,
             "note": note, "by": principal.actor_id},
        )
        item.update(error=note)
        return item

    # 去重：先占槽。UNIQUE(work_id, slot_at) 冲突说明别的进程已经生成过，
    # 直接跳过，不重复建任务。
    round_id = new_id("pround")
    claimed = conn.execute(
        text("INSERT INTO periodic_rounds (round_id, work_id, round_no, slot_at, "
             "  status, task_ids, note, generated_by) "
             "VALUES (:r, :w, :n, :s, 'generated', '[]'::jsonb, :note, :by) "
             "ON CONFLICT (work_id, slot_at) DO NOTHING RETURNING round_id"),
        {"r": round_id, "w": w.work_id, "n": round_no, "s": latest,
         "note": ("离线恢复：跳过 %d 个较早到期槽，只处理最新一槽" % missed) if missed else None,
         "by": principal.actor_id},
    ).scalar()
    if claimed is None:
        item.update(skipped="该时间槽已有人生成过")
        return item

    # 成员资格：与发布同一套「实际参与人」口径，先补再落分工。
    participants = _collect_task_participants(
        conn,
        [{"assigned_actor_id": t.get("responsible_actor_id"),
          "reviewer_actor_id": t.get("reviewer_actor_id"),
          "workstation_id": t.get("workstation_id")} for t in roster])
    rejected = _grant_project_memberships(conn, org, w.project_id, participants,
                                          principal.actor_id)
    if rejected:
        conn.execute(text("DELETE FROM periodic_rounds WHERE round_id = :r"),
                     {"r": round_id})
        note = "本轮未生成：这些身份不是本企业有效身份 —— " + "、".join(rejected)
        item.update(error=note)
        return item

    # 落任务：先全部任务行，再清单/分工/依赖（依赖可能指向本组新任务）。
    ref_to_task: dict[str, str] = {}
    base_pos = conn.execute(
        text("SELECT MAX(position) FROM tasks WHERE milestone_id = :m"),
        {"m": w.milestone_id},
    ).scalar()
    base_pos = (float(base_pos) + 1.0) if base_pos is not None else 0.0
    for i, spec_t in enumerate(roster):
        tid = new_id("task")
        ref_to_task[spec_t["client_ref"]] = tid
        conn.execute(
            text(
                "INSERT INTO tasks (task_id, organization_id, milestone_id, title, "
                "  objective, context, requirements, inputs, acceptance, workstation_id, "
                "  assigned_actor_id, position, planned_end_date, goal_type) "
                "VALUES (:tid, :oid, :mid, :title, :obj, :ctx, CAST(:req AS jsonb), "
                "  CAST(:inp AS jsonb), CAST(:acc AS jsonb), :ws, :assignee, :pos, :pe, :goal_type)"
            ),
            {"tid": tid, "oid": org, "mid": w.milestone_id,
             "title": spec_t["title"], "obj": spec_t.get("objective"),
             "ctx": spec_t.get("context"),
             "req": canonical_json(spec_t.get("requirements") or []),
             "inp": canonical_json(spec_t.get("inputs") or []),
             "acc": canonical_json(spec_t.get("acceptance") or []),
             "ws": spec_t.get("workstation_id"),
             "assignee": spec_t.get("responsible_actor_id"),
             "pos": base_pos + i,
             "pe": spec_t.get("planned_end_date") or planned_end,
             "goal_type": spec_t.get("goal_type")},
        )
        from . import capabilities as _caps
        _caps.freeze_task_inputs(conn, principal, tid, spec_t.get("inputs") or [])
        for pos_i, ck in enumerate(spec_t.get("checklist") or []):
            if isinstance(ck, dict):
                body = (ck.get("body") or "").strip()
                details = (ck.get("details") or "").strip() or None
            else:
                body = "" if ck is None else str(ck)
                details = None
            conn.execute(
                text("INSERT INTO checklist_items (checklist_id, task_id, body, details, position) "
                     "VALUES (:c, :t, :b, :d, :p)"),
                {"c": new_id("chk"), "t": tid, "b": body, "d": details, "p": pos_i},
            )
        from . import knowledge as _kn
        _kn.ensure_knowledge_checklist(conn, tid)
        for role, actor in (("responsible", spec_t.get("responsible_actor_id")),
                            ("reviewer", spec_t.get("reviewer_actor_id"))):
            if not actor:
                continue
            _require_assignable_actor(conn, org, actor, w.project_id)
            conn.execute(
                text("INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
                     "SELECT :tid, :aid, :role, :g WHERE NOT EXISTS ("
                     "  SELECT 1 FROM task_assignments WHERE task_id = :tid "
                     "    AND actor_id = :aid AND role = :role AND revoked_at IS NULL)"),
                {"tid": tid, "aid": actor, "role": role, "g": principal.actor_id},
            )
            # ★ 派单要真的通知到人（2026-12-03 评审核出，实测成立）。
            #   原来只写 task_assignments，全文没有 inbox 事件 ——
            #   而收件箱读的是 inbox_items，不是从 task_assignments 重建。
            #   于是周期生成的任务，执行人和审核人都收不到任何提醒，
            #   必须在列表里自己翻才能发现。这与手工派工的行为不一致。
            from . import inbox as _inbox
            _inbox.emit_task_assigned(
                conn, principal,
                task=conn.execute(
                    text("SELECT task_id, organization_id, milestone_id, title "
                         "FROM tasks WHERE task_id = :t"), {"t": tid},
                ).one(),
                recipient_actor_id=actor, project_id=w.project_id, role=role)
    for t in roster:
        tid = ref_to_task[t["client_ref"]]
        for d in (t.get("depends_on") or []):
            conn.execute(
                text("INSERT INTO task_dependencies (task_id, depends_on) "
                     "VALUES (:t, :d) ON CONFLICT DO NOTHING"),
                {"t": tid, "d": ref_to_task[d]},
            )
    created_ids = [ref_to_task[t["client_ref"]] for t in roster]
    conn.execute(
        text("UPDATE periodic_rounds SET task_ids = CAST(:ids AS jsonb) WHERE round_id = :r"),
        {"ids": canonical_json(created_ids), "r": round_id},
    )
    conn.execute(
        text("UPDATE periodic_works SET cursor_slot = :s, updated_at = now() WHERE work_id = :w"),
        {"s": latest, "w": w.work_id},
    )
    # 一条项目日志（不写审计：生成是常态动作，写审计会把表淹没）
    try:
        plog.append_system(conn, org, w.project_id, "status",
                           ("周期工作「%s」第 %d 轮已生成，槽 %s，%d 条任务。"
                            % (w.name, round_no, latest.strftime("%Y-%m-%d %H:%M UTC"),
                               len(created_ids)))[:200],
                           principal.actor_id, task_id=created_ids[0] if created_ids else None)
    except Exception:
        pass   # 日志失败不影响已生成的任务，不把整轮回滚
    item.update(generated=True, round_no=round_no, round_id=round_id,
                slot_at=latest.isoformat(), task_ids=created_ids,
                missed_slots=missed)
    return item


def set_state(conn: Any, principal: Principal, work_id: str, state: str) -> dict:
    """暂停 / 恢复 / 终止。三种语义严格区分。

    · pause  ：不再生成新轮，在途任务照常流转（可以继续做完）
    · resume ：从**未来**规则开始，不补暂停期间（补发积压是制造混乱）
    · stop   ：不再启动，已在途的也不管，规则本身留着可查

    恢复为什么从未来开始：暂停期间漏掉的轮次如果一次性补出来，
    等于给执行人丢一堆过期任务，没人能分清哪个是真要做的。
    """
    from . import project_log as plog
    if state not in (STATE_ACTIVE, STATE_PAUSED, STATE_STOPPED):
        raise CubeError("INVALID_ARGUMENT", "state 只能是 active / paused / stopped。")
    row = conn.execute(
        text("SELECT project_id, state, rule, cursor_slot FROM periodic_works WHERE work_id = :w"),
        {"w": work_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "周期规则不存在。")
    _require_project_owner(conn, principal, row.project_id)
    if row.state == STATE_STOPPED and state != STATE_STOPPED:
        raise CubeError("INVALID_ARGUMENT",
                        "已终止的周期规则不能恢复。要重开请新建一条规则"
                        "（终止是终态，历史轮次留着可查）。")
    if row.state == state:
        return {"work_id": work_id, "state": state, "changed": False}
    updates: dict[str, Any] = {"w": work_id, "s": state}
    sql = "UPDATE periodic_works SET state = :s, updated_at = now()"
    if state == STATE_ACTIVE and row.state == STATE_PAUSED:
        # 恢复：把游标推到「现在」，这样暂停期间的槽全部跳过
        now_utc = dt.datetime.now(dt.timezone.utc)
        sql += ", cursor_slot = :c"
        updates["c"] = now_utc
    sql += " WHERE work_id = :w"
    conn.execute(text(sql), updates)
    audit(conn, principal, "set_periodic_state", work_id,
          {"from": row.state, "to": state})
    try:
        plog.append_system(conn, principal.organization_id, row.project_id, "status",
                           ("周期工作状态 %s → %s" % (row.state, state))[:200],
                           principal.actor_id)
    except Exception:
        pass
    return {"work_id": work_id, "state": state, "changed": True,
            "previous": row.state}


def list_works(conn: Any, principal: Principal, project_id: str) -> dict:
    """列某项目的周期规则与最近一轮。只读。"""
    from .auth import can_view_project
    if not can_view_project(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，或在该项目没有分工。")
    rows = conn.execute(
        text(
            "SELECT w.work_id, w.stable_key, w.name, w.rule, w.state, w.cursor_slot, "
            "  w.first_slot_at, w.ends_at, w.round_due_hours, "
            "  (SELECT COUNT(*) FROM periodic_rounds r WHERE r.work_id = w.work_id "
            "    AND (r.task_ids)::text <> '[]') AS rounds, "
            "  (SELECT MAX(r.slot_at) FROM periodic_rounds r WHERE r.work_id = w.work_id) AS last_slot "
            "FROM periodic_works w WHERE w.project_id = :p AND w.organization_id = :o "
            "ORDER BY w.created_at"
        ),
        {"p": project_id, "o": principal.organization_id},
    ).all()
    out = []
    for r in rows:
        rule = r.rule if isinstance(r.rule, dict) else {}
        nxt = None
        try:
            base = r.cursor_slot or (r.first_slot_at - dt.timedelta(seconds=1))
            nxt = _slot_after(rule, base).isoformat()
        except Exception:
            nxt = None
        out.append({"work_id": r.work_id, "stable_key": r.stable_key, "name": r.name,
                    "state": r.state, "rule": rule, "rounds": int(r.rounds or 0),
                    "last_slot": r.last_slot.isoformat() if r.last_slot else None,
                    "next_slot": nxt,
                    "ends_at": r.ends_at.isoformat() if r.ends_at else None})
    return {"ok": True, "project_id": project_id, "works": out}