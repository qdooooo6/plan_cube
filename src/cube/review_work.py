# -*- coding: utf-8 -*-
"""统一评审承接：成果 / 计划草案 / 任务变更 / 知识候选共享「待领取→评审中→已作结」。

只新增通用承接事实表 review_claims；最终结论仍由既有 review_submission / review_plan /
confirm_candidate / reject_candidate 写入各自业务表。所有读接口与领取动作使用本模块
同源状态；只读/已读不产生承接；旧历史按既有评审记录显示已作结（claimed_at=NULL，不补造开始时间）。
"""
from __future__ import annotations
import uuid
from types import SimpleNamespace
from typing import Any
from sqlalchemy import text
from .auth import CubeError, audit, same_delegation_chain

SUBJECT_TYPES = ("submission", "project_draft", "task_change", "knowledge_candidate")
LABELS = {"pending": "待领取", "reviewing": "评审中", "completed": "已作结", "closed": "已失效"}


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def _actor(conn, actor_id):
    if not actor_id:
        return None, None
    row = conn.execute(text("SELECT name, active, organization_id FROM actors WHERE actor_id=:a"), {"a": actor_id}).one_or_none()
    return (row.name if row else None), (row.active if row else False)


def _load_subject(conn: Any, stype: str, sid: str):
    """返回统一主体元数据与当前版本；不存在返回 None。"""
    if stype == "submission":
        row = conn.execute(text("""
            SELECT s.submission_id AS subject_id, s.organization_id AS org, s.submitted_by AS author,
                   s.evidence_version AS version, s.evidence_hash AS evidence_hash, s.summary,
                   s.requirements_version AS requirements_version,
                   t.title, t.status AS row_status, t.task_id, m.project_id, p.name AS project_name,
                   p.archived_at AS project_archived_at,
                   (SELECT w.withdrawal_id FROM submission_withdrawals w WHERE w.submission_id=s.submission_id LIMIT 1) AS withdrawal_id,
                   (SELECT count(*) FROM reviews r WHERE r.submission_id=s.submission_id) AS final_count
            FROM submissions s JOIN tasks t ON t.task_id=s.task_id
            JOIN milestones m ON m.milestone_id=t.milestone_id JOIN projects p ON p.project_id=m.project_id
            WHERE s.submission_id=:id"""), {"id": sid}).mappings().one_or_none()
        if row is None:
            return None
        d = dict(row)
        d.update(subject_type=stype, evidence_version=d["version"])
        d["reviewable"] = (d["row_status"] == "review" and d["withdrawal_id"] is None
                           and int(d["final_count"] or 0) == 0 and d["project_archived_at"] is None)
        return d
    if stype in ("project_draft", "task_change"):
        if stype == "project_draft":
            row = conn.execute(text("""
                SELECT d.draft_id AS subject_id, d.organization_id AS org, d.owner_actor_id AS author,
                       d.reviewer_actor_id, d.version, d.status AS row_status, d.voided_at,
                       d.payload->>'project_name' AS title, NULL::text AS project_id, NULL::text AS project_name,
                       NULL::timestamptz AS project_archived_at
                FROM project_drafts d WHERE d.draft_id=:id"""), {"id": sid}).mappings().one_or_none()
        else:
            row = conn.execute(text("""
                SELECT c.change_id AS subject_id, c.organization_id AS org, c.author_actor_id AS author,
                       c.reviewer_actor_id, c.version, c.status AS row_status, c.voided_at,
                       COALESCE(NULLIF(c.reason,''), '任务/项目要求变更') AS title, c.project_id, p.name AS project_name,
                       p.archived_at AS project_archived_at
                FROM task_change_drafts c JOIN projects p ON p.project_id=c.project_id
                WHERE c.change_id=:id"""), {"id": sid}).mappings().one_or_none()
        if row is None:
            return None
        d = dict(row)
        d.update(subject_type=stype)
        d["reviewable"] = (d["row_status"] == "draft" and d["voided_at"] is None and d["project_archived_at"] is None)
        return d
    if stype == "knowledge_candidate":
        row = conn.execute(text("""
            SELECT v.version_id AS subject_id, v.item_id, v.version_no AS version, v.status AS row_status,
                   v.proposed_by AS author, v.review_branch AS stored_branch,
                   i.organization_id AS org, i.title, i.kind, i.space_id,
                   s.space_type, s.owner_actor_id AS space_owner, s.project_id, s.name AS space_name,
                   s.archived_at AS space_archived_at, s.restricted, p.name AS project_name
            FROM knowledge_versions v JOIN knowledge_items i ON i.item_id=v.item_id
            JOIN knowledge_spaces s ON s.space_id=i.space_id
            LEFT JOIN projects p ON p.project_id=s.project_id
            WHERE v.version_id=:id"""), {"id": sid}).mappings().one_or_none()
        if row is None:
            return None
        d = dict(row)
        d.update(subject_type=stype)
        d["reviewable"] = (d["row_status"] == "candidate" and d["space_archived_at"] is None)
        return d
    raise CubeError("INVALID_ARGUMENT", "review_type 只能是 submission / project_draft / task_change / knowledge_candidate")


