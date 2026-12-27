"""N2 要求变更 与 N3 回执查询（执行计划 v1.3 §10.12.4 / §10.12.5）。

N2 只重审**受影响任务**的要求：按 requirements_version 串行化，
两个变更抢同一基线只能先应用一份；旧要求的成果不能通过新要求的验收。
N3 让超时先查回执再按原编号接着干；查不到只说明"没查到已完成记录"。
"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any

from sqlalchemy import text

from . import capabilities
from .auth import CubeError, Principal, audit, new_id
from .planning import (
    CHANGE_PATCH_FIELDS,
    _lock_source,
    _require_project_manager,
    _require_reviewer_valid,
    assert_draft_state,
    canonical_json,
    change_snapshot,
    content_hash,
    request_fingerprint,
    item_id,
    item_text,
    task_change_new_payload,
    draft_plan_overview,
)


# ============================================================ P1-1 §28：重大变更重授权
#
# 冻结计划 §28（2026-11-13）：不改变老板已授权「目标／人员分工／资源投入／
# 预计结束日期」的普通任务调整，走现有独立变更审核；改变这四类中任意一类，
# 必须**另外**取得老板（项目授权方）一次版本绑定的重新确认，独立审核不能替代。
# 「不得用规则本身代替后端强制检查」→ 维度由服务端从载荷自动判定，**不接受
# 调用方自报「这是普通变更」**：只改 requirements / acceptance / checklist
# 则仍属普通调整，改 objective / 指派 / inputs / 项目日期
# 则自动升级为重大变更。历史在途变更的 payload 里没有这几个键，天然兼容。
#
# ★ 2026-11-28 更正一处：原来这里写着「dependency_task_ids 仍属普通调整」，
#   与 planning.CHANGE_PATCH_FIELDS 的白名单（当时把它排除了）**自相矛盾**，
#   而且产品代码整条路径都写好了却被白名单挡成死代码 ⇒
#   「既有任务依赖本批新增任务」这个 B 组核心场景实际不可用。
#   ⇒ 现在两边统一为：dependency_task_ids **只允许指向本批新增任务**
#     （那属于新增任务功能，不是改既有顺序）；
#     指向已发布的既有任务一律拒（顺序是发布时定稿的，不是可调项）。
#
# **new_tasks 口径（总控 #6869063026 / #6886604196 裁决，#6887892018 A 最终定稿）**：
# 判的是「是否**实际改变**已授权边界」，**不是「边界字段是否非空」**。
#   · 在可信已批准版本的目标／人员角色及分工／资源／项目日期边界内，
#     新增一个保留完整任务合同（必须写明执行人、独立审核人等）的普通步骤
#     → 独立审核通过即可应用，并真实创建任务；
#   · 引入未授权的人／工位／审核职责、改变分工／资源／目标／期限，
#     或无法从可信已批准版本证明边界 → 老板重授权。
#   · 不得拿当前项目成员、已有组织权限或任一历史任务当授权证明；
#     不信任调用方自报；无可复用事实则保守重授权。
# 「可信已批准版本」= 项目发布所依据的草案（projects.source_draft_id），
# 且必须已发布、两道门绑定当前版本、该版本有独立评审 accept。
# title 是必填项，绝不当成 goal 维度（否则又退化成「一律重授权」）。
MAJOR_DIMENSIONS = ("goal", "people", "resource", "date")

_MAJOR_PATCH_KEYS = {
    "objective": "goal",
    "title": "goal",
    "context": "goal",
    "responsible_actor_id": "people",
    "workstation_id": "people",
    "reviewer_actor_id": "people",
    "inputs": "resource",
}
# new_tasks 里与已授权边界有关的字段（与 items 的 patch 判定分开）。
_NEW_TASK_PEOPLE_KEYS = ("responsible_actor_id", "workstation_id", "reviewer_actor_id")
_MAJOR_LABELS = {"goal": "目标", "people": "人员分工",
                 "resource": "资源投入", "date": "预计结束日期"}


def resource_key(item: Any) -> str:
    """把一个 inputs 元素压成**可比对的稳定键**。

    为什么要这个（2026-12-02 实测）：inputs 原先是纯字符串，收集侧与比对侧
    都用 `str(item)`。套用模板后写进来的是**对象**（带 stable_key），
    `str({"kind":"capability","stable_key":"cap.pricing.method",...})` 会得到一个
    带引号带大括号的乱码串 —— 两侧对同一份数据算出同一个乱码，表面上「一致」，
    但只要多一个字段（比如套用后补上了 id）就立刻判成「资源重大变更」，
    逼老板重新授权。这是误判，不是真变更。

    取值优先级（都在与「哪些能力被引用」这个语义直接相关的层面上）：
      1. stable_key —— 跨企业一致的语义键，最稳；
      2. item_id()   —— 元素自带的编号（id / code / ref）；
      3. item_text() —— 元素的文字内容；
      4. title / name —— 对象上常见的名字字段；
      5. str(item)   —— 兜底，保证任何形态都有键，不会退化成空串。

    **两侧必须调同一个函数**（收集侧 _approved_boundary 与比对侧
    detect_major_dimensions）。只改一侧会让所有资源都判成新增或都判成消失。
    """
    if isinstance(item, dict):
        for key in ("stable_key", "item_key"):
            v = item.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        ident = item_id(item)
        if ident:
            return ident
        text = item_text(item)
        if text.strip():
            return text.strip()
        for key in ("title", "name"):
            v = item.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    text = item_text(item)
    if text.strip():
        return text.strip()
    return str(item)


def _approved_boundary(conn: Any, project_id: str) -> dict | None:
    """取回**可信已批准版本**里已授权的人员角色/工位/资源/日期边界。

    可信 = 项目发布所依据的那份草案，且：status=published、confirmed_at 非空、
    立项授权与分工确认都绑定在草案当前版本、该版本有独立评审 accept。
    任何一项不成立（含历史项目没有 source_draft_id）→ 返回 None，
    由 detect_major_dimensions 走**保守重授权**，不回写旧数据。

    明确不拿当前项目成员、已有组织权限、或任一历史任务当授权证明
    （总控 #6887892018 A 禁止）：那些是权限事实，不是「老板批准过什么」。
    """
    row = conn.execute(
        text("SELECT d.draft_id, d.version, d.payload, d.status, d.confirmed_at, "
             "d.project_authorized_version, d.assignment_confirmed_version, "
             "p.expected_end_date AS project_expected_end_date "
             "FROM projects p "
             "JOIN project_drafts d ON d.draft_id = p.source_draft_id "
             "WHERE p.project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if row is None or row.status != "published" or row.confirmed_at is None:
        return None
    if int(row.project_authorized_version or -1) != int(row.version):
        return None
    if int(row.assignment_confirmed_version or -1) != int(row.version):
        return None
    accepted = conn.execute(
        text("SELECT 1 FROM plan_reviews WHERE source_type='project_draft' "
             "AND source_id=:d AND source_version=:v AND decision='accept' LIMIT 1"),
        {"d": row.draft_id, "v": row.version},
    ).one_or_none()
    if accepted is None:
        return None

    payload = row.payload or {}
    # A 三项第三轮：人员按**角色分桶**，供角色互换/再分工判据。
    responsible: set[str] = set()
    reviewer: set[str] = set()
    workstation: set[str] = set()
    resources: set[str] = set()
    for milestone in payload.get("milestones") or []:
        for task in milestone.get("tasks") or []:
            for key, bucket in (
                ("assigned_actor_id", responsible),
                ("responsible_actor_id", responsible),
                ("reviewer_actor_id", reviewer),
                ("workstation_id", workstation),
            ):
                value = task.get(key)
                if value:
                    bucket.add(str(value))
            for item in task.get("inputs") or []:
                resources.add(resource_key(item))
    # 已批准任务的真实 task_id（new_tasks 的 scope_ref 校验用：新任务须关联到其中一条）。
    task_rows = conn.execute(
        text("SELECT t.task_id FROM tasks t "
             "JOIN milestones m ON m.milestone_id = t.milestone_id "
             "WHERE m.project_id = :p"),
        {"p": project_id},
    ).all()
    task_ids = sorted({r.task_id for r in task_rows})
    return {
        "source_draft_id": row.draft_id,
        "source_version": int(row.version),
        # A 项 GAP1：角色分桶。
        "responsible": sorted(responsible),
        "reviewer": sorted(reviewer),
        "workstation": sorted(workstation),
        # 向后兼容：合并集合仍保留。
        "people": sorted(responsible | reviewer | workstation),
        "resources": sorted(resources),
        # A 项 GAP3：已批准任务集合。
        "task_ids": task_ids,
        # A 项 GAP2：取项目「当前有效」预计结束日期（projects 表），
        # 而非原草案 payload 的值——避免「延期后改回原草案日期」被误判非变更。
        "expected_end_date": (str(row.project_expected_end_date)
                              if row.project_expected_end_date is not None else None),
    }


def detect_major_dimensions(payload: dict) -> list[str]:
    """服务端判定重大维度：比较**实际内容与已授权边界**，调用方不能自报。

    - `items[].patch`：改既有任务的目标／分工／资源 → 保持既有硬规则，一律重大
      （改的是老板已经批准过的那张任务合同，不是新增步骤）。
    - `new_tasks`：
      · 普通追加（点名**合法新成员**／复用已授权角色、资源在边界内、scope_ref
        指向已批准任务）→ **非重大**，独审即可应用；这是 B 组
        「同一项目经独立审核追加任务」的本意（A 项 GAP3 之前不判 goal）。
      · **角色互换/再分工**（已授权成员被派到其原未获授权的角色，
        如原审核人改当执行人）→ people 重大，须老板重授权（A 项 GAP1）。
      · 引入边界外的人/工位（且非合法新成员）→ people 重大。
      · inputs 不在已批准资源集合 → resource 重大。
      · scope_ref 缺失或指向非已批准任务 → goal 重大（保守重授权，A 项 GAP3）：
        新任务必须证明「目标范围关联」到一条已批准任务，否则绕过老板重授权。
    - `project_patch.expected_end_date`：与**项目当前有效日期**不同（或无边界）
      → date 重大（A 项 GAP2：取当前有效值，避免「延期后改回原草案日期」漏判）。
    """
    dims: set[str] = set()
    for item in payload.get("items") or []:
        for key in (item.get("patch") or {}):
            dim = _MAJOR_PATCH_KEYS.get(key)
            if dim:
                dims.add(dim)

    boundary = payload.get("approved_boundary")
    if boundary is None:
        # 无法从可信已批准版本证明边界 → 保守重授权（不信任调用方自报）。
        for task in payload.get("new_tasks") or []:
            if any(task.get(k) for k in _NEW_TASK_PEOPLE_KEYS):
                dims.add("people")
            if task.get("inputs"):
                dims.add("resource")
            # 无边界可核对 → 目标范围无法证明 → 保守判 goal 重大。
            if not task.get("scope_ref"):
                dims.add("goal")
        pp0 = payload.get("project_patch") or {}
        if "expected_end_date" in pp0:
            dims.add("date")
        return [d for d in MAJOR_DIMENSIONS if d in dims]

    approved_responsible = set(boundary.get("responsible") or [])
    approved_reviewer = set(boundary.get("reviewer") or [])
    approved_workstation = set(boundary.get("workstation") or [])
    # 已授权成员（执行/审核，不含工位）：用于区分「新成员追加」与「边界成员再分工」。
    approved_actors = approved_responsible | approved_reviewer
    approved_resources = set(boundary.get("resources") or [])
    approved_task_ids = set(boundary.get("task_ids") or [])

    for task in payload.get("new_tasks") or []:
        # ── A 项 GAP1：角色互换/再分工判 people 重大 ──
        # 已授权成员被派到其「原未获授权」的角色 → 改变已批准分工 → people 重大；
        # 点名**非边界**的合法新成员（正常追加）→ 不判 people（B 组本意）；
        # 非法 outsiders 已在 _validate_new_tasks 被拒，不会到这里。
        resp = task.get("responsible_actor_id")
        if resp and str(resp) in approved_actors and str(resp) not in approved_responsible:
            dims.add("people")
        rev = task.get("reviewer_actor_id")
        if rev and str(rev) in approved_actors and str(rev) not in approved_reviewer:
            dims.add("people")
        # 新工位（不在已授权工位集合）→ 保守判 people 重大（保留原行为）。
        ws = task.get("workstation_id")
        if ws and str(ws) not in approved_workstation:
            dims.add("people")
        # ── 资源 ──
        for item in task.get("inputs") or []:
            if resource_key(item) not in approved_resources:
                dims.add("resource")
        # ── A 项 GAP3：目标范围关联 ──
        # scope_ref 必须指向一条已批准任务；缺失/无效 → 目标范围无法证明 → goal 重大。
        scope_ref = task.get("scope_ref")
        if not scope_ref or str(scope_ref) not in approved_task_ids:
            dims.add("goal")

    pp = payload.get("project_patch") or {}
    if "expected_end_date" in pp:
        new_end = str(pp.get("expected_end_date") or "")
        # GAP2：与**项目当前有效日期**比较（boundary 已取当前有效值）。
        old_end = str(boundary.get("expected_end_date") or "")
        if new_end != old_end:
            dims.add("date")
    return [d for d in MAJOR_DIMENSIONS if d in dims]


def major_dimensions_of(payload: dict) -> list[str]:
    """重大维度的**唯一真源**：载荷里存好的值 + 从实际内容重算，取并集。

    apply（_assert_major_reauthorized）、reauthorize、get_project_change（预览）
    三处都调它，杜绝两类老问题：
    - 只读存好的 `major_dimensions` → 历史缺字段的重大草案**既不能 apply 也不能授权**；
    - 三处各算一遍 → 判定漂移，按预览看到的维度去授权却过不了应用闸门。
    """
    stored = list(payload.get("major_dimensions") or [])
    computed = detect_major_dimensions(payload)
    return sorted(set(stored) | set(computed))


def _validate_project_patch(project_patch: dict | None) -> dict:
    """项目级变更白名单：目前只开放「预计结束日期」。

    §10.17 现有任务变更白名单没有项目日期；真实延期以前只能改 SQL。
    这里把它收进同一份变更草案，保留旧值／新值／理由／审计，不再用直接 SQL。
    """
    if project_patch is None:
        return {}
    if not isinstance(project_patch, dict):
        raise CubeError("INVALID_ARGUMENT", "project_patch 必须是对象")
    bad = [k for k in project_patch if k != "expected_end_date"]
    if bad:
        raise CubeError("INVALID_ARGUMENT",
                        f"项目级变更只允许 expected_end_date，不接受：{sorted(bad)}")
    if "expected_end_date" not in project_patch:
        return {}
    from .service import _parse_expected_end_date

    value = _parse_expected_end_date(project_patch["expected_end_date"])
    # None = 显式「不限」（长期项目），与发布时 recurring + 不限同一口径。
    return {"expected_end_date": value.isoformat() if value else None}


def _lock_project_for_change(conn: Any, change_id: str) -> str:
    """项目级锁（固定锁序：**项目 → 变更 → 任务**）。

    归档／恢复与变更写操作共用这一把项目锁：
    否则会出现「归档校验完所有任务都结束了，校验完又插进来一份待生效变更」的竞态。

    先无锁读一次只为拿到 project_id（**锁父再锁子**，避免与归档互锁）；
    真正的变更行锁由调用方随后用 `_lock_source` 取得，并以那次读到的行为准。
    """
    head = conn.execute(
        text("SELECT project_id FROM task_change_drafts WHERE change_id = :c"),
        {"c": change_id},
    ).one_or_none()
    if head is None:
        raise CubeError("NOT_FOUND", "变更不存在")
    from .service import _lock_project

    _lock_project(conn, head.project_id)
    return head.project_id


def _read_task_for_patch(conn: Any, task_id: str) -> Any:
    row = conn.execute(
        text("SELECT * FROM tasks WHERE task_id = :t"), {"t": task_id}
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", f"任务不存在：{task_id}")
    return row


def _validate_patch(conn: Any, org: str, project_id: str, task: Any,
                    patch: dict, extra_refs: set[str] | None = None) -> dict:
    """白名单校验 + 分工目标合法性 + 依赖无环。不接受任何其他字段。"""
    if not isinstance(patch, dict) or not patch:
        raise CubeError("INVALID_ARGUMENT", "patch 不能为空")
    bad = [k for k in patch if k not in CHANGE_PATCH_FIELDS]
    if bad:
        raise CubeError("INVALID_ARGUMENT", f"不允许修改这些字段：{sorted(bad)}")

    out = {}
    for key, value in patch.items():
        if key in ("requirements", "inputs", "acceptance", "checklist",
                   "dependency_task_ids"):
            if not isinstance(value, list):
                raise CubeError("INVALID_ARGUMENT", f"{key} 必须是列表")
        if key in ("workstation_id", "responsible_actor_id", "reviewer_actor_id") and value:
            if key == "workstation_id":
                ws = conn.execute(text("SELECT organization_id FROM workstations "
                                       "WHERE workstation_id = :w"),
                                  {"w": value}).one_or_none()
                if ws is None or ws.organization_id != org:
                    raise CubeError("INVALID_ARGUMENT", "目标工位不属本公司")
            else:
                from .auth import is_active_actor_in_org, is_project_member

                if not is_active_actor_in_org(conn, value, org):
                    raise CubeError("INVALID_ARGUMENT",
                                    "目标负责人/审核人必须是本企业启用中的身份")
                if not is_project_member(conn, value, project_id):
                    raise CubeError("INVALID_ARGUMENT", "目标人没有该项目的成员资格")
        out[key] = value

    # ── 这次 patch 带的字段，本身合不合规 ────────────────────────────────
    #
    # 只在「变更修改既有任务」这条路上补，因为发布侧与变更新增任务侧
    # 早就各有一个调用点（service._assert_publishable / apply 里那次调用）。
    # 实测（2026-11-29，测试库）：原来这条路**完全没有**这类校验 ——
    # 给既有任务把 checklist 改成一条没有 details 的，原样放行。
    #
    # ★ 判法刻意简单：只判**这次 patch 里真的带了的那个字段本身**，
    #   不去拼「改后的完整任务」。
    #   理由：拼完整任务必然要为没改的字段填值，填什么都是假的
    #   （填现值会把老任务的旧毛病算到这次头上；填占位符会让门禁算错）。
    #   ★ 规则只有一句话：**你这次写进来的检查项，每条都得有完成标准。**
    #     这条跟老数据无关、跟别的字段无关，所以不需要拼、也不需要跑两次取差集。
    #
    # ★ 判定本身调 `service.checklist_missing_details` —— 全系统只有那一份实现。
    if "checklist" in out:
        from .service import CHECKLIST_DETAILS_HINT, checklist_missing_details

        bad = checklist_missing_details(out["checklist"])
        if bad:
            raise CubeError(
                "INCOMPLETE_PLAN",
                "这次改的检查项缺完成标准（做到什么程度算过）："
                + "、".join(bad) + "。" + CHECKLIST_DETAILS_HINT)

    # 目标 / 验收被清空也要拦：那不是「少填」，是让这条任务无法验收。
    if "objective" in out and not (out.get("objective") or "").strip():
        if not [x for x in (out.get("requirements") or []) if str(x).strip()]:
            raise CubeError(
                "INCOMPLETE_PLAN",
                "这次改完之后既没有目标、也没有可执行的要求 —— 这条任务没法验收。"
                "补一个目标，或至少写一条要求。")
    if "acceptance" in out and not [
            x for x in (out.get("acceptance") or []) if str(x).strip()]:
        raise CubeError(
            "INCOMPLETE_PLAN",
            "这次改完之后没有验收依据（做完怎么算完成）—— 这条任务没法验收。"
            "至少写一条验收标准。")

    # 依赖必须属于同项目且无环
    deps = out.get("dependency_task_ids")
    if deps is not None:
        for dep in deps:
            d = conn.execute(text("SELECT milestone_id FROM tasks WHERE task_id = :t"),
                             {"t": dep}).one_or_none()
            if d is None:
                # B 组：可以指向**本批新增任务**的临时引用（nt- 开头）。
                # 它现在还不是 task_id，要到应用时按 ref→task_id 映射解析成真实 id。
                if extra_refs and dep in extra_refs:
                    continue
                raise CubeError("INVALID_ARGUMENT", f"依赖任务不存在：{dep}")
            # ★ 2026-11-28：既有任务的依赖**只能指向本批新增任务**。
            #   指向「已发布的既有任务」= 改既有顺序 ⇒ 拒
            #   （规则：顺序是发布那一刻定稿的内容，不是可调项）。
            #   指向本批新增任务 = 新增任务功能的一部分 ⇒ 允许（上面已 continue）。
            raise CubeError(
                "INVALID_ARGUMENT",
                "不允许用变更修改已发布任务之间的依赖（顺序是发布时定稿的）；"
                "只能声明指向本批新增任务的依赖",
            )
        _assert_no_cycle(conn, task.task_id, deps, project_id)
    return out


def _assert_no_cycle(conn: Any, task_id: str, deps: list[str], project_id: str) -> None:
    """依赖不得指向自己，也不得形成环。沿现有 dependency 边做一次可达性检查。"""
    if task_id in deps:
        raise CubeError("INVALID_ARGUMENT", "任务不能依赖自己")
    edge = conn.execute(
        text(
            """
            SELECT d.task_id AS dependent, d.depends_on AS dependency
            FROM task_dependencies d
            JOIN tasks t ON t.task_id = d.task_id
            JOIN tasks s ON s.task_id = d.depends_on
            JOIN milestones sm ON sm.milestone_id = s.milestone_id
            WHERE sm.project_id = :p
            """
        ),
        {"p": project_id},
    ).all()
    graph: dict[str, list[str]] = {}
    for e in edge:
        graph.setdefault(e.dependent, []).append(e.dependency)
    for d in deps:
        graph.setdefault(task_id, []).append(d)

    seen, stack = set(), [task_id]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for nxt in graph.get(cur, []):
            if nxt == task_id:
                raise CubeError("INVALID_ARGUMENT", "依赖关系会形成环")
            stack.append(nxt)


def _assert_batch_graph(conn: Any, items: list[dict], project_id: str,
                        extra_edges: dict[str, list[str]] | None = None) -> None:
    """按**本批替换后的最终图**判定，而不是逐项对旧图判定。

    同一份合同允许在一批里改多个任务的依赖。逐项对旧图校验会漏一种：
    本批同时给出 A→B 与 B→A，两项各自对旧图都合法，合起来才成环。
    这里把本批显式替换的依赖先覆盖到图上（空列表＝清空），再整体判一次。
    """
    edge = conn.execute(
        text(
            """
            SELECT d.task_id AS dependent, d.depends_on AS dependency
            FROM task_dependencies d
            JOIN tasks t ON t.task_id = d.task_id
            JOIN tasks s ON s.task_id = d.depends_on
            JOIN milestones sm ON sm.milestone_id = s.milestone_id
            WHERE sm.project_id = :p
            """
        ),
        {"p": project_id},
    ).all()
    graph: dict[str, list[str]] = {}
    for e in edge:
        graph.setdefault(e.dependent, []).append(e.dependency)
    for it in items:
        tid = it.get("task_id")
        deps = (it.get("patch") or {}).get("dependency_task_ids")
        if tid and deps is not None:
            graph[tid] = list(deps)

    # B 组：本批新增任务的依赖（已解析成真实 task_id）也进同一张图。
    for tid, deps in (extra_edges or {}).items():
        graph[tid] = list(deps)

    # 整图 DFS：沿依赖边走，能回到路径上任何一个节点即成环
    visited: set[str] = set()

    def walk(node: str, onpath: tuple[str, ...]) -> None:
        if node in onpath:
            raise CubeError("INVALID_ARGUMENT", "依赖关系会形成环")
        if node in visited:
            return
        visited.add(node)
        nxt_path = onpath + (node,)
        for nxt in graph.get(node, []):
            walk(nxt, nxt_path)

    for start in list(graph.keys()):
        walk(start, ())
    return None


# ---------------------------------------------------------------- B 组：同一项目经审追加任务
#
# 合同来源：执行计划 §10.17.1「B｜同一项目经独立审核追加任务」。
# 固定口径：
#   · 对外 HTTP/MCP **保留既有 changes 语义与返回字段**；内部 payload 保留 items；
#     与 items 并列多出 new_tasks（纯新增／纯修改／两者组合都行）。
#   · client_ref 只是**同一草案内的临时引用**，不生成业务主键。
#   · 新任务执行人 responsible_actor_id **规范映射**到既有发布校验所用的 assigned_actor_id。
#   · 依赖元素可以是真实 task_id（本项目内）或本批已声明的 nt-ref；两者命名空间分离。

NEW_TASK_FIELDS = (
    "client_ref", "milestone_id", "title", "objective", "context",
    "requirements", "inputs", "acceptance", "checklist",
    "workstation_id", "responsible_actor_id", "reviewer_actor_id",
    # 新增任务可以声明它排在哪几条之后（新任务必须有位置）；
    # 但**已发布任务的顺序不允许用变更去调**——见 planning.CHANGE_PATCH_FIELDS。
    "dependency_task_ids",
    # 新增任务的顺序值：给了就用（0.5 可插到两条之间）；不给就排到最后。
    "position",
    "scope_ref",
    # 新增任务的预计结束日期（2026-12-01）：与发布侧同一个必填口径。
    # 漏了这一行的话，带这个字段的新增会被判「不认识的字段」整批拒掉——
    # 白名单与校验函数两处必须同时认这个字段，只有一处认等于两处都不认。
    "planned_end_date",
    # 2026-12-25：新任务目标设定（delivery 交付型 / diagnosis 诊断型），缺省沿用旧行为。
    "goal_type",
)
_CLIENT_REF_RE = re.compile(r"^nt-[A-Za-z0-9_-]{1,48}$")


def _project_milestone_ids(conn: Any, project_id: str) -> set[str]:
    rows = conn.execute(text("SELECT milestone_id FROM milestones WHERE project_id = :p"),
                        {"p": project_id}).all()
    return {r.milestone_id for r in rows}


def _project_task_ids(conn: Any, project_id: str) -> set[str]:
    rows = conn.execute(
        text("SELECT t.task_id FROM tasks t JOIN milestones m ON m.milestone_id = t.milestone_id "
             "WHERE m.project_id = :p"), {"p": project_id}).all()
    return {r.task_id for r in rows}


def _validate_item_refs(conn: Any, project_id: str, items: list[dict],
                         final_refs: set[str]) -> None:
    """既有任务的依赖必须落在**最终**的新增任务集合里（或本项目真实任务）。

    删掉某个 client_ref 后，items 里还引用它的依赖必须被拒——
    否则 apply 时那个 nt-ref 解析不到真实 task_id。
    """
    project_tasks = _project_task_ids(conn, project_id)
    for it in items or []:
        deps = (it.get("patch") or {}).get("dependency_task_ids")
        if deps is None:
            continue
        for d in deps:
            if d in project_tasks or d in final_refs:
                continue
            raise CubeError(
                "INVALID_ARGUMENT",
                f"任务 {it.get('task_id')} 的依赖 {d} 不在本组新增任务里（该引用已被删除或从未声明）",
            )


def _validate_new_tasks(conn: Any, org: str, project_id: str,
                         raw: list[dict] | None) -> list[dict]:
    """校验并归一 new_tasks。

    顺序（合同固定）：形状 → client_ref 合法且唯一 → 里程碑归属 →
    依赖引用可解析（真实 task_id 在本项目内，或本批已声明的 nt-ref）→
    分工合法（必须是本企业启用中的身份；成员资格在应用时补）。

    **唯一性只看本组内部**：new_tasks 这一组在 edit 里是**整组替换**
    （不传＝保留原组，显式空数组＝清空），所以「旧集合」与「新集合」
    不是两批追加，而是同一组的两个版本。原来把旧 ref 集合当成
    `known_refs` 传进来，正常编辑（同一个 ref 还在）会被误判成
    「client_ref 重复」——那不是重复，那是同一项被改了内容。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise CubeError("INVALID_ARGUMENT", "new_tasks 必须是数组")
    milestones = _project_milestone_ids(conn, project_id)
    project_tasks = _project_task_ids(conn, project_id)
    # 第一遍：client_ref 的合法性与唯一性（先收齐，才能校验互相引用）。
    refs: set[str] = set()
    declared: list[str] = []
    # 2026-11-27 改：每条报错都带「第几项」。
    # 为什么：一个数组可能十几项，只说「有不认识的字段 ['order']」
    # 执行方得逐项翻才能找到是哪条写错了。带下标后一眼定位。
    for idx, entry in enumerate(raw):
        where = "new_tasks[%d]" % idx
        if not isinstance(entry, dict):
            raise CubeError("INVALID_ARGUMENT",
                            f"{where} 必须是对象，收到的是 {type(entry).__name__}")
        bad = set(entry) - set(NEW_TASK_FIELDS)
        if bad:
            raise CubeError(
                "INVALID_ARGUMENT",
                f"{where} 有不认识的字段：{sorted(bad)}。"
                f"允许的字段只有：{list(NEW_TASK_FIELDS)}")
        ref = entry.get("client_ref")
        if not isinstance(ref, str) or not _CLIENT_REF_RE.match(ref or ""):
            raise CubeError(
                "INVALID_ARGUMENT",
                f"{where} 的 client_ref 不合法（收到 {ref!r}）。"
                "格式必须是 nt- 后接 1–48 位 ASCII 字母/数字/下划线/连字符，"
                "例如 nt-a、nt-task-1。它只是本草案内的临时引用，不生成业务主键。")
        if ref in refs:
            raise CubeError("INVALID_ARGUMENT",
                            f"{where} 的 client_ref 重复：{ref}（同一草案内必须唯一）")
        refs.add(ref)
        declared.append(ref)
    # 第二遍：其余校验（必须带当前下标，不能沿用第一遍遗留的 idx——多任务批次会指错项）。
    out: list[dict] = []
    for idx, entry in enumerate(raw):
        ref = entry["client_ref"]
        title = (entry.get("title") or "").strip()
        if not title:
            raise CubeError("INVALID_ARGUMENT", f"新任务 {ref} 必须有标题")
        milestone_id = entry.get("milestone_id")
        if not milestone_id:
            raise CubeError("INVALID_ARGUMENT", f"新任务 {ref} 必须指定 milestone_id")
        if milestone_id not in milestones:
            raise CubeError("INVALID_ARGUMENT", f"新任务 {ref} 的里程碑不属于本项目")
        for key in ("requirements", "inputs", "acceptance"):
            val = entry.get(key)
            if val is None:
                continue
            if not isinstance(val, list):
                raise CubeError("INVALID_ARGUMENT", f"新任务 {ref} 的 {key} 必须是数组")
        checklist = entry.get("checklist")
        if checklist is not None and not isinstance(checklist, list):
            raise CubeError("INVALID_ARGUMENT", f"新任务 {ref} 的 checklist 必须是数组")
        # 2026-12-25：保存时就把日期校验清楚（与发布/_task_contract_gaps 同口径），
        # 不让缺日期/非法日期的变更进入独审与授权，到应用时才报错。
        planned = entry.get("planned_end_date")
        if planned is None or not isinstance(planned, str) or not planned.strip():
            raise CubeError("INVALID_ARGUMENT",
                            f"new_tasks[{idx}] 缺必填的 planned_end_date（预计结束日期，格式 YYYY-MM-DD，例如 2026-12-31）")
        planned_text = planned.strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", planned_text):
            raise CubeError("INVALID_ARGUMENT",
                            f"new_tasks[{idx}] 的 planned_end_date「{planned}」不是合法日期，必须写成 YYYY-MM-DD（例如 2026-12-31）")
        try:
            _dt.date.fromisoformat(planned_text)
        except ValueError:
            raise CubeError("INVALID_ARGUMENT",
                            f"new_tasks[{idx}] 的 planned_end_date「{planned}」不是真实存在的日期，请核对年月日")
        goal_type = entry.get("goal_type")
        if goal_type is not None and goal_type not in ("delivery", "diagnosis"):
            raise CubeError("INVALID_ARGUMENT",
                            f"new_tasks[{idx}] 的 goal_type 只能是 delivery（交付型）或 diagnosis（诊断型），收到「{goal_type}」")
        deps = entry.get("dependency_task_ids")
        if deps is not None:
            if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
                raise CubeError("INVALID_ARGUMENT",
                                f"新任务 {ref} 的 dependency_task_ids 必须是字符串数组")
            for d in deps:
                if d == ref:
                    raise CubeError("INVALID_ARGUMENT", f"新任务 {ref} 不能依赖自己")
                if d in project_tasks:
                    continue
                if d in refs:
                    continue
                raise CubeError("INVALID_ARGUMENT",
                                f"新任务 {ref} 的依赖 {d} 不属于本项目")
        # 2026-11-27 加：真校验分工字段。
        # 为什么必须在这一层校验：原来这三个字段只是原样传给下一步，
        # 填一个不存在的 actor id 也能过 —— 要到发布时才失败，
        # 那时已经绕了很多步，报错还看不出是哪一项写错了（实测过：
        # 「执行人 id 不存在 → 通过」）。
        #
        # responsible_actor_id 用 NOT NULL：新任务没有执行人的话，
        # 发布后就是一条没人认领的活，等于白建。
        resp_id = (entry.get("responsible_actor_id") or "").strip() or None
        if resp_id is not None:
            ok = conn.execute(
                text("SELECT 1 FROM actors WHERE actor_id = :a AND organization_id = :o "
                     "AND active = TRUE"),
                {"a": resp_id, "o": org},
            ).one_or_none()
            if ok is None:
                raise CubeError(
                    "INVALID_ARGUMENT",
                    f"new_tasks[{idx}] 的 responsible_actor_id「{resp_id}」"
                    "不是本企业启用中的身份。"
                    "字段名必须写 responsible_actor_id（不是 assigned_actor_id）。")

        rev_id = (entry.get("reviewer_actor_id") or "").strip() or None
        if rev_id is not None:
            ok = conn.execute(
                text("SELECT 1 FROM actors WHERE actor_id = :a AND organization_id = :o "
                     "AND active = TRUE"),
                {"a": rev_id, "o": org},
            ).one_or_none()
            if ok is None:
                raise CubeError(
                    "INVALID_ARGUMENT",
                    f"new_tasks[{idx}] 的 reviewer_actor_id「{rev_id}」"
                    "不是本企业启用中的身份。")

        ws_id = (entry.get("workstation_id") or "").strip() or None
        if ws_id is not None:
            ok = conn.execute(
                text("SELECT 1 FROM workstations WHERE workstation_id = :w "
                     "AND organization_id = :o AND active = TRUE"),
                {"w": ws_id, "o": org},
            ).one_or_none()
            if ok is None:
                raise CubeError(
                    "INVALID_ARGUMENT",
                    f"new_tasks[{idx}] 的 workstation_id「{ws_id}」"
                    "不是本企业启用中的工位。")

        out.append({
            "client_ref": ref,
            "milestone_id": milestone_id,
            "title": title,
            "objective": entry.get("objective"),
            "context": entry.get("context"),
            "requirements": entry.get("requirements") or [],
            "inputs": entry.get("inputs") or [],
            "acceptance": entry.get("acceptance") or [],
            "checklist": checklist or [],
            "workstation_id": ws_id,
            "responsible_actor_id": resp_id,
            "reviewer_actor_id": rev_id,
            "scope_ref": entry.get("scope_ref"),
            "dependency_task_ids": list(deps or []),
            "_position": entry.get("position"),
            # 预计结束日期：走发布侧同一个字段名（planned_end_date），
            # 这样 _task_contract_gaps 的必填校验与 INSERT 都能直接认，
            # 不需要为「变更新增」再造一套命名——两套命名早晚对不上。
            "planned_end_date": planned_text,
            "goal_type": goal_type,
        })
    return out


