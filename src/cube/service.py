"""全部业务规则的唯一实现。

HTTP API 与将来的 MCP 都只调用本模块，不重复实现业务逻辑。
每个公开函数自带一个事务边界：失败整单回滚，不留半成功。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from typing import Any

from sqlalchemy import text

from . import capabilities as _caps
from . import domain
from . import planning as _planning
from . import knowledge as _kn
from . import project_log as _plog
from . import review_work as _rw
from .planning import (_task_reviewer_assignments, assert_draft_approved,
                       assert_draft_state, list_field_kind, list_shape_gaps,
                       item_text as _item_text,
                       content_hash, draft_snapshot, project_name_of,
                       request_fingerprint, static_publish_gaps,
                       validate_draft_payload, _lock_source,
                       _require_project_manager, assignment_notes,
                       assignment_needs_confirmation, assignment_confirmation_state,
                       project_authorization_state, plan_review_state)
from . import templates as _tpl
from .auth import (
    CubeError,
    Principal,
    audit,
    can_view_project,
    has_role,
    is_active_actor_in_org,
    is_project_member,
    issue_token,
    new_id,
    project_role,
    require_org,
    same_delegation_chain,
)
from .evidence import store_evidence
from .workstation import workstation_of_task, _load_capabilities as _workstation_capabilities

# 运行期配置（由 app/mcp_server 在启动时注入）。
# 只用于「客户端内联成果时服务端代为登记证据」，不参与任何权限判定。
_SETTINGS: dict[str, Any] = {}

# 读成果正文的最小有界上限。超过就不给全文，明确说超限。
_MAX_CONTENT_BYTES = 1024 * 1024   # 兜底值；实际取 app_settings.evidence.max_content_bytes

# 分段续读时**单次返回**的字节上限（硬上限）。
# 单次仍然有界：分段只是把「一次拿多少」变成可续读，不是取消大小限制。
_MAX_CHUNK_BYTES = 524288


def set_runtime_settings(settings: Any) -> None:
    _SETTINGS["settings"] = settings

# ---------------------------------------------------------------- 幂等收据


def _idempotent(conn: Any, principal: Principal, key: str, action: str,
                fingerprint: str | None = None) -> dict[str, Any] | None:
    """命中**本身份本动作**的收据才回放。

    v1.3 §10.12.2.E 固定顺序：认证（调用方已完成）→ 当前目标权限（各动作自己查）
    → **在这里比指纹** → 才回放。任何业务写入都在这一步之后。

    指纹不同 = CONFLICT，绝不把上一次的结果当这次的成功。
    旧无指纹行：GET 仍返回 completed 并标 legacy=true（见 receipts 模块），
    写路径遇同键旧行一律 CONFLICT 并提示先 GET 确认，不静默新建或换编号。
    """
    row = conn.execute(
        text(
            "SELECT result_id, request_fingerprint, result_payload FROM idempotency_receipts "
            "WHERE idempotency_key = :k AND actor_id = :aid "
            "AND organization_id = :oid AND action = :action"
        ),
        {"k": key, "aid": principal.actor_id, "oid": principal.organization_id,
         "action": action},
    ).one_or_none()
    if row is None:
        return None
    if fingerprint is not None and row.request_fingerprint is not None \
            and row.request_fingerprint != fingerprint:
        raise CubeError(
            "CONFLICT",
            "这个请求编号已经用于内容不同的操作。请先 GET /v1/receipts/{key} 核对上一次结果，"
            "再决定是否换一个编号。",
        )
    if row.request_fingerprint is None:
        raise CubeError(
            "CONFLICT",
            "该请求编号是一条没有指纹的旧回执，无法确认是不是同一次操作。"
            "请先 GET /v1/receipts/{key}?action=... 确认，再决定是否用同一编号重试。",
        )
    return {"replayed": True, "result_id": row.result_id,
            "result_payload": row.result_payload}


def _save_receipt(conn: Any, principal: Principal, key: str, action: str, result_id: str,
                  fingerprint: str | None = None,
                  result_payload: dict[str, Any] | None = None) -> None:
    """登记回执。**result_payload 存首次结果原文**，回放据此原样返回。

    少了它，回放只能现读对象当前状态——对象后来被编辑/应用过时，
    回放会把「当前版本/当前哈希」冒充成那一次操作的原结果
    （总控 #6269455311 §1）。
    """
    conn.execute(
        text(
            """
            INSERT INTO idempotency_receipts
                (idempotency_key, organization_id, actor_id, action, result_id,
                 request_fingerprint, result_payload)
            VALUES (:k, :oid, :aid, :action, :rid, :fp, CAST(:rp AS jsonb))
            """
        ),
        {"k": key, "oid": principal.organization_id, "aid": principal.actor_id,
         "action": action, "rid": result_id, "fp": fingerprint,
         "rp": (json.dumps(result_payload, ensure_ascii=False)
                if result_payload is not None else None)},
    )


def _replay(replayed: dict[str, Any], current_loader: Any = None) -> dict[str, Any]:
    """回放：优先返回**首次结果原文**，让「首次 vs 回放」可逐字核对。

    合同（总控 #6269455311 §1）要求：回放不得把对象**当前**的 version/hash
    冒充那一次操作的原结果。1.0.4 起回执里存首次结果原文；
    旧回执没有原文，只能给当前状态，且必须**明确区分**
    （current_state + legacy=True），不能混在原结果里冒充。
    """
    payload = replayed.get("result_payload")
    if payload is not None:
        return {**payload, "replayed": True}
    out: dict[str, Any] = {"replayed": True, "legacy": True,
                           "result_id": replayed.get("result_id")}
    if current_loader is not None:
        try:
            out["current_state"] = current_loader()
        except CubeError:
            out["current_state"] = None
    return out


# ---------------------------------------------------------------- 草案与发布


def _current_lead_actor(conn: Any, organization_id: str) -> str | None:
    """本公司当前总控（org_leads 里唯一未撤销的那一行）。没有就返回 None。"""
    row = conn.execute(
        text("SELECT actor_id FROM org_leads WHERE organization_id = :o AND revoked_at IS NULL"
             " ORDER BY appointed_at DESC LIMIT 1"),
        {"o": organization_id},
    ).one_or_none()
    return row[0] if row else None


def _sole_browser_admin(conn: Any, organization_id: str) -> str | None:
    """本公司唯一网页管理员（已改密、在职）。兜底用，不碰机器管理员凭据。

    注意：`human_accounts` **没有 organization_id 列**，组织归属要从 actors 拿。
    """
    row = conn.execute(
        text("SELECT h.actor_id FROM human_accounts h JOIN actors a ON a.actor_id = h.actor_id"
             " WHERE a.organization_id = :o AND a.active"
             "   AND h.browser_admin AND h.enabled AND NOT h.must_change_pw"
             " ORDER BY h.created_at LIMIT 1"),
        {"o": organization_id},
    ).one_or_none()
    return row[0] if row else None


def resolve_authorizer(conn: Any, principal: Principal,
                        authorizer_actor_id: str | None) -> str:
    """这份草案的**授权方** = 有权确认分工的那个人。

    - 显式指定：必须是本公司**启用中的真人**。
    - 未指定：默认取**公司总控**（org_leads 当前那一行）；没有总控再退到
      **唯一网页管理员**；都没有才回退到起草人自己（此时行为与改动前一致）。

    **起草人自己能不能当授权方**（2026-10-31 流程纠偏修正）：

    96 号原先一刀切地拒绝「起草人 == 授权方」，理由是自审。
    但**默认解析路径本身就是「公司总控 → 唯一网页管理员 → 起草人自己」**——
    当起草人恰好是当前总控（比如 owner-admin 用自己的工具起草）时，
    **默认解析结果与起草人本就是同一人**。于是出现自相矛盾：
    **显式填自己 → 400 拒绝；留空 → 反而拿到自己。**
    97 号线上实测正是这个不一致的实证：
    `drafted_by=owner-admin` 与 `authorizer_actor_id=owner-admin` 同时成立。

    修正后的规则（**显式与默认必须一致**）：

    | 情形 | 结果 |
    |---|---|
    | 起草人是 **AI 身份**，显式填自己 | **拒绝**（自审）。AI 起草的计划必须由真人确认分工 |
    | 起草人是**真人**，且**默认解析本来就是他**（他是总控/唯一管理员/无兜底） | **放行**——与「留空」拿到同一个授权方，两条路径一致 |
    | 起草人是**真人**，但默认解析是**别人**（当前总控/管理员） | **拒绝**——否则他就能绕过授权方给自己确认权 |

    这样既修掉了「显式填自己被拒、留空却拿到自己」的自相矛盾，
    又**没有放开其他员工未经授权取得确认权**；跨公司边界不动，
    授权方必须是真人这条也不动。

    为什么要单独记授权方：确认权判给授权方之后，
    **AI 起草的计划，AI 自己点确认会被拒**——「别自己替人决定」这条
    总控工位标准才在系统层面真正成立。
    """
    default_authorizer = _default_authorizer(conn, principal)
    if authorizer_actor_id:
        row = conn.execute(
            text("SELECT actor_id, kind, active FROM actors"
                 " WHERE actor_id = :a AND organization_id = :o"),
            {"a": authorizer_actor_id, "o": principal.organization_id},
        ).one_or_none()
        if row is None:
            raise CubeError("NOT_FOUND", "指定的授权方不存在或不属于本公司")
        if not row[2]:
            raise CubeError("INVALID_ARGUMENT", "授权方身份已停用")
        if row[1] != "human":
            raise CubeError("INVALID_ARGUMENT", "授权方必须是真人身份，AI 不能给自己授权")
        if row[0] == principal.actor_id:
            # 起草人 == 授权方：只有「默认解析本来就是他」才放行，
            # 保证显式与默认两条路径结果一致。
            if _is_ai_identity(conn, principal.actor_id):
                raise CubeError(
                    "INVALID_ARGUMENT",
                    "起草人不能自己当这份计划的授权方：AI 起草的计划必须由真人确认分工",
                )
            if default_authorizer != principal.actor_id:
                raise CubeError(
                    "INVALID_ARGUMENT",
                    "起草人不能自己当这份计划的授权方："
                    f"这份计划的授权方是 {default_authorizer}（当前总控/管理员）",
                )
        return row[0]
    return default_authorizer


def _default_authorizer(conn: Any, principal: Principal) -> str:
    """**默认授权方** = 公司总控 → 唯一网页管理员 → 起草人自己。

    显式指定与留空必须解析到同一个人的时候，靠这个函数保证一致。
    """
    lead = _current_lead_actor(conn, principal.organization_id)
    if lead:
        return lead
    admin = _sole_browser_admin(conn, principal.organization_id)
    if admin:
        return admin
    return principal.actor_id


def _is_ai_identity(conn: Any, actor_id: str) -> bool:
    """这个身份是不是 **AI 员工**（kind=agent）。只读判定，不改数据。"""
    row = conn.execute(
        text("SELECT kind FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    return bool(row) and row[0] == "agent"


def create_draft(conn: Any, principal: Principal, scope: str, payload: dict, idempotency_key: str | None,
                 authorizer_actor_id: str | None = None) -> dict:
    # 草案**允许没写完**，但**类型不能错**：写错类型必须在入口说清是哪个字段，
    # 让人照着改，而不是留到发布/预览才炸成 500。
    # 归一化（name → project_name）也在这里完成：它在**写入之前**，
    # 评审 hash 算在归一化后的内容上，评审看到的与发布出去的才是同一份。
    payload = validate_draft_payload(payload)
    # 先查幂等收据再落库：否则同键重试会撞唯一索引变成 500，而不是回放原结果
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "create_draft", request_fingerprint("project_draft", "", 0, payload))
        if replayed is not None:
            def _cur():
                row = conn.execute(
                    text("SELECT version, status, owner_actor_id, drafted_by, authorizer_actor_id"
                         " FROM project_drafts WHERE draft_id = :d"),
                    {"d": replayed["result_id"]},
                ).one_or_none()
                if row is None:
                    return None
                return {"draft_id": replayed["result_id"], "version": row.version,
                        "status": row.status,
                        "drafted_by": row.drafted_by,
                        "authorizer_actor_id": row.authorizer_actor_id or row.owner_actor_id}
            return _replay(replayed, _cur)

    draft_id = new_id("draft")
    authorizer = resolve_authorizer(conn, principal, authorizer_actor_id)
    conn.execute(
        text(
            """
            INSERT INTO project_drafts (draft_id, organization_id, owner_actor_id, scope, version,
                                        payload, drafted_by, authorizer_actor_id)
            VALUES (:id, :oid, :aid, :scope, 1, CAST(:payload AS jsonb), :by, :az)
            """
        ),
        {"id": draft_id, "oid": principal.organization_id, "aid": principal.actor_id,
         "scope": scope, "payload": json.dumps(payload, ensure_ascii=False),
         "by": principal.actor_id, "az": authorizer},
    )
    result = {"draft_id": draft_id, "version": 1, "status": "draft",
              "drafted_by": principal.actor_id, "authorizer_actor_id": authorizer}
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "create_draft", draft_id,
                      request_fingerprint("project_draft", "", 0, payload),
                      result_payload=result)
    audit(conn, principal, "create_draft", draft_id,
          {"drafted_by": principal.actor_id, "authorizer_actor_id": authorizer})
    return result


def edit_draft(conn: Any, principal: Principal, draft_id: str, expected_version: int,
               payload: dict, idempotency_key: str | None) -> dict:
    # 同 create_draft：入口做**类型校验 + 别名归一化**。
    # 归一化在**写入之前**，评审 hash 算在归一化后的内容上——
    # 不能审核完再偷偷改内容，那会让评审看到的与发布出去的不一致。
    payload = validate_draft_payload(payload)
    # 指纹用 expected_version：它就是本次请求声称针对的那一版。
    # 这里不能用当前行版本——回放检查本来就发生在读当前行之前。
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "edit_draft",
                               request_fingerprint("project_draft", draft_id,
                                                  expected_version, payload))
        if replayed is not None and replayed["result_id"] == draft_id:
            def _cur():
                row = conn.execute(
                    text("SELECT version FROM project_drafts WHERE draft_id = :d"), {"d": draft_id}
                ).one_or_none()
                return ({"draft_id": draft_id, "version": row.version}
                        if row is not None else None)
            return _replay(replayed, _cur)

    row = conn.execute(
        text("SELECT version, owner_actor_id, status, reviewer_actor_id, organization_id "
             "FROM project_drafts WHERE draft_id = :d"),
        {"d": draft_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    require_org(conn, principal, conn.execute(
        text("SELECT organization_id FROM project_drafts WHERE draft_id = :d"), {"d": draft_id}
    ).scalar())
    # 已发布的草案不能改。发布落地的是那一刻的快照，事后再改草案，
    # 看板上的"草案"和已经建好的项目就会变成两个互不一致的事实源，
    # 而且没有任何报错提示谁对谁错。
    # A 组：必须**明确是 draft 态**——已作废（voided）的草案同样不能改。
    assert_draft_state("project_draft", row, "不能再修改；要改请新建草案")
    if row.owner_actor_id != principal.actor_id and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有草案所有人或管理员可修改")
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT", f"版本冲突：当前 {row.version}，请求 {expected_version}")

    new_version = row.version + 1
    conn.execute(
        text("UPDATE project_drafts SET version = :v, payload = CAST(:p AS jsonb) WHERE draft_id = :d"),
        {"v": new_version, "p": json.dumps(payload, ensure_ascii=False), "d": draft_id},
    )
    # 收件箱：改稿了 ⇒ 已指定的审核人要知道「又改了一版，请重审」。
    #
    # 为什么原来没有（2026-11-28 独立评审实测发现）：
    #   审核人如果只走收件箱，改稿这条根本走不到他 ——
    #   「等我审」那条事件在上一版审完时就关了，改稿不发新的 ⇒ 收件箱是空的。
    #   实测：同一变更 v1→v2→v3，收件箱里只有 1 条事件（v1 的）。
    #
    # 带 version ⇒ 每版各留一条，不会被 dedupe 吞掉。
    # 没指定审核人的草案不发（没人可发；审核人定了会由 set_draft_reviewer 发）。
    if row.reviewer_actor_id and row.reviewer_actor_id != principal.actor_id:
        from . import inbox as _inbox_ed
        _inbox_ed.emit_plan_pending(
            conn, principal,
            organization_id=row.organization_id,
            reviewer_actor_id=row.reviewer_actor_id,
            project_id="",   # 草案不属于某个项目
            source_type="project_draft",
            source_id=draft_id,
            summary=f"计划改稿了，待我审（第 {new_version} 版）",
            version=new_version,
        )
    result = {"draft_id": draft_id, "version": new_version}
    if idempotency_key:
        # 必须用 expected_version（本次请求针对的那一版），与回放检查处保持一致；
        # 用更新后的 new_version 会导致同键重试永远判成内容不同。
        _save_receipt(conn, principal, idempotency_key, "edit_draft", draft_id,
                      request_fingerprint("project_draft", draft_id, expected_version, payload),
                      result_payload=result)
    audit(conn, principal, "edit_draft", draft_id, {"version": new_version})
    return result


def _parse_expected_end_date(value: Any) -> date | None:
    """把草案里的「预计结束日期」解析成 date。

    解析失败**不是**「少填了字段」，而是填了非法值：直接 INVALID_ARGUMENT，
    说清期望的格式，不混进缺项列表让人以为补一下就好。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise CubeError(
                "INVALID_ARGUMENT",
                f"expected_end_date 要写成 YYYY-MM-DD（例如 2026-12-31），现在写的是「{value}」",
            ) from exc
    raise CubeError(
        "INVALID_ARGUMENT",
        f"expected_end_date 只能是 YYYY-MM-DD 日期字符串，现在传的是 {type(value).__name__}",
    )


def _project_schedule(payload: dict) -> tuple[str | None, date | None, list[str]]:
    """项目本身的周期登记：项目类型 + 预计结束日期。

    返回 (project_kind, expected_end_date, 缺项列表)。

    口径：
    - project_kind 必须显式写成 one_off 或 recurring；
    - one_off（一次性项目）必须有预计结束日期；
    - recurring（长期反复做的项目）可以明确留空——空就是「不限」；
    - 历史项目（数据库里已有的行）保持 NULL 原样，这里只管**新发布**的计划。

    缺项与「非法值」分开：非法值直接抛（见 _parse_expected_end_date），
    缺项才进列表，和任务缺项一起一次列全。
    """
    raw_kind = payload.get("project_kind")
    kind = raw_kind.strip() if isinstance(raw_kind, str) else raw_kind
    end_date = _parse_expected_end_date(payload.get("expected_end_date"))

    gaps: list[str] = []
    if not kind:
        gaps.append(
            "项目本身：缺项目类型（project_kind）——一次性项目填 one_off，"
            "周期性项目填 recurring"
        )
    elif kind not in domain.PROJECT_KINDS:
        gaps.append(
            f"项目本身：项目类型 project_kind 只能是 one_off 或 recurring，现在填的是「{kind}」"
        )
    elif kind == domain.PROJECT_KIND_ONE_OFF and end_date is None:
        gaps.append(
            "项目本身：一次性项目（one_off）必须填预计结束日期"
            "（expected_end_date，YYYY-MM-DD）"
        )
    # recurring 留空 = 明确不限，不算缺项。
    return (kind if kind in domain.PROJECT_KINDS else None), end_date, gaps


def _text_of(value: Any) -> str:
    """只把字符串当文本用；非字符串按「没填」处理。

    原来 `t.get("objective") or ""` 之后直接 `.strip()`：objective 写成数字/对象时
    会 AttributeError → 500。这里不新增字段规则，只是**别崩**：
    非字符串的 objective 视为没填，于是照常按「objective 与 requirements 是否都空」判缺项。
    """
    return value.strip() if isinstance(value, str) else ""


# 「检查项必须有完成标准」这条规则的**唯一实现**（2026-11-29 抽出）。
#
# 为什么要抽出来：
#   2026-11-27 上线这条规则时，它在「发布」和「变更新增任务」两处各写了一遍，
#   而「变更修改既有任务」那条路漏了第三次 ——
#   结果 11-29 通过变更新建的两张卡，29 条检查项 details 全空，
#   而同一批数据走发布路径会被拦住。
#   ⇒ 一条规则写在 N 个地方，就一定会漏第 N+1 个地方。
#     抽成这一个函数，三个写入口都调它，以后加入口也只是多一次调用。
#
# checklist 元素可以是字符串（旧写法，没有 details），或对象 {body, details}。
def checklist_missing_details(checklist: Any) -> list[str]:
    """返回「缺完成标准」的检查项列表（人话描述，已带第几条）。

    空列表 = 全部合规。非列表（None / 字符串 / 数字）= 视为没有检查项，返回空。
    """
    if not isinstance(checklist, list):
        return []
    missing: list[str] = []
    for idx, item in enumerate(checklist, 1):
        if isinstance(item, dict):
            body = (item.get("body") or "").strip()
            details = (item.get("details") or "").strip()
        else:
            body = "" if item is None else str(item).strip()
            details = ""
        if not body:
            continue
        if not details:
            missing.append("第 %d 条「%s」" % (
                idx, body[:18] + ("…" if len(body) > 18 else "")))
    return missing


# 报错里那段「怎么写才合规 + 只管新写/改写」的说明，也只留一份。
CHECKLIST_DETAILS_HINT = (
    "把 checklist 的每项写成 {\"body\": 检查什么, \"details\": 做到什么程度算过}"
    "（规则 2026-11-27 上线，只管这次新写/改写的检查项；"
    "库里已有的老检查项不受影响，也不会因为这条被拦）"
)


def _parse_planned_end(value: Any) -> Any:
    """把任务预计结束日期解析成 date；空/非法一律返回 None。**不猜、不默认。**

    为什么返回 None 而不是报错：格式错误已经在 `_task_contract_gaps` 里当缺项拦下来了，
    到这里还走到说明已经过了校验；真遇到解析不了的，宁可存空也不要把脏值写进库——
    脏日期比没有日期更糟：超期判定会静默出错，而人看不出来。
    """
    import datetime as _dt

    if value in (None, ""):
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    try:
        return _dt.date.fromisoformat(str(value).strip())
    except (ValueError, TypeError):
        return None


def _task_contract_gaps(conn: Any, org: str, task: dict, where: str) -> tuple[list[str], list[str]]:
    """**单条任务**的最低工作合同。返回 ``(缺项, 硬错误)``。

    发布（`publish_draft`）与变更应用（`apply_project_change` 的新增任务）
    **共用这一份口径**——不另建一套 Schema 平台，也不写两份会漂移的规则。

    缺项（可补，发布时列成 INCOMPLETE_PLAN）：
    - 缺可执行的目标或要求（objective / requirements 至少有一）
    - 缺验收依据（acceptance）
    - 既没有效工位，也没点名本企业启用中的执行人
    - 没指定独立审核人；审核人和执行人是同一个人

    硬错误（指派本身无效，不是「少填字段」）：审核人不是本公司启用中的身份。

    `where` 是给人看的定位串（里程碑／任务标题），只用于拼消息。
    """
    from .auth import is_active_actor_in_org

    gap: list[str] = []
    hard: list[str] = []

    # 执行要求：**形状**先判，再谈有没有内容。
    req = task.get("requirements")
    if list_field_kind(req) == "wrong":
        # 形状不对：单独一条说清，不混进「缺可执行的目标或要求」；
        # 也不因为 objective 已填就把 requirements 的形状问题忽略掉。
        pass
    elif not _text_of(task.get("objective")) and \
         not [x for x in (req or []) if _item_text(x).strip()]:
        gap.append("缺可执行的目标或要求")
    # 验收标准：**形状**先判，再谈有没有内容。
    acc = task.get("acceptance")
    if list_field_kind(acc) == "wrong":
        pass
    elif not [x for x in (acc or []) if _item_text(x).strip()]:
        gap.append("缺验收依据（做完怎么算完成）")

    assignee = task.get("assigned_actor_id")
    ws_id = task.get("workstation_id")
    has_workstation = False
    if ws_id:
        ws = conn.execute(
            text("SELECT active FROM workstations WHERE workstation_id = :w "
                 "AND organization_id = :o"),
            {"w": ws_id, "o": org},
        ).one_or_none()
        if ws is None:
            gap.append(f"工位 {ws_id} 不存在或不属于本公司")
        elif not ws.active:
            gap.append(f"工位 {ws_id} 已停用")
        else:
            has_workstation = True
    has_assignee = bool(assignee) and is_active_actor_in_org(conn, assignee, org)
    if not has_workstation and not has_assignee:
        gap.append("没指定有效工位，也没点名本企业启用中的执行人")

    # 审核归属：任务**自己**写明审核人。
    # 不接受「没写就继承草案审核人」——计划评审人不天然等于
    # 每条成果的评审人（总控 #6269455311 §4）。
    explicit = task.get("reviewer_actor_id")
    if not explicit:
        gap.append("没指定独立审核人（每条任务都要写明谁审）")
    elif not is_active_actor_in_org(conn, explicit, org):
        # 明确点名了一个审核人却不能用：这是**指派无效**，不是「少填了字段」。
        hard.append(f"审核人 {explicit} 不是本公司启用中的身份")
    elif assignee and explicit == assignee:
        gap.append("审核人和执行人是同一个人，不构成独立审核")

    # 检查项的**完成标准**：判据只有一处 —— `checklist_missing_details`。
    # 为什么必须抽出来（2026-11-29）：同一句话原来要在「发布」与「变更新增任务」
    # 各写一遍，而「变更修改既有任务」漏了第三次 —— 那就是今天 29 条空检查项的来源。
    # ★ 一条规则只能写在一个地方，否则下一个写入口必然再漏一次。
    checklist = task.get("checklist")
    missing_details = checklist_missing_details(checklist)
    if missing_details:
        gap.append(
            "检查项缺完成标准（做到什么程度算过）："
            + "、".join(missing_details)
            + "。" + CHECKLIST_DETAILS_HINT)

    # ── 预计结束日期：**新任务必填**（Owner 2026-12-01 定）──────────────
    # 为什么必填：没有它就判断不了这条活有没有超期，交成果审核时也没有基准可比。
    # 为什么放在这里：这是「单条任务的最低工作合同」的**唯一实现**，
    #   发布（publish_draft）与增补任务（apply_project_change 的 new_tasks）
    #   都调这一份——加在这里，两处同时生效，不会出现「发布要求填、增补不要求」。
    # 为什么是缺项不是硬错误：可以补，属于「少填了字段」，不是指派本身无效。
    planned = task.get("planned_end_date")
    if not planned:
        gap.append("没填预计结束日期（planned_end_date）——"
                   "没有它就无法判断这条活有没有超期")
    else:
        # 格式当场判死：非法日期若放过去，后面所有超期判定都会静默失效。
        try:
            import datetime as _dt
            _dt.date.fromisoformat(str(planned))
        except (ValueError, TypeError):
            gap.append(f"预计结束日期「{planned}」不是合法日期，"
                       "要写成 YYYY-MM-DD（例如 2026-12-31）")

    return gap, hard


def _collect_task_participants(conn: Any, tasks: list[dict]) -> set[str]:
    """**实际参与人**汇总：点名执行人 + 点名审核人 + 未点名工位任务的有效承担者。

    这是 `publish_draft` 用的**同一份**口径（不另复制一套会漂移的权限）。
    变更应用时新增任务也走这一份，于是「谁能进这个项目」只有一处定义。
    """
    participants: set[str] = set()
    for task in tasks:
        if task.get("assigned_actor_id"):
            participants.add(task["assigned_actor_id"])
        # 审核归属：只认任务**自己**写明的审核人，不继承草案审核人。
        rev = task.get("reviewer_actor_id")
        if rev:
            participants.add(rev)
        ws_id = task.get("workstation_id")
        if ws_id and not task.get("assigned_actor_id"):
            holders = conn.execute(
                text(
                    "SELECT actor_id FROM workstation_assignments "
                    "WHERE workstation_id = :w AND revoked_at IS NULL"
                ),
                {"w": ws_id},
            ).all()
            for h in holders:
                participants.add(h.actor_id)
    return participants


def _grant_project_memberships(conn: Any, org: str, project_id: str,
                               actor_ids: set[str], granted_by: str) -> list[str]:
    """把**实际参与人**补进项目成员。返回**没有有效组织授权**的身份列表。

    规则（与 publish_draft 一致，不放宽也不收紧）：
    - 只补**实际点名/实际承担**的那几个，**不全企业授权**；
    - **不撤**任何原有成员；
    - 条件：本公司 + 启用中 + 持**未撤销**的组织授权。

    历史**被撤销**的资格行：按现有明确授权规则
    （`POST /v1/projects/{id}/members` 与工位交接的既有做法）**恢复**为有效，
    而不是用 `ON CONFLICT DO NOTHING` 冒充「重新授权成功」——
    后者会让「已撤销的人」看起来仍然有权。
    """
    rejected: list[str] = []
    for actor_id in sorted(set(actor_ids)):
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
            rejected.append(actor_id)
            continue
        conn.execute(
            text(
                """
                INSERT INTO project_memberships (project_id, actor_id, role, granted_by)
                VALUES (:pid, :aid, 'member', :by)
                ON CONFLICT (project_id, actor_id) DO UPDATE
                   SET revoked_at = NULL,
                       role = CASE WHEN project_memberships.role IN ('owner', 'manager')
                                   THEN project_memberships.role
                                   ELSE 'member' END,
                       granted_by = :by
                 WHERE project_memberships.revoked_at IS NOT NULL
                """
            ),
            {"pid": project_id, "aid": actor_id, "by": granted_by},
        )
    return rejected


def _assert_publishable(conn: Any, principal: Principal, row: Any, payload: dict) -> None:
    """发布前校验每条任务的最低工作合同，**一次返回全部缺项**。

    最低要求（缺一不可）：
    - 有可执行的目标或要求（objective / requirements 至少有一）
    - 有可判断的验收依据（acceptance）
    - 有有效工位**或**合法分工（工位存在且启用，或点名了本企业启用中的执行人）
    - 有合法的独立审核归属：**任务自己写明** reviewer_actor_id；
      审核人必须是本公司启用中的身份，且不能与这条任务的执行人是同一个人

    另外：**验收标准必须是数组**（acceptance 的形状）——
    字符串/对象/数字一律拒绝，并指出是哪条任务的哪个字段。
    空值/空数组仍按「缺验收依据」处理；合法数组的既有行为不变。

    审核归属**不接受隐式继承**（总控 #6269455311 §4）：
    计划评审人不天然等于每条成果的评审人，「没填就自动继承草案审核人」
    是一条系统替人做决定的隐式规则。
    缺失时这里**一次列明**，由总控AI在生成计划时把分工填进去
    （可以重复用同一个合法独立审核人），Owner 不必逐条手工填写，
    但发布时也不会悄悄替 Owner 决定谁审哪条。

    context / inputs / skills / knowledge_entry 可空，不强制。
    没有明确重点字段时按既有排序取，不新增置顶/优先级概念。
    """
    org = row.organization_id
    missing: list[str] = []

    # 项目名：**正式发布必须有名字**。
    # 原来这里默认成「未命名项目」，于是看板上一排同名项目，
    # 谁也说不清哪个是哪个——发布出去了才发现，比不发布更糟。
    # 缺名不是「少填字段」那么轻：它让这条记录在系统里不可辨认。
    if not project_name_of(payload):
        missing.append(
            "项目本身：缺项目名称（project_name，或别名 name）——"
            "正式发布必须有名字，不能默认成「未命名项目」"
        )

    # 项目本身的周期登记（项目类型 / 预计结束日期）先算。
    # 日期填成非法值是硬错误，在这里直接抛，不混进缺项列表。
    _kind, _end, schedule_gaps = _project_schedule(payload)
    missing.extend(schedule_gaps)

    milestones = payload.get("milestones") or []
    for m in milestones:
        mname = m.get("name") or "未命名里程碑"
        for t in (m.get("tasks") or []):
            title = t.get("title") or "未命名任务"
            where = f"里程碑「{mname}」的任务「{title}」"
            # 逐条任务的最低工作合同：**与变更应用新增任务共用同一份口径**
            # （见 `_task_contract_gaps`）。
            gap, hard = _task_contract_gaps(conn, org, t, where)
            if hard:
                # 指派无效：按 403 拒掉，不能混进缺项列表里被当成「补一下就好」。
                raise CubeError("FORBIDDEN", hard[0])
            if gap:
                missing.append(f"{where}：" + "；".join(gap))

    # 三个列表字段的**形状**问题（字符串/对象/数字/布尔）：单独一条说清任务与字段。
    # 与预览共用同一份判定（list_shape_gaps），两边说法一致。
    # 这里仍然在**任何落库之前**抛错 —— 事务整单回滚，不会留下半个正式项目。
    missing.extend(list_shape_gaps(payload))

    if missing:
        raise CubeError(
            "INCOMPLETE_PLAN",
            "这个计划还不能发布，以下每处都缺东西（改完再发一次）：\n"
            + "\n".join(f"· {x}" for x in missing),
        )


def confirm_assignment(conn: Any, principal: Principal, draft_id: str,
                       expected_version: int) -> dict:
    """确认这份计划的**分工**（确认之后才能发布）。

    - 权限：**这份计划的授权方**（authorizer_actor_id）或本公司管理员。
      授权方默认是公司总控；起草人（drafted_by）只是动笔的那一方。
      **AI 起草的计划，AI 自己点确认会被拒**——授权方必须是真人身份，
      这让总控工位标准第 1 条「缺一项就去问授权方，别自己替人决定」
      在系统层面真正成立。
      **同一真人账号**起草并作为授权方时**可以确认**（2026-10-31 流程纠偏）：
      负责人用自己的工具起草自己那份计划并确认，是正常路径。
      旧数据没有 authorizer_actor_id 时回退到 owner_actor_id，行为与改动前一致。
    - **负责人同意不等于系统验证过真人点击**：确认权判给谁由系统管，
      但「负责人是否在对话里同意了」**系统无法验证**，
      所以不得把代操作记成真人确认。
    - **版本绑定**：确认的是**当时这一版**。之后任何改稿都会让草案版本 +1，
      这次确认随之失效，要重新确认 —— 否则「确认过的是旧分工」会被当成
      「确认过现在的分工」。
    - 记录写在草案的**独立三列**里，不进 payload：进 payload 会改内容哈希，
      把已经通过的评审推翻。
    """
    from .auth import is_org_admin

    row = conn.execute(
        text("SELECT draft_id, organization_id, owner_actor_id, payload, status, version, "
             "assignment_confirmed_by, assignment_confirmed_at, assignment_confirmed_version, "
             "drafted_by, authorizer_actor_id "
             "FROM project_drafts WHERE draft_id = :d FOR UPDATE"),
        {"d": draft_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    require_org(conn, principal, row.organization_id)
    assert_draft_state("project_draft", row, "不能再确认分工")
    authorizer = row.authorizer_actor_id or row.owner_actor_id
    if principal.actor_id != authorizer and not is_org_admin(principal):
        raise CubeError(
            "FORBIDDEN",
            "只有这份计划的授权方能确认分工"
            f"（当前授权方：{authorizer}；起草人：{row.drafted_by or row.owner_actor_id}）",
        )
    if int(expected_version) != int(row.version):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"草案当前是第 {row.version} 版，确认要对当前版本（expected_version={row.version}）",
        )
    # 注意：**不再区分「是否点名执行人」**——无论计划是否点名工位/执行人，
    # 分工确认都是发布前的硬门禁（「工位未点名也要确认」）。
    # 改稿让版本 +1 → 旧确认失效 → 要重新确认。
    conn.execute(
        text(
            "UPDATE project_drafts SET assignment_confirmed_by = :a, "
            "assignment_confirmed_at = now(), assignment_confirmed_version = :v "
            "WHERE draft_id = :d"
        ),
        {"a": principal.actor_id, "v": int(row.version), "d": draft_id},
    )
    audit(conn, principal, "confirm_assignment", draft_id,
          {"version": int(row.version), "confirmed_by": principal.actor_id})
    return {"draft_id": draft_id, "version": int(row.version),
            "assignment_confirmation": {
                "confirmed_by": principal.actor_id,
                "confirmed_version": int(row.version),
            }}


def authorize_project(conn: Any, principal: Principal, draft_id: str,
                      expected_version: int) -> dict:
    """立项授权：老板（授权方）对**项目本身立项**的显式、版本绑定确认。

    与 confirm_assignment（分工确认）是**两个互相独立**的硬门禁：
    - 立项授权管「这个项目该不该立」；
    - 分工确认管「派给谁干」。
    两者任一缺失，发布一律被拒；独立审核（reviewer accept）也不能替代其中任何一个。

    - 权限：本计划的授权方（authorizer_actor_id）或本公司管理员。
      与 confirm_assignment 同一套授权判定，不另开权限。
    - 版本绑定：授权的是当时这一版；之后任何改稿都会让版本 +1，
      这次授权随之失效，要重新授权 —— 否则「授权过的是旧立项」会被当成
      「授权过现在的立项」。
    - 记录写在草案的独立三列里，不进 payload。
    """
    from .auth import is_org_admin

    row = conn.execute(
        text("SELECT draft_id, organization_id, owner_actor_id, payload, status, version, "
             "project_authorized_by, project_authorized_at, project_authorized_version, "
             "drafted_by, authorizer_actor_id "
             "FROM project_drafts WHERE draft_id = :d FOR UPDATE"),
        {"d": draft_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    require_org(conn, principal, row.organization_id)
    assert_draft_state("project_draft", row, "不能再立项授权")
    authorizer = row.authorizer_actor_id or row.owner_actor_id
    if principal.actor_id != authorizer and not is_org_admin(principal):
        raise CubeError(
            "FORBIDDEN",
            "只有这份计划的授权方能立项授权"
            f"（当前授权方：{authorizer}；起草人：{row.drafted_by or row.owner_actor_id}）",
        )
    if int(expected_version) != int(row.version):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"草案当前是第 {row.version} 版，立项授权要对当前版本（expected_version={row.version}）",
        )
    conn.execute(
        text(
            "UPDATE project_drafts SET project_authorized_by = :a, "
            "project_authorized_at = now(), project_authorized_version = :v "
            "WHERE draft_id = :d"
        ),
        {"a": principal.actor_id, "v": int(row.version), "d": draft_id},
    )
    audit(conn, principal, "authorize_project", draft_id,
          {"version": int(row.version), "authorized_by": principal.actor_id})
    return {"draft_id": draft_id, "version": int(row.version),
            "project_authorization": {
                "authorized_by": principal.actor_id,
                "authorized_version": int(row.version),
            }}


def publish_draft(conn: Any, principal: Principal, draft_id: str, idempotency_key: str) -> dict:
    """一次确认发布：项目 + 里程碑 + 任务 + 检查项在同一事务内落地。"""
    replayed = _idempotent(conn, principal, idempotency_key, "publish_draft", request_fingerprint("project_draft", draft_id, 0, {"draft_id": draft_id}))
    if replayed is not None:
        # 回放必须把结果补齐。只回 result_id 的话，调用方（AI 秘书）重试拿到的是
        # 一个缺 task_ids 的响应，连"我刚发布了哪条任务"都无法回答。
        def _cur():
            project_id = replayed["result_id"]
            tids = [
                r.task_id
                for r in conn.execute(
                    text(
                        "SELECT t.task_id FROM tasks t "
                        "JOIN milestones m ON m.milestone_id = t.milestone_id "
                        "WHERE m.project_id = :p ORDER BY t.created_at, t.task_id"
                    ),
                    {"p": project_id},
                ).all()
            ]
            return {"project_id": project_id, "task_ids": tids,
                    "task_count": len(tids), "result_id": project_id}
        return _replay(replayed, _cur)

    # v1.3 N1：发布前必须在**同一事务里锁定草案**，确认当前 version + 当前 hash +
    # 当前指定审核人有独立 accept。审核不自动发布，也没有管理员免审旁路。
    row = conn.execute(
        text("SELECT draft_id, organization_id, owner_actor_id, payload, status, version, "
             "reviewer_actor_id, assignment_confirmed_by, assignment_confirmed_at, "
             "assignment_confirmed_version, authorizer_actor_id, "
             "project_authorized_by, project_authorized_at, project_authorized_version "
             "FROM project_drafts WHERE draft_id = :d FOR UPDATE"),
        {"d": draft_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    require_org(conn, principal, row.organization_id)
    # A 组：必须**明确是 draft 态**——已作废（voided）的草案不能再发布。
    assert_draft_state("project_draft", row, "不能再发布")
    assert_draft_approved(conn, row)
    if row.owner_actor_id != principal.actor_id and not has_role(conn, principal.actor_id, principal.organization_id, "project_publisher"):
        raise CubeError("FORBIDDEN", "无权发布该项目计划")

    # 「立项授权」：项目本身立项也要有一次版本绑定的老板确认（**硬门禁一**）。
    # 与下面的「分工确认」互相独立；独立审核（reviewer accept）也不能替代它。
    # 改稿让版本 +1 → 旧授权失效 → 要重新立项授权。
    auth = project_authorization_state(row)
    if not auth.get("authorized_by"):
        raise CubeError(
            "INVALID_ARGUMENT",
            "发布前需要老板立项授权：先调 authorize_project(draft_id, expected_version) "
            "确认这一版立项，再发布",
        )
    if int(auth.get("authorized_version") or -1) != int(row.version):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"立项授权对应的是第 {auth.get('authorized_version')} 版，草案现在是第 {row.version} 版；"
            "改稿之后需要重新立项授权",
        )

    payload = row.payload
    # 「老板确认分工」：无论计划是否点名执行人/工位，都要有一次版本绑定的确认才发布
    # （**硬门禁二**；「工位未点名也要确认」）。改稿让版本 +1 → 旧确认失效 → 要重新确认；
    # 否则「确认过的是旧分工」会被当成「确认过现在的分工」。
    conf = assignment_confirmation_state(row)
    if not conf.get("confirmed_by"):
        raise CubeError(
            "INVALID_ARGUMENT",
            "发布前需要老板确认分工：先调 confirm_assignment(draft_id, expected_version) "
            "确认这一版的分工，再发布",
        )
    if int(conf.get("confirmed_version") or -1) != int(row.version):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"分工确认对应的是第 {conf.get('confirmed_version')} 版，草案现在是第 {row.version} 版；"
            "改稿之后需要重新确认分工",
        )
    # 正式发布的最低工作合同。**草案允许没写完**，但发布出来的每条任务
    # 必须能被执行、能被验收、能独立审核，否则落到公司里就是一条死任务。
    # 一次把缺项全列出来，不要一条一条试。
    payload = _tpl.normalize_draft_assignees(payload)
    # 预览一直能看见的依赖硬错误（未知/自身/成环/重复 client_ref/非法 position）必须在发布真正拦住。
    _dep_gaps = _planning.draft_dependency_gaps(payload)
    if _dep_gaps:
        raise CubeError("INVALID_ARGUMENT",
                        "这份计划的顺序/前置关系有误，不能发布：\n- " + "\n- ".join(_dep_gaps))
    _assert_publishable(conn, principal, row, payload)
    _tpl_gaps = _tpl.template_gaps(payload)
    if _tpl_gaps:
        raise CubeError(
            "INVALID_ARGUMENT",
            "这份草案套用了模板，还有必填项没补齐，不能发布：\n- "
            + "\n- ".join(_tpl_gaps),
        )
    # 项目类型与预计结束日期：发布时落库。历史项目保持原值/NULL，不在这里补。
    project_kind, expected_end_date, _gaps = _project_schedule(payload)
    project_id = new_id("proj")
    conn.execute(
        text(
            """
            INSERT INTO projects (project_id, organization_id, owner_actor_id, name,
                                  project_kind, expected_end_date, source_draft_id)
            VALUES (:pid, :oid, :aid, :name, :kind, :end, :src)
            """
        ),
        {"pid": project_id, "oid": principal.organization_id,
         # 记录这份项目所依据的**正式授权版本**：后续 §28 变更只能拿它证明
         # 「原已授权的人员/资源/日期边界」，不拿当前成员或历史任务猜。
         "src": row.draft_id,
         # 项目的负责人 = **授权方**（拍板的那个人）。起草人若是 AI，
         # 项目负责人仍是老板 —— 否则老板在自己的项目里反而看不到全貌
         #（watching 组按 projects.owner_actor_id 判定）。
         "aid": row.authorizer_actor_id or row.owner_actor_id,
         # 缺名在 _assert_publishable 已经被拒（INCOMPLETE_PLAN），
         # 走到这里必有名字；别名 name 已在写入草案时归一到 project_name。
         "name": project_name_of(payload),
         "kind": project_kind, "end": expected_end_date},
    )
    # 发布人自动成为项目 owner 成员。
    # **授权方也是 owner**：确认分工的是授权方，那么这个项目的负责人就该是授权方
    # ——否则 AI 起草的项目里，老板反而看不到全貌（watching 组按 owner 身份判定）。
    # 起草人（owner_actor_id）保留 owner 职责：它派工、指派、盯进度。
    for _owner_aid in {row.owner_actor_id, row.authorizer_actor_id or row.owner_actor_id}:
        conn.execute(
            text(
                """
                INSERT INTO project_memberships (project_id, actor_id, role, granted_by)
                VALUES (:pid, :aid, 'owner', :aid)
                ON CONFLICT DO NOTHING
                """
            ),
            {"pid": project_id, "aid": _owner_aid},
        )
    # 企业内持有效组织授权的成员随项目发布成为项目成员；
    # 未持任何组织授权的身份不会进入项目，因而无法领取或被指派任务。
    #
    # ── §10.10 C5 修正（#468 二轮后的定点裁决 R4）─────────────────────────
    # 原来这里是「所有持组织 grant 的人全量成为项目成员」。与
    # `create_employee` 给新人发组织 member grant 组合起来，
    # 等于**新员工一登记就自动进入之后发布的每一个项目**，与
    # 「不因入职自动得全项目权限」直接冲突。单看任一接口都看不出问题，
    # 两条源码路径组合才看得出来——所以这里必须改成按**实际参与人**汇总。
    #
    # 现在只有三类人自动成为本次项目成员：
    #   1) 发布人/项目 owner（上面已插）；
    #   2) 计划里点名的执行人 assigned_actor_id；
    #   3) 计划里点名的审核人 reviewer_actor_id；
    #   4) 未点名工位任务的有效承担者。
    # 其他员工一律走 `POST /v1/projects/{id}/members` 显式加入。
    # 不批量改历史项目、不扩大默认读取范围、不新建权限框架。
    #
    # 汇总与补成员资格都走 `_collect_task_participants` /
    # `_grant_project_memberships`——**与变更应用新增任务同一份口径**，
    # 免得两处各写一套、慢慢漂移。
    # 项目知识空间：**发布时就建好，空的**（2026-11-29 定）。
    # 为什么必须自动建：原来靠负责人自己去建，18 个项目只有 2 个有空间，
    # 而任务又强制要求做「知识沉淀判断」——空库上做判断，结果只能编。
    # 建出来的是空空间（不预置任何条目正文），与 create_space 同一口径。
    try:
        _kn.create_space(conn, principal, "project",
                         project_name_of(payload), project_id)
    except CubeError:
        # 建空间失败不该拦住发布：发布是主线，空间是配套。
        # 但也不静默——写一句日志，让人看得到「这个项目还没有空间」。
        _plog.append_system(
            conn, principal.organization_id, project_id, "risk",
            "项目知识空间没建成（发布继续），需要负责人手工补建",
            principal.actor_id)

    participants = _collect_task_participants(
        conn,
        [t for milestone in payload.get("milestones", []) for t in milestone.get("tasks", [])],
    )
    # 没有有效组织授权的人不进项目（既有语义：这里不拒绝发布，只是不加成员）。
    _grant_project_memberships(conn, principal.organization_id, project_id,
                               participants - {row.owner_actor_id}, row.owner_actor_id)

    task_ids: list[str] = []
    # 草案里用 client_ref 表达的前后顺序，发布时解析成真实 task_id。
    # 顺序是**定稿内容**：发布这一刻就落库，后续不再靠变更去补。
    _draft_task_ids: dict[str, str] = {}
    _draft_task_deps: list[tuple[str, list[str]]] = []
    for mi, milestone in enumerate(payload.get("milestones", [])):
        milestone_id = new_id("ms")
        conn.execute(
            text("INSERT INTO milestones (milestone_id, project_id, name, position) VALUES (:id, :pid, :name, :pos)"),
            {"id": milestone_id, "pid": project_id, "name": milestone.get("name", f"里程碑{mi + 1}"), "pos": mi},
        )
        for ti, task in enumerate(milestone.get("tasks", [])):
            task_id = new_id("task")
            task_ids.append(task_id)
            _ref = str(task.get("client_ref") or "").strip()
            if _ref:
                _draft_task_ids[_ref] = task_id
            _deps = task.get("dependency_task_ids") or []
            if _deps:
                _draft_task_deps.append((task_id, list(_deps)))
            conn.execute(
                text(
                    """
                    INSERT INTO tasks
                        (task_id, organization_id, milestone_id, title,
                         objective, context, requirements, inputs, acceptance,
                         workstation_id, assigned_actor_id, position,
                         planned_end_date, goal_type)
                    VALUES (:tid, :oid, :mid, :title,
                            :obj, :ctx, CAST(:req AS jsonb), CAST(:inp AS jsonb),
                            CAST(:acc AS jsonb), :ws, :assignee, :pos,
                            :planned_end, :goal_type)
                    """
                ),
                {
                    "tid": task_id, "oid": principal.organization_id, "mid": milestone_id,
                    "title": task.get("title", "未命名任务"),
                    "obj": task.get("objective"),
                    "ctx": task.get("context"),
                    "req": json.dumps(task.get("requirements", []), ensure_ascii=False),
                    "inp": json.dumps(task.get("inputs", []), ensure_ascii=False),
                    "acc": json.dumps(task.get("acceptance", []), ensure_ascii=False),
                    "ws": task.get("workstation_id"),
                    # 明确点名：只有被点名的人可以领取
                    "assignee": task.get("assigned_actor_id"),
                    # 顺序：写了的照写；没写的按它在本里程碑里的先后自动补 0、1、2…
                    # 这样**发布出来的任务一定都有 position**，运行时不用再判断"有没有"。
                    # 老草案（规矩上线前评审通过的）不会被卡死，也不会都挤在 0 上。
                    "pos": _kn.task_position(task, default=float(ti)),
                    # 预计结束日期：新任务必填，_task_contract_gaps 已保证到这一步一定有；
                    # 这里再兜一次「非法值不写库」，不让脏日期落进去污染超期判定。
                    "planned_end": _parse_planned_end(task.get("planned_end_date")),
                    "goal_type": task.get("goal_type"),
                },
            )
            _caps.freeze_task_inputs(conn, principal, task_id, task.get("inputs") or [])
            for ci, item in enumerate(task.get("checklist", [])):
                # 兼容旧写法（字符串列表），也支持对象 {body, details}。
                # details 是「补充说明」，不是新的检查内容：没写就是没有，不编。
                if isinstance(item, dict):
                    body = (item.get("body") or "").strip()
                    details = (item.get("details") or "").strip() or None
                else:
                    body = "" if item is None else str(item)
                    details = None
                conn.execute(
                    text(
                        "INSERT INTO checklist_items (checklist_id, task_id, body, details, position) "
                        "VALUES (:cid, :tid, :body, :details, :pos)"
                    ),
                    {"cid": new_id("chk"), "tid": task_id, "body": body,
                     "details": details, "pos": ci},
                )
            # 写完任务卡自带检查项，再补那条「必须做出判断」的沉淀检查项（幂等）。
            _kn.ensure_knowledge_checklist(conn, task_id)
            # 老板安排工作时会同时说清「谁审」。发布时就落 reviewer，
            # 不然任务交上去 reviewer 是 null，没人有权审，只能发布后再补一次指派。
            # 任务没指定就继承草案那一版的审核人，保证每条落地任务都有审核归属。
            reviewer = task.get("reviewer_actor_id") or row.reviewer_actor_id
            if reviewer:
                _require_assignable_actor(conn, principal.organization_id, reviewer, project_id)
                conn.execute(
                    text(
                        "INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
                        "SELECT :tid, :aid, 'reviewer', :g "
                        "WHERE NOT EXISTS ("
                        "  SELECT 1 FROM task_assignments "
                        "  WHERE task_id = :tid AND actor_id = :aid "
                        "    AND role = 'reviewer' AND revoked_at IS NULL)"
                    ),
                    {"tid": task_id, "aid": reviewer, "g": principal.actor_id},
                )
            # 收件箱：**点名**把任务派给某人时，必须通知到那个人。
            # 没点名的活不逐条发事件（会刷屏），由可领清单回答。
            _assignee = task.get("assigned_actor_id")
            # Owner 2026-11-26 定死：只要有接收人就进收件箱，
            # 不存在「自己派给自己不用发」的例外（原来这里跳过，导致自派任务全无提醒）。
            if _assignee:
                from . import inbox as _inbox_asg
                _inbox_asg.emit_task_assigned(
                    conn, principal, task=_load_task(conn, task_id),
                    recipient_actor_id=_assignee, project_id=project_id,
                )

    # 顺序落库：client_ref 解析成真实 task_id；解析不到的直接拒绝发布。
    # 发布是原子动作，不允许「一半任务有前置、一半没有」。
    for _tid, _deps in _draft_task_deps:
        for _d in _deps:
            _resolved = _draft_task_ids.get(_d)
            if _resolved is None:
                # 允许引用本项目已发布任务（真实 task_id）
                _exists = conn.execute(
                    text("SELECT 1 FROM tasks t JOIN milestones m ON m.milestone_id = t.milestone_id "
                         "WHERE t.task_id = :t AND m.project_id = :p"),
                    {"t": _d, "p": project_id},
                ).one_or_none()
                if _exists is None:
                    raise CubeError(
                        "INVALID_ARGUMENT",
                        f"任务的顺序引用了不存在的前置「{_d}」："
                        "只能用本草案的 client_ref，或本项目已发布任务的 task_id",
                    )
                _resolved = _d
            conn.execute(
                text("INSERT INTO task_dependencies (task_id, depends_on) "
                     "VALUES (:t, :d) ON CONFLICT DO NOTHING"),
                {"t": _tid, "d": _resolved},
            )

    # 使用记录固化：发布这一刻把 template_ref 写进独立表。
    # 放在改草案状态之前——万一写入抛错，草案还没标 published，可以整笔回滚重来。
    # 固化之后即使模板改版、草案再改，这条记录都不动。
    _usage_id = _tpl.freeze_template_usage(conn, principal, project_id, payload)

    conn.execute(
        text("UPDATE project_drafts SET status = 'published', confirmed_at = now() WHERE draft_id = :d"),
        {"d": draft_id},
    )
    result = {"project_id": project_id, "task_ids": task_ids, "task_count": len(task_ids),
              "result_id": project_id}
    if _usage_id:
        result["template_usage_id"] = _usage_id
    # 发布完成后把「事后才成立」的验收条件随结果退回去：
    # 这不是拦，是留一份可查的提醒——评审阶段已经提示过，发布方事后仍能看见。
    from .planning import acceptance_hint_gaps as _ahg
    _hints = _ahg(payload)
    if _hints:
        result["acceptance_hints"] = _hints
    _save_receipt(conn, principal, idempotency_key, "publish_draft", project_id,
                  request_fingerprint("project_draft", draft_id, 0, {"draft_id": draft_id}),
                  result_payload=result)
    # 收件箱收口：计划已经发布了，「等我发布」的提醒就该消失。
    # ★ 2026-11-28：限定 event_types —— 只关 plan_ready_to_publish，
    #   不连带关掉同一草案下的「等我审」（plan_pending）。
    from . import inbox as _inbox_pub
    _inbox_pub.resolve_by_subject(conn, subject_type="project_draft",
                                  subject_ids=[draft_id],
                                  event_types=[_inbox_pub.EVENT_PLAN_READY_TO_PUBLISH],
                                  done_action="已发布")
    audit(conn, principal, "publish_draft", draft_id, {"project_id": project_id, "task_count": len(task_ids)})
    # 首次结果也要给 result_id：回放返回 {project_id, task_ids, task_count, result_id, replayed}，
    # 首次不给就等于同一动作两种形状，客户端没法用同一段代码读两边。
    return result


# ---------------------------------------------------------------- A 组：作废草案、归档／恢复项目
#
# 合同来源：执行计划 §10.17.1「A｜作废草案、归档／恢复项目」+ 原 Task 第十六节。
# 本节只实现一次业务规则，HTTP 与 MCP 都只是适配（沿全仓既有约定）。
#
# 固定顺序（合同 §10.17.1 原文）：**当前授权 → 完整指纹 → 合法回放 → 版本／状态校验**。
# 行锁与回执查询都**不代替**授权判定：被撤权的人凭原编号回放读不出已撤权对象。


def _require_void_reason(reason: str) -> str:
    """作废原因必填：作废掉的东西要能说清为什么。"""
    if not (reason or "").strip():
        raise CubeError("INVALID_ARGUMENT", "作废必须写明原因")
    return reason.strip()


def _void_draft_state(conn: Any, draft_id: str) -> dict | None:
    """草案当前作废状态（旧回执没有原文时的回放兜底）。"""
    row = conn.execute(
        text("SELECT draft_id, status, version, voided_by, voided_at, void_reason "
             "FROM project_drafts WHERE draft_id = :d"), {"d": draft_id},
    ).one_or_none()
    if row is None:
        return None
    return {"draft_id": row.draft_id, "status": row.status, "version": row.version,
            "voided_by": row.voided_by,
            "voided_at": row.voided_at.isoformat() if row.voided_at else None,
            "void_reason": row.void_reason}


def _void_change_state(conn: Any, change_id: str) -> dict | None:
    """变更当前作废状态（旧回执没有原文时的回放兜底）。"""
    row = conn.execute(
        text("SELECT change_id, status, version, voided_by, voided_at, void_reason "
             "FROM task_change_drafts WHERE change_id = :c"), {"c": change_id},
    ).one_or_none()
    if row is None:
        return None
    return {"change_id": row.change_id, "status": row.status, "version": row.version,
            "voided_by": row.voided_by,
            "voided_at": row.voided_at.isoformat() if row.voided_at else None,
            "void_reason": row.void_reason}


def void_draft(conn: Any, principal: Principal, draft_id: str, expected_version: int,
               reason: str, idempotency_key: str | None = None) -> dict:
    """作废项目计划草案。

    作废**不是**审核退回：退回是让作者改；作废是这条草案不再走发布流程。
    正文、旧版本、审核历史与审计**全部保留**，按原权限仍可读
    （读侧不设 draft 闸门，见 planning.assert_draft_state 的说明）。
    """
    reason = _require_void_reason(reason)
    # 行锁与发布／审核**同源**：都锁 project_drafts 这一行，作废与发布不能双成。
    row = _lock_source(conn, "project_draft", draft_id)
    # 1) 当前授权：草案所有者或管理员。**不因知道 draft_id 就取得读／写权限**。
    require_org(conn, principal, row.organization_id)
    if row.owner_actor_id != principal.actor_id and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有草案所有者或管理员能作废草案")
    # 2) 完整指纹：调用方本次真实意图的**全部**有效字段（原因 + 针对的那一版）。
    fp = request_fingerprint("void_draft", draft_id, None,
                             {"reason": reason, "expected_version": expected_version})
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "void_draft", fp)
        if replayed:
            # 当前授权已在回放**之前**判定：撤权后拿原编号回放读不出结果。
            return _replay(replayed, lambda: _void_draft_state(conn, draft_id))
    # 3) 状态与版本放在回放**之后**：先卡版本会把合法重试挡死。
    assert_draft_state("project_draft", row, "不能再作废")
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT",
                        f"草案版本已变化：当前 {row.version}，请求 {expected_version}")
    # 4) 落库：状态 voided + 版本 +1 一次 + 审计一次。
    new_version = row.version + 1
    voided_at = conn.execute(
        text("UPDATE project_drafts SET status = 'voided', version = :v, voided_at = now(), "
             "voided_by = :a, void_reason = :r WHERE draft_id = :d RETURNING voided_at"),
        {"v": new_version, "a": principal.actor_id, "r": reason, "d": draft_id},
    ).scalar()
    from . import review_work as _rw_rel
    _rw_rel.release_subject_claims(conn, "project_draft", draft_id, "draft_voided")
    # 收件箱收口：这份草案的「等发布 / 等授权 / 待审」提醒已经作废，
    # 不能继续挂在任何人待办里。否则作废了但提醒还在——人会去点一条已作废的稿子。
    # ★ 这里**故意不限定 event_types**：作废就是全作废（等发布、等授权、待审全都失效）。
    #   与「评审只关等我审、应用只关等我应用」那种按类型精确关是两种不同语义，
    #   不要把它们统一（2026-11-28 加 event_types 时留下的对照）。
    from . import inbox as _inbox_vd
    _inbox_vd.resolve_by_subject(
        conn, subject_type="project_draft", subject_ids=[draft_id],
        done_action="草案已作废",
    )
    audit(conn, principal, "void_draft", draft_id,
          {"reason": reason, "version": new_version})
    result = {
        "draft_id": draft_id,
        "status": "voided",
        "version": new_version,
        "voided_by": principal.actor_id,
        "voided_at": voided_at.isoformat() if voided_at else None,
        "void_reason": reason,
    }
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "void_draft", draft_id, fp,
                      result_payload=result)
    return result


def void_project_change(conn: Any, principal: Principal, change_id: str,
                         expected_version: int, reason: str,
                         idempotency_key: str | None = None) -> dict:
    """作废尚未应用的任务要求变更草案。

    权限沿现有作者口径（作者本人或管理员），**不因知道 change_id 就取得权限**。
    """
    reason = _require_void_reason(reason)
    # 行锁与应用／审核**同源**：都锁 task_change_drafts 这一行。
    row = _lock_source(conn, "task_change", change_id)
    require_org(conn, principal, row.organization_id)
    if row.author_actor_id != principal.actor_id and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有变更作者或管理员能作废变更")
    fp = request_fingerprint("void_project_change", change_id, None,
                             {"reason": reason, "expected_version": expected_version})
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "void_project_change", fp)
        if replayed:
            return _replay(replayed, lambda: _void_change_state(conn, change_id))
    assert_draft_state("task_change", row, "不能再作废")
    if row.version != expected_version:
        raise CubeError("VERSION_CONFLICT",
                        f"变更版本已变化：当前 {row.version}，请求 {expected_version}")
    new_version = row.version + 1
    voided_at = conn.execute(
        text("UPDATE task_change_drafts SET status = 'voided', version = :v, voided_at = now(), "
             "voided_by = :a, void_reason = :r WHERE change_id = :c RETURNING voided_at"),
        {"v": new_version, "a": principal.actor_id, "r": reason, "c": change_id},
    ).scalar()
    from . import review_work as _rw_rel
    _rw_rel.release_subject_claims(conn, "task_change", change_id, "change_voided")
    # 收件箱收口：这份变更的「待我审 / 等应用」提醒已经作废。
    # 不关的话提醒还挂着，人会去点一条已经作废的变更。
    # ★ 这里**故意不限定 event_types**：作废就是全作废（待我审、等应用全都失效）。
    #   与「评审只关等我审、应用只关等我应用」那种按类型精确关是两种不同语义。
    from . import inbox as _inbox_vc
    _inbox_vc.resolve_by_subject(
        conn, subject_type="task_change", subject_ids=[change_id],
        done_action="变更已作废",
    )
    audit(conn, principal, "void_project_change", change_id,
          {"reason": reason, "version": new_version, "project_id": row.project_id})
    result = {
        "change_id": change_id,
        "project_id": row.project_id,
        "status": "voided",
        "version": new_version,
        "voided_by": principal.actor_id,
        "voided_at": voided_at.isoformat() if voided_at else None,
        "void_reason": reason,
    }
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "void_project_change", change_id, fp,
                      result_payload=result)
    return result


# ---------------------------------------------------------------- 项目归档／恢复


def _lock_project(conn: Any, project_id: str) -> Any:
    """项目级行锁。

    固定锁序：**项目 → 变更草案 → 任务**。
    归档、恢复、创建／编辑／应用变更都先锁这一行，
    防「校验完归档条件之后又有人插进来一件活」的竞态。
    """
    return conn.execute(
        text("SELECT project_id, organization_id, owner_actor_id, name, version, "
             "archived_at, archived_by, archived_reason FROM projects "
             "WHERE project_id = :p FOR UPDATE"),
        {"p": project_id},
    ).one_or_none()


def assert_project_writable(conn: Any, project_id: str, what: str) -> None:
    """归档项目拒写闸门。

    归档是**状态**变化，不是权限变化：所以抛 INVALID_TRANSITION，**不抛 403**。
    403 是权限问题，两种拒绝混用会让「撤权类」和「状态类」分不出来。
    历史任务／审核／成果原件／授权知识**仍按既有规则可读**——这里只挡写。
    """
    row = conn.execute(
        text("SELECT archived_at FROM projects WHERE project_id = :p"), {"p": project_id}
    ).one_or_none()
    if row is not None and row.archived_at is not None:
        raise CubeError("INVALID_TRANSITION", f"项目已归档，不能{what}；请先恢复项目")


def _archive_state(conn: Any, project_id: str) -> dict | None:
    """项目当前归档状态（旧回执没有原文时的回放兜底）。"""
    row = conn.execute(
        text("SELECT project_id, version, archived_at, archived_by, archived_reason "
             "FROM projects WHERE project_id = :p"), {"p": project_id},
    ).one_or_none()
    if row is None:
        return None
    return {"project_id": row.project_id, "archived": row.archived_at is not None,
            "archived_at": row.archived_at.isoformat() if row.archived_at else None,
            "archived_by": row.archived_by, "archived_reason": row.archived_reason,
            "version": row.version}


def _require_archive_manager(conn: Any, principal: Principal, project_id: str, what: str) -> None:
    """归档／恢复沿现有 `_require_project_manager` 判定，只换一句可读文案。"""
    try:
        _require_project_manager(conn, principal, project_id)
    except CubeError as exc:
        raise CubeError(exc.code, f"只有项目负责人或本公司管理员能{what}") from exc


def _assert_archivable(conn: Any, project_id: str) -> None:
    """归档前置条件：任务全部收口、无待生效变更、且**项目收尾任务已验收**。

    三条缺一不可（2026-11-29 补第三条）：

    ① 全部任务 accepted/cancelled；
    ② 没有 draft 态待生效变更；
    ③ **收尾任务已验收** —— 这条是这次补的（Owner 定：归档要检查收尾）。

    ③ 为什么要补：
       收尾任务本来就被 ① 间接挡住（它本身是任务，没验收就算未完成）。
       但**报错说不清**——只会说「还有 N 条任务未验收」，人看不出卡的是收尾。
       而且收尾任务如果压根没建（例如全部任务都被取消、从没触发过验收），
       ① 直接通过了，收尾这件事就被悄悄跳过。
       所以这里显式检查并说清「卡在收尾」。

    两个豁免（不为难合理场景）：
      · **空项目**可以归档（合同原文：没有任务就没有不满足条件的任务）；
      · **全部任务都被取消**的项目可以归档 —— 项目是被放弃的，
        没有成果可沉淀，硬要它先做收尾等于逼人编一份复盘。
        判据：没有任何 accepted 任务。
    """
    # 先判「收口」再判「有没有未完成的任务」。
    # 顺序有讲究：收尾任务本身也是任务，若先报「还有 1 条任务未验收」，
    # 人根本看不出卡的就是收尾，还会去找业务任务。
    counts = conn.execute(
        text(
            "SELECT count(*) AS total, "
            "       count(*) FILTER (WHERE t.status = :acc) AS accepted, "
            "       count(*) FILTER (WHERE t.title = :close AND t.status = :acc) AS closed, "
            "       count(*) FILTER (WHERE t.status NOT IN (:acc, :can)) AS open_n, "
            "       count(*) FILTER (WHERE t.status NOT IN (:acc, :can) "
            "                          AND t.title <> :close) AS open_business "
            "FROM tasks t JOIN milestones m ON m.milestone_id = t.milestone_id "
            "WHERE m.project_id = :p"
        ),
        {"p": project_id, "acc": "accepted", "can": "cancelled",
         "close": _kn.CLOSEOUT_TASK_TITLE},
    ).one()
    total = int(counts.total or 0)
    accepted = int(counts.accepted or 0)
    closed = int(counts.closed or 0)
    open_business = int(counts.open_business or 0)
    open_n = int(counts.open_n or 0)

    # 业务任务都做完了、只差收尾 → 明确说卡在收口（这才是真正要人动的那一步）。
    if open_business == 0 and total > 0 and accepted > 0 and closed == 0:
        raise CubeError(
            "INVALID_TRANSITION",
            "这个项目还没有做收口：收尾任务（" + _kn.CLOSEOUT_TASK_TITLE + "）"
            "必须验收通过才能归档。请在项目里完成收尾任务再归档。",
        )

    open_tasks = open_n
    if open_tasks:
        raise CubeError("INVALID_TRANSITION",
                        f"项目还有 {open_tasks} 条任务既未验收也未取消，不能归档")
    pending = conn.execute(
        text("SELECT count(*) FROM task_change_drafts "
             "WHERE project_id = :p AND status = 'draft'"),
        {"p": project_id},
    ).scalar() or 0
    if pending:
        raise CubeError("INVALID_TRANSITION",
                        f"项目还有 {pending} 份待生效的变更草案，不能归档")



def archive_project(conn: Any, principal: Principal, project_id: str, reason: str,
                    idempotency_key: str | None = None) -> dict:
    """归档项目：**挡写不挡读**。

    不做：批量取消任务、删原件、删成员、删知识——归档只是把写入口关掉，
    历史一条不少地留着。
    """
    if not (reason or "").strip():
        raise CubeError("INVALID_ARGUMENT", "归档必须写明原因")
    reason = reason.strip()
    # 老项目兜底：业务任务都已结束、但没有收尾任务时，先把它建出来**再**报错。
    # 为什么必须用独立事务建：这次调用最后会抛 CubeError，外层整单回滚，
    # 同一个事务里建出来的任务会被一起回滚掉 —— 报「请先收口」，任务却不存在。
    # 独立事务先提交，报错才是真的可用（人能看到那条任务去做）。
    # 必须放在拿项目锁**之前**：锁住 projects 行之后再开另一个连接插任务，
    # 那条插入要等同一行的键共享锁 —— 自己等自己，直接挂死。
    _mk = conn.execute(
        text("SELECT count(*) FILTER (WHERE t.status NOT IN (:acc, :can) "
             "              AND t.title <> :close) AS open_business, "
             "       count(*) FILTER (WHERE t.status = :acc) AS accepted, "
             "       count(*) FILTER (WHERE t.title = :close) AS has_close "
             "FROM tasks t JOIN milestones m ON m.milestone_id = t.milestone_id "
             "WHERE m.project_id = :p"),
        {"p": project_id, "acc": "accepted", "can": "cancelled",
         "close": _kn.CLOSEOUT_TASK_TITLE},
    ).one()
    if (int(_mk.open_business or 0) == 0 and int(_mk.accepted or 0) > 0
            and int(_mk.has_close or 0) == 0):
        _lms = conn.execute(
            text("SELECT milestone_id FROM milestones WHERE project_id = :p "
                 "ORDER BY position DESC LIMIT 1"), {"p": project_id}).scalar()
        if _lms:
            with conn.engine.begin() as _c2:
                _kn.ensure_project_closeout_task(_c2, _lms)
    # 项目级锁先拿：归档条件与写入必须在同一把锁下判定。
    proj = _lock_project(conn, project_id)
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)
    _require_archive_manager(conn, principal, project_id, "归档项目")
    fp = request_fingerprint("archive_project", project_id, None, {"reason": reason})
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "archive_project", fp)
        if replayed:
            return _replay(replayed, lambda: _archive_state(conn, project_id))
    if proj.archived_at is not None:
        raise CubeError("INVALID_TRANSITION", "项目已归档，不能重复归档")
    _assert_archivable(conn, project_id)
    new_version = proj.version + 1
    archived_at = conn.execute(
        text("UPDATE projects SET archived_at = now(), archived_by = :a, archived_reason = :r, "
             "version = :v WHERE project_id = :p RETURNING archived_at"),
        {"a": principal.actor_id, "r": reason, "v": new_version, "p": project_id},
    ).scalar()
    from . import review_work as _rw_rel
    _rw_rel.release_project_claims(conn, project_id, "project_archived")
    audit(conn, principal, "archive_project", project_id,
          {"reason": reason, "version": new_version})
    result = {
        "project_id": project_id,
        "archived": True,
        "archived_by": principal.actor_id,
        "archived_at": archived_at.isoformat() if archived_at else None,
        "archived_reason": reason,
        "version": new_version,
    }
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "archive_project", project_id, fp,
                      result_payload=result)
    return result


def restore_project(conn: Any, principal: Principal, project_id: str,
                    reason: str | None = None,
                    idempotency_key: str | None = None) -> dict:
    """恢复项目：**只清 archived_at**。

    不复活已取消任务、不撤销连接、不恢复旧执行权——
    归档只挡写，恢复只是把闸门打开，之前的状态原样留着。
    archived_by / archived_reason 保留为「上一次归档是谁、为什么」的留痕，
    归档判据只有 archived_at 一个（非空＝已归档）。
    """
    proj = _lock_project(conn, project_id)
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)
    _require_archive_manager(conn, principal, project_id, "恢复项目")
    fp = request_fingerprint("restore_project", project_id, None,
                             {"reason": (reason or "").strip()})
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "restore_project", fp)
        if replayed:
            return _replay(replayed, lambda: _archive_state(conn, project_id))
    if proj.archived_at is None:
        raise CubeError("INVALID_TRANSITION", "项目未归档，不需要恢复")
    new_version = proj.version + 1
    conn.execute(
        text("UPDATE projects SET archived_at = NULL, version = :v WHERE project_id = :p"),
        {"v": new_version, "p": project_id},
    )
    audit(conn, principal, "restore_project", project_id,
          {"reason": (reason or "").strip(), "version": new_version})
    result = {"project_id": project_id, "archived": False, "version": new_version}
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "restore_project", project_id, fp,
                      result_payload=result)
    return result


# ---------------------------------------------------------------- 任务执行


def task_time_flags(task: Any, now: Any = None) -> dict[str, Any]:
    """任务的时间状态判定：超期 / 延期。**全系统只有这一份实现**（2026-12-01）。

    为什么必须共用：同一件事在两处各算一遍，早晚算歪。列表说超期、详情说没超，
    人只会觉得这功能坏了。所以 get_task、列表、超期扫描全部调它。

    口径（Owner 2026-12-01 定）：
    - **超期**：任务还没验收通过（status 不是 accepted/cancelled），且今天已过预计结束日期。
    - **延期**：任务已验收通过，但实际结束时间晚于预计结束日期；记下超了几天。
    - **没填预计结束日期**：不算超期、不算延期，两个标记都给 False。
      这是老任务与「不限期任务」的正常状态，不是缺陷，所以不报错也不猜日期。

    返回值固定四个键，界面与 AI 都照这套读：
    overdue（是否超期）/ overdue_days（超了几天，不超为 0）、
    delayed（是否延期）/ delayed_days（延了几天，不延为 0）。
    """
    import datetime as _dt

    flags = {"overdue": False, "overdue_days": 0,
             "delayed": False, "delayed_days": 0}
    planned = getattr(task, "planned_end_date", None)
    if planned is None:
        # 没填预计结束就是「不限」，跳过全部判定——不猜、不默认成今天。
        return flags
    if isinstance(planned, str):
        try:
            planned = _dt.date.fromisoformat(planned)
        except ValueError:
            return flags
    today = now.date() if isinstance(now, _dt.datetime) else (now or _dt.date.today())
    if isinstance(today, _dt.datetime):
        today = today.date()

    status = getattr(task, "status", "")
    if status in ("accepted", "cancelled"):
        # 已结束的只看实际完成日：晚于预计结束就是延期。
        actual = getattr(task, "actual_end_at", None)
        if actual is not None:
            if isinstance(actual, str):
                try:
                    actual = _dt.datetime.fromisoformat(actual)
                except ValueError:
                    return flags
            actual_date = actual.date() if isinstance(actual, _dt.datetime) else actual
            if actual_date > planned:
                flags["delayed"] = True
                flags["delayed_days"] = (actual_date - planned).days
        return flags

    # 还没结束：过了预计结束日就是超期。
    if today > planned:
        flags["overdue"] = True
        flags["overdue_days"] = (today - planned).days
    return flags


def _load_task(conn: Any, task_id: str, for_update: bool = False) -> Any:
    """读任务。**for_update=True 时真的加行锁**。

    领取、取消、审核会竞争同一个终态。以前这里是普通 SELECT，
    却在 claim_task 的注释里写着「靠行锁」——注释不能替代锁。
    """
    sql = ("SELECT task_id, organization_id, milestone_id, title, status, version, "
           "requirements_version, "
           "external_task_ref, updated_at, created_at, objective, context, "
           "requirements, inputs, acceptance, workstation_id, assigned_actor_id, position, "
           # 三个时间字段（2026-12-01）：开始 / 预计结束 / 实际结束
           "started_at, planned_end_date, actual_end_at, goal_type "
           "FROM tasks WHERE task_id = :t")
    if for_update:
        sql += " FOR UPDATE"
    row = conn.execute(text(sql), {"t": task_id}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "任务不存在")
    return row


def _assert_native(conn: Any, principal: Principal, task: Any) -> None:
    """GitHub 权威任务的本地写操作无条件禁止，与是否冲突无关。"""
    if task.external_task_ref:
        raise CubeError("FORBIDDEN", "该任务由 GitHub 保持唯一权威，禁止本地写入")


def _my_workstation_ids(conn: Any, principal: Principal) -> list[str]:
    """我当前有效承担的工位。撤权后立即不在结果里。"""
    rows = conn.execute(
        text(
            """
            SELECT w.workstation_id
            FROM workstation_assignments a
            JOIN workstations w ON w.workstation_id = a.workstation_id
            WHERE a.actor_id = :aid AND a.revoked_at IS NULL AND w.active = TRUE
            """
        ),
        {"aid": principal.actor_id},
    ).all()
    return [r.workstation_id for r in rows]


def _can_see_task_by_workstation(conn: Any, principal: Principal, task: Any) -> bool:
    """任务是否属于我当前承担的工位。

    这是「我的待办」与「领取」的**同一份**判定，避免两处规则漂移。
    无工位任务不通过工位口径领取；点名任务另行判断。
    """
    if not task.workstation_id:
        return False
    return task.workstation_id in _my_workstation_ids(conn, principal)


def _unmet_task_dependencies(conn: Any, task_id: str) -> list[dict]:
    """返回本任务尚未 accepted 的前置任务（id + 标题 + 状态）。

    前置关系来自 task_dependencies(depends_on)，与建卡/发布时的判环同一张表。
    只有前置任务真正验收通过（accepted）才算满足；其余状态一律算未完成。
    """
    rows = conn.execute(
        text("SELECT t.task_id, t.title, t.status FROM task_dependencies d "
             "JOIN tasks t ON t.task_id = d.depends_on "
             "WHERE d.task_id = :t AND t.status <> :accepted ORDER BY t.title"),
        {"t": task_id, "accepted": domain.ACCEPTED},
    ).all()
    return [{"task_id": r.task_id, "title": r.title, "status": r.status} for r in rows]


def _assert_dependencies_done(conn: Any, task_id: str, action: str) -> None:
    unmet = _unmet_task_dependencies(conn, task_id)
    if unmet:
        listed = "；".join(f"{u['task_id']} {u['title']}（{u['status']}）" for u in unmet)
        raise CubeError(
            "TASK_DEPENDENCY_UNMET",
            f"前置任务未完成，不能{action}。未完成前置：{listed}",
        )


def claim_task(conn: Any, principal: Principal, task_id: str, idempotency_key: str | None) -> dict:
    # 真的加行锁：领取与取消/审核竞争同一个终态。以前这里是普通 SELECT，
    # 注释却写着「靠行锁」——注释不能替代锁。
    task = _load_task(conn, task_id, for_update=True)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)
    project_id = _require_project_access(conn, principal, task_id)
    # A 组：归档项目拒写。权限判定在前，状态判定在后——
    # 没权限的人拿到的是 403，有权限的人看到的是「项目已归档」。
    assert_project_writable(conn, project_id, "领取任务")

    # 指纹用**同一次请求的稳定意图**，不能带 task.version。
    # 原实现把 version 算进指纹：第一次存的是 v1，领取成功后版本变 v2，
    # 超时用同一个编号重试算出的指纹是 v2 的 → 同号不同内容 → 误报 CONFLICT。
    # 版本校验交给上面的行锁与状态判断，不混进"这是不是同一次请求"的判定里。
    claim_fp = request_fingerprint("claim", task_id, None, {"task_id": task_id})
    replayed = _idempotent(conn, principal, idempotency_key, "claim_task", claim_fp) if idempotency_key else None
    if replayed:
        # 回放必须与首次返回同形：task_id + status。
        # 只给 result_id 的话，AI 重试时认不出这是不是自己那次领取。
        return _replay(replayed, lambda: {"task_id": replayed["result_id"],
                                           "status": task.status})

    # 已审核完成的任务不可重新领取，不能回退成进行中
    if task.status == domain.ACCEPTED:
        raise CubeError("INVALID_TRANSITION", "任务已审核完成，不能重新领取")

    # 待审核 / 已取消的任务也不能被领回进行中。
    # 原实现除了 accepted 一律放行，导致 reviewer 正要审的东西被翻回 in_progress、
    # 已取消的任务复活。审核/提交同样不得复活它们（见 review_submission）。
    if task.status in (domain.REVIEW, domain.CANCELLED):
        _cn = {domain.REVIEW: "待审核", domain.CANCELLED: "已取消"}.get(task.status, task.status)
        raise CubeError(
            "INVALID_TRANSITION",
            f"任务当前是「{_cn}」，不能重新领取",
        )

    # 2026-12-26：清单/收件箱/详情/实际领取共用同一份当前可领取判定；写入前在任务行锁下实时复核。
    _blocker = _task_claim_blocker(conn, principal, task)
    if _blocker is not None:
        raise CubeError(_blocker["code"], _blocker["reason"])
    _cap_readiness = _caps.task_capability_readiness(
        conn, principal, task_id, task.requirements_version,
        inputs=task.inputs or [], include_body=False)

    # 返工场景：审核退回后任务回到 ready，但原执行者的 responsible 仍然有效。
    # 此时重新领取是恢复推进，不是二次分配，直接放行，否则唯一索引会把返工卡死。
    already = conn.execute(
        text(
            "SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
            "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"
        ),
        {"t": task_id, "a": principal.actor_id},
    ).one_or_none()
    if already is not None:
        # 开始时间与首次领取同一口径：COALESCE 保留最早那次（2026-12-01）。
        # 这条分支原来只改状态不写 started_at，导致「指名我的任务直接领」
        # 或「返工后重新领」永远拿不到开始时间——超期/延期判定跟着失效。
        conn.execute(
            text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now(), "
                 "started_at = COALESCE(started_at, now()) WHERE task_id = :t"),
            {"s": domain.IN_PROGRESS, "t": task_id},
        )
        result = {"task_id": task_id, "status": domain.IN_PROGRESS, "resumed": True,
                  "capabilities": _cap_readiness}
        if idempotency_key:
            _save_receipt(conn, principal, idempotency_key, "claim_task", task_id,
                          claim_fp, result_payload=result)
        # 领了就把「派给你的活」这条提醒关掉：它已经完成使命。
        # 只关发给我自己的那条（recipient 限定），别人的不动。
        _close_assigned_event(conn, task_id, principal.actor_id)
        audit(conn, principal, "resume_task", task_id, {"rework": True})
        return result

    # 并发领取：依赖数据库唯一索引 ux_task_single_responsible
    try:
        conn.execute(
            text(
                """
                    INSERT INTO task_assignments (task_id, actor_id, role, granted_by)
                    VALUES (:tid, :aid, 'responsible', :aid)
                """
            ),
            {"tid": task_id, "aid": principal.actor_id},
        )
    except Exception as exc:  # noqa: BLE001 - 唯一冲突在此归一为业务错误
        raise CubeError("INVALID_TRANSITION", "任务已有有效主负责人，领取失败") from exc

    # 开始时间：**领取那一刻系统写**，不让人填（2026-12-01）。
    # 口径是「第一次真正开工」，所以用 COALESCE 保留最早那次：
    # 任务被退回后重新领取、或交接后再领，开始时间不该被刷新成最新一次——
    # 那会让「干了多久」凭空变短，超期判定跟着失效。
    conn.execute(
        text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now(), "
             "started_at = COALESCE(started_at, now()) WHERE task_id = :t"),
        {"s": domain.IN_PROGRESS, "t": task_id},
    )
    result = {"task_id": task_id, "status": domain.IN_PROGRESS,
              "capabilities": _cap_readiness}
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "claim_task", task_id,
                      claim_fp, result_payload=result)
    # 领了就把「派给你的活」这条提醒关掉：它已经完成使命。
    _close_assigned_event(conn, task_id, principal.actor_id)
    audit(conn, principal, "claim_task", task_id)
    # 项目日志：开始做这件事（系统自动记，不要求人写）。
    _plog.append_system(conn, principal.organization_id, _project_id_of_task(conn, task),
                        "status", f"开始做：{task.title}", principal.actor_id,
                        task_id=task_id)
    return result


def _close_assigned_event(conn: Any, task_id: str, actor_id: str) -> int:
    """把「有人派活给 actor_id」这条提醒关成已处理。

    为什么按 recipient 限定而不是按 task_id 一刀切：
    同一条任务可能给多个人发过 task_assigned（协作、交接场景），
    我只该关我自己那条——别人那条对他还有意义。

    为什么放在 claim_task 里而不是定时清理里：
    提醒的语义是「这活派给你了，去领」。领完它就完成了使命，
    和「交成果后关掉待审提醒」是同一类动作，该在同一事务里关。
    靠定时清理等于承认「关不掉就等它过期」，那不是修根。
    """
    from . import inbox as _inbox

    return _inbox.resolve_by_subject_recipient(
        conn,
        subject_type="assignment",
        subject_id=actor_id,
        task_id=task_id,
        event_types=[_inbox.EVENT_TASK_ASSIGNED],
        done_action="已领取任务，派工提醒自动关闭",
    )


def _require_valid_responsible(conn: Any, principal: Principal, task_id: str) -> None:
    """只有当前有效的未撤销主负责人能写进展或提交成果。

    交接会撤销旧的 responsible 记录，因此旧执行者在交接后
    既不能保存进展，也不能提交成果。
    """
    row = conn.execute(
        text(
            "SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
            "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"
        ),
        {"t": task_id, "a": principal.actor_id},
    ).one_or_none()
    if row is None:
        raise CubeError("FORBIDDEN", "不是该任务当前有效的主负责人，操作被拒绝")


def _require_project_access(conn: Any, principal: Principal, task_id: str) -> str:
    """写操作统一前置：当前身份必须是该任务所属项目的**有效成员**。

    独立复核 #468 SEC-03：此前领取、改进展、提交、审核都只校验
    「是否有未撤销的 task 责任记录」和「是否同企业」。于是把人从
    `project_memberships` 里撤掉之后，凭据还在、task 责任记录还在，
    照旧能写进展、能领任务、能审核落库。

    撤权必须立刻全面生效，不能只撤一半。返回 project_id 供调用方复用。
    """
    task = _load_task(conn, task_id)
    project_id = _project_id_of_task(conn, task)
    if not is_project_member(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，操作被拒绝")
    return project_id


def save_progress(conn: Any, principal: Principal, task_id: str, note: str) -> dict:
    task = _load_task(conn, task_id)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)
    project_id = _require_project_access(conn, principal, task_id)
    assert_project_writable(conn, project_id, "记进展")
    _require_valid_responsible(conn, principal, task_id)

    # 进展正文要能被人读到，不能只留审计里的前 200 字
    conn.execute(
        text(
            """
            INSERT INTO task_progress_notes (note_id, task_id, organization_id, actor_id, delegation_id, note)
            VALUES (:n, :t, :o, :a, :d, :note)
            """
        ),
        {"n": new_id("pn"), "t": task_id, "o": principal.organization_id,
         "a": principal.actor_id, "d": principal.delegation_id, "note": note},
    )
    conn.execute(
        text("UPDATE tasks SET updated_at = now() WHERE task_id = :t"), {"t": task_id}
    )
    audit(conn, principal, "save_progress", task_id, {"note": note[:200]})
    return {"task_id": task_id, "status": task.status, "saved": True,
            "note": note, "by": principal.actor_id}


def set_checklist_item(
    conn: Any, principal: Principal, task_id: str, checklist_id: str,
    done: bool, expected_requirements_version: int,
) -> dict:
    """勾选 / 取消勾选一条检查项。

    边界钉死这几条：

    - 只有**当前有效主负责人**能写。交接会撤销旧的 responsible 记录，
      所以交接后的旧执行者写不了（复用 `_require_valid_responsible`）。
    - 任务必须是 in_progress。**已验收（accepted）的任务不得再改**：
      验收是终态，不能靠改勾选把已完成的记录搅乱。
    - `expected_requirements_version` 必须等于当前要求版本：要求改过版之后，
      旧要求下的勾选不能算新要求的完成。
    - 同一个 done 值重试是**幂等**的：不报错，也不重复写、不重复审计。
    - **只改这一条执行标记**：不动任务状态、不动成果审核、不计入已验收进度。
    """
    task = _load_task(conn, task_id, for_update=True)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)
    project_id = _require_project_access(conn, principal, task_id)
    assert_project_writable(conn, project_id, "勾选检查项")
    _require_valid_responsible(conn, principal, task_id)

    if task.status == domain.ACCEPTED:
        raise CubeError("INVALID_TRANSITION", "任务已验收，检查项不能再改")
    if task.status == domain.READY:
        # 变更应用后任务会退回 ready，执行方必须重新领取。
        # 这里必须**明说要先领取**：只说「只有进行中的任务才能…」等于没说，
        # 执行方要试几次、看状态才反应过来（本卡就是修这个）。
        raise CubeError(
            "INVALID_TRANSITION",
            "任务当前是「ready」＝还没领取，不能勾检查项。"
            "请先领取任务（claim_task，领取后状态变 in_progress）再勾。"
            "变更应用后任务会退回 ready，需要重新领取。",
        )
    if task.status != domain.IN_PROGRESS:
        raise CubeError(
            "INVALID_TRANSITION",
            f"任务当前是「{task.status}」，只有进行中的任务才能更新检查项",
        )

    if expected_requirements_version != task.requirements_version:
        raise CubeError(
            "VERSION_CONFLICT",
            f"你按 v{expected_requirements_version} 的要求勾选，任务当前要求是 "
            f"v{task.requirements_version}；请按新版要求重读任务后再勾选",
        )

    row = conn.execute(
        text("SELECT checklist_id, task_id, done, position FROM checklist_items "
             "WHERE checklist_id = :c"),
        {"c": checklist_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "检查项不存在")
    if row.task_id != task_id:
        raise CubeError("FORBIDDEN", "该检查项不属于这条任务")

    want = bool(done)
    if bool(row.done) != want:
        # 检查项前置约束（Owner 2026-11-25；与任务层 task_dependencies 对称）。
        # position 只显示，不参与判定；无前置定义的检查项行为不变（可并行）。
        if want:
            # 勾选：本项的全部前置必须已 done（多前置 AND）。
            unmet = conn.execute(
                text("SELECT c.checklist_id, c.body FROM checklist_dependencies d "
                     "JOIN checklist_items c ON c.checklist_id = d.depends_on "
                     "WHERE d.checklist_id = :c AND c.done = FALSE ORDER BY c.position"),
                {"c": checklist_id},
            ).all()
            if unmet:
                names = "；".join(f"{r.checklist_id} {r.body}" for r in unmet)
                raise CubeError(
                    "CHECKLIST_DEP_UNMET",
                    f"该检查项有 {len(unmet)} 个前置未勾，不能勾选：{names}",
                )
        else:
            # 取消勾选：若某条已勾检查项把本项作为前置，须先取消那些依赖项。
            blockers = conn.execute(
                text("SELECT c.checklist_id, c.body FROM checklist_dependencies d "
                     "JOIN checklist_items c ON c.checklist_id = d.checklist_id "
                     "WHERE d.depends_on = :c AND c.done = TRUE ORDER BY c.position"),
                {"c": checklist_id},
            ).all()
            if blockers:
                names = "；".join(f"{r.checklist_id} {r.body}" for r in blockers)
                raise CubeError(
                    "CHECKLIST_DEP_BLOCKED",
                    f"本项是其他已勾检查项的前置，须先取消这些依赖项：{names}",
                )
        conn.execute(
            text("UPDATE checklist_items SET done = :d WHERE checklist_id = :c"),
            {"d": want, "c": checklist_id},
        )
        audit(conn, principal, "set_checklist_item", task_id,
              {"checklist_id": checklist_id, "done": want})
    # 同一个 done 值重试：幂等返回，不重复写、不重复审计。
    return {"checklist_id": row.checklist_id, "done": want,
            "position": row.position, "task_id": task_id}


def register_evidence(conn: Any, principal: Principal, filename: str, content: bytes) -> dict:
    """登记成果证据：受权身份 + 受控文件存储 + 哈希 + 归属校验。"""
    item = upload_evidence(conn, principal, _SETTINGS.get("settings"), filename, content)
    return {"evidence_id": item["evidence_id"], "content_hash": item["content_hash"],
            "byte_size": item["byte_size"]}



# ---------------------------------------------------------------- 成果引用知识（2026-11-29）

# 一条成果能引用的知识条数上限。给上限不是洁癖：引用列表会跟着成果一起返回给审核人，
# 没有上限的话一次可以挂几千条，把详情接口和审核页面撑爆。
# 现实里一份交付参考 3-5 条知识就够，10 条已经非常宽。
_MAX_SUBMISSION_KNOWLEDGE_REFS = 10


def _load_knowledge_refs(
    conn: Any, principal: Principal, item_ids: list[str] | None,
) -> list[dict[str, Any]]:
    """把「条目标识列表」翻译成「可落库的引用行」。

    这里只做校验与解析，不写库。三条校验，缺一条都不行：

      ① **必须已确认**：candidate / superseded / revoked 一律拒。
         候选还没被任何人确认，拿它当依据等于引用一个没核过的说法；
         撤回的更不用说。**只有当前 confirmed 的那一版能引用**。
      ② **必须看得见**：复用 knowledge 模块的 _require_visible，
         不另写一套授权。看不见的条目连引用都不许 —— 否则引用列表本身
         就是一个越权探测通道（拿条目 ID 反复试，看哪条不报错）。
      ③ **版本与指纹取自服务端现读**，不取调用方声明。调用方只能给 item_id，
         版本号和指纹由服务端填 —— 否则调用方可以自己编一个指纹写进来，
         那道「知识被偷改能发现」的校验就形同虚设。

    返回顺序与入参一致，已去重（同一条目重复引用只留一条）。
    """
    if not item_ids:
        return []
    cleaned: list[str] = []
    for raw in item_ids:
        s = (raw or "").strip()
        if s and s not in cleaned:
            cleaned.append(s)
    if not cleaned:
        return []
    if len(cleaned) > _MAX_SUBMISSION_KNOWLEDGE_REFS:
        raise CubeError(
            "INVALID_ARGUMENT",
            f"一份成果最多引用 {_MAX_SUBMISSION_KNOWLEDGE_REFS} 条知识，"
            f"这次给了 {len(cleaned)} 条。",
        )

    out: list[dict[str, Any]] = []
    for item_id in cleaned:
        row = conn.execute(
            text("SELECT item_id, organization_id FROM knowledge_items WHERE item_id = :i"),
            {"i": item_id},
        ).one_or_none()
        if row is None or row.organization_id != principal.organization_id:
            # 不存在与「别家企业的」给同一个答复：不让人靠报错差异探测别家有没有这条。
            raise CubeError("NOT_FOUND", "引用的知识条目不存在")
        _kn._require_visible(conn, principal, item_id)
        cur = _kn._current_version(conn, item_id)
        if cur is None:
            raise CubeError(
                "INVALID_ARGUMENT",
                f"知识条目 {item_id} 没有已确认的版本，不能作为依据引用。"
                "候选尚未确认、撤回或已被替代的版本都不算数。",
            )
        out.append({
            "item_id": item_id,
            "version_id": cur.version_id,
            "version_no": cur.version_no,
            "content_hash": cur.content_hash,
        })
    return out


def _write_knowledge_refs(
    conn: Any, principal: Principal, task_id: str, submission_id: str,
    refs: list[dict[str, Any]],
) -> None:
    """落引用行。只写，不改：表上有不可变触发器。"""
    for r in refs:
        conn.execute(
            text(
                """
                INSERT INTO submission_knowledge_refs
                    (ref_id, organization_id, submission_id, task_id,
                     item_id, version_id, version_no, content_hash)
                VALUES (:rid, :oid, :sid, :tid, :iid, :vid, :vno, :h)
                ON CONFLICT (submission_id, version_id) DO NOTHING
                """
            ),
            {"rid": new_id("kref"), "oid": principal.organization_id,
             "sid": submission_id, "tid": task_id, "iid": r["item_id"],
             "vid": r["version_id"], "vno": r["version_no"], "h": r["content_hash"]},
        )


def submission_knowledge_refs(conn: Any, principal: Principal, submission_id: str) -> list[dict[str, Any]]:
    """读一份成果引用了哪些知识（给审核人看）。

    每条带：条目、版本号、标题、**当时记下的指纹**、以及**现在**那一版的指纹。
    两个指纹不一致 ⇒ 引用之后这一版正文被动过。这是这道校验唯一的存在理由，
    所以必须把两边都摆出来，而不是只回一句「校验通过」。

    权限跟着成果走：能读这份成果的人就能读它的引用列表，不另开一套授权。
    """
    rows = conn.execute(
        text(
            "SELECT r.item_id, r.version_id, r.version_no, r.content_hash, "
            "       i.title, v.body AS current_body, v.content_hash AS stored_hash "
            "FROM submission_knowledge_refs r "
            "JOIN knowledge_items i ON i.item_id = r.item_id "
            "LEFT JOIN knowledge_versions v ON v.version_id = r.version_id "
            "WHERE r.submission_id = :s AND r.organization_id = :o "
            "ORDER BY r.created_at, r.ref_id"
        ),
        {"s": submission_id, "o": principal.organization_id},
    ).all()
    out: list[dict[str, Any]] = []
    for r in rows:
        # **必须现算正文的指纹，不能只比 content_hash 那一列**（2026-11-29 实测纠正）：
        # 谁要偷改，改的是 body 那一列；content_hash 是**存着的**一列，改 body 不会动它。
        # 只比两列的话，改完 body 两个列还是一致 ⇒ 永远报不了 tampered ⇒ 这道校验等于没有。
        # 现算 sha256(body) 才拿得到「此刻正文到底是什么」，跟引用那一刻比才有意义。
        recomputed = _kn._sha(r.current_body) if r.current_body is not None else None
        tampered = bool(recomputed) and recomputed != r.content_hash
        out.append({
            "item_id": r.item_id,
            "title": r.title,
            "version_id": r.version_id,
            "version_no": r.version_no,
            "content_hash_at_ref": r.content_hash,
            "content_hash_now": recomputed,
            "tampered": tampered,
        })
    return out


def task_knowledge_usage(conn: Any, principal: Principal, item_id: str) -> dict[str, Any]:
    """反向视图：这条知识**被哪些任务用过**。

    为什么这个视图是这套东西的关键（2026-11-29）：正向（一份成果引用了什么）
    只能证明「这一次写了引用」；反向才是「这条知识到底有没有人用」。
    一条知识从来没被任何任务用过，在这个视图里就是空的 —— 一眼看得出，
    不用再靠人写一句「已复用」。

    权限：先按知识条目的可见性判一次（看不见的条目连它被谁用过都不该知道），
    再只返回**调用方自己有权看的任务**。别人的私有项目用了哪条知识，不在这里暴露。
    """
    item = conn.execute(
        text("SELECT item_id, organization_id FROM knowledge_items WHERE item_id = :i"),
        {"i": item_id},
    ).one_or_none()
    if item is None or item.organization_id != principal.organization_id:
        raise CubeError("NOT_FOUND", "知识条目不存在")
    _kn._require_visible(conn, principal, item_id)

    rows = conn.execute(
        text(
            "SELECT r.task_id, t.title AS task_title, r.submission_id, "
            "       r.version_no, r.created_at, "
            "       m.project_id, p.name AS project_name "
            "FROM submission_knowledge_refs r "
            "JOIN tasks t ON t.task_id = r.task_id "
            "JOIN milestones m ON m.milestone_id = t.milestone_id "
            "JOIN projects p ON p.project_id = m.project_id "
            "WHERE r.item_id = :i AND r.organization_id = :o "
            "ORDER BY r.created_at DESC"
        ),
        {"i": item_id, "o": principal.organization_id},
    ).all()
    used: list[dict[str, Any]] = []
    for r in rows:
        if not _can_read_task_detail(conn, principal,
                                     _load_task(conn, r.task_id), r.project_id):
            continue
        used.append({
            "task_id": r.task_id,
            "task_title": r.task_title,
            "submission_id": r.submission_id,
            "version_no": r.version_no,
            "used_at": r.created_at.isoformat() if r.created_at else None,
            "project_id": r.project_id,
            "project_name": r.project_name,
        })
    return {"item_id": item_id, "used_by_task_count": len(used), "used_by": used}

def submit_result(
    conn: Any, principal: Principal, task_id: str, evidence_id: str | None,
    evidence_hash: str | None, summary: str, idempotency_key: str,
    filename: str | None = None, content: bytes | None = None,
    expected_requirements_version: int | None = None,
    corrects_submission_id: str | None = None,
    knowledge_item_ids: list[str] | None = None,
    capability_uses: list[dict[str, Any]] | None = None,
    outcome: str | None = None,
) -> dict:
    """提交成果。

    允许两种取证方式，二选一：
    1. 先用 evidence_id + evidence_hash 引用已登记证据（HTTP 上传流程）；
    2. 直接给 filename + content，由服务端当场登记证据再提交。

    第 2 种是必需的：计划 §2.3 固定的 20 个 MCP 工具里没有证据登记入口，
    客户端若只能引用已存在的 evidence_id，MCP 侧永远无法完成提交
    （DSH 实测报 MISSING_EVIDENCE 并拒绝编造 evidence_id）。

    knowledge_item_ids：本次交付**实际参考了哪些知识条目**（可选）。
    只给条目 ID，版本号与指纹由服务端现读填入 —— 调用方不能自报，
    否则「知识被人偷改能发现」这道校验就形同虚设。
    只有**当前已确认**的版本能引用；看不见的条目、候选版本一律拒。
    这不是必填项：硬凑一个「用过的知识」比不填更坏。

    **内联成果的顺序**：授权与稳定意图匹配**先于**写文件。
    原实现先 upload_evidence 再判断权限与指纹，于是每次内联重试都先生成
    一份新文件/新登记，被拒的请求也留下孤儿文件（数据库回滚 ≠ 文件回滚）。
    """
    if evidence_id is not None and content is not None:
        raise CubeError("MISSING_EVIDENCE", "evidence_id 与内联 content 只能二选一")
    if evidence_id is None and content is None:
        raise CubeError("MISSING_EVIDENCE", "必须提供 evidence_id 或内联 content")

    # 内联内容的哈希就是这次请求的稳定意图之一；引用式则用调用方给的哈希。
    content_hash = (hashlib.sha256(content).hexdigest() if content is not None
                    else (evidence_hash or ""))

    # 前置：当前授权 + 稳定意图匹配。命中回放就**直接返回，一个文件都不写**。
    pre = _preflight_submit(conn, principal, task_id, content_hash, summary,
                            idempotency_key, expected_requirements_version,
                            knowledge_item_ids=knowledge_item_ids,
                            capability_uses=capability_uses, outcome=outcome)
    if pre.get("replay") is not None:
        return pre["replay"]

    if content is not None:
        settings = _SETTINGS.get("settings")
        if settings is None:
            raise CubeError("MISSING_EVIDENCE", "服务端未配置证据存储，无法登记内联成果")
        item = upload_evidence(conn, principal, settings, filename or "evidence.bin", content)
        evidence_id = item["evidence_id"]
        evidence_hash = item["content_hash"]

    return _submit_with_evidence(
        conn, principal, task_id, evidence_id, evidence_hash or "",
        summary, idempotency_key, expected_requirements_version, pre=pre,
        corrects_submission_id=corrects_submission_id,
        knowledge_item_ids=knowledge_item_ids,
    )


def _preflight_submit(
    conn: Any, principal: Principal, task_id: str, evidence_hash: str, summary: str,
    idempotency_key: str, expected_requirements_version: int | None = None,
    knowledge_item_ids: list[str] | None = None,
    capability_uses: list[dict[str, Any]] | None = None,
    outcome: str | None = None,
) -> dict[str, Any]:
    """提交成果的**前置**：当前授权 + 稳定意图匹配 + 状态/版本检查。

    必须能在**任何文件写入之前**跑完：被拒的请求不落文件，
    命中回放也不产生第二份证据登记。返回 {"replay", "task", "fp"}。
    """
    task = _load_task(conn, task_id, for_update=True)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)
    project_id = _require_project_access(conn, principal, task_id)
    # A 组：归档项目拒写（提交也算写）。
    assert_project_writable(conn, project_id, "提交成果")

    # 当前有效主负责人属于「当前授权」，必须在回放**之前**判定。
    # 交接后旧执行者不拿原编号重放就拿不到成功回执。
    # （1.0.4 曾把它放在回放之后，交接后原编号仍回放成功——独立复测 F-2，
    #   #468/#issuecomment-6280833734。）
    _require_valid_responsible(conn, principal, task_id)

    # 指纹取**调用方声明**的 requirements_version，不取服务端现读值。
    # 现读值会随任务升版变化：同一把号 + 不同依据版本会被判成同一次请求（假成功），
    # 同时把「升版后的合法重试」判成内容不同（假冲突）。
    # （1.0.4 用了现读值——独立复测 F-1，同上链接。）
    # 引用清单也是这次请求的**内容**：同一把号、同样的正文、但换了一组引用，
    # 是新的意图，不是同一次请求的重试。不把它算进指纹的话，
    # 第二次调用会静默回放第一次的结果 —— 那是一句「假成功」。
    _fp_payload = {"evidence_hash": evidence_hash, "summary": summary}
    if knowledge_item_ids:
        _fp_payload["knowledge_item_ids"] = sorted(
            (x or "").strip() for x in knowledge_item_ids if (x or "").strip())
    if capability_uses is not None:
        _fp_payload["capability_uses"] = capability_uses
    if outcome is not None:
        _fp_payload["outcome"] = outcome
    fp = request_fingerprint("task", task_id, expected_requirements_version, _fp_payload)
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "submit_result", fp)
        if replayed:
            return {
                "replay": _replay(replayed, lambda: {
                    "submission_id": replayed.get("result_id"),
                    "task_status": domain.REVIEW,
                    "result_id": replayed.get("result_id"),
                }),
                "task": task, "fp": fp,
            }

    if task.status == domain.READY:
        # 与 set_checklist_item 同一口径：ready 就是「还没领取」，必须明说。
        raise CubeError(
            "INVALID_TRANSITION",
            "任务当前是「ready」＝还没领取，不能提交成果。"
            "请先领取任务（claim_task，领取后状态变 in_progress）再提交。"
            "变更应用后任务会退回 ready，需要重新领取。",
        )
    if task.status != domain.IN_PROGRESS:
        raise CubeError("INVALID_TRANSITION", f"当前状态 {task.status} 不允许提交")

    # 检查项提交门禁：提交成果前本任务 checklist 必须全部勾完。
    # 无 checklist 的任务不受影响（行为不变）；命中回放的请求在前面已直接返回，
    # 不会被新门禁误拦（幂等语义保持不变）。
    incomplete = conn.execute(
        text("SELECT checklist_id, body FROM checklist_items "
             "WHERE task_id = :t AND done = FALSE ORDER BY position"),
        {"t": task_id},
    ).all()
    if incomplete:
        listed = "；".join(f"{r.checklist_id} {r.body}" for r in incomplete)
        raise CubeError(
            "CHECKLIST_INCOMPLETE",
            f"提交前必须逐条勾完检查项，仍有 {len(incomplete)} 条未勾：{listed}",
        )

    # 前置任务校验：与领取点同一口径——前置未 accepted 不能提交。
    _assert_dependencies_done(conn, task_id, "提交成果")

    # v1.3 N2：成果绑定它所依据的 requirements_version。
    # 参数省略仅允许当前 requirements_version == 1 的旧客户端；
    # 版本 > 1 必须明确提供最新版，旧版/缺参一律拒绝并给出最新版本号。
    if expected_requirements_version is None:
        if task.requirements_version != 1:
            raise CubeError(
                "VERSION_CONFLICT",
                f"任务要求已更新到 v{task.requirements_version}，请按新版执行；"
                f"提交时必须明确提供 expected_requirements_version={task.requirements_version}",
            )
    elif expected_requirements_version != task.requirements_version:
        raise CubeError(
            "VERSION_CONFLICT",
            f"提交依据的要求版本 v{expected_requirements_version} 与任务当前 "
            f"v{task.requirements_version} 不一致；旧要求下的成果不能通过新要求的验收",
        )

    # 交接后旧执行权必须同时失去提交权，不能只撤销进展写入。
    # 该判定已提到回放之前（见上），这里不再重复。
    # 2026-12-25：必要能力的实际使用依据在写任何文件前校验。
    # 只对显式 required:true 的绑定硬拦；旧任务没有 required 不受影响。
    if outcome is not None and outcome not in ("delivered", "diagnosis_only", "failed"):
        raise CubeError("INVALID_ARGUMENT",
                        "outcome 只能是 delivered（已交付）/ diagnosis_only（仅诊断）/ failed（未达成，报告真实失败）")
    if getattr(task, "goal_type", None) == "delivery":
        if outcome is None:
            raise CubeError("INVALID_ARGUMENT",
                            "这是交付型任务：提交时必须声明 outcome（delivered / diagnosis_only / failed）。"
                            "报告失败或仅诊断可以提交进入审核，但不能冒充交付通过。")
        if outcome != "delivered":
            # 允许提交（失败也是真实进展），但审核阶段不会通过为交付验收。
            pass
    usage_items = _caps.preflight_capability_usage(
        conn, principal, task_id, task.requirements_version,
        task.inputs or [], capability_uses)
    return {"replay": None, "task": task, "fp": fp, "capability_uses": usage_items,
            "outcome": outcome}


def _submit_with_evidence(
    conn: Any, principal: Principal, task_id: str, evidence_id: str, evidence_hash: str,
    summary: str, idempotency_key: str,
    expected_requirements_version: int | None = None,
    pre: dict[str, Any] | None = None,
    corrects_submission_id: str | None = None,
    knowledge_item_ids: list[str] | None = None,
) -> dict:
    # 授权、状态、版本与指纹比对都在**前置**里做完了；这里只负责落库。
    if pre is None:
        pre = _preflight_submit(conn, principal, task_id, evidence_hash, summary,
                                idempotency_key, expected_requirements_version,
                                knowledge_item_ids=knowledge_item_ids)
    if pre.get("replay") is not None:
        return pre["replay"]
    task = pre["task"]
    fp = pre["fp"]
    req_version = task.requirements_version
    outcome = pre.get("outcome")

    # 引用校验放在**任何写入之前**：引用了看不见的条目、候选版本、别家的条目
    # 都必须在落 submission 之前被拒，不能先写一条成果再回滚校验。
    # （回滚在数据库层面是对的，但「先写后校验」会让失败路径依赖回滚，
    #   一旦中间有非事务副作用就漏。这里让它根本不开始写。）
    krefs = _load_knowledge_refs(conn, principal, knowledge_item_ids)

    ev = conn.execute(
        text("SELECT evidence_id, content_hash, organization_id FROM evidence_objects WHERE evidence_id = :e"),
        {"e": evidence_id},
    ).one_or_none()
    if ev is None:
        raise CubeError("MISSING_EVIDENCE", "引用的成果证据不存在")
    if ev.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "证据归属组织不匹配")
    if ev.content_hash != evidence_hash:
        raise CubeError("MISSING_EVIDENCE", "证据哈希不匹配")

    # 已验收成果更正（P1-1 §29，2026-11-14；权限收紧见 2026-11-15 总控 #6886604196）：
    # 更正只新增一条待审提交并关联原成果，原 accepted 行、旧审计与原件一律不覆盖
    # （submissions 表只增不改）。服务端要同时核四件事，缺一不可：
    #   ① 原成果存在且同组织；② 原成果**已通过独立验收**（未验收不能走更正通道）；
    #   ③ **同项目**：防同公司跨项目挂接别人的已验收成果；
    #   ④ 原成果**可见性 + 更正任务关联权限**：复用 _authorized_submission 的
    #      完整授权链（项目访问 + 成果可见性 + 本人提交/有效审核/项目管理收窄），
    #      撤权后立刻失效；更正任务本身的提交权限由 _preflight_submit 判定。
    corrects: str | None = None
    if corrects_submission_id:
        orig = conn.execute(
            text("SELECT s.submission_id, s.organization_id, s.task_id, "
                 "m.project_id AS project_id "
                 "FROM submissions s "
                 "JOIN tasks ot ON ot.task_id = s.task_id "
                 "JOIN milestones m ON m.milestone_id = ot.milestone_id "
                 "WHERE s.submission_id = :c"),
            {"c": corrects_submission_id},
        ).one_or_none()
        if orig is None:
            raise CubeError("NOT_FOUND", "更正的原成果不存在")
        if orig.organization_id != principal.organization_id:
            raise CubeError("FORBIDDEN", "更正的原成果归属组织不匹配")
        accepted = conn.execute(
            text("SELECT 1 FROM reviews WHERE submission_id = :c AND decision = 'accept'"),
            {"c": corrects_submission_id},
        ).first() is not None
        if not accepted:
            raise CubeError(
                "INVALID_ARGUMENT",
                "只能更正已验收成果：原提交尚未通过独立验收，不能用「更正」通道；"
                "尚未验收的成果若要修改，请走撤回后重交。",
            )
        # ③ 同项目：不允许把 A 项目的已验收成果挂到 B 项目的更正任务上
        corr_project = _project_id_of_task(conn, _load_task(conn, task_id))
        if orig.project_id != corr_project:
            raise CubeError(
                "FORBIDDEN",
                "更正任务与原成果不在同一个项目，不能跨项目挂接已验收成果；"
                "要更正请先在该项目里建立更正任务",
            )
        # ④ 原成果可见性（与「读正文/取原件」同一条授权链）
        _authorized_submission(conn, principal, corrects_submission_id, None)
        corrects = corrects_submission_id

    submission_id = new_id("sub")
    # 更正关联（P1-1，2026-11-13）：若这条任务上有一次**尚未被接续**的撤回，
    # 新提交接上它（撤回事件行上的 superseded_by）。这样「撤回 → 改 → 重交
    # → 再独审」的链路可追溯，而 submissions 表一行都不用改（它只增不改）。
    prev = conn.execute(
        text("SELECT withdrawal_id FROM submission_withdrawals "
             "WHERE task_id = :t AND superseded_by IS NULL "
             "ORDER BY created_at DESC LIMIT 1"),
        {"t": task_id},
    ).first()
    conn.execute(
        text(
            """
            INSERT INTO submissions
                (submission_id, task_id, organization_id, submitted_by, delegation_id,
                 evidence_id, evidence_hash, evidence_version, summary, requirements_version,
                 corrects_submission_id, outcome)
            VALUES (:sid, :tid, :oid, :aid, :del, :eid, :hash, 1, :summary, :rv, :corrects, :outcome)
            """
        ),
        {"sid": submission_id, "tid": task_id, "oid": principal.organization_id,
         "aid": principal.actor_id, "del": principal.delegation_id,
         "eid": evidence_id, "hash": evidence_hash, "summary": summary, "rv": req_version,
         "corrects": corrects, "outcome": outcome},
    )
    # 引用行与成果同一事务：成果落不下，引用也不该在；
    # 成果落了，引用必须一起落 —— 否则「交了什么、用了什么」两半对不上。
    if krefs:
        _write_knowledge_refs(conn, principal, task_id, submission_id, krefs)
    # 2026-12-25：能力实际使用依据与本次成果绑定（复用审计事件，不建第二套事实表）。
    _usage_records = pre.get("capability_uses") or []
    if _usage_records:
        _caps.attach_submission_capability_usage(
            conn, principal, task_id, task.requirements_version,
            submission_id, evidence_id, _usage_records)
    if prev is not None:
        conn.execute(
            text("UPDATE submission_withdrawals SET superseded_by = :n WHERE withdrawal_id = :o"),
            {"n": submission_id, "o": prev[0]},
        )
    conn.execute(
        text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now() WHERE task_id = :t"),
        {"s": domain.REVIEW, "t": task_id},
    )
    # 收件箱：成果待我审 → 发给该任务的审核人。同事务。
    from . import inbox as _inbox2
    _rev_task = _load_task(conn, task_id)
    _reviewer_ids = [
        r.actor_id for r in conn.execute(
            text("SELECT actor_id FROM task_assignments WHERE task_id = :t "
                 "AND role = 'reviewer' AND revoked_at IS NULL"),
            {"t": task_id},
        ).all()
    ]
    _inbox2.emit_submission_pending(
        conn, principal, task=_rev_task, reviewer_ids=_reviewer_ids,
        project_id=_project_id_of_task(conn, _rev_task),
        submission_id=submission_id,
    )
    # 收件箱收口：既然又交了一版，「被退回」这条提醒就不用再挂着了。
    from . import inbox as _inbox_rt
    _inbox_rt.resolve_task_events(conn, task_id=task_id,
                                  event_types=["task_returned"], done_action="已重新提交")
    result = {"submission_id": submission_id, "task_status": domain.REVIEW,
              "result_id": submission_id,
              "corrects_submission_id": corrects,
              # 回执把**服务端实际记下的**版本与指纹返回去：
              # 提交方给的只是条目 ID，版本是服务端填的，得让提交方看见填成了什么。
              "knowledge_refs": krefs,
              "outcome": outcome,
              "capability_use_records": _caps.submission_capability_records(
                  conn, principal, submission_id)}
    _save_receipt(conn, principal, idempotency_key, "submit_result", submission_id, fp,
                  result_payload=result)
    audit(conn, principal, "submit_result", submission_id, {"task_id": task_id})
    _plog.append_system(conn, principal.organization_id,
                        _project_id_of_task(conn, _rev_task),
                        "delivery", f"交了成果：{_rev_task.title}", principal.actor_id,
                        task_id=task_id)
    # 提交只是进入待审，不代表验收通过
    # 首次结果也要给 result_id：回放返回 {submission_id, task_status, result_id, replayed}，
    # 首次不给就等于同一动作两种形状，客户端没法用同一段代码读两边。
    return result


# 「我在这条任务上是不是**有效审核人**」——后端**唯一判定口径**（全仓只有这一处定义）。
#
# 根因：`task_assignments` 只对 `responsible` 做唯一约束（ux_task_single_responsible），
# 同一个任务**可以有多个各自有效的 reviewer 关系**。
# 于是「取任意一个 reviewer 再跟本人比」的写法（`LIMIT 1` 无 ORDER BY）会随机认错人：
# 另一名合法审核人拿不到「待我审」，自己也以为轮不到他。
#
# 口径必须与 `review_submission` 的权限判定、`get_task` 的 `_my_relation` 完全一致：
# **本人**在这条任务上持有一条未撤销的 reviewer 关系就算。
# {task_ref} 是任务列的引用：`:t`（单条任务）或 `t.task_id`（列表里的相关子查询）。
_VALID_REVIEWER_SQL = (
    "SELECT 1 FROM task_assignments ta "
    "WHERE ta.task_id = {task_ref} AND ta.actor_id = :aid "
    "AND ta.role = 'reviewer' AND ta.revoked_at IS NULL"
)


def _is_valid_reviewer(conn: Any, task_id: str, actor_id: str) -> bool:
    """我是不是这条任务的**有效审核人**（后端唯一判定，权限与列表共用）。"""
    return conn.execute(
        text(_VALID_REVIEWER_SQL.format(task_ref=":t")),
        {"t": task_id, "aid": actor_id},
    ).first() is not None


def _is_valid_responsible(conn: Any, task_id: str, actor_id: str) -> bool:
    """我是不是这条任务的**有效执行人**（读权限判定用，不抛错）。

    与 `_require_valid_responsible` 同一份口径，但返回 bool：
    - 持有一条**未撤销**的 responsible 关系（领了活，或工位交接后接手的现任）；
    - 或这条任务**明确点名**给我（还没领，但成果内容要能看）。

    交接会撤销旧的 responsible 记录，因此旧执行者在这里也会判 False，
    与「交接后旧执行者不能再写、不能读这条活的成果」一致。
    """
    row = conn.execute(
        text(
            "SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
            "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"
        ),
        {"t": task_id, "a": actor_id},
    ).one_or_none()
    if row is not None:
        return True
    named = conn.execute(
        text("SELECT 1 FROM tasks WHERE task_id = :t AND assigned_actor_id = :a LIMIT 1"),
        {"t": task_id, "a": actor_id},
    ).one_or_none()
    return named is not None


def _am_reviewer_sql() -> str:
    """列表类查询里的「我是有效审核人」判定（与 `_is_valid_reviewer` 同一份口径）。

    列表要按行判断「这条任务上我是不是审核人」，不能拿 `LIMIT 1` 的任意一个 reviewer 去比。
    """
    return "EXISTS (" + _VALID_REVIEWER_SQL.format(task_ref="t.task_id") + ")"


def withdraw_submission(
    conn: Any, principal: Principal, submission_id: str,
    idempotency_key: str | None = None, reason: str | None = None,
) -> dict:
    """撤回**提交人本人**还在待审的成果（P1-1，2026-11-13 新增）。

    冻结计划 §29 的原话：「成果撤回仅本人合法待审；撤回与审核并发只一个
    合法迁移，旧待审失效，新提交版本/哈希，已验收历史不覆盖，通过关联
    更正记录/任务再次独审。」逐条落法：

    - **仅本人**：只有这条提交的提交人能撤；别人一律 FORBIDDEN。
    - **合法待审**：这条提交还没被审核过、任务还在待审态才可撤。
      已被审核（含已验收）的一律拒 —— **已验收历史不覆盖**。
    - **并发只一个合法迁移**：撤回与审核抢的是**同一条任务行锁**
      （`SELECT ... FOR UPDATE`）。谁先拿到锁谁合法，另一边随后拿到的是
      明确的状态错误，不会出现「既撤了又被审了」。
    - **旧待审失效**：撤回后，拿旧哈希/旧版本去审核会被拒
      （审核侧检查 withdrawn_at）。
    - **新提交版本/哈希**：撤回后可以重新提交，新提交是新的 submission_id
      与新哈希，并通过 `supersedes_submission_id` 关联到被撤回的那一条，
      再次走独立审核。
    - **留痕**：撤回不删行、不改历史，只标记 withdrawn_by/withdrawn_at。
    """
    fp = request_fingerprint("submission", submission_id, 0, {"submission_id": submission_id})
    if idempotency_key:
        replayed = _idempotent(conn, principal, idempotency_key, "withdraw_submission", fp)
        if replayed is not None:
            return _replay(replayed, lambda: {
                "submission_id": replayed.get("result_id"),
                "task_status": domain.IN_PROGRESS,
                "withdrawn": True,
                "result_id": replayed.get("result_id"),
            })

    # 定位：先无锁读出任务号，才能按「先锁任务行」的顺序把并发串行化。
    loc = conn.execute(
        text("SELECT task_id, organization_id FROM submissions WHERE submission_id = :s"),
        {"s": submission_id},
    ).one_or_none()
    if loc is None:
        raise CubeError("NOT_FOUND", "提交记录不存在")
    require_org(conn, principal, loc.organization_id)

    # 并发闸：撤回与审核都锁同一条任务行。
    task = _load_task(conn, loc.task_id, for_update=True)
    _assert_native(conn, principal, task)

    # 锁后重读：撤回若已发生，这里必须看得到（否则旧待审还能被审）。
    # 撤回是**独立事件**（submission_withdrawals），submissions 表本身只增不改。
    sub = conn.execute(
        text(
            """
            SELECT submission_id, task_id, organization_id, submitted_by,
                   evidence_hash, evidence_version,
                   (SELECT r.review_id FROM reviews r
                     WHERE r.submission_id = submissions.submission_id LIMIT 1) AS review_id,
                   (SELECT w.withdrawal_id FROM submission_withdrawals w
                     WHERE w.submission_id = submissions.submission_id LIMIT 1) AS withdrawal_id
            FROM submissions WHERE submission_id = :s
            """
        ),
        {"s": submission_id},
    ).one_or_none()
    if sub is None:
        raise CubeError("NOT_FOUND", "提交记录不存在")

    # 仅提交人本人。
    if sub.submitted_by != principal.actor_id:
        raise CubeError("FORBIDDEN", "只有提交人本人能撤回自己的成果")

    # 已经撤过了：同一个人重复撤是幂等的（不是错误）。
    if sub.withdrawal_id is not None:
        return {"submission_id": submission_id, "task_status": task.status,
                "withdrawn": True, "already_withdrawn": True,
                "result_id": submission_id}

    # 已被审核过（含已验收）不可撤回、不可覆盖。
    if sub.review_id is not None:
        raise CubeError(
            "INVALID_TRANSITION",
            "这份成果已经被审核过，历史不能撤回或覆盖；要更正请重新提交一条新的成果",
        )
    if task.status != domain.REVIEW:
        raise CubeError(
            "INVALID_TRANSITION",
            f"只有待审中的成果可以撤回，当前任务状态是 {task.status}",
        )
    if not domain.can_transition(task.status, domain.IN_PROGRESS):
        raise CubeError("INVALID_TRANSITION", f"任务当前状态 {task.status} 不能退回在做")

    # 撤回 = 追加一条事件（旧行不动，历史不可篡改这条防线保持有效）。
    conn.execute(
        text(
            """
            INSERT INTO submission_withdrawals
                (withdrawal_id, submission_id, task_id, organization_id,
                 withdrawn_by, reason)
            VALUES (:wid, :sid, :tid, :oid, :a, :r)
            """
        ),
        {"wid": new_id("wd"), "sid": submission_id, "tid": task.task_id,
         "oid": principal.organization_id, "a": principal.actor_id, "r": reason},
    )
    conn.execute(
        text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now() "
             "WHERE task_id = :t"),
        {"s": domain.IN_PROGRESS, "t": task.task_id},
    )
    audit(conn, principal, "withdraw_submission", submission_id,
          {"task_id": task.task_id, "reason": reason,
           "evidence_hash": sub.evidence_hash})
    from . import review_work as _rw_rel
    _rw_rel.release_subject_claims(conn, "submission", submission_id, "submission_withdrawn")
    result = {"submission_id": submission_id, "task_status": domain.IN_PROGRESS,
              "withdrawn": True, "result_id": submission_id}
    if idempotency_key:
        _save_receipt(conn, principal, idempotency_key, "withdraw_submission",
                      submission_id, fp, result_payload=result)
    return result


def review_submission(conn: Any, principal: Principal, submission_id: str, decision: str,
                      reason: str | None, expected_hash: str, expected_version: int = 1,
                      quoted: list[dict[str, Any]] | None = None) -> dict:
    # 结论是**封闭取值**：只有 accept / reject。
    # 原来这里不校验，`decision` 写错（比如 "accepted"）会被当成 reject 落库——
    # 一次拼写错误就变成「退回」，而且审核记录里还看不出写错了。
    if decision not in ("accept", "reject"):
        raise CubeError(
            "INVALID_ARGUMENT",
            f"decision 只能是 accept 或 reject，现在写的是「{decision}」",
        )
    # 定位：先无锁读出任务号，随后**先锁任务行再重读提交**。
    # 撤回与审核抢的是同一条任务行锁，并发时只有一个能完成合法迁移
    # （P1-1，2026-11-13）：要么这里先锁住、撤回复用看到「已审核」而拒，
    # 要么撤回先锁住、这里重读时看到 withdrawn 而拒。
    loc = conn.execute(
        text("SELECT task_id, organization_id FROM submissions WHERE submission_id = :s"),
        {"s": submission_id},
    ).one_or_none()
    if loc is None:
        raise CubeError("NOT_FOUND", "提交记录不存在")
    require_org(conn, principal, loc.organization_id)
    _task_locked = _load_task(conn, loc.task_id, for_update=True)
    _assert_native(conn, principal, _task_locked)

    sub = conn.execute(
        text(
            """
            SELECT submission_id, task_id, organization_id, submitted_by, delegation_id,
                   evidence_hash, evidence_version, requirements_version, outcome,
                   (SELECT r.review_id FROM reviews r
                     WHERE r.submission_id = submissions.submission_id LIMIT 1) AS review_id,
                   (SELECT w.withdrawal_id FROM submission_withdrawals w
                     WHERE w.submission_id = submissions.submission_id LIMIT 1) AS withdrawal_id
            FROM submissions WHERE submission_id = :s
            """
        ),
        {"s": submission_id},
    ).one_or_none()
    if sub is None:
        raise CubeError("NOT_FOUND", "提交记录不存在")

    # 撤回过的成果**旧待审失效**：拿旧哈希来审要被拒。
    if sub.withdrawal_id is not None:
        raise CubeError(
            "VERSION_CONFLICT",
            "这份成果已被撤回，旧待审失效；请让执行人重新提交后再审",
        )

    # 审核必须绑定指定的提交版本：哈希与版本号都要对上
    if expected_hash != sub.evidence_hash:
        raise CubeError("VERSION_CONFLICT", "审核绑定的提交版本已过期")
    if expected_version != sub.evidence_version:
        raise CubeError(
            "VERSION_CONFLICT",
            f"审核绑定的提交版本已过期：当前 {sub.evidence_version}，请求 {expected_version}",
        )

    # 同一份提交只能被审核一次。重复审核会把已完成的成果翻回去，
    # 让「已审核完成不能伪造」这条边界直接失效。
    if sub.review_id is not None:
        raise CubeError("INVALID_TRANSITION", "该提交已被审核过，不能重复审核")

    # 已完成/已取消的任务不接受新的审核结论。
    # 原来只拒 accepted：reject 分支会把 cancelled 改回 ready，
    # 等于审核把已取消的任务复活了（R3.10「审核同样不得复活取消或已完成任务」）。
    _status_now = _load_task(conn, sub.task_id, for_update=True).status
    if _status_now == domain.ACCEPTED:
        raise CubeError("INVALID_TRANSITION", "任务已完成，不能再变更审核结论")
    if _status_now == domain.CANCELLED:
        raise CubeError("INVALID_TRANSITION", "任务已取消，不能再变更审核结论")

    # v1.3 N2：审核时再核对一次——submission 绑定的要求版本必须等于任务当前版本，
    # 旧要求的成果不能通过新要求的验收。review 记录不可改，所以这里只能拒。
    _task_now = _load_task(conn, sub.task_id)
    if getattr(sub, "requirements_version", 1) != _task_now.requirements_version:
        raise CubeError(
            "VERSION_CONFLICT",
            f"这份成果依据的是要求 v{getattr(sub, 'requirements_version', 1)}，"
            f"任务当前已更新到 v{_task_now.requirements_version}；"
            f"请让执行人按新版重新提交，旧成果不能通过新要求的验收",
        )

    if not _is_valid_reviewer(conn, sub.task_id, principal.actor_id):
        raise CubeError("FORBIDDEN", "不是该任务的审核人")

    # 撤权后必须立刻全面失效（独立复核 #468 SEC-03）
    _require_project_access(conn, principal, sub.task_id)

    # 审核独立性（独立复核 #468 SEC-04，修复前只「标记模式」不「拒绝」）：
    # 1) 执行者本人不得审核自己的成果；
    # 2) 与执行者处于同一代理链的 AI 不得充当独立审核者——
    #    同链判定按「历史上曾有委托关系」计算，撤销委托不再让它变回独立身份。
    if principal.actor_id == sub.submitted_by:
        raise CubeError("FORBIDDEN", "不能审核自己提交的成果")
    if same_delegation_chain(conn, principal.actor_id, sub.submitted_by):
        raise CubeError(
            "FORBIDDEN",
            "审核人与执行者属于同一代理链，不能充当独立审核者；请改派与执行无代理关系的审核人",
        )

    # 2026-12-25：新任务明确绑定必要能力的，审核通过前复核实际使用依据。
    # 只对显式 required:true 的绑定生效；历史任务/已通过成果不追溯、不改写。
    if decision == "accept":
        _usage_gaps = _caps.required_usage_gaps(
            conn, principal, sub.task_id, getattr(_task_now, "requirements_version", 1),
            submission_id, sub.submitted_by, inputs=getattr(_task_now, "inputs", None) or [])
        if _usage_gaps:
            raise CubeError(
                "CAPABILITY_USE_MISSING",
                "本任务绑定了必要能力，但这份成果缺少可核的实际使用依据，不能通过：\n· "
                + "\n· ".join(_usage_gaps)
                + "\n请退回，让执行方按绑定版本补交实际使用说明与成果引用（读版本/绑定快照不等于实际应用）。")
        # 交付型任务：报告失败/仅诊断是有效进展，但不是交付通过结果。
        _goal_type = getattr(_task_now, "goal_type", None)
        _outcome = getattr(sub, "outcome", None)
        if _goal_type == "delivery" and _outcome != "delivered":
            raise CubeError(
                "OUTCOME_NOT_DELIVERED",
                "这是交付型任务，本次提交声明的结果是「" + str(_outcome or "未声明") +
                "」。报告失败或仅诊断是有效进展，但不能作为通过交付验收的结论；"
                "请退回并写明核心能力未过的具体缺口，或让执行方交付真实成果后重交。")

    if principal.acting_for is not None:
        mode = domain.REVIEW_MODE_DELEGATED
    else:
        mode = domain.REVIEW_MODE_INDEPENDENT

    review_id = new_id("rev")
    # 退回时允许点名成果原文的具体句子。
    # 起因是真实 AI 员工复盘里的一句：退回意见只说「口径有偏差、不是促销」，
    # 没说哪几句，它只能全文 grep「折扣」「优惠」「限时」逐个改。
    # 意见如果不可执行，返工就变成了猜。
    clean_quoted: list[dict[str, Any]] = []
    # 被服务端拒掉的 checklist_id（跨任务 / 编造 / 不存在）。
    # 为什么要回传给调用方：评审点了名却被丢掉，如果不告诉他，
    # 他会以为「我已经点名第 3 条检查项没过」，而执行方收到的只是一句没指向的话。
    rejected_ids: list[str] = []
    if decision == "reject" and quoted:
        for q in quoted[:20]:
            if not isinstance(q, dict):
                continue
            # ★ 用 `or ""` 兜 None，不要用默认参数（2026-11-29 独立评审查出的真缺陷）：
            #   `q.get("note", "")` 只在**键不存在**时返回 ""；
            #   键存在但值是 None 时它返回 None，被 str() 转成**字面量 "None"** ——
            #   那个字符串非空，于是被当成真意见存进库里（HTTP 入口的 QuotedIn.note
            #   默认就是 None，model_dump 后键存在）。执行方收到的是一句「None」。
            #   改前那条假 "None" 因为保留条件不含 note 而被顺手丢掉；
            #   我为修「只给 note 被静默丢」把 note 加进保留条件，它就漏进来了。
            frag = str(q.get("text") or "").strip()
            note = str(q.get("note") or "").strip()
            item: dict[str, Any] = {}
            if frag:
                item["text"] = frag[:500]
            # 2026-11-27 加：允许直接点名**检查项**（checklist_id）。
            # 为什么加这个：执行方要做的事写在检查项里，评审退回时
            # 「第 3 条检查项没过」比「成果原文某句不行」更直接。
            # 实测 118 次审核里 quoted 用了 0 次 —— 原来只能截成果原文，
            # 而成果动辄几千字，评审懒得截，就都改写成文字了。
            # 同样用 `or ""` 兜 None（理由见上面 note 那行）：
            #   否则 checklist_id 传 None 时会得到字符串 "None"，
            #   去库里查一条叫 "None" 的检查项（查不到），
            #   结果只是「被拒」——但万一库里真有叫 None 的 id 就会误认。
            cid = str(q.get("checklist_id") or "").strip()
            cid_ok = True
            if cid:
                # 校验这条检查项确实属于这个任务：不认外部传的任意 id。
                belongs = conn.execute(
                    text("SELECT 1 FROM checklist_items "
                         "WHERE checklist_id = :c AND task_id = :t"),
                    {"c": cid, "t": sub.task_id}).one_or_none()
                if belongs is not None:
                    item["checklist_id"] = cid
                else:
                    cid_ok = False
                    rejected_ids.append(cid)
            if note:
                item["note"] = note[:500]
            # ★ 2026-11-29 实测修两处（原写法两处都不对）：
            #
            # ① 原来只放行 text / checklist_id ⇒「只给 note」被**静默丢掉**，
            #    而同一函数退回时返回的 how_to_reject 逐字写着
            #    「只传 note 也可以，不点名具体检查项」⇒ 两处口径相反。
            #    后果：评审按提示传了 note，服务端收下又丢掉，前端还显示「已退回」
            #    ⇒ **评审以为说清了，执行方什么也没收到**。
            #
            # ② 只放行 note 会带来一个更隐蔽的错：评审传了**跨任务/编造的 cid**
            #    再配一句 note，cid 校验失败不进 item，但 note 让整条被保留 ⇒
            #    存下来变成「一句没有指向的 note」，**看起来像点名成功了**。
            #    这比丢掉更危险 —— 它给人错觉。
            #    ⇒ cid 给了但不认时，整条丢掉，并把 id 回传给调用方（rejected_ids）。
            if cid and not cid_ok:
                continue
            if item.get("text") or item.get("checklist_id") or item.get("note"):
                clean_quoted.append(item)

    conn.execute(
        text(
            """
            INSERT INTO reviews
                (review_id, submission_id, organization_id, reviewer_actor_id, acting_for,
                 delegation_id, review_mode, decision, reason, evidence_hash, quoted)
            VALUES (:rid, :sid, :oid, :aid, :af, :del, :mode, :dec, :reason, :hash,
                    CAST(:q AS jsonb))
            """
        ),
        {"rid": review_id, "sid": submission_id, "oid": principal.organization_id,
         "aid": principal.actor_id, "af": principal.acting_for, "del": principal.delegation_id,
         "mode": mode, "dec": decision, "reason": reason, "hash": sub.evidence_hash,
         "q": json.dumps(clean_quoted, ensure_ascii=False)},
    )
    _rw.complete_review(conn, principal, "submission", submission_id, sub.evidence_version, decision)

    task = _load_task(conn, sub.task_id)
    if decision == "accept":
        if task.status != domain.REVIEW:
            raise CubeError("INVALID_TRANSITION", "任务不在待审核状态")
        # 实际结束时间：**审核通过那一刻系统写**，不让人填（2026-12-01）。
        # 只在这个分支写——退回不写，因为那时候活还没做完。
        conn.execute(
            text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now(), "
                 "actual_end_at = now() WHERE task_id = :t"),
            {"s": domain.ACCEPTED, "t": sub.task_id},
        )
        # 收口：本批（同一里程碑）全部验收通过时，建一条项目收口任务。幂等。
        _kn.ensure_project_closeout_task(conn, task.milestone_id)
        # 收件箱：通过也要通知提交人。以前只有退才有提醒，
        # 通过之后执行方什么都收不到，只能自己去翻任务才知道过没过——静默成功。
        from . import inbox as _inbox_acc
        _inbox_acc.emit_submission_accepted(
            conn, principal, task=task, recipient_actor_id=sub.submitted_by,
            project_id=_project_id_of_task(conn, task), review_id=review_id,
        )
    else:
        if not reason:
            raise CubeError("MISSING_EVIDENCE", "退回必须携带原因")
        conn.execute(
            text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now() WHERE task_id = :t"),
            {"s": domain.READY, "t": sub.task_id},
        )
        # 收件箱：任务被退回 → 发给执行方。与状态变更同事务，要么都成要么都不成。
        from . import inbox as _inbox
        _resp = conn.execute(
            text("SELECT actor_id FROM task_assignments WHERE task_id = :t "
                 "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"),
            {"t": sub.task_id},
        ).scalar()
        _inbox.emit_task_returned(
            conn, principal, task=task, responsible_actor_id=_resp,
            project_id=_project_id_of_task(conn, task),
            review_id=review_id, reason=reason,
        )

    # 收件箱收口：这条成果的「等我审」提醒已经处理掉了，关掉它。
    # 不同事务边界内的自动清理会让提醒系统自己变成噪音（实测：审完三条还全挂着 unread）。
    from . import inbox as _inbox_close
    _inbox_close.resolve_by_subject(
        conn, subject_type="submission", subject_ids=[submission_id],
        done_action=f"已{'通过' if decision == 'accept' else '退回'}",
    )
    audit(conn, principal, "review_submission", review_id,
          {"task_id": sub.task_id, "decision": decision, "review_mode": mode})
    # 项目日志：审核结论（系统自动记）。
    _plog.append_system(
        conn, principal.organization_id, _project_id_of_task(conn, task),
        "review",
        f"{'通过' if decision == 'accept' else '退回'}：{task.title}"
        + (f"（原因：{reason}）" if decision == "reject" and reason else ""),
        principal.actor_id, task_id=sub.task_id)
    # 2026-11-27 加：退回时把「可点名的检查项」一并返回。
    # 为什么：评审写退回意见要点名「哪条没过」，但原来手上没有 checklist_id，
    # 只能写进文字（实测 118 次审核里 quoted 用了 0 次，21 次是手写 AC 编号）。
    # 这里直接给出清单，评审照抄 id 塞进 quoted 即可。
    out = {"review_id": review_id, "review_mode": mode, "decision": decision,
           "task_status": domain.ACCEPTED if decision == "accept" else domain.READY}
    if decision == "reject":
        rows = conn.execute(
            text("SELECT checklist_id, body, details, done, position "
                 "FROM checklist_items WHERE task_id = :t ORDER BY position"),
            {"t": sub.task_id},
        ).all()
        out["checklist"] = [
            {"checklist_id": r.checklist_id, "body": r.body, "details": r.details,
             "done": r.done, "position": r.position}
            for r in rows
        ]
        out["how_to_reject"] = (
            "退回时可逐条点名没过的地方：quoted 传成 "
            "[{\"checklist_id\": \"上表里的 id\", \"note\": \"这条差在哪\"}]。"
            "★ 只给 note 也可以（那是整体性意见、不指向某一条）——"
            "但这只对 **MCP 入口**成立；HTTP 入口的 quoted 仍要求带 text"
            "（引用成果原文本来就需要文本），只传 note 会被参数校验拒掉。"
        )
        # ★ 被服务端拒掉的 checklist_id 要明确回传（2026-11-29 实测加）。
        # 不告诉调用方，就是静默失败：评审以为自己点名了第 3 条，
        # 而那条其实被丢掉（跨任务 / 编造 / 不存在），执行方只收到一句没指向的话。
        # 报错比静默好 —— 至少知道这次点名没生效，可以换成表里真实的 id 重发。
        if rejected_ids:
            out["rejected_checklist_ids"] = rejected_ids
            out["rejected_hint"] = (
                "上面这些 checklist_id 没有被采用：它们不属于这条任务（或不存在）。"
                "请从 checklist 里照抄真实的 id 重发，否则那条退回意见没指向任何检查项。"
            )
    return out


def _project_id_of_task(conn: Any, task: Any) -> str:
    return conn.execute(
        text("SELECT project_id FROM milestones WHERE milestone_id = :m"),
        {"m": task.milestone_id},
    ).scalar()


def _require_assign_authority(conn: Any, principal: Principal, project_id: str) -> None:
    """只有管理员或项目 owner/manager 能指派执行者或审核者。

    普通员工不能自行给自己或别人增加角色。
    """
    if principal.is_admin:
        return
    role = project_role(conn, principal.actor_id, project_id)
    if role not in ("owner", "manager"):
        raise CubeError("FORBIDDEN", "只有管理员或项目负责人才能指派执行者或审核者")


def _require_project_member(conn: Any, actor_id: str, project_id: str) -> None:
    if not is_project_member(conn, actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，无权参与该任务")


def _require_assignable_actor(conn: Any, organization_id: str, actor_id: str, project_id: str) -> None:
    """被指派对象必须确属本企业、启用中，且是项目成员。"""
    if not is_active_actor_in_org(conn, actor_id, organization_id):
        raise CubeError("FORBIDDEN", "被指派对象不属本企业或已停用")
    if not is_project_member(conn, actor_id, project_id):
        raise CubeError("FORBIDDEN", "被指派对象不是该项目成员")


def assign(conn: Any, principal: Principal, task_id: str, actor_id: str, role: str) -> dict:
    task = _load_task(conn, task_id)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)

    project_id = _project_id_of_task(conn, task)
    _require_assign_authority(conn, principal, project_id)
    # A 组：归档项目拒写（分工也是写）。
    assert_project_writable(conn, project_id, "指派分工")
    _require_assignable_actor(conn, task.organization_id, actor_id, project_id)

    # 已经是他，直接幂等返回（不重复写、不重复审计）。
    dup = conn.execute(
        text("SELECT 1 FROM task_assignments "
             "WHERE task_id = :t AND actor_id = :a AND role = :r AND revoked_at IS NULL LIMIT 1"),
        {"t": task_id, "a": actor_id, "r": role},
    ).first()
    if dup is not None:
        return {"task_id": task_id, "actor_id": actor_id, "role": role, "already": True}

    # 换人先作废旧人。
    # 原来只 INSERT、不作废：一条任务的审核人会变成两个（实测复现），
    # 之后「谁是审核人」用 LIMIT 1 / one_or_none 取，谁先谁后不确定，
    # 结果是两人都以为自己该审、或者审核结论归属错了人。
    # 执行人靠唯一索引 ux_task_single_responsible 兜住，审核人没有索引，
    # 所以这里必须显式作废。
    prev = [r.actor_id for r in conn.execute(
        text("SELECT actor_id FROM task_assignments "
             "WHERE task_id = :t AND role = :r AND revoked_at IS NULL"),
        {"t": task_id, "r": role},
    ).all()]
    if prev:
        conn.execute(
            text("UPDATE task_assignments SET revoked_at = now() "
                 "WHERE task_id = :t AND role = :r AND revoked_at IS NULL"),
            {"t": task_id, "r": role},
        )

    try:
        conn.execute(
            text(
                "INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
                "VALUES (:tid, :aid, :role, :by)"
            ),
            {"tid": task_id, "aid": actor_id, "role": role, "by": principal.actor_id},
        )
    except Exception as exc:  # noqa: BLE001
        raise CubeError("INVALID_TRANSITION", f"指派 {role} 失败：该角色已有有效持有者") from exc
    audit(conn, principal, "assign", task_id, {"actor_id": actor_id, "role": role})

    # 收件箱：指派完毕要真的通知到人。
    # 原来只写审计，被指派的人什么也收不到——界面上点完以为通知了，
    # 实际靠人肉吼一嗓子。执行人和审核人都走这一条，靠 role 区分文案。
    from . import inbox as _inbox_assign
    _inbox_assign.emit_task_assigned(
        conn, principal, task=task, recipient_actor_id=actor_id,
        project_id=project_id, role=role,
    )
    return {
        "task_id": task_id, "actor_id": actor_id, "role": role,
        "replaced": prev,
    }


def handover(conn: Any, principal: Principal, task_id: str, to_actor: str) -> dict:
    """交接后旧执行权立即失效。

    只有当前有效主负责人（或管理员）能交接，避免同组织任意成员
    把他人的任务执行权抢走。
    """
    task = _load_task(conn, task_id)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)

    # 撤权后原执行者不得继续把责任转走（独立复测 #468 第二轮报告 B R1）。
    # 原来只校验「是不是当前有效主负责人」，而那条 task_assignments 责任记录
    # 在撤权之后依然有效——撤权等于没撤。
    project_id = _require_project_access(conn, principal, task_id)
    # A 组：归档项目拒写（交接也是写）。
    assert_project_writable(conn, project_id, "交接任务")

    if not principal.is_admin:
        _require_valid_responsible(conn, principal, task_id)

    if to_actor == principal.actor_id:
        raise CubeError("INVALID_TRANSITION", "交接目标不能是自己")

    # 交接目标必须确属本企业、启用中且具备项目资格
    _require_assignable_actor(conn, task.organization_id, to_actor, project_id)

    conn.execute(
        text("UPDATE task_assignments SET revoked_at = now() WHERE task_id = :t AND role = 'responsible' AND revoked_at IS NULL"),
        {"t": task_id},
    )
    conn.execute(
        text(
            "INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
            "VALUES (:tid, :aid, 'responsible', :by)"
        ),
        {"tid": task_id, "aid": to_actor, "by": principal.actor_id},
    )
    # 收件箱：任务交接给我 → 发给新责任人。同事务。
    from . import inbox as _inbox4
    _inbox4.emit_task_handover(
        conn, principal, task=task, to_actor=to_actor,
        project_id=project_id,
    )
    audit(conn, principal, "handover", task_id, {"from": principal.actor_id, "to": to_actor})
    return {"task_id": task_id, "new_responsible": to_actor}


_RELATION_LABELS = {
    "responsible": "我是执行人",
    "reviewer": "我是审核人",
    "named_executor": "任务点名给我",
    "observer": "我只是观察者",
}



_NEXT_ACTION_BY_STATUS = {
    "ready": ("claim", "先领取任务，再勾检查项、记进展、提交成果"),
    "in_progress": ("work", "按 checklist 逐条执行并勾选，全部勾完后提交成果"),
    "review": ("wait_review", "已提交，等独立审核；审核退回后会回到 ready"),
    "accepted": ("done", "已验收完成，无需再动"),
    "cancelled": ("done", "任务已取消，无需动手"),
}


def _next_action(conn: Any, principal: Principal, task: Any, relation: dict) -> dict:
    """这条任务「我下一步该做什么」——一句人话，直接给动作和入口。

    为什么必须由服务端给：状态机里有 ready/in_progress/review/accepted 五个态，
    每个态能做什么、不能做什么都不一样。让客户端或执行方自己从状态名推断，
    就会出现「试几次才发现要先领取」——本卡要修的就是这个。

    返回 {code, hint}：code 是给程序判断的稳定值，hint 是给人看的一句话。
    """
    code, hint = _NEXT_ACTION_BY_STATUS.get(task.status, ("unknown", "状态未知，请读任务详情"))
    can_claim = relation.get("can_claim") or False
    if task.status == domain.READY and not can_claim:
        # 能领和被拦是两回事：被拦时要照抄具体原因，不能还是那句「先领取」。
        code = "cannot_claim"
        hint = f"现在还不能领取：{relation.get('claim_reason') or '不满足领取条件'}"
    elif task.status == domain.REVIEW:
        if relation.get("relation") == "reviewer":
            hint = "成果已提交，等我审核：先读成果正文再决定通过或退回"
    return {"code": code, "hint": hint}

def _my_relation(conn: Any, principal: Principal, task: Any) -> dict:
    """这条任务跟「我」是什么关系，以及我能不能领。

    只给状态和分工，Owner 打开一条任务看不出自己该干什么——
    该执行？该审？只能看？这句话必须由服务端判定后给出来，
    不能让客户端自己猜：客户端猜错就会去抢别人手上的活。

    判定口径与 claim_task 完全一致，避免「详情说能领、点了被拒」。
    """
    my = principal.actor_id
    roles = {
        r.actor_id: r.role
        for r in conn.execute(
            text("SELECT role, actor_id FROM task_assignments "
                 "WHERE task_id = :t AND revoked_at IS NULL"),
            {"t": task.task_id},
        ).all()
    }
    my_role = roles.get(my)
    if my_role == "responsible":
        relation = "responsible"
    elif my_role == "reviewer":
        relation = "reviewer"
    elif task.assigned_actor_id == my:
        relation = "named_executor"
    else:
        relation = "observer"

    # 2026-12-26：与清单/收件箱/实际领取共用同一份当前可领取判定（含依赖/必需输入/必需能力及解除条件）。
    blocker = _task_claim_blocker(conn, principal, task)
    can_claim = blocker is None
    if blocker is not None:
        reason = blocker["reason"]
    elif my_role == "responsible":
        reason = "我是当前主负责人，返工后可以直接继续推进"
    elif task.assigned_actor_id == my:
        reason = "任务已点名给我，可以直接领"
    else:
        reason = "归属我当前承担的工位，可以直接领"
    return {
        "relation": relation,
        "relation_label": _RELATION_LABELS[relation],
        "can_claim": can_claim,
        "claim_reason": reason,
        "claim_blocker": blocker,
        "can_submit": my_role == "responsible" and task.status == domain.IN_PROGRESS,
        "can_review": my_role == "reviewer" and task.status == domain.REVIEW,
    }


def _evidence_filename(storage_path: str | None) -> str | None:
    """成果原件的**文件名**（纯文本）。

    storage_path 形如 "<evidence_id>/<文件名>"，最后一段就是真实文件名。
    只取名：不返回目录结构，也不返回正文——原件另走受控下载接口。
    """
    if not storage_path:
        return None
    name = storage_path.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return name or None


def _active_responsible(conn: Any, task_id: str) -> str | None:
    """这条任务现在**已经有主负责人**（已被某人领走）时，那个人是谁。

    为什么要拿到「是谁」而不只是「有没有」：负责人**就是我**时，
    返工后继续推进是合法的（`claim_task` 的续做分支）；
    负责人**是别人**时，这条活已经不在可领范围内。
    """
    row = conn.execute(
        text("SELECT actor_id FROM task_assignments WHERE task_id = :t AND role = 'responsible' "
             "AND revoked_at IS NULL LIMIT 1"),
        {"t": task_id},
    ).one_or_none()
    return row[0] if row is not None else None


def _task_claim_blocker(conn: Any, principal: Principal, task: Any) -> dict | None:
    """清单、收件箱、详情与实际领取共用的当前可领取判定（None=可领；否则返回阻塞原因与解除条件）。

    只读、无副作用；claim_task 在写任务前调用同一函数，写入时仍持任务行锁实时复核。
    """
    if task.status == domain.ACCEPTED:
        return {"code": "INVALID_TRANSITION", "reason": "任务已验收完成，不能再领", "action": "none"}
    if task.status == domain.CANCELLED:
        return {"code": "INVALID_TRANSITION", "reason": "任务已取消，不能再领", "action": "none"}
    if task.status == domain.REVIEW:
        return {"code": "INVALID_TRANSITION", "reason": "任务在审核中，不能重新领取", "action": "wait_review"}
    project_id = _project_id_of_task(conn, task)
    archived = conn.execute(text("SELECT archived_at FROM projects WHERE project_id=:p"),
                            {"p": project_id}).one_or_none()
    if archived is not None and archived.archived_at is not None:
        return {"code": "INVALID_TRANSITION", "reason": "项目已归档，不能领取任务；请先恢复项目",
                "action": "ask_project_manager"}
    my = principal.actor_id
    responsible = _active_responsible(conn, task.task_id)
    if responsible is not None and responsible != my:
        name = conn.execute(text("SELECT name FROM actors WHERE actor_id=:a"), {"a": responsible}).scalar()
        return {"code": "INVALID_TRANSITION", "reason": f"这条活已被 {name or responsible} 领走，我不能再领",
                "blocked_by_actor_id": responsible, "action": "ask_responsible"}
    if responsible is None:
        if task.assigned_actor_id and task.assigned_actor_id != my:
            name = conn.execute(text("SELECT name FROM actors WHERE actor_id=:a"),
                                {"a": task.assigned_actor_id}).scalar()
            return {"code": "FORBIDDEN",
                    "reason": f"任务已点名给 {name or task.assigned_actor_id}，我不能领",
                    "blocked_by_actor_id": task.assigned_actor_id, "action": "wait_named_executor"}
        if not task.assigned_actor_id and not _can_see_task_by_workstation(conn, principal, task):
            return {"code": "FORBIDDEN", "reason": "这条任务不属于我当前承担的工位",
                    "action": "ask_project_manager"}
    # 以下准备条件对首次领取、返工续做、原负责人恢复都生效（与 claim_task 实测一致）。
    unmet = _unmet_task_dependencies(conn, task.task_id)
    if unmet:
        listed = "；".join(f"{u['title']}（{u['status']}）" for u in unmet)
        return {
            "code": "TASK_DEPENDENCY_UNMET",
            "reason": f"前置任务尚未验收通过：{listed}。等这些前置独立验收通过后才能领取；可先提问，或先做互不依赖的其他任务。",
            "blocking_tasks": unmet,
            "unblock": {"who": "前置任务的当前负责人与独立审核人",
                        "condition": "前置任务被独立审核通过并变为 accepted",
                        "action": "ask_task_question"},
            "action": "ask_task_question",
        }
    rgaps = _planning.required_resource_input_gaps(getattr(task, "inputs", None) or [])
    if rgaps:
        listed = "；".join(g["reason"] for g in rgaps)
        return {
            "code": "TASK_INPUT_UNVERIFIED",
            "reason": f"任务「{task.title}」的必需输入还没写清，不能假装可执行：{listed}。请先在任务上提问，或请负责人补充资料（source 资料来源 / locator 准确入口 / version 版本 / status 现状与接续）。",
            "blocking_inputs": rgaps,
            "unblock": {"who": "任务负责人/派活人", "condition": "补齐必需输入并重新发布/变更",
                        "action": "ask_task_question"},
            "action": "ask_task_question",
        }
    readiness = _caps.task_capability_readiness(
        conn, principal, task.task_id, task.requirements_version,
        inputs=getattr(task, "inputs", None) or [], include_body=False)
    bad = [e for e in readiness if e.get("required") and not e.get("available")]
    if bad:
        listed = "；".join(
            f"{e.get('stable_key')}《{e.get('title') or ''}》：{e.get('reason') or e.get('status')}"
            for e in bad)
        return {
            "code": "CAPABILITY_UNAVAILABLE",
            "reason": f"必要能力当前不可用，不能领取：{listed}。请先请管理员恢复启用/授权，或在任务上提问、申请变更。",
            "blocking_capabilities": bad,
            "unblock": {"who": "公司管理员或任务负责人", "condition": "恢复能力启用与授权可读，或经变更调整绑定",
                        "action": "ask_task_question"},
            "action": "ask_task_question",
        }
    return None


def _can_claim_task_now(conn: Any, principal: Principal, task: Any,
                         project_id: str) -> bool:
    """这条任务**此刻**是否真的可以被我领取 —— 与 `claim_task` **同一套**资格口径（只读版）。

    复用点：状态（accepted / cancelled / review 都不可领）、点名（点了别人就不行）、
    工位（未点名必须归属我当前承担的工位）、**当前责任**（已被别人领走就不再可领）、
    归档（归档项目拒写，领不了）。成员资格由外层 `get_task` 先判。

    为什么单独抽出来：读权限必须与「能不能领」用**同一份**判定，
    否则会出现「详情说能领、点了被拒」或反过来。
    总控 2026-11-16 #6908969742：零分工员工**不得因为持工位**就读
    已由别人领取或已完成的任务——上一版只判工位 ID，把这条漏了。
    """
    if task.status in (domain.ACCEPTED, domain.CANCELLED, domain.REVIEW):
        return False
    archived = conn.execute(
        text("SELECT archived_at FROM projects WHERE project_id = :p"), {"p": project_id}
    ).one_or_none()
    if archived is not None and archived.archived_at is not None:
        return False
    responsible = _active_responsible(conn, task.task_id)
    if responsible is not None:
        # 已被某人领走：只有那本人（返工续做）此刻还能领。
        return responsible == principal.actor_id
    if task.assigned_actor_id:
        # 点名任务是合法分工，点名不要求工位。
        return task.assigned_actor_id == principal.actor_id
    return _can_see_task_by_workstation(conn, principal, task)


def _can_read_task_detail(conn: Any, principal: Principal, task: Any, project_id: str) -> bool:
    """读任务详情的资格（2026-11-16 权限边界收口；总控 #6908969742 纠正佳姐反例）。

    背景：项目层已经是「**有分工才看得到项目**」，但 `get_task` 仍只判成员资格，
    于是**列表藏住了，知道 task_id 仍能直读到目标、背景、要求、输入、成果摘要**。

    口径（按顺序，命中即返回可读）：
    1. **项目有权可见者**（项目负责人 / 管理员，或在这个项目里**真的有分工**）
       → 保留项目内整体任务的合法查看（Owner 已定规则 + 原 PC-03 统一口径）；
    2. **真实历史本人参与 / 有效授权**：这条任务上有我的有效分工，或我提交过它的成果
       → 原规则保留，不因收紧而失效；
    3. **项目不可见的零分工员工**：只对**当前真正合法可领取**的任务放行
       （复用 claim 资格：点名 / 工位 / 状态 / 当前责任 / 归档）。

    其余 → 拒绝（403）。**写路径（领活/提交/审核/派工）不受影响**。
    """
    # ① 项目有权可见者：项目层与任务层用同一份可见性口径，不再各写一套。
    if can_view_project(conn, principal.actor_id, project_id):
        return True
    # ② 真实历史本人参与 / 有效授权：原规则保留。
    if conn.execute(
        text("SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
             "AND revoked_at IS NULL LIMIT 1"),
        {"t": task.task_id, "a": principal.actor_id},
    ).one_or_none() is not None:
        return True
    if conn.execute(
        text("SELECT 1 FROM submissions WHERE task_id = :t AND submitted_by = :a LIMIT 1"),
        {"t": task.task_id, "a": principal.actor_id},
    ).one_or_none() is not None:
        return True
    # ③ 项目不可见的零分工员工：只放行「当前真正可领」的任务。
    return _can_claim_task_now(conn, principal, task, project_id)

def get_task(conn: Any, principal: Principal, task_id: str,
             basis_requirements_version: int | None = None) -> dict:
    task = _load_task(conn, task_id)
    require_org(conn, principal, task.organization_id)
    project_id = _project_id_of_task(conn, task)
    if not is_project_member(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员")
    # 读可见性收口（2026-11-16，总控边界项）：项目层的「有分工才看得到项目」
    # 只挡住了**列表**；这里若仍只判成员资格，知道 task_id 就能直接读到
    # 目标、背景、要求、输入与成果摘要——零分工的成员照样能绕过 Owner 的规则。
    # 任务层按「与这条任务有真实关系，或我合法可领它」判定，
    # 工位待领任务仍然可读可领（收紧了功能就整体关掉了）。
    if not _can_read_task_detail(conn, principal, task, project_id):
        raise CubeError("FORBIDDEN", "你与这条任务没有分工，也不是它的合法领取人")
    sub = conn.execute(
        text(
            """
            SELECT s.submission_id, s.summary, s.submitted_by,
                   a.name AS submitted_by_name, s.evidence_id,
                   s.evidence_hash, s.evidence_version, s.created_at,
                   s.requirements_version, s.outcome,
                   e.byte_size AS evidence_size, e.storage_path AS evidence_path,
                   r.review_id, r.decision, r.review_mode, r.reason,
                   COALESCE(r.quoted, '[]') AS quoted
            FROM submissions s
            JOIN evidence_objects e ON e.evidence_id = s.evidence_id
            LEFT JOIN actors a ON a.actor_id = s.submitted_by
            LEFT JOIN reviews r ON r.submission_id = s.submission_id
            WHERE s.task_id = :t
            ORDER BY s.created_at DESC, r.created_at DESC
            LIMIT 1
            """
        ),
        {"t": task_id},
    ).one_or_none()
    out = {"task_id": task.task_id, "status": task.status, "version": task.version,
           "requirements_version": task.requirements_version,
           "milestone_id": task.milestone_id, "title": task.title,
           "updated_at": task.updated_at.isoformat() if task.updated_at else None,
           "created_at": task.created_at.isoformat() if task.created_at else None,
           # ── 三个时间（2026-12-01，Owner 定）──
           # 字段名固定成这三个，界面与 AI 都照这套读，不要各起别名。
           "started_at": task.started_at.isoformat() if task.started_at else None,
           "planned_end_date": (task.planned_end_date.isoformat()
                                if task.planned_end_date else None),
           "actual_end_at": (task.actual_end_at.isoformat()
                             if task.actual_end_at else None)}
    # 超期 / 延期判定：**列表与详情共用这一份**，不各写一套（口径不一致比没有更糟）。
    out.update(task_time_flags(task))
    # 被退回过几次：详情页据此说明「返工要按审核记录里的意见改」。
    out["rework_count"] = conn.execute(
        text("SELECT count(*) FROM reviews r "
             "JOIN submissions s2 ON s2.submission_id = r.submission_id "
             "WHERE s2.task_id = :t AND r.decision = 'reject'"),
        {"t": task_id},
    ).scalar() or 0

    # ── AI 接单必须拿到的结构化执行信息 ──
    out["objective"] = task.objective
    out["context"] = task.context
    out["requirements"] = task.requirements or []
    out["inputs"] = _caps.task_inputs(
        conn, principal, task_id, task.inputs or [], task.requirements_version,
    )
    # 2026-12-25：任务级绑定能力（只读实际可用状态）与工位公共能力分开给，不能把工位能力当任务已装配。
    out["capability_readiness"] = _caps.task_capability_readiness(
        conn, principal, task_id, task.requirements_version,
        inputs=task.inputs or [], include_body=False)
    out["capabilities"] = out["capability_readiness"]
    out["workstation_capabilities"] = (
        _workstation_capabilities(conn, principal, task.workstation_id)
        if task.workstation_id else [])
    # 前置依赖实际值（不只给列表页标记）：执行者读任务就知道被哪几条卡住、做完会解锁谁。
    dep_tasks = conn.execute(text(
        "SELECT t.task_id, t.title, t.status FROM task_dependencies d "
        "JOIN tasks t ON t.task_id = d.depends_on WHERE d.task_id=:t ORDER BY t.position, t.title"
    ), {"t": task_id}).all()
    out["dependency_task_ids"] = [d.task_id for d in dep_tasks]
    out["dependencies"] = [{"task_id": d.task_id, "title": d.title, "status": d.status} for d in dep_tasks]
    out["blocked_by_dependencies"] = [
        {"task_id": d.task_id, "title": d.title, "status": d.status}
        for d in dep_tasks if d.status != domain.ACCEPTED]
    unlocks_rows = conn.execute(text(
        "SELECT t.task_id, t.title, t.status FROM task_dependencies d "
        "JOIN tasks t ON t.task_id = d.task_id WHERE d.depends_on=:t ORDER BY t.position, t.title"
    ), {"t": task_id}).all()
    out["unlocks"] = [{"task_id": d.task_id, "title": d.title, "status": d.status} for d in unlocks_rows]
    out["acceptance"] = task.acceptance or []
    out["goal_type"] = getattr(task, "goal_type", None)
    if basis_requirements_version is not None:
        if not 1 <= basis_requirements_version <= task.requirements_version:
            raise CubeError("INVALID_ARGUMENT", "所选任务依据版本超出历史范围")
        out["basis_requirements_version"] = basis_requirements_version
        out["capability_uses"] = _caps.task_capability_uses(
            conn, principal, task_id, basis_requirements_version,
        )
    out["workstation"] = workstation_of_task(conn, task)

    checklist = conn.execute(
        text("SELECT checklist_id, body, details, done, position FROM checklist_items "
             "WHERE task_id = :t ORDER BY position"),
        {"t": task_id},
    ).all()
    # checklist_id 必须给：没有它，前端勾选时没有可写的编号。
    # details 为 null = 这条检查项没有补充说明（历史项就是这样），
    # 界面按「暂无补充说明」显示，不要替它编内容。
    out["checklist"] = [
        {"checklist_id": c.checklist_id, "body": c.body, "details": c.details,
         "done": c.done, "position": c.position}
        for c in checklist
    ]
    # 前置依赖回读：每条检查项带上 depends_on（前置 checklist_id 列表）。
    dep_rows = conn.execute(
        text("SELECT d.checklist_id, d.depends_on FROM checklist_dependencies d "
             "JOIN checklist_items c ON c.checklist_id = d.checklist_id "
             "WHERE c.task_id = :t"), {"t": task_id},
    ).all()
    dep_map: dict[str, list[str]] = {}
    for d in dep_rows:
        dep_map.setdefault(d.checklist_id, []).append(d.depends_on)
    for c in out["checklist"]:
        c["depends_on"] = dep_map.get(c["checklist_id"], [])

    # 谁在做、谁是审核人 —— 让 Owner 看得出分工是否合理。
    # 同时给出**显示名**：编号是给机器看的，人名才是给人看的；
    # 编号保留在 responsible/reviewer 里，界面应显示 *_name，把编号收进辅助信息。
    who = conn.execute(
        text(
            """
            SELECT ta.role, ta.actor_id, a.name AS actor_name,
                   a.avatar_evidence_id AS actor_avatar
            FROM task_assignments ta
            LEFT JOIN actors a ON a.actor_id = ta.actor_id
            WHERE ta.task_id = :t AND ta.revoked_at IS NULL
            """
        ),
        {"t": task_id},
    ).all()
    out["responsible"] = next((r.actor_id for r in who if r.role == "responsible"), None)
    out["responsible_name"] = next((r.actor_name for r in who if r.role == "responsible"), None)
    out["responsible_actor_id"] = out["responsible"]
    # 有没有上传过头像（2026-11-28）：前端据此决定画图还是画首字+色号。
    out["responsible_has_avatar"] = bool(
        next((r.actor_avatar for r in who if r.role == "responsible"), None))
    # 点名（只归他领）也要给出：还没人领取时，界面不能只说「没人接」。
    out["assigned_actor_id"] = task.assigned_actor_id
    # 顺序：0 = 可以最早开工；越大越靠后；同值可并行。
    out["position"] = float(task.position) if task.position is not None else 0.0
    out["assigned_actor_name"] = (
        conn.execute(text("SELECT name FROM actors WHERE actor_id = :a"),
                    {"a": task.assigned_actor_id}).scalar()
        if task.assigned_actor_id else None
    )
    out["reviewer"] = next((r.actor_id for r in who if r.role == "reviewer"), None)
    out["reviewer_name"] = next((r.actor_name for r in who if r.role == "reviewer"), None)
    out["reviewer_actor_id"] = out["reviewer"]
    out["reviewer_has_avatar"] = bool(
        next((r.actor_avatar for r in who if r.role == "reviewer"), None))

    # 我跟这条任务是什么关系、我能不能领（R5）。
    # 少了这段，Owner 打开一条任务只能靠猜自己该干什么。
    out["my_relation"] = _my_relation(conn, principal, task)
    # 下一步该做什么：状态 + 分工一起判，直接给动作与入口。
    # 少这句，执行方看到一个状态名根本不知道该点哪里。
    out["next_action"] = _next_action(conn, principal, task, out["my_relation"])
    out["claim_blocker"] = out["my_relation"].get("claim_blocker")

    # 最新进展正文：让 Owner 看到「做到哪一步」，而不是一串状态
    progress = conn.execute(
        text(
            """
            SELECT pn.actor_id, a.name AS actor_name, pn.note, pn.created_at
            FROM task_progress_notes pn
            LEFT JOIN actors a ON a.actor_id = pn.actor_id
            WHERE pn.task_id = :t
            ORDER BY pn.created_at DESC LIMIT 5
            """
        ),
        {"t": task_id},
    ).all()
    out["progress"] = [
        {"by": p.actor_id, "by_name": p.actor_name, "note": p.note,
         "at": p.created_at.isoformat()} for p in progress
    ]

    # 成果正文 + 审核结论（原件另走受控下载接口，不在这里塞裸链接）
    # 提问与答复。question_id 必须返回——否则前端拿到问题却没法调答复接口；
    # answered_by 也必须返回，老板要知道是谁给的正式依据。
    questions = conn.execute(
        text("SELECT q.question_id, q.question, q.answer, q.status, q.asked_by, "
             "       q.answered_by, q.answered_at, q.kind, q.parent_question_id, "
             "       q.withdraw_reason, "
             "       aq.name AS asked_by_name, an.name AS answered_by_name "
             "FROM task_questions q "
             "LEFT JOIN actors aq ON aq.actor_id = q.asked_by "
             "LEFT JOIN actors an ON an.actor_id = q.answered_by "
             "WHERE q.task_id = :t ORDER BY q.created_at"),
        {"t": task_id},
    ).all()
    # 追加答复挂回它补充的那条提问下面（Owner 2026-11-11 批准：补充**不覆盖**原答复）。
    # 原答复一个字不动，执行者看到的是「原始依据 + 依次追加的补充」。
    additions = {}
    for q in questions:
        if q.kind == "addition" and q.parent_question_id:
            additions.setdefault(q.parent_question_id, []).append(q)
    out["questions"] = [
        {
            "question_id": q.question_id,
            "question": q.question,
            "answer": q.answer,
            "status": q.status,
            "asked_by": q.asked_by,
            "asked_by_name": q.asked_by_name,
            "answered_by": q.answered_by,
            "answered_by_name": q.answered_by_name,
            "answered_at": q.answered_at.isoformat() if q.answered_at else None,
            # 撤回原因（2026-11-27 加）：撤回必须写原因，这里给出来，
            # 让人看到是「问题问错了作废」还是「没人理所以撤掉」。
            "withdraw_reason": q.withdraw_reason,
            "additional_answers": [
                {"addition_id": a.question_id, "answer": a.answer,
                 "answered_by": a.answered_by,
                 "answered_by_name": a.answered_by_name,
                 "answered_at": a.answered_at.isoformat() if a.answered_at else None}
                for a in additions.get(q.question_id, [])
            ],
        }
        for q in questions if q.kind != "addition"
    ]

    # 全部提交与审核历史。老板要能看到「退了几回才过」，不能只看到最终一版。
    # submissions / reviews 是只读不可变表，这里按时间正序返回完整轨迹。
    history = conn.execute(
        text(
            """
            SELECT s.submission_id, s.summary, s.submitted_by,
                   a.name AS submitted_by_name, s.evidence_id,
                   s.evidence_hash, s.evidence_version, s.requirements_version, s.outcome,
                   o.byte_size AS evidence_size, o.storage_path AS evidence_path,
                   s.created_at,
                   r.review_id, r.decision, r.review_mode, r.reason,
                   r.reviewer_actor_id, COALESCE(r.quoted, '[]') AS quoted
            FROM submissions s
            JOIN evidence_objects o ON o.evidence_id = s.evidence_id
            LEFT JOIN actors a ON a.actor_id = s.submitted_by
            LEFT JOIN reviews r ON r.submission_id = s.submission_id
            WHERE s.task_id = :t
            ORDER BY s.created_at ASC
            """
        ),
        {"t": task_id},
    ).all()
    # 每一版各自带引用：同一任务返工三次、交三版，每版用了什么可以不同。
    # 只在最新一版上给，就看不到「这一版把上一版依据的知识换掉了」这件事。
    _hist_refs: dict[str, list[dict[str, Any]]] = {
        h.submission_id: submission_knowledge_refs(conn, principal, h.submission_id)
        for h in history
    }
    out["submissions"] = [
        {
            "submission_id": h.submission_id,
            "summary": h.summary,
            "submitted_by": h.submitted_by,
            "submitted_by_name": h.submitted_by_name,
            "evidence_id": h.evidence_id,
            "evidence_hash": h.evidence_hash,
            "evidence_version": h.evidence_version,
            "evidence_size": h.evidence_size,
            # 这一版原件的真实文件名（只取名，不给路径、不给正文）
            "evidence_filename": _evidence_filename(h.evidence_path),
            "created_at": h.created_at.isoformat() if h.created_at else None,
            "review_id": h.review_id,
            "decision": h.decision,
            "review_mode": h.review_mode,
            "reason": h.reason,
            "reviewer_actor_id": h.reviewer_actor_id,
            # 审核人点名了成果里的哪些句子。返工的一方（人或 AI）靠它定位，
            # 不用再全文 grep 猜是哪几处。
            "quoted": h.quoted,
            "knowledge_refs": _hist_refs.get(h.submission_id, []),
            "capability_use_records": _caps.submission_capability_records(
                conn, principal, h.submission_id),
        }
        for h in history
    ]

    # 审核记录独立成一份，按时间倒序。界面按这里渲染，
    # **不按任务状态自动给每条验收标准打勾**——验收结论只来自真实审核记录。
    review_rows = conn.execute(
        text(
            """
            SELECT r.review_id, r.decision, r.reviewer_actor_id,
                   a.name AS reviewer_name, r.created_at, r.reason,
                   r.review_mode, r.submission_id
            FROM reviews r
            JOIN submissions s ON s.submission_id = r.submission_id
            LEFT JOIN actors a ON a.actor_id = r.reviewer_actor_id
            WHERE s.task_id = :t
            ORDER BY r.created_at DESC
            """
        ),
        {"t": task_id},
    ).all()
    out["reviews"] = [
        {
            "review_id": r.review_id,
            "decision": r.decision,
            "reviewer_actor_id": r.reviewer_actor_id,
            "reviewer_name": r.reviewer_name,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            # 完整原文，不截断：短意见直接显示，长文由界面展开
            "reason": r.reason,
            "review_mode": r.review_mode,
            "submission_id": r.submission_id,
        }
        for r in review_rows
    ]

    # 引用列表跟着成果一起返回：审核人读成果时，引用就在旁边，
    # 不用再跳一次接口去查「这份交付用了什么」。
    _latest_krefs = (submission_knowledge_refs(conn, principal, sub.submission_id)
                     if sub is not None else [])

    if sub is not None:
        out["latest_submission"] = {
            "submission_id": sub.submission_id,
            "summary": sub.summary,
            "submitted_by": sub.submitted_by,
            # 姓名给人看，编号给程序用。界面应显示 submitted_by_name。
            "submitted_by_name": sub.submitted_by_name,
            "evidence_id": sub.evidence_id,
            "evidence_hash": sub.evidence_hash,
            "evidence_version": sub.evidence_version,
            "evidence_size": sub.evidence_size,
            # 成果标题取真实文件名（只取名，不返回正文）
            "evidence_filename": _evidence_filename(sub.evidence_path),
            "created_at": sub.created_at.isoformat() if sub.created_at else None,
            "review_id": sub.review_id,
            "decision": sub.decision,
            "review_mode": sub.review_mode,
            "reason": sub.reason,
            # 第一次退回时返工的一方最需要它，所以 latest 也要带
            "quoted": sub.quoted,
            "knowledge_refs": _latest_krefs,
            "outcome": sub.outcome,
            "capability_use_records": _caps.submission_capability_records(
                conn, principal, sub.submission_id),
        }
    # 项目日志（最近 5 条）：读任务时**自动带出来**。
    # 为什么不让人自己去调一个日志接口：
    #   要保证「AI 会去看」，唯一靠得住的办法是让它必然看到 ——
    #   读任务时日志就在返回里，不用专门去翻。专门去翻一定有人不翻。
    out["project_logs"] = _plog.for_task(conn, project_id, limit=5)
    return out


def list_my_tasks(conn: Any, principal: Principal,
                  include_archived: bool = False) -> dict:
    """按当前身份列出可见任务。只返回真实状态，不补 AI 自报百分比。

    负责人、工位、项目一并返回：只给标题和状态的话，
    老板扫一遍这个列表判断不了「谁在做、这活是什么事」，还得逐条点进去。

    **归档项目的任务不进默认列表**（2026-10-31 展示一致性修复）：
    项目归档 = 这件事不再作为「在办的项目」，它的任务混进默认待办，
    会让人以为还有活没干完。口径与 `list_projects` **完全一致**：
    默认 `include_archived=False` 排除；显式传 `include_archived=True`
    才带上，并且**每条都标明 `project_archived` 及归档时间/原因**——
    **历史记录一条不删，仍然可查，只是不再冒充「当前在办」。**
    """
    rows = conn.execute(
        text(
            f"""
            SELECT t.task_id, t.title, t.status, t.milestone_id,
                   -- 时间字段（2026-11-27 补）：列表要显示「更新 11/26」或「创建 11/25」，
                   -- 原来只查了详情没查列表，前端拿不到就只能不显示。
                   -- 库里本来就有这两列，纯透传，不加字段、不改表。
                   t.created_at, t.updated_at,
                   -- 三个任务时间（2026-12-01）：列表要显示预计结束与超期标记。
                   -- 必须在这里选出来：前端被明确要求「不许自己算超期」，
                   -- 而超期判定要读 planned_end_date / actual_end_at / status，
                   -- 列表不查这几列，前端就成了无米之炊（实测 190 条列表一条都没有）。
                   t.started_at, t.planned_end_date, t.actual_end_at,
                   p.project_id, p.name AS project_name,
                   p.archived_at AS project_archived_at,
                   p.archived_reason AS project_archived_reason,
                   w.name AS workstation_name,
                   t.assigned_actor_id,
                   (SELECT a.name FROM actors a
                     WHERE a.actor_id = t.assigned_actor_id) AS assigned_actor_name,
                   (SELECT ta.actor_id FROM task_assignments ta
                     WHERE ta.task_id = t.task_id AND ta.role = 'responsible'
                       AND ta.revoked_at IS NULL LIMIT 1) AS responsible,
                   (SELECT a.name FROM task_assignments ta
                      JOIN actors a ON a.actor_id = ta.actor_id
                     WHERE ta.task_id = t.task_id AND ta.role = 'responsible'
                       AND ta.revoked_at IS NULL LIMIT 1) AS responsible_name,
                       (SELECT a.avatar_evidence_id FROM task_assignments ta
                         JOIN actors a ON a.actor_id = ta.actor_id
                        WHERE ta.task_id = t.task_id AND ta.role = 'responsible'
                          AND ta.revoked_at IS NULL LIMIT 1) AS responsible_avatar,
                   (SELECT ta.actor_id FROM task_assignments ta
                     WHERE ta.task_id = t.task_id AND ta.role = 'reviewer'
                       AND ta.revoked_at IS NULL LIMIT 1) AS reviewer,
                   (SELECT a.name FROM task_assignments ta
                      JOIN actors a ON a.actor_id = ta.actor_id
                     WHERE ta.task_id = t.task_id AND ta.role = 'reviewer'
                       AND ta.revoked_at IS NULL LIMIT 1) AS reviewer_name,
                       (SELECT a.avatar_evidence_id FROM task_assignments ta
                         JOIN actors a ON a.actor_id = ta.actor_id
                        WHERE ta.task_id = t.task_id AND ta.role = 'reviewer'
                          AND ta.revoked_at IS NULL LIMIT 1) AS reviewer_avatar,
                   {_am_reviewer_sql()} AS am_reviewer,
                   (SELECT s.submitted_by FROM submissions s
                     WHERE s.task_id = t.task_id ORDER BY s.created_at DESC LIMIT 1) AS submitted_by,
                   (SELECT a.name FROM submissions s
                      JOIN actors a ON a.actor_id = s.submitted_by
                     WHERE s.task_id = t.task_id ORDER BY s.created_at DESC LIMIT 1) AS submitted_by_name,
                   (SELECT count(*) FROM submissions s
                     WHERE s.task_id = t.task_id
                       AND NOT EXISTS (SELECT 1 FROM reviews r
                                        WHERE r.submission_id = s.submission_id)) AS unreviewed_count,
                   (SELECT count(*) FROM reviews r
                     JOIN submissions s2 ON s2.submission_id = r.submission_id
                     WHERE s2.task_id = t.task_id AND r.decision = 'reject') AS rework_count,
                   (SELECT string_agg(dt.title, '；' ORDER BY dt.title)
                      FROM task_dependencies dd
                      JOIN tasks dt ON dt.task_id = dd.depends_on
                     WHERE dd.task_id = t.task_id AND dt.status <> :accepted) AS unmet_deps
            FROM tasks t
            JOIN milestones m ON m.milestone_id = t.milestone_id
            JOIN projects p ON p.project_id = m.project_id
            JOIN project_memberships pm ON pm.project_id = m.project_id
            LEFT JOIN workstations w ON w.workstation_id = t.workstation_id AND w.active = TRUE
            WHERE t.organization_id = :oid AND pm.actor_id = :aid AND pm.revoked_at IS NULL
              AND (CAST(:include_archived AS boolean) OR p.archived_at IS NULL)
              -- 「有分工才看得到项目」（2026-11-16 佳姐可见性核查后修正）：
              -- 与 list_projects 同一口径——零分工的成员不再看到别人项目的任务。
              AND (
                    pm.role IN ('owner', 'manager')
                    OR EXISTS (
                        SELECT 1
                        FROM task_assignments ta
                        JOIN tasks t2 ON t2.task_id = ta.task_id
                        JOIN milestones m2 ON m2.milestone_id = t2.milestone_id
                        WHERE m2.project_id = m.project_id AND ta.actor_id = :aid
                          AND ta.revoked_at IS NULL
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM tasks t3
                        JOIN milestones m3 ON m3.milestone_id = t3.milestone_id
                        WHERE m3.project_id = p.project_id AND t3.assigned_actor_id = :aid
                    )
              )
            ORDER BY t.created_at DESC
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id,
         "include_archived": bool(include_archived), "accepted": domain.ACCEPTED},
    ).all()
    me = principal.actor_id
    out = []
    for r in rows:
        # 「能看」不等于「轮到我做」。把本人在这条任务上的真实关系分出来：
        # 我执行 / 我审核 / 我交的等别人审 / 只是可见。界面按这个分类，
        # 文案才对得上责任，不会把别人的活说成「轮到你」。
        is_responsible = bool(r.responsible) and r.responsible == me
        # 「我是不是审核人」按**本人有效关系**判（后端唯一口径），不拿任意一个 reviewer 去比：
        # 同一任务有两名合法审核人时，两个人的「我审核」都要成立。
        is_reviewer = bool(r.am_reviewer)
        is_submitter = bool(r.submitted_by) and r.submitted_by == me
        if is_responsible:
            relation = "responsible"
        elif is_reviewer:
            relation = "reviewer"
        elif is_submitter:
            relation = "submitter"
        else:
            relation = "visible"
        out.append({
            "task_id": r.task_id, "title": r.title, "status": r.status,
            "milestone_id": r.milestone_id, "project_id": r.project_id,
            "project_name": r.project_name, "workstation_name": r.workstation_name,
            # 编号保留给程序，显示名给人看。
            "responsible": r.responsible, "responsible_actor_id": r.responsible,
            "responsible_name": r.responsible_name,
            # 有没有上传过头像（2026-11-28）：前端据此决定画图还是画首字+色号，
            # 免得名单里每个人都白拉一次 404。
            "responsible_has_avatar": bool(r.responsible_avatar),
            # **点名**与**责任**是两回事：点名=这条只归他领（还没领，责任就还没落到人名下）；
            # 责任=他已经领了。少了这两个字段，看板只能显示「没人接」，Owner 会以为没分配到人。
            "assigned_actor_id": r.assigned_actor_id,
            "assigned_actor_name": r.assigned_actor_name,
            # 被退回过几次：界面据此把 ready 区分为「待领取 / 待开工 / 待返工」。
            "rework_count": r.rework_count,
            "unmet_dependencies": r.unmet_deps or None,
            "blocked_by_dependency": bool(r.unmet_deps),
            "reviewer": r.reviewer, "reviewer_actor_id": r.reviewer,
            "reviewer_name": r.reviewer_name,
            "reviewer_has_avatar": bool(r.reviewer_avatar),
            "submitted_by": r.submitted_by, "submitted_by_name": r.submitted_by_name,
            "relation": relation,
            "is_mine_responsible": is_responsible,
            "is_mine_reviewer": is_reviewer,
            "is_mine_submitter": is_submitter,
            # 我是审核人、而且这条确实有还没审的提交 → 真的轮到我审。
            "waiting_my_review": bool(is_reviewer and (r.unreviewed_count or 0) > 0),
            # 时间：创建与最后更新。列表用它们区分「刚建还没动」和「刚更新过」，
            # 前端拿不到就只剩状态，看不出活是活的还是停着。
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            # ── 三个任务时间 + 超期/延期标记（2026-12-01）──
            # 与 get_task 用**同一份** task_time_flags 判定，前端只显示不判断。
            # 为什么必须复用而不是在这里另写一段：两处各算一遍，早晚算歪，
            # 列表说超期、详情说没超，人只会觉得这功能坏了。
            **{
                "started_at": (r.started_at.isoformat() if r.started_at else None),
                "planned_end_date": (r.planned_end_date.isoformat()
                                     if r.planned_end_date else None),
                "actual_end_at": (r.actual_end_at.isoformat()
                                  if r.actual_end_at else None),
            },
            **task_time_flags(r),
            # **归档状态**：默认列表里不会出现归档项目的任务；
            # 显式 include_archived=true 时带出来，并标明它已归档、何时、为什么。
            "project_archived": r.project_archived_at is not None,
            "project_archived_at": (r.project_archived_at.isoformat()
                                    if r.project_archived_at else None),
            "project_archived_reason": r.project_archived_reason,
        })
    return {"tasks": out, "include_archived": bool(include_archived)}


def cancel_task(conn: Any, principal: Principal, task_id: str, reason: str) -> dict:
    """取消任务。原状态机里 cancelled 已是终态，但没有可用的取消入口。

    授权：**只有有权项目管理者**（项目 owner/manager 或企业管理员）。
    原合同 R3.11 就是这么写的；1.0.3 曾把「当前主负责人」也放进来，
    那等于让执行者自己把活撤掉，合同没授权，本轮按原权限收回。
    原因：必填，且写进审计——取消掉的东西要能说清为什么。
    保留：责任、提交、审核历史与审计全部不动，只改 status。
    不可取消：已验收（accepted）——不允许用取消抹掉完成记录。
    """
    if not (reason or "").strip():
        raise CubeError("INVALID_ARGUMENT", "取消必须写明原因")

    # 行锁：取消与领取/审核竞争同一个终态。
    task = _load_task(conn, task_id, for_update=True)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)

    if task.status == domain.ACCEPTED:
        raise CubeError("INVALID_TRANSITION", "任务已验收完成，不能取消")

    if not domain.can_transition(task.status, domain.CANCELLED):
        raise CubeError("INVALID_TRANSITION", f"任务当前是「{task.status}」，不能取消")

    project_id = _project_id_of_task(conn, task)
    from .auth import is_org_admin, project_role
    is_manager = is_org_admin(principal) or \
        project_role(conn, principal.actor_id, project_id) in ("owner", "manager")
    if not is_manager:
        raise CubeError("FORBIDDEN", "只有项目负责人或管理员能取消这条任务")

    # A 组：归档项目拒写（取消也是写）。
    assert_project_writable(conn, project_id, "取消任务")

    conn.execute(
        text("UPDATE tasks SET status = :s, version = version + 1, updated_at = now() "
             "WHERE task_id = :t"),
        {"s": domain.CANCELLED, "t": task_id},
    )
    # 收件箱：任务被取消 → 通知原责任人。取消是管理动作，但被取消的人必须知道。
    from . import inbox as _inbox_cancel
    _resp_cancel = conn.execute(
        text("SELECT actor_id FROM task_assignments WHERE task_id = :t "
             "AND role = 'responsible' AND revoked_at IS NULL LIMIT 1"),
        {"t": task_id},
    ).scalar()
    _inbox_cancel.emit_task_cancelled(
        conn, principal, task=task, recipient_actor_id=_resp_cancel,
        project_id=project_id, reason=reason,
    )
    audit(conn, principal, "cancel_task", task_id, {"reason": reason})
    _plog.append_system(conn, principal.organization_id, project_id,
                        "status", f"任务取消：{task.title}（{reason}）", principal.actor_id,
                        task_id=task_id)
    # 取消也是一种「这条任务结束了」：如果它是本项目最后一条未收口的任务，
    # 这里就要把收尾任务建出来。原来只在「审核通过」时触发，
    # 于是「验收几条 + 取消几条」走完的项目永远建不出收尾任务，
    # 归档时却要求收口 —— 人既做不了收口，也没有入口建它，项目被永久卡死。
    _kn.ensure_project_closeout_task(conn, task.milestone_id)
    return {"task_id": task_id, "status": domain.CANCELLED, "reason": reason}


def my_worklist(conn: Any, principal: Principal,
                include_archived: bool = False) -> dict:
    """统一「我的待办」——第一入口，不要求先遍历工位。

    返回四组，全部按**登记身份 + 工位关联**汇总，与 claim_task 用同一套判定：
    - claimable      待领：归属我有效工位，且（未点名 或 点名是我）
    - in_progress    我的进行中：我是未撤销的 responsible
    - returned       返工：审核退回给我，任务已回 ready，我仍是 responsible
    - review_pending 待我审核：我是 reviewer，任务在 review 且该提交未被审过

    无关项目、无关工位的任务不会混进来；撤权或工位停用后立即消失。

    **归档项目的任务不进默认待办**（2026-10-31 展示一致性修复）：
    项目已归档 = 这件事不再作为「在办」，它的任务混在待办里
    会让人以为还有活没干完。口径与 `list_projects` **完全一致**：
    默认排除；显式 `include_archived=True` 才带上，并标明归档状态。
    **历史记录一条不删，仍然可查。**
    """
    my_ws = _my_workstation_ids(conn, principal)
    rows = conn.execute(
        text(
            f"""
            SELECT t.task_id, t.title, t.status, t.version, t.milestone_id,
                   t.workstation_id, t.assigned_actor_id, t.inputs, t.requirements_version,
                   t.organization_id,
                   (SELECT a.name FROM actors a
                     WHERE a.actor_id = t.assigned_actor_id) AS assigned_actor_name,
                   w.name AS workstation_name,
                   p.project_id, p.name AS project_name, p.owner_actor_id,
                   p.archived_at AS project_archived_at,
                   p.archived_reason AS project_archived_reason,
                   (SELECT ta.actor_id FROM task_assignments ta
                     WHERE ta.task_id = t.task_id AND ta.role = 'responsible'
                       AND ta.revoked_at IS NULL LIMIT 1) AS responsible,
                   (SELECT a.name FROM task_assignments ta
                      JOIN actors a ON a.actor_id = ta.actor_id
                     WHERE ta.task_id = t.task_id AND ta.role = 'responsible'
                       AND ta.revoked_at IS NULL LIMIT 1) AS responsible_name,
                       (SELECT a.avatar_evidence_id FROM task_assignments ta
                         JOIN actors a ON a.actor_id = ta.actor_id
                        WHERE ta.task_id = t.task_id AND ta.role = 'responsible'
                          AND ta.revoked_at IS NULL LIMIT 1) AS responsible_avatar,
                   (SELECT ta.actor_id FROM task_assignments ta
                     WHERE ta.task_id = t.task_id AND ta.role = 'reviewer'
                       AND ta.revoked_at IS NULL LIMIT 1) AS reviewer,
                   (SELECT a.name FROM task_assignments ta
                      JOIN actors a ON a.actor_id = ta.actor_id
                     WHERE ta.task_id = t.task_id AND ta.role = 'reviewer'
                       AND ta.revoked_at IS NULL LIMIT 1) AS reviewer_name,
                       (SELECT a.avatar_evidence_id FROM task_assignments ta
                         JOIN actors a ON a.actor_id = ta.actor_id
                        WHERE ta.task_id = t.task_id AND ta.role = 'reviewer'
                          AND ta.revoked_at IS NULL LIMIT 1) AS reviewer_avatar,
                   {_am_reviewer_sql()} AS am_reviewer,
                   (SELECT r.decision FROM reviews r
                      JOIN submissions s2 ON s2.submission_id = r.submission_id
                     WHERE s2.task_id = t.task_id ORDER BY r.created_at DESC LIMIT 1) AS last_decision,
                   (SELECT s3.submission_id FROM submissions s3
                     WHERE s3.task_id = t.task_id ORDER BY s3.created_at DESC LIMIT 1) AS latest_submission,
                   (SELECT s4.submitted_by FROM submissions s4
                      WHERE s4.submission_id = (SELECT s5.submission_id FROM submissions s5
                        WHERE s5.task_id = t.task_id ORDER BY s5.created_at DESC LIMIT 1)) AS submitted_by,
                   (SELECT a2.name FROM submissions s6
                      JOIN actors a2 ON a2.actor_id = s6.submitted_by
                     WHERE s6.task_id = t.task_id ORDER BY s6.created_at DESC LIMIT 1) AS submitted_by_name,
                   EXISTS (SELECT 1 FROM reviews r3
                             JOIN submissions s4 ON s4.submission_id = r3.submission_id
                            WHERE s4.task_id = t.task_id
                              AND r3.submission_id = (SELECT submission_id FROM submissions s5
                                                      WHERE s5.task_id = t.task_id
                                                      ORDER BY s5.created_at DESC LIMIT 1)) AS latest_reviewed,
                   (SELECT count(*) FROM reviews r
                     JOIN submissions s2 ON s2.submission_id = r.submission_id
                     WHERE s2.task_id = t.task_id AND r.decision = 'reject') AS rework_count,
                   (SELECT string_agg(dt.title, '；' ORDER BY dt.title)
                      FROM task_dependencies dd
                      JOIN tasks dt ON dt.task_id = dd.depends_on
                     WHERE dd.task_id = t.task_id AND dt.status <> :accepted) AS unmet_deps
            FROM tasks t
            JOIN milestones m ON m.milestone_id = t.milestone_id
            JOIN projects p ON p.project_id = m.project_id
            JOIN project_memberships pm ON pm.project_id = p.project_id
                 AND pm.actor_id = :aid AND pm.revoked_at IS NULL
            LEFT JOIN workstations w ON w.workstation_id = t.workstation_id AND w.active = TRUE
            WHERE t.organization_id = :oid
              AND (CAST(:include_archived AS boolean) OR p.archived_at IS NULL)
            ORDER BY t.created_at DESC
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id,
         "include_archived": bool(include_archived), "accepted": domain.ACCEPTED},
    ).all()

    claimable, blocked, in_progress, returned, review_pending, watching = [], [], [], [], [], []

    for r in rows:
        base = {
            "task_id": r.task_id, "title": r.title, "status": r.status,
            "version": r.version, "workstation_name": r.workstation_name,
            "project_id": r.project_id, "project_name": r.project_name,
            # 编号给程序用，显示名给人看；界面应显示 *_name。
            "responsible_name": r.responsible_name, "reviewer_name": r.reviewer_name,
            # 有没有上传过头像（2026-11-28）：前端据此决定画图还是画首字+色号。
            "responsible_has_avatar": bool(r.responsible_avatar),
            "reviewer_has_avatar": bool(r.reviewer_avatar),
            # 点名 / 责任分清：点名=只归他领；责任=他已领。
            "assigned_actor_id": r.assigned_actor_id,
            "assigned_actor_name": r.assigned_actor_name,
            # 工位编号也带出来：待领口径要按工位判，前端要显示工位归属。
            "workstation_id": r.workstation_id,
            # 被退回过几次：界面据此把 ready 区分为「待领取 / 待开工 / 待返工」。
            "rework_count": r.rework_count,
            "unmet_dependencies": r.unmet_deps or None,
            "blocked_by_dependency": bool(r.unmet_deps),
            # **归档状态**：默认列表里不会出现归档项目的任务；
            # 显式 include_archived=true 时带出来，并标明它已归档、何时、为什么。
            "project_archived": r.project_archived_at is not None,
            "project_archived_at": (r.project_archived_at.isoformat()
                                    if r.project_archived_at else None),
            "project_archived_reason": r.project_archived_reason,
        }
        item = {**base, "responsible": r.responsible, "reviewer": r.reviewer,
                "responsible_name": r.responsible_name, "reviewer_name": r.reviewer_name,
                "responsible_actor_id": r.responsible,
                "reviewer_actor_id": r.reviewer,
                "responsible_has_avatar": bool(r.responsible_avatar),
                "reviewer_has_avatar": bool(r.reviewer_avatar)}
        mine_by_ws = bool(r.workstation_id) and r.workstation_id in my_ws
        named_me = r.assigned_actor_id == principal.actor_id
        named_other = bool(r.assigned_actor_id) and not named_me

        if r.status == domain.READY and r.responsible is None:
            # 未被任何人领取：按点名/工位归组候选，再用共用当前可领取判定分到 claimable 或 blocked。
            if named_me or (mine_by_ws and not named_other):
                blocker = _task_claim_blocker(conn, principal, r)
                # 明确 include_archived=True 的历史视图保留既有口径：归档项目任务仍列出但带 project_archived 标记，
                # 默认视图不列；其 claim_blocker 仍写清“已归档不能领”，实际领取同样被拒。
                _archived_view = (include_archived and getattr(r, "project_archived_at", None) is not None
                                  and blocker is not None and blocker.get("code") == "INVALID_TRANSITION"
                                  and "已归档" in (blocker.get("reason") or ""))
                if blocker is None or _archived_view:
                    claimable.append({**base, "assigned_to_me": named_me,
                                      **({"claim_blocker": blocker} if blocker is not None else {})})
                else:
                    blocked.append({**base, "assigned_to_me": named_me,
                                    "claim_blocker": blocker,
                                    "blocked_reason": blocker.get("reason"),
                                    "blocked_code": blocker.get("code"),
                                    "blocking_tasks": blocker.get("blocking_tasks") or [],
                                    "unblock": blocker.get("unblock")})
        elif r.responsible == principal.actor_id:
            if r.status == domain.READY:
                # 审核退回后的返工入口，只给原负责人；是否此刻能续做仍用同一判定（依赖/准备未过要可见）。
                blocker = _task_claim_blocker(conn, principal, r)
                returned.append({**base, "last_decision": r.last_decision,
                                 "submission_id": r.latest_submission,
                                 "claim_blocker": blocker, "can_resume": blocker is None})
            elif r.status == domain.IN_PROGRESS:
                in_progress.append(base)
            elif r.status == domain.ACCEPTED:
                pass  # 已完成另见 completed，不混进待办
        elif r.status == domain.REVIEW and r.am_reviewer and not r.latest_reviewed:
            # 「待我审」按**本人有效审核关系 + 现有提交状态**判（后端唯一口径）：
            # 同一任务有两名合法审核人时，两个人的待审都成立；
            # 其中一人审完后，这条提交已有审核记录，两边都按现有已审规则消失。
            review_pending.append({**base, "submission_id": r.latest_submission,
                                  "submitted_by": r.submitted_by,
                                  "submitted_by_name": r.submitted_by_name})

        # 老板/项目负责人视角：我管的项目里所有人的任务，含负责人与真实状态。
        # 没有这一组，老板打开看板只能看到汇总数字，看不到"这活归谁、干到哪"。
        if r.owner_actor_id == principal.actor_id and r.responsible != principal.actor_id:
            watching.append(item)

    return {
        "actor_id": principal.actor_id,
        "workstation_ids": my_ws,
        "claimable": claimable,
        "blocked": blocked,
        "in_progress": in_progress,
        "returned": returned,
        "review_pending": review_pending,
        "watching": watching,
        "include_archived": bool(include_archived),
    }


# 高频读接口默认轻量：未显式给 limit 时按此分页，避免一次吐全量（曾 108 任务 27KB）。
DEFAULT_MY_TASKS_LIMIT = 20      # 兜底值；实际取 app_settings.tasks.default_page_size


def my_worklist_filtered(
    conn: Any, principal: Principal,
    project_id: str | None = None, status: str | None = None,
    limit: int | None = None, offset: int | None = None,
    include_archived: bool = False,
) -> dict:
    """my_worklist + 可选过滤分页 + **本人待审的计划/变更**。

    三处补齐（原实现缺口）：
    1. 只并 my_worklist 时，指定你审核计划/变更的人看不到待审项 → 漏单。
       这里把 planning.my_pending_reviews 的四组并进来。
    2. 原实现没有 project_id/status 过滤，客户端只能全量拉再自己筛。
       过滤按权限先筛（数据源本就只含有权限的），再稳定排序。
    3. v1.1.0 补修：原来只并了两组，**漏掉**「我起草的、还在等别人审」两组
       （my_plans_waiting_review / my_changes_waiting_review）——
       作者在自己的待办里看不到自己的计划卡在谁那里。

    分页：**先权限过滤 → 再按稳定顺序拼成一条流 → 再按 offset/limit 切**。
    原来只按组切、**offset 从来没被用过**，limit=1、offset=0/1 返回同一条，
    翻页根本不成立。现在三页互不重复、且合起来覆盖全部。

    待审计划/变更的过滤语义与任务一致：
    - 变更有 project_id，按它过滤；
    - **草案没有 project_id**（项目是发布时才落地的），所以指定 project_id 时
      草案**不归入任何项目**——它不属于被指定的项目，就不算这一页，
      不能错误地「归到别的项目里」。
    """
    from . import planning as _pl

    # 分页只在**显式传了 limit** 时生效（2026-11-29 修正）。
    #
    # 原来「未给 limit 就按 20 条切一页」，而 HTTP /v1/my/worklist 与 MCP
    # list_my_tasks 的说明都写着「不带参数时与原实现等价」「limit/offset 不传
    # 则保持原结构」——代码与说明不一致，而且真的漏单：
    # 待领组一多，就把「已审待发布」「我起草等别人审」「返工」这些组整组挤出
    # 第一页，读的人以为没有，实际有。
    # 现在：不传 limit = 全量返回（total/has_more 照给）；要分页就显式传 limit。
    if limit is None:
        limit = None

    base = my_worklist(conn, principal, include_archived=include_archived)

    # 本人被指定的计划/变更待审：与 HTTP /v1/my/review-queue 同源，不重复实现
    try:
        pending = _pl.my_pending_reviews(conn, principal)
    except CubeError:
        pending = {"plan_reviews_pending": [], "change_reviews_pending": [],
                   "my_plans_waiting_review": [], "my_changes_waiting_review": [],
                   "my_changes_ready_to_apply": [],
                   "awaiting_submit": [], "awaiting_submit_timeout_hours": 48,
                   "awaiting_submit_overdue_count": 0}

    out = dict(base)

    task_groups = ("claimable", "blocked", "in_progress", "returned", "review_pending", "watching")
    plan_groups = ("plan_reviews_pending",)
    change_groups = ("change_reviews_pending",)
    # 我起草的、还在等别人审的两组。它们的过滤语义与上面两组一致。
    my_plan_groups = ("my_plans_waiting_review",)
    my_change_groups = ("my_changes_waiting_review", "my_changes_ready_to_apply")

    def _match_task(item: dict) -> bool:
        if project_id and item.get("project_id") != project_id:
            return False
        if status and item.get("status") != status:
            return False
        return True

    for g in task_groups:
        out[g] = [x for x in base.get(g, []) if _match_task(x)]
    # 评审承接状态与 MCP/HTTP 同源：待审成果补上待领取/评审中/已作结、实际承接人、时间与版本。
    for _it in out.get("review_pending", []):
        _sid = _it.get("submission_id")
        if _sid:
            _rw.enrich_pending(conn, principal, "submission", _sid, _it)

    # 我起草的草案**还没指定评审人**：原来是 planning 侧算了出来、
    # 但这一层没并进合并结果，于是接口根本不返回这一组 ——
    # 而指南里已经写了「list_my_tasks 有这一组」。
    # 结果就是：照着指南找的 AI 找不到它，而无评审人的草案依然没人管。
    # 草案没有 project_id，与待审草案同一口径：指定 project_id 时不归入任何项目。
    out["my_drafts_without_reviewer"] = [
        x for x in (pending.get("my_drafts_without_reviewer") or [])
        if not project_id
    ]

    # 待审变更：有 project_id，按它过滤
    out["change_reviews_pending"] = [
        x for x in (pending.get("change_reviews_pending") or [])
        if (not project_id or x.get("project_id") == project_id)
        and (not status or x.get("status") == status)
    ]
    # 待审草案：没有 project_id。指定了 project_id 时不归入任何项目。
    out["plan_reviews_pending"] = [
        x for x in (pending.get("plan_reviews_pending") or [])
        if not project_id and (not status or x.get("status") == status)
    ]
    # 我起草的变更：有 project_id，按它过滤
    out["my_changes_waiting_review"] = [
        x for x in (pending.get("my_changes_waiting_review") or [])
        if (not project_id or x.get("project_id") == project_id)
        and (not status or x.get("status") == status)
    ]
    # 已独立审核通过、仍未应用的本人变更：网页「重大变更重新授权 / 应用」入口的
    # 发现来源。与 my_changes_waiting_review 同源、同过滤口径，只差 accepted 状态。
    out["my_changes_ready_to_apply"] = [
        x for x in (pending.get("my_changes_ready_to_apply") or [])
        if (not project_id or x.get("project_id") == project_id)
        and (not status or x.get("status") == status)
    ]
    # 「等我审但还没交」（2026-11-27 加）：有 project_id，按它过滤。
    # 这一组在 planning.my_pending_reviews 里算，这里只负责过滤与并进合并结果。
    out["awaiting_submit"] = [
        x for x in (pending.get("awaiting_submit") or [])
        if (not project_id or x.get("project_id") == project_id)
    ]
    out["awaiting_submit_timeout_hours"] = int(
        pending.get("awaiting_submit_timeout_hours") or 48)
    out["awaiting_submit_overdue_count"] = sum(
        1 for x in out["awaiting_submit"] if x.get("overdue"))

    # 我起草的草案：没有 project_id，与待审草案同一口径
    out["my_plans_waiting_review"] = [
        x for x in (pending.get("my_plans_waiting_review") or [])
        if not project_id and (not status or x.get("status") == status)
    ]
    # 授权方缺项待办（我是授权方，还有门禁没走完）：与待审草案同一口径（没有 project_id）。
    # 这一组就是**授权方在网页上发现草案的入口** —— 没有它，授权方与起草人不是同一人时，
    # 授权方在队列里看不到这份草案，门禁就没有入口。
    out["my_plans_waiting_authorization"] = [
        x for x in (pending.get("my_plans_waiting_authorization") or [])
        if not project_id and (not status or x.get("status") == status)
    ]

    # 「已审待发布」（P1-2）：已独立审核通过 + 两道门禁已走完 + **我是合法责任人**。
    # 只给合法责任人：别人既看不到，也不该被算进自己的待办。
    # 草案没有 project_id —— 指定 project_id 时它不归入任何项目（与待审草案同口径）。
    try:
        _ready = _pl.my_ready_to_publish(conn, principal)
    except CubeError:
        _ready = []
    out["drafts_ready_to_publish"] = [
        x for x in _ready
        if not project_id and (not status or x.get("status") == status)
    ]

    # 分页：待审类分组（成果待审 / 计划待审 / 变更待审）始终**全量返回**，不参与截断。
    # 理由：待审是轮次制、量小，而"扫待审"是每天必做的高频动作；
    # 若让待领组吃掉 limit 会把待审挤出本页，等于用"省 token"换"漏审"，不可接受。
    # 其余分组按固定组序拼成稳定流，再按 offset/limit 切；total 仍给出含待审的全量计数。
    review_groups = ("review_pending", "plan_reviews_pending", "change_reviews_pending")
    all_groups = (task_groups + plan_groups + change_groups
                  + my_plan_groups + my_change_groups + ("drafts_ready_to_publish",)
                  + ("my_plans_waiting_authorization",))
    stream: list[tuple[str, dict]] = []
    for g in all_groups:
        if g in review_groups:
            continue
        for x in out.get(g, []):
            stream.append((g, x))
    paged_total = len(stream)
    total = paged_total + sum(len(out.get(g, [])) for g in review_groups)
    has_more = False
    if limit is not None:
        limit = max(0, int(limit))
        offset = max(0, int(offset or 0))
        page = stream[offset:offset + limit]
        has_more = (offset + len(page)) < paged_total
        sliced = {g: [] for g in all_groups}
        for g, x in page:
            sliced[g].append(x)
        for g in review_groups:
            sliced[g] = out.get(g, [])
        out.update(sliced)

    out["total"] = total
    out["has_more"] = has_more if limit is not None else False
    return out


def _as_int(value: Any, field: str) -> int:
    """把分段参数收敛成整数。

    客户端可能把数字当字符串传进来；这里明确拒（INVALID_ARGUMENT），
    不让 ValueError 逃成 500。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        raise CubeError("INVALID_ARGUMENT", f"{field} 必须是整数")


def _is_utf8_char_start(byte: int) -> bool:
    """这个字节是不是某个 UTF-8 字符的**首字节**（不是 0b10xxxxxx 续接字节）。"""
    return (byte & 0xC0) != 0x80


def _trim_utf8_tail(buf: bytes) -> int:
    """把段末回退到 UTF-8 字符边界，返回可安全解码的字节长度。

    不能把一个中文字切在两段之间：段末若落在多字节字符中间，
    就往前退到那个字符的首字节之前。调用方拿到的 next_offset
    因此一定落在字符边界起点上。
    """
    end = len(buf)
    if end == 0:
        return 0
    # 往前跳过所有续接字节，找到最后一个字符的首字节
    i = end
    while i > 0 and (buf[i - 1] & 0xC0) == 0x80:
        i -= 1
    if i == 0:
        # 整段都是续接字节：起点不在字符边界上（调用方不该走到这里）
        return 0
    first = buf[i - 1]
    if first < 0x80:
        length = 1
    elif first >= 0xF0:
        length = 4
    elif first >= 0xE0:
        length = 3
    elif first >= 0xC0:
        length = 2
    else:
        length = 1
    if i - 1 + length > end:
        # 最后一个字符被切断了 → 退到它之前
        return i - 1
    return end


def _utf8_char_len(first_byte: int) -> int:
    """这个字符的首字节说明它占几个字节（1~4）。

    用来在「当前上限放不下一个完整字符」时，**明确告诉调用方**
    至少要给多少字节 —— 而不是返回一个零前进的成功响应。
    """
    if first_byte < 0x80:
        return 1
    if first_byte >= 0xF0:
        return 4
    if first_byte >= 0xE0:
        return 3
    if first_byte >= 0xC0:
        return 2
    return 1


def _authorized_submission(conn: Any, principal: Principal, submission_id: str,
                           expected_evidence_version: int | None) -> tuple[Any, dict]:
    """**受控读取提交成果的共用授权链**（正文读取与原件读取走同一份）。

    返回 `(row, ev_meta)`：

    - 每次调用都**重跑完整授权链**（get_task + get_evidence + 收窄判定）：
      撤权后继续读立刻被拒；
    - 再叠**版本绑定**：与提交绑定的成果版本不一致直接拒，
      防止续读/取原件时读到的是别的版本。

    C 组新增原件读取时**复用这一份**，不另写一套——两处判定漂移过一次，
    这次不给它们再漂的机会。
    """
    row = conn.execute(
        text("SELECT s.submission_id, s.task_id, s.evidence_id, s.evidence_hash, "
             "s.evidence_version, s.requirements_version, s.summary, s.submitted_by, t.organization_id, "
             "s.corrects_submission_id, s.outcome, t.goal_type, "
             "ev.storage_path, ev.byte_size, ev.original_filename, ev.mime_type "
             "FROM submissions s JOIN tasks t ON t.task_id = s.task_id "
             "LEFT JOIN evidence_objects ev ON ev.evidence_id = s.evidence_id "
             "WHERE s.submission_id = :sid"),
        {"sid": submission_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "提交不存在")

    require_org(conn, principal, row.organization_id)

    # ① 授权**复用现有判定**，不再另写一套：
    #    get_task = 当前项目访问判定（撤了项目资格就立刻失效），
    #    get_evidence = 与受控下载完全相同的成果可见性。
    #    原来只看「曾提交 / 仍有 reviewer 关系 / manager」，
    #    于是项目成员被撤了、reviewer 关系还在的人仍能继续读正文。
    #    分段续读**每次调用都重跑这一条链**——撤权后继续读必须立刻被拒。
    get_task(conn, principal, row.task_id)
    ev_meta = get_evidence(conn, principal, row.evidence_id)

    # ② 收窄：只看自己要审的、自己交的、自己管的。
    #    不因为"能进项目"就默认能读别人正文之外的敏感信息——这里按提交关联判定。
    #    这一层**不放宽**正文读取范围，只在既有范围上叠加当前授权。
    is_submitter = row.submitted_by == principal.actor_id
    project_id = _project_id_of_task(conn, _load_task(conn, row.task_id))
    is_reviewer = conn.execute(
        text("SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
             "AND role = 'reviewer' AND revoked_at IS NULL LIMIT 1"),
        {"t": row.task_id, "a": principal.actor_id},
    ).one_or_none() is not None
    is_project_manager = False
    try:
        from .auth import is_org_admin, project_role
        # is_org_admin 只收 principal，不收 conn
        is_project_manager = is_org_admin(principal) or \
            project_role(conn, principal.actor_id, project_id) in ("owner", "manager")
    except Exception:
        is_project_manager = False

    # 2026-11-16 修正（A：正文与原件同一份判据）：
    # 原件路径额外认「上传者本人」与「已被公司知识收录」，
    # 正文路径不认 → 同一人同一份材料，两条路结论相反。
    # 现在两边用**同一份**收窄：提交人 / 该任务有效审核人 / 项目 owner·manager，
    # 再叠加同样两条独立授权（上传者本人、已被公司知识收录）。
    is_uploader = False
    try:
        is_uploader = conn.execute(
            text("SELECT 1 FROM evidence_objects WHERE evidence_id = :e "
                 "AND uploaded_by = :a LIMIT 1"),
            {"e": row.evidence_id, "a": principal.actor_id},
        ).one_or_none() is not None
    except Exception:
        is_uploader = False
    in_knowledge = False
    try:
        from .knowledge import evidence_referenced_by_visible_item
        in_knowledge = evidence_referenced_by_visible_item(conn, principal, row.evidence_id)
    except Exception:
        in_knowledge = False

    if not (is_submitter or is_reviewer or is_project_manager
            or is_uploader or in_knowledge):
        raise CubeError("FORBIDDEN", "你不是这份成果的审核人，也无权查看其正文")

    # ③ 版本绑定：续读/取原件必须确认读的是**同一版**成果，版本不符直接拒。
    if expected_evidence_version is not None and \
            _as_int(expected_evidence_version, "expected_evidence_version") != \
            int(row.evidence_version):
        raise CubeError(
            "VERSION_CONFLICT",
            f"你按 v{expected_evidence_version} 预期的成果版本，与提交绑定的 "
            f"v{row.evidence_version} 不一致；请重新读取当前版本后再继续。",
        )
    return row, ev_meta


def read_submission_content(conn: Any, principal: Principal, submission_id: str,
                            offset: int | None = None,
                            max_bytes: int | None = None,
                            expected_evidence_version: int | None = None) -> dict:
    """读一份提交成果的正文 —— 审核前必读。

    原实现 get_task 只给成果的元数据（哈希、字节数），MCP 侧拿不到正文，
    审核只能看摘要甚至听提交者自述。复用现有受控证据读取与哈希校验，
    不接收任意路径/URL，也不返回裸文件系统路径。

    v1.2.2（F1｜大成果正文无续读）：超限成果改为**受控分段续读**。
      · **不传 offset**：旧行为逐字不变——小文本照旧返回全文；
        超限仍返回 UNSUPPORTED_EVIDENCE，但消息改成提示「可分段读取」并给出下一步。
      · **传 offset**：返回一段，并带出 offset / returned_bytes / total_bytes /
        next_offset / has_more / end_of_content / content_is_complete。
        **尚未覆盖全文时不得下结论**：content_is_complete=false 表示本次返回没覆盖整篇；
        它不单独否定客户端从 offset=0 连续覆盖到文件尾、并核对同一份
        submission / version / hash 之后的审核结论。
      · 每次调用都**重跑完整授权链**（get_task + get_evidence + 收窄判定）：
        撤权后继续读立刻被拒。
      · expected_evidence_version：与提交绑定的版本不一致直接拒（VERSION_CONFLICT），
        防止续读时读的是别的版本。
      · 哈希与篡改判定**不放宽**：仍核对「提交绑定哈希 == 成果登记哈希」，
        落盘内容与登记哈希不符一律拒。
      · 按 UTF-8 **字符边界**切分：不会把一个中文字切在两段之间，
        next_offset 一定落在字符边界起点上。
    """
    settings = _SETTINGS.get("settings")
    if settings is None:
        raise CubeError("MISSING_EVIDENCE", "服务端未配置证据存储，无法读取成果正文")

    # 授权链与版本绑定走**共用**的那一份（正文与原件读取同一套判定）。
    row, ev_meta = _authorized_submission(conn, principal, submission_id,
                                           expected_evidence_version)

    from . import evidence as _ev
    from . import config_store as _cfg

    # 配置化：单次返回字节上限从 app_settings 读，常量只作兜底
    _max_content = _cfg.get_int(conn, principal.organization_id,
                                "evidence.max_content_bytes", _MAX_CONTENT_BYTES)

    basis = {"requirements_version": row.requirements_version}
    if offset in (None, 0):
        basis["capability_uses"] = _caps.task_capability_uses(
            conn, principal, row.task_id, row.requirements_version, include_body=False,
        )
        # 绑定快照（上面 capability_uses）与实际使用依据分开给；后者是执行人自报 + 可核成果引用。
        basis["capability_use_records"] = _caps.submission_capability_records(
            conn, principal, row.submission_id)
        _task_row = _load_task(conn, row.task_id)
        basis["required_capability_gaps"] = _caps.required_usage_gaps(
            conn, principal, row.task_id, row.requirements_version,
            row.submission_id, row.submitted_by, inputs=_task_row.inputs or [])
        basis["outcome"] = getattr(row, "outcome", None)
        basis["goal_type"] = getattr(_task_row, "goal_type", None)

    if offset is None:
        # 旧路径：≤上限返回全文；超上限仍拒，但消息改成提示可分段并给出下一步。
        try:
            raw = _ev.read_evidence(settings.evidence_root, row.organization_id,
                                    row.evidence_id, row.storage_path,
                                    expected_hash=row.evidence_hash,
                                    max_bytes=_max_content)
        except CubeError as exc:
            if exc.code == "UNSUPPORTED_EVIDENCE":
                raise CubeError(
                    "UNSUPPORTED_EVIDENCE",
                    f"这份成果超过 {_max_content} 字节，单次不返回全文。"
                    f"请改用分段读取：带 offset=0 再调一次（单次最多 "
                    f"{_MAX_CHUNK_BYTES} 字节），再按返回的 next_offset 逐段续读，"
                    "直到 end_of_content=true。"
                    "**是否已读完整篇要你自己确认**：从 offset=0 连续覆盖到文件尾、"
                    "且每次返回的 submission_id / evidence_hash / evidence_version 都一致，"
                    "才算读完整篇（content_is_complete 只在本次返回覆盖整篇时为 true）。",
                )
            raise
        # ④ 提交绑定的哈希与成果登记的哈希也要一致
        if ev_meta["content_hash"] != row.evidence_hash:
            raise CubeError(
                "EVIDENCE_TAMPERED",
                "成果登记哈希与提交绑定的哈希不一致，已拒绝返回；请联系管理员核对",
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise CubeError(
                "UNSUPPORTED_EVIDENCE",
                "这份成果不是纯文本（可能是图片或二进制），当前不支持读全文。"
                "请在网页上打开原件人工核对，或让人改成文字后再审。",
            )
        return {
            "submission_id": row.submission_id,
            "task_id": row.task_id,
            "summary": row.summary,
            "submitted_by": row.submitted_by,
            "evidence_hash": row.evidence_hash,
            "evidence_version": row.evidence_version,
            "corrects_submission_id": row.corrects_submission_id,
            **basis,
            "content": content,
            "offset": 0,
            "returned_bytes": len(raw),
            "total_bytes": len(raw),
            "next_offset": None,
            "has_more": False,
            "end_of_content": True,
            "content_is_complete": True,
        }

    # 分段路径：一次一段，单次字节数有界，带出续读位置。
    offset_i = _as_int(offset, "offset")
    if offset_i < 0:
        raise CubeError("INVALID_ARGUMENT", "offset 不能为负数")
    limit = _MAX_CHUNK_BYTES if max_bytes is None else _as_int(max_bytes, "max_bytes")
    if limit < 1:
        raise CubeError("INVALID_ARGUMENT", "max_bytes 必须是正整数")
    limit = min(limit, _MAX_CHUNK_BYTES)

    chunk = _ev.read_evidence_chunk(settings.evidence_root, row.organization_id,
                                    row.evidence_id, row.storage_path,
                                    expected_hash=row.evidence_hash,
                                    offset=offset_i, max_bytes=limit)
    # ④ 提交绑定的哈希与成果登记的哈希也要一致（分段同样不放宽）
    if ev_meta["content_hash"] != row.evidence_hash:
        raise CubeError(
            "EVIDENCE_TAMPERED",
            "成果登记哈希与提交绑定的哈希不一致，已拒绝返回；请联系管理员核对",
        )
    # 整篇必须是纯文本：二进制/图片不因为分段就能读出半截文字
    if not chunk["is_text"]:
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            "这份成果不是纯文本（可能是图片或二进制），当前不支持读全文。"
            "请在网页上打开原件人工核对，或让人改成文字后再审。",
        )

    raw = chunk["data"]
    start = chunk["offset"]
    total = chunk["total_bytes"]
    # 起点必须落在字符边界上：否则段末解码会炸，拼接也会错位
    if raw and not _is_utf8_char_start(raw[0]):
        raise CubeError(
            "INVALID_ARGUMENT",
            "offset 不在 UTF-8 字符边界上；请用上一次返回的 next_offset 续读。",
        )
    # 段末回退到字符边界：不能把一个中文字切在两段之间
    end_local = _trim_utf8_tail(raw)
    if raw and end_local == 0:
        # 当前上限放不下一个完整字符 → **明确拒绝并给出可行参数**。
        # 绝不能返回「还有下一段但位置不前进」的成功响应：
        # 客户端按 next_offset 续读会停在同一位置反复转圈，永远读不完。
        need = _utf8_char_len(raw[0])
        raise CubeError(
            "INVALID_ARGUMENT",
            f"max_bytes 太小：这一段放不下一个完整字符（该字符需要 {need} 字节）。"
            f"请把 max_bytes 调到至少 {need} 字节后重试。",
        )
    body = raw[:end_local]
    try:
        content = body.decode("utf-8")
    except UnicodeDecodeError:
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            "这段内容不是合法 UTF-8 文本，已拒绝返回；请联系管理员核对原件。",
        )
    end = start + end_local
    has_more = end < total
    return {
        "submission_id": row.submission_id,
        "task_id": row.task_id,
        "summary": row.summary,
        "submitted_by": row.submitted_by,
        "evidence_hash": row.evidence_hash,
        "evidence_version": row.evidence_version,
        "corrects_submission_id": row.corrects_submission_id,
        **basis,
        "content": content,
        "offset": start,
        "returned_bytes": end_local,
        "total_bytes": total,
        "next_offset": end if has_more else None,
        "has_more": has_more,
        "end_of_content": not has_more,
        # 「**本次返回覆盖了整篇正文**」才算读完全文。
        # 只请求尾段、或只请求到 EOF，end_of_content 同样是 true，
        # 但那不等于「已经取得全文」—— 不能凭到尾就宣称读完了。
        # 分段累计读完由**客户端**从 offset=0 连续覆盖到文件尾，
        # 并核对同一份 submission / version / hash 来确认；
        # 服务端**不建**已读会话 / 游标状态平台。
        "content_is_complete": (start == 0 and end >= total),
    }


# ---------------------------------------------------------------- C 组：受控取原件
#
# 合同来源：执行计划 §10.17.1「C｜标准 MCP 取得原件，与实际内容审核分开验」。
#
# **「取得原件」≠「内容已理解」**：这里只保证「字节到手、哈希对得上、权限对」，
# 不对图片/PDF 的内容做任何解析或判断（不 OCR、不缩略图、不 RAG）。


def read_submission_original(conn: Any, principal: Principal, submission_id: str,
                             expected_evidence_version: int | None = None) -> dict:
    """受控取一份提交成果的**原件**（图片／PDF），给标准 MCP 内容块用。

    授权与版本绑定**复用** `read_submission_content` 的同一份判定
    （`_authorized_submission`）：本人提交、有效审核、项目管理三者之一，
    **包括执行者合法读本人原件**；不放宽也不收紧既有业务身份。

    返回里 `content` 是**原始字节**（调用方负责编码成标准内容块）；
    业务层不返回裸文件系统路径，只给**受控逻辑标识** `resource_uri`。

    硬约束：
    - 单次上限 5 MiB（**base64 之前**计原始字节）；超限给明确类型／大小／上限
      与已有受控下载途径，**不拆二进制成文本**、不用 UTF-8 offset 切 PDF；
    - **哈希在返回内容之前**比较：提交绑定哈希 == 登记哈希 == 实际字节哈希；
    - 只支持首批三种 MIME（image/png、image/jpeg、application/pdf），
      其余**明确不支持**，不新造解析平台。
    """
    settings = _SETTINGS.get("settings")
    if settings is None:
        raise CubeError("MISSING_EVIDENCE", "服务端未配置证据存储，无法读取成果原件")

    import hashlib as _hashlib
    from pathlib import PurePosixPath

    from . import evidence as _ev
    from . import originals as _orig

    row, ev_meta = _authorized_submission(conn, principal, submission_id,
                                           expected_evidence_version)

    # ① 提交绑定的哈希与成果登记的哈希必须一致（与正文读取同一口径）。
    if ev_meta["content_hash"] != row.evidence_hash:
        raise CubeError(
            "EVIDENCE_TAMPERED",
            "成果登记哈希与提交绑定的哈希不一致，已拒绝返回；请联系管理员核对",
        )

    # ② 单次上限 5 MiB 在**读之前**按登记字节数判一次：
    #    超限给明确错误，不返回断件、不提示尚不存在的二进制续取。
    from . import config_store as _cfg2

    # 配置化：原件上限从 app_settings 读，常量只作兜底
    _max_orig2 = _cfg2.get_int(conn, principal.organization_id,
                               "evidence.max_original_bytes",
                               _orig.MAX_ORIGINAL_BYTES)
    byte_size = int(ev_meta.get("byte_size") or 0)
    if byte_size > _max_orig2:
        # ★ 2026-11-28：大小**同时给字节数和 MiB**。
        #   原来只给字节数，测试断言要 "MiB" 字样 ⇒ 一直挂
        #   （test_b02_v128c_original_read.py:278）。
        #   为什么两者都给（不是改测试）：
        #     · 字节数是**准确值**（上限来自 app_settings，可能是 6/8/20 MiB），
        #       只写 MiB 会不准；
        #     · MiB 是**人能一眼判断的单位**（5 MiB 是什么概念，5242880 是什么？）；
        #     · 只给其中一个，两种读者各缺一半 ⇒ 都给才说得全。
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            f"这份原件是 {byte_size} 字节（约 {byte_size / 1024 / 1024:.1f} MiB），"
            f"超过单次取件上限 "
            f"{_max_orig2} 字节（约 {_max_orig2 / 1024 / 1024:.0f} MiB）；"
            f"本轮不支持二进制分段续取。"
            "请改用网页上的受控下载入口人工核对，或让人把需要审核的部分转成文字后再审。",
        )

    # ③ 受控读取原始字节（路径安全四层校验 + 哈希校验都在这一层里）。
    raw = _ev.read_evidence(settings.evidence_root, row.organization_id,
                            row.evidence_id, row.storage_path,
                            expected_hash=row.evidence_hash,
                            max_bytes=_max_orig2)

    # ④ MIME 最终判定：登记优先；没有登记就**按实际字节的签名**识别，
    #    并**如实标注来源**（signature ≠ 原已登记）。
    registered_mime = getattr(row, "mime_type", None)
    mime, mime_source = _orig.resolve_mime(registered_mime, raw)

    # ⑤ 类型分流：图片/PDF 返回二进制原件；DOCX/XLSX 走**服务端文字抽取**；
    #    其余类型**明确不支持**，不猜、不硬转。
    binary_original = _orig.is_supported_original(mime)
    extract_document = _orig.is_extractable_document(mime)
    if not (binary_original or extract_document):
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            f"这份原件的类型是 {mime}（来源：{mime_source}），"
            "本轮新原件工具支持 image/png、image/jpeg、application/pdf"
            "（二进制原件）与 .docx/.xlsx（文字抽取）；"
            "其余类型仍按原来的文字正文方式处理，或在网页上人工核对。",
        )

    # ⑥ 字节哈希再核一次（在返回内容之前）。
    actual_hash = _hashlib.sha256(raw).hexdigest()
    if actual_hash != row.evidence_hash:
        raise CubeError(
            "EVIDENCE_TAMPERED",
            "原件字节与登记哈希不一致，已拒绝返回；请联系管理员核对",
        )

    original_filename = getattr(row, "original_filename", None)
    if not original_filename:
        # 历史行没登记原名：回退**受控 basename**（不是磁盘路径，
        # 也不编一个「看起来像登记过」的名字）。
        original_filename = PurePosixPath(row.storage_path or "").name or row.evidence_id

    base = {
        "submission_id": row.submission_id,
        "task_id": row.task_id,
        "evidence_id": row.evidence_id,
        "evidence_version": row.evidence_version,
        "evidence_hash": row.evidence_hash,
        "original_filename": original_filename,
        "mime_type": mime,
        "mime_source": mime_source,
        "byte_size": len(raw),
        "resource_uri": _orig.resource_uri(row.submission_id, row.evidence_version),
    }

    if extract_document:
        from . import doctext

        doc = doctext.extract(raw, mime)
        base.update({
            "extraction": "text",
            "text_chars": doc["chars"],
            "text_truncated": doc["truncated"],
            "text_detail": doc["detail"],
            "document_text": doc["text"],
            # 抽取结果不是二进制原件；调用方按 text 块返回。
            "content": None,
        })
        return base

    base["content"] = raw
    return base



# ------------------------------------------------ 项目沟通聚合视图
#
# 为什么要有它：查「待我答复」显示 0 条时，人会以为这个项目没问题，
# 实际是那条清单只按「我」筛，看不出项目里还有谁在等谁。
# 要弄清一个项目的沟通全貌，只能挨个任务 get_task——十几条任务翻完，
# 中间漏一条就等于没看见。这里把四类沟通项按**项目**聚成一次读。

_COMM_QUESTION_FIELDS = (
    "question_id", "task_id", "task_title", "question", "asked_by",
    "asked_by_name", "created_at", "status",
)


def project_communication(conn: Any, principal: Principal, project_id: str,
                          limit: int = 20) -> dict:
    """一个项目里所有「还悬着的沟通项」＋最近进展，一页读完。

    聚合四类，全部与单任务详情**同源同口径**，不另造状态：
    1. 等我答的提问（waiting）—— 我有没有答复权，与 answer_question 同一套判定；
    2. 等别人答的提问（waiting）—— 我看得到但轮不到我答，用于判断「卡在谁那里」；
    3. 等我审的成果 —— 我是该任务当前审核人、且这条任务有未审提交；
    4. 最近进展 —— 项目内最近的 task_progress_notes，用来判断谁真在动。

    可见性与 get_project_status 一致（can_view_project：有分工才看得见）。
    limit 只截「最近进展」；沟通项本身量小，全量给，避免漏看。

    返回里每项都带 task_id 与跳转标识，调用方不用再猜要去哪。
    """
    proj = conn.execute(
        text("SELECT organization_id, name, archived_at FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)
    if not can_view_project(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，或在该项目没有分工")

    my_role = project_role(conn, principal.actor_id, project_id)

    # ── 1＋2. 提问：项目内还 waiting 的，按「我能不能答」分开 ──────────────
    qrows = conn.execute(
        text(
            """
            SELECT q.question_id, q.task_id, t.title AS task_title, q.question,
                   q.asked_by, a.name AS asked_by_name, q.created_at,
                   EXISTS (SELECT 1 FROM task_assignments r
                            WHERE r.task_id = t.task_id AND r.actor_id = :me
                              AND r.role = 'reviewer' AND r.revoked_at IS NULL) AS i_am_reviewer,
                   EXISTS (SELECT 1 FROM task_assignments r
                            WHERE r.task_id = t.task_id AND r.granted_by = :me
                              AND r.role = 'responsible' AND r.revoked_at IS NULL) AS i_am_assigner
            FROM task_questions q
            JOIN tasks t ON t.task_id = q.task_id
            JOIN milestones m ON m.milestone_id = t.milestone_id
            LEFT JOIN actors a ON a.actor_id = q.asked_by
            WHERE m.project_id = :p AND q.status = 'waiting'
            ORDER BY q.created_at ASC
            """
        ),
        {"p": project_id, "me": principal.actor_id},
    ).all()

    mine, others = [], []
    for r in qrows:
        can_answer = (
            principal.is_admin
            or my_role in ("owner", "manager")
            or bool(r.i_am_reviewer)
            or bool(r.i_am_assigner)
        ) and r.asked_by != principal.actor_id
        waiting = 0
        if r.created_at is not None:
            waiting = int((datetime.now(r.created_at.tzinfo) - r.created_at).total_seconds())
        item = {
            "question_id": r.question_id,
            "task_id": r.task_id,
            "task_title": r.task_title,
            "question": r.question,
            "asked_by": r.asked_by,
            "asked_by_name": r.asked_by_name,
            "waiting_seconds": waiting,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            # 跳转用：前端拿到就能直接开这条任务的提问区
            "jump": {"kind": "task_question", "task_id": r.task_id,
                     "question_id": r.question_id},
        }
        if can_answer:
            mine.append(item)
        else:
            # 看得见但轮不到我答：判断「卡在谁那里」用，不误导成我的待办。
            others.append(item)

    # ── 3. 等我审的成果 ────────────────────────────────────────────────
    rvrows = conn.execute(
        text(
            """
            SELECT t.task_id, t.title AS task_title, t.status AS task_status,
                   s.submission_id, s.summary, s.created_at AS submitted_at,
                   sb.name AS submitted_by_name
            FROM tasks t
            JOIN milestones m ON m.milestone_id = t.milestone_id
            JOIN submissions s ON s.task_id = t.task_id
            LEFT JOIN actors sb ON sb.actor_id = s.submitted_by
            WHERE m.project_id = :p
              AND t.status = 'review'
              AND EXISTS (SELECT 1 FROM task_assignments r
                           WHERE r.task_id = t.task_id AND r.actor_id = :me
                             AND r.role = 'reviewer' AND r.revoked_at IS NULL)
              AND NOT EXISTS (SELECT 1 FROM reviews rv
                               WHERE rv.submission_id = s.submission_id)
            ORDER BY s.created_at ASC
            """
        ),
        {"p": project_id, "me": principal.actor_id},
    ).all()
    reviews = [{
        "task_id": r.task_id,
        "task_title": r.task_title,
        "task_status": r.task_status,
        "submission_id": r.submission_id,
        "summary": r.summary,
        "submitted_by_name": r.submitted_by_name,
        "submitted_at": r.submitted_at.isoformat() if r.submitted_at else None,
        "jump": {"kind": "submission", "task_id": r.task_id,
                 "submission_id": r.submission_id},
    } for r in rvrows]

    # ── 4. 最近进展（判断谁真在动）──────────────────────────────────────
    prowis = conn.execute(
        text(
            """
            SELECT n.note_id, n.task_id, t.title AS task_title, n.note,
                   n.actor_id, a.name AS actor_name, n.created_at
            FROM task_progress_notes n
            JOIN tasks t ON t.task_id = n.task_id
            JOIN milestones m ON m.milestone_id = t.milestone_id
            LEFT JOIN actors a ON a.actor_id = n.actor_id
            WHERE m.project_id = :p
            ORDER BY n.created_at DESC
            LIMIT :lim
            """
        ),
        {"p": project_id, "lim": int(limit)},
    ).all()
    progress = [{
        "note_id": r.note_id,
        "task_id": r.task_id,
        "task_title": r.task_title,
        "note": r.note,
        "actor_id": r.actor_id,
        "actor_name": r.actor_name,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "jump": {"kind": "task", "task_id": r.task_id},
    } for r in prowis]

    return {
        "project_id": project_id,
        "name": proj.name,
        "my_role": my_role,
        "project_archived": proj.archived_at is not None,
        "counts": {
            "questions_to_answer": len(mine),
            "questions_waiting_others": len(others),
            "reviews_pending": len(reviews),
            "recent_progress": len(progress),
        },
        "questions_to_answer": mine,
        "questions_waiting_others": others,
        "reviews_pending": reviews,
        "recent_progress": progress,
        # 调用方可以据此判断「0 条」到底是真的没东西，还是我看不到。
        "note": ("沟通项与单任务详情同源；这里为 0 表示这一类在当前项目里确实没有等待项，"
                 "不是被权限过滤掉了——看不到的项目会直接 FORBIDDEN。"),
    }


def get_project_status(conn: Any, principal: Principal, project_id: str) -> dict:
    """项目进度只按已验收数据计算：完成数只数 status=accepted。"""
    row = conn.execute(
        text("SELECT organization_id, owner_actor_id, name, version, "
             "created_at, project_kind, expected_end_date, "
             "archived_at, archived_by, archived_reason, "
             "source_draft_id, "
             # V1.2：项目目标只读回显——发布时冻结在来源草案里，不新增业务表/字段。
             "(SELECT d.payload->>'objective' FROM project_drafts d "
             " WHERE d.draft_id = projects.source_draft_id) AS objective "
             "FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, row.organization_id)
    # 读可见性：有分工才看得到（成员资格 ≠ 实际参与，2026-11-16 修正）。
    if not can_view_project(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，或在该项目没有分工")
    # 项目收尾任务：项目任务全部结束后**必须有一条**（一个项目一条）。
    # 为什么放在「读项目」这一步：验收通过与取消两条路都会触发创建，
    # 但**老项目**（本规则上线前就已全部完成）从没触发过 —— 它们看到归档就是
    # 一句「请先做收口」，而那条任务根本不存在、也没入口建。读一次项目把它补出来，
    # 既幂等（已有就跳过）、又不用改历史数据。
    # 归档项目不动：归档后不再往项目里加东西。
    if row.archived_at is None:
        _last_ms = conn.execute(
            text("SELECT milestone_id FROM milestones WHERE project_id = :p "
                 "ORDER BY position DESC LIMIT 1"), {"p": project_id}).scalar()
        if _last_ms:
            _kn.ensure_project_closeout_task(conn, _last_ms)

    # 我在这个项目里的角色：界面据此决定要不要给归档／恢复入口。
    # 真正的权限判定在后端（planning._require_project_manager）。
    my_role = project_role(conn, principal.actor_id, project_id)

    ms = conn.execute(
        text(
            """
            SELECT m.milestone_id, m.name,
                   count(t.task_id) AS total,
                   count(t.task_id) FILTER (WHERE t.status = 'accepted') AS done,
                   count(t.task_id) FILTER (WHERE t.status = 'review') AS pending_review,
                   count(t.task_id) FILTER (WHERE t.status = 'in_progress') AS in_progress
            FROM milestones m
            LEFT JOIN tasks t ON t.milestone_id = m.milestone_id
            WHERE m.project_id = :p
            GROUP BY m.milestone_id, m.name, m.position
            ORDER BY m.position
            """
        ),
        {"p": project_id},
    ).all()

    # 参与人员（2026-11-27）：详情页要能直接看出「有谁在做这个项目」。
    members = conn.execute(
        text(
            """
            SELECT a.actor_id, a.name, a.kind, pm.role
            FROM project_memberships pm
            JOIN actors a ON a.actor_id = pm.actor_id
            WHERE pm.project_id = :p AND pm.revoked_at IS NULL AND a.active = TRUE
            ORDER BY CASE pm.role WHEN 'owner' THEN 0 WHEN 'manager' THEN 1 ELSE 2 END,
                     a.name
            """
        ),
        {"p": project_id},
    ).all()
    # 实际结束时间：按最后一个任务验收时刻推算（库里没这个字段）。
    actual_row = conn.execute(
        text(
            """
            SELECT max(rv.created_at) AS actual_end_at,
                   (SELECT count(*) FROM tasks t5
                      JOIN milestones m5 ON m5.milestone_id = t5.milestone_id
                     WHERE m5.project_id = :p
                       AND t5.status NOT IN ('accepted', 'cancelled')) AS unfinished
            FROM tasks t4
            JOIN milestones m4 ON m4.milestone_id = t4.milestone_id
            JOIN submissions s4 ON s4.task_id = t4.task_id
            JOIN reviews rv ON rv.submission_id = s4.submission_id AND rv.decision = 'accept'
            WHERE m4.project_id = :p
            """
        ),
        {"p": project_id},
    ).one_or_none()
    actual_end = None
    unfinished = 0
    if actual_row is not None:
        unfinished = int(actual_row.unfinished or 0)
        # 还有没做完的活 → 没有「实际结束」这回事，宁可留空也不给假时间。
        if actual_row.actual_end_at is not None and unfinished == 0:
            actual_end = actual_row.actual_end_at.isoformat()

    # **这个项目当初套的是哪一版模板**（2026-12-03 加）。
    #
    # 为什么必须在这里读：模板只能停用、不能删，唯一的理由就是
    # 「套用过它的项目还要能查出当初用的是哪一版」。
    # 而在此之前，这个信息**任何页面都读不到** —— project_template_usage
    # 里存着 template_id，却没有一个入口把它读出来。
    # 于是模板一停用，「当初用的是哪一版」就永远查不到了，
    # 那条「只能停用不能删」的规矩等于白守。
    #
    # 读的是**固化记录**（发布那一刻写下的标题与版本），不跟着模板改版变；
    # 同时带出模板**现在**是什么状态 —— 「已停用」这件事必须让人看见，
    # 否则他会以为模板还能照原样再用一次。
    usage = conn.execute(
        text(
            "SELECT u.template_id, u.template_title, u.ext_version, u.int_revision, "
            "       u.selected_at, u.selected_by, a.name AS selected_by_name, "
            "       pt.status AS template_status, pt.stable_key, pt.version_seq "
            "FROM project_template_usage u "
            "LEFT JOIN project_templates pt ON pt.template_id = u.template_id "
            "LEFT JOIN actors a ON a.actor_id = u.selected_by "
            "WHERE u.project_id = :p "
            "ORDER BY u.selected_at DESC LIMIT 1"
        ),
        {"p": project_id},
    ).one_or_none()
    template_used = None
    if usage is not None:
        template_used = {
            "template_id": usage.template_id,
            # 标题用**固化那一刻**的，不是模板现在的：这个项目当初套的就是那份。
            "title": usage.template_title,
            "ext_version": usage.ext_version or "",
            "version_seq": usage.version_seq,
            "stable_key": usage.stable_key,
            # 模板现在还在不在用。停用了也要显示（历史事实），但要标明状态。
            "status": usage.template_status or "unknown",
            "selected_at": usage.selected_at.isoformat() if usage.selected_at else None,
            "selected_by_name": usage.selected_by_name,
        }

    return {
        "project_id": project_id, "name": row.name, "version": row.version,
        # UI V1.2：项目目标（创建时冻结在来源草案 payload.objective；历史项目可为空）。
        "objective": row.objective,
        # 创建时间是项目**最初建起来**的时间，不是最近一次改动的时间。
        "created_at": row.created_at.isoformat() if row.created_at else None,
        # project_kind 为 null = 历史项目未登记（保持原样，不回填）。
        "project_kind": row.project_kind,
        "expected_end_date": row.expected_end_date.isoformat() if row.expected_end_date else None,
        # 实际结束：最后一个任务验收的时刻；还有未完成任务时为 None。
        "actual_end_at": actual_end,
        "unfinished_task_count": unfinished,
        # 参与人员：列表 + 人数。详情页直接显示，不用再查一次。
        "members": [
            {"actor_id": m.actor_id, "name": m.name, "kind": m.kind, "role": m.role}
            for m in members
        ],
        "member_count": len(members),
        # 归档状态：项目详情**仍然可读**（历史可读），这里只如实告诉调用方它被归档了。
        "archived": row.archived_at is not None,
        "archived_at": row.archived_at.isoformat() if row.archived_at else None,
        "archived_by": row.archived_by,
        "archived_reason": row.archived_reason,
        "my_role": my_role,
        # 本项目当初套的模板（固化记录）+ 那模板现在的状态。
        # 没用模板的项目这里是 None，页面就不显示这一行，不编「未使用模板」这种废话。
        "template_used": template_used,
        "milestones": [
            {"milestone_id": m.milestone_id, "name": m.name, "total": m.total,
             "accepted": m.done, "pending_review": m.pending_review,
             "in_progress": m.in_progress}
            for m in ms
        ],
        "note": "accepted 只统计真实审核通过的任务；待审与进行中单列，不并入完成",
    }



# ---------------------------------------------------------------- 里程碑增删改


def _milestone_project(conn: Any, principal: Principal, milestone_id: str) -> str:
    """取里程碑所属项目，并确认它属于本企业。"""
    row = conn.execute(
        text("SELECT m.milestone_id, m.project_id, p.organization_id "
             "FROM milestones m JOIN projects p ON p.project_id = m.project_id "
             "WHERE m.milestone_id = :m"),
        {"m": milestone_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "里程碑不存在")
    require_org(conn, principal, row.organization_id)
    return row.project_id


def create_milestone(conn: Any, principal: Principal, project_id: str, name: str,
                     position: int | None = None) -> dict:
    """在项目内新建一个里程碑（一个工作阶段）。

    为什么要有它：原来只能靠发布一份新计划带里程碑，
    于是新阶段（比如 UI 改造）只能硬塞进现有里程碑，混在一起看不出边界。

    position 不传就排在最后（当前最大值 +1）。name 为空直接拒——
    空名字的里程碑在界面上无法辨认，等于又造一条说不清的记录。
    权限：项目负责人（owner/manager）或本公司管理员；归档项目拒写。
    """
    proj = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"), {"p": project_id}
    ).one_or_none()
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)
    _require_archive_manager(conn, principal, project_id, "新建里程碑")
    assert_project_writable(conn, project_id, "新建里程碑")

    clean = (name or "").strip()
    if not clean:
        raise CubeError("INVALID_ARGUMENT", "里程碑必须有名字，不能为空")

    dup = conn.execute(
        text("SELECT 1 FROM milestones WHERE project_id = :p AND name = :n LIMIT 1"),
        {"p": project_id, "n": clean},
    ).first()
    if dup is not None:
        raise CubeError("INVALID_ARGUMENT", "该项目已有同名里程碑：" + clean)

    if position is None:
        mx = conn.execute(
            text("SELECT COALESCE(MAX(position), -1) FROM milestones WHERE project_id = :p"),
            {"p": project_id},
        ).scalar()
        pos = int(mx) + 1
    else:
        pos = int(position)

    mid = new_id("ms")
    conn.execute(
        text("INSERT INTO milestones (milestone_id, project_id, name, position) "
             "VALUES (:i, :p, :n, :pos)"),
        {"i": mid, "p": project_id, "n": clean, "pos": pos},
    )
    audit(conn, principal, "create_milestone", mid,
          {"project_id": project_id, "name": clean, "position": pos})
    return {"milestone_id": mid, "project_id": project_id, "name": clean, "position": pos}


def update_milestone(conn: Any, principal: Principal, milestone_id: str,
                     name: str | None = None, position: int | None = None) -> dict:
    """改里程碑的名字或排序。

    不动归属：已有任务仍挂在这个里程碑上，一个都不挪。
    改排序只影响看板顺序，不影响任何任务的执行与验收。
    name 与 position 至少给一个，都不给直接拒（否则是一次什么都没做的写）。
    """
    project_id = _milestone_project(conn, principal, milestone_id)
    _require_archive_manager(conn, principal, project_id, "修改里程碑")
    assert_project_writable(conn, project_id, "修改里程碑")

    if name is None and position is None:
        raise CubeError("INVALID_ARGUMENT", "至少给一个要改的字段：name 或 position")

    sets: list[str] = []
    params: dict[str, Any] = {"m": milestone_id}
    if name is not None:
        clean = name.strip()
        if not clean:
            raise CubeError("INVALID_ARGUMENT", "里程碑名字不能改成空")
        dup = conn.execute(
            text("SELECT 1 FROM milestones WHERE project_id = :p AND name = :n "
                 "AND milestone_id <> :m LIMIT 1"),
            {"p": project_id, "n": clean, "m": milestone_id},
        ).first()
        if dup is not None:
            raise CubeError("INVALID_ARGUMENT", "该项目已有同名里程碑：" + clean)
        sets.append("name = :n")
        params["n"] = clean
    if position is not None:
        sets.append("position = :pos")
        params["pos"] = int(position)

    conn.execute(text("UPDATE milestones SET " + ", ".join(sets)
                      + " WHERE milestone_id = :m"), params)
    audit(conn, principal, "update_milestone", milestone_id,
          {"name": name, "position": position})
    row = conn.execute(
        text("SELECT milestone_id, project_id, name, position FROM milestones "
             "WHERE milestone_id = :m"), {"m": milestone_id},
    ).one()
    return {"milestone_id": row.milestone_id, "project_id": row.project_id,
            "name": row.name, "position": row.position}


def delete_milestone(conn: Any, principal: Principal, milestone_id: str) -> dict:
    """删里程碑。只允许删空里程碑。

    为什么不许删有任务的：删掉就等于把那些任务连同进展、提交、
    审核记录一起变成孤儿。要撤一个阶段，正确做法是先把任务处置掉
    （验收或取消），再删里程碑——这样历史一条都不丢。
    权限：项目负责人（owner/manager）或本公司管理员；归档项目拒写。
    """
    project_id = _milestone_project(conn, principal, milestone_id)
    _require_archive_manager(conn, principal, project_id, "删除里程碑")
    assert_project_writable(conn, project_id, "删除里程碑")

    n = conn.execute(
        text("SELECT count(*) FROM tasks WHERE milestone_id = :m"), {"m": milestone_id},
    ).scalar() or 0
    if n:
        raise CubeError(
            "INVALID_TRANSITION",
            "这个里程碑下还有 " + str(n) + " 条任务，不能删。"
            "先把任务验收或取消，再删里程碑——删里程碑会把那些任务的进展与审核记录变成孤儿。",
        )

    conn.execute(text("DELETE FROM milestones WHERE milestone_id = :m"),
                 {"m": milestone_id})
    audit(conn, principal, "delete_milestone", milestone_id,
          {"project_id": project_id})
    return {"milestone_id": milestone_id, "project_id": project_id, "deleted": True}


def project_milestones(conn: Any, principal: Principal, project_id: str) -> dict:
    """项目下的全部里程碑。看板需要「全部里程碑都看得见」，默认展开当前项。"""
    row = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"), {"p": project_id}
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, row.organization_id)
    # 读可见性：有分工才看得到（成员资格 ≠ 实际参与，2026-11-16 修正）。
    if not can_view_project(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，或在该项目没有分工")

    ms = conn.execute(
        text(
            """
            SELECT m.milestone_id, m.name, m.position,
                   count(t.task_id) AS total,
                   count(t.task_id) FILTER (WHERE t.status = 'accepted') AS done,
                   count(t.task_id) FILTER (WHERE t.status = 'review') AS pending_review,
                   count(t.task_id) FILTER (WHERE t.status = 'in_progress') AS in_progress
            FROM milestones m
            LEFT JOIN tasks t ON t.milestone_id = m.milestone_id
            WHERE m.project_id = :p
            GROUP BY m.milestone_id, m.name, m.position
            ORDER BY m.position
            """
        ),
        {"p": project_id},
    ).all()
    return {
        "project_id": project_id,
        # 计数口径与 get_project_status / list_projects 完全一致：
        # 同一个项目的总任务数、已通过数、待审数在列表、详情、首页三处必须对得上。
        # 此前这里只返回 milestone_id/name/position，前端却去加总 total/accepted，
        # 于是出现「审核通过 NaN/NaN」。不是前端算错，是这个接口没给数。
        "milestones": [
            {"milestone_id": m.milestone_id, "name": m.name, "position": m.position,
             "total": m.total, "accepted": m.done,
             "pending_review": m.pending_review, "in_progress": m.in_progress}
            for m in ms
        ],
    }


def milestone_tasks(conn: Any, principal: Principal, project_id: str, milestone_id: str) -> dict:
    """里程碑下的任务，含真实负责人/审核人。

    鉴权（独立复核 #468 SEC-01，修复前是 P0 泄漏）：
    此前这里只确认里程碑和项目**存在**，既没有跨组织校验也没有项目成员校验，
    于是任何持有合法凭据的身份——包括别的企业的、或者同企业但没进这个项目的——
    只要知道 URL 里的两个 ID 就能读到任务标题、负责人和审核人。
    与 `get_project_status()` / `get_task()` 的判定不一致，属于同一事实两条路径两种口径。

    现在与其它读路径统一：先确认项目属于本企业，再确认身份是该项目的有效成员。
    """
    proj = conn.execute(
        text("SELECT organization_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one_or_none()
    if proj is None:
        raise CubeError("NOT_FOUND", "项目不存在")
    require_org(conn, principal, proj.organization_id)

    ms = conn.execute(
        text("SELECT milestone_id FROM milestones WHERE milestone_id = :m AND project_id = :p"),
        {"m": milestone_id, "p": project_id},
    ).one_or_none()
    if ms is None:
        raise CubeError("NOT_FOUND", "里程碑不存在")

    # 读可见性：有分工才看得到（成员资格 ≠ 实际参与，2026-11-16 修正）。
    if not can_view_project(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，或在该项目没有分工")

    rows = conn.execute(
        text(
            """
            SELECT t.task_id, t.title, t.status, t.created_at, t.objective,
                   t.assigned_actor_id,
                   (SELECT a.name FROM actors a
                     WHERE a.actor_id = t.assigned_actor_id) AS assigned_actor_name,
                   (SELECT count(*) FROM reviews r
                     JOIN submissions s2 ON s2.submission_id = r.submission_id
                     WHERE s2.task_id = t.task_id AND r.decision = 'reject') AS rework_count
            FROM tasks t WHERE t.milestone_id = :m ORDER BY t.created_at
            """
        ),
        {"m": milestone_id},
    ).all()

    out = []
    for r in rows:
        resp = conn.execute(
            text("SELECT ta.actor_id, a.name AS actor_name FROM task_assignments ta "
                 "LEFT JOIN actors a ON a.actor_id = ta.actor_id "
                 "WHERE ta.task_id = :t "
                 "AND ta.role = 'responsible' AND ta.revoked_at IS NULL LIMIT 1"),
            {"t": r.task_id},
        ).one_or_none()
        rev = conn.execute(
            text("SELECT ta.actor_id, a.name AS actor_name FROM task_assignments ta "
                 "LEFT JOIN actors a ON a.actor_id = ta.actor_id "
                 "WHERE ta.task_id = :t "
                 "AND ta.role = 'reviewer' AND ta.revoked_at IS NULL LIMIT 1"),
            {"t": r.task_id},
        ).one_or_none()
        out.append({
            "task_id": r.task_id, "title": r.title, "status": r.status,
            # 看板的里程碑轨迹要一句话说明这一段在做什么。
            # 里程碑本身没有描述字段，用这一阶段第一条任务的真实目标顶上，
            # 不编造说明，也不新造字段。
            "objective": r.objective,
            "responsible": resp.actor_id if resp is not None else None,
            "responsible_name": resp.actor_name if resp is not None else None,
            # 点名与责任分开：点名=这条只归他领，还没领就不算责任落名。
            "assigned_actor_id": r.assigned_actor_id,
            "assigned_actor_name": r.assigned_actor_name,
            # 被退回过几次：详情页据此说明「返工要按审核记录里的意见改」。
            "rework_count": r.rework_count,
            "reviewer": rev.actor_id if rev is not None else None,
            "reviewer_name": rev.actor_name if rev is not None else None,
        })
    return {"milestone_id": milestone_id, "tasks": out}


def my_identity(conn: Any, principal: Principal) -> dict:
    """当前身份与真实能力位。看板据此显示我是谁、我能做什么。"""
    roles = [
        r.role for r in conn.execute(
            text("SELECT role FROM access_grants WHERE actor_id = :a AND organization_id = :o "
                 "AND revoked_at IS NULL"),
            {"a": principal.actor_id, "o": principal.organization_id},
        ).all()
    ]
    # 知识确认权：**既看组织角色位，也看实际生效的知识授权**（knowledge_grants）。
    # 以前只看 access_grants 里的 knowledge_confirmer 角色位，而那个角色位**没人持有**；
    # 于是持有知识空间 can_confirm 的身份，自述却是「不能确认知识」——
    # 自述与实际权限不一致，角色指南与看板会照这句自述误导人（知识管理员就是这种情况：
    # 它在「示例公司 · 公司知识」上确有 can_confirm，能列出待确认候选，自述却说 false）。
    # 这里只让**自述说真话**，不新增、不放大任何授权：仍以 knowledge_grants 的有效行为准。
    has_knowledge_grant = conn.execute(
        text("SELECT 1 FROM knowledge_grants WHERE actor_id = :a AND organization_id = :o "
             "AND can_confirm IS TRUE AND revoked_at IS NULL LIMIT 1"),
        {"a": principal.actor_id, "o": principal.organization_id},
    ).one_or_none() is not None
    # 2026-12-26：知识管理员岗位（template_key=knowledge_admin）在岗即具有标准公司知识确认权，
    # 与显式 knowledge_grants 独立；自述与真实服务端判定同源，不因撤岗而撤销独立显式授权。
    has_knowledge_workstation = principal.actor_id in _kn.knowledge_admin_workstation_actor_ids(
        conn, principal.organization_id)
    # 「能不能自己查数据库原始行」也属自述的一部分（2026-11-28 新增）：
    # 拿这个位的人能调 run_readonly_query（仍只限 SELECT、仍限本企业）。
    has_data_reader = conn.execute(
        text("SELECT 1 FROM access_grants WHERE actor_id = :a AND organization_id = :o "
             "AND role = 'data_reader' AND revoked_at IS NULL LIMIT 1"),
        {"a": principal.actor_id, "o": principal.organization_id},
    ).one_or_none() is not None
    return {
        "actor_id": principal.actor_id,
        "kind": principal.kind,
        "acting_for": principal.acting_for,
        "is_admin": principal.is_admin,
        "roles": sorted(set(roles)),
        "can_assign": principal.is_admin or "project_publisher" in roles,
        "can_confirm_knowledge": (
            "knowledge_confirmer" in roles or principal.is_admin
            or has_knowledge_grant or has_knowledge_workstation
        ),
        "can_read_data": (
            "data_reader" in roles or principal.is_admin or has_data_reader
        ),
    }


def _evidence_row(conn: Any, evidence_id: str) -> Any:
    return conn.execute(
        text(
            """
            SELECT e.evidence_id, e.organization_id, e.byte_size, e.content_hash,
                   e.created_at, e.storage_path, e.uploaded_by, e.original_filename
            FROM evidence_objects e WHERE e.evidence_id = :e
            """
        ),
        {"e": evidence_id},
    ).one_or_none()


def _evidence_readable(conn: Any, principal: Principal, row: Any) -> bool:
    """谁能读这份原件。**三条口径，任一成立即可读**：

    1. **上传者本人**；
    2. **对引用它的任务有真实关系的人**（2026-11-16 修正）：
       提交人 / 该任务的有效审核人 / 项目负责人（owner·manager）；
    3. **它已被公司知识收录**（2026-11-02 新增）：存在一条当前身份有权看到的
       已确认知识条目，其 source 指向这份原件。

    第 3 条解决的是一个真实死锁：任务要求写着「逐份读完这 8 份原件（evidence_id=…）」，
    但员工侧既没有读原件的工具，也没有读原件的权限——等于给了一张废纸。
    资料进了公司知识库之后，成员就能读到原件本身。

    ── 2026-11-16 修正（A：正文与原件必须是同一份判据）──────────────────
    原来第 2 条是「**能看到引用它的任务的人**」——只要能读那条任务（=项目成员）
    就能读这份原件。于是同一个人、同一份材料出现两条相反的结论：
    `read_submission_content`（正文）被拒，`read_evidence_content`（原件）放行。
    **两者读的是同一份字节**，门禁必须同一份，否则「正文读不到、原件读得到」
    会被当成漏洞反复上报。

    现在第 2 条与 `_authorized_submission` 的收窄**完全对齐**：
    提交人 / 该任务有效审核人 / 项目 owner·manager。
    「只是项目成员、但与这条任务没有关系」的人，两条路都读不到。

    **收窄**：没有进知识库的成果**不因此放宽**。个人提交的私密成果、
    别人的个人空间里的东西，仍按前两条判定。
    """
    # ② 对引用它的任务有真实关系（与 _authorized_submission 同一份判据）
    rel = conn.execute(
        text(
            """
            SELECT s.submitted_by, t.task_id
            FROM submissions s
            JOIN tasks t ON t.task_id = s.task_id
            WHERE s.evidence_id = :e
            """
        ),
        {"e": row.evidence_id},
    ).all()
    # ① 上传者本人：若这份原件**已被任务引用**（= 属于某个项目的成果），
    #    还要看他在那个项目里还有没有资格——撤权后不能只凭「我上传过」继续读这个项目的东西；
    #    没有任何任务引用的独立原件，仍归上传者本人。
    if principal.actor_id == row.uploaded_by:
        if not rel:
            return True
        if any(
            is_project_member(
                conn, principal.actor_id,
                _project_id_of_task(conn, _load_task(conn, r.task_id)),
            )
            for r in rel
        ):
            return True
    for r in rel:
        project_id = _project_id_of_task(conn, _load_task(conn, r.task_id))
        # 撤权立即生效：不再是该项目的有效成员，就不能只凭**历史责任**
        # （当初提过、交过、审过）继续读这份原件——撤权后读取也要断。
        # 两条**独立授权**不受影响：上传者本人、以及已被公司知识收录的公共知识。
        if not is_project_member(conn, principal.actor_id, project_id):
            continue
        if r.submitted_by == principal.actor_id:
            return True
        if _is_valid_reviewer(conn, r.task_id, principal.actor_id):
            return True
        if project_role(conn, principal.actor_id, project_id) in ("owner", "manager"):
            return True
        # 执行人本人：任务已经派给他/他已领了这条活，成果内容他要能看。
        if _is_valid_responsible(conn, r.task_id, principal.actor_id):
            return True
    # ③ 已被公司知识收录
    from .knowledge import evidence_referenced_by_visible_item
    return evidence_referenced_by_visible_item(conn, principal, row.evidence_id)


def get_evidence(conn: Any, principal: Principal, evidence_id: str) -> dict:
    """查看成果信息。受控：跨组织/越权一律拒绝。

    返回元数据而不是裸链接——原件正文另走带鉴权的下载接口。
    """
    row = _evidence_row(conn, evidence_id)
    if row is None:
        raise CubeError("NOT_FOUND", "成果不存在")
    require_org(conn, principal, row.organization_id)

    if not _evidence_readable(conn, principal, row):
        raise CubeError("FORBIDDEN", "无权查看该成果")

    audit(conn, principal, "view_evidence", evidence_id)
    return {
        "evidence_id": row.evidence_id, "byte_size": row.byte_size,
        "content_hash": row.content_hash, "uploaded_by": row.uploaded_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def read_evidence_content(conn: Any, principal: Principal, evidence_id: str,
                          offset: int | None = None,
                          max_bytes: int | None = None) -> dict:
    """读一份**原件**的正文（受控、可分段）。

    2026-11-02 新增。之前 MCP 工具面里**没有任何读证据原件的工具**：
    任务要求里写着「逐份读完这 8 份原件（evidence_id=…）」，
    员工侧却既没有工具、也没有权限去读——等于给了张废纸。

    授权与 get_evidence **完全同一套**（_evidence_readable）：
      · 上传者本人；
      · 能看到引用它的任务的人；
      · 它已被公司知识收录（公司成员可读）。

    分段读取（与 read_submission_content 同一套形状）：
      · **不传 offset**：≤上限返回全文；超限明确拒绝并告诉怎么分段，
        不返回断件、也不假装读完了；
      · **传 offset**：返回一段，带出 offset / returned_bytes / total_bytes /
        next_offset / has_more / content_is_complete；
      · 按 UTF-8 **字符边界**切，不会把一个中文字切在两段之间。

    哈希校验不放宽：落盘内容与登记哈希不符一律拒（EVIDENCE_TAMPERED）。
    """
    settings = _SETTINGS.get("settings")
    if settings is None:
        raise CubeError("MISSING_EVIDENCE", "服务端未配置证据存储，无法读取原件")

    row = _evidence_row(conn, evidence_id)
    if row is None:
        raise CubeError("NOT_FOUND", "成果不存在")
    require_org(conn, principal, row.organization_id)
    if not _evidence_readable(conn, principal, row):
        raise CubeError("FORBIDDEN", "无权查看该成果")

    from . import evidence as _ev
    from . import config_store as _cfg
    # ★ 2026-11-28 补：`_orig` 之前只在前一个函数里局部导入过（service.py:4040），
    #   这个函数用到 `_orig.MAX_ORIGINAL_BYTES` 却没导入 ⇒ 一调就
    #   NameError: name '_orig' is not defined。
    #   一直没被发现，是因为这条路径**从没被真正跑过**：
    #   既有测试只断言 audit 记录（test_b02_v137_evidence_read.py:194），
    #   没有一个测试真的调 read_evidence_content 把内容读出来。
    from . import originals as _orig

    _max_content = _cfg.get_int(conn, principal.organization_id,
                                "evidence.max_content_bytes", _MAX_CONTENT_BYTES)
    _max_original = _cfg.get_int(conn, principal.organization_id,
                                 "evidence.max_original_bytes",
                                 _orig.MAX_ORIGINAL_BYTES)

    if offset is None:
        try:
            raw = _ev.read_evidence(settings.evidence_root, row.organization_id,
                                    row.evidence_id, row.storage_path,
                                    expected_hash=row.content_hash,
                                    max_bytes=_max_content)
        except CubeError as exc:
            if exc.code == "UNSUPPORTED_EVIDENCE":
                raise CubeError(
                    "UNSUPPORTED_EVIDENCE",
                    f"这份原件超过 {_max_content} 字节，单次不返回全文。"
                    f"请改用分段读取：带 offset=0 再调一次（单次最多 "
                    f"{_MAX_CHUNK_BYTES} 字节），再按返回的 next_offset 逐段续读。",
                )
            raise
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise CubeError(
                "UNSUPPORTED_EVIDENCE",
                "这份原件不是纯文本（可能是图片或二进制），当前不支持读正文。",
            )
        audit(conn, principal, "read_evidence_content", evidence_id)
        return {
            "evidence_id": row.evidence_id,
            "original_filename": row.original_filename,
            "content_hash": row.content_hash,
            "byte_size": row.byte_size,
            "offset": 0,
            "returned_bytes": len(raw),
            "total_bytes": len(raw),
            "next_offset": None,
            "has_more": False,
            "content_is_complete": True,
            "content": content,
        }

    chunk = _ev.read_evidence_chunk(settings.evidence_root, row.organization_id,
                                     row.evidence_id, row.storage_path,
                                     expected_hash=row.content_hash,
                                     offset=int(offset),
                                     max_bytes=max_bytes)
    # 整篇必须是纯文本：二进制/图片不因为分段就能读出半截文字
    if not chunk["is_text"]:
        raise CubeError(
            "UNSUPPORTED_EVIDENCE",
            "这份原件不是纯文本（可能是图片或二进制），当前不支持读正文。",
        )
    raw = chunk["data"]
    start = chunk["offset"]
    total = chunk["total_bytes"]
    # 起点必须落在字符边界上：否则段末解码会炸，拼接也会错位
    if raw and not _is_utf8_char_start(raw[0]):
        raise CubeError(
            "INVALID_ARGUMENT",
            "offset 不在 UTF-8 字符边界上；请用上一次返回的 next_offset 续读。",
        )
    # 段末回退到字符边界：不能把一个中文字切在两段之间
    end_local = _trim_utf8_tail(raw)
    if raw and end_local == 0:
        need = _utf8_char_len(raw[0])
        raise CubeError(
            "INVALID_ARGUMENT",
            f"max_bytes 太小：这一段放不下一个完整字符（该字符需要 {need} 字节）。"
            f"请把 max_bytes 调到至少 {need} 字节后重试。",
        )
    content = raw[:end_local].decode("utf-8")
    end = start + end_local
    has_more = end < total
    audit(conn, principal, "read_evidence_content", evidence_id)
    return {
        "evidence_id": row.evidence_id,
        "original_filename": row.original_filename,
        "content_hash": row.content_hash,
        "byte_size": row.byte_size,
        "offset": start,
        "returned_bytes": end_local,
        "total_bytes": total,
        # next_offset 用**回退后**的字符边界位置：客户端按它续读才不会错位
        "next_offset": end if has_more else None,
        "has_more": has_more,
        "content_is_complete": not has_more and start == 0,
        "content": content,
    }


# 审计动作 → 看板上的中文说法。看板只展示已有真实动态，
# 不新建「全组织监督平台」，所以这里只是把既有 action 翻成人话。
_ACTIVITY_TEXT = {
    "submit_result": "交了成果",
    "review_submission": "审核了成果",
    "claim_task": "领了任务",
    "save_progress": "更新了任务进展",
    "handover": "交接了任务",
    "assign": "安排了分工",
    "cancel_task": "取消了任务",
    "ask_task_question": "提了问题",
    "answer_task_question": "回答了问题",
    "propose_task_learning": "提了经验候选",
    "confirm_task_learning": "确认了经验",
    # 审计里实际落库的动作名是下面这批；原来只翻了「计划/任务」那一族，
    # 没翻的会被看板整条跳过——Owner 看不到自己刚做的事。
    "ask_question": "提了问题",
    "answer_question": "回答了问题",
    "propose_knowledge_candidate": "提了经验候选",
    "confirm_knowledge": "确认了经验",
    "reject_knowledge_candidate": "驳回了经验候选",
    "grant_knowledge": "授权了知识",
    "revoke_knowledge": "撤销了知识授权",
    "set_knowledge_aliases": "改了知识别名",
    "add_project_member": "加了项目成员",
    "revoke_project_member": "撤了项目成员",
    "upload_evidence": "上传了证据",
    "issue_credential": "签发了工具连接",
    "revoke_credential": "撤销了工具连接",
    "revoke_connection": "撤销了工具连接",
    "change_password": "改了密码",
    "update_workstation": "改了工位标准",
    "resume_task": "恢复了任务",
    "save_personal_note": "存了便签",
    "create_draft": "拟了计划草案",
    "edit_draft": "改了计划草案",
    "set_draft_reviewer": "指定了计划审核人",
    "review_plan": "审核了计划",
    "publish_draft": "发布了计划",
    "create_project_change": "提了要求变更",
    "edit_project_change": "改了要求变更",
    "apply_project_change": "应用了要求变更",
    "create_workstation": "建了工位",
    "assign_workstation": "安排了工位",
    "revoke_workstation": "撤了工位授权",
    "handover_workstation": "交接了工位",
    "create_employee": "登记了员工",
    "update_employee": "改了员工资料",
    "create_project": "建了项目",
}

# 看板图标分类（前端按 kind 选图标，不显示内部枚举）
_ACTIVITY_KIND = {
    "submit_result": "doc", "review_submission": "doc", "review_plan": "doc",
    "ask_task_question": "chat", "answer_task_question": "chat",
    "propose_task_learning": "chat", "confirm_task_learning": "chat",
    "claim_task": "task", "save_progress": "task", "handover": "task",
    "assign": "task", "cancel_task": "task",
}


def recent_activity(conn: Any, principal: Principal, limit: int = 12) -> dict:
    """看板右侧「最新动态」。

    数据来自**已有**的 audit_events，不新建审计平台。
    可见范围：本人做的动作 + 本人是有效成员的项目里的动作。
    范围之外的条目直接不返回——不是靠前端藏。
    """
    limit = max(1, min(int(limit or 12), 50))
    rows = conn.execute(
        text(
            """
            -- submit_result / review_submission 的审计 target_id 是**提交记录号**，
            -- 不是任务号：原来只按 target_id join tasks，join 不上 →
            -- 返回的 task_id 为空 → 首页「近期成果」把真实成果全过滤掉，
            -- 显示成「还没有提交过的成果」。
            -- 审计 detail 里本来就记着 task_id，用它补一次 join。
            -- **可见范围不变**：下面 WHERE 里的 p 仍然只由 t 决定，
            -- 补出来的 t2/p2 只用来取标题与项目名，不参与范围判定。
            SELECT a.audit_id, a.action, a.target_id, a.created_at, a.actor_id,
                   ac.name AS actor_name,
                   t.title AS task_title, t.task_id,
                   t2.task_id AS detail_task_id, t2.title AS detail_task_title,
                   p.project_id, p.name AS project_name,
                   p2.project_id AS detail_project_id, p2.name AS detail_project_name
            FROM audit_events a
            LEFT JOIN actors ac ON ac.actor_id = a.actor_id
            -- 主连接 t 也必须跟同一套可见性（#468 独立评审 4.5 FAIL 的根因）。
            -- 原来这里是 `LEFT JOIN tasks t ON t.task_id = a.target_id`：
            -- 拿的是任务的**实时当前值**，**没有任何当前成员校验** →
            -- 「先提交成果/先写进展、后被撤销项目资格」的人，
            -- 撤权后仍能从活动流里读到那个任务/项目的**实时标题与实时 ID**。
            -- 这与 `get_task` 的判定不一致——不是有效成员时 get_task 直接 403。
            -- 加上与 t2 **同款**的 EXISTS 守卫后：
            --   不是有效成员 → t 空 → m 空 → p 空
            --     → 实时 task_title / task_id / project_name / project_id 一并为空；
            --   **动作行本身仍在**（WHERE 的 `a.actor_id = :aid` 分支一个字不动），
            --     **历史一条不删**；
            --   是有效成员 → EXISTS 成立 → t/p 正常 join
            --     → WHERE 第二分支照常成立 → 其他有权成员在同项目的动态照常可见。
            -- 守卫口径与 `_require_project_access` / `get_task` 的「有效成员」一致，
            -- **权限模型没改**，只是不再多带出读不到的东西。
            LEFT JOIN tasks t ON t.task_id = a.target_id
              AND EXISTS (SELECT 1 FROM milestones m4
                          JOIN project_memberships pm4 ON pm4.project_id = m4.project_id
                          WHERE m4.milestone_id = t.milestone_id
                            AND pm4.actor_id = :aid AND pm4.revoked_at IS NULL)
            -- t2/p2 补出来的**任务标题、项目名与 ID**必须跟随同一套可见性：
            -- 只有当我是该任务所属项目的**有效成员**时才补。
            -- 否则「先提交成果、后被撤销项目资格」的人，仍能从活动流里
            -- 看到那个任务/项目的**实时标题与 ID**——那是补展示带出来的越权，
            -- 不是既有行为。WHERE 里的可见范围一个字不动。
            LEFT JOIN tasks t2 ON t2.task_id = NULLIF(a.detail->>'task_id', '')
              AND EXISTS (SELECT 1 FROM milestones m3
                          JOIN project_memberships pm2 ON pm2.project_id = m3.project_id
                          WHERE m3.milestone_id = t2.milestone_id
                            AND pm2.actor_id = :aid AND pm2.revoked_at IS NULL)
            LEFT JOIN milestones m ON m.milestone_id = t.milestone_id
            LEFT JOIN projects p ON p.project_id = m.project_id
            LEFT JOIN milestones m2 ON m2.milestone_id = t2.milestone_id
            LEFT JOIN projects p2 ON p2.project_id = m2.project_id
            WHERE a.organization_id = :oid
              AND (
                a.actor_id = :aid
                OR p.project_id IN (
                    SELECT project_id FROM project_memberships
                    WHERE actor_id = :aid AND revoked_at IS NULL
                )
              )
            ORDER BY a.created_at DESC
            LIMIT :n
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id, "n": limit},
    ).all()

    out = []
    for r in rows:
        text_label = _ACTIVITY_TEXT.get(r.action)
        if not text_label:
            # 认不出来的审计动作不硬翻：宁可少一条，也不给看板塞看不懂的词
            continue
        out.append({
            "kind": _ACTIVITY_KIND.get(r.action, "task"),
            "action": r.action,
            "text": text_label,
            "actor_id": r.actor_id,
            # 给人看的名字，不给内部 ID。名字为空（身份已删）时才退回 ID。
            "actor_name": r.actor_name,
            "at": r.created_at.isoformat() if r.created_at else None,
            # task_id 取不到时用审计 detail 里记的那个补上（见上面 SQL 注释）。
            "task_id": r.task_id or r.detail_task_id,
            "task_title": r.task_title or r.detail_task_title,
            "project_id": r.project_id or r.detail_project_id,
            "project_name": r.project_name or r.detail_project_name,
        })
    return {"activity": out}


def list_projects(conn: Any, principal: Principal, include_archived: bool = False) -> dict:
    """当前身份可见的项目清单。只列真实存在且本人是成员的项目。

    `include_archived=False`（默认）**排除已归档项目**：
    看板默认只显示还在进行中的项目，归档的项目要显式勾「含已归档」才看得到。
    HTTP 与 MCP 同名同默认值，不出现「网页看得到、AI 看不到」的分叉。
    原进度算法一个字不改（取消不算验收，progress_percent 仍只按 accepted 计）。
    """
    rows = conn.execute(
        text(
            """
            SELECT p.project_id, p.name, p.version,
                   (SELECT d.payload->>'objective' FROM project_drafts d
                     WHERE d.draft_id = p.source_draft_id) AS objective,
                   p.created_at, p.project_kind, p.expected_end_date,
                   p.archived_at, p.archived_by, p.archived_reason,
                   pm.role AS my_role,
                   count(t.task_id) AS total,
                   count(t.task_id) FILTER (WHERE t.status = 'accepted') AS accepted,
                   count(t.task_id) FILTER (WHERE t.status = 'review') AS pending_review,
                   count(t.task_id) FILTER (WHERE t.status = 'in_progress') AS in_progress,
                   count(t.task_id) FILTER (WHERE t.status = 'blocked') AS blocked,
                   -- 参与人员（2026-11-27 加）：项目卡片上要能看出「有谁在做」。
                   -- 只给**有效**成员（没撤销的），按人统计不重复。
                   (SELECT count(DISTINCT pm2.actor_id)
                      FROM project_memberships pm2
                     WHERE pm2.project_id = p.project_id AND pm2.revoked_at IS NULL) AS member_count,
                   -- 最近参与的几个人名，卡片上直接显示，不用点进去才知道找谁。
                   (SELECT string_agg(x.nm, '、' ORDER BY x.nm)
                      FROM (SELECT DISTINCT a2.name AS nm
                              FROM project_memberships pm3
                              JOIN actors a2 ON a2.actor_id = pm3.actor_id
                             WHERE pm3.project_id = p.project_id
                               AND pm3.revoked_at IS NULL
                               AND a2.active = TRUE
                             LIMIT 6) x) AS member_names,
                   -- 实际结束时间（2026-11-27 加）：库里**没有**这个字段，
                   -- 按「最后一个任务被验收通过的时间」推算——项目做完了，
                   -- 就是最后一件活验收的那一刻。还有未完成任务时为 NULL。
                   (SELECT max(rv.created_at)
                      FROM tasks t4
                      JOIN milestones m4 ON m4.milestone_id = t4.milestone_id
                      JOIN submissions s4 ON s4.task_id = t4.task_id
                      JOIN reviews rv ON rv.submission_id = s4.submission_id AND rv.decision = 'accept'
                     WHERE m4.project_id = p.project_id) AS actual_end_at,
                   (SELECT count(*)
                      FROM tasks t5
                      JOIN milestones m5 ON m5.milestone_id = t5.milestone_id
                     WHERE m5.project_id = p.project_id
                       AND t5.status NOT IN ('accepted', 'cancelled')) AS unfinished_count
            FROM projects p
            JOIN project_memberships pm ON pm.project_id = p.project_id
            LEFT JOIN milestones m ON m.project_id = p.project_id
            LEFT JOIN tasks t ON t.milestone_id = m.milestone_id
            WHERE p.organization_id = :oid AND pm.actor_id = :aid AND pm.revoked_at IS NULL
              AND (CAST(:include_archived AS boolean) OR p.archived_at IS NULL)
              -- 「有分工才看得到项目」（2026-11-16 佳姐可见性核查后修正）。
              -- 成员资格 ≠ 实际参与：publish_draft 会把未点名工位任务的有效承担者
              -- 自动补进成员表，于是零分工的真人也会出现在别人的项目列表里。
              -- 例外：项目负责人 / 管理员恒可见（他们要看全貌）。
              AND (
                    pm.role IN ('owner', 'manager')
                    OR EXISTS (
                        SELECT 1
                        FROM task_assignments ta
                        JOIN tasks t2 ON t2.task_id = ta.task_id
                        JOIN milestones m2 ON m2.milestone_id = t2.milestone_id
                        WHERE m2.project_id = p.project_id AND ta.actor_id = :aid
                          AND ta.revoked_at IS NULL
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM tasks t3
                        JOIN milestones m3 ON m3.milestone_id = t3.milestone_id
                        WHERE m3.project_id = p.project_id AND t3.assigned_actor_id = :aid
                    )
              )
            GROUP BY p.project_id, p.name, p.version, p.created_at,
                     p.project_kind, p.expected_end_date,
                     p.archived_at, p.archived_by, p.archived_reason, pm.role
            ORDER BY p.created_at DESC
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id,
         "include_archived": bool(include_archived)},
    ).all()
    return {
        "projects": [
            {
                "project_id": r.project_id, "name": r.name, "version": r.version,
                # UI V1.2：项目目标（来源草案冻结的原文；历史项目为空时页面不编造）。
                "objective": r.objective,
                # 创建时间 = 项目最初建起来的时间，不是最近一次改动的时间。
                "created_at": r.created_at.isoformat() if r.created_at else None,
                # project_kind 为 null = 历史项目未登记，保持原样不回填。
                "project_kind": r.project_kind,
                "expected_end_date": r.expected_end_date.isoformat() if r.expected_end_date else None,
                # 归档状态：**判据只有 archived_at 一个**（非空＝已归档）。
                "archived": r.archived_at is not None,
                "archived_at": r.archived_at.isoformat() if r.archived_at else None,
                "archived_by": r.archived_by,
                "archived_reason": r.archived_reason,
                # 我在这个项目里的角色（读自成员表）。界面据此决定要不要显示
                # 归档／恢复入口；**真正的权限判定在后端**，这里只是不给无权的人一个
                # 「点了没用的按钮」。
                "my_role": r.my_role,
                "total": r.total, "accepted": r.accepted,
                "pending_review": r.pending_review, "in_progress": r.in_progress,
                "blocked": r.blocked,
                # 参与人员：人数 + 前几个人名。卡片上直接看出「有谁在做」。
                "member_count": r.member_count or 0,
                "member_names": r.member_names or "",
                # 实际结束时间：库里没有这个字段，按最后一个任务验收时刻推算。
                # 还有未完成任务（非 accepted/cancelled）时为 NULL——
                # 项目没做完就不该有「实际结束」这个时间。
                "actual_end_at": (
                    r.actual_end_at.isoformat()
                    if r.actual_end_at and not (r.unfinished_count or 0) else None
                ),
                "unfinished_task_count": r.unfinished_count or 0,
                # 进度只按真实审核通过计算，不由任何一方自报
                "progress_percent": round(100 * r.accepted / r.total) if r.total else 0,
            }
            for r in rows
        ]
    }


def list_authorized_knowledge_spaces(conn: Any, principal: Principal) -> dict:
    """列出当前身份**有权访问**的知识空间（**只读**）。

    授权口径与 `knowledge.search` **同一套**，不是「默认全给」：
    逐空间判定，与 `knowledge._item_visible` 的条目级判定一一对应——
      1. 本人是空间所有人；
      2. 本人是企业管理员；
      3. 公司公共空间 + 本人持有效组织成员及以上授权
         （与 knowledge 的「公司空间对公司成员默认可读」一致）；
      4. 本人持该空间的**有效** knowledge_grant（不限能力位——能读就行）；
      5. 本人持该空间内**某个条目**的有效 knowledge_grant
         （条目级授权也是「有权访问这个空间」）。

    边界：
    - **只读**：不新建空间、不改任何条目、不写任何业务数据；
    - **不默认授权**：列不出来的空间就是无权访问，不是「暂时没列」；
    - 跨数据域一律看不到（组织不匹配直接不在结果里）。

    个人空间（v1.1.2 补修）：
    `knowledge._item_visible` 的顺序是**先排除他人 personal，再谈 admin/grant**。
    本查询原来把 admin 与 grant 写成 OR 条件，**绕过了这条本人边界**——
    结果是管理员或只获单条授权的身份能列出**他人的个人空间**。
    现在个人空间严格只对本人可见：他人 personal 空间对普通身份与管理员**都不列**。

    条目级授权与空间级授权**分清**：
    只拿到空间内**某一条**知识授权的身份，不因此拿到整个空间的可见性，
    所以**不返回该空间的条目总数**（`item_count` 已去掉）——
    报一个含未授权条目的总数，等于用总数侧漏未授权内容的存在。
    """
    # 管理权判定直接写成 SQL 字面量（TRUE/FALSE），
    # 不用布尔绑定参数——那条路径在 text() 下没有类型上下文，PG 会拒绝。
    admin_flag = "TRUE" if principal.is_admin else "FALSE"
    rows = conn.execute(
        text(
            f"""
            SELECT s.space_id, s.space_type, s.name, s.owner_actor_id, s.project_id,
                   s.created_at, s.archived_at
            FROM knowledge_spaces s
            WHERE s.organization_id = :oid
              AND (s.space_type <> 'personal' OR s.owner_actor_id = :aid)
              AND (
                    s.owner_actor_id = :aid
                 OR {admin_flag}
                 OR (s.space_type = 'company' AND EXISTS (
                        SELECT 1 FROM access_grants g
                        WHERE g.actor_id = :aid AND g.organization_id = :oid
                          AND g.role IN ('member', 'manager', 'knowledge_confirmer',
                                         'project_publisher')
                          AND g.revoked_at IS NULL))
                 OR EXISTS (SELECT 1 FROM knowledge_grants kg
                             WHERE kg.actor_id = :aid AND kg.organization_id = :oid
                               AND kg.revoked_at IS NULL
                               AND kg.space_id = s.space_id)
                 OR EXISTS (SELECT 1 FROM knowledge_grants kg
                             JOIN knowledge_items i ON i.item_id = kg.item_id
                             WHERE kg.actor_id = :aid AND kg.organization_id = :oid
                               AND kg.revoked_at IS NULL AND i.space_id = s.space_id)
              )
            ORDER BY s.space_type, s.name
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id},
    ).all()
    return {
        "actor_id": principal.actor_id,
        "spaces": [
            {
                "space_id": r.space_id,
                "space_type": r.space_type,
                "name": r.name,
                "owner_actor_id": r.owner_actor_id,
                "project_id": r.project_id,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                # 归档状态：只读冻结，可恢复（2026-11-16 P3-2）
                "archived": r.archived_at is not None,
                "archived_at": r.archived_at.isoformat() if r.archived_at else None,
            }
            for r in rows
        ],
    }


def my_pending(conn: Any, principal: Principal,
               include_archived: bool = False) -> dict:
    """需要当前身份处理的事项。待审核任务排最前，其次是待我领取的。

    **归档项目的任务不进默认待办**（2026-10-31 展示一致性修复）：
    与 `list_projects` / `list_my_tasks` / `my_worklist` **同一口径**——
    默认 `include_archived=False` 排除；显式传 `include_archived=True` 才带上，
    并标明归档状态（`project_archived` / 归档时间 / 归档原因）。
    **历史记录一条不删，仍然可查，只是不再冒充「当前在办」。**

    撤权一致性（独立复测 #468 第二轮报告 A / B）：
    `pending_reviews` 原来只按 `task_assignments` 的未撤销 reviewer 记录过滤。
    把人从 `project_memberships` 撤掉之后，这条 reviewer 记录还在，
    于是被撤权的人照样能在待办里读到任务标题、提交摘要、提交人、证据 hash 和项目名。
    现在与 `claimable_tasks` 同口径，必须是该项目的**有效成员**才可见。
    """
    reviews = conn.execute(
        text(
            f"""
            SELECT s.submission_id, s.task_id, t.title AS task_title,
                   s.summary, s.submitted_by, a.name AS submitted_by_name,
                   s.evidence_id, s.evidence_hash, s.evidence_version,
                   p.project_id, p.name AS project_name,
                   p.archived_at AS project_archived_at,
                   p.archived_reason AS project_archived_reason
            FROM submissions s
            JOIN tasks t ON t.task_id = s.task_id
            JOIN milestones m ON m.milestone_id = t.milestone_id
            JOIN projects p ON p.project_id = m.project_id
            JOIN project_memberships pm ON pm.project_id = p.project_id
                 AND pm.actor_id = :aid AND pm.revoked_at IS NULL
            LEFT JOIN actors a ON a.actor_id = s.submitted_by
            WHERE s.organization_id = :oid AND t.status = 'review'
              AND {_am_reviewer_sql()}
              AND (CAST(:include_archived AS boolean) OR p.archived_at IS NULL)
              AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.submission_id = s.submission_id)
              -- 撤回（submission_withdrawals）是独立事件，被撤回的原提交仍为「未审」，
              -- 若不显式排除，撤回后重提时旧提交还会挂在待审列表里冒充当前有效提交。
              AND NOT EXISTS (SELECT 1 FROM submission_withdrawals w
                              WHERE w.submission_id = s.submission_id)
            ORDER BY s.created_at DESC
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id,
         "include_archived": bool(include_archived)},
    ).all()

    # 与 my_worklist **同一份**待领口径：**直接取 my_worklist 的 claimable**，
    # 不在这里另写一套 SQL —— 两处各写一遍必然漂移（总控 2026-11-14 指出的正是这一点：
    # 「my_pending 只按项目成员/ready/无responsible 筛选，缺 assigned_actor_id 与有效工位，
    #   未与 my_worklist 同源」）。
    # my_worklist 的判定口径（唯一一份）：status=ready 且无人领取，且
    # （点名给我 **或** 归属我有效工位且没点名别人）。
    # 原来这里另写 SQL 时漏了 assigned_actor_id 与工位口径，
    # 而且 `IN :ws` 传普通 tuple 会被 SQLAlchemy 渲染成非法的 `IN $4`。
    wl = my_worklist(conn, principal, include_archived)
    claimable = wl.get("claimable") or []

    return {
        "pending_reviews": [
            _rw.enrich_pending(conn, principal, "submission", r.submission_id, {
             "submission_id": r.submission_id, "task_id": r.task_id,
             "task_title": r.task_title, "summary": r.summary,
             "submitted_by": r.submitted_by, "submitted_by_name": r.submitted_by_name,
             "evidence_id": r.evidence_id,
             "evidence_hash": r.evidence_hash, "evidence_version": r.evidence_version,
             "project_id": r.project_id, "project_name": r.project_name,
             "project_archived": r.project_archived_at is not None,
             "project_archived_at": (r.project_archived_at.isoformat()
                                     if r.project_archived_at else None),
             "project_archived_reason": r.project_archived_reason})
            for r in reviews
        ],
        "claimable_tasks": [
            {"task_id": r["task_id"], "title": r["title"],
             "project_id": r["project_id"], "project_name": r["project_name"],
             "assigned_actor_id": r.get("assigned_actor_id"),
             "workstation_id": r.get("workstation_id"),
             "project_archived": bool(r.get("project_archived")),
             "project_archived_at": r.get("project_archived_at"),
             "project_archived_reason": r.get("project_archived_reason")}
            for r in claimable
        ],
        "include_archived": bool(include_archived),
    }


def preview_draft(conn: Any, principal: Principal, draft_id: str) -> dict:
    """预览草案。

    预览权：草案所有者、企业管理员，或**当前被指定**的审核人。
    原来只给所有者与管理员，于是被指定审核的人在 MCP 侧能「发现」这份草案
    （list_my_tasks 的 plan_reviews_pending）、能拿到哈希（list_plan_reviews），
    却**打不开预览**——「指定人发现/预览/评审」这条链在协议层断了一环。
    """
    row = conn.execute(
        text("SELECT draft_id, organization_id, owner_actor_id, reviewer_actor_id, "
             "version, status, payload, "
             "voided_at, voided_by, void_reason, "
             "assignment_confirmed_by, assignment_confirmed_at, assignment_confirmed_version, "
             "project_authorized_by, project_authorized_at, project_authorized_version, "
             "drafted_by, authorizer_actor_id "
             "FROM project_drafts WHERE draft_id = :d"),
        {"d": draft_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "草案不存在")
    require_org(conn, principal, row.organization_id)
    if (row.owner_actor_id != principal.actor_id
            and row.reviewer_actor_id != principal.actor_id
            and row.authorizer_actor_id != principal.actor_id
            and not principal.is_admin):
        raise CubeError("FORBIDDEN",
                       "只有草案所有者、当前指定审核人、授权方或管理员可预览")
    # A 组：作废后**正文仍然可读**（合同：保留正文、旧版本/审核/审计，按原权限可读）。
    # 读侧不设 draft 闸门，只把状态如实告诉调用方，由界面显示「已作废」。
    return {"draft_id": draft_id, "version": row.version, "status": row.status,
            "owner_actor_id": row.owner_actor_id,
            "reviewer_actor_id": row.reviewer_actor_id,
            "voided_at": row.voided_at.isoformat() if row.voided_at else None,
            "voided_by": row.voided_by,
            "void_reason": row.void_reason,
            # 内容哈希由服务端现读现算，客户端不自报。
            "content_hash": content_hash(draft_snapshot(row)),
            "payload": row.payload,
            # 逐条任务**实际**写明的审核安排。发布校验要求每条任务写明审核人，
            # 预览就必须把这份分工摊开——独立计划评审才看得见「谁审哪条」，
            # 而不是只看到草案层面的一个审核人，发布时才发现缺人。
            # 结构不对的草案在这里给结构化错误（不 500，也不当成空草案）。
            "reviewer_assignment": _task_reviewer_assignments(row.payload),
            # 分工也摊开：谁干几条、哪个里程碑压在同一个人身上。
            # **只提醒不拦** —— 分工是总控的决定权，但要在发布前让他看见。
            "assignment_notes": assignment_notes(row.payload),
            # 分工确认状态：发布前需要老板确认过分工；确认**绑定版本**，改稿即失效。
            "assignment_needs_confirmation": assignment_needs_confirmation(row.payload),
            "assignment_confirmation": assignment_confirmation_state(row),
            # **立项授权状态（硬门禁一）**：发布前需要授权方对**当前版本**做过立项授权。
            # 预览就把这两道门摊开——界面才分得出「独立审核通过」和「老板立项授权」是两件事，
            # 不会把独审通过误当成授权方已批准。与 assignment_confirmation 平行、各自版本绑定。
            "authorization_state": project_authorization_state(row),
            # **当前版本的独立审核状态**（2026-11-27 加）：
            # 界面要能说清「这一步过了没、还等谁审、被退回要不要改」。
            # 原来没有这一项 → 前端只能猜 → 出现「等审核却显示可发布」。
            "plan_review_state": plan_review_state(conn, row),
            # **谁起草、谁授权**：这两个字段是「AI 起草的计划必须由真人确认分工」
            # 的落地依据。起草人只是动笔的那一方，**确认权在授权方**。
            "drafted_by": row.drafted_by,
            "authorizer_actor_id": row.authorizer_actor_id or row.owner_actor_id,
            # 现在就看得见的发布缺项：缺项目名、缺项目类型、一次性项目缺日期……
            # 预览就说清，别让人到发布那一刻才知道。
            "publish_gaps": static_publish_gaps(row.payload),
            # 2026-12-25：逐任务实际前置/顺序/受影响项/输入准备度与风险，评审同源。
            "task_plan": _planning.draft_plan_overview(row.payload, conn, principal)}


def ask_question(conn: Any, principal: Principal, task_id: str, question: str) -> dict:
    task = _load_task(conn, task_id)
    require_org(conn, principal, task.organization_id)
    _assert_native(conn, principal, task)
    _require_project_member(conn, principal.actor_id, _project_id_of_task(conn, task))
    # A 组补修（总控 6457712861）：归档项目**新增提问**也要拒写。
    # 顺序：**权限先判**（无权仍先 403），再判归档状态（INVALID_TRANSITION / 409）。
    # 历史问答**仍然可读**——这里只挡写。
    assert_project_writable(conn, _project_id_of_task(conn, task), "新增提问")
    qid = new_id("q")
    conn.execute(
        text(
            """
            INSERT INTO task_questions (question_id, task_id, organization_id, asked_by, question)
            VALUES (:q, :t, :o, :a, :q_text)
            """
        ),
        {"q": qid, "t": task_id, "o": principal.organization_id, "a": principal.actor_id,
         "q_text": question},
    )
    # 收件箱：有人提问等我答 → 发给有权答复者（项目负责人 + 该任务审核人）。
    # 同事务；提问人自己不收（自己问自己没意义）。
    from . import inbox as _inbox3
    _pid = _project_id_of_task(conn, task)
    _recipients = {
        r.actor_id for r in conn.execute(
            text("SELECT pm.actor_id FROM project_memberships pm "
                 "WHERE pm.project_id = :p AND pm.revoked_at IS NULL "
                 "AND pm.role IN ('owner', 'manager')"),
            {"p": _pid},
        ).all()
    }
    _recipients |= {
        r.actor_id for r in conn.execute(
            text("SELECT actor_id FROM task_assignments WHERE task_id = :t "
                 "AND role = 'reviewer' AND revoked_at IS NULL"),
            {"t": task_id},
        ).all()
    }
    _recipients.discard(principal.actor_id)
    _inbox3.emit_question_asked(
        conn, principal, task=task, recipient_ids=sorted(_recipients),
        project_id=_pid, question_id=qid, question=question,
    )
    audit(conn, principal, "ask_question", task_id, {"question_id": qid})
    return {"question_id": qid, "task_id": task_id, "status": "waiting"}


def answer_question(conn: Any, principal: Principal, question_id: str, answer: str) -> dict:
    """答复任务提问。

    信任链要求（真实实测挖出来的漏洞：这里原本只有「存在 + 同组织」两行检查，
    后果是提问人可以自己答复自己的问题，等于自己给自己批答案）：
    1. 已答复的问题不能再改口——答复是给执行者的正式依据；
    2. **提问人不能答复自己的问题**，哪怕他是管理员；
    3. 答复人必须是有权答复的角色：管理员、项目 owner/manager、或这条任务的指定审核人。
       谁都能插一句「按我说的做」，执行者就不知道听谁的。
    """
    row = conn.execute(
        text("SELECT question_id, task_id, organization_id, asked_by, status "
             "FROM task_questions WHERE question_id = :q"),
        {"q": question_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "提问不存在")
    require_org(conn, principal, row.organization_id)

    if row.status == "answered":
        raise CubeError("INVALID_TRANSITION", "该问题已答复，不能重复答复")

    if row.asked_by == principal.actor_id:
        raise CubeError("FORBIDDEN", "不能答复自己提的问题")

    project_id = _project_id_of_task(conn, _load_task(conn, row.task_id))

    # 撤权后原审核者不得再答复落库（独立复测 #468 第二轮报告 B R3）。
    # 下面 `is_reviewer` 只看 task_assignments，撤权后那条记录还在，
    # 于是被撤权的审核人仍能写下正式答复，而答复是执行者的正式依据。
    # `project_role` 只认未撤销的成员记录，返回 None 即已不是该项目的有效成员。
    role = project_role(conn, principal.actor_id, project_id)
    if not principal.is_admin and role is None:
        raise CubeError("FORBIDDEN", "不是该项目有效成员，操作被拒绝")

    is_reviewer = conn.execute(
        text("SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
             "AND role = 'reviewer' AND revoked_at IS NULL LIMIT 1"),
        {"t": row.task_id, "a": principal.actor_id},
    ).one_or_none() is not None
    # Owner 2026-11-24 口径：谁派的任务找谁。派活人 = 该任务 responsible
    # 角色的 granted_by。撤权后同样不再能答：责任关系带 revoked_at 过滤。
    is_assigner = conn.execute(
        text("SELECT 1 FROM task_assignments WHERE task_id = :t "
             "AND role = 'responsible' AND granted_by = :a AND revoked_at IS NULL LIMIT 1"),
        {"t": row.task_id, "a": principal.actor_id},
    ).one_or_none() is not None
    if not (principal.is_admin or role in ("owner", "manager") or is_reviewer or is_assigner):
        raise CubeError("FORBIDDEN", "只有管理员、项目负责人、该任务审核人或派活人可以答复")

    # A 组补修（总控 6457712861）：归档项目**答复提问**同样拒写。
    # 放在权限判定**之后**：无权仍先 403，归档才给 INVALID_TRANSITION（409）。
    # 历史问答**仍然可读**；恢复项目后这一对写入口照常可用。
    assert_project_writable(conn, project_id, "答复提问")

    conn.execute(
        text("UPDATE task_questions SET answer = :a, answered_by = :by, status = 'answered', "
             "answered_at = now() WHERE question_id = :q"),
        {"a": answer, "by": principal.actor_id, "q": question_id},
    )
    # 收件箱收口：这条提问已经被答复，「等我答」的提醒就该消失。
    from . import inbox as _inbox_q
    _inbox_q.resolve_by_subject(conn, subject_type="question",
                                subject_ids=[question_id], done_action="已答复")
    # 但提问人必须知道答复已经下来了。
    # 原来只关掉「等我答」的提醒，提问人那边什么也没有——
    # 他提的问题往往正是他被卡住的地方，看不到答复就只能反复问或干脆停着。
    # 「推回给人裁决」这件事，只有答复真的回到提问人手上才算落地。
    if row.asked_by and row.asked_by != principal.actor_id:
        _inbox_q.emit_question_answered(
            conn, principal, task=_load_task(conn, row.task_id),
            recipient_actor_id=row.asked_by, project_id=project_id,
            question_id=question_id,
            question=conn.execute(text("SELECT question FROM task_questions "
                                      "WHERE question_id = :q"), {"q": question_id}).scalar() or "",
            answer=answer,
        )
    audit(conn, principal, "answer_question", question_id,
          {"task_id": row.task_id, "asked_by": row.asked_by})
    return {"question_id": question_id, "status": "answered", "answered_by": principal.actor_id}


def my_pending_questions(conn: Any, principal: Principal,
                         include_archived: bool = False) -> dict:
    """待我答复的问题。

    2026-11-11 新增。此前系统里**没有「待我答复」的入口**：提问只挂在任务详情里，
    负责人不逐条翻任务就不知道有人问了问题——2026-11-02~11-06 就有 4 个提问
    挂了 5~9 天没人答。这与「答复能不能改口」无关，是**答复根本没被发现**。

    授权口径与 answer_question **同一套**：管理员 / 项目 owner/manager /
    该任务指定审核人，且必须是该项目的**有效成员**（撤权后立刻不可见）。
    提问人本人看不到自己那条（不能自答自批）。

    waiting_seconds：这条已经等了多久——用来判断是否该催。
    """
    rows = conn.execute(
        text(
            """
            SELECT q.question_id, q.task_id, t.title AS task_title, q.question,
                   q.asked_by, a.name AS asked_by_name, q.created_at,
                   p.project_id, p.name AS project_name,
                   p.archived_at AS project_archived_at
            FROM task_questions q
            JOIN tasks t ON t.task_id = q.task_id
            JOIN milestones m ON m.milestone_id = t.milestone_id
            JOIN projects p ON p.project_id = m.project_id
            JOIN project_memberships pm ON pm.project_id = p.project_id
                 AND pm.actor_id = :aid AND pm.revoked_at IS NULL
            LEFT JOIN actors a ON a.actor_id = q.asked_by
            WHERE q.organization_id = :oid AND q.status = 'waiting'
              AND q.kind = 'question'
              AND q.asked_by <> :aid
              AND (CAST(:include_archived AS boolean) OR p.archived_at IS NULL)
            ORDER BY q.created_at ASC
            """
        ),
        {"oid": principal.organization_id, "aid": principal.actor_id,
         "include_archived": bool(include_archived)},
    ).all()

    out = []
    for r in rows:
        role = project_role(conn, principal.actor_id, r.project_id)
        is_reviewer = conn.execute(
            text("SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
                 "AND role = 'reviewer' AND revoked_at IS NULL LIMIT 1"),
            {"t": r.task_id, "a": principal.actor_id},
        ).one_or_none() is not None
        # 谁派的任务找谁：派活人(responsible.granted_by)也能看到待答复问题
        is_assigner = conn.execute(
            text("SELECT 1 FROM task_assignments WHERE task_id = :t "
                 "AND role = 'responsible' AND granted_by = :a AND revoked_at IS NULL LIMIT 1"),
            {"t": r.task_id, "a": principal.actor_id},
        ).one_or_none() is not None
        if not (principal.is_admin or role in ("owner", "manager") or is_reviewer or is_assigner):
            continue
        waiting = 0
        if r.created_at is not None:
            waiting = int((datetime.now(r.created_at.tzinfo) - r.created_at).total_seconds())
        out.append({
            "question_id": r.question_id, "task_id": r.task_id,
            "task_title": r.task_title, "question": r.question,
            "asked_by": r.asked_by, "asked_by_name": r.asked_by_name,
            "project_id": r.project_id, "project_name": r.project_name,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "waiting_seconds": waiting,
            "project_archived": r.project_archived_at is not None,
        })
    return {"pending_questions": out, "count": len(out)}


def withdraw_question(conn: Any, principal: Principal, question_id: str,
                      withdraw_reason: str) -> dict:
    """撤回一条**还没被答复**的提问。**必须写一句原因。**

    2026-11-11 新增（Owner 批准）：没答复的可以撤回。
    2026-11-27 改：撤回**必须写原因**（Owner 明确要求）。

    - 谁能撤：**提问人本人**或管理员。别人不能替提问人撤（撤了提问人就白问了）。
    - **已答复的不能撤**：答复已经是给执行者的正式依据，撤掉问题会让已发生的依据
      凭空消失。那种情形应由答复人**追加一条补充**（append_task_answer），不是撤问题。
    - 撤回是**留痕**的：状态转 withdrawn，原因存在 withdraw_reason，
      原始提问与已给出的答复都还在，历史仍可读。

    **为什么必须写原因**：一条 withdrawn 的提问，事后分不清是
    「问题问错了，作废」还是「没人理，我自己撤了」——这两种含义完全不同，
    对复盘判断是两回事。不写原因，等于把这条记录变成不可读。
    原因与「谁在何时撤的」分工：原因进这一列，人与时间进 audit_events，
    不重复存（避免两个事实源）。
    """
    # **先校验原因，再查库**：原因为空时连查库都不用，直接拒。
    # 顺序有意：让调用方一眼看到"缺什么"，而不是先过一堆别的校验才报原因。
    reason_text = (withdraw_reason or "").strip()
    if not reason_text:
        raise CubeError(
            "INVALID_ARGUMENT",
            "撤回必须写一句原因（withdraw_reason）。"
            "说清是「问题问错了作废」还是「没人理所以撤掉」——"
            "不写原因，事后看到这条记录分不清是哪种，等于把它变成不可读。",
        )

    row = conn.execute(
        text("SELECT question_id, task_id, organization_id, asked_by, status, kind "
             "FROM task_questions WHERE question_id = :q"),
        {"q": question_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "提问不存在")
    require_org(conn, principal, row.organization_id)

    if row.kind != "question":
        raise CubeError("INVALID_ARGUMENT", "这是补充答复，不是提问，不能撤回")

    if row.status == "answered":
        raise CubeError(
            "INVALID_TRANSITION",
            "这条已经答复过了，不能撤回——答复是给执行者的正式依据，撤掉问题会让它凭空消失。"
            "如果答复需要补充，请由答复人追加一条补充答复。",
        )
    if row.status != "waiting":
        raise CubeError("INVALID_TRANSITION", "该提问当前状态是 %s，不能撤回" % row.status)

    if principal.actor_id != row.asked_by and not principal.is_admin:
        raise CubeError("FORBIDDEN", "只有提问人本人或管理员能撤回这条提问")

    project_id = _project_id_of_task(conn, _load_task(conn, row.task_id))
    assert_project_writable(conn, project_id, "撤回提问")

    conn.execute(
        text("UPDATE task_questions SET status = 'withdrawn', "
             "withdraw_reason = :r WHERE question_id = :q"),
        {"q": question_id, "r": reason_text[:500]},
    )
    from . import inbox as _inbox_w
    _inbox_w.resolve_by_subject(conn, subject_type="question",
                                subject_ids=[question_id], done_action="已撤回")
    # 原因也进审计：审计是不可改的，将来要追溯"当初为什么撤"以它为准。
    audit(conn, principal, "withdraw_question", question_id,
          {"task_id": row.task_id, "asked_by": row.asked_by,
           "withdraw_reason": reason_text[:200]})
    return {"question_id": question_id, "status": "withdrawn",
            "withdraw_reason": reason_text,
            "note": "已撤回；原因已记录，记录仍保留可查"}


def append_task_answer(conn: Any, principal: Principal,
                       question_id: str, answer: str) -> dict:
    """在一条**已答复**的问题下**追加**一条补充答复。

    2026-11-11 新增（Owner 批准）：已答复的**不更正、不覆盖**，可以补充或追加另一条。

    - **原答复原样保留**：执行者看到的原始依据一个字都不改；追加的答复是**独立一条**，
      标明它是第几条补充、谁写的、何时写的。
    - 授权与 answer_question **同一套**：管理员 / 项目 owner/manager / 该任务指定审核人，
      且必须是该项目的有效成员；**提问人不能自己补充**。
    - 追加不改变原问题的状态，也不让原答复失效——它是**补充**，不是更正。
    """
    if not (answer or "").strip():
        raise CubeError("INVALID_ARGUMENT", "补充答复不能为空")

    row = conn.execute(
        text("SELECT question_id, task_id, organization_id, asked_by, status, kind "
             "FROM task_questions WHERE question_id = :q"),
        {"q": question_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "提问不存在")
    require_org(conn, principal, row.organization_id)

    if row.kind != "question":
        raise CubeError("INVALID_ARGUMENT", "这条已经是补充答复，不能再追加")

    if row.status != "answered":
        raise CubeError(
            "INVALID_TRANSITION",
            "这条还没答复，请直接答复原问题，不是追加补充。",
        )
    if row.asked_by == principal.actor_id:
        raise CubeError("FORBIDDEN", "不能给自己的问题补充答复")

    project_id = _project_id_of_task(conn, _load_task(conn, row.task_id))
    role = project_role(conn, principal.actor_id, project_id)
    if not principal.is_admin and role is None:
        raise CubeError("FORBIDDEN", "不是该项目有效成员，操作被拒绝")
    is_reviewer = conn.execute(
        text("SELECT 1 FROM task_assignments WHERE task_id = :t AND actor_id = :a "
             "AND role = 'reviewer' AND revoked_at IS NULL LIMIT 1"),
        {"t": row.task_id, "a": principal.actor_id},
    ).one_or_none() is not None
    if not (principal.is_admin or role in ("owner", "manager") or is_reviewer):
        raise CubeError("FORBIDDEN", "只有管理员、项目负责人或该任务审核人可以补充答复")

    assert_project_writable(conn, project_id, "补充答复")

    add_id = new_id("qa")
    conn.execute(
        text(
            """
            INSERT INTO task_questions
                (question_id, task_id, organization_id, asked_by, question, answer,
                 answered_by, status, created_at, answered_at, kind, parent_question_id)
            VALUES (:q, :t, :o, :asked, '', :a, :by, 'answered', now(), now(),
                    'addition', :p)
            """
        ),
        {"q": add_id, "t": row.task_id, "o": row.organization_id, "a": answer,
         "by": principal.actor_id, "p": question_id, "asked": row.asked_by},
    )
    audit(conn, principal, "append_task_answer", add_id,
          {"parent_question_id": question_id, "task_id": row.task_id})
    return {"addition_id": add_id, "parent_question_id": question_id,
            "status": "answered",
            "note": "原答复原样保留，补充答复作为独立一条留痕"}


def upload_evidence(conn: Any, principal: Principal, settings: Any, filename: str, content: bytes) -> dict:
    # storage_path 由 store_evidence 生成，与落盘路径是同一个值。
    # 此前这里自己拼 `f"{evidence_id}/{filename}"` 用了原始文件名，
    # 造成「落盘取 basename、记录保留路径」的分裂（独立复核 SEC-02）。
    evidence_id, digest, size, rel = store_evidence(
        settings.evidence_root, principal.organization_id, filename, content
    )
    # C 组：登记**原文件名**与**MIME**。
    #   · 原文件名是安全单段名（不是磁盘路径）；
    #   · MIME 按**文件签名**判定，扩展名只做一致性检查——
    #     不拿后缀冒充「已验类型」。详见 originals.py。
    from .originals import register_original

    original_filename, mime_type = register_original(filename, content)
    conn.execute(
        text(
            """
            INSERT INTO evidence_objects
                (evidence_id, organization_id, uploaded_by, content_hash, byte_size,
                 storage_path, original_filename, mime_type)
            VALUES (:id, :oid, :aid, :hash, :size, :path, :fname, :mime)
            """
        ),
        {"id": evidence_id, "oid": principal.organization_id, "aid": principal.actor_id,
         "hash": digest, "size": size, "path": rel,
         "fname": original_filename, "mime": mime_type},
    )
    audit(conn, principal, "upload_evidence", evidence_id, {"byte_size": size})
    return {"evidence_id": evidence_id, "content_hash": digest, "byte_size": size,
            "original_filename": original_filename, "mime_type": mime_type}


# ---------------------------------------------------------------- 个人便签
# 个人便签永不因员工加入公司而进入公司知识或项目资料检索。


def list_my_notes(conn: Any, principal: Principal) -> dict:
    rows = conn.execute(
        text("SELECT note_id, content, version, created_at FROM personal_notes "
             "WHERE owner_actor_id = :a ORDER BY created_at DESC"),
        {"a": principal.actor_id},
    ).all()
    return {"notes": [{"note_id": r.note_id, "version": r.version,
                       "content": r.content} for r in rows]}


def save_my_note(conn: Any, principal: Principal, content: str,
                 note_id: str | None = None, title: str | None = None,
                 expected_version: int | None = None) -> dict:
    """写便签：带 note_id 则更新指定条，不带则新增一条。

    不再用 LIMIT 1 覆盖第一条——调用方(AI)应先 list_my_notes 查重，
    有匹配才带 note_id 更新，没有就不带、新增，绝不静默覆盖。
    """
    from . import personal

    if title is not None:
        title = title.strip()
        if not title or len(title) > 200 or not content.strip():
            raise CubeError("INVALID_ARGUMENT", "个人知识须有 1–200 字的标题及正文")
    space = personal.ensure_space(conn, principal) if principal.kind == "human" else None
    if note_id:
        row = conn.execute(
            text("SELECT note_id, version FROM personal_notes "
                 "WHERE note_id = :n AND owner_actor_id = :a FOR UPDATE"),
            {"n": note_id, "a": principal.actor_id},
        ).one_or_none()
        if row is None:
            raise CubeError("NOT_FOUND", "便签不存在或不属于你")
        version = row.version + 1
        if expected_version is not None and row.version != expected_version:
            raise CubeError("VERSION_CONFLICT", "个人知识已有更新，请重新读取后再保存")
        conn.execute(text("UPDATE personal_notes SET content=:c, version=:v, updated_at=now(), "
                          "title=COALESCE(:title,title), space_id=COALESCE(space_id,:space) "
                          "WHERE note_id=:n AND owner_actor_id=:a"),
                     {"c": content, "v": version, "n": note_id, "a": principal.actor_id,
                      "title": title, "space": space["space_id"] if space else None})
        out_id = note_id
        action = "update_personal_note"
    else:
        out_id = new_id("note")
        version = 1
        conn.execute(text("INSERT INTO personal_notes (note_id, owner_actor_id, content, title, space_id) "
                          "VALUES (:n,:a,:c,:title,:space)"),
                     {"n": out_id, "a": principal.actor_id, "c": content,
                      "title": title or "便签", "space": space["space_id"] if space else None})
        action = "save_personal_note"
    audit(conn, principal, action, out_id, {"version": version})
    return {"note_id": out_id, "version": version}


def delete_my_note(conn: Any, principal: Principal, note_id: str) -> dict:
    """显式删除我自己的便签；只删本人所有，留审计。"""
    if principal.kind == "human":
        from .personal import lock_owner

        lock_owner(conn, principal)
    row = conn.execute(text("SELECT note_id FROM personal_notes "
                            "WHERE note_id = :n AND owner_actor_id = :a"),
                       {"n": note_id, "a": principal.actor_id}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "便签不存在或不属于你")
    conn.execute(text("DELETE FROM personal_notes WHERE note_id = :n "
                      "AND owner_actor_id = :a"),
                 {"n": note_id, "a": principal.actor_id})
    audit(conn, principal, "delete_personal_note", note_id, {})
    return {"note_id": note_id, "deleted": True}



# ---------------------------------------------------------------- 凭据管理
#
# 起因：接一个新 AI 员工时，令牌此前只能靠直接写库产生——Owner 要加一个
# Hermes / Codex 员工就得找我。这里把「谁能发、发给谁、明文怎么拿」写成规则。
#
# 三条硬约束：
# 1. 只有管理员或持 credential_issuer 角色的身份能签发，普通成员不行；
# 2. 只能给本企业、启用中的身份签发，不能跨组织、不能给停用身份发；
# 3. 通过本入口签发的令牌一律非管理员——管理员令牌只能由 bootstrap 产生，
#    否则任何一个签发者都能自我提权。
#
# 令牌明文只在签发响应里出现一次，库里只存哈希。


def mint_credential(
    conn: Any, principal: Principal, actor_id: str, expires_at: str | None = None,
    connection_name: str | None = None, connection_kind: str | None = None,
) -> dict:
    """铸造一条**非管理员**凭据。底层共用：机器 Bearer 签发与网页管理员发连接都走这里。

    定点裁决 R3：原 /credentials 只认 Bearer（那是 §10.10 C3 的正确取舍），
    但网页管理员在页面上没法完成「登记→分工→接入」。两个入口各自校验自己的
    真实授权，底层生成/存储/审计只有这一份，不复制实现。
    """
    plain, hashed = issue_token(_SETTINGS["settings"].token_pepper)
    credential_id = new_id("cred")
    conn.execute(
        text(
            "INSERT INTO credentials (id, actor_id, token_hash, is_admin, issued_at, expires_at, "
            "connection_name, connection_kind) "
            "VALUES (:i, :a, :h, FALSE, now(), CAST(:e AS timestamptz), :cn, :ck)"
        ),
        {"i": credential_id, "a": actor_id, "h": hashed, "e": expires_at,
         "cn": (connection_name or "").strip() or None, "ck": connection_kind},
    )
    audit(conn, principal, "issue_credential", credential_id,
          {"target_actor": actor_id, "expires_at": expires_at,
           "connection_name": connection_name, "connection_kind": connection_kind})
    # 明文只在这里出现一次，之后无法再取回
    return {"credential_id": credential_id, "actor_id": actor_id, "token": plain,
            "connection_name": connection_name, "connection_kind": connection_kind}


def _validate_expires_at(expires_at: str | None) -> None:
    """校验时间格式再落库。不校验的话 CAST 失败会把数据库异常抛出 HTTP 层，
    调用方传错一个字符串就得到 500 + 堆栈——凭据入口是新增攻击面，
    至少应该给出明确的 400。"""
    if expires_at is None:
        return
    try:
        datetime.fromisoformat(expires_at)
    except (TypeError, ValueError) as exc:
        raise CubeError("INVALID_ARGUMENT",
                        "expires_at 必须是 ISO 8601 时间，例如 2026-12-31T23:59:59") from exc


def issue_credential(
    conn: Any, principal: Principal, actor_id: str, expires_at: str | None = None,
    connection_name: str | None = None, connection_kind: str | None = None,
) -> dict:
    # §10.10 C3：机器凭据管理只认机器 Bearer。
    # 网页管理员即使身份上挂着 credential_issuer 角色，也不能拿 Cookie 会话
    # 来签发机器令牌——那等于把「网页管理权」当成「机器管理权」，正好是 C3
    # 要切断的那条推导路径。反过来 browser_admin 也不生成机器管理员凭据。
    # 网页管理员发员工工具连接走 employees.issue_connection，不在本入口。
    if principal.auth_method != "bearer":
        raise CubeError("FORBIDDEN", "机器凭据签发只认机器 Bearer 凭据，不接受网页会话")

    if not principal.is_admin and not has_role(
        conn, principal.actor_id, principal.organization_id, "credential_issuer"
    ):
        raise CubeError("FORBIDDEN", "只有管理员或凭据签发人可以签发令牌")

    if not is_active_actor_in_org(conn, actor_id, principal.organization_id):
        raise CubeError("FORBIDDEN", "目标身份不属本企业或已停用")

    _validate_expires_at(expires_at)

    # 工具连接（v1.2 §10.9.2-7）：真人可以有多把工具令牌，但它们都挂在
    # **同一个 human Actor** 上，不写 agent_delegations，也不为每个工具再造一个员工。
    # 于是「工具 A 存进展、工具 B 提交」时 responsible 始终是他本人，
    # 而审计能凭 credential_id / connection_name 分清是哪把钥匙做的。
    target_kind = conn.execute(
        text("SELECT kind FROM actors WHERE actor_id = :a"), {"a": actor_id}
    ).scalar()
    if connection_kind is not None:
        expect = "human_tool" if target_kind == "human" else "agent"
        if connection_kind != expect:
            raise CubeError(
                "INVALID_ARGUMENT",
                f"{'真人' if target_kind == 'human' else '独立 AI'}的连接类型必须是 {expect}",
            )
    else:
        # 缺省也**按目标身份类型**推断连接类型。
        # 原来只有「给了名字才推断」——两个都不给就落成 connection_kind=NULL，
        # 而连接清单只认 human_tool/agent，于是这条凭据**签得出、认不出**：
        # 初始化与员工页都看不见它，实际却在用。
        # 这里安全：mint_credential 造的**永远是非管理员凭据**，
        # 机器管理员凭据走 bootstrap-admin，不经过这个入口。
        connection_kind = "human_tool" if target_kind == "human" else "agent"

    target_name = conn.execute(
        text("SELECT name FROM actors WHERE actor_id = :a"), {"a": actor_id}
    ).scalar() or actor_id
    if not (connection_name or "").strip():
        # 没起名字的连接在界面上是「未命名」，分不清是哪把钥匙。
        # 补一个认得出归属的名字（不改既有凭据，只影响**新签发**的）。
        connection_name = f"{target_name} 的工具连接"

    return mint_credential(conn, principal, actor_id, expires_at,
                           connection_name, connection_kind)


def revoke_credential(conn: Any, principal: Principal, credential_id: str) -> dict:
    """撤销令牌，立即生效。

    谁能撤谁：
    - 管理员可以撤销本组织任意凭据，包括管理员凭据；
    - credential_issuer 只能撤销**非管理员**凭据。
      否则一个只被授予签发权的 AI 员工，一次调用就能把 Owner 的管理员令牌撤掉，
      而 HTTP 侧没有自助恢复路径——Owner 会被锁在门外，只能上服务器跑 CLI。

    与签发同理：这里只认机器 Bearer，网页会话不得当机器凭据管理员用（§10.10 C3）。
    """
    if principal.auth_method != "bearer":
        raise CubeError("FORBIDDEN", "机器凭据撤销只认机器 Bearer 凭据，不接受网页会话")

    if not principal.is_admin and not has_role(
        conn, principal.actor_id, principal.organization_id, "credential_issuer"
    ):
        raise CubeError("FORBIDDEN", "只有管理员或凭据签发人可以撤销令牌")

    row = conn.execute(
        text(
            "SELECT c.actor_id, a.organization_id, c.revoked_at, c.is_admin "
            "FROM credentials c JOIN actors a ON a.actor_id = c.actor_id "
            "WHERE c.id = :c"
        ),
        {"c": credential_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "凭据不存在")
    if row.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "跨数据域撤销被拒绝")
    if row.is_admin and not principal.is_admin:
        raise CubeError("FORBIDDEN", "撤销管理员令牌需要管理员身份")
    if row.revoked_at is not None:
        raise CubeError("INVALID_TRANSITION", "凭据已撤销")

    conn.execute(text("UPDATE credentials SET revoked_at = now() WHERE id = :c"),
                 {"c": credential_id})
    audit(conn, principal, "revoke_credential", credential_id,
          {"target_actor": row.actor_id, "target_is_admin": bool(row.is_admin)})
    return {"credential_id": credential_id, "actor_id": row.actor_id, "revoked": True}