def _final_review(conn: Any, info: dict):
    stype, sid, ver = info["subject_type"], info["subject_id"], info["version"]
    if stype == "submission":
        row = conn.execute(text("""SELECT review_id, reviewer_actor_id, decision, reason, created_at
            FROM reviews WHERE submission_id=:id ORDER BY created_at DESC LIMIT 1"""), {"id": sid}).mappings().one_or_none()
        if row:
            d = dict(row); d["resolution"] = None; return d
        return None
    if stype in ("project_draft", "task_change"):
        row = conn.execute(text("""SELECT review_id, reviewer_actor_id, decision, reason, created_at
            FROM plan_reviews WHERE source_type=:t AND source_id=:id AND source_version=:v
            ORDER BY created_at DESC LIMIT 1"""), {"t": stype, "id": sid, "v": ver}).mappings().one_or_none()
        if row:
            d = dict(row); d["resolution"] = None; return d
        return None
    row = conn.execute(text("""SELECT review_id, reviewer_actor_id, decision, reason, resolution, created_at
        FROM knowledge_reviews WHERE version_id=:id ORDER BY created_at DESC LIMIT 1"""), {"id": sid}).mappings().one_or_none()
    return dict(row) if row else None


def _normalize_result(stype: str, final: dict | None, row_status: str | None = None):
    if final is None:
        if stype == "knowledge_candidate" and row_status == "confirmed":
            return "confirmed", "确认通过"
        if stype == "knowledge_candidate" and row_status == "revoked":
            return "revoke", "已撤回/退回"
        return ("accept", "通过") if row_status in ("accepted", "published", "applied") else (None, None)
    dec = final.get("decision")
    if stype == "knowledge_candidate":
        if dec == "confirm":
            return "confirmed", "确认通过"
        if final.get("resolution") == "supplement":
            return "supplement", "退回补充"
        return "reject", "不予采纳"
    if dec == "accept":
        return "accept", "通过"
    if dec == "reject":
        return "reject", ("退回重做" if stype == "submission" else "退回修改")
    return str(dec or ""), str(dec or "")


def _active_claim(conn: Any, stype: str, sid: str, ver: int):
    row = conn.execute(text("""SELECT claim_id, organization_id, subject_type, subject_id, subject_version,
        claimed_by, claimed_at, completed_by, completed_at, result, released_at, release_reason, created_at
        FROM review_claims WHERE subject_type=:t AND subject_id=:i AND subject_version=:v
          AND completed_at IS NULL AND released_at IS NULL ORDER BY created_at DESC LIMIT 1"""),
        {"t": stype, "i": sid, "v": ver}).mappings().one_or_none()
    return dict(row) if row else None


def _last_completed_claim(conn: Any, stype: str, sid: str, ver: int):
    row = conn.execute(text("""SELECT claim_id, claimed_by, claimed_at, completed_by, completed_at, result, created_at
        FROM review_claims WHERE subject_type=:t AND subject_id=:i AND subject_version=:v
          AND completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 1"""),
        {"t": stype, "i": sid, "v": ver}).mappings().one_or_none()
    return dict(row) if row else None