def _parse_planned_end_shared(value: Any) -> Any:
    """调用 service._parse_planned_end 的薄封装。

    为什么不在文件顶部直接 import：changes.py 与 service.py 互相引用，
    顶部导入会形成循环。这里在函数内导入，与文件里其它跨模块调用同一写法。
    """
    from .service import _parse_planned_end

    return _parse_planned_end(value)


def _resolve_new_task_position(conn: Any, spec: dict) -> float:
    """新增任务的顺序值。给了就用；没给就排到该里程碑最后。

    用 NUMERIC：0、1、2… 依次往后；同值可并行；0.5 可插到两条之间，
    已有任务的顺序一个都不用动。
    """
    raw = spec.get("_position")
    if raw is not None and raw != "":
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise CubeError("INVALID_ARGUMENT",
                            f"新任务 {spec.get('client_ref')} 的 position 必须是数字，收到「{raw}」")
    mx = conn.execute(
        text("SELECT MAX(position) FROM tasks WHERE milestone_id = :m"),
        {"m": spec["milestone_id"]},
    ).scalar()
    return float(mx) + 1.0 if mx is not None else 0.0


def _ensure_project_member(conn: Any, org: str, project_id: str, actor_id: str,
                           granted_by: str) -> None:
    """把点名的合法身份补进项目成员。

    合同：新增任务点名的**合法非项目成员**应能读任务并领取；
    但**不能全企业授权**——只补实际点名的那几个，且必须在本企业有有效授权。
    """
    ok = conn.execute(
        text(
            """
            SELECT 1 FROM actors a
            JOIN access_grants g ON g.actor_id = a.actor_id AND g.revoked_at IS NULL
            WHERE a.actor_id = :a AND a.organization_id = :o AND a.active = TRUE
            LIMIT 1
            """
        ),
        {"a": actor_id, "o": org},
    ).one_or_none()
    if ok is None:
        raise CubeError("INVALID_ARGUMENT", "目标负责人/审核人必须在本企业有有效授权")
    conn.execute(
        text(
            """
            INSERT INTO project_memberships (project_id, actor_id, role, granted_by)
            VALUES (:pid, :aid, 'member', :by)
            ON CONFLICT DO NOTHING
            """
        ),
        {"pid": project_id, "aid": actor_id, "by": granted_by},
    )


