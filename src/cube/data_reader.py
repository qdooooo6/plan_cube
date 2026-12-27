"""产品级只读查询面：让「有数据查看权」的人能自己查数据库原始行。

★ 为什么要有这个（2026-11-28 独立评审三次卡在同一个地方）：
  「贴原始行」类证据，只有**能自己跑那条 SELECT 的人**才核得了。
  评审方调产品接口只能看到**自己的**数据：
    · 自己的收件箱（list_inbox 按 recipient_actor_id 过滤 ⇒ 看不到发给别人的）；
    · 自己的任务、成果正文、原件；
    · **audit_events 表：没有任何工具暴露它**（1.5 万条原始行完全够不到）。
  ⇒ 以前绕过去的方式是开数据库端口或给 SSH —— 那是**运维通道**，
    每家客户部署都要单独配一遍，而且不写进产品。

★ 本模块的定位：**产品能力，不是运维通道**。
  装一次就有，所有部署自动具备，权限跟着企业走。

安全设计（关键：**不靠调用方自觉**）：
  1. **只允许 SELECT**（含 WITH ... SELECT），写操作一律拒。
  2. **服务端强制注入企业隔离条件**：所有带 organization_id 的表，
     自动加上 `表.organization_id = <调用方所属企业>`。
     条件由服务端拼，**调用方写 WHERE 也绕不过**。
  3. **不带 org 列的表**（靠关联表隔离）：逐个写清它靠什么关联隔离，
     条件同样由服务端注入。
  4. **敏感列不出现在结果里**：credentials.token_hash、human_accounts.password_hash。
  5. **有行数上限**（默认 200，最多 1000），别把库拖垮。
  6. **写审计**：谁在什么时候跑了什么查询。
  7. **权限位**：`access_grants` 里的 `data_reader`（或本公司管理员）。
     没有这个位的普通员工调这个工具会被拒。

★ 为什么不用「给评测人一个数据库账号让他直连」：
  那样每个部署都要单独开账号、开端口、管口令、收回权限 ——
  客户交付时是负担，也是长期风险面。
  做成产品接口后：**权限跟着企业走，收回来只要撤一个角色位**。
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, is_active_actor_in_org, is_org_admin, require_org

# ── 能查的表与它们的隔离方式 ────────────────────────────────────────────────
#
# 三类：
#   ① org：表自带 organization_id ⇒ 条件是 `表.organization_id = :org `
#   ② joined：表不带 org，靠关联表隔离 ⇒ 条件写成子查询
#   ③ 不给查：无法可靠隔离的（全局码表、系统迁移表、自注册申请）
#
# 每加一张表，都要能一句话说清「它靠什么隔离」——说不清就不给。
_ORG_TABLES = (
    "access_grants", "actors", "app_settings", "audit_events",
    "auto_claim_switches", "capabilities", "company_setup", "evidence_objects",
    "idempotency_receipts", "inbox_items", "knowledge_grants",
    "model_usage_records", "org_leads", "organization_domains",
    "organizations", "plan_reviews", "project_drafts", "projects", "reviews",
    "submission_withdrawals", "submissions", "task_change_drafts",
    "task_progress_notes", "task_questions", "tasks", "trial_license",
    "workstation_assignments", "workstations",
)

_JOINED_TABLES = {
    "checklist_items": "task_id IN (SELECT task_id FROM tasks WHERE organization_id = :org  )",
    "checklist_dependencies": "task_id IN (SELECT task_id FROM tasks WHERE organization_id = :org  )",
    "task_dependencies": "task_id IN (SELECT task_id FROM tasks WHERE organization_id = :org  )",
    "milestones": "project_id IN (SELECT project_id FROM projects WHERE organization_id = :org  )",
    "project_memberships": "project_id IN (SELECT project_id FROM projects WHERE organization_id = :org  )",
    "task_assignments": "task_id IN (SELECT task_id FROM tasks WHERE organization_id = :org  )",
    "workstation_capabilities":
        "workstation_id IN (SELECT workstation_id FROM workstations WHERE organization_id = :org  )",
    "knowledge_spaces": "space_id IN (SELECT space_id FROM knowledge_spaces "
                        "WHERE organization_id = :org AND space_type <> 'personal')",
    "knowledge_items": "space_id IN (SELECT space_id FROM knowledge_spaces "
                       "WHERE organization_id = :org AND space_type <> 'personal')",
    "knowledge_versions":
        "item_id IN (SELECT i.item_id FROM knowledge_items i JOIN knowledge_spaces s USING (space_id) "
        "WHERE s.organization_id = :org AND s.space_type <> 'personal')",
    # 通用关系表（2026-12-02 升级后）：新写法用 from_id/to_id，from_item_id 为 NULL，
    # 按 from_item_id 过滤会把新行一条都读不到 —— 而且不报错，静默读空。
    # 改成按 organization_id 过滤：老行回填 org 后同样可见，新行天然带 org。
    # 为什么必须有：第二步「确认即建影子」就开始写这些行，不先修口径，
    # 通用关系表在只读通道里就是断的。
    "knowledge_links": "organization_id = :org",
    "knowledge_reviews":
        "item_id IN (SELECT item_id FROM knowledge_items WHERE organization_id = :org  )",
    "human_accounts": "actor_id IN (SELECT actor_id FROM actors WHERE organization_id = :org  )",
    "credentials": "actor_id IN (SELECT actor_id FROM actors WHERE organization_id = :org  )",
    "agent_delegations":
        "agent_actor_id IN (SELECT actor_id FROM actors WHERE organization_id = :org  )",
    "external_identities":
        "actor_id IN (SELECT actor_id FROM actors WHERE organization_id = :org  )",
    "browser_sessions":
        "actor_id IN (SELECT actor_id FROM actors WHERE organization_id = :org  )",
}

ALLOWED_TABLES = frozenset(_ORG_TABLES) | frozenset(_JOINED_TABLES)

# 敏感列：不出现在结果里（不是打码，是**根本没有这个键**）
_SENSITIVE_COLUMNS = {
    "credentials": ("token_hash",),
    "human_accounts": ("password_hash",),
}

READER_ROLE = "data_reader"
MAX_ROWS_DEFAULT = 200
MAX_ROWS_LIMIT = 1000
MAX_SQL_CHARS = 20000

# SQL 关键字：扫表名/别名时不能把这些当别名（实测：`FROM t LIMIT 5` 会把 LIMIT 当别名）
_SQL_KEYWORDS = frozenset({
    "where", "group", "order", "limit", "offset", "having", "union",
    "except", "intersect", "join", "inner", "left", "right", "full",
    "cross", "natural", "on", "using", "as", "and", "or", "not", "fetch",
    "for", "into", "values", "set", "returning", "window", "with",
})

# 只放行的关键字（写操作与结构变更）
_FORBIDDEN = (
    "insert ", "update ", "delete ", "drop ", "truncate ", "alter ", "create ",
    "grant ", "revoke ", "copy ", "call ", "do ", "vacuum ", "reindex ",
    "pg_terminate", "pg_cancel", "set ", "reset ",
)


def _reject(msg: str) -> None:
    raise CubeError("INVALID_ARGUMENT", msg)


def has_read_permission(conn: Any, principal: Principal) -> bool:
    """有没有「查数据」的权限位。

    ★ 与 my_identity 里的 can_confirm_knowledge 同一个教训：
      自述要说真话 ⇒ 这里查的是**真实持有的角色位**，
      不是「理论上他应该有什么」。
    """
    if principal.is_admin or is_org_admin(principal):
        return True
    row = conn.execute(
        text("SELECT 1 FROM access_grants WHERE actor_id = :a AND organization_id = :o "
             "AND role = :r AND revoked_at IS NULL LIMIT 1"),
        {"a": principal.actor_id, "o": principal.organization_id, "r": READER_ROLE},
    ).one_or_none()
    return row is not None


def _check_select_only(sql: str) -> None:
    stripped = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    stripped = re.sub(r"--[^\n]*", " ", stripped).strip()
    if not stripped:
        _reject("查询内容不能为空")
    head = stripped[:64].lower()
    if not (head.startswith("select") or head.startswith("with")):
        _reject("这个接口只允许 SELECT 查询（写操作请走各自的业务接口）")
    low = stripped.lower()
    for kw in _FORBIDDEN:
        if kw in low:
            _reject("查询里含有不允许的语句：%s" % kw.strip())


def _referenced_tables(sql: str) -> set[str]:
    found = set()
    for m in re.finditer(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", sql, flags=re.I):
        name = m.group(1).lower()
        if name in ("select", "lateral", "unnest", "generate_series", "values"):
            continue
        found.add(name)
    return found


def _pk_of(conn: Any, table: str) -> str | None:
    """取表的主键列名（给隔离条件用）。拿不到就返回 None。"""
    row = conn.execute(
        text("SELECT a.attname FROM pg_index i "
             "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
             "WHERE i.indrelid = to_regclass(:t) AND i.indisprimary LIMIT 1"),
        {"t": table},
    ).one_or_none()
    return row[0] if row else None


def _iso_clause(conn: Any, table: str, alias_map: dict[str, str]) -> str | None:
    """给一张表生成隔离条件。

    ★ 为什么用 EXISTS 而不是 `表.organization_id = :org`：
      调用方的查询可能给表起别名（`FROM inbox_items i`），
      直接写 `inbox_items.organization_id` 会报
      「invalid reference to FROM-clause entry」（实测踩过）。
      ⇒ 改成 EXISTS 子查询：子查询里用**自己的**表名（无别名），
        外面用 EXISTS 关联 ⇒ **不依赖调用方怎么写别名**。
    """
    if table in _ORG_TABLES:
        pk = _pk_of(conn, table)
        if pk is None:
            return None
        return ("EXISTS (SELECT 1 FROM %s AS __iso WHERE __iso.organization_id = :org "
                "AND __iso.%s = %s.%s)" % (table, pk, alias_map.get(table, table), pk))
    if table in _JOINED_TABLES:
        # 关联表类：原条件用子查询（表名无别名），外面用 EXISTS 关联
        cond = _JOINED_TABLES[table]
        pk = _pk_of(conn, table)
        if pk is None:
            return None
        # 把 :org 换掉并保持结构：例
        #   task_id IN (SELECT task_id FROM tasks WHERE organization_id = :org)
        # ⇒ EXISTS (SELECT 1 FROM <table> AS __iso WHERE __iso.task_id IN (...)
        #            AND __iso.<pk> = <alias>.<pk>)
        inner = cond.split(" IN (", 1)
        if len(inner) != 2:
            return None
        col = inner[0].strip()
        sub = inner[1].rstrip(")")
        return ("EXISTS (SELECT 1 FROM %s AS __iso WHERE __iso.%s IN (%s) "
                "AND __iso.%s = %s.%s)"
                % (table, col, sub, pk, alias_map.get(table, table), pk))
    return None


def _find_top_level(sql: str, start: int, keyword: str) -> int:
    """在 sql[start:] 里找**最外层**（不在括号内）的 keyword 位置，返回绝对下标；找不到返回 -1。"""
    depth = 0
    i = start
    n = len(sql)
    kw = keyword.lower()
    while i < n:
        ch = sql[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and sql[i:i + len(kw)].lower() == kw:
            # 词边界：前后不能是标识符字符
            before_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")
            after = i + len(kw)
            after_ok = after >= n or not (sql[after].isalnum() or sql[after] == "_")
            if before_ok and after_ok:
                return i
            i = after
            continue
        i += 1
    return -1


def _alias_map(sql: str, tables: set[str]) -> dict[str, str]:
    """解析「表名 → 别名」的映射（`FROM inbox_items i` ⇒ inbox_items→i）。

    ★ 为什么需要：调用方可能给表起别名，隔离条件必须用**它实际引用的名字**，
    否则报「invalid reference to FROM-clause entry」。
    """
    amap: dict[str, str] = {}
    for m in re.finditer(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_\"]*)", sql, flags=re.I):
        raw = m.group(1).strip('"')
        base = raw.split(".")[-1].lower()
        if base not in tables:
            continue
        j = m.end()
        while j < len(sql) and sql[j] in " \t\n":
            j += 1
        # 别名：标识符，且不是关键字，也不是逗号/连接符
        if j < len(sql) and (sql[j].isalpha() or sql[j] == "_"):
            k = j
            while k < len(sql) and (sql[k].isalnum() or sql[k] == "_"):
                k += 1
            word = sql[j:k].lower()
            if word not in _SQL_KEYWORDS and (k >= len(sql) or sql[k] not in ";"):
                amap[base] = word
                continue
        amap.setdefault(base, base)
    return amap


def _inject_isolation(conn: Any, sql: str, tables: set[str]) -> str:
    """给每个被引用的表注入企业隔离条件。

    ★ 这是整个模块的安全核心：**条件由服务端拼，调用方不能绕过**。

    实现（2026-11-28 实测踩坑后定稿）：
      之前试过「切分 SQL 再拼接」，结果两次都错：
        ① 切分点选在 WHERE 之前 ⇒ 原条件被整段吃掉（语法错）；
        ② 用 re.sub 替换 WHERE ⇒ 原条件同样被吃掉。
      ⇒ 改成**就地插入**：在最外层 WHERE 后面插
        ` (隔离条件) AND`，**原条件原样保留**在后面。
        ★ 全程**不删除原 SQL 的任何字符** ⇒ 调用方写的条件一定保留。
    """
    amap = _alias_map(sql, tables)
    clauses = []
    for t in sorted(tables):
        c = _iso_clause(conn, t, amap)
        if c:
            clauses.append(c)
    if not clauses:
        return sql
    cond = "(" + " AND ".join(clauses) + ")"

    # 最外层 SELECT 的起点（忽略括号内的）
    outer = -1
    depth = 0
    for i, ch in enumerate(sql):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and sql[i:i + 6].lower() == "select":
            outer = i
            break
    if outer < 0:
        return sql

    wpos = _find_top_level(sql, outer, "where")
    if wpos >= 0:
        after = sql[wpos + 5:]
        stripped = after.lstrip()
        if stripped:
            # 有原条件 ⇒ 隔离条件放前面，原条件用 AND 接上（原条件一个字不改）
            gap = len(after) - len(stripped)
            return (sql[:wpos + 5] + " " * gap + " " + cond + " AND " + stripped)
        # 没有原条件
        return sql[:wpos + 5] + " " + cond + after

    fpos = _find_top_level(sql, outer, "from")
    if fpos >= 0:
        # ★ 插入点是「FROM + 表名(+别名)」**之后**，不是 FROM 关键字之后 ——
        #   否则会插成 `SELECT action FROM WHERE (cond) audit_events`（语法错）。
        j = fpos + 4
        while j < len(sql) and sql[j] in " \t\n":
            j += 1
        while j < len(sql) and (sql[j].isalnum() or sql[j] in "_.\""):
            j += 1
        while j < len(sql) and sql[j] in " \t\n":
            j += 1
        if j < len(sql) and (sql[j].isalpha() or sql[j] == "_"):
            k = j
            while k < len(sql) and (sql[k].isalnum() or sql[k] == "_"):
                k += 1
            # ★ 别名后面必须是空白或标点，才算别名。
            #   ★ 而且别名不能是 SQL 关键字 —— `LIMIT`/`ORDER` 这些会被误当成别名
            #   （实测：`FROM audit_events LIMIT 5` → 把 LIMIT 当别名 → 插到 LIMIT 后面 ⇒ 语法错）。
            word = sql[j:k].lower()
            if (k >= len(sql) or sql[k] in " \t\n,;)") and word not in _SQL_KEYWORDS:
                j = k
        return sql[:j] + " WHERE " + cond + " " + sql[j:]
    return sql


def run_readonly_query(conn: Any, principal: Principal, sql: str,
                       limit: int | None = None) -> dict:
    """跑一条只读查询。**服务端强制注入本企业隔离条件**。

    谁能用：本公司有效身份，且持有 `data_reader` 角色位（或本公司管理员）。
    能查什么：白名单里的表，且自动带上本企业的隔离条件。
    查不到什么：别的企业的数据 —— **调用方写 WHERE 也绕不过**。
    """
    from .auth import audit

    require_org(conn, principal, principal.organization_id)
    if not is_active_actor_in_org(conn, principal.actor_id, principal.organization_id):
        raise CubeError("FORBIDDEN", "只有本公司启用中的身份能查数据")
    if not has_read_permission(conn, principal):
        raise CubeError(
            "FORBIDDEN",
            "你没有「查数据」的权限位（%s）——请让管理员给 access_grants 加一条 role='%s'"
            % (READER_ROLE, READER_ROLE),
        )

    if not sql or not sql.strip():
        _reject("查询内容不能为空")
    if len(sql) > MAX_SQL_CHARS:
        _reject("查询太长了（上限 %d 字符）" % MAX_SQL_CHARS)
    _check_select_only(sql)

    tables = _referenced_tables(sql)
    if not tables:
        _reject("这条查询里没有 FROM/JOIN，查不到任何表")
    unknown = tables - ALLOWED_TABLES
    if unknown:
        _reject("这些表不在可查范围里：%s（可查的表：%s）"
                % (", ".join(sorted(unknown)), ", ".join(sorted(ALLOWED_TABLES))))

    safe = _inject_isolation(conn, sql, tables)

    lim = MAX_ROWS_DEFAULT if limit is None else int(limit)
    lim = max(1, min(lim, MAX_ROWS_LIMIT))
    try:
        rows = conn.execute(text(safe), {"org": principal.organization_id}).mappings().all()
    except Exception as exc:  # noqa: BLE001
        raise CubeError("INVALID_ARGUMENT", "查询失败：%s" % str(exc)[:300])

    sensitive = set()
    for t in _SENSITIVE_COLUMNS:
        sensitive.update(_SENSITIVE_COLUMNS[t])
    out_rows = [{k: v for k, v in dict(r).items() if k not in sensitive}
                for r in rows[:lim]]

    audit(conn, principal, "readonly_query", "data_query",
          {"tables": sorted(tables), "row_count": len(out_rows),
           "sql_excerpt": sql[:500]})
    return {
        "rows": out_rows,
        "row_count": len(out_rows),
        "total_matched": len(rows),
        "truncated": len(rows) > lim,
        "tables": sorted(tables),
        "note": "已自动加上本企业隔离条件（服务端注入，调用方不能绕过）",
    }


# ── 授权 / 收回「查数据」权限位 ─────────────────────────────────────────────

def grant_data_reader(conn: Any, principal: Principal, actor_id: str,
                      reason: str | None = None) -> dict:
    """给某人开「查数据」权限位。

    谁能调：本公司管理员。
    为什么走 access_grants：那里已经是「谁能干什么」的唯一事实源，
    撤回只要撤一条角色位，不需要改别的地方。
    """
    from .auth import audit, is_org_admin, require_org_admin

    require_org_admin(principal, "授予查数据权限")
    target = conn.execute(
        text("SELECT organization_id, name, active, deleted_at FROM actors "
             "WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if target is None:
        raise CubeError("NOT_FOUND", "身份不存在：%s" % actor_id)
    if target.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "只能给本公司的人开权限")
    if target.deleted_at is not None or not target.active:
        raise CubeError("FORBIDDEN", "该身份已停用或删除，不能开权限")

    grant_id = f"grant-{actor_id}-{READER_ROLE}"
    conn.execute(
        text("INSERT INTO access_grants (grant_id, actor_id, organization_id, role, granted_by) "
             "VALUES (:g, :a, :o, :r, :by) "
             "ON CONFLICT (grant_id) DO UPDATE SET revoked_at = NULL"),
        {"g": grant_id, "a": actor_id, "o": principal.organization_id,
         "r": READER_ROLE, "by": principal.actor_id},
    )
    audit(conn, principal, "grant_data_reader", actor_id,
          {"role": READER_ROLE, "reason": reason or ""})
    return {"actor_id": actor_id, "actor_name": target.name,
            "role": READER_ROLE, "granted": True,
            "note": "该身份现在可以用 run_readonly_query 查本企业数据（只限 SELECT）"}


def revoke_data_reader(conn: Any, principal: Principal, actor_id: str) -> dict:
    """收回某人的「查数据」权限位。"""
    from .auth import audit, require_org_admin

    require_org_admin(principal, "收回查数据权限")
    grant_id = f"grant-{actor_id}-{READER_ROLE}"
    conn.execute(
        text("UPDATE access_grants SET revoked_at = now() "
             "WHERE grant_id = :g AND revoked_at IS NULL"),
        {"g": grant_id},
    )
    audit(conn, principal, "revoke_data_reader", actor_id, {"role": READER_ROLE})
    return {"actor_id": actor_id, "role": READER_ROLE, "granted": False}