def _review_basis(conn: Any, principal: Any, info: dict) -> dict:
    """送审/领取时直接带出该提交对应版本的既定评审依据（引用现有数据/入口，不复制规则）。"""
    stype = info["subject_type"]
    if stype == "submission":
        task = conn.execute(text("""SELECT objective, requirements, acceptance, requirements_version, inputs
            FROM tasks WHERE task_id=:t"""), {"t": info["task_id"]}).mappings().one_or_none()
        req_ver = int(info.get("requirements_version") or 1)
        current_ver = int(task["requirements_version"]) if task else None
        blockers: list[str] = []
        summary_frozen = bool(task is not None and current_ver == req_ver)
        if task is None:
            blockers.append("任务不存在，无法核对合同/验收标准")
        else:
            if current_ver != req_ver:
                blockers.append(f"依据版本过时：该提交依据要求 v{req_ver}，任务当前已到 v{current_ver}；下方/当前 tasks 摘要只代表当前最新任务，不可作为该提交的冻结标准；旧版不能按当前标准验收，请按历史评审记录/正式门禁处理，或让执行人按新版重提/走正式要求变更")
            if not (task.get("acceptance") or task.get("requirements")):
                blockers.append("任务未设定验收标准或要求（空依据），不能当作完整专业验收；请通过原有反馈/退回补充或先修订任务合同")
        caps, records, gaps = [], [], []
        try:
            from . import capabilities as _caps
            caps = _caps.task_capability_uses(conn, principal, info["task_id"], req_ver, include_body=False)
            records = _caps.submission_capability_records(conn, principal, info["subject_id"])
            tr = conn.execute(text("SELECT inputs FROM tasks WHERE task_id=:t"), {"t": info["task_id"]}).scalar()
            gaps = _caps.required_usage_gaps(conn, principal, info["task_id"], req_ver,
                                             info["subject_id"], info["author"], inputs=tr or [])
        except Exception as exc:
            blockers.append(f"读取能力/Skill/SOP 依据失败：{exc}")
        if gaps:
            blockers.append(f"必需能力实际使用依据缺项 {len(gaps)} 项，请按原反馈要求补齐或退回；不得把来源核验当作专业能力已使用")
        req_caps = [c for c in caps if c.get("required")]
        opt_caps = [c for c in caps if not c.get("required")]
        return {
            "basis_type": "submission_professional_review",
            "scope_note": "成果专业评审按该提交绑定的任务合同版本、验收标准、目标、必需/可选能力依据及实际使用记录判断；不是知识候选的来源确认，不由平台代做质量打分。",
            "requirements_version": req_ver,
            "task_current_requirements_version": current_ver,
            "standard_summary_usable_for_submission": summary_frozen,
            "standard_summary_scope": ("submission_bound_requirements_version" if summary_frozen
                                       else "current_task_latest_not_frozen_for_submission"),
            "standard_summary": {"objective": task.get("objective") if task else None,
                                 "requirements": (task.get("requirements") or []) if task else [],
                                 "acceptance": (task.get("acceptance") or []) if task else [],
                                 "_warning": (None if summary_frozen else
                                     "当前任务摘要（最新版）不可作为该历史/过时提交的冻结标准；请按该提交绑定版本和历史合同/评审记录核对")},
            "contract_entry": {"tool": "get_task", "task_id": info["task_id"],
                               "basis_requirements_version": req_ver},
            "artifact_entry": {"tool": "read_submission_content", "submission_id": info["subject_id"],
                               "expected_evidence_version": info["version"], "expected_hash": info.get("evidence_hash"),
                               "note": "原件正文、哈希/版本校验与该版本 capability_uses / capability_use_records 由同一入口读取"},
            "capability_uses": caps,
            "required_capabilities": req_caps,
            "optional_capabilities": opt_caps,
            "capability_use_records": records,
            "required_capability_gaps": gaps,
            "basis_blockers": blockers,
            "professional_basis_complete": len(blockers) == 0,
        }
    if stype in ("project_draft", "task_change"):
        return {
            "basis_type": "plan_or_change_review",
            "scope_note": "计划/变更评审按当前拟审版本及其任务目标/验收/能力绑定判断；与知识候选确认、稿件G1专业验收相互独立，不复制规则正文。",
            "subject_version": info["version"],
            "standard_entry": {"tool": "list_plan_reviews", "source_type": stype, "source_id": info["subject_id"]},
            "content_entry": ({"tool": "preview_draft", "draft_id": info["subject_id"]} if stype == "project_draft"
                              else {"tool": "get_project_change", "change_id": info["subject_id"]}),
            "version_binding": "评审必须带 list_plan_reviews 返回的当前 expected_version + expected_hash；改稿后旧版本依据失效，须按新版本重新核对。",
            "basis_blockers": [],
        }
    # knowledge_candidate：只走现有明确结构化关联 knowledge_links（不按标题/关键词猜规则，不复制规则正文）
    # 只返回当前确认人实际有权 read_current 的已确认规则版本；无权/未确认/失效关联只计未知数量，不泄露标题。
    from . import knowledge as _kn_rules
    links = conn.execute(text("""SELECT l.link_id, l.relation, l.from_item_id, l.to_item_id, i.item_id, i.title, i.kind
        FROM knowledge_links l
        JOIN knowledge_items i ON i.item_id = CASE WHEN l.from_item_id=:item THEN l.to_item_id ELSE l.from_item_id END
        WHERE l.organization_id=:o AND l.revoked_at IS NULL
          AND (l.from_item_id=:item OR l.to_item_id=:item)
        ORDER BY l.created_at DESC LIMIT 20"""), {"o": info["org"], "item": info["item_id"]}).mappings().all()
    refs, unresolved = [], 0
    seen = set()
    for r in links:
        if r["item_id"] in seen:
            continue
        seen.add(r["item_id"])
        try:
            cur = _kn_rules.read_current(conn, principal, r["item_id"])
        except Exception:
            unresolved += 1
            continue
        refs.append({"item_id": cur["item_id"], "title": cur["title"], "kind": cur.get("kind"),
                     "version_id": cur["version_id"], "version_no": cur.get("version_no"),
                     "content_hash": cur.get("content_hash"), "relation": r["relation"], "link_id": r["link_id"],
                     "read_entry": {"tool": "read_authorized_knowledge", "item_id": cur["item_id"]}})
    blockers = []
    if not refs:
        if unresolved:
            blockers.append(f"存在 {unresolved} 条明确关联，但关联条目未确认或当前身份无权读取；无法确认适用规则，不能把同空间标题/关键词相似条目当作权威标准，也不宣称配置已完备；请按原反馈向负责人明确标准或退回补充。")
        else:
            blockers.append("未找到与本候选有明确结构化关联的已确认规则（不按同空间相似标题/关键词猜测规则）；无法确认具体适用标准，不宣称配置已完备；只能按候选自身来源诚实性、边界与完整性核验，不冒充口播/软件成果专业验收，必要时按原反馈退回补充/明确阻塞。")
    elif unresolved:
        blockers.append(f"另有 {unresolved} 条关联条目未确认或当前身份无权读取，未计入适用规则；不能推断其内容或适用性。")
    return {
        "basis_type": "knowledge_candidate_confirmation",
        "scope_note": "知识候选确认只按与本候选有明确结构化关联且当前已确认、有权读取的知识规则版本，以及来源诚实、边界/完整性/重复性判断；同空间相似标题不算规则。知识确认不等于稿件/软件成果专业评审，不硬套G1/营销规则；有依据观点不要求确认人访问本机雷达，正式事实知识仍按可信依据。",
        "space_id": info.get("space_id"), "space_name": info.get("space_name"), "space_type": info.get("space_type"),
        "candidate_version": {"version_id": info["subject_id"], "item_id": info.get("item_id"), "version_no": info["version"]},
        "applicable_confirmed_rules": refs,
        "rules_status": ("found" if (refs and not unresolved) else ("partial_with_unresolved_links" if refs else "unknown")),
        "rules_link_source": "knowledge_links explicit active link + confirmed readable current version (not title/keyword search)",
        "unresolved_link_count": unresolved,
        "rules_search_entry": {"tool": "search_authorized_knowledge", "note": "仅作线索检索；搜索到的相似标题不是明确适用规则；需原负责人确认关联或按原反馈退回补充"},
        "basis_blockers": blockers,
    }


