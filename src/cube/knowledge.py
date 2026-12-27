"""知识层：企业/公司/项目知识的受信读写、检索、版本与确认/撤回。

本文件同时承载两件事：
1) 知识层的受信读写、检索、版本与确认/撤回（下方「知识层」部分，源 A）；
2) 知识沉淀检查项与项目收口任务、任务顺序（文件末尾「现役 b02」部分）。
两部分不重复定义任何顶层名字。

冻结计划 §3 T05 硬约束：
- 知识确认/撤回权用既有 KnowledgeGrant 的 can_confirm/can_revoke，
  不新造平行审批系统；任务 reviewer 权限不等于知识审批权；
- 执行者及其同一代理链不能确认自己提交的知识；
- 版本状态机 candidate -> confirmed -> superseded / revoked，
  同一 KnowledgeItem 至多一个当前有效版本；
- 搜索、按 ID 直读、历史版本、原件下载共用同一后端鉴权判定；
- GET /v1/knowledge/{id} 永不返回 candidate 或 revoked 版本正文；
- 先做权限过滤 + 关键词基线，不自研 RAG。
"""

from __future__ import annotations

import json

from typing import Any

from sqlalchemy import text

from . import domain
from .auth import (
    CubeError,
    Principal,
    audit,
    has_role,
    is_org_admin,
    is_org_member,
    is_project_member,
    new_id,
    require_org,
    same_delegation_chain,
)
from .planning import _require_project_manager

CANDIDATE = "candidate"
CONFIRMED = "confirmed"
SUPERSEDED = "superseded"
REVOKED = "revoked"

# 只有 confirmed 是可信当前正文；candidate/revoked 永不作为默认详情返回
TRUSTED_STATUSES = (CONFIRMED,)

# ---------------------------------------------------------------- 知识类别（2026-11-30）

# **封闭取值**，只有这四个。写别的直接拒 —— 不猜、不静默改成「知识」。
# 为什么要有类别：知识库里四类东西混在一起 ——
#   「定了什么」（决策）、「是什么」（知识）、「怎么做」（能力）、「拿什么套」（模板）。
#   不分类，检索只能靠关键词碰运气，读的人也不知道手里这条能不能照着做、能不能直接套。
KIND_DECISION = "decision"       # 决策：已经定了、以后照着做的事
KIND_KNOWLEDGE = "knowledge"     # 知识：背景、事实、解释、口径（**默认**）
KIND_CAPABILITY = "capability"   # 能力：可复用的做法与方法
KIND_TEMPLATE = "template"       # 模板：能直接套用的成品
KNOWLEDGE_KINDS = (KIND_DECISION, KIND_KNOWLEDGE, KIND_CAPABILITY, KIND_TEMPLATE)
DEFAULT_KIND = KIND_KNOWLEDGE

KIND_LABELS = {
    KIND_DECISION: "决策",
    KIND_KNOWLEDGE: "知识",
    KIND_CAPABILITY: "能力",
    KIND_TEMPLATE: "模板",
}


def normalize_kind(kind: str | None, *, what: str = "知识类别") -> str:
    """把类别参数归一成封闭取值。

    空（不传 / 空串）→ 默认「知识」；不在四个取值里 → INVALID_ARGUMENT。
    **不静默改成别的类别**：调用方写错了就该当场看见，不该被悄悄改掉。
    """
    if kind is None or not str(kind).strip():
        return DEFAULT_KIND
    value = str(kind).strip().lower()
    if value not in KNOWLEDGE_KINDS:
        raise CubeError(
            "INVALID_ARGUMENT",
            "%s只能是 %s 四个之一，收到 %r"
            % (what, "、".join("%s（%s）" % (k, KIND_LABELS[k]) for k in KNOWLEDGE_KINDS),
               kind),
        )
    return value


def normalize_kind_filter(kind: str | None) -> str | None:
    """检索用的类别过滤：空 = 不过滤；不合法 = 拒。"""
    if kind is None or not str(kind).strip():
        return None
    return normalize_kind(kind)

# 判同一条的口径写死：匹配 checklist_items.body，
# 判断标准是该字段是否包含子串「知识沉淀判断」（普通子串包含，
# 不做模糊匹配、不做同义词归一）。仅正文含该子串才视为已有；
# 同义但措辞不同的条目（如「知识归档判断」）视为不同条目，会被再补一条
# —— 这是刻意的边界，执行方不要自己去猜。
KNOWLEDGE_CHECK_KEY = "知识沉淀判断"
KNOWLEDGE_CHECK_BODY = (
    "知识沉淀判断已完成（在进展里写明：无沉淀＋原因／新增＋条目名／"
    "更新＋条目名及新版要点／作废＋条目名及理由；可多选）"
)

# 这条的**完成标准**（2026-11-27 补）。
# 为什么补：它是系统自动加的检查项，原来 details 写死 NULL。
# 而今天上线的门禁要求"每条检查项都要有完成标准"——
# 系统自己加的那条却空着，自相矛盾。
# 判据来自指南 14.1：进展正文出现四选一之一的小标题 + 对应条目名，
# 选「无沉淀」必须带一句原因。
KNOWLEDGE_CHECK_DETAILS = (
    "进展正文里出现四选一之一的小标题："
    "「无沉淀」（必须带一句原因）／「新增」（写出条目名，并写清「与哪条重复、为什么还要新建」，"
    "或写明「已检索、无重复」）／「更新」（写出条目名及新版要点）／「作废」（写出条目名及理由）。"
    "四种可多选。只写了「已做沉淀判断」而不写是哪一种、不动哪一条的，不算。"
    "选「新增」却没写查重结论的，也不算——写之前必须先搜一遍。"
)

CLOSEOUT_TASK_TITLE = "项目收口｜知识沉淀核对与升级判断"
# 项目收口任务的三条检查项。**每条都带完成标准**（2026-11-27 补）。
# 与 ensure_knowledge_checklist 同一处理由：系统自己加的检查项
# 不能是"没有完成标准"的 —— 否则与"每条检查项都要有完成标准"的规则自相矛盾。
CLOSEOUT_CHECKLIST = [
    {"body": "逐条核本项目所有任务是否都做过沉淀判断，漏的补上",
     "details": "列出本项目全部任务的 task_id 与它有没有做沉淀判断；"
                "凡是没做的，写明「哪条任务、缺什么判断」，并当场补上。"
                "只写「都检查过了」不算。"},
    {"body": "挑出外部条件已变、已过时的条目，标失效或提新版",
     "details": "逐条给结论：哪条知识因为什么外部条件变了而过时；"
                "处理方式二选一（标失效 / 提新版），并写出条目 id。"
                "如果一条都不过时，写「逐条核过 N 条，无过时」并给 N。"},
    {"body": "判断哪些项目知识该升公司库（逐条决定，不批量）",
     "details": "对项目库里每条已确认知识给结论：「升公司库」或「留在项目库」，"
                "并写一句理由。升的写出条目 id；不升的也说清为什么不升。"
                "不许只写「已判断」或「全部保留」。"},
]




# ---------------------------------------------------------------- 项目库 → 公司库（升级）

def _company_space_of(conn: Any, organization_id: str) -> Any:
    """本公司用来接「升级」的公司空间：优先取最早建立的那个。

    为什么不自动建：建公司空间是管理员的动作（create_space 有权限门槛），
    升级不该顺手把公司的空间结构也改了。没有就明确告诉人去建。
    """
    return conn.execute(
        text("SELECT space_id, name, archived_at FROM knowledge_spaces "
             "WHERE organization_id = :o AND space_type = 'company' "
             "ORDER BY created_at LIMIT 1"),
        {"o": organization_id},
    ).one_or_none()


