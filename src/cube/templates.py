# -*- coding: utf-8 -*-
"""模板机制：入库、确认、建影子（第二步）。

本模块只做一件事：让一条模板从「提交的结构」走到「可被套用的 confirmed 模板」。
**不做套用**（那是第三步），也不碰任务与项目。

三条铁律，与设计稿（第九版）一致：

1. **骨架是唯一来源**。能力引用只存在 structure 的 capability_keys 里；
   通用关系表是它的影子，每次保存从骨架整批重建，不做增量。
2. **保存前核对一致**。骨架键集合必须与关系表完全一致；不一致拒绝保存。
3. **两条来源两套确认**。平台兑换的由管理员写入即生效；公司自建的走独立评审。

为什么能力只存键不抄正文：改一次能力，所有引用它的模板同时生效，不会出现 N 份副本。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from . import capabilities
from .auth import (CubeError, Principal, audit, is_org_admin, new_id,
                   require_org, require_org_admin)

# ---------------------------------------------------------------- 封闭取值

# 与 store.py 的 CHECK 约束一一对应。两处都要有：
# 数据库兜底防脏数据，这里给**人话报错**——不然用户只看到 Postgres 的约束名。
DELIVERABLE_KINDS = ("code", "doc", "video", "design", "other")
SCALE_HINTS = ("days", "weeks", "months")
TEMPLATE_STATUSES = ("candidate", "confirmed", "disabled")

# 适用场景的最短字数。
# 为什么要有下限：它是 AI 判断「这个模板适不适合当前项目」的唯一文字依据，
# 写「通用」两个字等于没写，AI 只能瞎猜。20 字能说清一个场景。
SCENARIO_MIN_CHARS = 20

# 关系表里的固定值。写在这里而不是散落各处，改一处即可。
FROM_TYPE_TEMPLATE = "template"
TO_TYPE_CAPABILITY = "capability"
RELATION_REFERENCES = "references"


# ---------------------------------------------------------------- 结构校验

def _err(msg: str) -> CubeError:
    return CubeError("INVALID_ARGUMENT", msg)


def _str_list(value: Any, where: str) -> list[str]:
    """列表字段必须是数组；元素可以是字符串或对象，取文字。"""
    if value is None:
        return []
    if not isinstance(value, list):
        raise _err(f"{where} 必须是数组，现在是 {type(value).__name__}")
    out = []
    for item in value:
        if isinstance(item, str):
            if item.strip():
                out.append(item.strip())
        elif isinstance(item, dict):
            txt = item.get("text") or item.get("body") or item.get("value")
            if isinstance(txt, str) and txt.strip():
                out.append(txt.strip())
    return out


def _non_empty(item: Any) -> bool:
    """列表元素是不是「有内容」。字符串与对象两种写法都认。"""
    if isinstance(item, dict):
        return bool((item.get("text") or item.get("body") or item.get("value") or "").strip())
    if isinstance(item, str):
        return bool(item.strip())
    return item is not None


def validate_structure(structure: Any) -> tuple[list[str], list[str]]:
    """校验结构能不能解析成任务。

    返回 `(problems, warnings)`：
      · problems —— **硬错误**，空表示通过。不通过整批拒绝，不落地。
      · warnings —— **软提示**，不拦。粒度类问题（一条任务装太多事）走这里，
        硬拦会逼人为了过校验把一件完整的事硬拆成两半。

    为什么先全量收集再一次性报：一条一条试会让人反复改十几次；
    一次列全，改一遍就过。
    """
    problems: list[str] = []
    # 软提示：不拦，但要说出来（粒度类问题，硬拦会逼人硬拆）。
    warnings: list[str] = []
    if not isinstance(structure, dict):
        return [f"结构必须是对象，现在是 {type(structure).__name__}"], []

    milestones = structure.get("milestones")
    tasks = structure.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        problems.append("结构里没有 tasks（至少要有一条任务，否则套用后什么都生成不出来）")
        return problems, warnings
    if milestones is not None and not isinstance(milestones, list):
        problems.append(f"milestones 必须是数组，现在是 {type(milestones).__name__}")

    seen_refs: set[str] = set()
    deps: dict[str, list[str]] = {}
    for idx, task in enumerate(tasks, 1):
        where = f"第 {idx} 条任务"
        if not isinstance(task, dict):
            problems.append(f"{where}必须是对象，现在是 {type(task).__name__}")
            continue
        ref = (task.get("ref") or "").strip()
        if not ref:
            problems.append(f"{where}缺 ref（模板内临时键，依赖要用它引用）")
        elif ref in seen_refs:
            problems.append(f"{where}的 ref「{ref}」重复了（同一模板内 ref 必须唯一）")
        else:
            seen_refs.add(ref)
        if not (task.get("title") or "").strip():
            problems.append(f"{where}缺 title")
        if not (task.get("objective") or "").strip():
            problems.append(f"{where}缺 objective（套用时要落成任务目标）")
        # ── 三项硬规范（2026-12-03 加，Owner 定的）──────────────────────
        #
        # 为什么必须强制这三样：模板的用途是**把好做法固定下来**。
        # 原来只要求「结构能跑」——有标题有目标就能过，于是可以做出
        # 「有任务、但没人知道做到什么程度算过」的空壳模板，套用后才发现。
        # 发布侧本来就强制要验收，模板不强制就是前后不一：
        # 能存进去、却在发布时才报错，等于把问题推给了用模板的人。

        # 1) 要求：这条任务要做什么
        reqs = task.get("requirements") or []
        if not isinstance(reqs, list):
            problems.append(f"{where}的 requirements 必须是数组")
        elif not [x for x in reqs if _non_empty(x)]:
            problems.append(f"{where}缺 requirements（这条任务要求做到什么）")

        # 2) 验收：做到什么程度算过。**这条最要紧**，没有它等于没法验收。
        accs = task.get("acceptance") or []
        if not isinstance(accs, list):
            problems.append(f"{where}的 acceptance 必须是数组")
        elif not [x for x in accs if _non_empty(x)]:
            problems.append(
                f"{where}缺 acceptance（做到什么程度算过）——"
                "没有验收标准的任务套用后无法判定完成")

        # 3) 检查项：执行时逐条勾的动手步骤，每条必须带「做到什么算过」。
        checklist = task.get("checklist") or []
        if not isinstance(checklist, list):
            problems.append(f"{where}的 checklist 必须是数组")
        elif not checklist:
            problems.append(
                f"{where}没有 checklist（执行时逐条勾的步骤）——"
                "模板里的任务必须有检查项，否则执行人不知道从哪下手")
        else:
            for ci, item in enumerate(checklist, 1):
                if not isinstance(item, dict):
                    problems.append(f"{where}检查项第 {ci} 条必须是对象（要带 body 与 details）")
                    continue
                body = (item.get("body") or "").strip()
                details = (item.get("details") or "").strip()
                if not body:
                    problems.append(f"{where}检查项第 {ci} 条缺 body")
                if not details:
                    problems.append(f"{where}检查项第 {ci} 条缺 details（做到什么算过）")

            # 软提示：一条任务装太多事，说明该拆。不拦，但要说出来。
            # 为什么用提示不用拦：粒度取决于活本身，硬拦会逼人硬拆。
            if len(checklist) > 8:
                warnings.append(
                    f"{where}有 {len(checklist)} 条检查项，偏多——"
                    "一条任务装太多事，建议拆成两条任务")
        # 能力引用形状：对象必须带稳定键，required 只能是布尔；不能静默丢弃坏引用。
        cap_refs = task.get("capability_keys")
        if cap_refs is not None:
            if not isinstance(cap_refs, list):
                problems.append(f"{where}的 capability_keys 必须是数组")
            else:
                for ci, entry in enumerate(cap_refs, 1):
                    _k, _r, _err = _capability_ref(entry)
                    if _err:
                        problems.append(f"{where}能力引用第 {ci} 条：{_err}")
        # 声明了里程碑就必须指得对：写错会让套用后任务落错阶段，
        # 而落错不会报错，只在看板上看着别扭——最难发现的那类问题。
        ms_key = task.get("milestone")
        if ms_key is not None:
            ms_names = {(m.get("name") or "").strip() for m in (milestones or []) if isinstance(m, dict)}
            if isinstance(ms_key, int):
                if ms_key < 0 or ms_key >= len(milestones or []):
                    problems.append(f"{where}的 milestone 序号 {ms_key} 超出范围")
            elif isinstance(ms_key, str):
                if ms_key.strip() not in ms_names and not ms_key.strip().isdigit():
                    problems.append(
                        f"{where}的 milestone「{ms_key}」在 milestones 里不存在；"
                        "可写阶段名或序号，不写就放第一个阶段")

        deps[ref] = [d for d in (task.get("depends_on") or []) if isinstance(d, str)]

    # 依赖必须指向本模板内已声明的 ref，且不能成环。
    for ref, parents in deps.items():
        for p in parents:
            if p not in seen_refs:
                problems.append(f"任务「{ref}」依赖的「{p}」在模板里不存在")
    cycle = _find_cycle(deps)
    if cycle:
        problems.append("任务依赖成环：" + " → ".join(cycle))
    return problems, warnings


def _find_cycle(deps: dict[str, list[str]]) -> list[str]:
    """找一条依赖环。返回环上的 ref 序列，无环返回空。"""
    WHITE, GREY, BLACK = 0, 1, 2
    color = {k: WHITE for k in deps}
    stack: list[str] = []

    def visit(node: str) -> list[str]:
        color[node] = GREY
        stack.append(node)
        for parent in deps.get(node, []):
            if parent not in color:
                continue
            if color[parent] == GREY:
                i = stack.index(parent)
                return stack[i:] + [parent]
            if color[parent] == WHITE:
                found = visit(parent)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return []

    for node in list(deps):
        if color[node] == WHITE:
            found = visit(node)
            if found:
                return found
    return []


def _capability_ref(entry: Any) -> tuple[str | None, bool, str | None]:
    """归一能力引用：旧字符串视为可选；对象只认 stable_key/id + required(bool)。"""
    if isinstance(entry, str):
        key = entry.strip()
        return (key, False, None) if key else (None, False, "能力键不能为空字符串")
    if isinstance(entry, dict):
        extra = set(entry) - {"stable_key", "id", "required"}
        if extra:
            return None, False, "不认识的字段：%s（只认 stable_key / required）" % sorted(extra)
        key = str(entry.get("stable_key") or entry.get("id") or "").strip()
        if not key:
            return None, False, "缺 stable_key（能力稳定键）"
        required = entry.get("required", False)
        if not isinstance(required, bool):
            return None, False, "required 必须是 true 或 false"
        return key, required, None
    return None, False, "只能是稳定键字符串或 {stable_key, required} 对象"


def collect_capability_keys(structure: dict) -> list[str]:
    """从骨架里收集全部能力稳定键（去重，保持出现顺序）。"""
    keys: list[str] = []
    for task in structure.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        for entry in task.get("capability_keys") or []:
            key, _required, err = _capability_ref(entry)
            if err is None and key and key not in keys:
                keys.append(key)
    return keys



# ---------------------------------------------------------------- 能力键校验

def _missing_capabilities(conn: Any, organization_id: str, keys: list[str]) -> list[str]:
    """返回本地找不到的能力稳定键。明确报缺哪一条，不静默跳过。"""
    if not keys:
        return []
    rows = conn.execute(
        text("SELECT stable_key FROM capabilities WHERE organization_id = :o "
             "AND stable_key IS NOT NULL"),
        {"o": organization_id},
    ).all()
    have = {r.stable_key for r in rows}
    return [k for k in keys if k not in have]


# ---------------------------------------------------------------- 影子关系

def rebuild_shadow_links(conn: Any, principal: Principal, template_id: str,
                        organization_id: str, capability_keys: list[str]) -> dict:
    """从骨架整批重建该模板的关系行。

    为什么整批重建而不是增量：骨架是唯一来源。增量要自己算「哪些新增、
    哪些该删」，算错就漂；整批重建不可能漏写。一个模板几十条顶天，成本可忽略。

    为什么按软删口径：已撤销的关系要留痕。做法是——
    已有的有效关系保留；骨架里没有的置 revoked_at；骨架里新增的插入。
    这样「删旧写新」不丢历史，也不违反关系表的软删设计。
    """
    rows = conn.execute(
        text("SELECT link_id, to_id FROM knowledge_links "
             "WHERE organization_id = :o AND from_type = :ft AND from_id = :fid "
             "AND to_type = :tt AND relation = :rel AND revoked_at IS NULL"),
        {"o": organization_id, "ft": FROM_TYPE_TEMPLATE, "fid": template_id,
         "tt": TO_TYPE_CAPABILITY, "rel": RELATION_REFERENCES},
    ).all()
    existing = {r.to_id: r.link_id for r in rows}
    want = set(capability_keys)

    added, kept, revoked = 0, 0, 0
    # 1) 骨架里有、关系表没有 → 插入
    for key in capability_keys:
        if key in existing:
            kept += 1
            continue
        conn.execute(
            text("INSERT INTO knowledge_links "
                 "(link_id, organization_id, from_type, from_id, to_type, to_id, "
                 " relation, created_by) "
                 "VALUES (:lid, :o, :ft, :fid, :tt, :tid, :rel, :by)"),
            {"lid": new_id("link"), "o": organization_id,
             "ft": FROM_TYPE_TEMPLATE, "fid": template_id,
             "tt": TO_TYPE_CAPABILITY, "tid": key,
             "rel": RELATION_REFERENCES, "by": principal.actor_id},
        )
        added += 1
    # 2) 关系表里有、骨架里没有 → 软删（不物理删除，留痕）
    for key, link_id in existing.items():
        if key in want:
            continue
        conn.execute(
            text("UPDATE knowledge_links SET revoked_at = now(), revoked_by = :by "
                 "WHERE link_id = :lid"),
            {"lid": link_id, "by": principal.actor_id},
        )
        revoked += 1
    return {"added": added, "kept": kept, "revoked": revoked}


def shadow_keys(conn: Any, organization_id: str, template_id: str) -> set[str]:
    """关系表里当前有效的能力键集合。"""
    rows = conn.execute(
        text("SELECT to_id FROM knowledge_links "
             "WHERE organization_id = :o AND from_type = :ft AND from_id = :fid "
             "AND to_type = :tt AND relation = :rel AND revoked_at IS NULL"),
        {"o": organization_id, "ft": FROM_TYPE_TEMPLATE, "fid": template_id,
         "tt": TO_TYPE_CAPABILITY, "rel": RELATION_REFERENCES},
    ).all()
    return {r.to_id for r in rows}


# ---------------------------------------------------------------- 提交与确认

def _load_template(conn: Any, template_id: str) -> Any:
    row = conn.execute(
        text("SELECT template_id, organization_id, stable_key, title, scenario, "
             "status, ext_version, int_revision, version_seq, structure, "
             "platform_code, created_by, confirmed_by "
             "FROM project_templates WHERE template_id = :t"),
        {"t": template_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "模板不存在")
    return row


def submit_template(conn: Any, principal: Principal, *, stable_key: str, title: str,
                    scenario: str, structure: Any, deliverable_kind: str | None = None,
                    scale_hint: str | None = None, ext_version: str = "",
                    platform_code: str | None = None,
                    idempotency_key: str | None = None) -> dict:
    """提交一条模板候选。**校验不过整批拒绝，不落地。**

    五件事一次全查，把问题列全再报（一条一条试会让人改十几次）：
      1. 结构能解析成任务      4. 依赖不成环
      2. 能力键本地都能找到    5. scenario 达标
      3. 检查项都带 details
    """
    stable_key = (stable_key or "").strip()
    title = (title or "").strip()
    scenario = (scenario or "").strip()
    if not stable_key:
        raise _err("缺 stable_key（跨企业一致的语义键，如 software-delivery）")
    if not title:
        raise _err("缺 title")
    if len(scenario) < SCENARIO_MIN_CHARS:
        raise _err(
            "适用场景太短（%d 字，至少 %d 字）。它是 AI 判断「这个模板适不适合"
            "当前项目」的唯一文字依据，写「通用」等于没写。"
            % (len(scenario), SCENARIO_MIN_CHARS)
        )
    if deliverable_kind is not None and deliverable_kind not in DELIVERABLE_KINDS:
        raise _err("deliverable_kind 只能是 %s" % "/".join(DELIVERABLE_KINDS))
    if scale_hint is not None and scale_hint not in SCALE_HINTS:
        raise _err("scale_hint 只能是 %s" % "/".join(SCALE_HINTS))

    problems, warnings = validate_structure(structure)
    capability_keys = collect_capability_keys(structure) if isinstance(structure, dict) else []
    missing = _missing_capabilities(conn, principal.organization_id, capability_keys)
    if missing:
        problems.append("引用的能力本地找不到（按 stable_key 查）：" + "、".join(missing))
    if problems:
        raise CubeError("INVALID_ARGUMENT", "模板校验不通过，整批未入库：\n- " + "\n- ".join(problems))

    # 版本号：同一 (企业, stable_key) 下取最大 version_seq 再 +1，保证排序可比。
    seq = conn.execute(
        text("SELECT COALESCE(MAX(version_seq), 0) FROM project_templates "
             "WHERE organization_id = :o AND stable_key = :k"),
        {"o": principal.organization_id, "k": stable_key},
    ).scalar() or 0
    # 先查重再插入：唯一索引会拦，但报错是数据库原文（ux_templates_version /
    # duplicate key），人看不懂「为什么这条不能进」。这里提前给一句人话，
    # 索引仍作为最后一道兜底（并发下先查后插仍可能撞，那时才落数据库报错）。
    dup = conn.execute(
        text("SELECT template_id FROM project_templates "
             "WHERE organization_id = :o AND stable_key = :k "
             "AND ext_version = :ev AND int_revision = 0"),
        {"o": principal.organization_id, "k": stable_key, "ev": ext_version or ""},
    ).one_or_none()
    if dup is not None:
        raise CubeError(
            "CONFLICT",
            "这个版本的模板已经存在了（stable_key=%s，外部版本=%s）。\n"
             "同一企业同一模板的同一版本只能有一条；要改内容请另提新版本"

             % (stable_key, ext_version or "（空）"),
        )

    template_id = new_id("tpl")
    conn.execute(
        text("INSERT INTO project_templates "
             "(template_id, organization_id, platform_code, stable_key, title, scenario, "
             " deliverable_kind, scale_hint, structure, ext_version, int_revision, "
             " version_seq, status, created_by) "
             "VALUES (:tid, :o, :pc, :k, :ti, :sc, :dk, :sh, CAST(:st AS jsonb), "
             "        :ev, 0, :seq, 'candidate', :by)"),
        {"tid": template_id, "o": principal.organization_id, "pc": platform_code,
         "k": stable_key, "ti": title, "sc": scenario,
         "dk": deliverable_kind, "sh": scale_hint,
         "st": json.dumps(structure, ensure_ascii=False),
         "ev": ext_version or "", "seq": int(seq) + 1,
         "by": principal.actor_id},
    )
    # **提交时就建影子**（2026-12-02 修，评审指出的阻断性回归）。
    #
    # 为什么必须在提交时建：影子是骨架的投影，「影子 == 骨架」应该是常态。
    # 原来只在确认时才建，于是第一次确认时「核对（重建前）」拿到的影子是空集，
    # 与骨架必然不等 ⇒ 任何带能力键的模板第一次确认都被拒，入库流程整个走不通。
    # 我上一版把核对从「重建后」挪到「重建前」修对了方向，却造出了这个回归。
    shadow = rebuild_shadow_links(conn, principal, template_id,
                                  principal.organization_id, capability_keys)

    audit(conn, principal, "submit_template", template_id,
          {"stable_key": stable_key, "capability_keys": capability_keys,
           "shadow": shadow})
    result = {"template_id": template_id, "status": "candidate",
              "version_seq": int(seq) + 1, "shadow": shadow}
    # 软提示随结果返回：不拦，但让人看得见「这条任务可能装太多事」。
    if warnings:
        result["warnings"] = warnings
    return result


def confirm_template(conn: Any, principal: Principal, template_id: str,
                     *, from_platform: bool = False,
                     idempotency_key: str | None = None) -> dict:
    """确认一条模板。**两条来源两套规矩**：

    · 平台兑换（from_platform=True）：本企业管理员写入即生效，不需独立评审。
      理由：写这份模板的人是平台，管理员不是写的人，天然独立。
    · 公司自建（from_platform=False）：走独立评审。本函数只负责在**已有**
      评审通过的前提下改状态——评审本身由 plan_reviews 那套管。

    两条路径都必须做同一件事：**从骨架建影子并核对一致**。
    """
    row = _load_template(conn, template_id)
    require_org(conn, principal, row.organization_id)
    if row.status == "confirmed":
        raise CubeError("INVALID_TRANSITION", "这条模板已经确认过了")
    if row.status == "disabled":
        # 停用的不能再确认，但要说清「怎么恢复」——只会报「不能」等于把人堵死。
        # 恢复方式：提一条同 stable_key 的新版本再确认，确认时旧版会被自动停用。
        raise CubeError(
            "INVALID_TRANSITION",
            "已停用的模板不能直接确认。要重新启用，请提一条同模板键的新版本"
            "（stable_key 相同），确认新版本后它就是在用的那一版，这一版留在历史里。",
        )

    if from_platform:
        if not is_org_admin(principal):
            raise CubeError("FORBIDDEN", "平台兑换的模板由本企业管理员写入生效")
    else:
        if principal.actor_id == row.created_by:
            raise CubeError("FORBIDDEN", "公司自建模板不能由提交人自己确认")
        require_org_admin(principal, "确认公司自建模板")

    structure = row.structure
    if isinstance(structure, str):
        structure = json.loads(structure)
    capability_keys = collect_capability_keys(structure or {})

    # 确认前**重新校验一遍结构**：提交到确认之间有窗口，结构可能被改坏。
    # 不重校验的话，一条提交时合法、后被动过手脚的模板会直接进 confirmed。
    problems, _warn = validate_structure(structure or {})
    missing = _missing_capabilities(conn, row.organization_id, capability_keys)
    if missing:
        problems.append("引用的能力本地已找不到：" + "、".join(missing))
    if problems:
        raise CubeError("INVALID_ARGUMENT",
                        "确认前校验不通过，模板不能生效：\n- " + "\n- ".join(problems))

    # **一致性核对必须在重建之前做。**
    #
    # 为什么（评审实测纠正，2026-12-02）：原来写成「先重建、再核对」，
    # 而重建本身就会把多余的软删、缺失的补上 —— 于是核对永远通过，
    # 那段 CONFLICT 分支**根本走不到**。人为制造的不一致不会「被拒」，
    # 而是被静默修好。方向反了：验收要的是「制造不一致能被拒」。
    # 核对只拦「关系表里有、骨架里没有」的多余行 —— 那才是真不一致。
    #
    # 为什么不再拦「骨架有、关系表没有」：那是**缺行**，缺行交给下面的重建补齐就是对的。
    # 上一版两边都拦，于是任何第一次确认（影子尚未建过）都会被判成不一致，
    # 把正常路径堵死 —— 评审实测发现的阻断性回归。
    before = shadow_keys(conn, row.organization_id, template_id)
    extra = sorted(before - set(capability_keys))
    if extra:
        raise CubeError(
            "CONFLICT",
            "关系表里有骨架里没有的能力引用，拒绝确认（先清掉多余行再确认）：%s\n"
            "  骨架里的能力键：%s"
            % (extra, sorted(capability_keys) or "无"),
        )

    # 核对通过才重建（重建是幂等的对齐动作，此时应该什么都不用改）。
    shadow = rebuild_shadow_links(conn, principal, template_id,
                                  row.organization_id, capability_keys)

    # 核对一致：骨架键集合必须与关系表完全一致。
    # 为什么保存前一定要核：影子是骨架的投影，两者不一致说明写入漏了，
    # 而漏写不会报错，只会在「能力升级要反查引用」时才发现。
    # 重建后再查一次：此时必须完全一致，否则说明重建逻辑自己漏了。
    actual = shadow_keys(conn, row.organization_id, template_id)
    if actual != set(capability_keys):
        raise CubeError(
            "CONFLICT",
            "重建后仍不一致，说明重建逻辑有缺陷：骨架 %s / 关系表 %s"
            % (sorted(capability_keys), sorted(actual)),
        )

    # **同一模板只能有一个在用版本**（2026-12-03 Owner 定）。
    #
    # 为什么确认时必须顺手停用旧版：模板改一版就多一行，「确认」原本只管自己那一行。
    # 于是 v3 确认后 v2 还是 confirmed ⇒ 两个版本同时在用 ⇒
    # AI 起草时看到两条同名模板，挑一条套，另一条的改进永远用不上。
    # 数据库有部分唯一索引兜底（ux_templates_single_confirmed），
    # 但索引报错是数据库原文，人看不懂；这里先停用旧版，给的是正常路径。
    #
    # 停用而不是删除：已套用旧版的项目还要能回答「当初用的是哪一版」。
    superseded = conn.execute(
        text("SELECT template_id, version_seq FROM project_templates "
             "WHERE organization_id = :o AND stable_key = :k "
             "AND status = 'confirmed' AND template_id <> :t"),
        {"o": row.organization_id, "k": row.stable_key, "t": template_id},
    ).all()
    if superseded:
        conn.execute(
            text("UPDATE project_templates SET status = 'disabled', updated_at = now() "
                 "WHERE organization_id = :o AND stable_key = :k "
                 "AND status = 'confirmed' AND template_id <> :t"),
            {"o": row.organization_id, "k": row.stable_key, "t": template_id},
        )

    conn.execute(
        text("UPDATE project_templates SET status = 'confirmed', confirmed_by = :by, "
             "updated_at = now() WHERE template_id = :t"),
        {"by": principal.actor_id, "t": template_id},
    )
    audit(conn, principal, "confirm_template", template_id,
          {"from_platform": from_platform, "capability_keys": capability_keys,
           "shadow": shadow,
           # 停用了哪些旧版：审计要能回答「这一次确认动了别的东西没有」。
           "superseded": [{"template_id": s.template_id, "version_seq": s.version_seq}
                          for s in superseded]})
    return {"template_id": template_id, "status": "confirmed",
            "from_platform": from_platform, "shadow": shadow,
            "shadow_before_rebuild": sorted(before),
            "capability_keys": capability_keys,
            "superseded": [{"template_id": s.template_id, "version_seq": s.version_seq}
                           for s in superseded]}


def disable_template(conn: Any, principal: Principal, template_id: str) -> dict:
    """停用模板。**不做物理删除**，只置 disabled。

    为什么：已套用它的项目还要能回答「当初用的是哪一版、叫什么」；
    物理删掉项目那边就只剩一个查不到的编号。
    """
    row = _load_template(conn, template_id)
    require_org(conn, principal, row.organization_id)
    require_org_admin(principal, "停用模板")
    if row.status == "disabled":
        raise CubeError("INVALID_TRANSITION", "这条模板已经是停用状态")
    conn.execute(
        text("UPDATE project_templates SET status = 'disabled', updated_at = now() "
             "WHERE template_id = :t"),
        {"t": template_id},
    )
    audit(conn, principal, "disable_template", template_id, {})
    return {"template_id": template_id, "status": "disabled"}


def list_available_templates(conn: Any, principal: Principal,
                             include_unconfirmed: bool = False,
                             include_disabled: bool = False) -> dict:
    """本公司模板清单。**一个模板只出现一行**（按 stable_key 归并）。

    为什么必须归并（2026-12-03，Owner 指出）：模板是**同一份东西的多个版本**，
    库里按 (组织, stable_key, 外部版本, 内部改版) 存成多行。
    实测生产库：短视频模板 3 行（v3 在用、v2 停用、v1 停用），
    网页上一列出来就是三条几乎同名的卡 —— 人看到会以为公司有三份不同的模板。
    所以**列表按 stable_key 归并，只显示当前有效那一版**，版本号留在行上。

    「当前有效版本」怎么定：confirmed > candidate > version_seq 最大的。
    也就是说只要有一版在用，就显示在用的那一版；一版都没确认时才显示最新候选。

    **默认只有 confirmed 会出现**（AI 起草时看的就是这一份，口径不变）：

    · include_unconfirmed=True 且是管理员 → 候选也列出来（待审稿）；
    · include_disabled=True 且是管理员 → **停用的也列出来**。

    停用为什么默认不显示（2026-12-03 Owner 定）：停用 = 这份模板不再用来干活，
    它留在库里只是为了回答「当初某某项目套的是哪一版」。混在可用清单里，
    人分不清哪个能用，AI 也可能拿去套。要看它就显式勾一下。

    这两个开关都不扩大权限：非管理员传了也只拿到 confirmed。
    """
    admin = is_org_admin(principal)
    show_candidate = bool(include_unconfirmed) and admin
    show_disabled = bool(include_disabled) and admin

    # 一次把本企业模板全读出来（几十份量级，不做检索也不做分页）。
    # **不能先按状态过滤再查**：那样子正在显示时 version_count 会少算，
    # 人会以为「这模板只有一版」，而实际有两版停用的历史。
    rows = conn.execute(
        text("SELECT template_id, stable_key, title, scenario, deliverable_kind, "
             "scale_hint, ext_version, int_revision, version_seq, status, structure "
             "FROM project_templates "
             "WHERE organization_id = :o "
             "ORDER BY version_seq DESC, title"),
        {"o": principal.organization_id},
    ).all()

    # 按 stable_key 归并。同一 stable_key 内挑「当前有效」那一版：
    # 状态优先级 confirmed(0) > candidate(1) > disabled(2)，同状态取 version_seq 大的。
    RANK = {"confirmed": 0, "candidate": 1, "disabled": 2}
    best: dict[str, Any] = {}
    for r in rows:
        key = r.stable_key or r.template_id
        prev = best.get(key)
        if prev is None or (RANK.get(r.status, 9), -int(r.version_seq or 0)) < \
                (RANK.get(prev.status, 9), -int(prev.version_seq or 0)):
            best[key] = r
    # 版本数按 stable_key 数（含停用的历史版本），不受过滤影响。
    ver_count: dict[str, int] = {}
    ver_list: dict[str, list[dict]] = {}
    for r in rows:
        key = r.stable_key or r.template_id
        ver_count[key] = ver_count.get(key, 0) + 1
        ver_list.setdefault(key, []).append(
            {"template_id": r.template_id, "version_seq": r.version_seq,
             "status": r.status, "ext_version": r.ext_version or ""})

    out = []
    for key, r in best.items():
        # 显示过滤放在归并**之后**：一个模板只要有在用那一版，
        # 就归到 confirmed 这一类，不因为「还有别的版本停用」被藏掉。
        if r.status == "candidate" and not show_candidate:
            continue
        if r.status == "disabled" and not show_disabled:
            continue
        st = r.structure
        if isinstance(st, str):
            st = json.loads(st)
        tasks = (st or {}).get("tasks") or []
        milestones = (st or {}).get("milestones") or []
        item = {
            "template_id": r.template_id, "stable_key": r.stable_key,
            "title": r.title, "scenario": r.scenario, "status": r.status,
            "deliverable_kind": r.deliverable_kind, "scale_hint": r.scale_hint,
            "ext_version": r.ext_version, "int_revision": r.int_revision,
            "version_seq": r.version_seq,
            "milestone_count": len(milestones), "task_count": len(tasks),
            # 有几个版本（含停用的历史版）。行上写「共 N 版」，
            # 让人知道这东西被改过几次，而不是假装只有一版。
            "version_count": ver_count.get(key, 1),
        }
        # 版本明细只给管理员：普通成员看到一堆停用版本只会困惑。
        if admin and ver_count.get(key, 1) > 1:
            item["versions"] = sorted(ver_list.get(key, []),
                                      key=lambda v: -int(v.get("version_seq") or 0))
        out.append(item)

    # 在用在前，待确认次之，停用最后；同类按标题。
    ORDER = {"confirmed": 0, "candidate": 1, "disabled": 2}
    out.sort(key=lambda t: (ORDER.get(t["status"], 9), t["title"] or ""))
    return {"templates": out, "total": len(out)}


def template_usage_stats(conn: Any, principal: Principal,
                         stable_key: str) -> dict:
    """一个模板（按 stable_key）被套用过几次、每次落在哪个项目、结果如何。

    **为什么要有这个**（2026-12-03 Owner 指出）：模板页原来只是说明书 ——
    只回答「模板长什么样」，回答不了「用过没有、用出来什么结果」。
    而一个要卖的产品，后者才是人点进来的原因：他想知道值不值得用。

    数据本来就存在 `project_template_usage`（发布那一刻固化，模板改版也不动它），
    只是从来没有读出口，所以网页上一个字都看不到。

    **按 stable_key 累计而不是按 template_id**：同一个模板改版后 template_id 会变，
    但人关心的是「这套做法用过几次」，不是「这个编号用过几次」。

    可见范围：只数**当前身份看得见的项目**（是项目成员且未撤权）。
    管理员能看全部。看不见的项目用了它，不会在这个数字里泄露出去 ——
    「用过 5 次」但只能列 2 个项目明细，会让人以为数据丢了，所以两个数字都不含看不见的。
    """
    admin = is_org_admin(principal)
    params: dict[str, Any] = {"o": principal.organization_id, "k": stable_key}
    where = ""
    if not admin:
        where = (" AND EXISTS (SELECT 1 FROM project_memberships pm "
                 "WHERE pm.project_id = u.project_id AND pm.actor_id = :aid "
                 "AND pm.revoked_at IS NULL)")
        params["aid"] = principal.actor_id
    rows = conn.execute(
        text(
            "SELECT u.usage_id, u.project_id, u.template_id, u.template_title, "
            "       u.ext_version, u.int_revision, u.selected_at, "
            "       p.name AS project_name, p.archived_at, "
            "       (SELECT count(*) FROM milestones m JOIN tasks t "
            "          ON t.milestone_id = m.milestone_id "
            "         WHERE m.project_id = u.project_id) AS task_total, "
            "       (SELECT count(*) FROM milestones m JOIN tasks t "
            "          ON t.milestone_id = m.milestone_id "
            "         WHERE m.project_id = u.project_id AND t.status = 'accepted') AS task_accepted "
            "FROM project_template_usage u "
            "LEFT JOIN projects p ON p.project_id = u.project_id "
            "JOIN project_templates pt ON pt.template_id = u.template_id "
            "WHERE u.organization_id = :o AND pt.stable_key = :k" + where +
            " ORDER BY u.selected_at DESC LIMIT 20"
        ),
        params,
    ).all()
    total = conn.execute(
        text("SELECT count(*) FROM project_template_usage u "
             "JOIN project_templates pt ON pt.template_id = u.template_id "
             "WHERE u.organization_id = :o AND pt.stable_key = :k" + where),
        params,
    ).scalar() or 0
    recent = []
    for r in rows:
        recent.append({
            "usage_id": r.usage_id,
            "project_id": r.project_id,
            "project_name": r.project_name or "（项目已不可见）",
            "archived": bool(r.archived_at),
            "template_title": r.template_title,
            "ext_version": r.ext_version or "",
            "selected_at": r.selected_at.isoformat() if r.selected_at else None,
            "task_total": int(r.task_total or 0),
            "task_accepted": int(r.task_accepted or 0),
        })
    return {"stable_key": stable_key, "usage_count": int(total), "recent": recent}



def get_template_detail(conn: Any, principal: Principal, template_id: str) -> dict:
    """一条模板的完整内容，给网页看板用。

    **为什么必须单独一个读入口**（2026-12-03）：模板机制三步都验收上线了，
    AI 能套用、能列清单，但**人打开网页什么都看不到** ——
    只有 MCP 侧有 list_available_templates，网页侧没有对应页面，
    客户视角里这个功能等于不存在。要让人看见，就必须能读出结构正文。

    可见范围（不是全给，也不是全不给）：
      · confirmed —— 全体成员可读。它已经是要被套用的东西，本来就该人人看得见；
      · candidate / disabled —— 只有本企业管理员可读。
        candidate 还没被独立确认，正文属于「待审稿」；disabled 是停用留存，
        给管理员查历史用，普通成员看到只会困惑「为什么有个不能用的模板」。

    返回结构里的每条任务都带上要求/验收/检查项 —— 这三样是 v1.5.2 起的硬规范，
    人在网页上要能逐条核对「这个模板干活时到底要做到什么」。
    """
    row = _load_template(conn, template_id)
    require_org(conn, principal, row.organization_id)
    if row.status != "confirmed" and not is_org_admin(principal):
        raise CubeError("FORBIDDEN", "只有已确认的模板对所有成员可见；候选与停用的仅管理员可看")

    structure = row.structure
    if isinstance(structure, str):
        structure = json.loads(structure)
    if not isinstance(structure, dict):
        structure = {}

    milestones = [m for m in (structure.get("milestones") or []) if isinstance(m, dict)]
    tasks = [t for t in (structure.get("tasks") or []) if isinstance(t, dict)]

    # 任务按自己声明的阶段归位，与套用时的归位口径**同一套**——
    # 网页上看到的阶段划分必须和真正套用后生成的一致，否则人看的是假样子。
    name_to_idx = {}
    for i, m in enumerate(milestones):
        nm = (m.get("name") or "").strip()
        if nm:
            name_to_idx[nm] = i
    buckets: list[list[dict]] = [[] for _ in milestones] or [[]]
    for t in tasks:
        key = t.get("milestone")
        idx = 0
        if isinstance(key, int) and 0 <= key < len(milestones):
            idx = key
        elif isinstance(key, str):
            k = key.strip()
            if k.isdigit() and int(k) < len(buckets):
                idx = int(k)
            elif k in name_to_idx:
                idx = name_to_idx[k]
        if not buckets:
            buckets = [[]]
        item = {
            "ref": t.get("ref") or "",
            "title": t.get("title") or "未命名任务",
            "objective": t.get("objective") or "",
            "requirements": [x for x in (t.get("requirements") or []) if isinstance(x, str)],
            "acceptance": [x for x in (t.get("acceptance") or []) if isinstance(x, str)],
            "checklist": [
                {"body": (c or {}).get("body") or "", "details": (c or {}).get("details") or ""}
                for c in (t.get("checklist") or []) if isinstance(c, dict)
            ],
            "capability_keys": [k for k in collect_capability_keys({"tasks": [t]})],
            "capability_refs": [{"stable_key": k, "required": bool(r)}
                                for k, r, e2 in (_capability_ref(x) for x in (t.get("capability_keys") or []))
                                if e2 is None and k],
            "depends_on": [d for d in (t.get("depends_on") or []) if isinstance(d, str)],
        }
        buckets[idx].append(item)

    phase_names = [(m.get("name") or "（未命名阶段）") for m in milestones]
    if not phase_names:
        phase_names = [row.title or "本期"]

    # 版本明细：同一个 stable_key 下还有哪些版本、各自什么状态。
    # 让人看得出「这份模板改过几版、旧版去哪了」，而不是只看到孤零零一个 v3。
    ver_rows = conn.execute(
        text("SELECT template_id, version_seq, status, ext_version "
             "FROM project_templates WHERE organization_id = :o AND stable_key = :k "
             "ORDER BY version_seq DESC"),
        {"o": row.organization_id, "k": row.stable_key},
    ).all()
    versions = [{"template_id": v.template_id, "version_seq": v.version_seq,
                 "status": v.status, "ext_version": v.ext_version or ""}
                for v in ver_rows]

    return {
        "template_id": row.template_id,
        "stable_key": row.stable_key,
        "title": row.title,
        "scenario": row.scenario,
        "status": row.status,
        "ext_version": row.ext_version or "",
        "int_revision": row.int_revision or 0,
        "version_seq": row.version_seq,
        "platform_code": row.platform_code,
        "created_by": row.created_by,
        "confirmed_by": row.confirmed_by,
        # 阶段按顺序给，任务挂在各自阶段下；空阶段也保留，人要看得出「这段还没写任务」。
        "phases": [
            {"name": phase_names[i] if i < len(phase_names) else "（未命名阶段）",
             "tasks": buckets[i] if i < len(buckets) else []}
            for i in range(max(len(phase_names), len(buckets)))
        ],
        "task_count": len(tasks),
        "milestone_count": len(milestones) or 1,
        # 同一 stable_key 的版本列表（含停用历史版），管理员看得到全部。
        "versions": versions if is_org_admin(principal) else [
            v for v in versions if v["status"] == "confirmed"],
        # 套用记录：这条模板被用过几次、每次落到哪个项目、做到什么程度。
        # 明细只算当前身份看得见的项目，看不见的不计入 —— 见 usage_stats 的说明。
        "usage": template_usage_stats(conn, principal, row.stable_key),
    }

# ---------------------------------------------------------------- 套用

def apply_template(conn: Any, principal: Principal, template_id: str,
                   *, selected_by: str | None = None) -> dict:
    """把一条 confirmed 模板展开成**草案 payload 的 milestones/tasks 片段**。

    返回的是一个可以直接并进 payload 的片段，加上 `template_ref`。
    **不建库、不建草案**——草案由 create_draft 落，这里只负责展开。

    三件事必须做对：

    1. **依赖要解析**。模板里用 `ref` 表达先后（模板内临时键），
       套进来时改写成草案的 `client_ref` + `dependency_task_ids`，
       发布时再由既有逻辑解析成真实 task_id。模板的 ref 直接复用，不另造。
    2. **能力引用写进 inputs，格式要能被读出来**。元素是对象，
       带 `item_id()` / `item_text()` 认得的键；`id` 只填 stable_key 的值，
       **绝不填数据库编号**——填了就把企业内部编号泄进合同，跨企业就错。
    3. **不写工位/执行人/审核人/预计结束日期**。这些必须由套用者在起草时补，
       缺了发布时会拦住并指名，不会被静默放行成没人的任务。
    """
    row = _load_template(conn, template_id)
    require_org(conn, principal, row.organization_id)
    if row.status != "confirmed":
        raise CubeError(
            "INVALID_TRANSITION",
            "只有已确认的模板可以套用（当前状态：%s）。"
            "候选模板要先确认；停用的模板不能再套。" % row.status,
        )

    structure = row.structure
    if isinstance(structure, str):
        structure = json.loads(structure)
    if not isinstance(structure, dict):
        raise CubeError("CONFLICT", "模板结构损坏，无法套用")

    src_tasks = structure.get("tasks") or []
    if not src_tasks:
        raise CubeError("CONFLICT", "模板里没有任务，套用后什么都生成不出来")

    for key in sorted(collect_capability_keys(structure)):
        capabilities.resolve_for_task(conn, principal, key)

    # 里程碑：模板里若有就照搬；没有就把全部任务放进一个默认里程碑。
    src_ms = structure.get("milestones") or []
    if not src_ms:
        src_ms = [{"name": row.title or "本期", "position": 0}]

    refs = {str(t.get("ref") or "").strip() for t in src_tasks if isinstance(t, dict)}
    refs.discard("")

    out_tasks = []
    for ti, task in enumerate(src_tasks):
        if not isinstance(task, dict):
            continue
        ref = str(task.get("ref") or "").strip() or "tpl-%d" % (ti + 1)
        deps = [d for d in (task.get("depends_on") or [])
                if isinstance(d, str) and d in refs]
        # 能力引用：只存 stable_key，写成对象形式供 item_id/item_text 读。
        inputs = []
        for entry in task.get("capability_keys") or []:
            key, required, err = _capability_ref(entry)
            if err or not key:
                continue
            item = {
                "kind": "capability",
                "id": key,        # 只填 stable_key，不填数据库编号
                "stable_key": key,
                "text": key,
            }
            # 字符串旧写法保持精确四键（不加 required）；显式 required:true 才写。
            if required is True:
                item["required"] = True
            inputs.append(item)
        out_tasks.append({
            "client_ref": ref,
            "title": task.get("title") or "未命名任务",
            "objective": task.get("objective"),
            "context": task.get("context"),
            "requirements": [x for x in (task.get("requirements") or []) if x],
            "acceptance": [x for x in (task.get("acceptance") or []) if x],
            "inputs": inputs,
            "checklist": [x for x in (task.get("checklist") or []) if isinstance(x, dict)],
            "dependency_task_ids": deps,
            "position": task.get("position", float(ti)),
            **({"goal_type": task.get("goal_type")} if task.get("goal_type") in ("delivery", "diagnosis") else {}),
            # 以下四项**故意留空**：由套用者在起草时补，缺了发布会拦。
        })

    # 任务按自己声明的里程碑归位。
    #
    # 原来这里是「全部任务放进第一个里程碑」——那是只有单个阶段时的简化写法。
    # 一旦模板拆成多个阶段，套用后所有任务都挤在第一个阶段里，
    # 看板上一堆任务堆在一处（2026-12-03 实测发现）。
    #
    # 归位依据：任务上的 `milestone` 字段，可以是阶段名或阶段序号。
    # 没说的一律放第一个阶段（单阶段模板走的还是这条老路，行为不变）。
    m_index: dict[str, int] = {}
    for mi, ms in enumerate(src_ms):
        name = (ms.get("name") if isinstance(ms, dict) else None)
        if isinstance(name, str) and name.strip():
            m_index[name.strip()] = mi
    grouped: list[list[dict]] = [[] for _ in src_ms]
    dropped = 0
    for ti2, task in enumerate(src_tasks):
        if not isinstance(task, dict):
            continue
        if ti2 >= len(out_tasks):
            break
        out = out_tasks[ti2]
        key = task.get("milestone")
        where = 0
        if isinstance(key, int) and 0 <= key < len(src_ms):
            where = key
        elif isinstance(key, str):
            if key.strip() in m_index:
                where = m_index[key.strip()]
            elif key.strip().isdigit() and 0 <= int(key.strip()) < len(src_ms):
                where = int(key.strip())
        grouped[where].append(out)

    milestones = []
    for mi, ms in enumerate(src_ms):
        milestones.append({
            "name": (ms.get("name") if isinstance(ms, dict) else None) or "里程碑%d" % (mi + 1),
            "position": (ms.get("position") if isinstance(ms, dict) else mi),
            "tasks": grouped[mi],
        })

    template_ref = {
        "template_id": row.template_id,
        "ext_version": row.ext_version,
        "int_revision": row.int_revision,
        "template_title": row.title,
        "selected_by": selected_by or principal.actor_id,
        "selected_at": _now_iso(),
    }
    audit(conn, principal, "apply_template", template_id,
          {"tasks": len(out_tasks), "milestones": len(milestones)})
    return {"milestones": milestones, "template_ref": template_ref,
            "template": {"template_id": row.template_id, "title": row.title,
                         "stable_key": row.stable_key,
                         "task_count": len(out_tasks)}}


def _now_iso() -> str:
    """当前时间（带时区的 ISO 串）。模板使用记录要能回答「什么时候选的」。"""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

# ---------------------------------------------------------------- 使用记录固化

def freeze_template_usage(conn: Any, principal: Principal, project_id: str,
                          payload: dict) -> str | None:
    """发布那一刻把 `template_ref` 固化进 `project_template_usage`。

    **为什么必须固化，而不是一直读 payload**：
    payload 是草案的可改内容，草案还能再改版；使用记录必须回答
    「这个项目当初用的是哪一版模板」，它不能随草案变。
    固化之后即使模板改版、草案再改，这条记录都不动。

    没有 template_ref 说明这个项目不是套模板来的，直接返回 None，
    不写空记录——「没用过模板」和「用过但没记下来」是两件事。
    """
    ref = (payload or {}).get("template_ref")
    if not isinstance(ref, dict) or not ref.get("template_id"):
        return None
    usage_id = new_id("tuse")
    # 表里**没有** published_by 这一列：这张表记的是「选模板时定了什么」，
    # 不是「谁发布的」。发布人本来就在草案与审计里，这里不重复存。
    conn.execute(
        text("INSERT INTO project_template_usage "
             "(usage_id, organization_id, project_id, template_id, ext_version, "
             " int_revision, template_title, selected_by) "
             "VALUES (:u, :o, :p, :t, :ev, :ir, :tt, :sb)"),
        {"u": usage_id, "o": principal.organization_id, "p": project_id,
         "t": ref.get("template_id"), "ev": ref.get("ext_version") or "",
         "ir": int(ref.get("int_revision") or 0),
         "tt": ref.get("template_title") or "",
         "sb": ref.get("selected_by") or principal.actor_id},
    )
    return usage_id


def template_assignee(task: dict) -> str | None:
    """通用草案落库认 assigned_actor_id，兼容模板调用方的旧字段。"""
    assigned = task.get("assigned_actor_id")
    legacy = task.get("responsible_actor_id")
    if any(value is not None and not isinstance(value, str) for value in (assigned, legacy)):
        raise CubeError("INVALID_ARGUMENT", "assigned_actor_id 与 responsible_actor_id 必须是员工编号字符串")
    assigned = (assigned or "").strip()
    legacy = (legacy or "").strip()
    if assigned and legacy and assigned != legacy:
        raise CubeError(
            "INVALID_ARGUMENT",
            f"任务「{task.get('title') or '未命名'}」的 assigned_actor_id 与 responsible_actor_id 不一致，请保留一个执行人",
        )
    return assigned or legacy or None


def normalize_draft_assignees(payload: dict) -> dict:
    """让套用草案的审核、分工与发布都使用同一个执行人字段。"""
    if not payload.get("template_ref") or not payload.get("milestones"):
        return payload
    milestones = []
    for milestone in payload["milestones"]:
        if not milestone.get("tasks"):
            milestones.append(milestone)
            continue
        tasks = []
        for original in milestone["tasks"]:
            task = dict(original)
            assigned = template_assignee(task)
            task.pop("responsible_actor_id", None)
            if assigned is not None:
                task["assigned_actor_id"] = assigned
            tasks.append(task)
        milestones.append(milestone | {"tasks": tasks})
    return payload | {"milestones": milestones}


def template_gaps(payload: dict) -> list[str]:
    """套用后没补齐的必填项。**返回人话清单，空表示齐了。**

    只对「来自模板」的任务检查：手写任务本来就有既有的缺项校验，
    不必在这里重复一遍。这里专治套用场景——模板故意不写这四项，
    套用者忘了补，发布出去就是没人负责的任务。

    报错要指名**是哪条任务缺哪几项**，不然用户拿着十几条任务没法找。
    """
    if not isinstance(payload, dict) or not payload.get("template_ref"):
        return []
    need = (("workstation_id", "工位"), ("assigned_actor_id", "执行人"),
            ("reviewer_actor_id", "审核人"), ("planned_end_date", "预计结束日期"))
    gaps: list[str] = []
    for milestone in payload.get("milestones") or []:
        for task in (milestone or {}).get("tasks") or []:
            task = task or {}
            assigned = template_assignee(task)
            missing = [label for key, label in need
                       if not (assigned if key == "assigned_actor_id" else task.get(key))]
            if missing:
                gaps.append(
                    "任务「%s」来自模板，需补：%s"
                    % ((task or {}).get("title") or "未命名", "、".join(missing))
                )
    return gaps