def _is_eligible(conn: Any, actor_id: str, org: str, info: dict, *, ignore_final: bool = False) -> bool:
    if not actor_id:
        return False
    arow = conn.execute(text("SELECT 1 FROM actors WHERE actor_id=:a AND organization_id=:o AND active=TRUE"),
                         {"a": actor_id, "o": org}).one_or_none()
    if arow is None:
        return False
    if not ignore_final and not info.get("reviewable"):
        return False
    stype = info["subject_type"]
    if stype == "submission":
        from . import service as _svc
        if not _svc._is_valid_reviewer(conn, info["task_id"], actor_id):
            return False
        if same_delegation_chain(conn, actor_id, info["author"]):
            return False
        member = conn.execute(text("SELECT 1 FROM project_memberships WHERE project_id=:p AND actor_id=:a AND revoked_at IS NULL"),
                              {"p": info.get("project_id"), "a": actor_id}).one_or_none()
        if member is None:
            return False
        if not ignore_final and info.get("project_archived_at") is not None:
            return False
        return True
    if stype in ("project_draft", "task_change"):
        if info.get("reviewer_actor_id") != actor_id:
            return False
        from . import planning as _pl
        try:
            _pl._require_reviewer_valid(conn, SimpleNamespace(actor_id=actor_id, organization_id=org, is_admin=False),
                                         org, actor_id, info["author"])
        except CubeError:
            return False
        if not ignore_final and info.get("project_archived_at") is not None:
            return False
        return True
    if stype == "knowledge_candidate":
        from . import knowledge as _kn
        if not ignore_final and not info.get("reviewable"):
            return False
        if info.get("space_archived_at") is not None and not ignore_final:
            return False
        space_row = SimpleNamespace(space_id=info["space_id"], space_type=info["space_type"],
            owner_actor_id=info.get("space_owner"), project_id=info.get("project_id"),
            organization_id=org, restricted=bool(info.get("restricted")), archived_at=info.get("space_archived_at"))
        principal = SimpleNamespace(actor_id=actor_id, organization_id=org)
        return bool(_kn._is_confirm_eligible(conn, principal, space_row, info["item_id"], info["author"]))
    return False


def _state_from(conn: Any, principal: Any, info: dict) -> dict:
    stype, sid, ver = info["subject_type"], info["subject_id"], info["version"]
    final = _final_review(conn, info)
    actor_id = principal.actor_id
    if final is not None:
        row = _last_completed_claim(conn, stype, sid, ver)
        result, result_label = _normalize_result(stype, final)
        if row is not None:
            claimed_by = row.get("claimed_by"); claimed_at = row.get("claimed_at")
            completed_by = row.get("completed_by") or final.get("reviewer_actor_id")
            completed_at = row.get("completed_at") or final.get("created_at")
            claim_id = row.get("claim_id"); legacy = claimed_at is None
        else:
            claimed_by = final.get("reviewer_actor_id"); claimed_at = None
            completed_by = final.get("reviewer_actor_id"); completed_at = final.get("created_at")
            claim_id = None; legacy = True  # 旧历史/旧客户端：不伪造人工开始时间
        state = "completed"; can_claim = False
    elif not info.get("reviewable"):
        result, result_label = _normalize_result(stype, None, info.get("row_status"))
        claimed_by = claimed_at = completed_by = completed_at = claim_id = None
        state = "closed"; legacy = False; can_claim = False
    else:
        active = _active_claim(conn, stype, sid, ver)
        if active is not None and _is_eligible(conn, active["claimed_by"], info["org"], info):
            state = "reviewing"; claimed_by = active["claimed_by"]; claimed_at = active["claimed_at"]
            completion = None
            result = result_label = completed_by = completed_at = None
            claim_id = active["claim_id"]; legacy = False
        else:
            state = "pending"; claimed_by = claimed_at = completed_by = completed_at = claim_id = None
            result = result_label = None; legacy = False
        can_claim = _is_eligible(conn, actor_id, info["org"], info) and (
            state == "pending" or (state == "reviewing" and claimed_by == actor_id))
    claimed_name, _ = _actor(conn, claimed_by)
    base = {
        "review_type": stype, "subject_type": stype, "subject_id": sid,
        "subject_version": ver, "current_version": info.get("version"),
        "title": info.get("title") or "（未命名）",
        "project_id": info.get("project_id"), "project_name": info.get("project_name"),
        "submitted_by": info.get("author"), "submitted_by_name": _actor(conn, info.get("author"))[0],
        "review_state": state, "review_state_label": LABELS[state],
        "state": state, "state_label": LABELS[state],
        "claimed_by": claimed_by, "claimed_by_name": claimed_name,
        "claimed_at": _iso(claimed_at),
        "completed_by": completed_by, "completed_by_name": _actor(conn, completed_by)[0] if completed_by else None,
        "completed_at": _iso(completed_at),
        "result": result, "result_label": result_label,
        "claim_id": claim_id, "legacy_completion": legacy,
        "can_claim": bool(can_claim), "claimed_by_me": bool(state == "reviewing" and claimed_by == actor_id),
        "subject_created_at": _iso(info.get("created_at")),
    }
    for k in ("task_id", "submission_id", "evidence_hash", "evidence_version", "draft_id", "change_id",
              "version_id", "item_id", "space_id", "space_name", "reviewer_actor_id", "kind"):
        if k in info:
            base[k] = info[k]
    if stype == "submission":
        base.update(submission_id=sid, task_id=info.get("task_id"), evidence_hash=info.get("evidence_hash"),
                    evidence_version=info.get("version"))
    elif stype == "project_draft":
        base.update(draft_id=sid)
    elif stype == "task_change":
        base.update(change_id=sid)
    elif stype == "knowledge_candidate":
        base.update(version_id=sid, item_id=info.get("item_id"), space_id=info.get("space_id"),
                    space_name=info.get("space_name"))
    try:
        base["review_basis"] = _review_basis(conn, principal, info)
    except Exception as exc:
        base["review_basis"] = {"basis_type": stype, "basis_blockers": [f"读取评审依据失败：{exc}"],
                                "professional_basis_complete": False}
    return base