def request_promotion(conn: Any, principal: Principal, item_id: str,
                      note: str | None = None) -> dict:
    """**提请**把一条项目知识升到公司库（2026-11-29 定）。

    谁提：该项目的负责人（owner/manager）或本公司管理员。
    谁确认：知识管理员——提出者本人及其同一代理链不能确认（既有规则，这里不放宽）。

    **为什么是「提请」不是「直接升」**：
      升到公司库等于全公司都要照着做，一个人拍板就升，错了会让所有项目跟着错。

    **升级会做什么**：在公司空间生成一条**候选**（不是已确认），
      正文取原条目当前已确认版本，来源写明「项目《X》条目 Y 第 N 版」，
      并记一行 knowledge_promotions（来源项目、原版本、指纹），
      事后能查「这条当初从哪来的」。

    **关于「一份正文」**：现在是**升级那一刻的拷贝**，原条以后出新版不会自动跟着变。
      记了当次指纹，所以能查出两边不一致。要做成「一份正文两边同步」，
      得改知识读取的统一入口，比现在这件事大 —— 先记来源，后面再决定。
    """
    if not item_id:
        raise CubeError("INVALID_ARGUMENT", "必须指定要升级的知识条目")
    clean_note = (note or "").strip() or None
    if clean_note and len(clean_note) > 300:
        raise CubeError("INVALID_ARGUMENT", "说明最多 300 字")

    row = conn.execute(
        text(
            "SELECT i.item_id, i.title, i.space_id, i.organization_id, i.kind, "
            "       s.space_type, s.project_id, s.archived_at AS space_archived "
            "FROM knowledge_items i JOIN knowledge_spaces s ON s.space_id = i.space_id "
            "WHERE i.item_id = :i"
        ),
        {"i": item_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识条目不存在")
    require_org(conn, principal, row.organization_id)
    if row.space_type != "project" or not row.project_id:
        raise CubeError("INVALID_ARGUMENT",
                        "只有**项目库**里的条目需要升级；公司库里的条目不用升。")
    if row.space_archived is not None:
        raise CubeError("INVALID_TRANSITION", "该空间已归档（只读），不能升级条目")

    from .auth import is_org_admin
    if not is_org_admin(principal):
        _require_project_manager(conn, principal, row.project_id)

    ver = conn.execute(
        text(
            "SELECT version_id, version_no, body, content_hash FROM knowledge_versions "
            "WHERE item_id = :i AND status = 'confirmed' "
            "ORDER BY version_no DESC LIMIT 1"
        ),
        {"i": item_id},
    ).one_or_none()
    if ver is None:
        raise CubeError("INVALID_TRANSITION",
                        "这条知识还没有确认版本，不能升级。先提候选、等人确认。")

    dup = conn.execute(
        text("SELECT promotion_id, target_item_id FROM knowledge_promotions "
             "WHERE source_version_id = :v"),
        {"v": ver.version_id},
    ).one_or_none()
    if dup is not None:
        return {"promotion_id": dup.promotion_id, "target_item_id": dup.target_item_id,
                "replayed": True,
                "note": "这一版已经提请过升级，返回既有结果（没重复建）"}

    company = _company_space_of(conn, row.organization_id)
    if company is None:
        raise CubeError("NOT_FOUND",
                        "本公司还没有公司知识空间，升级没有落点。"
                        "请先让管理员建一个公司空间再升级。")

    proj_name = conn.execute(
        text("SELECT name FROM projects WHERE project_id = :p"),
        {"p": row.project_id},
    ).scalar() or row.project_id
    source_text = (f"来自项目《{proj_name}》条目 {row.item_id} 第 {ver.version_no} 版"
                   + (f"；升级说明：{clean_note}" if clean_note else ""))
    # ★ 类别**保持不变**（2026-11-30）：升到公司库的是同一条东西，
    #   「它是决策还是知识」不因为换个空间就变。
    out = propose_candidate(conn, principal, company.space_id, row.title,
                            ver.body, source_text, None, None, row.kind)
    # propose_candidate 返回既有候选时（同编号重放）不会新建条目 —— 这里没有编号，
    # 所以一定是新建；仍然从返回里取真实 id，不自己拼。
    target_item = out["item_id"]
    target_version = out["version_id"]
    promotion_id = new_id("kpromo")
    # 只记「哪一条升上去的」＋「升到哪儿」，其余一律不存（2026-11-29 收口）。
    conn.execute(
        text(
            "INSERT INTO knowledge_promotions "
            "(promotion_id, organization_id, project_id, source_item_id, "
            " source_version_id, target_item_id, requested_by) "
            "VALUES (:pid, :o, :p, :si, :sv, :ti, :by)"
        ),
        {"pid": promotion_id, "o": row.organization_id, "p": row.project_id,
         "si": row.item_id, "sv": ver.version_id, "ti": target_item,
         "by": principal.actor_id},
    )
    return {"promotion_id": promotion_id, "target_item_id": target_item,
            "target_version_id": target_version,
            "company_space_id": company.space_id,
            "kind": row.kind,
            "source": source_text,
            "note": "已提请升级：公司库里多了一条**候选**，等知识管理员确认后才生效"}


# ---------------------------------------------------------------- 授权判定


def _grant_rows(conn: Any, principal: Principal, item_id: str) -> list[Any]:
    """该条目或其所属空间上、当前身份的有效授权。"""
    return list(
        conn.execute(
            text(
                """
                SELECT g.can_confirm, g.can_revoke, g.can_grant, g.item_id, g.space_id
                FROM knowledge_grants g
                WHERE g.actor_id = :aid
                  AND g.organization_id = :oid
                  AND g.revoked_at IS NULL
                  AND (
                        g.item_id = :iid
                     OR (g.item_id IS NULL AND g.space_id = (
                            SELECT space_id FROM knowledge_items WHERE item_id = :iid))
                  )
                """
            ),
            {"aid": principal.actor_id, "oid": principal.organization_id, "iid": item_id},
        ).all()
    )


def _item_visible(
    conn: Any, principal: Principal, item_id: str, *, need_confirm: bool = False,

    need_revoke: bool = False, need_grant: bool = False,
) -> bool:
    """条目级授权判定。搜索、直读、历史、原件下载全部走这里，不各写一套。

    个人空间默认私有：仅本人。公司/项目空间：条目所有人、空间所有人，
    或持对应能力位的授权 Actor 可见。
    """
    owner = conn.execute(
        text(
            "SELECT i.owner_actor_id, s.space_type, s.owner_actor_id AS space_owner, "
            "       i.organization_id, s.project_id, s.restricted "
            "FROM knowledge_items i "
            "JOIN knowledge_spaces s ON s.space_id = i.space_id "
            "WHERE i.item_id = :i"
        ),
        {"i": item_id},
    ).one_or_none()
    if owner is None:
        return False

    # 跨数据域一律不可见
    if owner.organization_id != principal.organization_id:
        return False

    # 个人空间：仅本人
    if owner.space_type == "personal" and owner.owner_actor_id != principal.actor_id:
        return False

    # 条目所有人 / 空间所有人天然具备全部能力；但受限项目的确认资格不能靠管理员/空间负责人身份穿透。
    # Web 管理员（browser_admin 实时为真）与机器管理员同口径；否则会被列为确认人却过不了可见性。
    _restricted_project_confirm = (
        owner.space_type == "project" and bool(owner.restricted)
        and need_confirm and not need_revoke and not need_grant
    )
    if not _restricted_project_confirm and (
            principal.actor_id in (owner.owner_actor_id, owner.space_owner) or is_org_admin(principal)):
        return True

    # 公司空间是公司公共知识：持组织成员及以上授权的真实身份默认可读
    # （确认/撤回/授权能力仍需显式 can_confirm/can_revoke/can_grant，不随可读性获得）
    if owner.space_type == "company":
        member = conn.execute(
            text(
                "SELECT 1 FROM access_grants WHERE actor_id = :aid AND organization_id = :oid "
                "AND role IN ('member', 'manager', 'knowledge_confirmer', 'project_publisher') "
                "AND revoked_at IS NULL LIMIT 1"
            ),
            {"aid": principal.actor_id, "oid": principal.organization_id},
        ).one_or_none()
        if member is not None and not (need_confirm or need_revoke or need_grant):
            return True

    # 2026-12-25 Owner 裁决：项目知识默认项目负责人确认；项目负责人本人/同链或项目空间无负责人时
    # 转公司知识管理员；公司知识由公司知识管理员确认。显式企业级作用域仅给确认权，不含撤回/转授权。
    if need_confirm and not need_revoke and not need_grant:
        if owner.space_type == "company" and _has_scope_confirm(conn, principal, SCOPE_COMPANY):
            return True
        if owner.space_type == "project":
            # 受限项目：企业级/岗位作用域不穿透；只能是项目负责人或显式空间/条目授权（后面的 grant 循环）。
            if not owner.restricted:
                # 既有显式公司 scope / 旧角色 / 显式项目 scope 行为保留；岗位派生公司确认人
                # 只在普通项目负责人本人或同链、没有独立负责人可确认时进入转办（需看当前候选的提出者）。
                _explicit_company = explicit_company_confirm_actor_ids(conn, owner.organization_id)
                _scope_yes = (principal.actor_id in _explicit_company
                              or _has_scope_confirm(conn, principal, SCOPE_PROJECT))
                if _scope_yes:
                    return True
                if principal.actor_id in knowledge_admin_workstation_actor_ids(conn, owner.organization_id):
                    _cand_by = conn.execute(text(
                        "SELECT proposed_by FROM knowledge_versions WHERE item_id=:i AND status='candidate' "
                        "ORDER BY created_at DESC LIMIT 1"), {"i": item_id}).scalar()
                    if _project_recusal_applies(conn, owner, _cand_by):
                        return True
            if owner.project_id and _is_project_leader(conn, principal, owner.project_id):
                return True

    for g in _grant_rows(conn, principal, item_id):
        if need_confirm and not g.can_confirm:
            continue
        if need_revoke and not g.can_revoke:
            continue
        if need_grant and not g.can_grant:
            continue
        return True
    return False



# ---------------------------------------------------------------- 知识确认职责与企业作用域（2026-12-25 Owner 裁决）

REVIEW_BRANCH_PROJECT = "project"
REVIEW_BRANCH_COMPANY = "company"
SCOPE_COMPANY = "company"
SCOPE_PROJECT = "project"
_NO_CONFIRMER_BLOCKER = (
    "当前空间没有合法、独立、启用中的确认人：请由公司管理员为该身份明确授予"
    "「公司知识确认」或「项目知识确认」作用域（不能授予撤回/转授权），"
    "或在原有空间/条目授权上配置可确认人；候选已保存但处于待分派，不会静默挂进无人待办。"
)


def _scope_grant_actor_ids(conn: Any, organization_id: str, scope: str) -> list[str]:
    rows = conn.execute(text(
        "SELECT g.actor_id FROM knowledge_grants g JOIN actors a ON a.actor_id = g.actor_id "
        "WHERE g.organization_id=:o AND g.can_confirm AND g.revoked_at IS NULL "
        "AND g.space_id IS NULL AND g.item_id IS NULL AND g.scope=:sc "
        "AND a.organization_id=:o AND a.active = TRUE ORDER BY g.granted_at, g.actor_id"
    ), {"o": organization_id, "sc": scope}).all()
    return [r.actor_id for r in rows]


def _legacy_company_role_confirmers(conn: Any, organization_id: str) -> list[str]:
    """兼容历史 access_grants.role='knowledge_confirmer'（旧公司确认角色位，非岗位派生）。"""
    rows = conn.execute(text(
        "SELECT a.actor_id FROM access_grants g JOIN actors a ON a.actor_id=g.actor_id "
        "WHERE g.organization_id=:o AND g.role='knowledge_confirmer' AND g.revoked_at IS NULL "
        "AND a.organization_id=:o AND a.active = TRUE ORDER BY a.actor_id"
    ), {"o": organization_id}).all()
    return [r.actor_id for r in rows]


# 2026-12-26 Owner 确认：知识管理员岗位标准权限 = 公司知识确认 + 普通项目负责人本人/同链提案的独立转办确认。
# 只认现有 setup.WORKSTATION_TEMPLATES 的稳定 template_key（不按工位名称猜），且只读取现有
# workstation_assignments / workstations，不写入 knowledge_grants，不新建表或权限系统。
KNOWLEDGE_ADMIN_TEMPLATE_KEY = "knowledge_admin"


def knowledge_admin_workstation_actor_ids(conn: Any, organization_id: str) -> list[str]:
    """当前经合法管理员授予且在岗的「知识管理员」岗位承担人（实时派生，无同步写表）。

    生效条件全部由服务端当前状态判定：岗位模板 key=knowledge_admin、工位属于本企业且启用、
    工位分配未撤销、身份属于本企业且启用。管理员 assign/revoke 工位后下一次判定立即生效/失效；
    同一身份多条有效来源只返回一次。
    """
    rows = conn.execute(text(
        "SELECT DISTINCT a.actor_id FROM workstation_assignments wa "
        "JOIN workstations w ON w.workstation_id = wa.workstation_id "
        "JOIN actors a ON a.actor_id = wa.actor_id "
        "WHERE wa.organization_id = :o AND w.organization_id = :o AND a.organization_id = :o "
        "AND wa.revoked_at IS NULL AND w.active = TRUE AND a.active = TRUE "
        "AND w.template_key = :tpl ORDER BY a.actor_id"
    ), {"o": organization_id, "tpl": KNOWLEDGE_ADMIN_TEMPLATE_KEY}).all()
    return [r.actor_id for r in rows]


def explicit_company_confirm_actor_ids(conn: Any, organization_id: str) -> list[str]:
    """历史显式公司确认来源（不被岗位派生修改）：显式 scope=company；无 scope 时兼容旧 knowledge_confirmer 角色。"""
    explicit = _scope_grant_actor_ids(conn, organization_id, SCOPE_COMPANY)
    if not explicit:
        explicit = _legacy_company_role_confirmers(conn, organization_id)
    return explicit


def company_knowledge_confirmer_actor_ids(conn: Any, organization_id: str) -> list[str]:
    """公司知识确认资格并集（供 my_identity/_has_scope_confirm 自述）：显式来源在前，岗位派生在后。

    注意：项目空间的“岗位派生机”只在负责人本人/同链回避时启用（见 _project_recusal_applies），
    本并集只用于公司知识空间与任职自述，不用于让岗位持有人确认普通成员提交的项目候选。
    """
    ordered = explicit_company_confirm_actor_ids(conn, organization_id) + knowledge_admin_workstation_actor_ids(conn, organization_id)
    out: list[str] = []
    for a in ordered:
        if a and a not in out:
            out.append(a)
    return out


def _project_recusal_applies(conn: Any, space_row: Any, proposed_by: str | None) -> bool:
    """普通项目只有负责人本人/同链（无独立项目负责人可确认）时，才启用公司知识管理员岗位的独立转办。

    受限项目不适用；没有 proposed_by 的只读/自述场景不启用岗位派生，避免误放行普通成员提案。
    """
    if getattr(space_row, "space_type", None) != "project" or bool(getattr(space_row, "restricted", False)):
        return False
    if not proposed_by:
        return False
    project_id = getattr(space_row, "project_id", None)
    if not project_id:
        return True
    leaders = _project_leader_actor_ids(conn, space_row.organization_id, project_id)
    return not any(not same_delegation_chain(conn, leader, proposed_by) for leader in leaders)


def _admin_actor_ids(conn: Any, organization_id: str) -> list[str]:
    rows = conn.execute(text(
        "SELECT a.actor_id FROM access_grants g JOIN actors a ON a.actor_id=g.actor_id "
        "WHERE g.organization_id=:o AND g.role='admin' AND g.revoked_at IS NULL "
        "AND a.organization_id=:o AND a.active = TRUE ORDER BY a.actor_id"
    ), {"o": organization_id}).all()
    return [r.actor_id for r in rows]


def _explicit_confirm_grant_actor_ids(conn: Any, organization_id: str, space_id: str,
                                      item_id: str | None = None) -> list[str]:
    """显式空间级或条目级 can_confirm 授权持有人（受限项目唯一的公司/外部入口）。"""
    rows = conn.execute(text(
        "SELECT DISTINCT g.actor_id FROM knowledge_grants g JOIN actors a ON a.actor_id=g.actor_id "
        "WHERE g.organization_id=:o AND g.can_confirm AND g.revoked_at IS NULL "
        "AND g.scope IS NULL "
        "AND ((:iid <> '' AND g.item_id = :iid) "
        "     OR (g.item_id IS NULL AND g.space_id = :s)) "
        "AND a.organization_id=:o AND a.active = TRUE ORDER BY g.actor_id"
    ), {"o": organization_id, "s": space_id, "iid": item_id or ""}).all()
    return [r.actor_id for r in rows]


def _project_leader_actor_ids(conn: Any, organization_id: str, project_id: str) -> list[str]:
    out: list[str] = []
    owner_row = conn.execute(text(
        "SELECT p.owner_actor_id FROM projects p JOIN actors a ON a.actor_id=p.owner_actor_id "
        "WHERE p.project_id=:p AND p.organization_id=:o AND a.active = TRUE"
    ), {"p": project_id, "o": organization_id}).one_or_none()
    if owner_row is not None:
        out.append(owner_row.owner_actor_id)
    rows = conn.execute(text(
        "SELECT pm.actor_id FROM project_memberships pm JOIN actors a ON a.actor_id=pm.actor_id "
        "WHERE pm.project_id=:p AND pm.revoked_at IS NULL AND pm.role IN ('owner','manager') "
        "AND a.organization_id=:o AND a.active = TRUE "
        "ORDER BY CASE pm.role WHEN 'owner' THEN 0 ELSE 1 END, pm.actor_id"
    ), {"p": project_id, "o": organization_id}).all()
    for r in rows:
        if r.actor_id not in out:
            out.append(r.actor_id)
    return out


def _confirmation_candidates(conn: Any, space_row: Any, item_id: str | None = None,
                             proposed_by: str | None = None) -> list[str]:
    """按职责优先级列出该空间/条目可能的确认人（尚未排除自提/同链）。

    公司：显式企业 scope=company（无显式 scope 时兼容旧 knowledge_confirmer 角色）→ 显式空间/条目授权 →
          当前知识管理员岗位派生（公司知识标准确认权）→ 既有空间负责人/管理员兼容。
    普通项目：显式空间/条目授权 → 项目负责人 → 企业级项目确认 scope → 显式公司确认（既有兼容）→
          仅当负责人本人/同链（无独立负责人可确认）时追加知识管理员岗位派生（转办）→ 既有兜底。
    受限项目：仅显式空间/条目授权 + 项目负责人，不启用企业 scope/岗位派生。
    个人空间不进入共享确认队列。显式 scope=company 只是分派排序优先，与岗位派生同属合法公司确认来源。
    """
    st = space_row.space_type
    if st == "personal":
        return []
    org = space_row.organization_id
    sid = space_row.space_id
    explicit = _explicit_confirm_grant_actor_ids(conn, org, sid, item_id)
    restricted = bool(getattr(space_row, "restricted", False))
    if st == "project" and restricted:
        # 受限项目：只认显式空间/条目 can_confirm 授权 + 项目负责人；企业级公司/项目作用域、
        # 管理员/空间负责人兜底以及知识管理员工位派生一律不穿透。没有合法独立确认人时明确阻塞。
        leaders = _project_leader_actor_ids(conn, org, space_row.project_id) if space_row.project_id else []
        ordered = explicit + leaders
    else:
        explicit_company = explicit_company_confirm_actor_ids(conn, org)
        derived_ws = knowledge_admin_workstation_actor_ids(conn, org)
        project_scope = _scope_grant_actor_ids(conn, org, SCOPE_PROJECT)
        owner_admin_fallback = []
        if space_row.owner_actor_id:
            row = conn.execute(text("SELECT actor_id FROM actors WHERE actor_id=:a AND organization_id=:o AND active=TRUE"),
                               {"a": space_row.owner_actor_id, "o": org}).one_or_none()
            if row is not None:
                owner_admin_fallback.append(space_row.owner_actor_id)
        owner_admin_fallback.extend(_admin_actor_ids(conn, org))
        if st == "company":
            # 显式企业 scope/旧角色优先排序，随后保留既有显式空间/条目授权，再到岗位派生标准公司确认人。
            ordered = explicit_company + explicit + derived_ws + owner_admin_fallback
        else:
            leaders = _project_leader_actor_ids(conn, org, space_row.project_id) if space_row.project_id else []
            ordered = explicit + leaders + project_scope + explicit_company
            if _project_recusal_applies(conn, space_row, proposed_by):
                ordered += derived_ws
            ordered += owner_admin_fallback
    out: list[str] = []
    for actor in ordered:
        if actor and actor not in out:
            out.append(actor)
    return out


def _first_independent_confirmer(conn: Any, space_row: Any, item_id: str | None,
                                 proposed_by: str) -> str | None:
    for actor in _confirmation_candidates(conn, space_row, item_id, proposed_by):
        row = conn.execute(text("SELECT 1 FROM actors WHERE actor_id=:a AND organization_id=:o AND active=TRUE"),
                           {"a": actor, "o": space_row.organization_id}).one_or_none()
        if row is None:
            continue
        if same_delegation_chain(conn, actor, proposed_by):
            continue
        return actor
    return None


def _is_confirm_eligible(conn: Any, principal: Principal, space_row: Any,
                          item_id: str, proposed_by: str) -> bool:
    """确认资格唯一判定：当前启用、在该候选路由名单内、且独立于提出者及其代理链。"""
    if getattr(space_row, "space_type", None) == "personal":
        return False
    if same_delegation_chain(conn, principal.actor_id, proposed_by):
        return False
    if principal.actor_id not in _confirmation_candidates(conn, space_row, item_id, proposed_by):
        return False
    row = conn.execute(text(
        "SELECT 1 FROM actors WHERE actor_id=:a AND organization_id=:o AND active=TRUE"
    ), {"a": principal.actor_id, "o": space_row.organization_id}).one_or_none()
    return row is not None


def _review_branch_of(space_type: str) -> str | None:
    if space_type == "project":
        return REVIEW_BRANCH_PROJECT
    if space_type == "company":
        return REVIEW_BRANCH_COMPANY
    return None


def _actor_name(conn: Any, actor_id: str | None) -> str | None:
    if not actor_id:
        return None
    return conn.execute(text("SELECT name FROM actors WHERE actor_id=:a"), {"a": actor_id}).scalar()


def _confirmation_meta(conn: Any, space_row: Any, item_id: str | None, proposed_by: str) -> dict:
    branch = _review_branch_of(space_row.space_type)
    if branch is None:
        return {"confirmer_actor_id": None, "confirmer_name": None, "review_branch": None,
                "confirmation_status": "not_applicable_personal", "confirmation_blocker": None,
                "confirmation_branch_label": None}
    target = _first_independent_confirmer(conn, space_row, item_id, proposed_by)
    label = "项目知识分支（对照本项目合同/成果/事实）" if branch == REVIEW_BRANCH_PROJECT else "公司知识分支（跨项目可复用/来源可信）"
    return {"confirmer_actor_id": target, "confirmer_name": _actor_name(conn, target),
            "review_branch": branch, "confirmation_branch_label": label,
            "confirmation_status": ("pending_assigned" if target else "blocked_no_confirmer"),
            "confirmation_blocker": (None if target else _NO_CONFIRMER_BLOCKER)}


def _has_scope_confirm(conn: Any, principal: Principal, scope: str) -> bool:
    if scope == SCOPE_COMPANY:
        ids = company_knowledge_confirmer_actor_ids(conn, principal.organization_id)
    else:
        ids = _scope_grant_actor_ids(conn, principal.organization_id, SCOPE_PROJECT)
    return principal.actor_id in ids

def _require_visible(conn: Any, principal: Principal, item_id: str, **kw: Any) -> None:
    if not _item_visible(conn, principal, item_id, **kw):
        raise CubeError("FORBIDDEN", "无权访问该知识条目")


# ---------------------------------------------------------------- 知识空间建立（F07）

SPACE_TYPES = ("company", "project", "personal")

_MAX_SPACE_NAME = 100


def _lock_space_name(conn: Any, org_id: str, space_type: str, project_id: str | None,
                     name: str) -> None:
    """同名空间并发建立时串行化（事务级咨询锁）。

    刻意**不加唯一索引**：线上库里可能已有同名历史空间，
    直接加唯一约束会在迁移时失败，代价大于收益。
    这里用事务锁保证「同一次调用不会建出第二条同名空间」，
    幂等由「先查后建 + 事务锁」两段共同保证。
    """
    import hashlib

    key = f"{org_id}|{space_type}|{project_id or ''}|{name}"
    lock_id = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8],
                             "big", signed=True)
    # 显式 CAST 成 bigint：否则驱动按 numeric 送参时，
    # PostgreSQL 找不到 pg_advisory_xact_lock(numeric) 这个重载。
    conn.execute(text("SELECT pg_advisory_xact_lock(CAST(:k AS bigint))"), {"k": lock_id})