def _new_task_map(conn: Any, row: Any) -> list[dict]:
    """本组新增任务的 client_ref → task_id 映射。

    **不写回已审核的 payload**：那会让审核快照被悄悄改掉。
    映射落在 apply 的审计留痕里：应用前 task_id 为 null，应用后是真 id。
    """
    specs = list((row.payload or {}).get("new_tasks") or [])
    if not specs:
        return []
    mapping: dict[str, Any] = {}
    a = conn.execute(
        text("SELECT detail FROM audit_events WHERE action = 'apply_project_change' "
             "AND target_id = :c ORDER BY created_at DESC LIMIT 1"),
        {"c": row.change_id},
    ).one_or_none()
    if a is not None and isinstance(a.detail, dict):
        for it in (a.detail.get("new_tasks") or []):
            if isinstance(it, dict) and it.get("client_ref"):
                mapping[it["client_ref"]] = it.get("task_id")
    return [{"client_ref": s.get("client_ref"), "task_id": mapping.get(s.get("client_ref"))}
            for s in specs]


def create_project_change(conn: Any, principal: Principal, project_id: str,
                          reason: str, reviewer_actor_id: str | None,
                          changes: list[dict],
                          idempotency_key: str | None = None,
                          new_tasks: list[dict] | None = None,
                          project_patch: dict | None = None) -> dict:
    """提出一份要求变更草案。服务端现读任务前态，客户端不能伪造原快照。

    B 组：**同一项目经独立审核追加任务**。对外 `changes` 语义与返回字段**原样保留**，
    内部 payload 保留 `items`，与 items 并列多出 `new_tasks`。
    P1-1 §28：`project_patch` 承载项目级变更（目前只有预计结束日期）；
    `major_dimensions` 由**服务端**判定，调用方不能自报、不能靠省略绕开。
    """
    if not (reason or "").strip():
        raise CubeError("INVALID_ARGUMENT", "变更必须写明原因")
    pp = _validate_project_patch(project_patch)
    if not changes and not new_tasks and not pp:
        raise CubeError("INVALID_ARGUMENT",
                        "变更至少要包含一项修改、一项新增任务或一项项目级变更")

    proj = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    from .auth import require_org
    from .service import _lock_project, assert_project_writable

    # A 组：项目级锁（固定锁序：项目 → 变更 → 任务）。
    # 与归档／恢复共用这一把锁：防「归档校验完条件之后又插进来一份待生效变更」。
    _lock_project(conn, project_id)
    require_org(conn, principal, proj.organization_id)
    _require_project_manager(conn, principal, project_id)
    if reviewer_actor_id:
        _require_reviewer_valid(conn, principal, proj.organization_id,
                                reviewer_actor_id, principal.actor_id)

    # 指纹用**调用方的稳定意图**（原因 + 这次要改什么），不用服务端现读的任务快照。
    # 用现读快照做指纹的话：同一个请求，任务在两次之间被别人领走了，before 就变了，
    # 同编号重试会被判成「不同内容」而冲突，客户端回放不回原来那一份。
    # B 组：指纹只在本组**确实给了** new_tasks 时多带一个键，
    # 这样「未传」与「清空」分得开，而**旧请求**（不带 new_tasks）的指纹
    # 与旧回执完全一致，回放不受影响。
    fp_args: dict[str, Any] = {
        "reason": reason, "changes": canonical_json(changes or []),
        "reviewer_actor_id": reviewer_actor_id or "",
    }
    if new_tasks is not None:
        fp_args["new_tasks"] = canonical_json(new_tasks)
    if project_patch is not None:
        # 与 new_tasks 同法：只在**确实给了**这个参数时多带一个键，
        # 保证旧请求（不带 project_patch）的指纹与旧回执逐字一致。
        fp_args["project_patch"] = canonical_json(pp)
    fp = request_fingerprint("change", project_id, None, fp_args)
    if idempotency_key:
        # 同编号重试必须回放原来那一份变更，不能再造第二份。
        from .service import _idempotent
        replayed = _idempotent(conn, principal, idempotency_key, "create_project_change", fp)
        if replayed:
            from .service import _replay
            return _replay(replayed, lambda: _change_result(conn, replayed["result_id"]))

    # A 组：归档项目拒写（新建变更也是写）。项目行已锁，这里判定不会被并发归档插队。
    assert_project_writable(conn, project_id, "新建任务变更")

    # B 组：新增任务先校验（形状、client_ref、里程碑归属、依赖引用）。
    new_task_items = _validate_new_tasks(conn, principal.organization_id, project_id, new_tasks)
    # 已声明的 nt-ref：既有任务的依赖 patch 也可以指向本批新增任务。
    declared_refs = {x["client_ref"] for x in new_task_items}

    items = []
    for entry in (changes or []):      # B 组：纯新增时 changes 可以不给
        task_id = entry.get("task_id")
        if not task_id:
            raise CubeError("INVALID_ARGUMENT", "changes 里每项都要有 task_id")
        task = _read_task_for_patch(conn, task_id)
        base = entry.get("base_requirements_version")
        if base is None:
            raise CubeError("INVALID_ARGUMENT", "每项都要带 base_requirements_version")
        items.append({
            "task_id": task_id,
            "base_requirements_version": base,
            "before": {
                "title": task.title, "objective": task.objective, "context": task.context,
                "requirements": task.requirements, "inputs": task.inputs,
                "acceptance": task.acceptance, "checklist": _checklist(conn, task_id),
                "workstation_id": task.workstation_id,
                "responsible_actor_id": _role_holder(conn, task_id, "responsible"),
                "reviewer_actor_id": _role_holder(conn, task_id, "reviewer"),
                "dependency_task_ids": _deps(conn, task_id),
                "requirements_version": task.requirements_version,
                "status": task.status,
            },
            "patch": _validate_patch(conn, proj.organization_id, project_id, task,
                                     entry.get("patch") or {},
                                     extra_refs=declared_refs),
        })

    change_id = new_id("chg")
    payload = {"project_id": project_id, "items": items, "new_tasks": new_task_items}
    if pp:
        payload["project_patch"] = pp
    # 服务端从可信已批准版本取边界并写进 payload（被 content_hash 覆盖，任何
    # 改稿都会重算）；调用方无法自报边界，也不能靠省略字段绕过。
    payload["approved_boundary"] = _approved_boundary(conn, project_id)
    payload["major_dimensions"] = detect_major_dimensions(payload)
    conn.execute(
        text(
            """
            INSERT INTO task_change_drafts
                (change_id, organization_id, project_id, author_actor_id,
                 reviewer_actor_id, version, status, reason, payload)
            VALUES (:c, :o, :p, :a, :r, 1, 'draft', :rs, CAST(:pl AS jsonb))
            """
        ),
        {"c": change_id, "o": principal.organization_id, "p": project_id,
         "a": principal.actor_id, "r": reviewer_actor_id, "rs": reason,
         "pl": canonical_json(payload)},
    )
    _emit_change_pending(conn, principal, change_id)
    audit(conn, principal, "create_project_change", change_id,
          {"project_id": project_id, "task_count": len(items)})
    result = _change_result(conn, change_id)
    if idempotency_key:
        from .service import _save_receipt
        _save_receipt(conn, principal, idempotency_key, "create_project_change",
                      change_id, fp, result_payload=result)
    return result