def _can_view_state(conn: Any, actor_id: str, org: str, info: dict) -> bool:
    """承接状态只给提案人/作者、实际或当前合法评审人、合法项目负责人/管理员可见，避免按 ID 越权窥探。"""
    if info["org"] != org or not actor_id:
        return False
    if actor_id == info.get("author"):
        return True
    final = _final_review(conn, info)
    if final is not None and final.get("reviewer_actor_id") == actor_id:
        return True
    if info.get("reviewer_actor_id") == actor_id:
        return True
    for r in conn.execute(text("""SELECT claimed_by, completed_by FROM review_claims
        WHERE subject_type=:t AND subject_id=:i AND subject_version=:v"""),
        {"t": info["subject_type"], "i": info["subject_id"], "v": info["version"]}).mappings().all():
        if actor_id in (r.get("claimed_by"), r.get("completed_by")):
            return True
    if _is_eligible(conn, actor_id, org, info):
        return True
    admin = conn.execute(text("SELECT 1 FROM access_grants WHERE actor_id=:a AND organization_id=:o AND role='admin' AND revoked_at IS NULL LIMIT 1"),
                          {"a": actor_id, "o": org}).one_or_none()
    if info["subject_type"] == "submission":
        if info.get("project_id"):
            m = conn.execute(text("SELECT 1 FROM projects p LEFT JOIN project_memberships pm ON pm.project_id=p.project_id AND pm.actor_id=:a AND pm.revoked_at IS NULL WHERE p.project_id=:p AND (p.owner_actor_id=:a OR pm.actor_id IS NOT NULL)"),
                             {"p": info["project_id"], "a": actor_id}).one_or_none()
            if m is not None:
                return True
        return admin is not None
    if info["subject_type"] in ("project_draft", "task_change"):
        if admin is not None:
            return True
        if info.get("project_id"):
            m = conn.execute(text("SELECT 1 FROM projects p LEFT JOIN project_memberships pm ON pm.project_id=p.project_id AND pm.actor_id=:a AND pm.revoked_at IS NULL WHERE p.project_id=:p AND (p.owner_actor_id=:a OR pm.role IN ('owner','manager'))"),
                             {"p": info["project_id"], "a": actor_id}).one_or_none()
            return m is not None
        return False
    if info["subject_type"] == "knowledge_candidate":
        # 私人空间仅作者/实际评审人能看；受限项目管理员不因身份穿透；普通公司/项目知识允许管理员/空间负责人。
        if info.get("space_type") == "personal" or info.get("restricted"):
            return False
        if admin is not None or actor_id == info.get("space_owner"):
            return True
        try:
            from . import knowledge as _kn
            return bool(_kn._item_visible(conn, SimpleNamespace(actor_id=actor_id, organization_id=org, is_admin=False, kind="human", acting_for=None), info["item_id"]))
        except Exception:
            return False
    return False


def review_state(conn: Any, principal: Any, stype: str, sid: str) -> dict:
    info = _load_subject(conn, stype, sid)
    if info is None:
        raise CubeError("NOT_FOUND", "评审对象不存在")
    if info["org"] != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能查看其他企业的评审对象")
    if not _can_view_state(conn, principal.actor_id, principal.organization_id, info):
        raise CubeError("FORBIDDEN", "当前身份无权查看该评审对象的状态")
    return _state_from(conn, principal, info)


def _get_state_for_any(conn: Any, principal: Any, stype: str, sid: str) -> dict:
    info = _load_subject(conn, stype, sid)
    if info is None or info["org"] != principal.organization_id:
        raise CubeError("NOT_FOUND", "评审对象不存在")
    return _state_from(conn, principal, info)


def get_review_state(conn: Any, principal: Any, review_type: str, subject_id: str) -> dict:
    return review_state(conn, principal, review_type, subject_id)


