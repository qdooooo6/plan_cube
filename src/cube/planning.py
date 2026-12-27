"""计划审核、要求变更、回执查询（执行计划 v1.3 §10.12 N1—N3）。

三条都只实现一次业务规则，HTTP 与 MCP 都只是适配：

- **N1**：计划先由「当前指定的独立员工」审，再由有权者确认发布。
  旧通过不能沿用到改内容或换人之后；审核不自动发布。
- **N2**：只重审**受影响任务**的要求变更，按 requirements_version 串行化。
  改负责人撤旧执行权留历史；旧要求的成果不能通过新要求的验收。
- **N3**：超时先查回执，再按**原编号**接着干。查不到只说明"没查到已完成记录"，
  既不算失败也不算成功，绝不因为猜得到编号就替别人回放。

规则依据（不在这里另造一套）：
- 独立性判定复用 `auth.same_delegation_chain`（全部历史代理链）。
- 权限判定复用 `service._require_assign_authority` / `employees._assert_can_manage_project` 等既有口径。
- 幂等作用域沿用现 `(idempotency_key, actor_id, action)`。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sqlalchemy import text

from .auth import (CubeError, Principal, audit, is_active_actor_in_org, new_id,
                   require_org, same_delegation_chain)

# §10.12.5 固定白名单，恰为这 10 个有收据的动作。白名单外一律 NOT_FOUND 且不查库。
# v1.2.8 §10.17.1 A 组新增 4 个动作（作废两类草案 + 归档／恢复项目）：
# 这四个也要能按**原编号**回放，否则「超时后用同一编号接着干」这条既有约定在它们身上失效。
RECEIPT_ACTIONS = (
    "create_draft", "edit_draft", "publish_draft", "claim_task", "submit_result",
    "set_draft_reviewer", "review_plan", "create_project_change",
    "edit_project_change", "apply_project_change",
    "void_draft", "void_project_change", "archive_project", "restore_project",
)

# 工具名 → 回执 action。工具名与 action 不是一一同名，客户端查回执时要用 action。
# publish_project 的 action 是 publish_draft；submit_task_result 的 action 是 submit_result；
# 其余同名。这是合同固定的事实，不随实现变。
RECEIPT_ACTION_BY_TOOL = {
    "create_draft": "create_draft",
    "edit_draft": "edit_draft",
    "publish_project": "publish_draft",
    "set_draft_reviewer": "set_draft_reviewer",
    "review_plan": "review_plan",
    "create_project_change": "create_project_change",
    "edit_project_change": "edit_project_change",
    "apply_project_change": "apply_project_change",
    "claim_task": "claim_task",
    "submit_task_result": "submit_result",
    # A 组四个新动作：工具名与 action 同名。
    "void_draft": "void_draft",
    "void_project_change": "void_project_change",
    "archive_project": "archive_project",
    "restore_project": "restore_project",
}

# §10.12.4 可改字段白名单。不含组织、外部权威、任务状态或任何内部列。
CHANGE_PATCH_FIELDS = (
    "title", "objective", "context", "requirements", "inputs", "acceptance",
    "checklist", "workstation_id", "responsible_actor_id", "reviewer_actor_id",
    # dependency_task_ids：**只允许指向本批新增任务**（见 changes._validate_patch）。
    #
    # ★ 2026-11-28 修正：这一项原来**不在**白名单里，但产品代码整条路径都写好了
    #   （既有任务的依赖 patch 解析 → 落库 → 新增任务场景的核心能力），
    #   白名单一刀切把它禁掉 ⇒ 整条路径成了**死代码** ⇒
    #   「既有任务依赖本批新增任务」这个 P1-1 §28 B 组的核心场景直接不可用
    #   （实测 5 条测试因此失败：test_dependency_resolves_to_real_task_id 等）。
    #
    #   规则本身（两条，别混）：
    #   ① **已发布任务之间的依赖不允许用变更改** ——
    #      顺序是发布那一刻定稿的内容，不是可调项（指南 §四、README 都这么写）。
    #   ② **既有任务指向「本批新增任务」的依赖允许** ——
    #      那是新增任务功能的一部分，不是改既有顺序。
    #   ⇒ 放行到白名单，再由 _validate_patch 判定「只能指向本批新增任务」，
    #      指向既有任务的一律拒（保住 ①）。
    "dependency_task_ids",
)

# 改负责人/改审核人/改工位这类"分工字段"要连带处理任务角色
_ROLE_PATCH_FIELDS = ("responsible_actor_id", "reviewer_actor_id")

# §10.12.3 复核前要先确认的权限与状态
_UNSETTLED_STATUSES = ("ready", "in_progress", "blocked")


# ============================================================ 规范化与指纹


def canonical_json(value: Any) -> str:
    """固定字段顺序、UTF-8 的规范化 JSON。

    不能信调用方自报的内容哈希：内容由服务端现读现算。
    """
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def content_hash(snapshot: Any) -> str:
    return hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()


def request_fingerprint(source_type: str, source_id: str, source_version: Any,
                        payload: Any) -> str:
    """§10.12.2.E 请求指纹：源 type/ID/版本/规范化 payload，**不含请求编号本身**。

    同一个 idempotency_key 拿来发不同内容时，指纹不同 → CONFLICT，
    而不是把上一次的结果当这次的成功回放。
    """
    body = {
        "source_type": source_type,
        "source_id": source_id,
        "source_version": source_version,
        "payload": payload,
    }
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def draft_snapshot(row: Any) -> dict:
    """草案被审内容的完整快照：内容 + 指定审核人 + 版本。

    快照含指定审核人，是为了让"换人之后旧通过失效"这件事可核对。
    """
    return {
        "version": row.version,
        "reviewer_actor_id": row.reviewer_actor_id,
        "payload": row.payload,
    }


def change_snapshot(project_id: str, version: int, reviewer_actor_id: Any,
                    payload: Any) -> dict:
    """变更草案快照的**唯一真源**（草案快照是另一类对象，各算各的）。

    为什么必须只有一个真源：读详情（get_project_change）、读审核历史
    （list_plan_reviews）、审核校验（review_plan）三处如果各算一遍，
    迟早算成两个哈希——**按读到的哈希去审核必然 VERSION_CONFLICT**。
    变更快照含 project_id，草案快照不含：这是两类对象，不混用。
    """
    return {
        "project_id": project_id,
        "version": version,
        "reviewer_actor_id": reviewer_actor_id,
        "payload": payload,
    }


def source_snapshot(source_type: str, row: Any) -> dict:
    """按被审对象类型取快照。变更类与草案类**各按各自的快照算**。"""
    if source_type == "project_draft":
        return draft_snapshot(row)
    if source_type == "task_change":
        return change_snapshot(row.project_id, row.version, row.reviewer_actor_id,
                               row.payload)
    raise CubeError("NOT_FOUND", "未知的审核对象类型")


def source_content_hash(source_type: str, row: Any) -> str:
    """被审对象当前内容哈希（唯一算法，读与审共用）。"""
    return content_hash(source_snapshot(source_type, row))


# ============================================================ 草案载荷：类型校验与归一化
#
# 草案**允许没写完**——缺项不算错，缺项由发布校验一次列全。
# 但**类型写错**必须当场说清是哪个字段、期望什么形状：
# 否则它会一路走到发布/预览才炸成 500，或者更糟——被当成空值悄悄放过。
#
# 归一化（别名 → 规范名）也在这里发生，且**必须在评审 hash 之前**：
# 评审人看到的与最终发布出去的必须是同一份内容，
# 绝不能「审核完再偷偷改内容」。

# 项目名的规范键与别名键。`project_name` 是规范名，`name` 是别名。
_PROJECT_NAME_KEY = "project_name"
_PROJECT_NAME_ALIAS = "name"

# 允许的项目类型。与 service._project_schedule / domain.PROJECT_KINDS 同一份口径。
_VALID_PROJECT_KINDS = ("one_off", "recurring")


def project_name_of(payload: Any) -> str:
    """取项目名（规范名优先，别名兜底），**去掉首尾空白**。

    两种写法都认（`project_name` / `name`），但只有一种被当成规范：
    归一化在写入草案时就完成，评审与发布读的是同一份内容。
    """
    if not isinstance(payload, dict):
        return ""
    for key in (_PROJECT_NAME_KEY, _PROJECT_NAME_ALIAS):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return ""


def validate_draft_payload(payload: Any) -> dict:
    """草案载荷的**类型**校验 + 别名归一化。

    只查类型与封闭取值，**不查完整性**：草案允许没写完。
    返回**新的** payload 副本（不改调用方传进来的对象），
    其中别名 `name` 已归一到规范名 `project_name`。

    报错一律是 INVALID_ARGUMENT 的可读消息：说清是哪个字段、期望什么形状，
    让人照着改，而不是丢一个 AttributeError 变成 500。
    """
    if not isinstance(payload, dict):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"草案 payload 必须是对象（JSON object），现在传的是 {type(payload).__name__}",
        )

    out = dict(payload)

    # ── 字段类型 ────────────────────────────────────────────────
    for key in (_PROJECT_NAME_KEY, _PROJECT_NAME_ALIAS):
        value = out.get(key)
        if value is not None and not isinstance(value, str):
            raise CubeError(
                "INVALID_ARGUMENT",
                f"草案字段 {key} 必须是字符串（项目名称），现在传的是 {type(value).__name__}",
            )

    kind = out.get("project_kind")
    if kind is not None:
        if not isinstance(kind, str):
            raise CubeError(
                "INVALID_ARGUMENT",
                "草案字段 project_kind 必须是字符串（one_off 或 recurring），"
                f"现在传的是 {type(kind).__name__}",
            )
        if kind.strip() and kind.strip() not in _VALID_PROJECT_KINDS:
            raise CubeError(
                "INVALID_ARGUMENT",
                f"草案字段 project_kind 只能是 one_off 或 recurring，现在写的是「{kind}」",
            )

    # 日期只查**类型**：格式（YYYY-MM-DD）的判定留在发布链路上，
    # 那里的错误文案已经写明期望格式，且历史草案仍按同一口径处理。
    end_date = out.get("expected_end_date")
    if end_date is not None and not isinstance(end_date, str):
        raise CubeError(
            "INVALID_ARGUMENT",
            "草案字段 expected_end_date 必须是 YYYY-MM-DD 日期字符串，"
            f"现在传的是 {type(end_date).__name__}",
        )

    milestones = out.get("milestones")
    if milestones is not None:
        if not isinstance(milestones, list):
            raise CubeError(
                "INVALID_ARGUMENT",
                "草案字段 milestones 必须是数组（里程碑列表），"
                f"现在传的是 {type(milestones).__name__}",
            )
        for mi, milestone in enumerate(milestones):
            if not isinstance(milestone, dict):
                raise CubeError(
                    "INVALID_ARGUMENT",
                    f"草案字段 milestones[{mi}] 必须是对象（含 name 与 tasks），"
                    f"现在传的是 {type(milestone).__name__}",
                )
            tasks = milestone.get("tasks")
            if tasks is None:
                continue
            if not isinstance(tasks, list):
                raise CubeError(
                    "INVALID_ARGUMENT",
                    f"草案字段 milestones[{mi}].tasks 必须是数组（任务列表），"
                    f"现在传的是 {type(tasks).__name__}",
                )
            for ti, task in enumerate(tasks):
                if not isinstance(task, dict):
                    raise CubeError(
                        "INVALID_ARGUMENT",
                        f"草案字段 milestones[{mi}].tasks[{ti}] 必须是对象"
                        "（含 title / objective / acceptance 等），"
                        f"现在传的是 {type(task).__name__}",
                    )
                goal_type = task.get("goal_type")
                if goal_type is not None and goal_type not in ("delivery", "diagnosis"):
                    raise CubeError(
                        "INVALID_ARGUMENT",
                        f"草案字段 milestones[{mi}].tasks[{ti}].goal_type 只能是 "
                        f"delivery（交付型：核心成果须真交付）或 diagnosis（诊断型：真实失败结论也是有效交付），"
                        f"现在写的是「{goal_type}」",
                    )

    # ── 别名归一化：name → project_name ─────────────────────────
    # 必须在**写入草案之前**完成：评审 hash 算在归一化后的内容上，
    # 评审看到的与发布出去的才是同一份。
    if not project_name_of(out):
        # 两个键都缺或都是空白：保持缺省，由发布校验去列缺项。
        pass
    elif not (isinstance(out.get(_PROJECT_NAME_KEY), str)
              and out[_PROJECT_NAME_KEY].strip()):
        out[_PROJECT_NAME_KEY] = out[_PROJECT_NAME_ALIAS]

    from .templates import normalize_draft_assignees

    return normalize_draft_assignees(out)


# 三个约定列表字段的形状判定：**共用同一份**（不另造三套判断）。
# 各自「空值算不算缺项」仍按该字段**原有语义**，这份表只管形状与文案：
#   acceptance  合法数组照旧；空/缺失 → 仍按原「缺验收依据」
#   requirements 合法数组照旧；空/缺失 → 允许（objective 有效即可）；非数组 → 单独报错
#   inputs      合法数组照旧；空/缺失 → 允许；非数组 → 单独报错
LIST_SHAPE_FIELDS: tuple[dict[str, str], ...] = (
    {
        "key": "acceptance",
        "label": "验收标准 acceptance",
        "hint": "一条验收依据一项",
        "example": "[\"审核人能在 MCP 分段读完正文并与原件一致\"]",
    },
    {
        "key": "requirements",
        "label": "执行要求 requirements",
        "hint": "一条要求一项",
        "example": "[\"按已批准资料整理客户跟进清单\"]",
    },
    {
        "key": "inputs",
        "label": "输入资料 inputs",
        "hint": "一项输入一项",
        "example": "[\"客户咨询原始记录\"]",
    },
)


def item_text(raw: Any) -> str:
    """从一个列表元素里取出**文字内容**，新老两种写法都支持。

    - 老写法：直接是字符串 → 原样返回
    - 新写法：对象 {id?, text?/body?, details?} → 取 text 或 body

    **为什么要有这个**：验收/要求/输入三个字段现在是纯字符串
    （实测 1840 个元素全是 string）。将来要加编号（AC1/AC2）
    只能写成对象；而代码里到处是 `str(x).strip()` 判断有没有内容，
    对象会被转成 "{'id': 'AC1', ...}" 这种字符串，编号就读不出来了。

    有了这个函数，判断「有没有内容」的地方改成 `item_text(x).strip()`，
    新老两种写法都不会错。

    注意：**只取文字，不丢结构**。要读 id 的地方单独读 item.get("id")。
    """
    if raw is None:
        return ""
    if isinstance(raw, dict):
        for key in ("text", "body", "value"):
            v = raw.get(key)
            if isinstance(v, str) and v.strip():
                return v
        return ""
    if isinstance(raw, str):
        return raw
    return str(raw)


def item_id(raw: Any) -> str:
    """取列表元素的编号（只有对象写法才有；字符串写法返回空）。"""
    if isinstance(raw, dict):
        for key in ("id", "code", "ref"):
            v = raw.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def list_field_kind(value: Any) -> str:
    """列表字段的**形状**分类（三个字段共用这一份判定）。

    - ``"list"``：合法数组。合法数组的既有行为**一个字不改**。
    - ``"empty"``：空值（没填 / null / 空字符串）—— 沿用该字段原有的缺项语义。
    - ``"wrong"``：形状不对（字符串 / 对象 / 数字 / 布尔）—— 明确报错，不混进缺项。

    为什么单独分一类：原来只判断「迭代出来还有没有非空项」，
    于是一个**字符串会被逐字符当条目**、一个数字会直接 TypeError，
    都能混过「缺项」这一关。
    """
    if isinstance(value, list):
        return "list"
    if value is None:
        return "empty"
    if isinstance(value, str) and not value.strip():
        return "empty"
    return "wrong"


def list_type_label(value: Any) -> str:
    """给「到底收到的是什么类型」一句人话（不把 Python 类名甩给人看）。"""
    if isinstance(value, str):
        return "字符串"
    if isinstance(value, bool):
        return "布尔值"
    if isinstance(value, (int, float)):
        return "数字"
    if isinstance(value, dict):
        return "对象"
    return type(value).__name__


def _shape_gaps_for_fields(payload: Any, keys: tuple[str, ...]) -> list[str]:
    """每条任务在指定列表字段上的**形状**问题（不查库）。

    正式发布前这些字段必须是数组：字符串会被逐字符当条目、对象迭代出键、
    数字直接 TypeError，落库之后网页按数组渲染还会把**整页**弄崩。
    这里**只报形状不对的**；空值/空数组仍走各字段原有的缺项规则。

    预览与发布**共用这一份**判定，免得两边说法不一致。
    """
    gaps: list[str] = []
    if not isinstance(payload, dict):
        return gaps
    specs = [spec for spec in LIST_SHAPE_FIELDS if spec["key"] in keys]
    if not specs:
        return gaps
    for m in (payload.get("milestones") or []):
        if not isinstance(m, dict):
            continue
        mname = m.get("name") or "未命名里程碑"
        for t in (m.get("tasks") or []):
            if not isinstance(t, dict):
                continue
            title = t.get("title") or "未命名任务"
            for spec in specs:
                value = t.get(spec["key"])
                if list_field_kind(value) != "wrong":
                    continue
                gaps.append(
                    f"里程碑「{mname}」的任务「{title}」："
                    f"{spec['label']} 必须是数组（{spec['hint']}），"
                    f"现在收到的是{list_type_label(value)}——正式发布不接受非数组；"
                    f"请改成数组，例如 {spec['example']}"
                )
    return gaps


def list_shape_gaps(payload: Any) -> list[str]:
    """三个约定列表字段的形状问题（预览与发布共用这一份判定）。"""
    return _shape_gaps_for_fields(payload, tuple(spec["key"] for spec in LIST_SHAPE_FIELDS))


def acceptance_shape_gaps(payload: Any) -> list[str]:
    """只判 `acceptance`（旧入口保留，语义与之前**逐字一致**）。"""
    return _shape_gaps_for_fields(payload, ("acceptance",))


# 旧名保留：一份实现、两个别名，避免各处再抄一份判断。
acceptance_kind = list_field_kind
acceptance_type_label = list_type_label


def assignment_notes(payload: Any) -> list[str]:
    """草案里**分工**的可核对提示（不拦发布，只提醒确认）。

    背景：一个项目把全部执行都压在总控一个人身上时，多员工机制等于没用起来，
    而且往往在开工很久之后才被发现。这里把「谁干几条」摊开给总控看一眼，
    让「分工要不要确认」这件事发生在**发布前**，而不是做完八稿之后。

    只提示、不拒绝：分工是总控的决定权，这里不替他决定。
    """
    notes: list[str] = []
    if not isinstance(payload, dict):
        return notes
    per_actor: dict[str, int] = {}
    per_milestone: dict[str, dict[str, int]] = {}
    total = 0
    for milestone in payload.get("milestones") or []:
        if not isinstance(milestone, dict):
            continue
        mname = str(milestone.get("name") or "").strip() or "(未命名里程碑)"
        for task in milestone.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            total += 1
            actor = str(task.get("assigned_actor_id") or "").strip() or "(未点名执行人)"
            per_actor[actor] = per_actor.get(actor, 0) + 1
            per_milestone.setdefault(mname, {})
            per_milestone[mname][actor] = per_milestone[mname].get(actor, 0) + 1
    if not total:
        return notes
    spread = "、".join(f"{a} {n} 条" for a, n in sorted(per_actor.items(), key=lambda kv: -kv[1]))
    notes.append(f"分工：共 {total} 条任务 —— {spread}")
    for mname, counts in per_milestone.items():
        if len(counts) == 1 and total > 1:
            only = next(iter(counts))
            notes.append(
                f"里程碑「{mname}」的 {counts[only]} 条任务全部派给同一个人（{only}）——"
                "发布前确认一次：是不是该分给别的执行人？"
            )
    if len(per_actor) == 1 and total > 1:
        only = next(iter(per_actor))
        notes.append(
            f"整个项目的 {total} 条执行任务都落在同一个人（{only}）——"
            "发布前确认一次：多员工机制要用起来，这里通常该分出去。"
        )
    return notes


def assignment_needs_confirmation(payload: Any) -> bool:
    """这份计划是否需要**老板确认分工**才能发布。

    判据：**计划里点名了执行人**（`assigned_actor_id`）就要确认一次。
    为什么是这个判据：点名了执行人 = 分工已经是实质决定；
    「谁干」本来就该由老板拍板，而不是发布时顺手带过。
    没有点名执行人的计划（按工位派活）不在此列——不给人平白加一步。
    """
    if not isinstance(payload, dict):
        return False
    for milestone in payload.get("milestones") or []:
        if not isinstance(milestone, dict):
            continue
        for task in milestone.get("tasks") or []:
            if isinstance(task, dict) and str(task.get("assigned_actor_id") or "").strip():
                return True
    return False


def assignment_confirmation_state(row: Any) -> dict:
    """草案上的分工确认状态（确认人 / 确认时间 / 确认的是哪一版）。"""
    if row is None:
        return {}
    get = (lambda k: getattr(row, k, None))
    return {
        "confirmed_by": get("assignment_confirmed_by"),
        "confirmed_at": (get("assignment_confirmed_at").isoformat()
                         if get("assignment_confirmed_at") else None),
        "confirmed_version": get("assignment_confirmed_version"),
    }


def project_authorization_state(row: Any) -> dict:
    """草案上的立项授权状态（授权人 / 授权时间 / 授权的是哪一版）。

    与 assignment_confirmation_state 平行：立项授权管「项目该不该立」，
    分工确认管「派给谁干」，两个互相独立、各自版本绑定。
    """
    if row is None:
        return {}
    get = (lambda k: getattr(row, k, None))
    return {
        "authorized_by": get("project_authorized_by"),
        "authorized_at": (get("project_authorized_at").isoformat()
                          if get("project_authorized_at") else None),
        "authorized_version": get("project_authorized_version"),
    }


def plan_review_state(conn: Any, row: Any) -> dict:
    """草案**当前版本**的独立审核状态（通过 / 被退回 / 等审核）。

    2026-11-27 加。为什么要这个字段：
    网页的审批区要显示「这一步过了没、还等谁审」，但 preview_draft 原来
    **没有这一项** —— 有指定审核人、有立项授权状态、有分工确认状态，
    就是没有「当前版本审没审过」。前端只能猜，于是出现
    「还在等审核，却显示可以发布」。

    **判据与 assert_draft_approved 完全一致**：
    当前 version + 当前 content_hash + 当前指定审核人，有一条 accept 才算通过。
    这样界面上显示的和真能发布的是同一件事 —— 不做第二套规则。

    「等审核」与「被退回」要分开说：
    被退回不是「还没审」，是「审过了，结论是不行」，得改完再交。
    混成一句话，老板会一直等一个已经回来的结论。
    """
    if row is None:
        return {}
    get = (lambda k: getattr(row, k, None))
    reviewer = get("reviewer_actor_id")
    version = get("version")
    try:
        chash = content_hash(draft_snapshot(row))
    except Exception:
        chash = None

    approved = False
    rejected = False
    if reviewer and version is not None:
        rows = conn.execute(
            text("SELECT decision FROM plan_reviews WHERE source_type = 'project_draft' "
                 "AND source_id = :i AND source_version = :v AND content_hash = :h "
                 "AND reviewer_actor_id = :a"),
            {"i": get("draft_id"), "v": int(version),
             "h": chash, "a": reviewer},
        ).all()
        for (dec,) in rows:
            if dec == "accept":
                approved = True
            elif dec == "reject":
                rejected = True

    return {
        "approved": approved,
        "rejected": rejected and not approved,
        "reviewer_actor_id": reviewer,
        "version": version,
        "content_hash": chash,
    }


def _draft_task_entries(payload: Any) -> list[tuple[str, dict]]:
    """摊平草案里的任务：(client_ref, task)。没写 client_ref 的按位置生成一个。

    草案阶段任务还没有真实 task_id，所以顺序（前置关系）只能用 client_ref 表达。
    client_ref 由起草人自己命名，同一份草案内必须唯一。
    """
    out: list[tuple[str, dict]] = []
    if not isinstance(payload, dict):
        return out
    seq = 0
    for milestone in payload.get("milestones") or []:
        if not isinstance(milestone, dict):
            continue
        for task in milestone.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            seq += 1
            ref = str(task.get("client_ref") or f"auto-{seq}").strip()
            out.append((ref, task))
    return out


def draft_dependency_gaps(payload: Any) -> list[str]:
    """草案里任务前后顺序（依赖）的问题，**发布前就能看见**。

    三类问题都要挡在发布前：
    ① 依赖引用了草案里不存在的 client_ref；
    ② 依赖自己；
    ③ 成环（A 依赖 B、B 又依赖 A）。
    顺序不合理是**写的人**的问题，不是执行时再发现的；评审也据此判断合不合理。
    """
    gaps: list[str] = []
    entries = _draft_task_entries(payload)
    if not entries:
        return gaps

    # position 的规矩：**写错了要拦，没写不拦**。
    # 为什么没写不拦：本规则上线之前已经评审通过的老草案，不能因为新规矩被卡死
    # （那等于让已批准的稿子作废）。没写时发布环节按任务在里程碑内的先后自动补 0、1、2…
    # 因此发布出来的任务**一定都有 position**，运行时不需要再判断"有没有"。
    # 写了的必须能转成数字：写错（如"第一"）是明确的错误，必须拦。
    for ref, task in entries:
        pos = task.get("position")
        if pos is None or pos == "":
            continue
        try:
            float(pos)
        except (TypeError, ValueError):
            gaps.append(f"顺序：任务「{ref}」的 position 必须是数字，现在写的是「{pos}」")

    refs = [r for r, _ in entries]
    dup = {r for r in refs if refs.count(r) > 1}
    for r in sorted(dup):
        gaps.append(f"顺序：任务 client_ref「{r}」重复，同一份草案里必须唯一（依赖要靠它定位）")

    known = set(refs)
    edges: dict[str, list[str]] = {}
    for ref, task in entries:
        deps = task.get("dependency_task_ids")
        if deps is None:
            continue
        if not isinstance(deps, list) or any(not isinstance(d, str) for d in deps):
            gaps.append(f"顺序：任务「{ref}」的 dependency_task_ids 必须是字符串数组")
            continue
        for d in deps:
            if d == ref:
                gaps.append(f"顺序：任务「{ref}」不能依赖自己")
            elif d not in known:
                gaps.append(
                    f"顺序：任务「{ref}」的前置「{d}」在本草案里不存在"
                    f"（只能用本草案的 client_ref，或已发布任务的 task_id）"
                )
            else:
                edges.setdefault(ref, []).append(d)

    # 环检测：DFS 三色标记
    WHITE, GREY, BLACK = 0, 1, 2
    color = {r: WHITE for r in refs}
    stack: list[str] = []

    def _dfs(node: str) -> bool:
        color[node] = GREY
        stack.append(node)
        for nxt in edges.get(node, []):
            if color.get(nxt) == GREY:
                cyc = " → ".join(stack[stack.index(nxt):] + [nxt])
                gaps.append(f"顺序：前置关系成环（{cyc}），无法执行")
                return True
            if color.get(nxt) == WHITE and _dfs(nxt):
                return True
        stack.pop()
        color[node] = BLACK
        return False

    for r in refs:
        if color.get(r) == WHITE and _dfs(r):
            break
    return gaps



# ---------------------------------------------------------- 事后条件提示


# ---------------------------------------------------------------- 任务实际前置、输入准备度与评审依据

_PREREQ_CUE = re.compile(
    r"(?:必须|须|需|需要|先|待|等待)[^。；;\n]{0,24}(?:验收|通过|完成|交付)"
    r"|(?:验收|通过|完成)[^。；;\n]{0,10}(?:后|之后)[^。；;\n]{0,10}(?:才|再|方|开始|进入)"
)
_ORDINAL_REF = re.compile(r"(?:阶段|步骤)\s*[一二三四五六七八九十\d]+")
_GENERIC_PREREQ_REF = re.compile(r"(前置任务|前序任务|上一步|前一步|先决任务|上一阶段|前一阶段|前置环节)")
_VAGUE_VERSION = re.compile(r"(最新|现有|当前|最近|最新版|同上|见上|待补|latest|current)", re.I)
_WEAK_BASIS = {
    "顺序明确", "顺序清楚了", "已确认", "已核对", "核对过", "无问题", "没问题", "没问题了",
    "无异议", "同意", "通过", "可以", "输入已确认", "资料齐全", "资料已确认", "都已确认",
    "ok", "okay", "pass", "looks good", "lgtm", "confirmed",
}


def _entries_with_milestone(payload: Any) -> list[tuple[str, dict, str]]:
    out: list[tuple[str, dict, str]] = []
    if not isinstance(payload, dict):
        return out
    seq = 0
    for milestone in payload.get("milestones") or []:
        if not isinstance(milestone, dict):
            continue
        mname = str(milestone.get("name") or "").strip()
        for task in milestone.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            seq += 1
            ref = str(task.get("client_ref") or f"auto-{seq}").strip()
            out.append((ref, task, mname))
    return out


def _task_review_text(task: dict) -> str:
    parts: list[str] = []
    for key in ("title", "objective", "context"):
        value = task.get(key)
        if isinstance(value, str):
            parts.append(value)
    for key in ("requirements", "acceptance", "inputs"):
        value = task.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    for field in ("text", "body", "label", "title", "desc", "description", "note"):
                        if isinstance(item.get(field), str):
                            parts.append(item[field])
                    if item.get("kind") == "resource":
                        for field in ("source", "locator", "version", "status"):
                            if isinstance(item.get(field), str):
                                parts.append(item[field])
    checklist = task.get("checklist")
    if isinstance(checklist, list):
        for item in checklist:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                for field in ("body", "details"):
                    if isinstance(item.get(field), str):
                        parts.append(item[field])
    return "\n".join(parts)


def task_change_new_payload(row: Any, conn: Any = None) -> dict:
    """把变更里的 new_tasks + 被改既有任务摊成与草案同形，复用同一份前置/输入评审规则。

    现有项目任务只放进 context_tasks 供文字引用识别（不是本次待审新任务）；
    被 patch 的既有任务合并原任务当前值后作为受影响任务一并核对。
    """
    payload = getattr(row, "payload", None) or {}
    tasks: list[dict] = [dict(x) for x in (payload.get("new_tasks") or []) if isinstance(x, dict)]
    affected: set[str] = set()
    if conn is not None:
        for item in payload.get("items") or []:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("task_id") or item.get("id") or "").strip()
            patch = item.get("patch") or {}
            if not tid or not isinstance(patch, dict):
                continue
            affected.add(tid)
            row_task = conn.execute(text(
                "SELECT t.task_id, t.title, t.objective, t.context, t.requirements, t.inputs, "
                "t.acceptance, t.assigned_actor_id, t.workstation_id, t.position "
                "FROM tasks t JOIN milestones m ON m.milestone_id=t.milestone_id "
                "WHERE t.task_id=:t AND m.project_id=:p AND t.organization_id=:o"
            ), {"t": tid, "p": row.project_id, "o": row.organization_id}).mappings().first()
            if row_task is None:
                continue
            merged = dict(row_task)
            merged.update(patch)
            merged["client_ref"] = tid
            deps = [r[0] for r in conn.execute(text(
                "SELECT depends_on FROM task_dependencies WHERE task_id=:t"), {"t": tid}).all()]
            if "dependency_task_ids" not in patch:
                merged["dependency_task_ids"] = deps
            reviewer_row = conn.execute(text(
                "SELECT actor_id FROM task_assignments WHERE task_id=:t AND role='reviewer' "
                "AND revoked_at IS NULL LIMIT 1"), {"t": tid}).first()
            if "reviewer_actor_id" not in patch and reviewer_row:
                merged["reviewer_actor_id"] = reviewer_row[0]
            if "assigned_actor_id" in patch and "responsible_actor_id" not in patch:
                merged["responsible_actor_id"] = patch.get("assigned_actor_id")
            tasks.append(merged)
        context_tasks = []
        for r in conn.execute(text(
            "SELECT t.task_id, t.title FROM tasks t JOIN milestones m ON m.milestone_id=t.milestone_id "
            "WHERE m.project_id=:p AND t.organization_id=:o ORDER BY t.position, t.title"
        ), {"p": row.project_id, "o": row.organization_id}).all():
            if r.task_id not in affected:
                context_tasks.append({"client_ref": r.task_id, "task_id": r.task_id, "title": r.title})
    else:
        context_tasks = []
    return {"milestones": [{"name": "变更受影响任务", "tasks": tasks}],
            "context_tasks": context_tasks}


def declared_prerequisite_risks(payload: Any) -> list[dict]:
    """文字明示要等另一任务验收、实际依赖却为空的提示（不擅自强制串行）。

    只识别有明确指向的表述：点名了其他任务/阶段/前置环节，并带「须/待/先…验收/完成」等先后语气。
    任务自己的验收被审核人验收不属于此列——那没有指向另一项任务。
    """
    entries = _entries_with_milestone(payload)
    context_tasks = [c for c in (payload.get("context_tasks") or []) if isinstance(c, dict)]
    risks: list[dict] = []
    for ref, task, mname in entries:
        raw_deps = task.get("dependency_task_ids")
        deps = [d for d in raw_deps if isinstance(d, str) and d.strip()] if isinstance(raw_deps, list) else []
        if deps:
            continue
        text = _task_review_text(task)
        if not text.strip():
            continue
        hits: list[str] = []
        candidates: list[str] = []
        for oref, otask, omname in entries:
            if oref == ref:
                continue
            if oref and oref != f"auto-{entries.index((ref, task, mname)) + 1}":
                if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(oref) + r"(?![A-Za-z0-9_-])", text):
                    candidates.append(oref)
            title = str(otask.get("title") or "").strip()
            if len(title) >= 2 and title in text:
                candidates.append(title)
        for mil in {m for _, _, m in entries if m}:
            if len(mil) >= 2 and mil != mname and mil in text:
                candidates.append(mil)
        for m in _ORDINAL_REF.finditer(text):
            token = m.group(0)
            if token != mname and token not in candidates:
                candidates.append(token)
        for m in _GENERIC_PREREQ_REF.finditer(text):
            candidates.append(m.group(0))
        for c in context_tasks:
            cid = str(c.get("task_id") or c.get("client_ref") or "").strip()
            ctitle = str(c.get("title") or "").strip()
            if cid and cid != ref and cid in text:
                candidates.append(cid)
            if len(ctitle) >= 2 and ctitle in text:
                candidates.append(ctitle)
        for needle in dict.fromkeys(candidates):
            start = 0
            while True:
                pos = text.find(needle, start)
                if pos < 0:
                    break
                start = pos + max(1, len(needle))
                window = text[max(0, pos - 48):pos + len(needle) + 48]
                if _PREREQ_CUE.search(window):
                    snippet = window.replace("\n", " ").strip()
                    if snippet not in hits:
                        hits.append(snippet[:140])
        if hits:
            title = str(task.get("title") or ref)
            risks.append({
                "type": "declared_prerequisite_without_dependency",
                "client_ref": ref, "title": title, "evidence": hits[:4],
                "message": f"任务「{title}」（{ref}）的文字提到要先等另一事项验收/完成，"
                           "但 dependency_task_ids 实际为空。请绑定真实前置；若确认彼此独立可并行，"
                           "请在评审依据里写明独立的真实理由，不要只写「顺序明确」。",
            })
    return risks


def _concrete_locator(value: Any) -> bool:
    s = str(value or "").strip()
    if len(s) < 2:
        return False
    if re.search(r"[\u4e00-\u9fff]", s) and not re.search(r"[\\/]|://|#|§", s):
        return False
    return bool(re.search(r"[A-Za-z0-9]", s))


def resource_input_gaps(item: dict) -> list[str]:
    """必需外部资源的结构检查：只核定位是否写清，不冒充能访问外部资料。"""
    gaps: list[str] = []
    for field in ("source", "locator", "version", "status"):
        value = item.get(field)
        if value is None or not str(value).strip():
            gaps.append(field)
    if gaps:
        return gaps
    if not _concrete_locator(item.get("locator")):
        gaps.append("locator（准确入口，需可定位的路径/链接/编号，不能只写模糊描述）")
    ver = str(item.get("version") or "").strip()
    if _VAGUE_VERSION.search(ver) or not re.search(r"[0-9A-Za-z]", ver):
        gaps.append("version（准确版本/日期/提交号，不能只写「最新/现有」）")
    if len(str(item.get("status") or "").strip()) < 2:
        gaps.append("status（现状与接续点）")
    return gaps


def _is_required(item: Any) -> bool:
    return isinstance(item, dict) and item.get("required") is True


def required_resource_input_gaps(inputs: Any) -> list[dict]:
    """已发布任务里显式声明 required:true 的外部资源，结构是否足以开工。

    只检查定位是否写清（文案格式），不扫描本机、不要令牌，也不宣称访问成功；
    外部是否真可读由执行宿主核验，未核验前不得当作平台已验证。
    """
    out: list[dict] = []
    if not isinstance(inputs, list):
        return out
    for idx, item in enumerate(inputs):
        if not _is_required(item):
            continue
        if isinstance(item, dict) and item.get("kind") == "capability":
            continue
        gaps = resource_input_gaps(item)
        if gaps:
            out.append({"index": idx, "missing_fields": gaps,
                        "reason": f"必需输入第 {idx + 1} 项缺少/模糊：" + "、".join(gaps)})
    return out


def assert_required_resources_ready(task_title: str, inputs: Any) -> None:
    gaps = required_resource_input_gaps(inputs)
    if gaps:
        listed = "；".join(g["reason"] for g in gaps)
        raise CubeError(
            "TASK_INPUT_UNVERIFIED",
            f"任务「{task_title}」的必需输入还没写清，不能假装可执行：{listed}。"
            "请先在任务上提问，或请负责人补充资料（source 资料来源 / locator 准确入口 / version 版本 / status 现状与接续）；"
            "外部资料是否可读由执行宿主核验，平台不扫描本机也不保存令牌。",
        )


def draft_plan_overview(payload: Any, conn: Any = None, principal: Any = None) -> dict:
    """预览/评审共用：逐任务摊开实际前置、顺序关系、输入准备度与风险。

    conn/principal 给了才尝试按当前企业权限解析内部能力是否可用；外部资料永远标宿主核验。
    """
    entries = _entries_with_milestone(payload)
    unlocks: dict[str, list[str]] = {ref: [] for ref, _, _ in entries}
    for ref, task, _ in entries:
        deps = task.get("dependency_task_ids")
        if isinstance(deps, list):
            for d in deps:
                if isinstance(d, str) and d in unlocks:
                    unlocks[d].append(ref)
    prereq_risks = {r["client_ref"]: r for r in declared_prerequisite_risks(payload)}
    tasks_out: list[dict] = []
    risks: list[dict] = []
    basis_required: list[str] = []
    for ref, task, mname in entries:
        raw_deps = task.get("dependency_task_ids")
        deps = list(raw_deps) if isinstance(raw_deps, list) else []
        inputs_out: list[dict] = []
        task_risks: list[dict] = []
        has_required_input = False
        raw_inputs = task.get("inputs")
        if isinstance(raw_inputs, list):
            for idx, item in enumerate(raw_inputs):
                if isinstance(item, dict) and item.get("kind") == "capability":
                    key = str(item.get("stable_key") or item.get("id") or "").strip()
                    required = _is_required(item)
                    has_required_input = has_required_input or required
                    entry = {"index": idx, "type": "capability", "stable_key": key,
                             "required": required, "readiness": "runtime_checked"}
                    if conn is not None and principal is not None and key:
                        from . import capabilities as _caps
                        try:
                            resolved = _caps.resolve_for_task(conn, principal, key)
                            entry.update({"readiness": "available", "title": resolved.get("title"),
                                          "source": resolved.get("source"),
                                          "version": resolved.get("version"),
                                          "fingerprint": _caps._binding_fingerprint(resolved)})
                        except CubeError as exc:
                            entry.update({"readiness": "unavailable", "reason": exc.message})
                            if required:
                                r = {"type": "required_capability_unavailable", "client_ref": ref,
                                     "title": str(task.get("title") or ref), "stable_key": key,
                                     "message": f"任务「{task.get('title') or ref}」的必要能力 {key} 当前不可用：{exc.message}"}
                                task_risks.append(r)
                    inputs_out.append(entry)
                elif _is_required(item):
                    has_required_input = True
                    gaps = resource_input_gaps(item)
                    entry = {"index": idx, "type": "resource",
                             "required": True, "source": item.get("source"),
                             "locator": item.get("locator"), "version": item.get("version"),
                             "status": "incomplete" if gaps else "host_to_verify",
                             "missing_fields": gaps, "host_verification_required": True}
                    inputs_out.append(entry)
                    if gaps:
                        r = {"type": "required_resource_incomplete", "client_ref": ref,
                             "title": str(task.get("title") or ref),
                             "missing_fields": gaps,
                             "message": f"任务「{task.get('title') or ref}」的必需输入第 {idx + 1} 项缺少/模糊："
                                        + "、".join(gaps) + "。补齐后才能领取；外部资料是否真能访问由执行宿主核验。"}
                        task_risks.append(r)
                elif isinstance(item, dict):
                    entry = {"index": idx, "type": "reference", "required": False,
                             "readiness": "unstructured_optional", "summary": item.get("text") or item.get("title") or item.get("stable_key")}
                    inputs_out.append(entry)
                else:
                    entry = {"index": idx, "type": "text", "required": False,
                             "readiness": "legacy_text_unverified", "summary": str(item)[:300]}
                    inputs_out.append(entry)
        if ref in prereq_risks:
            task_risks.append(prereq_risks[ref])
        if task_risks:
            basis_required.append(ref)
        elif has_required_input:
            basis_required.append(ref)
        risks.extend(task_risks)
        pos = task.get("position")
        try:
            pos_val = float(pos) if pos is not None and str(pos).strip() != "" else None
        except (TypeError, ValueError):
            pos_val = None
        tasks_out.append({
            "client_ref": ref, "milestone": mname, "title": str(task.get("title") or "未命名任务"),
            "position": pos_val, "position_missing": pos_val is None,
            "depends_on": deps, "depends_on_empty": len(deps) == 0,
            "unlocks": unlocks.get(ref, []),
            "required_inputs": has_required_input,
            "inputs": inputs_out, "flags": task_risks,
        })
    return {"tasks": tasks_out, "risks": risks,
            "review_basis_required_for": sorted(set(basis_required), key=lambda r: [x[0] for x in entries].index(r))}


_NEG_INDEPENDENT = re.compile(
    r"(不|并非|非|不是|不能|不可|无法|禁止|不得|绝不可能|不可以)[^。；;，,\n]{0,4}"
    r"(独立|并行|同时推进|同时做|同时进行)"
    r"|(没有|缺乏|无)[^。；;，,\n]{0,4}(独立|并行)"
)
_POS_INDEPENDENT = re.compile(
    r"(确为独立|确实独立|确实可独立|互相独立|彼此独立|相互独立|独立于|可独立|可以独立|能独立|"
    r"确为并行|确实并行|可并行|可以并行|能并行|可同时推进|可以同时推进|可同时进行|可以同时进行|"
    r"可同时做|互不依赖|互不影响|无需等待|不需要等待|不需要先等|可不等待|无需先等|不依赖对方|不依赖它|均不依赖)"
)


_SAFE_NON_DEPENDENCE = re.compile(
    r"(互不依赖|彼此不依赖|相互不依赖|双方不依赖|两者不依赖|两类不依赖|它们不依赖|"
    r"不依赖对方|不依赖它|不依赖此|不依赖该|不依赖这两项|不依赖本项|"
    r"不依赖前一?项|不依赖阶段[一二三四五六七八九十\d]+)"
)


def _negates_independence(text: str) -> bool:
    # 先剔除「互不依赖」「不依赖对方」这类正向短语，防止其中的“不…独立/并行”被误当反话。
    cleaned = _SAFE_NON_DEPENDENCE.sub("", text)
    return bool(_NEG_INDEPENDENT.search(cleaned))


def _substantive_basis(value: Any) -> bool:
    """去掉空泛的「已确认/无问题」拼接后，仍要有实质内容。"""
    text = str(value or "").strip()
    if len(text) < 8:
        return False
    normalized = re.sub(r"[\s，。；;,:：!！。.、]+", "", text).lower()
    rest = normalized
    for weak in sorted({re.sub(r"[\s，。；;,:：!！。.、]+", "", w).lower() for w in _WEAK_BASIS},
                       key=len, reverse=True):
        if weak:
            rest = rest.replace(weak, "")
    return len(rest) >= 6


def review_basis_gaps(payload: Any, task_basis: Any, conn: Any = None,
                      principal: Any = None) -> tuple[list[str], list[dict]]:
    """独立评审 accept 前：对存在风险或明确必需输入的任务逐项要有核对依据。"""
    overview = draft_plan_overview(payload, conn, principal)
    by_ref: dict[str, dict] = {}
    if task_basis is not None:
        if not isinstance(task_basis, list):
            raise CubeError("INVALID_ARGUMENT",
                            "task_basis 必须是数组，每项形如 {client_ref, dependencies, inputs}")
        for item in task_basis:
            if not isinstance(item, dict):
                raise CubeError("INVALID_ARGUMENT", "task_basis 每一项必须是对象 {client_ref, dependencies, inputs}")
            ref = str(item.get("client_ref") or "").strip()
            if not ref:
                raise CubeError("INVALID_ARGUMENT", "task_basis 每一项都要有 client_ref")
            by_ref[ref] = item
    required_refs = overview.get("review_basis_required_for") or []
    risk_by_ref: dict[str, list[dict]] = {}
    for r in overview["risks"]:
        risk_by_ref.setdefault(r["client_ref"], []).append(r)
    gaps: list[str] = []
    for ref in required_refs:
        entry = by_ref.get(ref) or {}
        flags = risk_by_ref.get(ref) or []
        task_meta = next((t for t in overview["tasks"] if t["client_ref"] == ref), {})
        need_dep = any(f["type"] == "declared_prerequisite_without_dependency" for f in flags)
        need_input = any(f["type"] in ("required_resource_incomplete", "required_capability_unavailable")
                         for f in flags) or task_meta.get("required_inputs")
        if need_dep:
            note = entry.get("dependencies") or entry.get("note")
            if not _substantive_basis(note):
                gaps.append(f"{ref}「{task_meta.get('title')}」：必须为前置写核对依据（dependencies），"
                            "至少说明实际依赖值、业务为什么需要它；不能只写「顺序明确/已确认」")
            else:
                deps_empty = not (task_meta.get("depends_on") or [])
                text = str(note)
                if deps_empty and _negates_independence(text):
                    gaps.append(f"{ref}「{task_meta.get('title')}」：依据明确说了不独立/不能并行，"
                                "dependency_task_ids 却仍为空。必须改稿绑定实际前置后重新送审，不能靠一句否定式依据放行。")
                elif deps_empty and not _POS_INDEPENDENT.search(text):
                    gaps.append(f"{ref}「{task_meta.get('title')}」：dependency_task_ids 仍为空，"
                                "而依据没有明确说明为什么确实可以独立并行（只写「顺序明确」或反话不算）。"
                                "请改草案绑定实际前置，或在 dependencies 写明确实独立的理由。")
        if need_input:
            note = entry.get("inputs") or entry.get("note")
            if not _substantive_basis(note):
                gaps.append(f"{ref}「{task_meta.get('title')}」：必须为必需输入写核对依据（inputs），"
                            "说明每项必需输入的来源/版本/当前是否可得、缺的如何取得；不能只写「资料齐全」。")
    return gaps, overview


# 疑似「只能在本轮通过之后才成立」的说法。
# 只列确凿的：宁可少提示，也不要满屏误报让人直接无视。
# (正则, 命中说明)
_POST_HOC_PATTERNS: list[tuple[str, str]] = [
    (r"已(审定|冻结|定稿|固化|批准|签批|盖章)", "「已审定/已冻结/已定稿」只能在本轮通过之后成立"),
    (r"已(签约|付费|付款|打款|下单)", "「已签约/已付费」是商业动作的结果，不是本轮验收前提"),
    (r"已(上线|投产|发布到生产)", "「已上线/已投产」通常是交付之后的状态"),
    (r"(客户|甲方|对方|采购方)已(确认|认可|签收|验收)", "对方确认要等交付之后才拿得到"),
    (r"待[^，。；]{0,12}(完成|确认|审批|回复|签约|付款)(后|之后)", "「待…之后」的那个东西现在还不存在"),
    (r"(等|待)[^，。；]{0,12}(完成|确认|审批|回复)(后|之后|再)", "「等…之后」的那个东西现在还不存在"),
    (r"经[^，。；]{0,12}确认(后|之后)", "要等别人先动作，本轮做不到"),
    (r"以[^，。；]{0,20}为准", "「以…为准」的前提是那份东西已经存在"),
]

# 明显「现在就能当场核对」的说法：命中就不提示，避免误伤正常验收。
_CHECKABLE_NOW = (
    "现有", "当前", "本次", "本轮", "当场", "可复现", "可核对",
    "路径", "截图", "录屏", "链接", "命令", "文件", "日志", "接口返回", "对比",
)


def _rewrite_hint(trigger: str) -> str:
    """给一句能直接照抄的改写。只提建议，不替人改合同。"""
    return (
        "建议改成「本表/本稿为待审定草案，本次评审通过即视为审定冻结」，"
        "并把「" + trigger + "」另写成一条待办（写清谁在什么时候确认）。"
    )


def _acceptance_hits(where: str, items: Any) -> list[dict]:
    """在一个验收/检查项清单里找疑似「事后才成立」的条件。"""
    import re as _re
    out: list[dict] = []
    for raw in (items or []):
        text = str(raw or "").strip()
        if not text:
            continue
        # 已经写明「现在就能核对」的，不提示。
        if any(word in text for word in _CHECKABLE_NOW):
            continue
        for pattern, why in _POST_HOC_PATTERNS:
            m = _re.search(pattern, text)
            if m is None:
                continue
            trigger = m.group(0)
            out.append({
                "where": where,
                "text": text,
                "trigger": trigger,
                "reason": why + "；写成验收前置条件，执行方按字面永远做不到。",
                "suggestion": _rewrite_hint(trigger),
            })
            break
    return out


def post_hoc_acceptance_hints(payload: Any) -> list[dict]:
    """找出草案里疑似「只能评审通过之后才成立」的验收项。

    为什么要在发布/评审时提示：合同写出一条当时做不到的验收，
    执行方只能反复返工、评审人只能反复退回——两边都没做错，错在合同。
    这条**只提示，不拦发布，也不替人改合同**：是不是真的做不到，
    只有写合同和审合同的人知道。
    """
    if not isinstance(payload, dict):
        return []
    hints: list[dict] = []
    for mi, milestone in enumerate(payload.get("milestones") or []):
        if not isinstance(milestone, dict):
            continue
        mname = milestone.get("name") or ("里程碑%d" % (mi + 1))
        for task in (milestone.get("tasks") or []):
            if not isinstance(task, dict):
                continue
            tname = task.get("title") or "未命名任务"
            where = "「%s」的「%s」" % (mname, tname)
            hints.extend(_acceptance_hits(where + " 验收", task.get("acceptance")))
            hints.extend(_acceptance_hits(where + " 检查项", task.get("checklist")))
    # 同一段文字在多处出现时只留一条，避免满屏重复。
    seen: set[tuple[str, str]] = set()
    uniq: list[dict] = []
    for h in hints:
        key = (h["where"], h["text"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(h)
    return uniq


# 判定「一条验收里塞了多个判定点」的并列标记。
# 只用明确的并列词，不用「并」「且」这种单字 —— 单字误判率高
# （"并说明" 是顺承不是并列）。
_PARALLEL_MARKS = ("；", ";", "①", "②", "③", "④", "⑤")

# 长度阈值：超过这个字数基本不可能是"一句可判定的话"。
# 取 60 是实测中位数（现役验收平均 34 字，验收写清的都在 60 内）。
_ACCEPTANCE_LONG = 60


def acceptance_shape_hints(payload: Any) -> list[dict]:
    """找出「一条验收里塞了多个判定点」或「写成一整段」的条目。

    **只提示，不拦发布。** 为什么：
    判「是不是多个判定点」靠词表，准确率不可能 100%；
    硬拦会把本来合理的写法挡住（例如一条验收里带一个括号补充说明）。
    先提示，看清真实使用再决定要不要收紧。

    依据（2026-11-27 实测）：现役 711 条验收里 246 条（35%）一句话
    含 2 个以上并列内容，正是"散文式验收"的表现。
    """
    out: list[dict] = []
    if not isinstance(payload, dict):
        return out
    for ms in (payload.get("milestones") or []):
        if not isinstance(ms, dict):
            continue
        for task in (ms.get("tasks") or []):
            if not isinstance(task, dict):
                continue
            title = str(task.get("title") or "").strip()
            where = "任务「%s」" % (title[:20] + ("…" if len(title) > 20 else ""))
            for idx, raw in enumerate(task.get("acceptance") or [], 1):
                text = str(raw or "").strip()
                if not text:
                    continue
                marks = [m for m in _PARALLEL_MARKS if m in text]
                reasons = []
                if marks:
                    reasons.append("含并列标记 %s，像是一个条目里塞了多件事"
                                   % "、".join(marks[:3]))
                if len(text) > _ACCEPTANCE_LONG:
                    reasons.append("有 %d 字，像一整段而不是一句可判定的话"
                                   % len(text))
                if reasons:
                    out.append({
                        "where": where + " 验收第 %d 条" % idx,
                        "text": text,
                        "reason": "；".join(reasons),
                        "suggestion": (
                            "验收只写总体口径（1-3 条）；可逐条判定的条目"
                            "写成 checklist 的条目，并在每条 details 里写明"
                            "「做到什么程度算过」。"
                        ),
                    })
    return out


def acceptance_shape_gap_lines(payload: Any) -> list[str]:
    """把上面那些提示压成预览里能直接看的几行。"""
    hints = acceptance_shape_hints(payload)
    if not hints:
        return []
    lines = []
    for h in hints[:6]:
        lines.append("%s：%s —— 建议：%s" % (h["where"], h["reason"], h["suggestion"]))
    if len(hints) > 6:
        lines.append("…另有 %d 条同类提示" % (len(hints) - 6))
    return lines


def checklist_count_hints(payload: Any) -> list[dict]:
    """找出「验收条数与检查项条数差很多」的任务。

    为什么提示：验收留口径、检查项承载可判定条目，两者本来就允许数量不同。
    但**差得太多通常说明有一边写漏了**——要么验收没写全，
    要么检查项没把可判定条目拆出来。让人自己看一眼，比不提示强。
    """
    out: list[dict] = []
    if not isinstance(payload, dict):
        return out
    for ms in (payload.get("milestones") or []):
        if not isinstance(ms, dict):
            continue
        for task in (ms.get("tasks") or []):
            if not isinstance(task, dict):
                continue
            acc_n = len([x for x in (task.get("acceptance") or [])
                         if str(x or "").strip()])
            chk_n = len([x for x in (task.get("checklist") or [])
                         if (str(x or "").strip() if not isinstance(x, dict)
                             else str(x.get("body") or "").strip())])
            if acc_n == 0 or chk_n == 0:
                continue
            # 判定线：检查项比验收少（说明可判定条目没拆出来）
            # 或检查项比验收多 5 倍以上（说明检查项写得过细，验收跟不上）
            if chk_n < acc_n or chk_n > acc_n * 5:
                title = str(task.get("title") or "").strip()
                out.append({
                    "where": "任务「%s」" % (title[:20] + ("…" if len(title) > 20 else "")),
                    "text": "验收 %d 条 / 检查项 %d 条" % (acc_n, chk_n),
                    "reason": ("检查项比验收少，说明可逐条判定的内容没拆到 checklist"
                               if chk_n < acc_n else
                               "检查项比验收多 5 倍以上，验收可能没覆盖到全部判定点"),
                    "suggestion": "验收写总体口径（1-3 条），可判定条目进 checklist。",
                })
    return out


def acceptance_hint_gaps(payload: Any) -> list[str]:
    """把事后条件提示压成预览/评审时能直接看的几行。"""
    hints = post_hoc_acceptance_hints(payload)
    if not hints:
        return []
    lines = [
        "疑似「事后才成立」的验收条件（%d 处）——这是提示，不会拦发布；"
        "执行方按字面可能永远做不到，建议改写后再发布：" % len(hints)
    ]
    for h in hints:
        lines.append(
            "· " + h["where"] + "：" + h["text"] + "（命中「" + h["trigger"]
            + "」）→ " + h["suggestion"]
        )
    return lines


def static_publish_gaps(payload: Any) -> list[str]:
    """草案里**现在就看得见**的发布缺项（不查库的静态部分）。

    用途：预览时就把「缺项目名称」「缺项目类型」「一次性项目缺日期」
    摊开，别让人到发布那一刻才知道。
    """
    gaps: list[str] = []
    if not project_name_of(payload):
        gaps.append(
            "项目本身：缺项目名称（project_name，或别名 name）——"
            "正式发布必须有名字，不能默认成「未命名项目」"
        )
    # _project_schedule 在 service.py（它同时负责把值落库）。
    # 这里延迟导入，避免 planning ↔ service 的模块级循环依赖。
    from .service import _project_schedule

    try:
        _kind, _end, schedule_gaps = _project_schedule(payload if isinstance(payload, dict) else {})
    except CubeError as exc:
        # 非法值（如日期写成 2026/12/31）：预览里当缺项提示，不让预览整个失败。
        gaps.append(f"项目本身：{exc.message}")
        return gaps
    gaps.extend(schedule_gaps)
    # 三个列表字段的**形状**问题：预览时就说清，别让人到发布那一刻才发现。
    # 与发布校验共用同一份判定（list_shape_gaps），两边不会说法不一致。
    gaps.extend(list_shape_gaps(payload))
    # 任务前后顺序：草案定稿时就该有，且评审要判它合不合理。
    gaps.extend(draft_dependency_gaps(payload))
    # 疑似「事后才成立」的验收条件：只提示，不拦发布。
    gaps.extend(acceptance_hint_gaps(payload))
    # 验收写法提示（一条塞多件事 / 写成一整段）：只提示，不拦发布。
    gaps.extend(acceptance_shape_gap_lines(payload))
    # 验收条数与检查项条数差太多：只提示，不拦发布。
    for _h in checklist_count_hints(payload)[:6]:
        gaps.append("%s：%s —— %s" % (_h["where"], _h["text"], _h["reason"]))
    # 任务缺预计结束日期（2026-12-01）。
    #
    # ★ 为什么必须加在这里：发布时那条门禁落在 _task_contract_gaps（要查库），
    #   而**预览**走的是本函数（纯静态、不查库）。两处口径不齐的直接后果是：
    #   预览说「可以发」，点了却被整批拒绝——人只会觉得系统在整他。
    #   实测就是这条路踩出来的：现役 5 份旧草案一条日期都没有，
    #   预览看不出来，点发布才撞墙。
    #
    # ★ 这里只判「有没有填」，判不了「填得对不对」的那部分（如日期早于今天）
    #   仍留给发布时的完整校验；预览的职责是把能提前看见的都摊开。
    for _m in (payload.get("milestones") or []) if isinstance(payload, dict) else []:
        if not isinstance(_m, dict):
            continue
        for _t in (_m.get("tasks") or []):
            if not isinstance(_t, dict):
                continue
            if not _t.get("planned_end_date"):
                gaps.append(
                    "任务「%s」：没填预计结束日期（planned_end_date）——"
                    "没有它就无法判断这条活有没有超期"
                    % (_t.get("title") or "未命名任务"))
    return gaps


# ============================================================ 通用校验


def _require_project_manager(conn: Any, principal: Principal, project_id: str) -> None:
    """要求变更只由原有权项目管理者提出/应用。

    复用既有口径：项目 owner/manager 或本公司合法管理员。
    browser_admin 只是网页管理权，**不能**在这里伪装成机器 is_admin。
    """
    if principal.is_admin:
        return
    from .auth import is_org_admin, project_role

    role = project_role(conn, principal.actor_id, project_id)
    if role in ("owner", "manager"):
        return
    if is_org_admin(principal):
        return
    raise CubeError("FORBIDDEN", "只有项目负责人或本公司管理员能变更任务要求")


def _require_reviewer_valid(conn: Any, principal: Principal, org: str,
                            reviewer_actor_id: str, author_actor_id: str) -> None:
    """指定审核人必须是本企业启用的身份，且与作者不是同一 Actor、无历史同代理链。

    换工具不改变人：判定一律用真实 actor 与**全部历史**委托链，
    不新造另一套独立性判定。
    """
    if not is_active_actor_in_org(conn, reviewer_actor_id, org):
        raise CubeError("FORBIDDEN", "审核人必须是本企业启用中的身份")
    if reviewer_actor_id == author_actor_id:
        raise CubeError("FORBIDDEN", "审核人不能与提交者是同一个身份")
    if same_delegation_chain(conn, reviewer_actor_id, author_actor_id):
        raise CubeError("FORBIDDEN", "审核人与提交者存在代理关系，不能算独立审核")


def _lock_source(conn: Any, source_type: str, source_id: str) -> Any:
    """锁定被审对象。审核/应用必须在同一事务里锁行，否则并发会双写。"""
    if source_type == "project_draft":
        sql = "SELECT * FROM project_drafts WHERE draft_id = :id FOR UPDATE"
    elif source_type == "task_change":
        sql = "SELECT * FROM task_change_drafts WHERE change_id = :id FOR UPDATE"
    else:
        raise CubeError("INVALID_ARGUMENT", "source_type 只支持 project_draft 或 task_change")
    row = conn.execute(text(sql), {"id": source_id}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "被审对象不存在")
    return row


# ============================================================ A 组：只允许 draft 态
#
# §10.17.1 A 组写死：「所有相关入口须明确只允许 draft 态，不能只判断
# 「不是 published/applied」——包括编辑、指定审核人、review_plan、publish/apply
# 及原预览/待审入口」。
#
# 为什么不能只判断「不是 published/applied」：作废态（voided）是**第三种**终态。
# 用「不是 published/applied」判的话，废掉的草案照样能被指定审核人、照样能审、
# 照样能发布——作废就等于没作废。
#
# 读侧（预览/审核历史）不受这条限制：合同同时要求「保留正文、旧版本/审核/审计
# 且按原权限可读」，所以读入口返回 status，客户端据此显示「已作废」。

_DRAFT_STATE_LABEL = {
    "project_draft": {"published": "已发布", "voided": "已作废"},
    "task_change": {"applied": "已应用", "voided": "已作废"},
}


def assert_draft_state(source_type: str, row: Any, what: str) -> None:
    """被审/被写对象必须**处于 draft 态**。

    抛 INVALID_TRANSITION（状态问题），不是 FORBIDDEN（权限问题）：
    这条闸门管的是「这件事现在还能不能做」，不是「你能不能做」。
    """
    if row.status == "draft":
        return
    label = _DRAFT_STATE_LABEL.get(source_type, {}).get(row.status, row.status)
    noun = "草案" if source_type == "project_draft" else "变更"
    raise CubeError("INVALID_TRANSITION", f"{noun}当前是「{label}」，{what}")


# ============================================================ N1 计划审核


def _draft_reviewer_result(conn: Any, draft_id: str, replayed: bool = False) -> dict:
    """指定审核人的结果字段。回放时按当前草案现读，形状与首次一致。"""
    row = conn.execute(
        text("SELECT draft_id, version, reviewer_actor_id, payload FROM project_drafts "
             "WHERE draft_id = :d"),
        {"d": draft_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    out = {
        "draft_id": row.draft_id,
        "reviewer_actor_id": row.reviewer_actor_id,
        "version": row.version,
        "content_hash": content_hash(draft_snapshot(row)),
    }
    if replayed:
        out["replayed"] = True
    return out


def _review_result(conn: Any, review_id: str, replayed: bool = False) -> dict:
    """审核结果字段。回放时按 review_id 现读，形状与首次一致。"""
    row = conn.execute(
        text("SELECT review_id, source_type, source_version, content_hash, decision, review_basis "
             "FROM plan_reviews WHERE review_id = :r"),
        {"r": review_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "审核记录不存在")
    out = {
        "review_id": row.review_id,
        "source_type": row.source_type,
        "source_version": row.source_version,
        "content_hash": row.content_hash,
        "decision": row.decision,
    }
    if row.review_basis is not None:
        out["review_basis"] = row.review_basis
    if replayed:
        out["replayed"] = True
    return out


def set_draft_reviewer(conn: Any, principal: Principal, draft_id: str,
                       reviewer_actor_id: str, expected_version: int,
                       idempotency_key: str | None = None) -> dict:
    """指定/改派草案审核人。**必须带 expected_version，且会增加草案 version**。

    增加 version 是关键：内容没改也不能沿用换人前的通过。
    """
    row = _lock_source(conn, "project_draft", draft_id)
    # ── 固定顺序（总控 #6269455311 §1）：当前授权 → 完整指纹 → 回放 ──
    # 1) 当前授权：只有草案所有者或管理员能指定审核人。
    #    原来这段在回放**之后**，于是被撤权/换所有者的人凭原编号
    #    还能把原对象的结果读出来。行锁与回执查询都不代替授权判定。
    if row.owner_actor_id != principal.actor_id and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有草案所有者或管理员能指定审核人")
    # 2) 指纹含调用方本次真实意图的**全部**有效字段：审核人 + expected_version。
    #    expected_version 是调用方原样带回的稳定输入，与服务端现读会变的行版本
    #    不是一回事，不该为了修 claim 就把它删掉。
    fp = request_fingerprint("plan", draft_id, None,
                             {"reviewer_actor_id": reviewer_actor_id,
                              "expected_version": expected_version})
    if idempotency_key:
        from .service import _idempotent, _replay
        replayed = _idempotent(conn, principal, idempotency_key, "set_draft_reviewer", fp)
        if replayed:
            # 回放与首次返回同形：draft_id + reviewer + version + content_hash。
            # 优先用回执里存的**首次结果原文**；旧回执没有原文才现读，
            # 并明确标成 current_state，不拿当前 version/hash 冒充原结果。
            return _replay(replayed, lambda: _draft_reviewer_result(
                conn, replayed["result_id"]))
    # 3) 状态与版本放在回放**之后**：先卡版本会把合法重试挡死。
    #    A 组：必须**明确是 draft 态**——已发布或已作废都不能再改审核人。
    assert_draft_state("project_draft", row, "不能再指定审核人")
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT",
                        f"草案版本已变化：当前 {row.version}，请求 {expected_version}")
    _require_reviewer_valid(conn, principal, row.organization_id, reviewer_actor_id,
                            row.owner_actor_id)

    _rw_mod().release_subject_claims(conn, "project_draft", draft_id, "reviewer_reassigned")
    new_version = row.version + 1
    conn.execute(
        text("UPDATE project_drafts SET reviewer_actor_id = :r, version = :v WHERE draft_id = :d"),
        {"r": reviewer_actor_id, "v": new_version, "d": draft_id},
    )
    # 收件箱：指定了审核人 ⇒ 审核人有权知道「这份计划等你审」。
    #
    # 为什么原来没有（2026-11-28 独立评审实测发现）：
    #   变更（task_change）建的时候会给审核人发 plan_pending，
    #   **计划（project_draft）这条却不发** —— 指定完审核人就石沉大海。
    #   而审核人只能从「我的计划在等谁审」那个列表里看到它，
    #   收件箱里什么都没有 ⇒ 「收件箱是唯一通知出口」在计划这条路上不成立。
    #
    # 带 version ⇒ 换审核人 / 改稿后每版各留一条，不会被 dedupe 吞掉。
    from . import inbox as _inbox_dr
    _inbox_dr.emit_plan_pending(
        conn, principal,
        organization_id=row.organization_id,
        reviewer_actor_id=reviewer_actor_id,
        # 草案不属于某个项目（project_drafts 表里没有 project_id 列），
        # 与 review_plan 里草案分支的写法保持一致：project_id 留空。
        project_id="",
        source_type="project_draft",
        source_id=draft_id,
        summary=f"计划待我审（第 {new_version} 版）",
        version=new_version,
    )
    audit(conn, principal, "set_draft_reviewer", draft_id,
          {"reviewer_actor_id": reviewer_actor_id, "version": new_version})
    result = {"draft_id": draft_id, "reviewer_actor_id": reviewer_actor_id,
              "version": new_version, "content_hash": content_hash(
                  draft_snapshot(type("R", (), {"version": new_version,
                                                "reviewer_actor_id": reviewer_actor_id,
                                                "payload": row.payload})()))}
    if idempotency_key:
        from .service import _save_receipt
        _save_receipt(conn, principal, idempotency_key, "set_draft_reviewer", draft_id, fp,
                      result_payload=result)
    return result


def review_plan(conn: Any, principal: Principal, source_type: str, source_id: str,
                expected_version: int, expected_hash: str, decision: str,
                reason: str | None, idempotency_key: str | None = None,
                task_basis: list[dict[str, Any]] | None = None) -> dict:
    """审核一个计划草案或要求变更。source_type 只支持合同里的两个已知值。"""
    if source_type not in ("project_draft", "task_change"):
        raise CubeError("NOT_FOUND", "未知的审核对象类型")
    if decision not in ("accept", "reject"):
        raise CubeError("INVALID_ARGUMENT", "decision 只能是 accept 或 reject")
    if decision == "reject" and not (reason or "").strip():
        raise CubeError("INVALID_ARGUMENT", "退回必须写明可执行的原因")

    row = _lock_source(conn, source_type, source_id)
    # ── 固定顺序（总控 #6269455311 §1）：当前授权 → 完整指纹 → 回放 ──
    # 1) 当前授权：**当前被指定**的审核人。原来的判断在回放之后，
    #    于是被改派的原审核人凭原编号还能把原审核记录读出来。
    if row.reviewer_actor_id is None:
        raise CubeError("FORBIDDEN", "该草案尚未指定审核人")
    if principal.actor_id != row.reviewer_actor_id:
        raise CubeError("FORBIDDEN", "只有当前指定的审核人可以审核")
    # 1.5) **审核时复核独立性**。
    # 独立性判定平时发生在「指定/改派审核人」那一步（_require_reviewer_valid），
    # 但那是**一次**判断：指定之后身份关系可能变（被停用），或者指定时的比较对象
    # 本来就选错了人；审核这一步不会再看一眼，独立性就被绕过去了。
    # 这里按 source_type 现读**真实作者**（草案 owner_actor_id / 变更 author_actor_id），
    # 复用同一套 _require_reviewer_valid，与 review_submission（service.py:978-984）的口径对齐。
    # 放在指纹与回放**之前**：同一编号重放也要过这道检查。
    author_id = row.owner_actor_id if source_type == "project_draft" else row.author_actor_id
    _require_reviewer_valid(conn, principal, row.organization_id,
                            principal.actor_id, author_id)
    # 2) 指纹含调用方本次真实意图的**全部**有效字段：
    #    source_type / decision / reason / expected_version / expected_hash。
    #    expected_version 与 expected_hash 是客户端原样带回的稳定输入，
    #    与服务端现读会变的行版本不是一回事，不该删掉。
    #    source_type 尤其不能少：草案与变更都用 "plan" 这一族指纹来源，
    #    少了它两个不同对象的同编号请求会撞成同一件事。
    _fp_payload = {"source_type": source_type,
                   "decision": decision, "reason": reason or "",
                   "expected_version": expected_version,
                   "expected_hash": expected_hash}
    if task_basis is not None:
        _fp_payload["task_basis"] = task_basis
    fp = request_fingerprint("plan", source_id, None, _fp_payload)
    if idempotency_key:
        from .service import _idempotent, _replay
        replayed = _idempotent(conn, principal, idempotency_key, "review_plan", fp)
        if replayed:
            # 回放与首次返回同形：review_id + source_type + source_version + content_hash + decision。
            return _replay(replayed, lambda: _review_result(conn, replayed["result_id"]))
    # 3) 状态与版本放在回放**之后**：先卡版本会把合法重试挡死。
    #    A 组：两类被审对象都必须**明确是 draft 态**。
    #    原来 task_change 判了 != 'draft'，但 project_draft **完全没有状态判断**——
    #    已发布甚至（新增的）已作废的草案照样能被审一遍。
    assert_draft_state(source_type, row, "不能再审核")
    # source_version 在两种源上分别严格取各自的 version，绝不取 requirements_version
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT",
                        f"被审对象版本已变化：当前 {row.version}，请求 {expected_version}")

    # 快照与哈希来自**唯一真源**（source_snapshot）：
    # 读详情、读审核历史、审核校验三处必须算出同一个值。
    # 以前这里内联写死一套、changes.py 又写一套，两套算法不一致时
    # 「按 list_plan_reviews 返回的 hash 审核」必然 VERSION_CONFLICT。
    snapshot = source_snapshot(source_type, row)
    chash = content_hash(snapshot)
    if chash != expected_hash:
        raise CubeError("VERSION_CONFLICT",
                        "内容指纹不一致，请重新读取当前版本后再审核")

    # 新/新版本计划：逐任务核实际前置是否为空、必需输入是否可准备。
    # 只对存在风险或明确声明必需输入的任务要求评审依据；老计划/真正并行的普通任务不被误伤。
    if source_type == "project_draft" and decision == "accept":
        from .auth import CubeError as _CE
        try:
            _basis_gaps, _overview = review_basis_gaps(row.payload, task_basis, conn, principal)
        except _CE as _exc:
            raise
        if _basis_gaps:
            raise CubeError(
                "PLAN_REVIEW_BASIS_MISSING",
                "这份计划还有需要逐项核实的准备问题，不能只写一句「顺序明确」就通过：\n· "
                + "\n· ".join(_basis_gaps),
            )
    elif source_type == "project_draft" and decision == "reject" and task_basis is not None:
        # 退回也校验形状，避免客户端字段写错却被静默吞掉。
        review_basis_gaps(row.payload, task_basis, conn, principal)
    elif source_type == "task_change" and decision == "accept":
        # 2026-12-25：变更新增任务与草案走同一份前置/必需输入核对，不能从变更路径绕过。
        # 不只看 new_tasks：只改既有任务的 patch 新增必需输入/前置要求同样要依据。
        _basis_gaps, _overview = review_basis_gaps(
            task_change_new_payload(row, conn), task_basis, conn, principal)
        if _basis_gaps:
            raise CubeError(
                "PLAN_REVIEW_BASIS_MISSING",
                "这份变更里的任务还有需要逐项核实的准备问题，不能直接通过：\n· "
                + "\n· ".join(_basis_gaps),
            )

    existing = conn.execute(
        text("SELECT review_id, content_hash, decision, reason FROM plan_reviews "
             "WHERE source_type = :t AND source_id = :i AND source_version = :v "
             "AND reviewer_actor_id = :a"),
        {"t": source_type, "i": source_id, "v": row.version, "a": principal.actor_id},
    ).one_or_none()
    if existing is not None:
        # 同一 (source, version, reviewer) 同内容重复审核回原 review_id；
        # 不同结论或原因则冲突，旧记录不可改。
        if (existing.content_hash == chash and existing.decision == decision
                and (existing.reason or "") == (reason or "")):
            # 字段集必须与首次一致（原来少了 content_hash / decision），
            # 否则同一个审核动作出现两种形状，客户端得写两套解析。
            return {"review_id": existing.review_id, "replayed": True,
                    "source_type": source_type, "source_version": row.version,
                    "content_hash": existing.content_hash, "decision": existing.decision}
        raise CubeError("CONFLICT", "该版本已有不同结论的审核记录，不能覆盖")

    review_id = new_id("prev")
    conn.execute(
        text(
            """
            INSERT INTO plan_reviews
                (review_id, organization_id, source_type, source_id, source_version,
                 content_hash, content_snapshot, reviewer_actor_id, acting_for,
                 decision, reason, review_basis)
            VALUES (:r, :o, :t, :i, :v, :h, CAST(:s AS jsonb), :a, :af, :d, :rs, CAST(:rb AS jsonb))
            """
        ),
        {"r": review_id, "o": principal.organization_id, "t": source_type, "i": source_id,
         "v": row.version, "h": chash, "s": canonical_json(snapshot),
         "a": principal.actor_id, "af": principal.acting_for, "d": decision,
         "rs": reason, "rb": canonical_json(task_basis) if task_basis is not None else None},
    )
    # 收件箱收口：这份计划/变更的「等我审」已经处理掉了，关掉它。
    #
    # ★ 2026-11-28：**只关 plan_pending**（等我审），不要连带关掉
    #   「等我应用 / 等我发布」那两条。
    #   原来只按对象匹配 ⇒ 评审通过时把「等我应用」也关了（记成「已通过」），
    #   等真去应用时那条已是 done、标签改不了 ⇒ 应用侧永远记不对。
    #   实测：chg-bc1802de86b345e8 被 accept 三次，它的 change_ready_to_apply
    #   事件 done_action 停在「已通过」，而 apply 审计在 23:09:58 —— 标签与事实不符。
    from . import inbox as _inbox_p
    if source_type == "task_change":
        _inbox_p.resolve_by_subject(conn, subject_type="task_change",
                                    subject_ids=[source_id],
                                    event_types=[_inbox_p.EVENT_PLAN_PENDING],
                                    done_action=f"已{'通过' if decision == 'accept' else '退回'}")
    else:
        _inbox_p.resolve_by_subject(conn, subject_type="project_draft",
                                    subject_ids=[source_id],
                                    event_types=[_inbox_p.EVENT_PLAN_PENDING],
                                    done_action=f"已{'通过' if decision == 'accept' else '退回'}")
    # 评审通过 ≠ 事情办完了：还要有人把变更应用 / 把计划发布。
    # 这一步落到**作者 / 计划负责人**头上，不是落到审核人头上——审核人已经干完他的活。
    # 不落到待办里靠人自己想起来，而是进收件箱：谁的下一步，谁就收到。
    if decision == "accept":
        _next_owner = (row.owner_actor_id if source_type == "project_draft"
                       else row.author_actor_id)
        if _next_owner and _next_owner != principal.actor_id:
            if source_type == "task_change":
                _inbox_p.emit(
                    conn, organization_id=row.organization_id,
                    recipient_actor_id=_next_owner,
                    event_type=_inbox_p.EVENT_CHANGE_READY_TO_APPLY,
                    project_id=row.project_id,
                    task_id=None, subject_type="task_change", subject_id=source_id,
                    summary=f"变更评审通过，等你应用（第 {row.version} 版）",
                    # ★ 2026-11-28：带版本 —— 改稿后每版各留一条「等你应用」。
                    #   不带版本的话主体（change_id）没变、dedupe 命中 ⇒
                    #   改稿后再评审通过时，新交棒提示被幂等吞掉 ⇒
                    #   作者收件箱里留着**过期版本**的提示（实测：第 1 版评审通过后
                    #   改到第 2 版再评审，第 2 版那条根本发不出去）。
                    #   配套：apply 时要关掉这个变更**所有版本**的交棒事件。
                    version=row.version,
                )
            else:
                _inbox_p.emit(
                    conn, organization_id=row.organization_id,
                    recipient_actor_id=_next_owner,
                    event_type=_inbox_p.EVENT_PLAN_READY_TO_PUBLISH,
                    project_id=None,
                    task_id=None, subject_type="project_draft", subject_id=source_id,
                    summary=f"计划评审通过，等你发布（第 {row.version} 版）",
                    # 同上：带版本 ⇒ 改稿后每版各留一条交棒提示。
                    version=row.version,
                )
    _audit_detail = {"source_type": source_type, "source_id": source_id, "version": row.version,
                     "decision": decision}
    if task_basis is not None:
        _audit_detail["task_basis"] = task_basis
    _rw_mod().complete_review(conn, principal, source_type, source_id, row.version, decision)
    audit(conn, principal, "review_plan", review_id, _audit_detail)
    result = {"review_id": review_id, "replayed": False, "source_type": source_type,
              "source_version": row.version, "content_hash": chash, "decision": decision}
    if task_basis is not None:
        result["review_basis"] = task_basis
    if idempotency_key:
        from .service import _save_receipt
        _save_receipt(conn, principal, idempotency_key, "review_plan", review_id, fp,
                      result_payload=result)
    return result


def list_plan_reviews(conn: Any, principal: Principal, source_type: str,
                      source_id: str, brief: bool = False) -> dict:
    """该对象的**当前版本 + 审核历史**（读审核依据用这里返回的值）。

    返回的 `current.content_hash` 与 `current.version` 就是 `review_plan` 要用的
    `expected_hash` / `expected_version`——同一份快照、同一套算法，不另算一遍。

    读权限（判定顺序固定）：
    1. **组织与有效身份**：跨数据域、非本公司启用中的身份一律拒；
    2. **该对象当前指定审核人 / 原作者**：能读自己被要求审核的那份依据；
    3. **项目管理权**：项目负责人 / 本公司管理员。

    第 2 条不是给管理权，只是把「该审的人能看见审核依据」补回来：
    以前先判项目管理权，于是**当前指定审核人**被挡在门外——
    该审的人看不到依据、总控反而看得到，审核只能绕开文档指引的路径。
    """
    if source_type not in ("project_draft", "task_change"):
        raise CubeError("NOT_FOUND", "未知的审核对象类型")
    row = _lock_source(conn, source_type, source_id)
    # ── 组织与有效身份边界（先于任何角色判定）──────────────────────────
    require_org(conn, principal, row.organization_id)
    if not is_active_actor_in_org(conn, principal.actor_id, row.organization_id):
        raise CubeError("FORBIDDEN", "只有本公司启用中的身份能查看审核记录")
    if source_type == "project_draft":
        if row.owner_actor_id != principal.actor_id and not principal.is_admin \
                and principal.actor_id != row.reviewer_actor_id:
            raise CubeError("FORBIDDEN", "无权查看该草案的审核记录")
    else:
        # 先看「是不是该对象当前指定审核人 / 原作者」，再看项目管理权。
        # 读权限不等于管理权：被指定审核人只多一条「读依据 + 完成审核」的路。
        if principal.actor_id not in (row.reviewer_actor_id, row.author_actor_id):
            _require_project_manager(conn, principal, row.project_id)

    rows = conn.execute(
        text("SELECT review_id, source_version, content_hash, reviewer_actor_id, "
             "acting_for, decision, reason, created_at, review_basis FROM plan_reviews "
             "WHERE source_type = :t AND source_id = :i ORDER BY created_at"),
        {"t": source_type, "i": source_id},
    ).all()
    current = {
        "version": row.version,
        "reviewer_actor_id": row.reviewer_actor_id,
        "status": row.status,
        # 与审核校验同一个算法（source_content_hash）：
        # 变更类对象按含 project_id 的变更快照算，草案类按草案快照算。
        "content_hash": source_content_hash(source_type, row),
        # 审核人必须先看清被审的全文才能给结论。app.js 的预览读 cur.payload，
        # 之前这里没返回，页面只能渲染 {}——"先看再审"实际是空审。
        # 版本与哈希仍由服务端现算，前端不自报。
        "payload": row.payload,
        # 疑似「事后才成立」的验收条件：审核时就把话摊在审核人面前。
        # 预览与发布也各有一份同样的提示；这里是给**审核这一步**用的。
        # 只提示：不挡审核、不替人改合同。
        "acceptance_hints": (post_hoc_acceptance_hints(row.payload)
                             if source_type == "project_draft" else []),
        # 2026-12-25：审核人只调 /reviews 也能看到逐任务实际前置/顺序/输入与风险。
        "task_plan": (draft_plan_overview(row.payload, conn, principal)
                      if source_type == "project_draft" else
                      draft_plan_overview(task_change_new_payload(row, conn), conn, principal))
    }
    if brief:
        # 轻量模式：只给判重所需最小字段，不下草案全文/历史理由全文。
        return {
            "brief": True,
            "current": {"version": current["version"],
                        "status": current["status"],
                        "content_hash": current["content_hash"],
                        "reviewer_actor_id": current["reviewer_actor_id"]},
            "reviews": [{"source_version": r.source_version,
                         "decision": r.decision,
                         "reviewer_actor_id": r.reviewer_actor_id}
                        for r in rows],
        }

    return {
        "current": current,
        "reviews": [
            {"review_id": r.review_id, "source_version": r.source_version,
             "content_hash": r.content_hash, "reviewer_actor_id": r.reviewer_actor_id,
             "acting_for": r.acting_for, "decision": r.decision, "reason": r.reason,
             "review_basis": r.review_basis,
             "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in rows
        ],
    }


def assert_draft_approved(conn: Any, row: Any) -> None:
    """发布前：当前 version + 当前 hash + 当前指定人，必须有一票独立 accept。

    审核**不自动发布**，也没有管理员免审旁路。
    """
    if row.reviewer_actor_id is None:
        raise CubeError("FORBIDDEN", "该草案尚未指定审核人，不能发布")
    chash = content_hash(draft_snapshot(row))
    acc = conn.execute(
        text("SELECT 1 FROM plan_reviews WHERE source_type = 'project_draft' "
             "AND source_id = :i AND source_version = :v AND content_hash = :h "
             "AND reviewer_actor_id = :a AND decision = 'accept' LIMIT 1"),
        {"i": row.draft_id, "v": row.version, "h": chash, "a": row.reviewer_actor_id},
    ).one_or_none()
    if acc is None:
        raise CubeError("FORBIDDEN",
                        "当前版本与当前指定审核人还没有通过的独立审核，不能发布")


def _task_reviewer_assignments(payload: Any) -> list[dict]:
    """逐条列出计划里**写明的**审核安排（不继承、不隐藏、不补默认值）。

    结构不对时给**可读的结构化错误**（INVALID_ARGUMENT）：
    - 不自动解包未知 item 结构（旧写法 `.get` 遇到非 dict 直接抛 AttributeError → 500）；
    - 不静默跳过（跳过了就等于把这条任务从审核分工里抹掉，评审会少看一条）；
    - 不把整个草案当成空草案返回（那等于告诉调用方「这份草案没有任务」）。
    """
    if payload is None:
        return []
    if not isinstance(payload, dict):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"草案 payload 必须是对象（JSON object），现在存的是 {type(payload).__name__}",
        )

    milestones = payload.get("milestones")
    if milestones is None:
        return []
    if not isinstance(milestones, list):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"草案字段 milestones 必须是数组（里程碑列表），现在存的是 {type(milestones).__name__}",
        )

    out: list[dict] = []
    for mi, m in enumerate(milestones):
        if not isinstance(m, dict):
            raise CubeError(
                "INVALID_ARGUMENT",
                f"草案字段 milestones[{mi}] 必须是对象（含 name 与 tasks），"
                f"现在存的是 {type(m).__name__}",
            )
        tasks = m.get("tasks")
        if tasks is None:
            continue
        if not isinstance(tasks, list):
            raise CubeError(
                "INVALID_ARGUMENT",
                f"草案字段 milestones[{mi}].tasks 必须是数组（任务列表），"
                f"现在存的是 {type(tasks).__name__}",
            )
        for ti, t in enumerate(tasks):
            if not isinstance(t, dict):
                raise CubeError(
                    "INVALID_ARGUMENT",
                    f"草案字段 milestones[{mi}].tasks[{ti}] 必须是对象"
                    "（含 title / objective / acceptance 等），"
                    f"现在存的是 {type(t).__name__}",
                )
            out.append({
                "milestone": m.get("name") or "未命名里程碑",
                "title": t.get("title") or "未命名任务",
                "workstation_id": t.get("workstation_id"),
                "assigned_actor_id": t.get("assigned_actor_id"),
                "reviewer_actor_id": t.get("reviewer_actor_id"),
            })
    return out



def _preview_gaps(row: Any) -> list[str]:
    """预览时的发布缺项 = 静态缺项 + 只有查草案才知道的两类「没人管」。

    为什么单独加这两类：`static_publish_gaps` 只看 payload 形状，
    看不到「草案本身没指定评审人」与「任务没写明审核人」——
    这两件事恰恰是发布时才炸、而且炸的时候人已经以为改完了。
    这里提前说出来，让人在预览阶段就能补。**只提示，不替人指定。**
    """
    gaps = static_publish_gaps(row.payload)
    if not row.reviewer_actor_id:
        gaps.append(
            "草案本身：还没指定独立评审人——现在这份计划没有任何人收到，"
            "也不会自动进任何人的待审队列；发布时会被硬拦。请先指定评审人"
        )
    payload = row.payload if isinstance(row.payload, dict) else {}
    missing_reviewer: list[str] = []
    for m in (payload.get("milestones") or []):
        mname = m.get("name") or "未命名里程碑"
        for t in (m.get("tasks") or []):
            if not (t.get("reviewer_actor_id") or ""):
                missing_reviewer.append(f"「{mname}」的「{t.get('title') or '未命名任务'}」")
    if missing_reviewer:
        gaps.append(
            "以下任务没写明独立审核人（发布时会拦）：" + "；".join(missing_reviewer)
        )
    return gaps


def draft_preview(conn: Any, principal: Principal, draft_id: str) -> dict:
    """只给当前指定 reviewer 的最小预览权；不因此放开别人的草案/项目/知识。"""
    row = conn.execute(
        text("SELECT * FROM project_drafts WHERE draft_id = :d"), {"d": draft_id}
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    from .auth import require_org

    require_org(conn, principal, row.organization_id)
    if principal.actor_id not in (row.owner_actor_id, row.reviewer_actor_id) \
            and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有草案所有者或当前指定审核人可以预览")
    hist = list_plan_reviews(conn, principal, "project_draft", draft_id) \
        if principal.actor_id in (row.owner_actor_id, row.reviewer_actor_id) or principal.is_admin \
        else {"current": {}, "reviews": []}
    return {
        "draft_id": row.draft_id, "version": row.version, "status": row.status,
        "owner_actor_id": row.owner_actor_id,
        "reviewer_actor_id": row.reviewer_actor_id,
        "content_hash": content_hash(draft_snapshot(row)),
        "payload": row.payload,
        # 每条任务**实际**的审核安排。发布校验要求任务自己写明审核人，
        # 预览就必须把这份分工原样摊开——独立计划评审才看得见「谁审哪条」，
        # 而不是只看到草案层面的一个审核人，然后发布时才发现缺人。
        "reviewer_assignment": _task_reviewer_assignments(row.payload),
        # 现在就看得见的发布缺项（缺项目名、缺项目类型、一次性项目缺日期……）。
        # 预览就说清，别让人到发布那一刻才知道。
        "publish_gaps": _preview_gaps(row),
        # 逐任务实际前置/顺序/受影响项/输入准备度与风险（2026-12-25）。
        # 评审与起草看到同一份；顺序、硬前置由业务决定，平台只把事实摊开并核依据。
        "task_plan": draft_plan_overview(row.payload, conn, principal),
        # 分工也摊开：谁干几条、哪个里程碑压在同一个人身上。
        # **只提醒不拦** —— 分工是总控的决定权，但要在发布前让他看见。
        "assignment_notes": assignment_notes(row.payload),
        # 分工确认状态：发布前需要老板确认过分工；确认**绑定版本**，改稿即失效。
        "assignment_needs_confirmation": assignment_needs_confirmation(row.payload),
        "assignment_confirmation": assignment_confirmation_state(row),
        # **谁起草、谁授权**：这两个字段是「AI 起草的计划必须由真人确认分工」
        # 的落地依据。起草人只是动笔的那一方，**确认权在授权方**。
        "drafted_by": row.drafted_by,
        "authorizer_actor_id": row.authorizer_actor_id or row.owner_actor_id,
        "reviews": hist["reviews"],
    }


def _rw_mod():
    from . import review_work as _rw
    return _rw


def my_pending_reviews(conn: Any, principal: Principal) -> dict:
    """「我的待办」聚合：**当前指定给我**且还没审过的计划/变更。

    不要求 Reviewer 猜 draft_id / change_id。
    同时带出我作为作者的待审项，方便作者看到「我的计划在等谁审」。

    「还没审过」的口径：**当前版本已有独立 accept 就不算「等我审」**。
    已审核（通过）但尚未发布/应用的，状态是「等发布 / 等应用」，不是「等我审」——
    混进待审队列等于让审核人以为还有一票没投。
    """
    drafts = conn.execute(
        text(
            """
            SELECT d.draft_id, d.version, d.status, d.owner_actor_id, d.reviewer_actor_id,
                   d.payload->>'project_name' AS project_name, d.created_at,
                   EXISTS (SELECT 1 FROM plan_reviews p
                           WHERE p.source_type = 'project_draft' AND p.source_id = d.draft_id
                             AND p.source_version = d.version AND p.decision = 'accept') AS accepted,
                   EXISTS (SELECT 1 FROM plan_reviews p
                           WHERE p.source_type = 'project_draft' AND p.source_id = d.draft_id
                             AND p.source_version = d.version AND p.decision IN ('accept','reject')) AS decided
            FROM project_drafts d
            WHERE d.organization_id = :o AND d.status = 'draft'
              AND d.reviewer_actor_id = :aid
            ORDER BY d.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    changes = conn.execute(
        text(
            """
            SELECT c.change_id, c.version, c.status, c.project_id, c.author_actor_id,
                   c.reviewer_actor_id, c.reason, c.created_at,
                   p.name AS project_name,
                   jsonb_array_length(COALESCE(c.payload->'items', '[]'::jsonb)) AS task_count,
                   EXISTS (SELECT 1 FROM plan_reviews pr
                           WHERE pr.source_type = 'task_change' AND pr.source_id = c.change_id
                             AND pr.source_version = c.version AND pr.decision = 'accept') AS accepted,
                   EXISTS (SELECT 1 FROM plan_reviews pr
                           WHERE pr.source_type = 'task_change' AND pr.source_id = c.change_id
                             AND pr.source_version = c.version AND pr.decision IN ('accept','reject')) AS decided
            FROM task_change_drafts c
            JOIN projects p ON p.project_id = c.project_id
            WHERE c.organization_id = :o AND c.status = 'draft'
              AND c.reviewer_actor_id = :aid
            ORDER BY c.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    # 我起草、还等别人审的
    my_drafts = conn.execute(
        text(
            """
            SELECT d.draft_id, d.version, d.reviewer_actor_id,
                   d.payload->>'project_name' AS project_name,
                   EXISTS (SELECT 1 FROM plan_reviews p
                           WHERE p.source_type = 'project_draft' AND p.source_id = d.draft_id
                             AND p.source_version = d.version AND p.decision = 'accept') AS accepted,
                   EXISTS (SELECT 1 FROM plan_reviews p
                           WHERE p.source_type = 'project_draft' AND p.source_id = d.draft_id
                             AND p.source_version = d.version AND p.decision IN ('accept','reject')) AS decided
            FROM project_drafts d
            WHERE d.organization_id = :o AND d.status = 'draft'
              AND d.owner_actor_id = :aid AND d.reviewer_actor_id IS NOT NULL
            ORDER BY d.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()
    my_changes = conn.execute(
        text(
            """
            SELECT c.change_id, c.version, c.reviewer_actor_id, c.project_id, c.reason,
                   EXISTS (SELECT 1 FROM plan_reviews pr
                           WHERE pr.source_type = 'task_change' AND pr.source_id = c.change_id
                             AND pr.source_version = c.version AND pr.decision = 'accept') AS accepted,
                   EXISTS (SELECT 1 FROM plan_reviews pr
                           WHERE pr.source_type = 'task_change' AND pr.source_id = c.change_id
                             AND pr.source_version = c.version AND pr.decision IN ('accept','reject')) AS decided
            FROM task_change_drafts c
            WHERE c.organization_id = :o AND c.status = 'draft'
              AND c.author_actor_id = :aid AND c.reviewer_actor_id IS NOT NULL
            ORDER BY c.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    # 我是**授权方**、但这份草案**还有门禁没走完**（授权方视角的「缺项待办」）：
    # 缺立项授权 / 缺分工确认 / 缺独立审核，都归在这一组。
    # 原来只列「指定我审」与「我提交待审」两组 —— 授权方与起草人**不是同一人**时，
    # 授权方在网页上**发现不了**这份草案（队列里没有它），
    # 于是「立项授权」这道门在网页上没有入口，只能靠人肉把 draft_id 递过去。
    # 这里补上发现能力：授权方看得到「这份草案等我授权」，并能点进去补门禁。
    my_auth_drafts = conn.execute(
        text(
            """
            SELECT d.draft_id, d.version, d.reviewer_actor_id, d.owner_actor_id,
                   d.payload->>'project_name' AS project_name,
                   d.project_authorized_version, d.assignment_confirmed_version,
                   EXISTS (SELECT 1 FROM plan_reviews p
                           WHERE p.source_type = 'project_draft' AND p.source_id = d.draft_id
                             AND p.source_version = d.version AND p.decision = 'accept') AS accepted
            FROM project_drafts d
            WHERE d.organization_id = :o AND d.status = 'draft'
              AND (d.authorizer_actor_id = :aid
                   OR (d.authorizer_actor_id IS NULL AND d.owner_actor_id = :aid))
            ORDER BY d.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    # 作者视角：**我的草案还没指定评审人** —— 这一组单独列，
    # 因为原来的「我的计划在等谁审」查询带 `reviewer_actor_id IS NOT NULL`，
    # 没有评审人的草案在这条链路上彻底消失：作者以为建完就有人管，
    # 实际上没有任何人收到过它，也永远不会有人来审。
    # 这里只**显示出来**，不替人指定评审人（提醒不替代人判断）。
    my_drafts_without_reviewer = conn.execute(
        text(
            """
            SELECT d.draft_id, d.version, d.payload->>'project_name' AS project_name,
                   d.created_at
            FROM project_drafts d
            WHERE d.organization_id = :o AND d.status = 'draft'
              AND d.owner_actor_id = :aid AND d.reviewer_actor_id IS NULL
            ORDER BY d.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    # 「等我审、但执行方还没交」—— 2026-11-27 新增。
    #
    # **为什么需要这一组**：原来的待审只有「已经交上来的成果等我审」。
    # 如果执行方领了活一直不交，审核人**完全看不到** —— 他不知道有个人卡在那里，
    # 也就不会去催。这个功能本质是：**让等待变得可见**。
    #
    # **定义**：任务是 in_progress 且我是指定的审核人。
    #   这是审核人视角：我要审这条活，但还没交。
    #   （不是「我领的活没交」—— 那是执行方视角，已在 in_progress 组里）
    #
    # **信号来自真实状态，不看进展记录**：
    #   判断依据是 tasks.status='in_progress'。
    #   有进展记录不等于交了，没进展记录也不等于没干活 ——
    #   进展是「干了点啥」，提交才是「交了」。
    #
    # **等待时长从领取时刻算**（task_assignments.granted_at），
    #   不是任务创建时间（那可能早得多，中间可能一直没人领）。
    #
    # **超时阈值走配置**（reminder.awaiting_submit_hours，默认 48 小时），不写死。
    from . import config_store as _cfg_await
    try:
        _timeout_hours = _cfg_await.get_int(
            conn, principal.organization_id, "reminder.awaiting_submit_hours", 48)
    except Exception:
        _timeout_hours = 48

    awaiting = conn.execute(
        text(
            """
            SELECT t.task_id, t.title, t.status, t.updated_at,
                   ta.actor_id AS executor_id, a.name AS executor_name,
                   ta.granted_at,
                   EXTRACT(EPOCH FROM (now() - ta.granted_at)) / 3600.0 AS waited_hours,
                   m.project_id, p.name AS project_name
            FROM tasks t
            JOIN task_assignments ta
              ON ta.task_id = t.task_id AND ta.role = 'responsible'
                 AND ta.revoked_at IS NULL
            LEFT JOIN actors a ON a.actor_id = ta.actor_id
            LEFT JOIN milestones m ON m.milestone_id = t.milestone_id
            LEFT JOIN projects p ON p.project_id = m.project_id
            WHERE t.organization_id = :o
              AND t.status = 'in_progress'
              AND EXISTS (
                  SELECT 1 FROM task_assignments rv
                  WHERE rv.task_id = t.task_id AND rv.role = 'reviewer'
                    AND rv.actor_id = :aid AND rv.revoked_at IS NULL
              )
            ORDER BY ta.granted_at ASC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    # 负例防线：**已交上去的（status='review'）不该出现在这里**。
    # 上面的 SQL 已经限定 status='in_progress'，这一层再核一遍是为
    # 防止将来有人改了状态枚举把 review 也算进来。
    awaiting_clean = []
    for r in awaiting:
        if (r.status or "") != "in_progress":
            continue
        waited = float(r.waited_hours or 0)
        awaiting_clean.append({
            "task_id": r.task_id,
            "title": r.title,
            "project_id": r.project_id,
            "project_name": r.project_name,
            "executor_actor_id": r.executor_id,
            "executor_name": r.executor_name,
            "granted_at": r.granted_at.isoformat() if r.granted_at else None,
            "waited_hours": round(waited, 1),
            "waited_days": round(waited / 24.0, 1),
            "overdue": waited >= float(_timeout_hours),
        })

    return {
        "awaiting_submit": awaiting_clean,
        "awaiting_submit_timeout_hours": int(_timeout_hours),
        "awaiting_submit_overdue_count": sum(
            1 for x in awaiting_clean if x["overdue"]),
        "plan_reviews_pending": [
            _rw_mod().enrich_pending(conn, principal, "project_draft", r.draft_id,
             {"source_type": "project_draft", "source_id": r.draft_id,
              "version": r.version, "project_name": r.project_name,
              "author_actor_id": r.owner_actor_id, "already_accepted": r.accepted})
            for r in drafts if not r.decided
        ],
        "change_reviews_pending": [
            _rw_mod().enrich_pending(conn, principal, "task_change", r.change_id,
             {"source_type": "task_change", "source_id": r.change_id, "version": r.version,
              "project_id": r.project_id, "project_name": r.project_name,
              "task_count": r.task_count, "reason": r.reason,
              "author_actor_id": r.author_actor_id})
            for r in changes if not r.decided
        ],
        "my_plans_waiting_review": [
            _rw_mod().enrich_pending(conn, principal, "project_draft", r.draft_id,
             {"source_type": "project_draft", "source_id": r.draft_id, "version": r.version,
              "project_name": r.project_name, "reviewer_actor_id": r.reviewer_actor_id})
            for r in my_drafts if not r.decided
        ],
        "my_changes_waiting_review": [
            _rw_mod().enrich_pending(conn, principal, "task_change", r.change_id,
             {"source_type": "task_change", "source_id": r.change_id, "version": r.version,
              "project_id": r.project_id, "reason": r.reason,
              "reviewer_actor_id": r.reviewer_actor_id})
            for r in my_changes if not r.decided
        ],
        # 我的草案**没有评审人**：谁都收不到，永远不会有人审。
        # 发布时会被硬拦（见 assert_draft_approved），但那是最后一步；
        # 这一组让作者在建完/改完的当口就看见「还差指定评审人」。
        "my_drafts_without_reviewer": [
            {"source_type": "project_draft", "source_id": r.draft_id,
             "version": r.version, "project_name": r.project_name,
             "created_at": r.created_at.isoformat() if r.created_at else None,
             "missing": "reviewer_actor_id"}
            for r in my_drafts_without_reviewer
        ],
        # 总控 2026-11-15 #6886604196：网页重大变更「重新授权 / 应用」必须真能点到。
        # 旧口径只列「还等别人审」的变更，一旦独立审核通过，这份变更就从队列里
        # 消失，老板在网页上再找不到它 —— 重授权和应用变成只有接口、没有入口。
        # 这里补一组「已独立审核通过、但仍处于 draft（未应用）」的本人变更，
        # 复用审核队列的 track 详情面板（其中已挂 renderChangeMajorBlock）。
        "my_changes_ready_to_apply": [
            {"source_type": "task_change", "source_id": r.change_id, "version": r.version,
             "project_id": r.project_id, "reason": r.reason,
             "reviewer_actor_id": r.reviewer_actor_id,
             "already_accepted": True}
            for r in my_changes if r.accepted
        ],
        # 授权方缺项待办：两道门**都**对当前版本完成了就不再列（那是「已审待发布」那一组）。
        "my_plans_waiting_authorization": [
            {"source_type": "project_draft", "source_id": r.draft_id, "version": r.version,
             "project_name": r.project_name, "reviewer_actor_id": r.reviewer_actor_id,
             "owner_actor_id": r.owner_actor_id, "already_accepted": bool(r.accepted),
             # 两道门各自确认到第几版：界面要说清「还差哪一道」，而不是只说「还没授权」。
             "project_authorized_version": r.project_authorized_version,
             "assignment_confirmed_version": r.assignment_confirmed_version}
            for r in my_auth_drafts
            if not (int(r.project_authorized_version or -1) == int(r.version)
                    and int(r.assignment_confirmed_version or -1) == int(r.version))
        ],
    }


def my_ready_to_publish(conn: Any, principal: Principal) -> list[dict[str, Any]]:
    """「已审待发布」：**当前版本已独立审核通过**、且**我是合法责任人**的草案。

    合同 P1-2：「授权方合法预览；**已审待发布只给合法责任人**。」

    口径（三条都要满足才算「只等我按发布」）：
    - **已审**：当前版本有独立 accept（不是「审过一次就行」，改稿后旧通过失效）；
    - **两道门禁已走完**：立项授权与分工确认都对**当前版本**完成 ——
      门禁没走完的还差一步，不该在这里假装「只等发布」；
    - **合法责任人**：我是这份草案的**授权方**（authorizer），或是它的
      owner 且我确有发布权限（project_publisher 角色 / 公司管理员）。
      判定与 `service.publish_draft` 的发布权限**同一口径**，不另造一套。

    只给合法责任人：别人既看不到这条，也不会被算进自己的待办。
    """
    from .auth import has_role

    rows = conn.execute(
        text(
            """
            SELECT d.draft_id, d.version, d.status, d.owner_actor_id, d.authorizer_actor_id,
                   d.reviewer_actor_id, d.payload->>'project_name' AS project_name,
                   d.project_authorized_version, d.assignment_confirmed_version,
                   d.created_at,
                   EXISTS (SELECT 1 FROM plan_reviews p
                           WHERE p.source_type = 'project_draft' AND p.source_id = d.draft_id
                             AND p.source_version = d.version AND p.decision = 'accept') AS accepted
            FROM project_drafts d
            WHERE d.organization_id = :o AND d.status = 'draft'
              AND (d.owner_actor_id = :aid OR d.authorizer_actor_id = :aid)
            ORDER BY d.created_at DESC
            """
        ),
        {"o": principal.organization_id, "aid": principal.actor_id},
    ).all()

    out: list[dict[str, Any]] = []
    for r in rows:
        if not r.accepted:
            continue
        # 两道硬门禁必须都对**当前版本**完成（P1-1 门禁是版本绑定的）
        if int(r.project_authorized_version or -1) != int(r.version):
            continue
        if int(r.assignment_confirmed_version or -1) != int(r.version):
            continue
        # 合法责任人：授权方天然是；owner 还要确有发布权限（与 publish_draft 同口径）
        authorizer = r.authorizer_actor_id or r.owner_actor_id
        if principal.actor_id == authorizer:
            pass
        elif (r.owner_actor_id == principal.actor_id
              and (principal.is_admin
                   or has_role(conn, principal.actor_id, principal.organization_id,
                              "project_publisher"))):
            pass
        else:
            continue
        out.append({
            "source_type": "project_draft", "source_id": r.draft_id, "version": r.version,
            "project_name": r.project_name, "author_actor_id": r.owner_actor_id,
            "reviewer_actor_id": r.reviewer_actor_id, "status": r.status,
            "ready_to_publish": True,
        })
    return out