def _emit_change_pending(conn: Any, principal: Principal, change_id: str) -> None:
    """变更待我审 → 发给指定审核人。与业务动作同事务。

    只在有 reviewer 且审核人不是作者自己时发（自己审自己本来就非法）。
    幂等由收件箱的 dedupe_key 保证：同一 (change, version) 改稿只留一条新记录，
    重复调用不新增第二条。
    """
    from . import inbox as _inbox
    row = conn.execute(
        text("SELECT project_id, organization_id, reviewer_actor_id, author_actor_id, "
             "version, status FROM task_change_drafts WHERE change_id = :c"),
        {"c": change_id},
    ).one_or_none()
    if row is None or row.status != "draft":
        return
    if not row.reviewer_actor_id:
        return
    if row.reviewer_actor_id == row.author_actor_id:
        return
    _inbox.emit_plan_pending(
        conn, principal,
        organization_id=row.organization_id,
        reviewer_actor_id=row.reviewer_actor_id,
        project_id=row.project_id,
        source_type="task_change",
        source_id=change_id,
        summary=f"变更待我审（第 {row.version} 版）",
        # 带版本 ⇒ 改稿后每版各留一条，审核人能收到「又改了一版，请重审」。
        # 不带版本的话主体没变、dedupe 命中 ⇒ 新通知被幂等吞掉（2026-11-28 实测）。
        version=row.version,
    )