def claim_review(conn: Any, principal: Any, subject_type: str, subject_id: str,
                 subject_version: int | None = None, idempotency_key: str | None = None) -> dict:
    """显式领取一项评审。重复领取幂等；并发由事务级 advisory lock + 唯一索引保证一份事实。"""
    if subject_type not in SUBJECT_TYPES:
        raise CubeError("INVALID_ARGUMENT", "review_type 只能是 submission / project_draft / task_change / knowledge_candidate")
    # 同一被审对象的领取与正式作结共用一把事务级锁；先锁后读，避免与并发作结交叉产生过期承接。
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                 {"k": f"review_claim:{subject_type}:{subject_id}"})
    info = _load_subject(conn, subject_type, subject_id)
    if info is None:
        raise CubeError("NOT_FOUND", "评审对象不存在")
    if info["org"] != principal.organization_id:
        raise CubeError("FORBIDDEN", "不能领取其他企业的评审")
    if subject_version is not None and int(subject_version) != int(info["version"]):
        raise CubeError("VERSION_CONFLICT", f"评审对象当前版本为 {info['version']}，请求版本 {subject_version} 已过期")
    fp_result = None
    if idempotency_key:
        from . import service as _svc
        fp = _svc.request_fingerprint("claim_review", subject_id, None,
                                      {"subject_type": subject_type, "subject_id": subject_id, "version": info["version"]})
        replayed = _svc._idempotent(conn, principal, idempotency_key, "claim_review", fp)
        if replayed:
            return _svc._replay(replayed, lambda: _state_from(conn, principal, info))
    else:
        fp = None
    final = _final_review(conn, info)
    if final is not None:
        raise CubeError("INVALID_TRANSITION", "该评审已作结，不能再领取")
    if not info.get("reviewable"):
        reason = ("成果已撤回或已审核" if subject_type == "submission" else
                  "草案/变更已失效或已非 draft" if subject_type in ("project_draft", "task_change") else
                  "候选已不在待确认状态或空间已归档")
        raise CubeError("INVALID_TRANSITION", f"当前不可领取：{reason}（版本 {info['version']}）")
    if not _is_eligible(conn, principal.actor_id, info["org"], info):
        raise CubeError("FORBIDDEN", "当前身份不是该评审的合法独立评审人（需当前有权、启用、独立于提交者及代理链），不能领取")
    active = _active_claim(conn, subject_type, subject_id, info["version"])
    if active is not None:
        if active["claimed_by"] == principal.actor_id:
            st = _state_from(conn, principal, info)
            st["already"] = True
            return st
        if _is_eligible(conn, active["claimed_by"], info["org"], info):
            name, _ = _actor(conn, active["claimed_by"])
            raise CubeError("REVIEW_ALREADY_CLAIMED",
                            f"该评审已由 {name or active['claimed_by']} 领取，正在评审中（{_iso(active['claimed_at'])}）；不能重复领取")
        # 旧承接已失效（撤权/停用/改派等）：释放后由当前合法评审人重新承接
        conn.execute(text("UPDATE review_claims SET released_at=now(), release_reason='claimant_no_longer_eligible' WHERE claim_id=:c"),
                     {"c": active["claim_id"]})
    claim_id = "rcl-" + uuid.uuid4().hex
    conn.execute(text("""INSERT INTO review_claims (claim_id, organization_id, subject_type, subject_id,
        subject_version, claimed_by, claimed_at) VALUES (:c,:o,:t,:i,:v,:a,now())"""),
                 {"c": claim_id, "o": info["org"], "t": subject_type, "i": subject_id,
                  "v": info["version"], "a": principal.actor_id})
    audit(conn, principal, "claim_review", subject_id,
          {"claim_id": claim_id, "subject_type": subject_type, "subject_version": info["version"]})
    st = _state_from(conn, principal, info); st["already"] = False; st["claim_id"] = claim_id
    if idempotency_key:
        from . import service as _svc
        _svc._save_receipt(conn, principal, idempotency_key, "claim_review", claim_id, fp, result_payload=st)
    return st


def complete_review(conn: Any, principal: Any, subject_type: str, subject_id: str,
                    subject_version: int, result: str) -> None:
    """在既有最终结论写入同一事务内调用：完成承接事实；旧客户端未领取直接作结时不伪造 claimed_at。"""
    # 与 claim_review 同一把对象级事务锁，作结与领取严格串行；随后重新读取最新状态。
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                 {"k": f"review_claim:{subject_type}:{subject_id}"})
    info = _load_subject(conn, subject_type, subject_id)
    if info is None or int(info["version"]) != int(subject_version):
        return
    active = _active_claim(conn, subject_type, subject_id, int(subject_version))
    if active is not None:
        if active["claimed_by"] == principal.actor_id:
            conn.execute(text("""UPDATE review_claims SET completed_by=:a, completed_at=now(), result=:r
                WHERE claim_id=:c AND completed_at IS NULL"""),
                         {"a": principal.actor_id, "r": result, "c": active["claim_id"]})
            return
        if _is_eligible(conn, active["claimed_by"], info["org"], info, ignore_final=True):
            name, _ = _actor(conn, active["claimed_by"])
            raise CubeError("REVIEW_ALREADY_CLAIMED",
                            f"该评审已由 {name or active['claimed_by']} 领取且仍在评审中，不能由其他人替其作结；"
                            "如已撤权/重新分派，请先重新领取或由当前合法评审人承接")
        conn.execute(text("UPDATE review_claims SET released_at=now(), release_reason='claimant_no_longer_eligible' WHERE claim_id=:c"),
                     {"c": active["claim_id"]})
    # 兼容旧客户端：没有有效领取也允许原正式作结路径，只记录完成事实，claimed_at 留空不补造人工开始时间。
    completed = _last_completed_claim(conn, subject_type, subject_id, int(subject_version))
    if completed is not None:
        return
    conn.execute(text("""INSERT INTO review_claims (claim_id, organization_id, subject_type, subject_id,
        subject_version, claimed_by, claimed_at, completed_by, completed_at, result)
        VALUES (:c,:o,:t,:i,:v,:a,NULL,:a,now(),:r)"""),
                 {"c": "rcl-" + uuid.uuid4().hex, "o": info["org"], "t": subject_type,
                  "i": subject_id, "v": int(subject_version), "a": principal.actor_id, "r": result})