def create_space(conn: Any, principal: Principal, space_type: str, name: str,
                 project_id: str | None = None) -> dict:
    """建立知识空间（公司空间 / 项目空间）。**幂等**：同名重复调用不产生第二条。

    权限（复用既有判定，不新造一套）：
    - 公司空间：本公司管理员（`is_org_admin`：机器管理员或网页管理员会话）；
    - 项目空间：该项目的负责人（owner/manager），且项目必须属本公司。

    边界（都不放宽）：
    - **不写任何条目正文**：建出来的空间是空的，不预置任何假知识；
    - **不写任何 knowledge_grants 行、不改任何人的角色**：
      建立空间只把创建者登记为**空间负责人**（既有职责），
      按既有职责可确认**其他独立身份**提交的合法候选；
      其他身份按各自既有授权判定；
    - 提交者本人及其同一代理链不能确认自己提交的候选（既有规则，不动）；
    - **签发工具连接不新增任何权限**（不带来任何知识确认权）；
    - 个人空间只由有效真人本人建立，工具连接复用本人身份。
    """
    if space_type not in SPACE_TYPES:
        raise CubeError(
            "INVALID_ARGUMENT",
            "space_type 只能是 company（公司空间）、project（项目空间）或 personal（个人空间）",
        )
    clean_name = (name or "").strip()
    if not clean_name:
        raise CubeError("INVALID_ARGUMENT", "知识空间名称不能为空")
    if len(clean_name) > _MAX_SPACE_NAME:
        raise CubeError("INVALID_ARGUMENT",
                        f"知识空间名称过长（最多 {_MAX_SPACE_NAME} 字）")

    if space_type == "personal":
        from .personal import ensure_space

        if project_id is not None:
            raise CubeError("INVALID_ARGUMENT", "个人空间不属于项目")
        return ensure_space(conn, principal, clean_name)

    if space_type == "company":
        if not is_org_admin(principal):
            raise CubeError("FORBIDDEN", "只有本公司管理员能建立公司知识空间")
        bound_project = None
    else:
        if not project_id:
            raise CubeError("INVALID_ARGUMENT", "项目空间必须指定 project_id")
        proj = conn.execute(
            text("SELECT organization_id FROM projects WHERE project_id = :p"),
            {"p": project_id},
        ).one_or_none()
        if proj is None:
            raise CubeError("NOT_FOUND", "项目不存在")
        require_org(conn, principal, proj.organization_id)
        _require_project_manager(conn, principal, project_id)
        bound_project = project_id

    # 幂等：同一组织 + 同类型 + 同名（项目空间再同项目）只建一个。
    _lock_space_name(conn, principal.organization_id, space_type, bound_project,
                     clean_name)
    existing = conn.execute(
        text(
            "SELECT space_id, space_type, name, owner_actor_id, project_id, created_at "
            "FROM knowledge_spaces WHERE organization_id = :o AND space_type = :t "
            "AND name = :n AND COALESCE(project_id, '') = COALESCE(CAST(:p AS text), '') "
            "ORDER BY created_at LIMIT 1"
        ),
        {"o": principal.organization_id, "t": space_type, "n": clean_name,
         "p": bound_project},
    ).one_or_none()
    if existing is not None:
        return {
            "space_id": existing.space_id,
            "space_type": existing.space_type,
            "name": existing.name,
            "owner_actor_id": existing.owner_actor_id,
            "project_id": existing.project_id,
            "created": False,
            "note": "同名空间已存在，返回同一个空间，没有新建第二条",
        }

    space_id = new_id("kspace")
    conn.execute(
        text(
            "INSERT INTO knowledge_spaces "
            "(space_id, organization_id, space_type, owner_actor_id, project_id, name) "
            "VALUES (:s, :o, :t, :a, :p, :n)"
        ),
        {"s": space_id, "o": principal.organization_id, "t": space_type,
         "a": principal.actor_id, "p": bound_project, "n": clean_name},
    )
    audit(conn, principal, "create_knowledge_space", space_id,
          {"space_type": space_type, "name": clean_name, "project_id": bound_project})
    return {
        "space_id": space_id,
        "space_type": space_type,
        "name": clean_name,
        "owner_actor_id": principal.actor_id,
        "project_id": bound_project,
        "created": True,
        "note": "空间已建立（空的：没有任何条目正文）；你是这个空间的空间负责人，"
                "可确认其他独立身份提交的合法候选（本人及同一代理链不能自确认）；"
                "其他身份按各自既有授权判定",
    }


# ---------------------------------------------------------------- 版本状态机


def _current_version(conn: Any, item_id: str) -> Any:
    return conn.execute(
        text(
            "SELECT version_id, version_no, status, content_hash FROM knowledge_versions "
            "WHERE item_id = :i AND status = 'confirmed' LIMIT 1"
        ),
        {"i": item_id},
    ).one_or_none()


def _item_space(conn: Any, item_id: str) -> Any:
    """条目所属的空间（含 archived_at）；条目不存在时返回 None。"""
    return conn.execute(
        text(
            "SELECT s.space_id, s.space_type, s.owner_actor_id, s.project_id, "
            "       s.organization_id, s.archived_at, s.restricted "
            "FROM knowledge_items i "
            "JOIN knowledge_spaces s ON s.space_id = i.space_id "
            "WHERE i.item_id = :i"
        ),
        {"i": item_id},
    ).one_or_none()


def _space_archived(space_row: Any) -> bool:
    """这个空间是否已归档（只读冻结）。"""
    return getattr(space_row, "archived_at", None) is not None


def assert_space_writable(conn: Any, space_row: Any, what: str) -> None:
    """归档空间**挡写**：新增内容、同条新版、常用问法都不许再落。

    语义与既有项目归档对齐：**只读不删**——历史条目、版本、来源全部保留，
    恢复后可以继续写。读（搜索、直读、版本历史）不受影响。
    """
    if _space_archived(space_row):
        raise CubeError(
            "INVALID_TRANSITION",
            f"知识空间已归档，{what}暂不能进行；要继续写请先恢复该空间",
        )