def _change_result(conn: Any, change_id: str, replayed: bool = False) -> dict:
    """变更结果字段。**四个变更动作共用这一套字段**，首次与回放形状完全一致。

    applied / tasks / requirements_version_of 恒定存在：
    - applied：这份变更当前是否已应用；
    - tasks：这份变更影响到的任务；
    - requirements_version_of：这些任务**当前**的要求版本
      （应用前是基线版本，应用后是基线 +1）。

    以前这三个字段只在「已应用」时才出现，于是同一个动作出现了三种形状：
    首次创建是 {change_id, version, content_hash}，首次应用是
    {change_id, applied, tasks, requirements_version_of}，回放又按当前状态给。
    客户端要按「第几次」写两套解析——这正是「回执返回字段能与首次结果对上」
    要消除的东西。
    """
    row = conn.execute(
        text("SELECT change_id, project_id, version, status, reviewer_actor_id, payload "
             "FROM task_change_drafts WHERE change_id = :c"),
        {"c": change_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "变更不存在")
    task_ids = [it.get("task_id") for it in (row.payload or {}).get("items", [])
                if it.get("task_id")]
    requirements_version_of = {}
    for tid in task_ids:
        r = conn.execute(text("SELECT requirements_version FROM tasks "
                              "WHERE task_id = :t"), {"t": tid}).first()
        if r is not None:
            requirements_version_of[tid] = r.requirements_version
    out = {
        "change_id": row.change_id,
        "version": row.version,
        # 变更快照只有**一个真源**（planning.change_snapshot）：
        # 读详情、读审核历史、审核校验、应用校验全都用它算哈希。
        "content_hash": content_hash(change_snapshot(row.project_id, row.version,
                                                     row.reviewer_actor_id, row.payload)),
        "applied": row.status == "applied",
        # 旧 tasks 字段原义不变：只列**被修改**的既有任务。
        "tasks": task_ids,
        "requirements_version_of": requirements_version_of,
        # B 组：本组新增任务的 client_ref → task_id（应用前为 null，应用后是真 id）。
        "new_tasks": _new_task_map(conn, row),
    }
    if replayed:
        out["replayed"] = True
    return out


def _sync_checklist_deps(conn: Any, task_id: str, items: list) -> None:
    """把任务卡 checklist 里声明的前置写进 checklist_dependencies。

    声明方式（与 dependency_task_ids 同构）：每个检查项对象可带
    `ref`（稳定标识）和 `depends_on`（前置 ref 列表）。ref 解析优先级：
    显式 ref 字段 → 序号字符串（"0"、"1"…）→ body 精确匹配。
    硬约束：自依赖禁止、跨任务禁止（ref 必须解析到本任务内）、成环禁止。
    """
    # 先删本任务已有的前置，再按本次声明重建（幂等 replace 语义）。
    held = conn.execute(
        text("SELECT d.checklist_id FROM checklist_dependencies d "
             "JOIN checklist_items c ON c.checklist_id = d.checklist_id "
             "WHERE c.task_id = :t"), {"t": task_id},
    ).all()
    if held:
        for h in held:
            conn.execute(
                text("DELETE FROM checklist_dependencies WHERE checklist_id = :c"),
                {"c": h.checklist_id},
            )

    # 本任务刚建好的检查项：checklist_id 按 position 顺序对应 items。
    rows = conn.execute(
        text("SELECT checklist_id, body, position FROM checklist_items "
             "WHERE task_id = :t ORDER BY position"), {"t": task_id},
    ).all()
    if len(rows) != len(items):
        raise CubeError("INVALID_ARGUMENT", "检查项数量与声明不一致，无法解析前置")
    id_by_pos = {i: r.checklist_id for i, r in enumerate(rows)}

    def resolve(ref: str) -> str:
        ref = str(ref).strip()
        # ① 显式 ref 字段
        for i, item in enumerate(items):
            if isinstance(item, dict) and str(item.get("ref") or "").strip() == ref:
                return id_by_pos[i]
        # ② 序号
        if ref.isdigit() and int(ref) in id_by_pos:
            return id_by_pos[int(ref)]
        # ③ body 精确匹配
        for i, item in enumerate(items):
            body = (item.get("body") if isinstance(item, dict) else item) or ""
            if str(body).strip() == ref:
                return id_by_pos[i]
        raise CubeError(
            "INVALID_ARGUMENT",
            f"前置 ref「{ref}」无法在本任务的检查项中解析（禁止跨任务前置）",
        )

    deps_map: dict[str, list[str]] = {}
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        refs = item.get("depends_on") or []
        if isinstance(refs, str):
            refs = [refs]
        if not isinstance(refs, list):
            raise CubeError("INVALID_ARGUMENT", "depends_on 必须是字符串数组")
        cid = id_by_pos[i]
        for r in refs:
            dep = resolve(r)
            if dep == cid:
                raise CubeError("INVALID_ARGUMENT", "检查项不能依赖自己（自依赖）")
            deps_map.setdefault(cid, []).append(dep)

    # 环检测（DFS）
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {cid: WHITE for cid in id_by_pos.values()}
    stack_path: list[str] = []

    def visit(cid: str) -> None:
        color[cid] = GRAY
        stack_path.append(cid)
        for dep in deps_map.get(cid, []):
            if color[dep] == GRAY:
                cycle = stack_path[stack_path.index(dep):] + [dep]
                raise CubeError("INVALID_ARGUMENT", "检查项前置成环：" + " → ".join(cycle))
            if color[dep] == WHITE:
                visit(dep)
        stack_path.pop()
        color[cid] = BLACK

    for cid in id_by_pos.values():
        if color[cid] == WHITE:
            visit(cid)

    for cid, deps in deps_map.items():
        for dep in deps:
            conn.execute(
                text("INSERT INTO checklist_dependencies (checklist_id, depends_on) "
                     "VALUES (:c, :d) ON CONFLICT DO NOTHING"),
                {"c": cid, "d": dep},
            )


def _checklist(conn: Any, task_id: str) -> list[dict]:
    rows = conn.execute(
        text("SELECT checklist_id, body, position FROM checklist_items "
             "WHERE task_id = :t ORDER BY position"), {"t": task_id}
    ).all()
    return [{"checklist_id": r.checklist_id, "body": r.body, "position": r.position}
            for r in rows]


def _deps(conn: Any, task_id: str) -> list[str]:
    rows = conn.execute(
        text("SELECT depends_on FROM task_dependencies WHERE task_id = :t"),
        {"t": task_id}
    ).all()
    return [r.depends_on for r in rows]


def _role_holder(conn: Any, task_id: str, role: str) -> str | None:
    row = conn.execute(
        text("SELECT actor_id FROM task_assignments WHERE task_id = :t AND role = :r "
             "AND revoked_at IS NULL LIMIT 1"), {"t": task_id, "r": role}
    ).one_or_none()
    return row.actor_id if row is not None else None


def edit_project_change(conn: Any, principal: Principal, change_id: str,
                        expected_version: int, reason: str | None,
                        reviewer_actor_id: str | None,
                        changes: list[dict] | None,
                        idempotency_key: str | None = None,
                        new_tasks: list[dict] | None = None,
                        project_patch: dict | None = None) -> dict:
    """编辑变更草案。version+1，**旧独立审核与旧老板重确认因此一起失效**。

    B 组：**不传**某组＝保留原组，**显式空数组**＝清空该组；两组都空则拒绝。
    P1-1 §28：project_patch 同样遵循「不传＝保留、显式空对象＝清空」；
    每次编辑都按**最终载荷**重算重大变更维度，不允许靠改稿把重大变更洗成普通变更。
    """
    # A 组：项目级锁先拿（固定锁序：项目 → 变更 → 任务），再锁变更行。
    project_id = _lock_project_for_change(conn, change_id)
    row = _lock_source(conn, "task_change", change_id)
    if row.author_actor_id != principal.actor_id and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有变更作者或管理员能编辑")
    _require_project_manager(conn, principal, row.project_id)
    if reviewer_actor_id:
        # 比较对象必须是**这份变更的作者**，不是「当前是谁在编辑」。
        # 原来传的是 principal.actor_id：编辑者（尤其是机器管理员）一旦不是作者，
        # 「审核人 ≠ 作者」与「不同代理链」两道判定就都拿编辑者去比，
        # 结果是**作者可以被指定成自己的审核人**，独立评审在变更路径上失效。
        # 管理员也不能绕过——这里比的是数据里的原作者，跟调用者是不是管理员无关。
        _require_reviewer_valid(conn, principal, row.organization_id,
                                reviewer_actor_id, row.author_actor_id)

    # 同编号重试必须先回放。原来把版本检查放在回放之前，编辑一旦成功（版本 +1），
    # 客户端「响应丢了再用原编号重试」必然撞 VERSION_CONFLICT，回放不回原来那份。
    # 指纹用调用方的稳定意图（针对哪一版 + 原因 + 这次要改什么）。
    fp_args: dict[str, Any] = {
        "reason": reason, "changes": canonical_json(changes or []),
        "reviewer_actor_id": reviewer_actor_id or "",
    }
    if new_tasks is not None:
        fp_args["new_tasks"] = canonical_json(new_tasks)
    pp = _validate_project_patch(project_patch) if project_patch is not None else None
    if project_patch is not None:
        fp_args["project_patch"] = canonical_json(pp)
    fp = request_fingerprint("change", change_id, expected_version, fp_args)
    if idempotency_key:
        from .service import _idempotent
        replayed = _idempotent(conn, principal, idempotency_key, "edit_project_change", fp)
        if replayed:
            from .service import _replay
            return _replay(replayed, lambda: _change_result(conn, replayed["result_id"]))

    # A 组：必须**明确是 draft 态**——已应用或已作废的变更都不能再编辑。
    assert_draft_state("task_change", row, "不能再编辑")
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT",
                        f"变更版本已变化：当前 {row.version}，请求 {expected_version}")
    # A 组：归档项目拒写（编辑变更也是写）。
    from .service import assert_project_writable

    assert_project_writable(conn, row.project_id, "编辑任务变更")
    payload = dict(row.payload)
    if reason is not None:
        if not reason.strip():
            raise CubeError("INVALID_ARGUMENT", "变更原因不能为空")
        payload["reason"] = reason
    # B 组：本组**允许**的 nt-ref 只有一份——**最终替换后**的那份。
    # 不传＝保留原组（沿用 payload 里已有的 ref 集合）；
    # 显式空数组＝清空该组（最终集合为空，既有依赖若还指向被删的 ref 就必须被拒）。
    # 原来这里是「旧集合 ∪ 新集合」，于是同一个 ref 正常编辑一次就被当成两批追加。
    existing_refs = {x.get("client_ref") for x in (payload.get("new_tasks") or [])
                     if isinstance(x, dict) and x.get("client_ref")}
    declared_refs = set(existing_refs)
    if new_tasks is not None:
        declared_refs = {x.get("client_ref") for x in new_tasks
                         if isinstance(x, dict) and x.get("client_ref")}

    # **不传**＝保留原组，**显式空数组**＝清空该组（原来 `if changes:` 把空数组当成「没传」）。
    if changes is not None:
        rebuilt = []
        for entry in changes:
            task = _read_task_for_patch(conn, entry.get("task_id", ""))
            rebuilt.append({
                "task_id": entry.get("task_id"),
                "base_requirements_version": entry.get("base_requirements_version"),
                "before": {
                    "title": task.title, "objective": task.objective, "context": task.context,
                    "requirements": task.requirements, "inputs": task.inputs,
                    "acceptance": task.acceptance, "checklist": _checklist(conn, task.task_id),
                    "workstation_id": task.workstation_id,
                    "responsible_actor_id": _role_holder(conn, task.task_id, "responsible"),
                    "reviewer_actor_id": _role_holder(conn, task.task_id, "reviewer"),
                    "dependency_task_ids": _deps(conn, task.task_id),
                    "requirements_version": task.requirements_version,
                    "status": task.status,
                },
                "patch": _validate_patch(conn, row.organization_id, row.project_id, task,
                                         entry.get("patch") or {},
                                         extra_refs=declared_refs),
            })
        payload["items"] = rebuilt
    if new_tasks is not None:
        payload["new_tasks"] = _validate_new_tasks(conn, principal.organization_id,
                                                   row.project_id, new_tasks)
    if pp is not None:
        if pp:
            payload["project_patch"] = pp
        else:
            payload.pop("project_patch", None)
    # 三组都空 → 拒绝：一份什么都不做的变更没有意义。
    if not payload.get("items") and not payload.get("new_tasks") \
            and not payload.get("project_patch"):
        raise CubeError("INVALID_ARGUMENT",
                        "变更至少要保留一项修改、一项新增任务或一项项目级变更")
    # 既有任务的依赖按**最终**的新增任务集合校验：
    # 删掉某个 ref 后还引用它的依赖必须被拒（否则 apply 时那个 nt-ref 解析不到）。
    _validate_item_refs(conn, row.project_id, payload.get("items") or [], declared_refs)
    # 按最终载荷重算：编辑不能把重大变更洗成普通变更，也不能让旧确认沿用。
    # 边界同样重取（项目可能已换正式授权版本），不沿用上一版存下来的值。
    payload["approved_boundary"] = _approved_boundary(conn, row.project_id)
    payload["major_dimensions"] = detect_major_dimensions(payload)

    new_version = row.version + 1
    conn.execute(
        text("UPDATE task_change_drafts SET version = :v, reason = :rs, "
             "reviewer_actor_id = :r, payload = CAST(:pl AS jsonb) WHERE change_id = :c"),
        {"v": new_version, "rs": payload.get("reason", row.reason),
         "r": reviewer_actor_id or row.reviewer_actor_id,
         "pl": canonical_json(payload), "c": change_id},
    )
    _emit_change_pending(conn, principal, change_id)
    audit(conn, principal, "edit_project_change", change_id, {"version": new_version})
    result = _change_result(conn, change_id)
    if idempotency_key:
        from .service import _save_receipt
        _save_receipt(conn, principal, idempotency_key, "edit_project_change",
                      change_id, fp, result_payload=result)
    return result