def release_subject_claims(conn: Any, subject_type: str, subject_id: str, reason: str) -> int:
    """真实失效事件发生时主动释放未完成承接（不靠定时扫表/只读副作用）；释放后恢复也不复活，需重新领取。"""
    res = conn.execute(text("""UPDATE review_claims SET released_at=now(), release_reason=:r
        WHERE subject_type=:t AND subject_id=:i AND completed_at IS NULL AND released_at IS NULL"""),
        {"t": subject_type, "i": subject_id, "r": reason})
    return int(res.rowcount or 0)


def release_project_claims(conn: Any, project_id: str, reason: str) -> int:
    n = 0
    conn.execute(text("""UPDATE review_claims SET released_at=now(), release_reason=:r
        WHERE completed_at IS NULL AND released_at IS NULL AND subject_type='submission'
          AND subject_id IN (SELECT s.submission_id FROM submissions s JOIN tasks t ON t.task_id=s.task_id
                             JOIN milestones m ON m.milestone_id=t.milestone_id WHERE m.project_id=:p)"""),
        {"p": project_id, "r": reason})
    conn.execute(text("""UPDATE review_claims SET released_at=now(), release_reason=:r
        WHERE completed_at IS NULL AND released_at IS NULL AND subject_type='task_change'
          AND subject_id IN (SELECT change_id FROM task_change_drafts WHERE project_id=:p)"""),
        {"p": project_id, "r": reason})
    conn.execute(text("""UPDATE review_claims SET released_at=now(), release_reason=:r
        WHERE completed_at IS NULL AND released_at IS NULL AND subject_type='knowledge_candidate'
          AND subject_id IN (SELECT v.version_id FROM knowledge_versions v JOIN knowledge_items i ON i.item_id=v.item_id
                             JOIN knowledge_spaces s ON s.space_id=i.space_id WHERE s.project_id=:p)"""),
        {"p": project_id, "r": reason})
    return n


def release_actor_claims(conn: Any, organization_id: str, actor_id: str, reason: str,
                         subject_type: str | None = None) -> int:
    sql = """UPDATE review_claims SET released_at=now(), release_reason=:r
        WHERE organization_id=:o AND claimed_by=:a AND completed_at IS NULL AND released_at IS NULL"""
    params = {"o": organization_id, "a": actor_id, "r": reason}
    if subject_type:
        sql += " AND subject_type=:t"; params["t"] = subject_type
    res = conn.execute(text(sql), params)
    return int(res.rowcount or 0)


def release_space_claims(conn: Any, space_id: str, reason: str) -> int:
    res = conn.execute(text("""UPDATE review_claims SET released_at=now(), release_reason=:r
        WHERE completed_at IS NULL AND released_at IS NULL AND subject_type='knowledge_candidate'
          AND subject_id IN (SELECT v.version_id FROM knowledge_versions v JOIN knowledge_items i ON i.item_id=v.item_id
                             WHERE i.space_id=:sp)"""), {"sp": space_id, "r": reason})
    return int(res.rowcount or 0)


def enrich_pending(conn: Any, principal: Any, stype: str, sid: str, item: dict) -> dict:
    try:
        st = _get_state_for_any(conn, principal, stype, sid)
        for k in ("review_state", "review_state_label", "state", "state_label", "claimed_by", "claimed_by_name",
                  "claimed_at", "completed_by", "completed_by_name", "completed_at", "result", "result_label",
                  "current_version", "can_claim", "claimed_by_me", "legacy_completion", "claim_id", "review_basis"):
            item[k] = st.get(k)
    except CubeError:
        pass
    return item