def set_space_restricted(conn: Any, principal: Principal, space_id: str,
                          restricted: bool) -> dict:
    """管理员标记/取消受限项目知识空间（只影响确认作用域，不改变既有读写成员边界）。"""
    if not is_org_admin(principal):
        raise CubeError("FORBIDDEN", "只有本公司管理员能设置受限项目知识范围")
    row = conn.execute(text(
        "SELECT space_id, organization_id, space_type FROM knowledge_spaces WHERE space_id=:s"
    ), {"s": space_id}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识空间不存在")
    require_org(conn, principal, row.organization_id)
    if row.space_type != "project":
        raise CubeError("INVALID_ARGUMENT", "只有项目知识空间可标记为受限项目范围")
    conn.execute(text("UPDATE knowledge_spaces SET restricted=:r WHERE space_id=:s"),
                 {"r": bool(restricted), "s": space_id})
    audit(conn, principal, "set_knowledge_space_restricted", space_id,
          {"restricted": bool(restricted)})
    return {"space_id": space_id, "space_type": row.space_type, "restricted": bool(restricted)}


def archive_space(conn: Any, principal: Principal, space_id: str,
                  reason: str | None = None) -> dict:
    """归档知识空间：**只读冻结**，不删任何条目与版本，可恢复。

    权限：空间负责人，或本公司管理员。普通成员不能归档他人空间。
    """
    row = conn.execute(
        text("SELECT space_id, space_type, name, owner_actor_id, organization_id, "
             "archived_at FROM knowledge_spaces WHERE space_id = :s"),
        {"s": space_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识空间不存在")
    require_org(conn, principal, row.organization_id)
    if row.space_type == "personal":
        raise CubeError("FORBIDDEN", "个人空间由本人通过个人入口管理")
    if row.owner_actor_id != principal.actor_id and not is_org_admin(principal):
        raise CubeError("FORBIDDEN", "只有空间负责人或本公司管理员能归档知识空间")
    if row.archived_at is not None:
        return {"space_id": space_id, "archived": True, "version": None,
                "note": "空间已归档（重复调用不会产生第二次归档）"}
    conn.execute(
        text("UPDATE knowledge_spaces SET archived_at = now() WHERE space_id = :s"),
        {"s": space_id},
    )
    from . import review_work as _rw_rel
    _rw_rel.release_space_claims(conn, space_id, "space_archived")
    audit(conn, principal, "archive_knowledge_space", space_id,
          {"name": row.name, "reason": reason})
    return {"space_id": space_id, "name": row.name, "archived": True,
            "note": "空间已归档：只读，条目与版本全部保留，可恢复"}


def restore_space(conn: Any, principal: Principal, space_id: str) -> dict:
    """恢复知识空间：归档只冻结写入，从不删数据，恢复即可继续写。"""
    row = conn.execute(
        text("SELECT space_id, space_type, name, owner_actor_id, organization_id, "
             "archived_at FROM knowledge_spaces WHERE space_id = :s"),
        {"s": space_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识空间不存在")
    require_org(conn, principal, row.organization_id)
    if row.space_type == "personal":
        raise CubeError("FORBIDDEN", "个人空间由本人通过个人入口管理")
    if row.owner_actor_id != principal.actor_id and not is_org_admin(principal):
        raise CubeError("FORBIDDEN", "只有空间负责人或本公司管理员能恢复知识空间")
    if row.archived_at is None:
        return {"space_id": space_id, "archived": False,
                "note": "空间未归档（重复调用不会产生第二次恢复）"}
    conn.execute(
        text("UPDATE knowledge_spaces SET archived_at = NULL WHERE space_id = :s"),
        {"s": space_id},
    )
    audit(conn, principal, "restore_knowledge_space", space_id, {"name": row.name})
    return {"space_id": space_id, "name": row.name, "archived": False,
            "note": "空间已恢复，可以继续写入"}


def _can_write_space(conn: Any, principal: Principal, space_row: Any) -> bool:
    """知识空间写入权。

    个人空间：仅本人可写，阻止他人写入老板/员工的私人知识空间。
    公司空间：持任一有效组织授权的成员可写。
    项目空间：须是该空间所绑定项目的成员。
    """
    if space_row.space_type == "personal":
        return space_row.owner_actor_id == principal.actor_id
    if space_row.space_type == "company":
        return is_org_member(conn, principal.actor_id, space_row.organization_id)
    if space_row.project_id:
        return is_project_member(conn, principal.actor_id, space_row.project_id)
    return space_row.owner_actor_id == principal.actor_id


def _has_space_can_confirm(conn: Any, principal: Principal, space_id: str) -> bool:
    """这个身份在这个空间上是否持**有效** can_confirm（= 知识管理员）。

    判定读的是与 `confirm_candidate` 同一份 knowledge_grants 行：
    空间级授权（item_id 为空且 space_id 匹配）即可。
    """
    row = conn.execute(
        text(
            "SELECT 1 FROM knowledge_grants "
            "WHERE actor_id = :aid AND organization_id = :oid "
            "AND space_id = :sid AND can_confirm AND revoked_at IS NULL LIMIT 1"
        ),
        {"aid": principal.actor_id, "oid": principal.organization_id, "sid": space_id},
    ).one_or_none()
    return row is not None


def _is_project_leader(conn: Any, principal: Principal, project_id: str) -> bool:
    """是不是该项目的负责人（owner / manager）。"""
    from .auth import project_role

    return project_role(conn, principal.actor_id, project_id) in ("owner", "manager")


def assert_kind_writable(conn: Any, principal: Principal, space_row: Any, kind: str) -> None:
    """**类别权限**：谁有权写哪一类。越权 → FORBIDDEN，**不静默改写成别的类别**。

    口径（2026-11-30 定）：
    - `knowledge`：任何对该空间有写权的人都能写（普通成员只写这一类）；
    - `decision`：本公司管理员、空间负责人、该项目的负责人（owner/manager）、
      以及该空间持 can_confirm 授权的知识管理员；
    - `capability` / `template`：知识管理员（该空间持 can_confirm 授权）、
      本公司管理员、空间负责人。

    为什么「能力 / 模板」不留给项目负责人：公司库里的能力与模板会被所有项目照着做，
    这一步不是「把这次的做法记下来」，是「定一条以后都要照着做的规矩」，
    所以只留给知识管理员与管理员。
    """
    if kind == KIND_KNOWLEDGE:
        return
    is_admin = is_org_admin(principal)
    is_space_owner = space_row.owner_actor_id == principal.actor_id
    is_keeper = _has_space_can_confirm(conn, principal, space_row.space_id)
    if kind == KIND_DECISION:
        if is_admin or is_space_owner or is_keeper:
            return
        if space_row.project_id and _is_project_leader(conn, principal, space_row.project_id):
            return
        raise CubeError(
            "FORBIDDEN",
            "「决策」类知识只能由本公司管理员、空间负责人、项目负责人（owner/manager）"
            "或该空间的知识管理员写入",
        )
    if not (is_admin or is_space_owner or is_keeper):
        raise CubeError(
            "FORBIDDEN",
            "「%s」类知识只能由该空间的知识管理员、本公司管理员或空间负责人写入"
            % KIND_LABELS[kind],
        )


def _assert_task_reference(conn: Any, principal: Principal, task_id: str | None) -> str | None:
    """**引用的任务必须真实存在、属本公司，且提案人有权读它**。

    为什么要有这道校验（2026-11-16 P3 最终收口，定点缺口）：
    提案里的 task_id 原来只是**原样存下来**——不存在的任务、别的组织的任务、
    提案人根本读不到的任务，都能被写进知识版本的来源字段。
    于是「这条知识依据某条任务」这句话可能根本不成立，事后也查不下去。

    口径与**任务读取完全同一套**（复用 service.get_task 的既有判定），
    不另写一套可见性：能读它，才允许引用它。
    外层那道 **is_project_member 前置**也一并复用（总控 #6911779744 定点核对②）：
    少了它，撤权身份靠「持工位」或「历史提交」就能绕过任务级判定。
    """
    if not (task_id or "").strip():
        return None
    from .service import (_can_read_task_detail, _load_task,
                            _project_id_of_task)

    task = _load_task(conn, task_id.strip())        # 不存在 → NOT_FOUND
    if task.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能引用其它组织的任务作为依据")
    project_id = _project_id_of_task(conn, task)
    # **外层成员门禁**（总控 #6911779744 定点核对②）：与 get_task 完全同一道前置。
    # 少了这一道，**撤权后的身份**仍可能因为「持工位」或「历史提交过」
    # 通过下面的任务级判定，从而把一条已经对它关闭的任务写进知识来源字段。
    if not is_project_member(conn, principal.actor_id, project_id):
        raise CubeError("FORBIDDEN", "不是该项目成员，不能引用该任务作为依据")
    if not _can_read_task_detail(conn, principal, task, project_id):
        raise CubeError("FORBIDDEN", "无权把该任务作为依据引用")
    return task.task_id


def _replay_by_key(conn: Any, principal: Principal, idempotency_key: str,
                  space_id: str | None = None,
                  item_id: str | None = None,
                  title: str | None = None,
                  body: str | None = None,
                  source: str | None = None) -> Any:
    """**按请求编号**查回上一次的真实结果（超时重试用）。

    口径（2026-11-16 P3 最终收口，定点缺口）：
    **同编号 + 同内容 + 那次尝试仍在待确认** 才认定是「上一次调用超时后的重试」，
    返回那条**真实存在**的结果，不再造第二条。

    为什么只看「仍在待确认」：上一次尝试如果已经被确认或撤回，
    说明它已经走完生命周期，此时再来同样的一次请求是**新的提案**，
    不是重试——拿旧结果回放反而会让调用方拿到一个已定状态的版本。

    同编号但内容不同 → **不算重试**，那是另一次提案（编号是客户端自选的，
    不是跨请求契约），由调用方去新建，不在这里拦。

    范围与既有收据一致：编号的作用域是「某个身份的某个动作」，不是全局字符串。
    找不到就返回 None（这是第一次调用）。
    """
    rows = conn.execute(
        text(
            "SELECT v.version_id, v.item_id, v.version_no, v.body, v.source, v.status, "
            "       i.title, i.space_id, i.kind FROM knowledge_versions v "
            "JOIN knowledge_items i ON i.item_id = v.item_id "
            "WHERE v.proposed_by = :a AND v.idempotency_key = :k "
            "  AND v.status = 'candidate' "
            "ORDER BY v.created_at DESC"
        ),
        {"a": principal.actor_id, "k": idempotency_key},
    ).all()
    for row in rows:
        if space_id is not None and row.space_id != space_id:
            continue
        if item_id is not None and row.item_id != item_id:
            continue
        if title is not None and row.title != title:
            continue
        if body is not None and row.body != body:
            continue
        if source is not None and row.source != source:
            continue
        return row
    return None


def _require_source(source: str | None, what: str) -> str:
    """**来源必填且非空**：更正必须说清依据来源。

    原来 source 是必填形参，但传空串照样落库——
    于是知识版本可以有一条「没有来源」的来源字段，事后无从核对。
    """
    text = (source or "").strip()
    if not text:
        raise CubeError("INVALID_ARGUMENT", f"{what}必须写清依据来源，来源不能为空")
    return text


def propose_candidate(
    conn: Any, principal: Principal, space_id: str, title: str, body: str,
    source: str, task_id: str | None = None, idempotency_key: str | None = None,
    kind: str | None = None, *, shared_destination_only: bool = False,
) -> dict:
    """提交有来源的经验候选。候选不等于可信知识。

    §kind§ 是**可选**的知识类别（封闭取值：decision 决策 / knowledge 知识 /
    capability 能力 / template 模板）；不传 = 默认「知识」。
    类别写在**条目**上，不随版本改。
    越权写类别 → FORBIDDEN，**不静默改写成别的类别**。
    """
    kind = normalize_kind(kind)
    row = conn.execute(
        text("SELECT space_id, space_type, owner_actor_id, organization_id, project_id, "
             "archived_at, restricted FROM knowledge_spaces WHERE space_id = :s"),
        {"s": space_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识空间不存在")
    require_org(conn, principal, row.organization_id)

    # 仅组织归属不够：必须确有该空间的写入权
    if not _can_write_space(conn, principal, row):
        raise CubeError("FORBIDDEN", "无权向该知识空间写入")
    if shared_destination_only and row.space_type not in ("company", "project"):
        raise CubeError("INVALID_ARGUMENT", "公开候选只能提交到公司或项目知识空间")
    # 类别权限（2026-11-30）：写哪一类是**分层的**，越权直接拒。
    assert_kind_writable(conn, principal, row, kind)
    # 归档空间只读：挡住新增内容（2026-11-16 P3-2）
    assert_space_writable(conn, row, "新增知识")

    # 引用的任务必须真实且有权读（2026-11-16 P3 最终收口）。
    # 注意：**候选的 source 这里不强制非空**——SOP §5 明确「候选没有来源可以提，
    # 但不能作为可信依据」，那是确认环节的判断，不是提案环节的拦截。
    # 同条新版提案才强制来源非空（那是对既有已确认知识的更正，必须说清依据）。
    task_id = _assert_task_reference(conn, principal, task_id)

    # **超时重试 → 返回真实结果**（2026-11-16 P3 最终收口）。
    # 判据是**客户端自己给的请求编号**（idempotency_key）+ 同一身份 + **同一份内容**：
    #   同编号 + 同内容 + 那次尝试仍在待确认 → 认定是超时重试，返回**已存在的那条**，
    #                     不再造第二条（重试安全）；若那次尝试已被确认/撤回，
    #                     则视为新的一次提案，照旧新建。
    #   同编号 + 不同内容 → 视为**另一次提案**（编号是客户端自选的，不是跨请求契约），
    #                     照旧新建一条，不报冲突、不静默改写。
    #   没有编号 → 一律新建。刻意**不按内容去重**：内容相同的两次提案是两次真实提案
    #   （重复项怎么处置由知识管理员按 SOP §2 判定），不能被系统悄悄吞掉一条。
    if idempotency_key:
        dup = _replay_by_key(conn, principal, idempotency_key, space_id=space_id,
                             title=title, body=body, source=source)
        if dup is not None:
            return {"item_id": dup.item_id, "version_id": dup.version_id,
                    "version_no": dup.version_no, "status": CANDIDATE,
                    "kind": dup.kind,
                    "replayed": True,
                    "note": "该请求编号已有同一份候选，返回既有结果（未重复创建）"}

    item_id = new_id("kitem")
    version_id = new_id("kver")
    _meta = _confirmation_meta(conn, row, item_id, principal.actor_id)
    conn.execute(
        text(
            """
            INSERT INTO knowledge_items (item_id, organization_id, space_id, owner_actor_id,
                                         title, kind)
            VALUES (:i, :o, :s, :a, :t, :k)
            """
        ),
        {"i": item_id, "o": principal.organization_id, "s": space_id,
         "a": principal.actor_id, "t": title, "k": kind},
    )
    conn.execute(
        text(
            """
            INSERT INTO knowledge_versions
                (version_id, item_id, version_no, status, body, source, task_id,
                 proposed_by, delegation_id, content_hash, idempotency_key,
                 confirmer_actor_id, review_branch)
            VALUES (:v, :i, 1, 'candidate', :b, :src, :task, :by, :del, :h, :idem,
                    :confirmer, :branch)
            """
        ),
        {"v": version_id, "i": item_id, "b": body, "src": source, "task": task_id,
         "by": principal.actor_id, "del": principal.delegation_id,
         "h": _sha(body), "idem": idempotency_key,
         "confirmer": _meta["confirmer_actor_id"], "branch": _meta["review_branch"]},
    )
    audit(conn, principal, "propose_knowledge_candidate", item_id,
          {"space_id": space_id, "version_id": version_id, "source": source,
           "kind": kind, "confirmer_actor_id": _meta["confirmer_actor_id"],
           "review_branch": _meta["review_branch"],
           "confirmation_status": _meta["confirmation_status"]})
    return {"item_id": item_id, "version_id": version_id, "status": CANDIDATE,
            "kind": kind, **_meta,
            "note": "候选已保存，未经有权确认前不可作为可信依据"}


REVIEW_RESOLUTION_SUPPLEMENT = "supplement"   # 退回补充：明确缺项与补证/改法，可在原条目补正重提
REVIEW_RESOLUTION_REJECT = "reject"             # 不予采纳：结束该候选；旧 confirmed 版本/历史仍保留
_REVIEW_EMPTY_REASONS = {
    "不通过", "不同意", "不行", "驳回", "退回", "退回补充", "不予采纳", "不采纳",
    "待核", "再看看", "再改改", "再修改", "未完成", "证据不足", "质量不行", "不合格",
    "no", "reject", "todo", "tbd", "pending", "looks bad",
}


def _nonpass_review_reason(reason: str | None, resolution: str) -> str:
    """非通过结论理由必填且不能空话；退回补充还必须写出缺项与补证/改法。"""
    if resolution not in (REVIEW_RESOLUTION_SUPPLEMENT, REVIEW_RESOLUTION_REJECT):
        raise CubeError("INVALID_ARGUMENT", "resolution 只能是 supplement（退回补充）或 reject（不予采纳）")
    text = (reason or "").strip()
    meaningful = "".join(ch for ch in text if ch.isalnum())
    if len(meaningful) < 8 or text.lower() in _REVIEW_EMPTY_REASONS:
        raise CubeError(
            "INVALID_ARGUMENT",
            "退回补充/不予采纳必须写明具体理由，不能留空或只写空话；退回补充请写清缺项、要补的证据或改法，"
            "以及哪些内容可保留/如何再次送审；不予采纳请说明不符合哪条标准。",
        )
    return text


def reject_candidate(conn: Any, principal: Principal, version_id: str,
                     reason: str | None = None,
                     resolution: str = REVIEW_RESOLUTION_REJECT) -> dict:
    """评审人给出**非通过**的明确结论（不采纳 / 退回补充），并写入评审记录、审计与提案人收件箱。

    复用既有状态机：候选都转 revoked，不进入可信查询；knowledge_reviews.decision 仍为既有 revoke。
    仅新增最小可表达字段 resolution：supplement=退回补充（可在原条目补正重提），reject=不予采纳（结束）。
    权限校验与 confirm_candidate 完全同源（当前合法、独立于提出者及代理链的确认人）；理由必填且不能空话。
    """
    resolution = resolution or REVIEW_RESOLUTION_REJECT
    if resolution not in (REVIEW_RESOLUTION_SUPPLEMENT, REVIEW_RESOLUTION_REJECT):
        raise CubeError("INVALID_ARGUMENT", "resolution 只能是 supplement（退回补充）或 reject（不予采纳）")
    row = conn.execute(
        text(
            """
            SELECT v.version_id, v.item_id, v.version_no, v.status, v.proposed_by,
                   i.organization_id, i.title
            FROM knowledge_versions v
            JOIN knowledge_items i ON i.item_id = v.item_id
            WHERE v.version_id = :v
            """
        ),
        {"v": version_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识版本不存在")
    require_org(conn, principal, row.organization_id)
    if row.status != CANDIDATE:
        raise CubeError("INVALID_TRANSITION", f"版本当前状态 {row.status} 不可不采纳")

    # 与 confirm_candidate 同源：私人/受限/普通项目岗位回避、撤岗/停用/跨企业/同链自审全部走同一资格判定。
    _sp = _item_space(conn, row.item_id)
    if _sp is not None:
        assert_space_writable(conn, _sp, "评审知识候选")
    _branch = _review_branch_of(_sp.space_type) if _sp is not None else None
    if _branch is None:
        raise CubeError("FORBIDDEN", "个人空间知识不能由他人评审")
    if same_delegation_chain(conn, principal.actor_id, row.proposed_by):
        raise CubeError("FORBIDDEN", "执行者及其同一代理链不能评审自己提交的知识")
    if _sp is None or not _is_confirm_eligible(conn, principal, _sp, row.item_id, row.proposed_by):
        raise CubeError(
            "FORBIDDEN",
            "当前身份不是该知识候选的合法评审人（需在项目/空间或条目授权范围内、处于启用状态，且独立于提出者及其代理链）",
        )
    why = _nonpass_review_reason(reason, resolution)

    # 并发加固：从 candidate 到 revoked 的一次性转移；第二次并发不能重复落评审记录。
    _upd = conn.execute(
        text("UPDATE knowledge_versions SET status = 'revoked', revoked_at = now() "
             "WHERE version_id = :v AND status = 'candidate'"),
        {"v": version_id},
    )
    if (_upd.rowcount or 0) == 0:
        raise CubeError("INVALID_TRANSITION", "该候选已被确认或撤回，不能重复评审")
    conn.execute(
        text(
            """
            INSERT INTO knowledge_reviews (review_id, version_id, item_id, reviewer_actor_id,
                                           delegation_id, decision, reason, resolution, review_branch)
            VALUES (:r, :v, :i, :a, :d, 'revoke', :why, :res, :br)
            """
        ),
        {"r": new_id("krev"), "v": version_id, "i": row.item_id,
         "a": principal.actor_id, "d": principal.delegation_id,
         "why": why, "res": resolution, "br": _branch},
    )
    from . import review_work as _rw_reject
    _rw_reject.complete_review(conn, principal, "knowledge_candidate", version_id, row.version_no, resolution)
    # 收件箱：提案人必须收到明确结论与评审意见；从 summary 可追溯原条目/版本。
    from . import inbox as _inbox_kr
    _inbox_kr.emit_knowledge_reviewed(
        conn, principal, organization_id=row.organization_id,
        recipient_actor_id=row.proposed_by, item_id=row.item_id,
        title=row.title, version_id=version_id, accepted=False,
        reason=why, resolution=resolution,
    )
    audit(conn, principal, "reject_knowledge_candidate", version_id,
          {"title": row.title, "reason": why, "resolution": resolution, "review_branch": _branch})
    return {"version_id": version_id, "item_id": row.item_id,
            "status": REVOKED, "rejected": True, "resolution": resolution,
            "reason": why, "review_branch": _branch,
            "reviewer_actor_id": principal.actor_id}

def propose_revision(
    conn: Any, principal: Principal, item_id: str, body: str, source: str,
    task_id: str | None = None, idempotency_key: str | None = None,
) -> dict:
    """**同条新版提案**：给同一条已确认知识提一个新版候选（不新建条目）。

    为什么要有它（2026-11-16 P3-2 真实缺口）：
    `propose_candidate` 只会**新建条目 + v1**。于是「发现一条知识写错了」时，
    唯一可走的路是先撤回整条、再新建一条——**旧版被抹掉**，
    违反「不覆盖历史、旧版可追溯」，也无法体现「这条知识被更正过」。

    本函数只做**提案**，不做确认：
    - 旧版本保持 confirmed 且**仍然有效**，直到新版被独立确认后才转 superseded；
    - 提案人不能确认自己的提案（沿用 `confirm_candidate` 的独立确认约束）；
    - 同一条目**同时只能有一个待确认候选**，避免两个新版互相覆盖；
    - 来源必填：更正必须说清依据来源，不接受「我觉得原来错了」。
    """
    item = conn.execute(
        text("SELECT item_id, organization_id, space_id, title, kind FROM knowledge_items "
             "WHERE item_id = :i"),
        {"i": item_id},
    ).one_or_none()
    if item is None:
        raise CubeError("NOT_FOUND", "知识条目不存在")
    require_org(conn, principal, item.organization_id)

    space = conn.execute(
        text("SELECT space_id, space_type, owner_actor_id, project_id, organization_id, "
             "archived_at, restricted FROM knowledge_spaces WHERE space_id = :s"),
        {"s": item.space_id},
    ).one_or_none()
    if space is None:
        raise CubeError("NOT_FOUND", "知识空间不存在")
    if not _can_write_space(conn, principal, space):
        raise CubeError("FORBIDDEN", "无权向该知识空间写入")
    # 类别权限（2026-11-30）：**类别不随版本改**，所以要写这一类的版本，
    # 就必须有写这一类的权限——否则「分层」只在新建时生效，等于没有。
    assert_kind_writable(conn, principal, space, item.kind)
    # 归档空间只读：挡住同条新版（2026-11-16 P3-2）
    assert_space_writable(conn, space, "提交新版候选")

    # 来源必填非空 + 引用的任务必须真实且有权读（2026-11-16 P3 最终收口）
    source = _require_source(source, "提交同条新版候选")
    task_id = _assert_task_reference(conn, principal, task_id)

    # 当前有效版本：正常修订已有 confirmed 条目；若首次候选被评审人**退回补充**且尚无 confirmed 版本，
    # 允许原提出者沿同一 item 补正重提（保留 item/标题/类别与 v1 评审历史）；最终不采纳/撤回不可同条重提。
    cur = _current_version(conn, item_id)
    last = conn.execute(text(
        "SELECT v.version_id, v.version_no, v.status, v.proposed_by, "
        "       (SELECT r.resolution FROM knowledge_reviews r WHERE r.version_id = v.version_id "
        "        ORDER BY r.created_at DESC LIMIT 1) AS resolution "
        "FROM knowledge_versions v WHERE v.item_id = :i ORDER BY v.version_no DESC LIMIT 1"
    ), {"i": item_id}).one_or_none()
    repair_after_return = False
    if cur is None:
        if last is not None and last.status == "revoked":
            if (last.resolution == REVIEW_RESOLUTION_SUPPLEMENT
                    and last.proposed_by == principal.actor_id):
                repair_after_return = True
            else:
                raise CubeError("INVALID_TRANSITION",
                                "该条目最近的候选已被最终不采纳或由提出者撤回，不能同条补正重提；"
                                "仅评审人标记为退回补充（supplement）的候选可由原提出者沿原条目补正重提。"
                                "如需全新提案请用 propose_candidate 新建并说明与原条目的关系")
        else:
            raise CubeError("INVALID_TRANSITION",
                            "该条目还没有可补正重提的已退回候选或已确认版本；首次提案请用 propose_candidate")
    cur_version_id = cur.version_id if cur is not None else None

    # 同一条目同时只能有一个待确认候选。
    pending = conn.execute(
        text("SELECT version_id, proposed_by, body, source FROM knowledge_versions "
             "WHERE item_id = :i AND status = 'candidate' LIMIT 1"),
        {"i": item_id},
    ).one_or_none()
    if pending is not None:
        # **超时重试 → 返回真实结果**（2026-11-16 P3 最终收口）：
        # 判据是**客户端自己给的请求编号** + 同一身份 + 同一条目 + **同一份内容**：
        # 同编号 + 同内容 → 认定是上一次调用超时后的重试，返回**既有那条**，
        # 不报冲突也不重复写；同编号但内容不同 → 那是另一次更正尝试，
        # 照旧按「该条目已有待确认候选」拒绝（不是重试，不放行）。
        # 没有编号时一律照旧拒绝：同一条目本来就只允许一个待确认候选。
        if idempotency_key:
            dup = _replay_by_key(conn, principal, idempotency_key, item_id=item_id,
                                 body=body, source=source)
            if dup is not None:
                return {"item_id": item_id, "version_id": dup.version_id,
                        "status": CANDIDATE, "current_version_id": cur_version_id,
                        "replayed": True,
                        "note": "该请求编号已有同一份更正稿，返回既有结果（未重复创建）"}
        raise CubeError("INVALID_TRANSITION",
                        "该条目已有待确认候选，请先等它被确认或撤回")

    max_no = int(conn.execute(
        text("SELECT COALESCE(MAX(version_no), 0) AS n FROM knowledge_versions "
             "WHERE item_id = :i"),
        {"i": item_id},
    ).scalar())
    version_id = new_id("kver")
    _meta = _confirmation_meta(conn, space, item_id, principal.actor_id)
    try:
        conn.execute(
            text(
                """
                INSERT INTO knowledge_versions
                    (version_id, item_id, version_no, status, body, source, task_id,
                     proposed_by, delegation_id, content_hash, idempotency_key,
                     confirmer_actor_id, review_branch)
                VALUES (:v, :i, :n, 'candidate', :b, :src, :task, :by, :del, :h, :idem,
                        :confirmer, :branch)
                """
            ),
            {"v": version_id, "i": item_id, "n": max_no + 1, "b": body, "src": source,
             "task": task_id, "by": principal.actor_id, "del": principal.delegation_id,
             "h": _sha(body), "idem": idempotency_key,
             "confirmer": _meta["confirmer_actor_id"], "branch": _meta["review_branch"]},
        )
    except Exception as exc:  # noqa: BLE001 - 唯一冲突在此归一为业务错误
        # ux_knowledge_single_candidate：并发下另一个新版先插进来了。
        raise CubeError("INVALID_TRANSITION",
                        "该条目已有待确认候选，请先等它被确认或撤回") from exc
    audit(conn, principal, "propose_knowledge_revision", item_id,
          {"version_id": version_id, "version_no": max_no + 1, "source": source,
           "current_version_id": cur_version_id,
           "confirmer_actor_id": _meta["confirmer_actor_id"], "review_branch": _meta["review_branch"],
           "confirmation_status": _meta["confirmation_status"]})
    return {"item_id": item_id, "version_id": version_id, "version_no": max_no + 1,
            "status": CANDIDATE, "current_version_id": cur_version_id,
            "repair_after_return": repair_after_return,
            **_meta,
            "note": ("退回补正的新版候选已保存（原条目保留）；提交后等待独立评审人再次确认" if repair_after_return
                     else "同条新版候选已保存；旧版仍然有效，直到新版被独立确认后才被取代")}


def withdraw_candidate(conn: Any, principal: Principal, version_id: str,
                       reason: str | None = None) -> dict:
    """**提出者撤回**自己尚未被确认的候选。

    与 `reject_candidate` 的区别（2026-11-16 P3-2 真实缺口）：
    - `reject_candidate` 是**评审人**动作：需要 can_confirm 能力位，写入
      knowledge_reviews（decision=revoke），语义是「这条不采纳」；
    - 本函数是**提出者**动作：撤回自己那条还没人审的候选，**不需要确认权**，
      也**不产生评审记录**——没人审过，就不该有评审痕迹。

    撤回后该候选不再出现在待确认队列；已存在的历史版本与来源仍可追溯。
    """
    row = conn.execute(
        text(
            """
            SELECT v.version_id, v.item_id, v.status, v.proposed_by,
                   i.organization_id, i.title
            FROM knowledge_versions v
            JOIN knowledge_items i ON i.item_id = v.item_id
            WHERE v.version_id = :v
            """
        ),
        {"v": version_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识版本不存在")
    require_org(conn, principal, row.organization_id)
    if row.status != CANDIDATE:
        raise CubeError("INVALID_TRANSITION", f"版本当前状态 {row.status} 不可撤回")
    if row.proposed_by != principal.actor_id:
        raise CubeError("FORBIDDEN", "只能撤回自己提出的候选")

    _upd = conn.execute(
        text("UPDATE knowledge_versions SET status = 'revoked', revoked_at = now() "
             "WHERE version_id = :v AND status = 'candidate'"),
        {"v": version_id},
    )
    if (_upd.rowcount or 0) == 0:
        raise CubeError("INVALID_TRANSITION", "该候选已被确认或撤回，不能重复撤回")
    from . import review_work as _rw_rel
    _rw_rel.release_subject_claims(conn, "knowledge_candidate", version_id, "candidate_withdrawn")
    audit(conn, principal, "withdraw_knowledge_candidate", version_id,
          {"title": row.title, "reason": reason})
    return {"version_id": version_id, "item_id": row.item_id,
            "status": REVOKED, "withdrawn": True}

def evidence_referenced_by_visible_item(conn: Any, principal: Principal,
                                       evidence_id: str) -> bool:
    """这份原件**是否已被公司知识收录**——即存在一条**当前身份有权看到**的
    已确认知识条目，其 source 指向这份原件。

    source 形如 evidence:ev-xxxxxxxx#章节名（2026-11-02 起知识入库统一用这个形状）。

    用途：给「读原件」这件事一个**收窄且可解释**的授权口径——
    公司资料进了公司知识库之后，公司成员就能读到原件本身；
    **没进知识库的成果不因此放宽**（个人提交的私密成果仍按原有两条判定）。

    判定复用条目级可见性 _item_visible：跨数据域、个人空间、
    无授权空间里的条目一律不算数。
    """
    if not evidence_id:
        return False
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT i.item_id
            FROM knowledge_versions v
            JOIN knowledge_items i ON i.item_id = v.item_id
            WHERE v.status = 'confirmed' AND v.source LIKE :pat
            """
        ),
        {"pat": "evidence:" + evidence_id + "%"},
    ).all()
    for r in rows:
        if _item_visible(conn, principal, r.item_id):
            return True
    return False


def list_pending(conn: Any, principal: Principal) -> dict:
    """列出**当前身份是实际确认对象或有权确认**的候选知识。

    2026-12-26 修正（总控 HOLD）：
    - 私人空间候选完全不进入任何人的待办/待分派列表，不泄露标题、提交人、空间、正文等任何元数据；
    - 受限项目只按显式空间/条目 can_confirm 授权 + 项目负责人路由，企业级公司/项目作用域与管理员/空间负责人身份不穿透；
    - 只有实际在路由名单内、启用、独立于提出者及其代理链的确认人才 can_confirm；无合法确认人时由提交方得到明确阻塞，
      管理员 needs_assignment 只显示其有权看到的非私人、非未授权受限候选。
    """
    rows = conn.execute(
        text(
            """
            SELECT v.version_id, v.item_id, v.version_no, v.body, v.source,
                   v.proposed_by, v.created_at, v.task_id,
                   v.confirmer_actor_id, v.review_branch,
                   i.title, i.organization_id, i.kind,
                   s.name AS space_name, s.space_type, s.space_id,
                   s.owner_actor_id, s.project_id, s.organization_id AS space_org,
                   s.restricted
            FROM knowledge_versions v
            JOIN knowledge_items i ON i.item_id = v.item_id
            JOIN knowledge_spaces s ON s.space_id = i.space_id
            WHERE v.status = 'candidate' AND i.organization_id = :oid
            ORDER BY v.created_at DESC
            LIMIT 200
            """
        ),
        {"oid": principal.organization_id},
    ).all()

    pending, needs_assignment, not_mine = [], [], 0
    from . import review_work as _rw_pending
    privileged = is_org_admin(principal) or has_role(
        conn, principal.actor_id, principal.organization_id, "admin")
    for r in rows:
        # 私人候选：一律不进入待办/待分派，连计数都不区分身份；不输出任何标题/提出人/空间/正文。
        if r.space_type == "personal":
            continue
        target = _first_independent_confirmer(conn, r, r.item_id, r.proposed_by)
        branch = r.review_branch or _review_branch_of(r.space_type)
        restricted_project = bool(r.space_type == "project" and getattr(r, "restricted", False))
        explicit_holders = _explicit_confirm_grant_actor_ids(
            conn, r.organization_id, r.space_id, r.item_id)
        if restricted_project:
            # 受限项目列表可见性同样不因管理员身份穿透：仅项目成员、提出者、显式空间/条目确认授权人可见。
            visible = (bool(r.project_id) and is_project_member(conn, principal.actor_id, r.project_id)) \
                or principal.actor_id in explicit_holders \
                or principal.actor_id == r.proposed_by
        else:
            visible = _item_visible(conn, principal, r.item_id)
        self_proposed = same_delegation_chain(conn, principal.actor_id, r.proposed_by)
        eligible = _is_confirm_eligible(conn, principal, r, r.item_id, r.proposed_by)
        assigned_me = bool(target and target == principal.actor_id)
        # 待办只给真正可确认/被分派/自己提的候选；普通可读者、同链他人、撤权后的人不再进入待办。
        show_pending = eligible or assigned_me or (visible and principal.actor_id == r.proposed_by)
        if not show_pending:
            not_mine += 1
        else:
            if self_proposed:
                blocked = "提出者是你或你的代理链，按规矩不能自批"
            elif not target:
                blocked = _NO_CONFIRMER_BLOCKER
            elif not eligible:
                blocked = "当前身份不在该候选的合法确认人范围内（需为项目负责人或显式空间/条目授权，且启用、未与提出者同链）"
            else:
                blocked = None
            pending.append(_rw_pending.enrich_pending(conn, principal, "knowledge_candidate", r.version_id, {
                "version_id": r.version_id, "item_id": r.item_id, "title": r.title,
                "body": r.body, "source": r.source, "proposed_by": r.proposed_by,
                "proposed_by_name": _actor_name(conn, r.proposed_by),
                "task_id": r.task_id, "space_name": r.space_name,
                "space_type": r.space_type, "version_no": r.version_no,
                "kind": r.kind,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "confirmer_actor_id": target,
                "confirmer_name": _actor_name(conn, target),
                "assigned_to_me": assigned_me,
                "review_branch": branch,
                "confirmation_status": ("pending_assigned" if target else "blocked_no_confirmer"),
                "can_confirm": eligible,
                "blocked_reason": blocked,
            }))
        if target is None and privileged:
            # 受限项目未被授权（非成员/非显式授权）的管理员不得看到元数据；普通项目保留管理员默认分派入口。
            allowed_needs = (not restricted_project) or visible
            if allowed_needs:
                needs_assignment.append({
                    "version_id": r.version_id, "item_id": r.item_id, "title": r.title,
                    "space_name": r.space_name, "space_type": r.space_type,
                    "proposed_by": r.proposed_by, "review_branch": branch,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "confirmation_status": "blocked_no_confirmer",
                    "blocked_reason": _NO_CONFIRMER_BLOCKER,
                })
    return {
        "actor_id": principal.actor_id,
        "pending": pending,
        "needs_assignment": needs_assignment,
        "filtered_out": not_mine,
        "note": "只列出当前身份可为实际确认人、项目/空间成员或显式授权人看到的非私人候选；私人候选不进入列表，无合法独立确认人的候选明确阻塞。",
    }

def _conclusion(reason: str | None) -> str:
    """确认结论的落库文本。留空也给一句**中性**、可追溯的记录，不留空白。

    为什么默认结论不能写「已核对」（2026-11-16 P3 最终收口，定点缺口）：
    原来的默认值是「已核对来源与正文，确认采纳为可信知识」——
    那是**替确认人生成了一句他没写过的核验事实**。
    确认人没给依据，就只能记「没给依据」，不能替他记「已核对」。
    真正的核验依据由**实际确认人**（独立 AI 或真人）自己写。
    """
    text = (reason or "").strip()
    return text or "未填写核验依据"


def confirm_candidate(
    conn: Any, principal: Principal, version_id: str, idempotency_key: str | None = None,
    reason: str | None = None,
) -> dict:
    """确认候选。执行者及其同一代理链不能确认自己提交的知识。

    `reason` = **确认人的结论／审核依据**，会写进 `knowledge_reviews.reason`。
    以前确认接口只收 version_id，成功的确认**不留任何依据**——事后无法回答
    「这条知识当初凭什么被采信」。这里做最小补齐：结论可留空（普通候选不要求
    逐段读原文），但落库时必须有值，留空则记默认结论。
    """
    row = conn.execute(
        text(
            """
            SELECT v.version_id, v.item_id, v.version_no, v.status, v.proposed_by, v.source, v.body,
                   i.organization_id, i.title
            FROM knowledge_versions v
            JOIN knowledge_items i ON i.item_id = v.item_id
            WHERE v.version_id = :v
            """
        ),
        {"v": version_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识版本不存在")
    require_org(conn, principal, row.organization_id)

    if row.status != CANDIDATE:
        raise CubeError("INVALID_TRANSITION", f"版本当前状态 {row.status} 不可确认")

    # 归档空间只读：新内容不能生效（2026-11-16 P3-2）
    _sp = _item_space(conn, row.item_id)
    if _sp is not None:
        assert_space_writable(conn, _sp, "确认新知识")
    _branch = _review_branch_of(_sp.space_type) if _sp is not None else None
    if _branch is None:
        raise CubeError("FORBIDDEN", "个人空间知识不能由他人确认")

    # 执行者与其同一委托链（含替身）不得把自己提交的知识确认成可信
    if same_delegation_chain(conn, principal.actor_id, row.proposed_by):
        raise CubeError(
            "FORBIDDEN",
            "执行者及其同一代理链不能确认自己提交的知识为独立可信知识",
        )
    # 2026-12-26：确认资格与路由同源——受限项目只认显式空间/条目授权+项目负责人，
    # 企业级作用域不穿透；条目级授权持有人不被过滤；管理员/空间负责人既有身份不越过受限边界。
    if _sp is None or not _is_confirm_eligible(conn, principal, _sp, row.item_id, row.proposed_by):
        raise CubeError(
            "FORBIDDEN",
            "当前身份不是该知识候选的合法确认人（需在项目/空间或条目授权范围内、处于启用状态，且独立于提出者及其代理链）",
        )

    # 同事务：前一条 confirmed 转 superseded，本条转 confirmed
    conn.execute(
        text("UPDATE knowledge_versions SET status = 'superseded' "
             "WHERE item_id = :i AND status = 'confirmed'"),
        {"i": row.item_id},
    )
    # 并发加固：确认是**从 candidate 走到 confirmed 的一次性转移**。
    # 只按 version_id 更新时，两个并发确认都会以为自己成功了，
    # 于是同一条候选留下两条评审记录。这里用状态条件 + 行数判断把第二次挡成业务错误。
    _upd = conn.execute(
        text("UPDATE knowledge_versions SET status = 'confirmed', review_branch = :br, "
             "confirmer_actor_id = :a WHERE version_id = :v AND status = 'candidate'"),
        {"v": version_id, "br": _branch, "a": principal.actor_id},
    )
    if (_upd.rowcount or 0) == 0:
        raise CubeError("INVALID_TRANSITION", "该候选已被确认或撤回，不能重复确认")
    conn.execute(
        text(
            """
            INSERT INTO knowledge_reviews (review_id, version_id, item_id, reviewer_actor_id,
                                           delegation_id, decision, reason, review_branch)
            VALUES (:r, :v, :i, :a, :d, 'confirm', :why, :br)
            """
        ),
        {"r": new_id("krev"), "v": version_id, "i": row.item_id,
         "a": principal.actor_id, "d": principal.delegation_id, "why": _conclusion(reason),
         "br": _branch},
    )
    from . import review_work as _rw_confirm
    _rw_confirm.complete_review(conn, principal, "knowledge_candidate", version_id, row.version_no, "confirmed")
    # 收件箱：我提的知识被采纳了，提案人必须收到。原来提完就再也没消息。
    from . import inbox as _inbox_kc
    _inbox_kc.emit_knowledge_reviewed(
        conn, principal, organization_id=row.organization_id,
        recipient_actor_id=row.proposed_by, item_id=row.item_id,
        title=row.title, version_id=version_id, accepted=True,
    )
    audit(conn, principal, "confirm_knowledge", version_id,
          {"item_id": row.item_id, "reason": _conclusion(reason),
           "review_branch": _branch, "confirmed_by": principal.actor_id})
    return {"item_id": row.item_id, "version_id": version_id, "status": CONFIRMED,
            "title": row.title, "reason": _conclusion(reason),
            "source": row.source, "summary": (row.body or "")[:200],
            "confirmed_by": principal.actor_id, "review_branch": _branch,
            "confirmer_actor_id": principal.actor_id}


def revoke_knowledge(
    conn: Any, principal: Principal, item_id: str, reason: str | None = None,
) -> dict:
    """撤回：立即退出普通检索。"""
    row = conn.execute(
        text("SELECT organization_id FROM knowledge_items WHERE item_id = :i"), {"i": item_id}
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识条目不存在")
    require_org(conn, principal, row.organization_id)
    _require_visible(conn, principal, item_id, need_revoke=True)

    conn.execute(
        text("UPDATE knowledge_versions SET status = 'revoked', revoked_at = now() "
             "WHERE item_id = :i AND status IN ('confirmed', 'candidate')"),
        {"i": item_id},
    )
    conn.execute(text("UPDATE review_claims SET released_at=now(), release_reason='knowledge_revoked' WHERE subject_type='knowledge_candidate' AND completed_at IS NULL AND released_at IS NULL AND subject_id IN (SELECT version_id FROM knowledge_versions WHERE item_id=:i)"), {"i": item_id})
    audit(conn, principal, "revoke_knowledge", item_id, {"reason": reason})
    return {"item_id": item_id, "status": REVOKED}


def grant_knowledge(
    conn: Any, principal: Principal, target_actor: str, can_confirm: bool = False,
    can_revoke: bool = False, can_grant: bool = False, space_id: str | None = None,
    item_id: str | None = None, scope: str | None = None,
) -> dict:
    """授予动作本身受权：仅 owner 或已持 can_grant_knowledge 的 Actor 可签发。

    scope（2026-12-25 Owner 裁决）：企业管理员可授予企业级「公司知识」或「项目知识」确认作用域；
    只授确认权，不得附带撤回(can_revoke)/转授权(can_grant)，不得指定空间/条目，
    不继承到私人空间、受限项目或跨企业。特殊范围仍走原有 space_id/item_id 授权。
    """
    if scope is not None:
        if scope not in (SCOPE_COMPANY, SCOPE_PROJECT):
            raise CubeError("INVALID_ARGUMENT", "scope 只能是 company（公司知识确认）或 project（项目知识确认）")
        if not is_org_admin(principal):
            raise CubeError("FORBIDDEN", "只有本公司管理员能授予企业级知识确认作用域")
        if space_id or item_id:
            raise CubeError("INVALID_ARGUMENT", "企业级 scope 授权不能同时指定 space_id 或 item_id；特殊范围请不传 scope 走原有空间/条目授权")
        if not can_confirm:
            raise CubeError("INVALID_ARGUMENT", "企业级 scope 授权必须 can_confirm=true")
        if can_revoke or can_grant:
            raise CubeError("FORBIDDEN", "知识确认作用域只授确认权，不得附带撤回(can_revoke)或转授权(can_grant)")
        target = conn.execute(text(
            "SELECT 1 FROM actors WHERE actor_id=:a AND organization_id=:o AND active = TRUE"
        ), {"a": target_actor, "o": principal.organization_id}).one_or_none()
        if target is None:
            raise CubeError("NOT_FOUND", "目标不是本企业启用中的身份")
        conn.execute(text(
            "INSERT INTO knowledge_grants (grant_id, organization_id, actor_id, space_id, item_id, "
            "can_confirm, can_revoke, can_grant, granted_by, scope) "
            "VALUES (:g, :o, :a, NULL, NULL, TRUE, FALSE, FALSE, :by, :sc)"
        ), {"g": new_id("kgrant"), "o": principal.organization_id, "a": target_actor,
            "by": principal.actor_id, "sc": scope})
        audit(conn, principal, "grant_knowledge_scope", None,
              {"target": target_actor, "scope": scope, "can_confirm": True})
        return {"target_actor": target_actor, "scope": scope, "can_confirm": True,
                "can_revoke": False, "can_grant": False}
    if not principal.is_admin and not _item_visible(conn, principal, item_id, need_grant=True):
        owner_space = conn.execute(
            text("SELECT owner_actor_id FROM knowledge_spaces WHERE space_id = :s"), {"s": space_id}
        ).one_or_none()
        is_space_owner = owner_space is not None and owner_space.owner_actor_id == principal.actor_id
        if not is_space_owner:
            raise CubeError("FORBIDDEN", "无权授予知识授权")
    # 归档空间只读：不再签发新授权（2026-11-16 P3-2）
    if space_id:
        _sp = conn.execute(
            text("SELECT space_id, space_type, owner_actor_id, project_id, "
                 "organization_id, archived_at FROM knowledge_spaces WHERE space_id = :s"),
            {"s": space_id},
        ).one_or_none()
    elif item_id:
        _sp = _item_space(conn, item_id)
    else:
        _sp = None
    item_space = _item_space(conn, item_id) if item_id and space_id else _sp
    if any(s is not None and s.space_type == "personal" for s in (_sp, item_space)):
        raise CubeError("FORBIDDEN", "个人空间只供本人，不能授予他人")
    if _sp is not None:
        assert_space_writable(conn, _sp, "签发知识授权")

    conn.execute(
        text(
            """
            INSERT INTO knowledge_grants
                (grant_id, organization_id, actor_id, space_id, item_id,
                 can_confirm, can_revoke, can_grant, granted_by)
            VALUES (:g, :o, :a, :s, :i, :cc, :cr, :cg, :by)
            """
        ),
        {"g": new_id("kgrant"), "o": principal.organization_id, "a": target_actor,
         "s": space_id, "i": item_id, "cc": can_confirm, "cr": can_revoke,
         "cg": can_grant, "by": principal.actor_id},
    )
    audit(conn, principal, "grant_knowledge", item_id, {"target": target_actor,
                                                        "can_confirm": can_confirm})
    return {"target_actor": target_actor, "can_confirm": can_confirm,
            "can_revoke": can_revoke, "can_grant": can_grant}


def list_scope_grants(conn: Any, principal: Principal) -> dict:
    """管理员查看当前有效的企业级知识确认作用域授权（只读）。"""
    if not is_org_admin(principal):
        raise CubeError("FORBIDDEN", "只有本公司管理员能查看企业级知识确认作用域授权")
    rows = conn.execute(text(
        "SELECT g.actor_id, a.name AS actor_name, g.scope, g.granted_by, g.granted_at, g.grant_id "
        "FROM knowledge_grants g LEFT JOIN actors a ON a.actor_id=g.actor_id "
        "WHERE g.organization_id=:o AND g.scope IS NOT NULL AND g.space_id IS NULL "
        "AND g.item_id IS NULL AND g.revoked_at IS NULL ORDER BY g.scope, g.actor_id, g.granted_at"
    ), {"o": principal.organization_id}).all()
    return {"grants": [{"grant_id": r.grant_id, "actor_id": r.actor_id,
                        "actor_name": r.actor_name, "scope": r.scope,
                        "granted_by": r.granted_by,
                        "granted_at": r.granted_at.isoformat() if r.granted_at else None}
                       for r in rows]}


def revoke_confirm_scope(conn: Any, principal: Principal, target_actor: str, scope: str) -> dict:
    """管理员撤回企业级知识确认作用域；不删除历史确认记录，只挡后续确认。"""
    if not is_org_admin(principal):
        raise CubeError("FORBIDDEN", "只有本公司管理员能撤回企业级知识确认作用域")
    if scope not in (SCOPE_COMPANY, SCOPE_PROJECT):
        raise CubeError("INVALID_ARGUMENT", "scope 只能是 company 或 project")
    res = conn.execute(text(
        "UPDATE knowledge_grants SET revoked_at = now() WHERE organization_id=:o AND actor_id=:a "
        "AND scope=:sc AND space_id IS NULL AND item_id IS NULL AND revoked_at IS NULL"
    ), {"o": principal.organization_id, "a": target_actor, "sc": scope})
    from . import review_work as _rw_rel
    _rw_rel.release_actor_claims(conn, principal.organization_id, target_actor, "knowledge_scope_revoked", "knowledge_candidate")
    audit(conn, principal, "revoke_knowledge_scope", None,
          {"target": target_actor, "scope": scope, "revoked": int(res.rowcount or 0)})
    return {"target_actor": target_actor, "scope": scope, "revoked": int(res.rowcount or 0)}


# ---------------------------------------------------------------- 读取与检索


def read_current(conn: Any, principal: Principal, item_id: str) -> dict:
    """只返回当前有效 confirmed 正文；candidate/revoked 永不返回。"""
    item = conn.execute(
        text(
            "SELECT item_id, organization_id, space_id, owner_actor_id, title, kind "
            "FROM knowledge_items WHERE item_id = :i"
        ),
        {"i": item_id},
    ).one_or_none()
    if item is None:
        raise CubeError("NOT_FOUND", "知识条目不存在")
    require_org(conn, principal, item.organization_id)
    _require_visible(conn, principal, item_id)

    cur = _current_version(conn, item_id)
    if cur is None:
        raise CubeError("NOT_FOUND", "该条目没有当前有效版本")

    row = conn.execute(
        text("SELECT body, source, task_id, content_hash FROM knowledge_versions WHERE version_id = :v"),
        {"v": cur.version_id},
    ).one()
    return {"item_id": item_id, "title": item.title, "version_id": cur.version_id,
            "version_no": cur.version_no, "status": cur.status, "body": row.body,
            "source": row.source, "task_id": row.task_id, "content_hash": row.content_hash,
            "kind": item.kind}


def list_versions(conn: Any, principal: Principal, item_id: str) -> dict:
    """版本历史 + **审核结论**（2026-11-16 P3-1 补）。

    确认权的人看版本时，要同时看到「为什么被采纳/不采纳、谁审的、理由是什么」，
    不必再逐条翻原文。版本正文本身仍走 `read_version`（同一份确认权判定）。
    """
    _require_visible(conn, principal, item_id, need_confirm=True)
    rows = conn.execute(
        text(
            "SELECT v.version_id, v.version_no, v.status, v.source, v.created_at, "
            "       v.proposed_by, v.confirmer_actor_id, v.review_branch AS version_branch, "
            "       rv.decision, rv.reviewer_actor_id, rv.reason, rv.resolution, rv.review_branch AS review_branch "
            "FROM knowledge_versions v "
            "LEFT JOIN LATERAL ("
            "    SELECT decision, reviewer_actor_id, reason, resolution, review_branch FROM knowledge_reviews "
            "    WHERE version_id = v.version_id ORDER BY created_at DESC LIMIT 1"
            ") rv ON TRUE "
            "WHERE v.item_id = :i ORDER BY v.version_no DESC"
        ),
        {"i": item_id},
    ).all()
    return {"item_id": item_id,
            "versions": [{"version_id": r.version_id, "version_no": r.version_no,
                          "status": r.status, "source": r.source,
                          "proposed_by": r.proposed_by,
                          "proposed_by_name": _actor_name(conn, r.proposed_by),
                          "confirmer_actor_id": r.confirmer_actor_id,
                          "confirmer_name": _actor_name(conn, r.confirmer_actor_id),
                          "reviewer_name": _actor_name(conn, r.reviewer_actor_id),
                          "review_branch": r.review_branch or r.version_branch,
                          "decision": r.decision,
                          "reviewer_actor_id": r.reviewer_actor_id,
                          "reason": r.reason,
                          "resolution": r.resolution} for r in rows]}


def read_task_basis(conn: Any, principal: Principal, item_id: str,
                    version_id: str, content_hash: str) -> str:
    """任务中已固化的依据仍受知识读取权限约束，确认过的历史版本可回查。"""
    _require_visible(conn, principal, item_id)
    row = conn.execute(
        text("SELECT body FROM knowledge_versions WHERE item_id=:i AND version_id=:v "
             "AND content_hash=:h AND status IN ('confirmed','superseded')"),
        {"i": item_id, "v": version_id, "h": content_hash},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "任务引用的知识版本已撤回或不可用")
    return row.body


def read_version(conn: Any, principal: Principal, item_id: str, version_no: int) -> dict:
    """历史版本正文只在明确批准的审核/审计权限下可读。"""
    _require_visible(conn, principal, item_id, need_confirm=True)
    row = conn.execute(
        text("SELECT version_id, version_no, status, body, source FROM knowledge_versions "
             "WHERE item_id = :i AND version_no = :n"),
        {"i": item_id, "n": version_no},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识版本不存在")
    return {"item_id": item_id, "version_id": row.version_id, "version_no": row.version_no,
            "status": row.status, "body": row.body, "source": row.source}


def _fragments(query: str) -> list[str]:
    """把查询切成可单独命中的片段。

    整串 ILIKE 的问题在真实实验里被抓到过：知识标题是《标准报价口径》，
    员工搜「价格」「多少钱」「起步价」「收费标准」全部落空，只能被迫去问人。
    整串对上了才返回，等于要求员工猜公司起标题时用的词。
    这里退一步做片段兜底——仍然是精确子串，不是全文检索，
    但召回会从「只认标题原词」变成「认得相近说法」。
    """
    q = query.strip()
    if len(q) < 3:
        return []                      # 太短的片段噪音太大，交给整串匹配
    frags = set()
    for part in _SEPARATORS.split(q):
        if not part:
            continue
        if len(part) <= 4:
            frags.add(part)
            continue
        for i in range(len(part) - 1):
            frags.add(part[i:i + 2])   # 中文按 2-gram 切
    return sorted(frags, key=len, reverse=True)


_SEPARATORS = r"[\s，。、；：！？,.;:!?/\\()（）\[\]【】\"'`~@#$%^&*+=|-]+"


def search(conn: Any, principal: Principal, query: str, limit: int = 20,
           kind: str | None = None, space_type: str | None = None,
           space_id: str | None = None) -> dict:
    """权限过滤 + 关键词检索（可**按类别过滤**）。

    先按真实身份/空间/项目/条目授权过滤，再做关键词匹配，
    且只返回当前有效 confirmed 版本。诱饵条目不会因关键词命中而泄露。

    匹配范围：标题、正文、以及条目自带的「常用问法」(aliases)。

    这里**刻意不做**自动分词或同义扩展。真实实验里做过 2-gram 分片兜底，
    召回确实上来了，但它会把「私人备注」拆成「私人」+「备注」分别匹配，
    语义被破坏——测试里当场抓到一条不该被无权者搜到的条目冒了出来。
    同义词是业务知识，系统不该替公司猜。

    两条正经办法：
    - 公司自己维护条目的常用问法（aliases），检索一并匹配；
    - 搜不到时把库里可搜的标题回给调用方，让它换个说法自己重试，
      而不是每次都去问人。

    `kind`（2026-11-30）：**可选**的类别过滤，封闭取值 decision / knowledge /
    capability / template。不传 = 不过滤；传了 = 只回该类别（每条命中都带 `kind`）。
    """
    kind_filter = normalize_kind_filter(kind)
    filters = []
    params = {"oid": principal.organization_id, "q": f"%{query}%", "lim": limit}
    if kind_filter:
        filters.append("AND i.kind = :kind")
        params["kind"] = kind_filter
    if space_type is not None:
        if space_type not in {"company", "project"}:
            raise CubeError("INVALID_ARGUMENT", "共享知识范围只能是公司或项目")
        filters.append("AND s.space_type = :space_type")
        params["space_type"] = space_type
    if space_id is not None:
        filters.append("AND s.space_id = :space_id")
        params["space_id"] = space_id
    rows = conn.execute(
        text(
            """
            SELECT i.item_id, i.title, i.space_id, s.space_type, i.kind,
                   v.version_id, v.version_no, v.body, v.source, v.content_hash,
                   i.aliases,
                   -- 时间字段（2026-11-27 补）：界面的「最近更新」要按它排序、
                   -- 每条要显示日期。原来 ORDER BY 用到了它却没 SELECT 出来，
                   -- 前端拿不到，只能不显示时间。
                   i.created_at, v.created_at AS version_created_at
            FROM knowledge_items i
            JOIN knowledge_versions v ON v.item_id = i.item_id AND v.status = 'confirmed'
            JOIN knowledge_spaces s ON s.space_id = i.space_id
            WHERE i.organization_id = :oid
              AND s.space_type <> 'personal'
              AND (i.title ILIKE :q OR v.body ILIKE :q
                   OR COALESCE(i.aliases, '[]')::text ILIKE :q)
              """ + " ".join(filters) + """
            ORDER BY i.created_at DESC
            LIMIT :lim
            """
        ),
        params,
    ).all()

    visible, hidden = [], 0
    for r in rows:
        # 每条命中都要过同一套条目级授权判定
        if _item_visible(conn, principal, r.item_id):
            visible.append({"item_id": r.item_id, "title": r.title,
                            "version_id": r.version_id, "version_no": r.version_no,
                            "status": CONFIRMED, "source": r.source,
                            "content_hash": r.content_hash,
                            "kind": r.kind,
                            # 两个时间都给：条目建立时间 + 这一版的时间。
                            # 「最近更新」按后者排更贴近直觉（改过的算新）。
                            "created_at": r.created_at.isoformat() if r.created_at else None,
                            "updated_at": (r.version_created_at.isoformat()
                                           if r.version_created_at else None)})
        else:
            hidden += 1

    scoped = space_type is not None or space_id is not None
    out = {"query": query, "hits": visible, "kind": kind_filter}
    if not scoped:
        out.update(filtered_out=hidden,
                   note="filtered_out 为被权限过滤掉的命中数，不泄露其正文")

    if not visible and not scoped:
        # 搜不到就把可搜到的标题回给它，让它能换个说法自己重试；
        # 同时给出 item_id，让它能直接直读核实——只给标题时它连正文都读不到。
        # 带了类别过滤时，回来的清单也**只给这一类**（否则回执与过滤口径不一致）。
        out["available_titles"] = _visible_titles(conn, principal, kind=kind_filter)
        out["available_items"] = _visible_items(conn, principal, kind=kind_filter)

        # 2026-11-27 加：分清「没有知识库」与「知识库是空的」。
        # 为什么：这两种情况搜索结果一模一样（都是 0 条），
        # 但下一步完全不同 ——
        #   没空间 → 得先建空间      （见 create_knowledge_space）
        #   有空空间 → 直接开始写就行
        # 提示里不分清，用户会卡在这里不知道怎么办。
        space_rows = conn.execute(
            text("SELECT space_id, name, space_type FROM knowledge_spaces "
                 "WHERE organization_id = :o AND space_type <> 'personal' ORDER BY created_at"),
            {"o": principal.organization_id},
        ).all()
        out["space_count"] = len(space_rows)
        out["spaces"] = [{"space_id": s_.space_id, "name": s_.name,
                          "space_type": s_.space_type} for s_ in space_rows]

        if not space_rows:
            out["hint"] = (
                "没有命中，而且**这个企业还没有任何知识空间** —— 不是搜不到，是还没地方放。"
                "下一步：先建一个空间（create_knowledge_space(space_type='company', name='公司知识')），"
                "写进第一条知识后就能搜到了。"
            )
        elif not out["available_titles"]:
            out["hint"] = (
                "没有命中。这个企业**有知识空间，但里面还没有已确认的知识**。"
                "这不是权限问题、也不是系统坏了 —— 库里本来就是空的。"
                "下一步：直接把这次的做法提交成候选（propose_task_learning），"
                "由另一个身份确认后就能被搜到。"
            )
        else:
            out["hint"] = (
                "没有命中。可以换更短的词或换个说法再搜（例如只搜关键概念），"
                "或直接用 read_authorized_knowledge 读 available_items 里的条目。"
                "下面是你当前有权检索到的条目标题。"
            )
    return out


def set_aliases(conn: Any, principal: Principal, item_id: str,
                aliases: list[str]) -> dict:
    """给知识条目维护「常用问法」。

    同义词是业务知识，系统不该替公司猜：什么词代表这条知识，
    由公司自己写。检索会一并匹配这些问法。
    真实实验里出现过的情况——标题叫《标准报价口径》，
    员工搜「价格」「多少钱」「起步价」全部落空，
    只能被迫去问人；加上常用问法之后就能自己找到。
    """
    row = conn.execute(
        text("SELECT organization_id FROM knowledge_items WHERE item_id = :i"),
        {"i": item_id},
    ).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "知识条目不存在")
    require_org(conn, principal, row.organization_id)
    if not _can_edit_item(conn, principal, item_id):
        raise CubeError("FORBIDDEN", "只有该条目的所有者或知识管理员可以维护常用问法")
    # 归档空间只读（2026-11-16 P3-2）
    _sp = _item_space(conn, item_id)
    if _sp is not None:
        assert_space_writable(conn, _sp, "维护常用问法")

    import json as _json

    cleaned = sorted({a.strip() for a in (aliases or []) if a and a.strip()})
    conn.execute(
        text("UPDATE knowledge_items SET aliases = CAST(:a AS jsonb) WHERE item_id = :i"),
        {"a": _json.dumps(cleaned, ensure_ascii=False), "i": item_id},
    )
    audit(conn, principal, "set_knowledge_aliases", item_id, {"count": len(cleaned)})
    return {"item_id": item_id, "aliases": cleaned}


def _can_edit_item(conn: Any, principal: Principal, item_id: str) -> bool:
    row = conn.execute(
        text("SELECT owner_actor_id FROM knowledge_items WHERE item_id = :i"),
        {"i": item_id},
    ).one_or_none()
    if row is None:
        return False
    if row.owner_actor_id == principal.actor_id:
        return True
    return has_role(conn, principal.actor_id, principal.organization_id, "knowledge_confirmer")


def _visible_titles(conn: Any, principal: Principal,
                     kind: str | None = None) -> list[str]:
    kind_clause = ""
    params = {"oid": principal.organization_id}
    if kind:
        kind_clause = "AND i.kind = :kind "
        params["kind"] = kind
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT i.item_id, i.title, i.created_at
            FROM knowledge_items i
            JOIN knowledge_versions v ON v.item_id = i.item_id AND v.status = 'confirmed'
            JOIN knowledge_spaces s ON s.space_id = i.space_id
            WHERE i.organization_id = :oid AND s.space_type <> 'personal'
            """ + kind_clause + """
            ORDER BY i.created_at DESC
            LIMIT 20
            """
        ),
        params,
    ).all()
    return [r.title for r in rows if _item_visible(conn, principal, r.item_id)]


def _visible_items(conn: Any, principal: Principal,
                  kind: str | None = None) -> list[dict[str, Any]]:
    """搜不到时回给调用方的**可直接直读**条目清单（title + item_id）。

    为什么要 item_id：检索是整串匹配（刻意不做分词，见 `search` 的说明），
    调用方换个说法往往也搜不到。此时只给标题，调用方**没有任何办法**把这条
    知识读出来核实或复用——真实 AI 会话里就是这么卡住的：
    「接口只返回标题、不返回正文，我无法读到那条已有条目的内容」。
    给出 item_id 后，调用方可以改用 `read_authorized_knowledge` 直读（同一套授权判定），
    搜不到不再等于读不到。

    只回**当前有权可见**的条目，不泄露未授权条目的 id 或标题。
    """
    kind_clause = ""
    params = {"oid": principal.organization_id}
    if kind:
        kind_clause = "AND i.kind = :kind "
        params["kind"] = kind
    rows = conn.execute(
        text(
            """
            SELECT DISTINCT i.item_id, i.title, i.created_at
            FROM knowledge_items i
            JOIN knowledge_versions v ON v.item_id = i.item_id AND v.status = 'confirmed'
            JOIN knowledge_spaces s ON s.space_id = i.space_id
            WHERE i.organization_id = :oid AND s.space_type <> 'personal'
            """ + kind_clause + """
            ORDER BY i.created_at DESC
            LIMIT 20
            """
        ),
        params,
    ).all()
    out = []
    for r in rows:
        if _item_visible(conn, principal, r.item_id):
            out.append({"item_id": r.item_id, "title": r.title})
    return out


def _sha(text_value: str) -> str:
    import hashlib

    return hashlib.sha256(text_value.encode("utf-8")).hexdigest()

# ======================================================================
# 现役 b02 追加部分（2026-11-26 之前就在跑的那 4 条，原样搬过来，不重写）：
#   知识沉淀检查项 / 项目收口任务 / 两条任务顺序函数
# 说明（原 b02 文件的模块 docstring）：
    """知识沉淀检查项：建任务自动带、项目收口任务自动建。

    一条检查项（不是四条）：勾的是「判断做了没有」，判断内容写进任务进展。
    """
# ======================================================================

def ensure_knowledge_checklist(conn: Any, task_id: str) -> bool:
    """给任务补一条「知识沉淀判断」检查项。幂等：已有就跳过。"""
    exists = conn.execute(
        text("SELECT 1 FROM checklist_items WHERE task_id = :t AND body LIKE :k LIMIT 1"),
        {"t": task_id, "k": f"%{KNOWLEDGE_CHECK_KEY}%"},
    ).one_or_none()
    if exists is not None:
        return False
    pos = conn.execute(
        text("SELECT COALESCE(MAX(position), -1) + 1 FROM checklist_items WHERE task_id = :t"),
        {"t": task_id},
    ).scalar()
    conn.execute(
        text("INSERT INTO checklist_items (checklist_id, task_id, body, details, position) "
             "VALUES (:c, :t, :b, :d, :p)"),
        {"c": new_id("chk"), "t": task_id, "b": KNOWLEDGE_CHECK_BODY,
         "d": KNOWLEDGE_CHECK_DETAILS, "p": int(pos or 0)},
    )
    return True


def ensure_project_closeout_task(conn: Any, milestone_id: str) -> str | None:
    """**整个项目**的任务全部验收/取消时，建一条项目收尾任务。

    2026-11-29 改（Owner 定）：
      原来按**里程碑**触发——某个阶段的任务全验收就建一条，
      于是政采助手 6 个阶段建出 4 条同名收尾任务，全都没审核人、全卡在 ready，
      项目因此永远归档不了（归档要求所有任务验收）。
      现在改成**按项目**：整个项目只剩收尾这件事没做时才建，一个项目只建一条。

    参数仍叫 milestone_id：调用点在 review_submission 里，手上只有里程碑 ID，
    由它反查出项目，语义已经变成「项目级」，名字保留是为了不动调用点。

    为什么必须带审核人（同一轮修）：
      这条任务原来是**直接 INSERT** 进来的，绕过了「发布时每条任务必须写明审核人」
      那道校验，于是建出来的任务没有任何人有权审它 —— 死锁。
      现在建的时候就把审核人写上：取项目里其他任务用过的审核人（优先），
      都不行就退到本公司总控；审核人必须是**启用中的本企业身份且不等于负责人**，
      否则宁可不建（返回 None），也不建一条永远审不了的任务。
    """
    from .service import _current_lead_actor

    project_id = conn.execute(
        text("SELECT project_id FROM milestones WHERE milestone_id = :m"), {"m": milestone_id}
    ).scalar()
    if not project_id:
        return None

    # 项目级判定：除收尾任务外，本项目所有任务都已验收或取消。
    pending = conn.execute(
        text(
            "SELECT 1 FROM tasks t JOIN milestones m ON m.milestone_id = t.milestone_id "
            "WHERE m.project_id = :p AND t.status NOT IN (:a, :c) "
            "  AND t.title <> :close LIMIT 1"
        ),
        {"p": project_id, "a": domain.ACCEPTED, "c": domain.CANCELLED,
         "close": CLOSEOUT_TASK_TITLE},
    ).one_or_none()
    if pending is not None:
        return None

    # 一个项目只建一条（按项目查，不按里程碑查）。
    exists = conn.execute(
        text(
            "SELECT t.task_id FROM tasks t JOIN milestones m ON m.milestone_id = t.milestone_id "
            "WHERE m.project_id = :p AND t.title = :close LIMIT 1"
        ),
        {"p": project_id, "close": CLOSEOUT_TASK_TITLE},
    ).one_or_none()
    if exists is not None:
        return None

    org_id, owner = conn.execute(
        text("SELECT organization_id, owner_actor_id FROM projects WHERE project_id = :p"),
        {"p": project_id},
    ).one()

    # 审核人：优先用本项目其他任务用过的审核人（已经是本项目的合法审核人），
    # 且不能等于收尾任务的负责人。取不到就退本公司总控。
    rev_row = conn.execute(
        text(
            "SELECT a.actor_id, count(*) AS n FROM task_assignments a "
            "JOIN tasks t ON t.task_id = a.task_id "
            "JOIN milestones m ON m.milestone_id = t.milestone_id "
            "JOIN actors ac ON ac.actor_id = a.actor_id "
            "WHERE m.project_id = :p AND a.role = 'reviewer' AND a.revoked_at IS NULL "
            "  AND ac.active = TRUE AND ac.organization_id = :o "
            "GROUP BY a.actor_id ORDER BY n DESC LIMIT 1"
        ),
        {"p": project_id, "o": org_id},
    ).one_or_none()
    reviewer = rev_row[0] if rev_row else None
    if reviewer is None or reviewer == owner:
        lead = _current_lead_actor(conn, org_id)
        reviewer = lead if lead and lead != owner else None
    if reviewer is None:
        # 宁可不建：建一条没人能审、又把归档永久锁死的任务，比不建更糟。
        return None

    # 收尾任务挂在项目里**最后一个里程碑**上（任务必须有里程碑归属）。
    # 里程碑表没有 created_at，只能按 position 取最后一个。
    last_ms = conn.execute(
        text("SELECT milestone_id FROM milestones WHERE project_id = :p "
             "ORDER BY position DESC LIMIT 1"),
        {"p": project_id},
    ).scalar()
    if not last_ms:
        return None

    task_id = new_id("task")
    conn.execute(
        text(
            """
            INSERT INTO tasks
                (task_id, organization_id, milestone_id, title, objective,
                 requirements, inputs, acceptance, assigned_actor_id, position)
            VALUES (:tid, :oid, :mid, :title, :obj,
                    CAST(:req AS jsonb), CAST(:inp AS jsonb), CAST(:acc AS jsonb), NULL,
                    :pos)
            """
        ),
        {
            "tid": task_id, "oid": org_id, "mid": last_ms,
            "title": CLOSEOUT_TASK_TITLE,
            "obj": "本项目任务已全部收口。收口这一步要回答：这个项目干完，"
                   "项目知识库里该动什么；哪些该升级到公司库。",
            "req": json.dumps([
                "逐条核本项目所有任务是否都做过沉淀判断，漏的补上。",
                "挑出外部条件已变、已过时的条目，标失效或提新版。",
                "判断哪些项目知识该升公司库（逐条决定，不批量）。",
            ], ensure_ascii=False),
            "inp": json.dumps([], ensure_ascii=False),
            "acc": json.dumps([
                "三条检查项逐条勾完",
                "进展里写明本项目的沉淀结论（新增/更新/作废/无沉淀＋理由）",
            ], ensure_ascii=False),
            # 排在最后：收口是最后一件事。
            "pos": next_position_for_insert(conn, last_ms),
        },
    )
    for pos, item in enumerate(CLOSEOUT_CHECKLIST):
        body = item["body"] if isinstance(item, dict) else str(item)
        details = item.get("details") if isinstance(item, dict) else None
        conn.execute(
            text("INSERT INTO checklist_items (checklist_id, task_id, body, details, position) "
                 "VALUES (:c, :t, :b, :d, :p)"),
            {"c": new_id("chk"), "t": task_id, "b": body, "d": details, "p": pos},
        )
    responsible = owner or reviewer
    for actor, role in ((responsible, "responsible"), (reviewer, "reviewer")):
        conn.execute(
            text("INSERT INTO task_assignments (task_id, actor_id, role, granted_by) "
                 "VALUES (:t, :a, :r, :g)"),
            {"t": task_id, "a": actor, "r": role, "g": responsible},
        )
    return task_id


def task_position(task: dict, default: float = 0.0) -> float:
    """从草案任务卡里取顺序值。

    没写时返回 default：发布建任务时传它在本里程碑里的序号（0、1、2…），
    这样发布出来的任务**一定有 position**，且不会都挤在 0 上。
    顺序用 NUMERIC：0、1、2… 依次往后；同值可并行开工。
    后来插一条时给中间值（如 0.5）即可，已有任务的顺序一个都不用动。
    """
    raw = (task or {}).get("position")
    if raw is None or raw == "":
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"任务的 position 必须是数字，收到「{raw}」")


def next_position_for_insert(conn: Any, milestone_id: str, after_task_id: str | None = None) -> float:
    """在某个里程碑里插入一条任务时，算一个能插进去的顺序值。

    - 指定了 after_task_id：插在这条之后、它的下一条之前（取平均）。
    - 没指定：放到最后（最大值 + 1）。
    返回的都是能直接写进 tasks.position 的数。
    """
    if after_task_id:
        row = conn.execute(
            text("SELECT position FROM tasks WHERE task_id = :t AND milestone_id = :m"),
            {"t": after_task_id, "m": milestone_id},
        ).one_or_none()
        if row is None:
            raise ValueError("指定的前一条任务不在这个里程碑里")
        base = float(row[0])
        nxt = conn.execute(
            text("SELECT MIN(position) FROM tasks WHERE milestone_id = :m AND position > :p"),
            {"m": milestone_id, "p": base},
        ).scalar()
        if nxt is None:
            return base + 1.0
        return (base + float(nxt)) / 2.0
    mx = conn.execute(
        text("SELECT MAX(position) FROM tasks WHERE milestone_id = :m"), {"m": milestone_id}
    ).scalar()
    return float(mx) + 1.0 if mx is not None else 0.0