def _new_tasks_detail(conn: Any, row: Any) -> list[dict]:
    """变更详情里的**新增任务完整内容**：目标／输入／验收／分工 + 当前缺项。

    合同 §3 B 组：「补受控详情/预览返回新增任务完整合同与分工、当前版本/hash 和缺项，
    供 Reviewer 真正读取」。
    映射（client_ref → task_id）仍在**审计留痕**里，**不写回已审核 payload**。
    """
    from .service import _task_contract_gaps

    specs = list((row.payload or {}).get("new_tasks") or [])
    if not specs:
        return []
    org = row.organization_id
    mapping = {x.get("client_ref"): x.get("task_id") for x in _new_task_map(conn, row)}
    out: list[dict] = []
    for s in specs:
        shape = {
            "title": s.get("title"), "objective": s.get("objective"),
            "requirements": s.get("requirements") or [],
            "acceptance": s.get("acceptance") or [],
            # 2026-12-25：原来详情预览漏传 checklist，导致「预览说不缺、应用说缺」。
            "checklist": s.get("checklist") or [],
            "workstation_id": s.get("workstation_id"),
            "assigned_actor_id": s.get("responsible_actor_id"),
            "reviewer_actor_id": s.get("reviewer_actor_id"),
            # 详情预览也要按同一份口径算缺项，否则「预览说不缺、应用说缺」自相矛盾。
            "planned_end_date": s.get("planned_end_date"),
        }
        try:
            gaps, hard = _task_contract_gaps(conn, org, shape, s.get("client_ref") or "")
        except CubeError as exc:
            gaps, hard = [exc.message], []
        if hard:
            gaps = list(gaps) + list(hard)
        out.append({
            "client_ref": s.get("client_ref"),
            "task_id": mapping.get(s.get("client_ref")),
            "title": s.get("title"),
            "objective": s.get("objective"),
            "context": s.get("context"),
            "requirements": s.get("requirements") or [],
            "inputs": s.get("inputs") or [],
            "acceptance": s.get("acceptance") or [],
            "checklist": s.get("checklist") or [],
            "workstation_id": s.get("workstation_id"),
            "responsible_actor_id": s.get("responsible_actor_id"),
            "reviewer_actor_id": s.get("reviewer_actor_id"),
            "planned_end_date": s.get("planned_end_date"),
            "goal_type": s.get("goal_type"),
            "dependency_task_ids": s.get("dependency_task_ids") or [],
            "gaps": gaps,
        })
    return out


def _actor_name(conn: Any, actor_id: str | None) -> str | None:
    # 编号 -> 姓名。取不到就返回 None，让界面回退到显示编号而不是空。
    if not actor_id:
        return None
    return conn.execute(text("SELECT name FROM actors WHERE actor_id = :a"),
                        {"a": actor_id}).scalar()


def get_project_change(conn: Any, principal: Principal, change_id: str) -> dict:
    """变更详情：原内容 → 新内容、原因、受影响任务，供审核人真正比对。

    读权限比编辑/应用宽：**当前指定审核人本人、原作者、项目负责人**。
    审核人必须能看到自己被要求审核的那份原文（原要求 → 新要求、版本、
    内容哈希），否则前端预览拿不到哈希，审核入口根本点不动——
    这正是 N1/N2「先看再审」的前提。作者读自己写的变更也是合理读权限。
    只放宽读，编辑与应用仍是负责人。
    """
    row = conn.execute(text("SELECT * FROM task_change_drafts WHERE change_id = :c"),
                       {"c": change_id}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "变更不存在")
    from .auth import require_org

    require_org(conn, principal, row.organization_id)
    if principal.actor_id not in (row.reviewer_actor_id, row.author_actor_id):
        _require_project_manager(conn, principal, row.project_id)
    reviews = conn.execute(
        text("SELECT review_id, source_version, reviewer_actor_id, decision, reason, "
             "created_at FROM plan_reviews WHERE source_type = 'task_change' "
             "AND source_id = :c ORDER BY created_at"), {"c": change_id}
    ).all()
    return {
        "change_id": row.change_id, "project_id": row.project_id, "version": row.version,
        "status": row.status, "reason": row.reason,
        # A 组：作废后**正文与审核历史仍然可读**（合同：按原权限可读），
        # 这里只把作废事实如实带出来，界面据此显示「已作废」。
        "voided_at": row.voided_at.isoformat() if row.voided_at else None,
        "voided_by": row.voided_by,
        "void_reason": row.void_reason,
        "author_actor_id": row.author_actor_id,
        # 编号是给机器看的，人名才是给人看的（与任务详情一致）：
        # 拿不到姓名时前端只能显示编号，甚至被砍成后 6 位（「-agent」）。
        "author_name": _actor_name(conn, row.author_actor_id),
        "reviewer_actor_id": row.reviewer_actor_id,
        "reviewer_name": _actor_name(conn, row.reviewer_actor_id),
        "content_hash": content_hash(change_snapshot(row.project_id, row.version,
                                                     row.reviewer_actor_id, row.payload)),
        "items": row.payload.get("items", []),
        # B 组：变更详情要返回**新增任务完整内容**（目标/输入/验收/分工）与缺项，
        # 供审核人真正读到这份变更要加什么。旧 tasks 字段语义不变。
        "new_tasks": _new_tasks_detail(conn, row),
        # P1-1 §28：重大维度由服务端判定，且**预览与 apply／reauthorize 同一真源**。
        # 原来这里只读存好的 payload.major_dimensions，历史缺字段的草案在预览里
        # 显示「非重大」，到应用时却被重算拦下 —— 界面与闸门结论不一致。
        "major_dimensions": major_dimensions_of(row.payload or {}),
        # 2026-12-25：变更里的新增任务同样暴露实际前置/顺序/输入准备度与风险，评审界面与 MCP 同源。
        "task_plan": draft_plan_overview(task_change_new_payload(row, conn), conn, principal),
        "major_dimension_labels": [_MAJOR_LABELS.get(d, d)
                                   for d in major_dimensions_of(row.payload or {})],
        # 暴露服务端算出的「可信已批准版本边界」，供独立复核核对
        # 「边界内普通追加为何不需重授权」；None = 无可核实事实 → 保守重授权。
        "approved_boundary": (row.payload or {}).get("approved_boundary"),
        "project_patch": (row.payload or {}).get("project_patch") or {},
        "major_reauthorization": {
            "by": row.major_reauthorized_by,
            "at": row.major_reauthorized_at.isoformat() if row.major_reauthorized_at else None,
            "version": row.major_reauthorized_version,
            "valid_for_current_version": bool(
                row.major_reauthorized_by
                and int(row.major_reauthorized_version or -1) == int(row.version)
            ),
        },
        "reviews": [{"review_id": r.review_id, "source_version": r.source_version,
                     "reviewer_actor_id": r.reviewer_actor_id, "decision": r.decision,
                     "reason": r.reason,
                     "created_at": r.created_at.isoformat() if r.created_at else None}
                    for r in reviews],
    }


def reauthorize_project_change(conn: Any, principal: Principal, change_id: str,
                               expected_version: int) -> dict:
    """老板对**重大变更**（目标／人员分工／资源投入／预计结束日期）重新授权。

    与独立审核互相独立：审核人 accept 不能替代这一步，这一步也不能替代审核。
    - 权限：项目授权方（projects.owner_actor_id，发布时即立项授权人）或本公司管理员。
    - 版本绑定：确认的是**当前这一版**；之后任何编辑让 version +1，旧确认自动失效。
    - 记在草案的独立三列里，不进 payload（避免改动 content_hash 推翻已通过的审核）；
      **已应用历史不回写**（assert_draft_state 先卡 draft 态）。
    - 判定走 `major_dimensions_of` 与 apply／预览同源：从实际内容重算，
      **历史在途变更若 payload 没有 major_dimensions 但内容确是重大**，照样能授权
      （老实现只读存好的字段，这类草案会「既不能 apply 也不能授权」）。
    """
    from .auth import is_org_admin, require_org

    project_id = _lock_project_for_change(conn, change_id)
    row = _lock_source(conn, "task_change", change_id)
    require_org(conn, principal, row.organization_id)
    assert_draft_state("task_change", row, "不能再重新授权")
    dims = major_dimensions_of(row.payload or {})
    if not dims:
        raise CubeError("INVALID_ARGUMENT",
                        "这份变更不含目标／人员／资源／日期的重大改动，无需老板重新授权；"
                        "普通变更走现有独立审核即可")
    owner = conn.execute(
        text("SELECT owner_actor_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).scalar()
    if principal.actor_id != owner and not is_org_admin(principal):
        raise CubeError("FORBIDDEN",
                        "只有该项目的授权方（老板）或本公司管理员能重新授权重大变更；"
                        "独立审核人不能代替")
    if int(expected_version) != int(row.version):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"变更当前是第 {row.version} 版，重新授权要对当前版本"
            f"（expected_version={row.version}）",
        )
    conn.execute(
        text("UPDATE task_change_drafts SET major_reauthorized_by = :a, "
             "major_reauthorized_at = now(), major_reauthorized_version = :v "
             "WHERE change_id = :c"),
        {"a": principal.actor_id, "v": int(row.version), "c": change_id},
    )
    audit(conn, principal, "reauthorize_project_change", change_id,
          {"version": int(row.version), "dimensions": dims,
           "project_id": project_id})
    return {"change_id": change_id, "version": int(row.version),
            "major_dimensions": dims,
            "labels": [_MAJOR_LABELS[d] for d in dims],
            "reauthorized_by": principal.actor_id,
            "reauthorized_version": int(row.version)}


def _assert_major_reauthorized(row: Any) -> list[str]:
    """应用前的后端硬检查：重大变更必须同时有「独立审核通过」和「老板重授权」。

    判定统一走 `major_dimensions_of`（存的字段 + 从 items / **new_tasks** /
    project_patch 实际内容重算，取并集），与 reauthorize、get_project_change 同源：
    - 历史在途变更没带 `major_dimensions` 字段，不能因此绕过老板重授权；
    - 追加任务点名新责任/改资源时同样判重大（总控 #6886604196 裁决）。
    已应用的变更走不到这里（apply_project_change 先卡 draft 态），普通历史草案若重算不出
    重大维度则兼容放行；未应用重大草案按新规则确认。
    """
    dims = major_dimensions_of(row.payload or {})
    if not dims:
        return []
    labels = "、".join(_MAJOR_LABELS.get(d, d) for d in dims)
    if not row.major_reauthorized_by:
        raise CubeError(
            "FORBIDDEN",
            f"这份变更改变了已授权的{labels}，须先由老板重新授权："
            "调用 reauthorize_project_change(change_id, expected_version)；"
            "独立审核通过不能代替这一步",
        )
    if int(row.major_reauthorized_version or -1) != int(row.version):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"老板重新授权对应的是第 {row.major_reauthorized_version} 版，"
            f"变更现在是第 {row.version} 版；改稿之后需要重新授权",
        )
    return dims