def list_review_work(conn: Any, principal: Any, scope: str = "mine", state: str | None = None,
                     project_id: str | None = None, limit: int = 100) -> dict:
    """统一评审工作视图：scope=mine（我是当前评审人/已承接/已作结）, submitted（我提交/起草/提出）, project（我负责项目的评审）。"""
    org = principal.organization_id; aid = principal.actor_id
    if scope not in ("mine", "submitted", "project"):
        raise CubeError("INVALID_ARGUMENT", "scope 只能是 mine / submitted / project")
    keys: list[tuple[str, str]] = []
    def add(t, i):
        if i and (t, i) not in keys:
            keys.append((t, i))
    if scope == "mine":
        from . import service as _svc, planning as _pl, knowledge as _kn
        try:
            mp = _svc.my_pending(conn, principal, include_archived=False)
            for r in mp.get("pending_reviews") or []:
                add("submission", r.get("submission_id"))
        except CubeError:
            pass
        for r in conn.execute(text("SELECT submission_id FROM reviews WHERE organization_id=:o AND reviewer_actor_id=:a ORDER BY created_at DESC LIMIT :l"), {"o": org, "a": aid, "l": limit}).all():
            add("submission", r.submission_id)
        try:
            pq = _pl.my_pending_reviews(conn, principal)
            for group in ("plan_reviews_pending", "change_reviews_pending"):
                for r in pq.get(group) or []:
                    add(r.get("source_type"), r.get("source_id"))
        except CubeError:
            pass
        for r in conn.execute(text("""SELECT DISTINCT ON (source_type, source_id) source_type, source_id FROM plan_reviews
            WHERE organization_id=:o AND reviewer_actor_id=:a ORDER BY source_type, source_id, created_at DESC LIMIT :l"""), {"o": org, "a": aid, "l": limit}).all():
            add(r.source_type, r.source_id)
        try:
            kp = _kn.list_pending(conn, principal)
            for r in kp.get("pending") or []:
                add("knowledge_candidate", r.get("version_id"))
        except CubeError:
            pass
        for r in conn.execute(text("""SELECT kr.version_id FROM knowledge_reviews kr JOIN knowledge_items i ON i.item_id=kr.item_id
            WHERE i.organization_id=:o AND kr.reviewer_actor_id=:a ORDER BY kr.created_at DESC LIMIT :l"""), {"o": org, "a": aid, "l": limit}).all():
            add("knowledge_candidate", r.version_id)
        for r in conn.execute(text("SELECT subject_type, subject_id FROM review_claims WHERE organization_id=:o AND claimed_by=:a AND completed_at IS NULL AND released_at IS NULL ORDER BY created_at DESC LIMIT :l"), {"o": org, "a": aid, "l": limit}).all():
            add(r.subject_type, r.subject_id)
    elif scope == "submitted":
        for r in conn.execute(text("SELECT submission_id FROM submissions WHERE organization_id=:o AND submitted_by=:a ORDER BY created_at DESC LIMIT :l"), {"o": org, "a": aid, "l": limit}).all():
            add("submission", r.submission_id)
        for r in conn.execute(text("SELECT draft_id FROM project_drafts WHERE organization_id=:o AND owner_actor_id=:a ORDER BY created_at DESC LIMIT :l"), {"o": org, "a": aid, "l": limit}).all():
            add("project_draft", r.draft_id)
        for r in conn.execute(text("SELECT change_id FROM task_change_drafts WHERE organization_id=:o AND author_actor_id=:a ORDER BY created_at DESC LIMIT :l"), {"o": org, "a": aid, "l": limit}).all():
            add("task_change", r.change_id)
        for r in conn.execute(text("""SELECT v.version_id FROM knowledge_versions v JOIN knowledge_items i ON i.item_id=v.item_id
            WHERE i.organization_id=:o AND v.proposed_by=:a ORDER BY v.created_at DESC LIMIT :l"""), {"o": org, "a": aid, "l": limit}).all():
            add("knowledge_candidate", r.version_id)
    else:  # project: 合法项目负责人/管理者可见项目的评审
        pids = [r[0] for r in conn.execute(text("""SELECT DISTINCT p.project_id FROM projects p
            LEFT JOIN project_memberships pm ON pm.project_id=p.project_id AND pm.actor_id=:a AND pm.revoked_at IS NULL
            WHERE p.organization_id=:o AND (p.owner_actor_id=:a OR pm.role IN ('owner','manager'))"""), {"o": org, "a": aid}).all()]
        if pids:
            for r in conn.execute(text("""SELECT s.submission_id FROM submissions s JOIN tasks t ON t.task_id=s.task_id
                JOIN milestones m ON m.milestone_id=t.milestone_id WHERE s.organization_id=:o AND m.project_id = ANY(:pids)
                ORDER BY s.created_at DESC LIMIT :l"""), {"o": org, "pids": pids, "l": limit}).all():
                add("submission", r.submission_id)
            for r in conn.execute(text("SELECT change_id FROM task_change_drafts WHERE organization_id=:o AND project_id = ANY(:pids) ORDER BY created_at DESC LIMIT :l"), {"o": org, "pids": pids, "l": limit}).all():
                add("task_change", r.change_id)
            for r in conn.execute(text("""SELECT v.version_id FROM knowledge_versions v JOIN knowledge_items i ON i.item_id=v.item_id
                JOIN knowledge_spaces s ON s.space_id=i.space_id WHERE i.organization_id=:o AND s.project_id = ANY(:pids)
                ORDER BY v.created_at DESC LIMIT :l"""), {"o": org, "pids": pids, "l": limit}).all():
                add("knowledge_candidate", r.version_id)
    items = []
    for stype, sid in keys:
        try:
            st = _get_state_for_any(conn, principal, stype, sid)
        except CubeError:
            continue
        if state and st["review_state"] != state:
            continue
        if project_id and st.get("project_id") != project_id:
            continue
        items.append(st)
    def sort_key(x):
        return str(x.get("completed_at") or x.get("claimed_at") or x.get("subject_created_at") or "")
    items.sort(key=sort_key, reverse=True)
    items = items[:max(1, min(int(limit or 100), 500))]
    return {"ok": True, "scope": scope, "state": state, "project_id": project_id,
            "count": len(items), "items": items,
            "note": "review_state: pending=待领取（需要显式领取） / reviewing=评审中（已记录实际承接人、领取时间、当前版本） / completed=已作结（含完成时间与结果；旧历史 claimed_at 为空，不补造开始时间）；只读/已读不会改变承接状态。"}