def apply_project_change(conn: Any, principal: Principal, change_id: str,
                         expected_version: int,
                         idempotency_key: str | None = None) -> dict:
    """应用变更：需要该准确版本的独立 accept，且所有原任务基线仍成立。

    按固定 task_id 顺序在同一事务里锁定；任一基线冲突则**全不应用**。
    """
    # A 组：项目级锁先拿（固定锁序：**项目 → 变更 → 任务**），
    # 与归档／恢复共用同一把锁：归档条件判定与变更写入必须互斥。
    project_id = _lock_project_for_change(conn, change_id)
    row = _lock_source(conn, "task_change", change_id)
    # ── 固定顺序（总控 #6269455311 §1）：当前授权 → 完整指纹 → 回放 ──
    # 1) 当前授权：项目管理权。原来的判断在回放之后，于是**被撤销管理权限**的人
    #    还能凭原编号把已应用的变更结果读出来。
    _require_project_manager(conn, principal, row.project_id)
    # 2) 指纹含调用方本次真实意图的全部有效字段：expected_version 也是。
    fp = request_fingerprint("change", change_id, None,
                             {"applied": True, "expected_version": expected_version})
    if idempotency_key:
        # 同编号重试回放原结果。已经应用过的变更再次用同一编号来，
        # 不能再报「已应用」把调用方挡在门外——它要的只是「上次到底成没成」。
        from .service import _idempotent, _replay
        replayed = _idempotent(conn, principal, idempotency_key, "apply_project_change", fp)
        if replayed:
            return _replay(replayed, lambda: _change_result(conn, replayed["result_id"]))
    # 3) 状态与版本放在回放**之后**：先卡版本会把合法重试挡死。
    #    A 组：必须**明确是 draft 态**——已应用或已作废的变更都不能再应用。
    assert_draft_state("task_change", row, "不能再应用")
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT",
                        f"变更版本已变化：当前 {row.version}，请求 {expected_version}")
    # A 组：归档项目拒写（应用变更也是写）。项目行已锁，判定不会被并发归档插队。
    from .service import assert_project_writable

    assert_project_writable(conn, project_id, "应用任务变更")
    if row.reviewer_actor_id is None:
        raise CubeError("FORBIDDEN", "该变更尚未指定审核人")
    chash = content_hash(change_snapshot(row.project_id, row.version,
                                         row.reviewer_actor_id, row.payload))
    acc = conn.execute(
        text("SELECT 1 FROM plan_reviews WHERE source_type = 'task_change' "
             "AND source_id = :i AND source_version = :v AND content_hash = :h "
             "AND reviewer_actor_id = :a AND decision = 'accept' LIMIT 1"),
        {"i": change_id, "v": row.version, "h": chash, "a": row.reviewer_actor_id},
    ).one_or_none()
    if acc is None:
        raise CubeError("FORBIDDEN", "该版本还没有当前指定审核人的通过，不能应用")

    # P1-1 §28：独立审核**之后**再查老板重授权。两道门互相独立，
    # 顺序固定，缺任一个都不允许应用（普通变更不受影响）。
    major_dims = _assert_major_reauthorized(row)

    items = sorted(row.payload.get("items", []), key=lambda x: x["task_id"])
    tasks = []
    for it in items:                       # 固定顺序，避免并发锁顺序不一致
        t = conn.execute(text("SELECT * FROM tasks WHERE task_id = :t FOR UPDATE"),
                         {"t": it["task_id"]}).one_or_none()
        if t is None:
            raise CubeError("NOT_FOUND", f"任务不存在：{it['task_id']}")
        if t.requirements_version != it["base_requirements_version"]:
            raise CubeError(
                "VERSION_CONFLICT",
                f"任务 {it['task_id']} 的要求版本已变为 {t.requirements_version}，"
                f"本变更基于 {it['base_requirements_version']}；全批未应用，请重新读取后更新",
            )
        if t.status not in ("ready", "in_progress", "blocked"):
            # accepted/cancelled 不直接重写
            raise CubeError("INVALID_TRANSITION",
                            f"任务 {it['task_id']} 已完成或取消，请新建后续任务；本变更全批未应用")
        tasks.append((t, it))

    # ── B 组：同一项目经审追加任务 ──
    # 固定顺序（合同 §10.17.1）：先把新任务的 id **稳定地**分配好、依赖解析成真实 id，
    # 再用**同一套**判环逻辑把新任务当节点算进最终图，最后才落库。
    # 这样不会留下「先插依赖再校验」造成的不存在外键，也不会有半批。
    new_task_specs = sorted([dict(x) for x in (row.payload.get("new_tasks") or [])],
                             key=lambda x: x.get("client_ref") or "")
    planned_tasks: list[dict] = []
    ref_to_task_id: dict[str, str] = {}
    for spec in new_task_specs:
        tid = new_id("task")
        ref_to_task_id[spec["client_ref"]] = tid
        planned_tasks.append({**spec, "_task_id": tid})
    project_task_ids = _project_task_ids(conn, row.project_id)

    def _resolve(dep: str, owner: str) -> str:
        if dep in ref_to_task_id:
            return ref_to_task_id[dep]
        if dep in project_task_ids:
            return dep
        raise CubeError("INVALID_ARGUMENT", f"{owner} 的依赖 {dep} 不属于本项目")

    for spec in planned_tasks:
        spec["_deps"] = [_resolve(d, f"新任务 {spec['client_ref']}")
                         for d in (spec.get("dependency_task_ids") or [])]
    # 既有任务的依赖 patch 也可能指向本批新增任务：同样解析成真实 id。
    for it in items:
        deps = (it.get("patch") or {}).get("dependency_task_ids")
        if deps is None:
            continue
        it["patch"]["dependency_task_ids"] = [_resolve(d, f"任务 {it['task_id']}") for d in deps]

    # 落库之前按**本批替换后的最终图**判一次环：同批 A→B 与 B→A 逐项看旧图都合法，
    # 合起来才成环。放在写事务之前，保证「全成或全败」，不留半套依赖。
    _assert_batch_graph(conn, items, row.project_id,
                        extra_edges={s["_task_id"]: s["_deps"] for s in planned_tasks})

    # ── B 组：新增任务也要过**最低工作合同**（与发布同一份口径） ──
    # 草案允许没写完，但**应用**出来的每条任务必须能被执行、能被验收、能独立审核；
    # 缺项／自审／非法指派一律**整批拒绝**，不留任务、分工、成员残留。
    # `_require_reviewer_valid` 在 planning.py（模块顶部已导入），不在这三个里。
    from .service import (_collect_task_participants, _grant_project_memberships,
                          _task_contract_gaps)

    contract_gaps: list[str] = []
    for spec in planned_tasks:
        gap, hard = _task_contract_gaps(
            conn, principal.organization_id,
            {"title": spec.get("title"), "objective": spec.get("objective"),
             "requirements": spec.get("requirements") or [],
             "acceptance": spec.get("acceptance") or [],
             # ★ 2026-11-29 实测补：原来这里**漏了 checklist**，
             #   于是「检查项必须有完成标准」这道门禁在变更这条路径上等于不存在。
             #   实测证据：11-29 通过变更新建的两张卡，29 条检查项 details 全空
             #   —— 而同一批数据走发布路径会被 INCOMPLETE_PLAN 拦住。
             #   门禁落在共用函数里是对的，但**输入没给全，共用也白搭**。
             "checklist": spec.get("checklist") or [],
             "workstation_id": spec.get("workstation_id"),
             "assigned_actor_id": spec.get("responsible_actor_id"),
             "reviewer_actor_id": spec.get("reviewer_actor_id"),
             # ★ 2026-12-01：这里也得把 planned_end_date 传给共用校验。
             #   门禁落在共用函数里是对的，但**输入没给全，共用也白搭**——
             #   上面 checklist 那条就是前车之鉴（漏传 ⇒ 29 条空 details 混过变更路径）。
             "planned_end_date": spec.get("planned_end_date")},
            f"新增任务「{spec.get('title')}」（{spec.get('client_ref')}）")
        if hard:
            raise CubeError("FORBIDDEN", "；".join(hard))
        if gap:
            contract_gaps.append("；".join(gap))
    if contract_gaps:
        raise CubeError(
            "INCOMPLETE_PLAN",
            "这些新增任务还不能落地，以下每处都缺东西（改完再发一次）：\n"
            + "\n".join("· " + x for x in contract_gaps))
    # 成果审核人必须**明确**且独立（沿原代理链规则：不能与变更作者同一链）。
    for spec in planned_tasks:
        rev = spec.get("reviewer_actor_id")
        if rev:
            _require_reviewer_valid(conn, principal, principal.organization_id,
                                    rev, row.author_actor_id)
    # 成员资格：**先**按发布同一套「实际参与人」口径补进项目（本次变更已独立评审通过，
    # 由有权者授权），**再**落任务分工。顺序反了会卡在「必须是项目成员」上——
    # 真实的合法非项目成员就永远接不了单。
    participants = _collect_task_participants(
        conn, [{"assigned_actor_id": s.get("responsible_actor_id"),
                "reviewer_actor_id": s.get("reviewer_actor_id"),
                "workstation_id": s.get("workstation_id")} for s in planned_tasks])
    rejected = _grant_project_memberships(conn, principal.organization_id,
                                          row.project_id, participants,
                                          principal.actor_id)
    if rejected:
        raise CubeError("INVALID_ARGUMENT",
                        "这些身份不是本企业有效身份，不能被点名分工：" + "、".join(rejected))

    # ── B 组：落库新任务（同一事务；任一失败全批回滚，不留半批） ──
    # 顺序：**先落所有新任务的「任务行」**，再落清单／分工／成员资格／依赖，
    # 最后才改既有任务。既有任务的依赖可能指向本批新增任务——
    # 若新任务还没落库就先写依赖行，就会撞「不存在的外键」。
    created_new: list[dict] = []
    for spec in planned_tasks:
        tid = spec["_task_id"]
        conn.execute(
            text(
                """
                INSERT INTO tasks
                    (task_id, organization_id, milestone_id, title,
                     objective, context, requirements, inputs, acceptance,
                     workstation_id, assigned_actor_id, position,
                     planned_end_date, goal_type)
                VALUES (:tid, :oid, :mid, :title, :obj, :ctx,
                        CAST(:req AS jsonb), CAST(:inp AS jsonb), CAST(:acc AS jsonb),
                        :ws, :assignee, :pos, :planned_end, :goal_type)
                """
            ),
            {
                "tid": tid, "oid": principal.organization_id, "mid": spec["milestone_id"],
                "title": spec["title"], "obj": spec.get("objective"), "ctx": spec.get("context"),
                "req": canonical_json(spec.get("requirements") or []),
                "inp": canonical_json(spec.get("inputs") or []),
                "acc": canonical_json(spec.get("acceptance") or []),
                "ws": spec.get("workstation_id"),
                # 执行人：responsible_actor_id **规范映射**到既有发布校验所用的 assigned_actor_id。
                "assignee": spec.get("responsible_actor_id"),
                # 顺序：草案里写了就用（0.5 可插到两条之间）；
                # 没写就排到该里程碑最后。已发布任务的顺序不动。
                "pos": _resolve_new_task_position(conn, spec),
                # 预计结束日期：必填已由 _task_contract_gaps 保证，
                # 这里解析成 date 再落库，和发布侧同一个解析函数。
                "planned_end": _parse_planned_end_shared(spec.get("planned_end_date")),
                "goal_type": spec.get("goal_type"),
            },
        )
        capabilities.freeze_task_inputs(conn, principal, tid, spec.get("inputs") or [])
        created_new.append({"client_ref": spec["client_ref"], "task_id": tid})

    for spec in planned_tasks:
        tid = spec["_task_id"]
        for pos, item in enumerate(spec.get("checklist") or []):
            if isinstance(item, dict):
                body = (item.get("body") or "").strip()
                details = (item.get("details") or "").strip() or None
            else:
                body = "" if item is None else str(item)
                details = None
            conn.execute(
                text("INSERT INTO checklist_items (checklist_id, task_id, body, details, position) "
                     "VALUES (:c, :t, :b, :d, :p)"),
                {"c": new_id("chk"), "t": tid, "b": body, "d": details, "p": pos},
            )
        # 前置关系要先按**卡片声明的检查项**解析，之后才补沉淀那一条。
        # 顺序不能反：_sync_checklist_deps 要求实际条数与声明条数一致，
        # 先补就会多出一条、直接报「检查项数量与声明不一致」。
        _sync_checklist_deps(conn, tid, spec.get("checklist") or [])
        # 新增任务：同样补那条「知识沉淀判断」检查项（幂等）。
        from . import knowledge as _kn_c
        _kn_c.ensure_knowledge_checklist(conn, tid)
        # 分工：执行人与审核人都写进 task_assignments（没写就没人能领、没人能审）。
        # 审核人**不兜底继承**变更计划审核人：每条任务必须自己写明谁审成果。
        responsible = spec.get("responsible_actor_id")
        reviewer = spec.get("reviewer_actor_id")
        from .service import _require_assignable_actor

        for role, actor in (("responsible", responsible), ("reviewer", reviewer)):
            if not actor:
                continue
            _require_assignable_actor(conn, principal.organization_id, actor, row.project_id)
            conn.execute(
                text(
                    "INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
                    "SELECT :tid, :aid, :role, :g WHERE NOT EXISTS ("
                    "  SELECT 1 FROM task_assignments WHERE task_id = :tid AND actor_id = :aid "
                    "    AND role = :role AND revoked_at IS NULL)"
                ),
                {"tid": tid, "aid": actor, "role": role, "g": principal.actor_id},
            )
            # 补实际成员资格：点名的合法非项目成员也能读任务并领取（不扩成全企业授权）。
            # (成员资格已在上面按发布同一套口径统一补过；再补一次会变成两套会漂移的规则。)
        # 收件箱：变更新增任务时**点名**派给某人，也要通知到那个人。
        from . import inbox as _inbox_ca
        _new_task = conn.execute(
            text("SELECT task_id, organization_id, milestone_id, title, status FROM tasks WHERE task_id = :t"),
            {"t": tid},
        ).one()
        # Owner 2026-11-26 定死：只要有接收人就进收件箱，自派也不例外。
        if responsible:
            _inbox_ca.emit_task_assigned(
                conn, principal, task=_new_task,
                recipient_actor_id=responsible, project_id=row.project_id,
            )
        for dep in spec["_deps"]:
            conn.execute(
                text("INSERT INTO task_dependencies (task_id, depends_on) "
                     "VALUES (:t, :d) ON CONFLICT DO NOTHING"),
                {"t": tid, "d": dep},
            )

    applied = []
    for t, it in tasks:
        patch = it["patch"]
        sets, params = [], {"t": t.task_id}
        for key in ("title", "objective", "context", "workstation_id"):
            if key in patch:
                import json as _j
                val = patch[key]
                sets.append(f"{key} = :{key}")
                params[key] = val if val is not None else None
        for key in ("requirements", "inputs", "acceptance"):
            if key in patch:
                import json as _j
                sets.append(f"{key} = CAST(:{key} AS jsonb)")
                params[key] = _j.dumps(patch[key], ensure_ascii=False)
        if "inputs" in patch:
            capabilities.freeze_task_inputs(
                conn, principal, t.task_id, patch["inputs"] or [], t.requirements_version + 1,
            )
        if sets:
            conn.execute(text(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id = :t"), params)

        if "checklist" in patch:
            conn.execute(text("DELETE FROM checklist_items WHERE task_id = :t"), {"t": t.task_id})
            for pos, item in enumerate(patch["checklist"]):
                # 兼容旧写法（字符串），也支持对象 {body, details}。
                if isinstance(item, dict):
                    body = (item.get("body") or "").strip()
                    details = (item.get("details") or "").strip() or None
                else:
                    body = "" if item is None else str(item)
                    details = None
                conn.execute(
                    text("INSERT INTO checklist_items (checklist_id, task_id, body, details, position) "
                         "VALUES (:c, :t, :b, :d, :p)"),
                    {"c": new_id("chk"), "t": t.task_id, "b": body, "d": details, "p": pos},
                )
            # 改检查项是整表删除重写：删掉那条也会在这里被补回（不提供跳过开关）。
            from . import knowledge as _kn_c
            # 同一条规矩：先按卡片声明的检查项解析前置，再补沉淀那一条。
            _sync_checklist_deps(conn, t.task_id, patch["checklist"])
            _kn_c.ensure_knowledge_checklist(conn, t.task_id)

        if "dependency_task_ids" in patch:
            conn.execute(text("DELETE FROM task_dependencies WHERE task_id = :t"),
                         {"t": t.task_id})
            for dep in patch["dependency_task_ids"]:
                conn.execute(
                    text("INSERT INTO task_dependencies (task_id, depends_on) "
                     "VALUES (:t, :d) ON CONFLICT DO NOTHING"),
                    {"t": t.task_id, "d": dep},
                )

        # 改负责人/改审核人：旧角色置 revoked_at 留历史，新合法负责人独立新增。
        # 不连带撤 project_memberships 或全局 workstation_assignments，不删历史。
        if "responsible_actor_id" in patch:
            _swap_task_role(conn, t.task_id, "responsible", patch["responsible_actor_id"])
        if "reviewer_actor_id" in patch:
            _swap_task_role(conn, t.task_id, "reviewer", patch["reviewer_actor_id"])

        # 计划 §10.12 N2：**每个实际应用的本批受影响任务**，
        # requirements_version 与 task.version 各 +1 且只 +1。
        # 不再挂在「正文 sets 非空」条件下——只改依赖、只改清单、只改分工角色
        # 同样改变了任务合同，必须递增，否则同基线的第二份旧变更还能继续应用。
        # 放在本任务所有写入之后，组合改动也只增一次。
        conn.execute(
            text("UPDATE tasks SET requirements_version = requirements_version + 1, "
                 "version = version + 1, updated_at = now() WHERE task_id = :t"),
            {"t": t.task_id},
        )

        applied.append(t.task_id)

    # P1-1 §28：项目级「预计结束日期」与任务改动同事务落地。
    # 保留旧值／新值／理由／操作人，历史不覆盖，不再用直接 SQL 改日期。
    pp = (row.payload or {}).get("project_patch") or {}
    if "expected_end_date" in pp:
        old_date = conn.execute(
            text("SELECT expected_end_date FROM projects WHERE project_id = :p"),
            {"p": project_id},
        ).scalar()
        new_date = pp["expected_end_date"]
        conn.execute(
            text("UPDATE projects SET expected_end_date = CAST(:d AS DATE) "
                 "WHERE project_id = :p"),
            {"d": new_date, "p": project_id},
        )
        audit(conn, principal, "change_project_end_date", project_id,
              {"change_id": change_id,
               "old_expected_end_date": old_date.isoformat() if old_date else None,
               "new_expected_end_date": new_date,
               "reason": row.reason})

    conn.execute(
        text("UPDATE task_change_drafts SET status = 'applied', applied_at = now() "
             "WHERE change_id = :c"), {"c": change_id},
    )
    # 收件箱收口：这份变更已经被应用了，「等我应用」的提醒就该消失。
    # ★ 2026-11-28：限定 event_types —— 只关 change_ready_to_apply。
    #   原来只按对象匹配，会把同一对象下的其它通知一起关掉。
    from . import inbox as _inbox_ap
    _inbox_ap.resolve_by_subject(conn, subject_type="task_change",
                                 subject_ids=[change_id],
                                 event_types=[_inbox_ap.EVENT_CHANGE_READY_TO_APPLY],
                                 done_action="已应用")
    # 收件箱：变更已生效，被改到的人必须知道。变更会改目标/分工/要求，
    # 受影响的人原来一点消息都没有，只能自己发现「我的任务怎么变了」。
    from . import inbox as _inbox_ch
    for _tid in (applied or []):
        _row = conn.execute(
            text("SELECT task_id, organization_id, milestone_id, title "
                 "FROM tasks WHERE task_id = :t"), {"t": _tid},
        ).one_or_none()
        if _row is None:
            continue
        _resp = conn.execute(
            text("SELECT actor_id FROM task_assignments WHERE task_id = :t "
                 "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"),
            {"t": _tid},
        ).scalar()
        _inbox_ch.emit_change_applied(
            conn, principal, organization_id=row.organization_id,
            recipient_actor_id=_resp, project_id=row.project_id,
            change_id=change_id, task_id=_tid, task_title=_row.title,
        )
    audit(conn, principal, "apply_project_change", change_id,
          {"tasks": applied, "change_id": change_id, "new_tasks": created_new,
           "major_dimensions": major_dims})
    result = _change_result(conn, change_id)
    if idempotency_key:
        from .service import _save_receipt
        _save_receipt(conn, principal, idempotency_key, "apply_project_change",
                      change_id, fp, result_payload=result)
    return result


def _swap_task_role(conn: Any, task_id: str, role: str, new_actor: str | None) -> None:
    conn.execute(
        text("UPDATE task_assignments SET revoked_at = now() "
             "WHERE task_id = :t AND role = :r AND revoked_at IS NULL"),
        {"t": task_id, "r": role},
    )
    if new_actor:
        conn.execute(
            text("INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
                 "VALUES (:t, :a, :r, :g) ON CONFLICT DO NOTHING"),
            {"t": task_id, "a": new_actor, "r": role, "g": new_actor},
        )
