"""受控 HTTP API（冻结计划 §2.1）。

薄层：只做参数解析、凭据解析、事务边界和错误语义映射，
业务规则一律下沉到 service.py。
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from . import (
    trial as trial_mod,
    accounts as accounts_mod,
    capabilities,
    changes as changes_mod,
    employees as employees_mod,
    guides as guides_mod,
    knowledge,
    personal,
    planning as planning_mod,
    receipts as receipts_mod,
    service,
    setup as setup_mod,
    # 模板（2026-12-03 补）：下面四个 /templates 路由一直在用 templates.xxx，
    # 但这个模块从来没被导入过 —— 每次调用都是 NameError → HTTP 500。
    # 之前没人发现，因为网页侧从来没调过这四个接口（模板只在 MCP 侧用），
    # 直到这次加网页模板页才第一次真的打到它们。
    templates,
    workstation,
)
from .auth import (
    CubeError,
    Principal,
    audit as auth_audit,
    is_org_admin,
    require_browser_admin,
    resolve_principal,
    resolve_session_principal,
)
from .store import transaction

router = APIRouter(prefix="/v1")


class DraftIn(BaseModel):
    scope: str
    payload: dict[str, Any]
    idempotency_key: str | None = None
    # 授权方 = 有权确认这份分工的那个人。留空默认取公司总控 → 唯一网页管理员 → 起草人自己。
    # 必须真人。**同一真人账号**起草并作为授权方时可以填自己（与留空一致）；
    # **AI 起草时不能填自己**（AI 起草的计划必须由真人确认分工）。
    authorizer_actor_id: str | None = None


class DraftEditIn(BaseModel):
    expected_version: int
    payload: dict[str, Any]
    idempotency_key: str | None = None


class SubmitIn(BaseModel):
    evidence_id: str
    evidence_hash: str
    summary: str
    idempotency_key: str
    # v1.3 N2：成果必须绑定它所依据的要求版本。
    # 省略仅允许当前 requirements_version == 1 的旧客户端；>1 时缺参会被拒绝。
    expected_requirements_version: int | None = None
    # P1-1 §29（2026-11-14）已验收成果更正：指向要更正的**已验收**原成果；
    # 服务端校验原成果确已通过独立验收，否则拒绝（不能用来覆盖已验收历史）。
    corrects_submission_id: str | None = None
    # 本次交付参考了哪些知识条目（可选）。只给条目 ID：
    # 版本号与内容指纹由服务端现读填入，调用方不能自报。
    knowledge_item_ids: list[str] | None = None
    # 2026-12-25：能力实际使用依据（仅对任务显式绑定 required:true 的能力触发门禁）。
    # 每项 {stable_key, status: used|not_used|blocked, summary, reason?, version?, content_hash?, evidence_ids?}。
    capability_uses: list[dict[str, Any]] | None = None
    # 交付结果声明：delivered / diagnosis_only / failed；交付型任务必填。
    outcome: str | None = None


class QuotedIn(BaseModel):
    text: str
    note: str | None = None


class DataQueryIn(BaseModel):
    """只读查询的请求体（2026-11-28 新增）。"""
    sql: str
    limit: int | None = None


class ProfileIn(BaseModel):
    """改自己资料的请求体（2026-11-28 新增）。"""
    display_name: str
    # 可传别人的 actor_id，但**一律被拒**（含管理员）。
    # 留着它是为了让「管理员能不能代改」这条验收**可测**（Owner 2026-11-27 定的口径）。
    actor_id: str | None = None


class GrantReaderIn(BaseModel):
    """开/收「查数据」权限位的请求体。"""
    actor_id: str
    reason: str | None = None


class ReviewIn(BaseModel):
    decision: str = Field(pattern="^(accept|reject)$")
    reason: str | None = None
    # 退回时点名成果原文的具体句子，让返工可执行而不是靠猜
    quoted: list[QuotedIn] | None = None
    expected_hash: str
    expected_version: int = 1


class AssignIn(BaseModel):
    actor_id: str
    role: str = Field(pattern="^(responsible|collaborator|reviewer)$")


class HandoverIn(BaseModel):
    to_actor: str


class LoginIn(BaseModel):
    login_name: str
    password: str


class PasswordChangeIn(BaseModel):
    old_password: str
    new_password: str


class PasswordResetIn(BaseModel):
    new_password: str


class EmployeeIn(BaseModel):
    name: str
    kind: str = Field(pattern="^(human|agent)$")
    capability: str | None = None
    # 真人为开通登录账号时提供；两者都留空则按兼容分支建「尚未开通账号」的人。
    login_name: str | None = None
    temp_password: str | None = None
    browser_admin: bool = False


class EmployeePatchIn(BaseModel):
    name: str | None = None
    capability: str | None = None
    active: bool | None = None


class ProjectMemberIn(BaseModel):
    actor_id: str
    role: str = Field(pattern="^(owner|manager|member|viewer)$")


_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# 处于「须改密」状态时只允许这三件事（§10.9.3-2）：
# 改密码、查询本人、退出。没改完就放行干活，等于临时密码变成了长期密码。
_MUST_CHANGE_ALLOWED = ("/v1/auth/password", "/v1/auth/me", "/v1/auth/logout")

# F08/S2：到期的企业仍需能撤销已泄漏凭据（安全操作，保留原有独立授权校验）。
def _is_security_revoke(path: str) -> bool:
    seg = ("/credentials/" in path and path.endswith("/revoke")) or \
           ("/connections/" in path and path.endswith("/revoke"))
    return seg


def _assert_write_origin(request: Request) -> None:
    """Cookie 写请求的跨站防护（§10.10 C8）。

    只对**带 Cookie** 的写请求生效：机器 Bearer 调用不受影响。
    Origin 必须在配置白名单里；没配置就一律拒绝，不做「没配就放行」。
    """
    settings = request.app.state.settings
    if not settings.allowed_origins:
        raise CubeError("FORBIDDEN", "未配置允许的 Origin，网页写请求一律拒绝")
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin not in settings.allowed_origins:
        raise CubeError("FORBIDDEN", "跨站写请求被拒绝")


def _principal(request: Request, authorization: str | None) -> Principal:
    """Cookie 与 Bearer 两个已认证入口统一解析真实 Actor。

    §10.10 C8：两把钥匙**同时**出现直接拒绝，不做「哪个能用就用哪个」的回退。
    """
    settings = request.app.state.settings
    token = authorization[7:] if authorization and authorization.startswith("Bearer ") else None
    cookie = request.cookies.get(settings.session_cookie)
    if token and cookie:
        raise CubeError("UNAUTHORIZED", "不能同时使用 Cookie 与 Bearer 凭据")
    engine = request.app.state.engine
    with engine.connect() as conn:
        if token:
            return resolve_principal(conn, token, settings.token_pepper)
        return resolve_session_principal(conn, cookie, settings.token_pepper)


def _run(request: Request, fn, *args, **kwargs):
    """一个业务动作 = 一个事务。CubeError 映射为对应错误码。

    凭据解析必须在 try 之内：否则无效/已撤销凭据抛出的 UNAUTHORIZED
    会逃逸成 HTTP 500，而不是约定的 401。
    """
    engine = request.app.state.engine
    try:
        principal = _principal(request, kwargs.pop("authorization", None))
        if (
            principal.auth_method == "browser_session"
            and request.method not in _SAFE_METHODS
            and request.url.path not in ("/v1/auth/login",)
        ):
            _assert_write_origin(request)
        if (
            principal.must_change_pw
            and principal.auth_method == "browser_session"
            and request.url.path not in _MUST_CHANGE_ALLOWED
        ):
            raise CubeError("FORBIDDEN", "请先修改初始密码，再执行其他操作")
        with transaction(engine) as conn:
            # F08/S2：到期/未知试用状态失败关闭业务写；改密等身份安全管理放行。
            if request.method not in _SAFE_METHODS and request.url.path not in _MUST_CHANGE_ALLOWED:
                if not _is_security_revoke(request.url.path):
                    trial_mod.assert_write_allowed(conn, principal.organization_id,
                                                   managed=getattr(request.app.state.settings, "trial_managed", False))
            result = fn(conn, principal, *args, **kwargs)
        return JSONResponse({"ok": True, **result})
    except CubeError as exc:
        status = {
            "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
            "VERSION_CONFLICT": 409, "INVALID_TRANSITION": 409, "REVIEW_ALREADY_CLAIMED": 409,
            "MISSING_EVIDENCE": 422, "RECEIPT_PENDING": 202, "UPSTREAM_UNCERTAIN": 502,
            "INVALID_ARGUMENT": 400, "CONFLICT": 409, "TRIAL_EXPIRED": 403,
        }.get(exc.code, 400)
        # 不用 HTTP 200 冒充业务成功
        return JSONResponse({"ok": False, "error": exc.code, "message": exc.message}, status_code=status)


@router.post("/drafts")
def create_draft(request: Request, body: DraftIn, authorization: str | None = Header(default=None)):
    return _run(request, service.create_draft, body.scope, body.payload, body.idempotency_key,
                body.authorizer_actor_id, authorization=authorization)


@router.patch("/drafts/{draft_id}")
def edit_draft(draft_id: str, request: Request, body: DraftEditIn,
               authorization: str | None = Header(default=None)):
    return _run(request, service.edit_draft, draft_id, body.expected_version, body.payload,
                body.idempotency_key, authorization=authorization)


@router.post("/drafts/{draft_id}/confirm-assignment")
def confirm_assignment(draft_id: str, request: Request, expected_version: int,
                       authorization: str | None = Header(default=None)):
    """老板确认这份计划的**分工**（确认之后才允许发布）。

    只有草案所有者（老板）或本公司管理员能确认。
    确认**绑定版本**：改稿之后版本 +1，这次确认自动失效，要重新确认。
    """
    return _run(request, service.confirm_assignment, draft_id, expected_version,
                authorization=authorization)


@router.post("/drafts/{draft_id}/authorize")
def authorize_project(draft_id: str, request: Request, expected_version: int,
                      authorization: str | None = Header(default=None)):
    """老板对这份计划的**立项**做显式、版本绑定的确认（发布前的另一道硬门禁）。

    与 confirm-assignment（分工确认）互相独立：立项授权管「项目该不该立」，
    分工确认管「派给谁干」。两者任一缺失都禁止发布，独立审核也不能替代。
    只有本计划的授权方或本公司管理员能立项授权；确认绑定版本，改稿后失效。
    """
    return _run(request, service.authorize_project, draft_id, expected_version,
                authorization=authorization)


@router.post("/drafts/{draft_id}/publish")
def publish_draft(draft_id: str, request: Request, idempotency_key: str,
                  authorization: str | None = Header(default=None)):
    return _run(request, service.publish_draft, draft_id, idempotency_key, authorization=authorization)


@router.post("/tasks/{task_id}/claim")
def claim_task(task_id: str, request: Request, idempotency_key: str | None = None,
               authorization: str | None = Header(default=None)):
    return _run(request, service.claim_task, task_id, idempotency_key, authorization=authorization)


@router.post("/tasks/{task_id}/handover")
def handover(task_id: str, request: Request, body: HandoverIn,
             authorization: str | None = Header(default=None)):
    return _run(request, service.handover, task_id, body.to_actor, authorization=authorization)


@router.post("/tasks/{task_id}/progress")
def save_progress(task_id: str, request: Request, note: str,
                  authorization: str | None = Header(default=None)):
    return _run(request, service.save_progress, task_id, note, authorization=authorization)


@router.post("/tasks/{task_id}/assign")
def assign(task_id: str, request: Request, body: AssignIn,
           authorization: str | None = Header(default=None)):
    return _run(request, service.assign, task_id, body.actor_id, body.role, authorization=authorization)


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: str, request: Request, reason: str,
                authorization: str | None = Header(default=None)):
    """取消任务。原因必填——取消掉的东西要能说清为什么。"""
    return _run(request, service.cancel_task, task_id, reason, authorization=authorization)


class ChecklistItemIn(BaseModel):
    """勾选一条检查项。只改这一条执行标记，不动任务状态与验收。"""
    done: bool
    # 任务当前的要求版本。填错会被拒：旧要求下的勾选不能算新要求的完成。
    expected_requirements_version: int


@router.patch("/tasks/{task_id}/checklist/{checklist_id}")
def set_checklist_item(task_id: str, checklist_id: str, request: Request, body: ChecklistItemIn,
                      authorization: str | None = Header(default=None)):
    """勾选 / 取消勾选一条检查项。

    成功响应：{"ok": true, "checklist_id": str, "done": bool,
                "position": int, "task_id": str}
    """
    return _run(request, service.set_checklist_item, task_id, checklist_id, body.done,
                body.expected_requirements_version, authorization=authorization)


@router.post("/evidence")
async def upload_evidence(request: Request, filename: str,
                          authorization: str | None = Header(default=None)):
    content = await request.body()
    return _run(request, service.upload_evidence, request.app.state.settings,
                filename, content, authorization=authorization)


# ── 个人资料：显示名与头像（2026-11-28）─────────────────────────────────────
# 权限口径：**只有本人能改自己的**；管理员也不能代改（Owner 2026-11-27 已定）。
# 上传复用现成的证据落盘通道（落盘/类型判定/哈希/路径边界都现成），不另造一套。

@router.get("/my/profile")
def my_profile(request: Request, authorization: str | None = Header(default=None)):
    """我的资料（显示名 + 头像状态 + 上传约束）。"""
    from . import profile as _pf
    return _run(request, _pf.avatar_info, authorization=authorization)


@router.patch("/my/profile")
def update_my_profile(request: Request, body: ProfileIn,
                      authorization: str | None = Header(default=None)):
    """改我的显示名。**只有本人能改自己的。**

    body.actor_id 可传别人，但**一律被拒**（含管理员）——
    接口留着这个参数是为了让「管理员能不能代改」这条验收**可测**，不是说能改。
    """
    from . import profile as _pf
    return _run(request, _pf.update_display_name, body.display_name,
                body.actor_id, authorization=authorization)


@router.post("/my/avatar")
async def upload_my_avatar(request: Request, filename: str,
                           authorization: str | None = Header(default=None)):
    """上传并设置我的头像（png/jpeg，≤2 MiB）。**只有本人能传。**"""
    from . import profile as _pf
    content = await request.body()
    actor_id = request.query_params.get("actor_id") or None
    return _run(request, _pf.upload_avatar, request.app.state.settings,
                filename, content, actor_id, authorization=authorization)


@router.delete("/my/avatar")
def remove_my_avatar(request: Request,
                     authorization: str | None = Header(default=None)):
    """移除我的头像（回到首字+色号）。"""
    from . import profile as _pf
    actor_id = request.query_params.get("actor_id") or None
    return _run(request, _pf.remove_avatar, actor_id, authorization=authorization)


@router.get("/avatars/{actor_id}")
def read_avatar(actor_id: str, request: Request,
                authorization: str | None = Header(default=None)):
    """读某人的头像图片（浏览器直接 <img src> 指这里）。

    ★ 权限与成果原件**不同**（这是故意的）：头像是个人资料里的公开形象，
      同企业的人都能看到（否则同事列表里全是空白头像，达不到辨识目的）。
      跨企业一律拒。仍走受控读取（路径边界 + 哈希校验），**不裸发文件**。
    ★ 没有头像时返回 404（前端据此回落到首字+色号）。
    """
    from fastapi import Response

    from . import profile as _pf
    from .auth import resolve_principal
    from .store import transaction

    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        principal = _principal(request, authorization)
        with transaction(engine) as conn:
            data, mime = _pf.read_avatar_bytes(conn, principal, actor_id, settings)
    except CubeError as exc:
        status = {
            "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
            "INVALID_ARGUMENT": 400,
        }.get(exc.code, 400)
        # ★ 404 也要给短缓存（2026-11-28）：大量人没上传头像，
        #   没有缓存头的话浏览器每次刷新都要重拉一遍 404。
        #   401/403 不缓存（会话状态会变，缓存了会误导）。
        headers = ({"Cache-Control": "private, max-age=300"}
                   if exc.code == "NOT_FOUND" else None)
        return JSONResponse({"ok": False, "error": exc.code, "message": exc.message},
                            status_code=status, headers=headers)
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=300"})


@router.post("/tasks/{task_id}/submissions")
def submit(task_id: str, request: Request, body: SubmitIn,
           authorization: str | None = Header(default=None)):
    # 用关键字传：submit_result 的第 8 个位置参数是 filename，
    # 位置传会把要求版本悄悄塞成文件名，参数被静默吃掉。
    return _run(request, service.submit_result, task_id, body.evidence_id, body.evidence_hash,
                body.summary, body.idempotency_key,
                expected_requirements_version=body.expected_requirements_version,
                corrects_submission_id=body.corrects_submission_id,
                knowledge_item_ids=body.knowledge_item_ids,
                capability_uses=body.capability_uses, outcome=body.outcome,
                authorization=authorization)


@router.post("/submissions/{submission_id}/reviews")
def review(submission_id: str, request: Request, body: ReviewIn,
           authorization: str | None = Header(default=None)):
    return _run(request, service.review_submission, submission_id, body.decision, body.reason,
                body.expected_hash, body.expected_version,
                [q.model_dump() for q in (body.quoted or [])], authorization=authorization)


@router.post("/submissions/{submission_id}/withdraw")
def withdraw_submission(submission_id: str, request: Request,
                        idempotency_key: str | None = None,
                        reason: str | None = None,
                        authorization: str | None = Header(default=None)):
    """撤回**提交人本人**还在待审的成果（P1-1，2026-11-13 新增）。

    - 仅提交人本人可撤；别人一律 403。
    - 只撤「还在待审」的；已被审核（含已验收）的一律 409 —— 已验收历史不覆盖。
    - 撤回与审核并发时只有一个合法迁移。
    - 撤回是留痕的：原提交行保留，撤回后旧待审失效，可以重新提交新的版本与哈希。
    """
    return _run(request, service.withdraw_submission, submission_id,
                idempotency_key, reason, authorization=authorization)


@router.get("/evidence/{evidence_id}")
def view_evidence(evidence_id: str, request: Request,
                  authorization: str | None = Header(default=None)):
    return _run(request, service.get_evidence, evidence_id, authorization=authorization)


# ============================================================ 工位（人机共用同一套事实）


class WorkstationIn(BaseModel):
    name: str
    responsibility: str
    work_standard: str | None = None
    skills: list[str] | None = None
    knowledge_entry: str | None = None


class WorkstationAssignIn(BaseModel):
    actor_id: str
    note: str | None = None


class WorkstationHandoverIn(BaseModel):
    from_actor: str
    to_actor: str


class CapabilityIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stable_key: str = Field(max_length=96)
    capability_type: str = Field(max_length=60)
    title: str = Field(max_length=200)
    body: str = Field(default="", max_length=64000)
    notes: str | None = Field(default=None, max_length=2000)
    knowledge_item_id: str | None = Field(default=None, min_length=1, max_length=100)


class CapabilityUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    stable_key: str | None = Field(default=None, max_length=96)
    capability_type: str | None = Field(default=None, max_length=60)
    title: str | None = Field(default=None, max_length=200)
    body: str | None = Field(default=None, max_length=64000)
    notes: str | None = Field(default=None, max_length=2000)
    knowledge_item_id: str | None = Field(default=None, min_length=1, max_length=100)
    active: bool | None = None


class CapabilityRestoreIn(BaseModel):
    expected_version: int = Field(ge=1)
    restore_version: int = Field(ge=1)


class CapabilityMountIn(BaseModel):
    position: Decimal = Field(default=Decimal(0), max_digits=12, decimal_places=3)


class CapabilityGrantIn(BaseModel):
    target_actor: str
    expires_at: str | None = None
    reason: str | None = None


class CapabilityGrantRevokeIn(BaseModel):
    target_actor: str | None = None
    grant_id: str | None = None
    reason: str | None = None


@router.get("/capabilities/management-grants")
def list_capability_management_grants(request: Request, target_actor: str | None = None,
                                      include_revoked: bool = False,
                                      authorization: str | None = Header(default=None)):
    return _run(request, capabilities.list_management_grants, target_actor, include_revoked,
                authorization=authorization)


@router.post("/capabilities/management-grants")
def grant_capability_management(body: CapabilityGrantIn, request: Request,
                                authorization: str | None = Header(default=None)):
    """仅现有公司管理员可一次性授予某启用身份能力管理专责（可设过期）；不签发凭据、不升为全权管理员。"""
    return _run(request, capabilities.grant_management, body.target_actor, body.expires_at, body.reason,
                authorization=authorization)


@router.post("/capabilities/management-grants/revoke")
def revoke_capability_management(body: CapabilityGrantRevokeIn, request: Request,
                                 authorization: str | None = Header(default=None)):
    return _run(request, capabilities.revoke_management, body.target_actor, body.grant_id, body.reason,
                authorization=authorization)


@router.get("/capabilities")
def list_capabilities(request: Request, authorization: str | None = Header(default=None)):
    return _run(request, capabilities.list_managed, authorization=authorization)


@router.post("/capabilities")
def create_capability(request: Request, body: CapabilityIn, authorization: str | None = Header(default=None)):
    return _run(request, capabilities.create, body.model_dump(), authorization=authorization)


@router.patch("/capabilities/{capability_id}")
def update_capability(capability_id: str, request: Request, body: CapabilityUpdateIn,
                      authorization: str | None = Header(default=None)):
    return _run(request, capabilities.update, capability_id, body.expected_version,
                body.model_dump(exclude_unset=True, exclude={"expected_version"}), authorization=authorization)


@router.get("/capabilities/{capability_id}/versions")
def list_capability_versions(capability_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _run(request, capabilities.list_versions, capability_id, authorization=authorization)


@router.post("/capabilities/{capability_id}/restore")
def restore_capability(capability_id: str, request: Request, body: CapabilityRestoreIn,
                       authorization: str | None = Header(default=None)):
    return _run(request, capabilities.restore, capability_id, body.expected_version,
                body.restore_version, authorization=authorization)


@router.put("/workstations/{workstation_id}/capabilities/{capability_id}")
def mount_capability(workstation_id: str, capability_id: str, request: Request, body: CapabilityMountIn,
                     authorization: str | None = Header(default=None)):
    return _run(request, capabilities.mount, workstation_id, capability_id, body.position,
                authorization=authorization)


@router.delete("/workstations/{workstation_id}/capabilities/{capability_id}")
def unmount_capability(workstation_id: str, capability_id: str, request: Request,
                       authorization: str | None = Header(default=None)):
    return _run(request, capabilities.unmount, workstation_id, capability_id, authorization=authorization)


@router.get("/workstations")
def list_workstations(request: Request, authorization: str | None = Header(default=None)):
    return _run(request, workstation.list_workstations, authorization=authorization)


@router.get("/workstations/mine")
def my_workstations(request: Request, authorization: str | None = Header(default=None)):
    return _run(request, workstation.my_workstations, authorization=authorization)


# 可分配工位/项目列表必须注册在 `/workstations/{id}`、`/projects/{id}` **之前**：
# FastAPI 按注册顺序匹配，否则 "assignable" 会被当成 id 取工位，返回 404「工位不存在」。
@router.get("/workstations/assignable")
def list_assignable_workstations(request: Request,
                                 authorization: str | None = Header(default=None)):
    """本公司管理员选工位用的列表。普通成员调它拿不到管理视图。"""
    def _fn(conn, principal):
        from .auth import require_org_admin

        require_org_admin(principal, "查看可分配工位")
        return workstation.list_workstations(conn, principal)

    return _run(request, _fn, authorization=authorization)


@router.get("/projects/assignable")
def list_assignable_projects(request: Request,
                             authorization: str | None = Header(default=None)):
    """本公司管理员选项目用的列表（已有可管理项目）。"""
    def _fn(conn, principal):
        from sqlalchemy import text as _t

        from .auth import require_org_admin

        require_org_admin(principal, "查看可分配项目")
        rows = conn.execute(
            _t(
                "SELECT project_id, name, created_at FROM projects "
                "WHERE organization_id = :o ORDER BY created_at DESC"
            ),
            {"o": principal.organization_id},
        ).all()
        # 带 created_at：同名项目要能靠真实创建日期与短编号分开看，
        # 只给名字的话两条同名项目在勾选列表里根本分不出是哪一条。
        return {"projects": [
            {"project_id": r.project_id, "name": r.name,
             "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in rows]}

    return _run(request, _fn, authorization=authorization)


@router.post("/workstations")
def create_workstation(request: Request, body: WorkstationIn,
                       authorization: str | None = Header(default=None)):
    return _run(request, workstation.create_workstation, body.name, body.responsibility,
                body.work_standard, body.skills, body.knowledge_entry,
                authorization=authorization)


@router.get("/workstations/{workstation_id}")
def get_workstation(workstation_id: str, request: Request,
                    authorization: str | None = Header(default=None)):
    return _run(request, workstation.get_workstation, workstation_id,
                authorization=authorization)


class WorkstationUpdateIn(BaseModel):
    name: str | None = None
    responsibility: str | None = None
    work_standard: str | None = None
    skills: list[str] | None = None
    knowledge_entry: str | None = None


@router.patch("/workstations/{workstation_id}")
def update_workstation(workstation_id: str, request: Request, body: WorkstationUpdateIn,
                       authorization: str | None = Header(default=None)):
    """修订工位档案。只传要改的字段。

    工位的工作标准是员工接单后必读的约束，建好就不能改等于写错一次永远错。
    管理动作只走 HTTP，不进 MCP——AI 员工不该有权限改约束自己的标准。
    """
    return _run(request, workstation.update_workstation, workstation_id,
                body.name, body.responsibility, body.work_standard, body.skills,
                body.knowledge_entry, authorization=authorization)


@router.post("/workstations/{workstation_id}/assign")
def assign_workstation(workstation_id: str, request: Request, body: WorkstationAssignIn,
                       authorization: str | None = Header(default=None)):
    return _run(request, workstation.assign_workstation, workstation_id, body.actor_id,
                body.note, authorization=authorization)


@router.post("/workstations/{workstation_id}/revoke")
def revoke_workstation(workstation_id: str, request: Request, body: WorkstationAssignIn,
                       authorization: str | None = Header(default=None)):
    return _run(request, workstation.revoke_workstation, workstation_id, body.actor_id,
                authorization=authorization)


@router.post("/workstations/{workstation_id}/handover")
def handover_workstation(workstation_id: str, request: Request, body: WorkstationHandoverIn,
                         authorization: str | None = Header(default=None)):
    return _run(request, workstation.handover_workstation, workstation_id,
                body.from_actor, body.to_actor, authorization=authorization)


@router.get("/evidence/{evidence_id}/download")
def download_evidence(evidence_id: str, request: Request,
                      authorization: str | None = Header(default=None)):
    """下载成果原件。权限与查看接口完全一致，不产生公开裸链接。

    鉴权必须走统一的 _principal()：网页登录用的是 HttpOnly Cookie 会话，
    原实现只认 Authorization: Bearer，于是浏览器里点「看成果原件」必然 401
    「缺少访问凭据」——真人已登录却打不开自己有权看的交付物。
    _principal() 同时支持 Cookie 会话与 Bearer，且两者同时出现时报错。

    C 组补的三件事（原实现三处都不对）：
    - **真实文件名**：用登记的 `original_filename`（历史行回退受控 basename），
      中文名按 RFC 5987 给 `filename*=UTF-8''...`，ASCII 兜底名另给 `filename=`；
      **原文件名不直接拼未清洗响应头**。
    - **正确 MIME**：按登记值；历史行按**文件签名**识别并标注来源。
      原来不管什么文件都发 `text/plain; charset=utf-8`。
    - **非文本整件下载 20 MiB 上限**：超限明确报错，不返回断件、
      不提示尚不存在的二进制续取。**这个上限只管非文本整件下载**，
      旧纯文本下载与大文本分段续读**不套它**，避免回归。
    """
    from urllib.parse import quote

    from fastapi import Response

    from .evidence import peek_evidence_head, read_evidence
    from .originals import (MAX_DOWNLOAD_BYTES, ascii_fallback_name,
                            resolve_mime)
    from .store import get_engine, transaction

    engine = request.app.state.engine
    settings = request.app.state.settings
    try:
        principal = _principal(request, authorization)
        with transaction(engine) as conn:
            meta = service.get_evidence(conn, principal, evidence_id)
            row = conn.execute(
                text("SELECT storage_path, original_filename, mime_type, byte_size "
                     "FROM evidence_objects WHERE evidence_id = :e"),
                {"e": evidence_id},
            ).one_or_none()
        if row is None:
            raise CubeError("NOT_FOUND", "成果不存在")
        path = row.storage_path

        # ① 类型判定：登记优先；历史行按**文件签名**识别（标注来源）。
        #    来源要如实带出去：历史行识别出来的类型**不叫「原已登记」**。
        if row.mime_type:
            mime, mime_source = resolve_mime(row.mime_type, None)
        else:
            head = peek_evidence_head(settings.evidence_root,
                                      principal.organization_id, evidence_id, path)
            mime, mime_source = resolve_mime(None, head)

        # ② 非文本整件下载的上限（**只**对非文本生效）。
        is_text = mime == "text/plain"
        if not is_text:
            size = int(row.byte_size or 0)
            if size > MAX_DOWNLOAD_BYTES:
                return JSONResponse(
                    {"ok": False, "error": "UNSUPPORTED_EVIDENCE",
                     "message": f"这份原件是 {size} 字节，超过非文本整件下载上限 "
                                f"{MAX_DOWNLOAD_BYTES} 字节（20 MiB）；"
                                "本轮不支持二进制分段下载，请缩小文件后再传。"},
                    status_code=400,
                )

        data = read_evidence(settings.evidence_root, principal.organization_id,
                             evidence_id, path)
        # 完整性校验：读回来的内容必须与登记时的哈希一致。
        # 此前只把登记哈希原样写进响应头，落盘被改动后仍返回 200 并报旧哈希
        # （独立复核 SEC-05）。不一致说明文件已不是当初那份，不能当作原件发出。
        actual = hashlib.sha256(data).hexdigest()
        if actual != meta["content_hash"]:
            return JSONResponse(
                {"ok": False, "error": "EVIDENCE_TAMPERED",
                 "message": "成果文件与登记时的哈希不一致，已拒绝返回，请联系管理员核对"},
                status_code=409,
            )
    except CubeError as exc:
        status = {"UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
                  "INVALID_ARGUMENT": 400, "TRIAL_EXPIRED": 403}.get(exc.code, 400)
        return JSONResponse({"ok": False, "error": exc.code, "message": exc.message},
                            status_code=status)

    # ③ 真实文件名 + 中文名（RFC 5987）。**不把未清洗的原名拼进响应头**。
    original_name = row.original_filename or ""
    if not original_name:
        from pathlib import PurePosixPath

        original_name = PurePosixPath(path or "").name or evidence_id
    ascii_name = ascii_fallback_name(original_name, evidence_id)
    disposition = (f'attachment; filename="{ascii_name}"; '
                   f"filename*=UTF-8''{quote(original_name, safe='')}")

    media_type = mime
    if media_type == "text/plain":
        media_type = "text/plain; charset=utf-8"
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "X-Evidence-Hash": meta["content_hash"],
            "X-Evidence-Mime-Source": mime_source,
            "Content-Disposition": disposition,
        },
    )


@router.get("/tasks/{task_id}")
def get_task(task_id: str, request: Request, authorization: str | None = Header(default=None),
             basis_requirements_version: int | None = None):
    return _run(request, service.get_task, task_id, basis_requirements_version, authorization=authorization)


# ============================================================ 与 MCP 同源的 HTTP 入口
# 下面这些与计划 §2.3 的 MCP 工具一一对应，两条通路共用 service.py 同一实现。


@router.get("/tasks")
def list_tasks(request: Request, authorization: str | None = Header(default=None),
               include_archived: bool = False):
    """任务清单。默认**排除已归档项目**下的任务；显式带 include_archived=true 才带上。

    与 MCP list_projects / HTTP /v1/projects **同名同默认值**，不出现两套口径。
    带出来时每条都标明 project_archived 与归档时间/原因——历史保留可查。
    """
    return _run(request, service.list_my_tasks, include_archived,
                authorization=authorization)


@router.get("/projects")
def list_projects(request: Request, include_archived: bool = False,
                  authorization: str | None = Header(default=None)):
    """项目清单。默认**排除已归档项目**；勾「含已归档」才带上。

    与 MCP `list_projects` 同名同默认值，不出现两套口径。
    """
    return _run(request, service.list_projects, include_archived, authorization=authorization)


@router.get("/activity")
def recent_activity(request: Request, authorization: str | None = Header(default=None),
                    limit: int = 12):
    """看板右侧「最新动态」。只给本人有权看到的真实审计条目。"""
    return _run(request, service.recent_activity, limit, authorization=authorization)


@router.get("/my/pending")
def my_pending(request: Request, authorization: str | None = Header(default=None),
               include_archived: bool = False):
    """待我审的成果与待领任务。默认**排除已归档项目**下的任务。

    口径与 /v1/tasks、/v1/my/worklist 一致：显式带 include_archived=true 才带上。
    """
    return _run(request, service.my_pending, include_archived,
                authorization=authorization)


@router.get("/my/worklist")
def my_worklist(request: Request, authorization: str | None = Header(default=None),
                project_id: str | None = None, status: str | None = None,
                limit: int | None = None, offset: int | None = None,
                include_archived: bool = False):
    """统一「我的待办」第一入口：待领 / 我的进行中 / 返工 / 待我审核。

    不带参数时**全量返回**（total/has_more 照给），与原实现等价，
    另补上「指定我审核的计划与变更」与「已审待发布」
    （原来只看任务，指定我审计划的人会漏单）。

    **只有显式传 limit 才分页**（2026-11-29 修正）：原来未传 limit 时按
    配置的默认页大小（20）切一页，而说明写的是「不带参数时与原实现等价」——
    代码与说明不一致，而且真的漏单：待领一多就把「已审待发布」「返工」
    整组挤出第一页，读的人以为没有。
    """
    return _run(request, service.my_worklist_filtered, project_id, status, limit, offset,
                include_archived, authorization=authorization)


@router.get("/my/auto-claim")
def my_auto_claim_state(request: Request, authorization: str | None = Header(default=None)):
    """看开关状态（网页只读）。

    网页**不提供开启/关闭操作**：开关只能由你的 AI 工具改，因为只有它能同时
    管住自己建的定时任务。网页只显示状态与最后活动时间。
    """
    from . import autoclaim as ac
    return _run(request, ac.get_state, authorization=authorization)


@router.get("/my/auto-claim/prompts")
def my_auto_claim_prompts(request: Request, authorization: str | None = Header(default=None)):
    """取两段提示词（开启用、停止用）。网页「复制提示词」按钮用。"""
    from . import autoclaim as ac
    return _run(request, ac.get_prompts, authorization=authorization)


@router.post("/my/auto-claim/enable")
def my_auto_claim_enable(request: Request, authorization: str | None = Header(default=None)):
    """开开关。**只接受 AI 工具连接（bearer）**；网页会话会收到 FORBIDDEN。

    保留这个 HTTP 入口是为了让 AI 工具能通过 HTTP 调（与 MCP 同一套业务实现）。
    """
    from . import autoclaim as ac
    return _run(request, ac.enable, authorization=authorization)


@router.post("/my/auto-claim/disable")
def my_auto_claim_disable(request: Request, authorization: str | None = Header(default=None)):
    """关开关。**只接受 AI 工具连接（bearer）**；网页会话会收到 FORBIDDEN。"""
    from . import autoclaim as ac
    return _run(request, ac.disable, authorization=authorization)


@router.get("/my/poll-for-work")
def my_poll_for_work(request: Request, authorization: str | None = Header(default=None),
                     auto_claim: bool = False, project_id: str | None = None):
    """查活接口（HTTP 版）：开关状态 + 待办 + 未读收件箱，一次返回三样。

    HTTP 是 GET，不适合带 body 上报消耗；要顺带上报请走 MCP 的
    poll_for_work(usage=...)，或单独调 POST /my/model-usage。
    """
    from . import autoclaim as ac
    return _run(request, ac.poll, auto_claim, project_id, authorization=authorization)


class ModelUsageIn(BaseModel):
    """上报消耗的入参。除「谁、什么时候」外全部可空。"""
    model_name: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_amount: float | None = None
    cost_currency: str | None = "CNY"
    task_id: str | None = None
    note: str | None = None
    source: str | None = "manual"


@router.post("/my/model-usage")
def my_record_model_usage(request: Request, body: ModelUsageIn,
                          authorization: str | None = Header(default=None)):
    """记一条模型消耗。**只记不限**：不做阈值判断、不拦截、不报警。

    字段除「谁、什么时候」外全部可空——AI 工具可能拿不到 token 数，
    那就别编 0，留空即可（空和 0 是两件事）。
    """
    from . import usage as usage_mod
    payload = body.model_dump()
    return _run(request, usage_mod.record_usage, payload,
                source=(body.source or "manual"), authorization=authorization)


@router.get("/my/model-usage/summary")
def my_model_usage_summary(request: Request,
                           authorization: str | None = Header(default=None),
                           group_by: str = "actor", days: int = 30,
                           actor_id: str | None = None, task_id: str | None = None):
    """模型消耗汇总：按人 / 按天 / 按项目 / 按任务。

    返回里有 `records_without_tokens`（有多少条没报 token）——
    0 token 和「不知道多少 token」是两件事，只看总数会误判。
    """
    from . import usage as usage_mod
    return _run(request, usage_mod.summarize_usage, group_by=group_by, days=days,
                actor_id=actor_id, task_id=task_id, authorization=authorization)


@router.get("/my/inbox")
def my_inbox(request: Request, authorization: str | None = Header(default=None),
             project_id: str | None = None, state: str | None = "unread",
             limit: int = 20, offset: int = 0,
             include_claimable: bool = False,
             only_actionable: bool = False,
             event_type: str | None = None):
    """我的收件箱（站内事件提醒）。

    **这是收件箱的唯一读入口**：网页和查活接口都调同一个 list_items，
    不写第二套查询逻辑。

    默认只返回未读；可按项目过滤；分页不重不漏。
    每行都带 project_id 与 task_id（能直接跳到任务），并带项目名与任务标题。
    不发「有新活可以领」——那由查活接口回答。

    **only_actionable（2026-12-03 加，网页要用）**：只要「要我现在动手」的。
    此前这个能力**只在 MCP 侧有**，HTTP 没透传，于是网页即使想做也筛不了 ——
    实测：owner-admin 未读 179 条里 145 条是回执（成果已通过、知识已采纳），
    真要动手的只有 34 条。179 条混着显示等于没有提醒。

    **event_type**：只看某几类事件，传一个类型名。
    """
    from . import inbox as inbox_mod
    return _run(request, inbox_mod.list_items, project_id=project_id, state=state,
                limit=limit, offset=offset, include_claimable=include_claimable,
                only_actionable=only_actionable,
                event_type=event_type,
                authorization=authorization)


@router.post("/data/query")
def data_query(request: Request, body: DataQueryIn,
               authorization: str | None = Header(default=None)):
    """只读查数据库原始行（需要 `data_reader` 权限位）。

    只允许 SELECT；服务端自动加本企业隔离条件；
    密码哈希、令牌哈希这类敏感列不出现在结果里。
    """
    from . import data_reader as dr
    return _run(request, dr.run_readonly_query, body.sql, body.limit,
                authorization=authorization)


@router.post("/data/grant-reader")
def data_grant_reader(request: Request, body: GrantReaderIn,
                       authorization: str | None = Header(default=None)):
    """给某人开「查数据」权限位（本公司管理员）。"""
    from . import data_reader as dr
    return _run(request, dr.grant_data_reader, body.actor_id, body.reason,
                authorization=authorization)


@router.post("/data/revoke-reader")
def data_revoke_reader(request: Request, body: GrantReaderIn,
                       authorization: str | None = Header(default=None)):
    """收回某人的「查数据」权限位（本公司管理员）。"""
    from . import data_reader as dr
    return _run(request, dr.revoke_data_reader, body.actor_id,
                authorization=authorization)


@router.post("/my/inbox/{item_id}/read")
def my_inbox_mark_read(item_id: str, request: Request,
                       authorization: str | None = Header(default=None)):
    """标记收件箱条目已读。只能处理发给自己的条目。"""
    from . import inbox as inbox_mod
    return _run(request, inbox_mod.mark_read, item_id, authorization=authorization)


@router.post("/my/inbox/{item_id}/done")
def my_inbox_mark_done(item_id: str, request: Request,
                       authorization: str | None = Header(default=None),
                       done_action: str | None = None):
    """标记收件箱条目已处理（可带一句处理动作简述）。"""
    from . import inbox as inbox_mod
    return _run(request, inbox_mod.mark_done, item_id, done_action,
                authorization=authorization)


@router.get("/my/identity")
def my_identity(request: Request, authorization: str | None = Header(default=None)):
    """看板顶栏显示当前身份，避免把别人的数据当自己的。"""
    return _run(request, service.my_identity, authorization=authorization)


@router.get("/projects/{project_id}")
def project_status(project_id: str, request: Request,
                   authorization: str | None = Header(default=None)):
    return _run(request, service.get_project_status, project_id, authorization=authorization)


@router.post("/knowledge/{item_id}/promote")
def promote_knowledge(item_id: str, request: Request, body: dict | None = None,
                       authorization: str | None = Header(default=None)):
    """提请把一条项目库知识升到公司库（生成公司库候选，等知识管理员确认）。

    为什么单独一个入口、而不是让人直接在公司库「新建一条」：
    直接新建会丢掉来源——事后没人说得清这条是从哪个项目、哪一版升上来的。
    """
    return _run(request, knowledge.request_promotion, item_id, (body or {}).get("note"),
                authorization=authorization)


@router.get("/projects/{project_id}/logs")
def project_logs(project_id: str, request: Request, limit: int = 20,
                 authorization: str | None = Header(default=None)):
    """项目日志（项目级时间线），按时间倒序。

    为什么要有这个 HTTP 入口：这条流水是「换人接手能看懂」的依据，
    **人和 AI 都要能看到**。只给 MCP 工具的话，AI 能读、人在网页上看不到，
    规则就只落实了一半。

    返回里带 total（这个项目一共有多少条日志），
    弹窗里要能说清「一共 N 条，现在显示最近 M 条」。
    """
    from . import project_log as _plog
    return _run(request, _plog.recent, project_id, limit, authorization=authorization)



@router.get("/projects/{project_id}/milestones")
def project_milestones(project_id: str, request: Request,
                        authorization: str | None = Header(default=None)):
    return _run(request, service.project_milestones, project_id, authorization=authorization)


@router.get("/projects/{project_id}/communication")
def project_communication(project_id: str, request: Request, limit: int = 20,
                           authorization: str | None = Header(default=None)):
    """项目沟通聚合：待答复 / 等别人答 / 待我审 / 最近进展，一页读完。

    与单任务详情同源同口径，不另造状态；看不到的项目直接 FORBIDDEN，
    不会返回空列表让人误以为「这个项目没问题」。
    """
    return _run(request, service.project_communication, project_id, limit,
                authorization=authorization)


class MilestoneIn(BaseModel):
    """新建里程碑：名字必填，排序可选（不传就排最后）。"""
    name: str
    position: int | None = None


class MilestonePatchIn(BaseModel):
    """改里程碑：name 与 position 至少给一个。"""
    name: str | None = None
    position: int | None = None


@router.post("/projects/{project_id}/milestones")
def create_milestone(project_id: str, request: Request, body: MilestoneIn,
                     authorization: str | None = Header(default=None)):
    """在项目内新建一个里程碑（工作阶段）。权限：项目负责人或管理员。"""
    return _run(request, service.create_milestone, project_id, body.name, body.position,
                authorization=authorization)


@router.patch("/milestones/{milestone_id}")
def update_milestone(milestone_id: str, request: Request, body: MilestonePatchIn,
                     authorization: str | None = Header(default=None)):
    """改名或改排序。不动归属，已有任务一条都不挪。"""
    return _run(request, service.update_milestone, milestone_id, body.name, body.position,
                authorization=authorization)


@router.delete("/milestones/{milestone_id}")
def delete_milestone(milestone_id: str, request: Request,
                     authorization: str | None = Header(default=None)):
    """删里程碑。只允许删空的——有任务先处置任务，避免历史变孤儿。"""
    return _run(request, service.delete_milestone, milestone_id,
                authorization=authorization)


@router.get("/projects/{project_id}/milestones/{milestone_id}")
def milestone_tasks(project_id: str, milestone_id: str, request: Request,
                    authorization: str | None = Header(default=None)):
    return _run(request, service.milestone_tasks, project_id, milestone_id,
                authorization=authorization)


@router.get("/drafts/{draft_id}")
def preview_draft(draft_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _run(request, service.preview_draft, draft_id, authorization=authorization)


class QuestionIn(BaseModel):
    question: str


class WithdrawIn(BaseModel):
    """撤回提问的入参：**原因必填**。

    为什么必填：一条 withdrawn 的提问，事后看到分不清是
    「问题问错了作废」还是「没人理所以撤掉」——两种含义完全不同。
    不写原因，这条记录就变成不可读。
    """
    withdraw_reason: str


class AnswerIn(BaseModel):
    answer: str


@router.post("/tasks/{task_id}/questions")
def ask(task_id: str, request: Request, body: QuestionIn,
        authorization: str | None = Header(default=None)):
    return _run(request, service.ask_question, task_id, body.question,
                authorization=authorization)


@router.get("/my/pending-questions")
def my_pending_questions(request: Request,
                         authorization: str | None = Header(default=None)):
    """待我答复的问题。

    2026-11-11 新增。此前提问只挂在任务详情里，负责人不逐条翻任务就不知道
    有人问了问题——曾有 4 个提问挂了 5~9 天没人答。
    授权口径与答复接口同一套：管理员 / 项目负责人 / 该任务审核人。
    """
    return _run(request, service.my_pending_questions, authorization=authorization)


@router.post("/questions/{question_id}/withdraw")
def withdraw(question_id: str, request: Request, body: WithdrawIn,
             authorization: str | None = Header(default=None)):
    """撤回一条**还没被答复**的提问。**必须写一句原因。**

    2026-11-11 新增（Owner 批准）。已答复的不能撤——答复是给执行者的正式依据，
    那种情形由答复人**追加一条补充**（/additional-answers）。

    2026-11-27 改：加必填的 withdraw_reason。原因：一条 withdrawn 的提问，
    事后分不清「问题问错了作废」还是「没人理所以撤掉」——对复盘是两回事。
    """
    return _run(request, service.withdraw_question, question_id, body.withdraw_reason,
                authorization=authorization)


@router.post("/questions/{question_id}/additional-answers")
def additional_answer(question_id: str, request: Request, body: AnswerIn,
                      authorization: str | None = Header(default=None)):
    """追加一条**补充答复**：原答复原样保留，补充作为独立一条留痕。

    2026-11-11 新增（Owner 批准：已答复的不更正、不覆盖，可以补充或追加另一条）。
    """
    return _run(request, service.append_task_answer, question_id, body.answer,
                authorization=authorization)


@router.post("/questions/{question_id}/answers")
def answer(question_id: str, request: Request, body: AnswerIn,
           authorization: str | None = Header(default=None)):
    return _run(request, service.answer_question, question_id, body.answer,
                authorization=authorization)


# ============================================================ 知识端点（计划 §2.1）
# 与任务接口共用 _run()：同一套事务边界与错误码映射，业务规则在 knowledge.py


class CandidateIn(BaseModel):
    space_id: str
    title: str
    body: str
    source: str
    task_id: str | None = None
    idempotency_key: str | None = None
    # 知识类别（2026-11-30）：封闭取值 decision/knowledge/capability/template。
    # 不传 = 默认「知识」。取值是否合法、这个身份有没有权写这一类，
    # 都在服务层判（这里只收参数，不做业务判定）。
    kind: str | None = None


class RestrictedIn(BaseModel):
    restricted: bool


class SpaceIn(BaseModel):
    # 取值在服务层统一判定（company / project / personal）。这里不写死 pattern，
    # 是为了让「取值不合法」也走本产品统一的错误形状（400 INVALID_ARGUMENT），
    # 而不是 FastAPI 的 422 校验体。
    space_type: str
    name: str
    project_id: str | None = None


class TemplateIn(BaseModel):
    stable_key: str
    title: str
    scenario: str
    structure: dict
    deliverable_kind: str | None = None
    scale_hint: str | None = None
    ext_version: str = ""
    platform_code: str | None = None


@router.post("/knowledge/spaces")
def create_space(request: Request, body: SpaceIn, authorization: str | None = Header(default=None)):
    """建立知识空间（公司空间 / 项目空间 / 个人空间）。

    此前只有「查空间」没有「建空间」，知识闭环整条走不通。
    - 公司空间只认本公司管理员；项目空间只认该项目负责人（owner/manager）；
    - 个人空间归当前有效真人，重复建立返回本人原空间，不绑定项目；
    - 公司、项目空间同名重复调用时返回同一个 space_id；
    - 建出来的是**空空间**：不预置任何条目正文；创建者登记为**空间负责人**，
      按既有职责可确认**其他独立身份**提交的合法候选（本人及同一代理链不可自确认），
      其他身份按各自既有授权判定；签发工具连接**不新增任何权限**。
    """
    return _run(request, knowledge.create_space, body.space_type, body.name,
                body.project_id, authorization=authorization)


@router.get("/knowledge/spaces")
def list_spaces(request: Request, authorization: str | None = Header(default=None)):
    """列出**当前身份有权访问**的知识空间（只读）。

    授权口径与 MCP 的 list_authorized_knowledge_spaces 完全同一套
    （service.list_authorized_knowledge_spaces），不另写一套。
    """
    return _run(request, service.list_authorized_knowledge_spaces,
                authorization=authorization)


@router.patch("/knowledge/spaces/{space_id}/restricted")
def set_space_restricted(space_id: str, request: Request, body: RestrictedIn,
                         authorization: str | None = Header(default=None)):
    """管理员标记/取消受限项目知识空间：企业级确认作用域不得穿透，改走显式空间/条目授权。"""
    return _run(request, knowledge.set_space_restricted, space_id, body.restricted,
                authorization=authorization)


@router.post("/knowledge/spaces/{space_id}/archive")
def archive_space(space_id: str, request: Request, body: RevokeIn,
                   authorization: str | None = Header(default=None)):
    """归档知识空间：**只读冻结**——条目、版本、来源全部保留，可恢复。

    归档后挡住的是「往这个空间里加新东西」：新建条目、同条新版、
    维护常用问法、确认新知识、签发新授权。
    读（搜索、直读、版本历史）照常；撤回/不采纳/撤回知识照常。
    """
    return _run(request, knowledge.archive_space, space_id, body.reason,
                authorization=authorization)


@router.post("/knowledge/spaces/{space_id}/restore")
def restore_space(space_id: str, request: Request,
                  authorization: str | None = Header(default=None)):
    """恢复知识空间：归档只冻结写入、从不删数据，恢复即可继续写。"""
    return _run(request, knowledge.restore_space, space_id,
                authorization=authorization)


class GrantIn(BaseModel):
    target_actor: str
    can_confirm: bool = False
    can_revoke: bool = False
    can_grant: bool = False
    space_id: str | None = None
    item_id: str | None = None
    # 2026-12-25：企业级知识确认作用域（仅管理员，仅公司知识/项目知识确认）
    scope: str | None = None


class ScopeRevokeIn(BaseModel):
    target_actor: str
    scope: str


class RevokeIn(BaseModel):
    reason: str | None = None


class NoteIn(BaseModel):
    content: str


@router.post("/knowledge/candidates")
def propose(request: Request, body: CandidateIn, authorization: str | None = Header(default=None)):
    return _run(request, knowledge.propose_candidate, body.space_id, body.title, body.body,
                body.source, body.task_id, body.idempotency_key, body.kind,
                authorization=authorization)


@router.get("/knowledge/candidates")
def list_pending_candidates(request: Request,
                            authorization: str | None = Header(default=None)):
    """列出当前身份有权确认的候选知识。

    老板的日常职责之一是确认 AI 员工提上来的经验候选。
    此前这件事在界面上完全看不到，只能由别人调接口代劳。
    """
    return _run(request, knowledge.list_pending, authorization=authorization)


class RevisionIn(BaseModel):
    body: str
    source: str
    task_id: str | None = None
    idempotency_key: str | None = None


class WithdrawIn(BaseModel):
    reason: str | None = None


class RejectIn(BaseModel):
    """非通过结论：reason 必填且要有具体缺项/补法或不予采纳理由。
    resolution: reject（默认，不予采纳/结束）或 supplement（退回补充，可原条目补正重提）。
    """
    reason: str | None = None
    resolution: str | None = None


@router.post("/knowledge/candidates/{version_id}/reject")
def reject(version_id: str, request: Request, body: RejectIn,
           authorization: str | None = Header(default=None)):
    """评审人给出不通过结论：不采纳或退回补充；理由必填，结论通知提案人并留评审记录。"""
    return _run(request, knowledge.reject_candidate, version_id, body.reason,
                body.resolution or "reject", authorization=authorization)


class ConfirmIn(BaseModel):
    """确认时可选的**结论／审核依据**。留空则记「未填写核验依据」，不生成「已核对」。"""

    reason: str | None = None


@router.post("/knowledge/candidates/{version_id}/confirm")
def confirm(version_id: str, request: Request, body: ConfirmIn | None = None,
            authorization: str | None = Header(default=None)):
    return _run(request, knowledge.confirm_candidate, version_id, None,
                (body.reason if body else None), authorization=authorization)


@router.post("/knowledge/candidates/{version_id}/withdraw")
def withdraw(version_id: str, request: Request, body: WithdrawIn,
            authorization: str | None = Header(default=None)):
    """**提出者撤回**自己还没人审的候选（不需要确认权，也不产生评审记录）。"""
    return _run(request, knowledge.withdraw_candidate, version_id, body.reason,
                authorization=authorization)


@router.get("/knowledge/scope-grants")
def list_knowledge_scope_grants(request: Request,
                                authorization: str | None = Header(default=None)):
    """管理员查看企业级知识确认作用域授权（公司知识 / 项目知识两条）。"""
    return _run(request, knowledge.list_scope_grants, authorization=authorization)


@router.post("/knowledge/scope-grants/revoke")
def revoke_knowledge_scope(request: Request, body: ScopeRevokeIn,
                           authorization: str | None = Header(default=None)):
    """管理员撤回企业级知识确认作用域；不删除历史确认记录。"""
    return _run(request, knowledge.revoke_confirm_scope, body.target_actor, body.scope,
                authorization=authorization)


@router.post("/knowledge/{item_id}/revisions")
def propose_revision(item_id: str, request: Request, body: RevisionIn,
                     authorization: str | None = Header(default=None)):
    """**同条新版提案**：给同一条已确认知识提一个新版候选，旧版在新版确认前仍然有效。"""
    return _run(request, knowledge.propose_revision, item_id, body.body, body.source,
                body.task_id, body.idempotency_key, authorization=authorization)


@router.post("/knowledge/{item_id}/revoke")
def revoke(item_id: str, request: Request, body: RevokeIn,
           authorization: str | None = Header(default=None)):
    return _run(request, knowledge.revoke_knowledge, item_id, body.reason,
                authorization=authorization)


@router.get("/knowledge/search")
def search(request: Request, q: str, kind: str | None = None, limit: int = 20,
           authorization: str | None = Header(default=None),
           space_type: str | None = None, space_id: str | None = None):
    # 检索知识。kind（2026-11-30）：按类别过滤，封闭取值 decision / knowledge /
    # capability / template。不传 = 全部类别；每条命中都带 kind。
    #
    # limit（2026-11-30）：原来写死 20 条，界面标题却叫「全部公司知识」——
    # 库里 150 条只回 20 条，看着像"就这些"。改成可调（上限 200），
    # 让界面能真的把库列出来。取多少由调用方决定，这里只把上限挡住。
    n = max(1, min(int(limit or 20), 200))
    return _run(request, knowledge.search, q, n, kind, space_type, space_id,
                authorization=authorization)


@router.get("/knowledge/{item_id}")
def read(item_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _run(request, knowledge.read_current, item_id, authorization=authorization)


@router.get("/knowledge/{item_id}/usage")
def knowledge_usage(item_id: str, request: Request,
                    authorization: str | None = Header(default=None)):
    """这条知识被哪些任务用过（反向视图）。

    空列表是有意义的答案：说明这条知识至今没被任何任务引用过 ——
    那正是「沉淀了但没复用」的直接证据，不需要靠人写一句。
    """
    return _run(request, service.task_knowledge_usage, item_id,
                authorization=authorization)


@router.get("/knowledge/{item_id}/versions")
def versions(item_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _run(request, knowledge.list_versions, item_id, authorization=authorization)


@router.get("/knowledge/{item_id}/versions/{version_no}")
def version(item_id: str, version_no: int, request: Request,
            authorization: str | None = Header(default=None)):
    return _run(request, knowledge.read_version, item_id, version_no,
                authorization=authorization)


class AliasIn(BaseModel):
    aliases: list[str]


@router.put("/knowledge/{item_id}/aliases")
def set_aliases(item_id: str, request: Request, body: AliasIn,
                authorization: str | None = Header(default=None)):
    """维护这条知识的常用问法。

    同义词是业务知识，系统不该替公司猜——什么词代表这条知识，
    由公司自己写。检索会一并匹配，员工用顺口说法也能搜到。
    """
    return _run(request, knowledge.set_aliases, item_id, body.aliases,
                authorization=authorization)


@router.post("/knowledge/grants")
def grant(request: Request, body: GrantIn, authorization: str | None = Header(default=None)):
    return _run(request, knowledge.grant_knowledge, body.target_actor, body.can_confirm,
                body.can_revoke, body.can_grant, body.space_id, body.item_id,
                scope=body.scope, authorization=authorization)


class PersonalKnowledgeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=64000)
    note_id: str | None = None
    expected_version: int | None = Field(default=None, ge=1)


class PersonalTodoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    todo_id: str | None = None
    done: bool | None = None
    expected_version: int | None = Field(default=None, ge=1)


class PersonalShareIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    space_id: str
    source: str = Field(min_length=1, max_length=4000)
    idempotency_key: str | None = None


def _private_run(request: Request, fn, *args, authorization: str | None):
    response = _run(request, fn, *args, authorization=authorization)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@router.get("/my/personal-space")
def personal_space(request: Request, q: str = "", authorization: str | None = Header(default=None)):
    return _private_run(request, personal.read_space, q, authorization=authorization)


@router.get("/my/personal-space/knowledge/{note_id}")
def personal_knowledge(note_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _private_run(request, personal.read_knowledge, note_id, authorization=authorization)


@router.post("/my/personal-space/knowledge")
def save_personal_knowledge(request: Request, body: PersonalKnowledgeIn,
                            authorization: str | None = Header(default=None)):
    return _private_run(request, personal.save_knowledge, body.title, body.content, body.note_id,
                        body.expected_version, authorization=authorization)


@router.delete("/my/personal-space/knowledge/{note_id}")
def delete_personal_knowledge(note_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _private_run(request, personal.delete_knowledge, note_id, authorization=authorization)


@router.post("/my/personal-space/todos")
def save_personal_todo(request: Request, body: PersonalTodoIn, authorization: str | None = Header(default=None)):
    return _private_run(request, personal.save_todo, body.title, body.todo_id, body.done,
                        body.expected_version, authorization=authorization)


@router.delete("/my/personal-space/todos/{todo_id}")
def remove_personal_todo(todo_id: str, request: Request, authorization: str | None = Header(default=None)):
    return _private_run(request, personal.delete_todo, todo_id, authorization=authorization)


@router.post("/my/personal-space/knowledge/{note_id}/propose")
def share_personal_knowledge(note_id: str, request: Request, body: PersonalShareIn,
                             authorization: str | None = Header(default=None)):
    return _private_run(request, personal.propose_from_personal, note_id, body.space_id, body.source,
                        body.idempotency_key, authorization=authorization)


@router.get("/private-notes")
def list_notes(request: Request, authorization: str | None = Header(default=None)):
    return _private_run(request, service.list_my_notes, authorization=authorization)


@router.post("/private-notes")
def save_note(request: Request, body: NoteIn, authorization: str | None = Header(default=None)):
    return _run(request, service.save_my_note, body.content, authorization=authorization)


# ============================================================ 凭据（接一个新 AI 员工的入口）
#
# 只走 HTTP，不进 MCP：AI 客户端不该有能力给自己或同伴签发令牌。
# 签发一律非管理员；管理员令牌只能由 `python -m cube.cli bootstrap-admin` 产生。


class CredentialIn(BaseModel):
    actor_id: str
    expires_at: str | None = None
    # 连接名称/用途（§10.9.2-7）。真人绑定的是他的某个工具，
    # 不为每个工具再造一个员工，也不写 agent_delegations。
    connection_name: str | None = None
    connection_kind: str | None = Field(default=None, pattern="^(human_tool|agent)$")


@router.post("/credentials")
def issue_credential(request: Request, body: CredentialIn,
                     authorization: str | None = Header(default=None)):
    """为某个身份签发访问令牌。明文只在此响应出现一次，之后无法取回。"""
    return _run(request, service.issue_credential, body.actor_id, body.expires_at,
                body.connection_name, body.connection_kind,
                authorization=authorization)


@router.post("/credentials/{credential_id}/revoke")
def revoke_credential(credential_id: str, request: Request,
                      authorization: str | None = Header(default=None)):
    """撤销令牌，立即生效。轮换旧令牌时用。"""
    return _run(request, service.revoke_credential, credential_id, authorization=authorization)


# ============================================================ 真人登录与账号（v1.2 §10.9.3-2）
#
# 会话明文只写 HttpOnly Cookie，不进返回 JSON、不放 localStorage/URL。
# 密码永不返显；忘记密码走管理员重置，不接短信邮件。


def _session_cookie_kwargs(request: Request) -> dict[str, Any]:
    s = request.app.state.settings
    return {
        "key": s.session_cookie,
        "httponly": True,
        "samesite": "lax",
        "secure": s.cookie_secure,
        "path": s.cookie_path,
        # host-only：不设 domain，浏览器不会把它发给子域
    }


def _err(exc: CubeError):
    status = {"UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
              "INVALID_ARGUMENT": 400, "CONFLICT": 409}.get(exc.code, 400)
    return JSONResponse({"ok": False, "error": exc.code, "message": exc.message},
                        status_code=status)


@router.post("/auth/login")
def auth_login(request: Request, body: LoginIn):
    """用户名密码登录。只设置 Cookie 并返回非敏感本人信息。"""
    settings = request.app.state.settings
    engine = request.app.state.engine
    try:
        _assert_write_origin(request)
        with transaction(engine) as conn:
            result = accounts_mod.login(
                conn, None, body.login_name, body.password,
                ttl_hours=settings.session_ttl_hours, pepper=settings.token_pepper,
            )
    except CubeError as exc:
        if exc.code == "UNAUTHORIZED":
            # 失败态记账（计数/锁定/失败审计）走**独立事务**：上面的业务事务
            # 已经因抛错回滚，不能再用它写。记账异常也不改变对外统一错误，
            # 只留一条不含账号/凭据的服务端日志，避免变成账号枚举接口。
            try:
                accounts_mod.record_login_failure(engine, body.login_name)
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "login failure accounting failed")
        return _err(exc)
    resp = JSONResponse({"ok": True, "account": result["account"],
                         "expires_at": result["expires_at"].isoformat()})
    resp.set_cookie(value=result["session_token"],
                    expires=int(settings.session_ttl_hours * 3600),
                    **_session_cookie_kwargs(request))
    return resp


@router.post("/auth/logout")
def auth_logout(request: Request):
    settings = request.app.state.settings
    engine = request.app.state.engine
    try:
        principal = _principal(request, None)
        if principal.auth_method != "browser_session":
            raise CubeError("FORBIDDEN", "只有网页会话需要退出")
        _assert_write_origin(request)
        with transaction(engine) as conn:
            result = accounts_mod.revoke_session(conn, principal, principal.session_id or "")
            auth_audit(conn, principal, "logout", principal.session_id)
    except CubeError as exc:
        return _err(exc)
    resp = JSONResponse({"ok": True, **result})
    resp.delete_cookie(key=settings.session_cookie, path=settings.cookie_path,
                       httponly=True, samesite="lax", secure=settings.cookie_secure)
    return resp


@router.get("/auth/me")
def auth_me(request: Request):
    engine = request.app.state.engine
    try:
        principal = _principal(request, None)
        with transaction(engine) as conn:
            data = accounts_mod.account_view(conn, principal.actor_id)
    except CubeError as exc:
        return _err(exc)
    return JSONResponse({
        "ok": True,
        "account": data,
        "auth_method": principal.auth_method,
        "session_id": principal.session_id,
        "credential_id": principal.credential_id,
        "connection_name": principal.connection_name,
    })


@router.post("/auth/password")
def auth_password(request: Request, body: PasswordChangeIn):
    """本人改密：先验旧密码，成功后撤销原有 Web 会话。"""
    engine = request.app.state.engine
    try:
        principal = _principal(request, None)
        if principal.auth_method != "browser_session":
            raise CubeError("FORBIDDEN", "只有网页会话能自助改密")
        _assert_write_origin(request)
        with transaction(engine) as conn:
            result = accounts_mod.change_own_password(
                conn, principal, body.old_password, body.new_password)
            auth_audit(conn, principal, "change_password", principal.actor_id)
    except CubeError as exc:
        return _err(exc)
    resp = JSONResponse({"ok": True, **result})
    resp.delete_cookie(key=request.app.state.settings.session_cookie,
                       path=request.app.state.settings.cookie_path,
                       httponly=True, samesite="lax",
                       secure=request.app.state.settings.cookie_secure)
    return resp


# ============================================================ 员工与账号管理（v1.2 §10.9.3-3/4）
#
# 只认 auth_method=browser_session 且实时 browser_admin。
# 持合法机器 Bearer 调用这些接口一律拒绝——机器管理权与浏览器管理权来源分离。


@router.get("/employees")
def list_employees(request: Request, authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.list_employees, authorization=authorization)


@router.post("/employees")
def create_employee(request: Request, body: EmployeeIn,
                    authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.create_employee, body.name, body.kind, body.capability,
                body.login_name, body.temp_password, body.browser_admin,
                authorization=authorization)


@router.get("/employees/{actor_id}")
def get_employee(actor_id: str, request: Request,
                 authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.get_employee, actor_id, authorization=authorization)


@router.patch("/employees/{actor_id}")
def patch_employee(actor_id: str, request: Request, body: EmployeePatchIn,
                   authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.update_employee, actor_id, body.name, body.capability,
                body.active, authorization=authorization)


@router.delete("/employees/{actor_id}")
def delete_employee(actor_id: str, request: Request,
                    authorization: str | None = Header(default=None)):
    """删除一个**没有业务关联**的误建员工。

    成功响应：{"ok": true, "actor_id": str, "deleted_at": iso}
    已有任务/成果/审核记录的 → HTTP 409，
    {"ok": false, "error": "CONFLICT", "message": "..."}，请改用「停用」。
    """
    return _run(request, employees_mod.delete_employee, actor_id, authorization=authorization)


@router.post("/employees/{actor_id}/password")
def reset_employee_password(actor_id: str, request: Request, body: PasswordResetIn,
                            authorization: str | None = Header(default=None)):
    """管理员重置密码。不返显、不落日志；重置即撤销该账号原有会话。"""

    def _fn(conn, principal):
        require_browser_admin(principal)
        row = conn.execute(
            text("SELECT organization_id FROM actors WHERE actor_id = :a"),
            {"a": actor_id},
        ).one_or_none()
        if row is None:
            raise CubeError("NOT_FOUND", "员工不存在")
        if row.organization_id != principal.organization_id:
            raise CubeError("FORBIDDEN", "跨数据域访问被拒绝")
        return accounts_mod.set_password(conn, principal, actor_id, body.new_password)

    return _run(request, _fn, authorization=authorization)


@router.post("/projects/{project_id}/members")
def add_project_member(project_id: str, request: Request, body: ProjectMemberIn,
                       authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.add_project_member, project_id, body.actor_id, body.role,
                authorization=authorization)


@router.post("/projects/{project_id}/members/{actor_id}/revoke")
def revoke_project_member(project_id: str, actor_id: str, request: Request,
                          authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.revoke_project_member, project_id, actor_id,
                authorization=authorization)


# ---- 定点裁决 R1/R2/R3：员工详情内的分工与接入操作 -----------------------
# 全部只认 auth_method=browser_session 且实时 browser_admin（require_browser_admin）。
# 与 /credentials 的机器 Bearer 入口权限完全分开，各自验证自己的真实授权。


class ConnectionIn(BaseModel):
    connection_name: str
    expires_at: str | None = None


class WorkstationsIn(BaseModel):
    workstation_ids: list[str]


@router.post("/employees/{actor_id}/connections")
def issue_employee_connection(actor_id: str, request: Request, body: ConnectionIn,
                              authorization: str | None = Header(default=None)):
    """网页管理员为员工签发一条工具连接。明文只在本响应出现一次。"""
    return _run(request, employees_mod.issue_connection, actor_id,
                body.connection_name, body.expires_at,
                authorization=authorization)


@router.post("/employees/{actor_id}/connections/{credential_id}/revoke")
def revoke_employee_connection(actor_id: str, credential_id: str, request: Request,
                               authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.revoke_connection, actor_id, credential_id,
                authorization=authorization)


@router.post("/my/connections")
def issue_my_connection(request: Request, body: ConnectionIn,
                        authorization: str | None = Header(default=None)):
    """**本人自助**签发一把属于自己的 AI 工具连接。

    只签给自己：请求体**没有 actor_id**，接口不接受「给别人签」。
    连接类型由本人身份决定（真人 → human_tool），`is_admin` 恒为 FALSE，
    **不增加工位、项目或管理员权限**。管理员给员工签发仍走
    `POST /v1/employees/{actor_id}/connections`。
    """
    return _run(request, employees_mod.issue_my_connection,
                body.connection_name, body.expires_at,
                authorization=authorization)


@router.get("/my/connections")
def list_my_connections(request: Request, authorization: str | None = Header(default=None)):
    """当前登录者本人的工具连接清单，逐条给真实验证状态。

    只读本人自己的连接，不读别人的，也不需要网页管理员权限。
    """
    return _run(request, employees_mod.list_my_connections, authorization=authorization)


@router.post("/my/connections/{credential_id}/revoke")
def revoke_my_connection(credential_id: str, request: Request,
                         authorization: str | None = Header(default=None)):
    """撤销当前登录者本人的一把工具连接（只能撤自己的）。"""
    return _run(request, employees_mod.revoke_my_connection, credential_id,
                authorization=authorization)


@router.post("/employees/{actor_id}/workstations")
def assign_employee_workstations(actor_id: str, request: Request, body: WorkstationsIn,
                                 authorization: str | None = Header(default=None)):
    """员工详情内分配工位（可多选 = 兼岗）。复用既有工位指派接口的判定。"""
    return _run(request, employees_mod.assign_workstations, actor_id, body.workstation_ids,
                authorization=authorization)


@router.post("/employees/{actor_id}/workstations/revoke")
def revoke_employee_workstations(actor_id: str, request: Request, body: WorkstationsIn,
                                 authorization: str | None = Header(default=None)):
    return _run(request, employees_mod.revoke_workstations, actor_id, body.workstation_ids,
                authorization=authorization)


# 账号管理接口只认浏览器管理员；单独留一个显式入口给前端做能力判断。
@router.get("/employees/admin-check")
def admin_check(request: Request):
    engine = request.app.state.engine
    try:
        principal = _principal(request, None)
        is_web_admin = principal.auth_method == "browser_session" and principal.browser_admin
    except CubeError:
        is_web_admin = False
    return JSONResponse({"ok": True, "browser_admin": is_web_admin})


# ============================================================ v1.0.7 公司首次使用初始化
#
# 「公司第一次启用」的标准动作，不新建第二套员工/工位名单：
# 数量与准备情况一律由 actors / workstations / org_leads 真实记录统计。


class SetupEmployeeIn(BaseModel):
    # 留空由业务层报 INVALID_ARGUMENT（400 + 中文提示），
    # 而不是 pydantic 的 422 —— 向导里这个编号是幂等键，缺了要说清楚为什么。
    client_key: str | None = None
    name: str
    kind: str = Field(pattern="^(human|agent)$")
    capability: str | None = None
    login_name: str | None = None
    temp_password: str | None = None
    browser_admin: bool = False
    # 明确复用**某一个已有员工**时才传。留空 = 登记一个新人（同名也照建）。
    reuse_actor_id: str | None = None


class SetupWorkstationIn(BaseModel):
    template_key: str
    name: str | None = None
    responsibility: str | None = None
    work_standard: str | None = None
    skills: list[str] | None = None
    holders: list[str] = Field(default_factory=list)


class SetupWorkstationsIn(BaseModel):
    items: list[SetupWorkstationIn] = Field(default_factory=list)


class SetupProgressIn(BaseModel):
    payload: dict | None = None
    done: bool = False


class SetupLeadIn(BaseModel):
    actor_id: str
    note: str | None = None


@router.get("/setup/state")
def setup_state(request: Request, authorization: str | None = Header(default=None)):
    """初始化向导的状态快照。

    管理员看全量（公司/员工/工位/总控/连接/缺项/下一步）；
    **普通员工只拿到自己的入职与接入部分**，看不到全员名单。
    """
    return _run(request, setup_mod.get_setup_state, authorization=authorization)


@router.put("/setup/progress/{step}")
def setup_progress(step: str, request: Request, body: SetupProgressIn,
                   authorization: str | None = Header(default=None)):
    """保存某一步进度。可刷新后续、可回头改。"""
    return _run(request, setup_mod.save_progress, step, body.payload, body.done,
                authorization=authorization)


@router.post("/setup/employees")
def setup_register_employee(request: Request, body: SetupEmployeeIn,
                             authorization: str | None = Header(default=None)):
    """登记一个员工。**同一个 client_key 只会建一次**（重复点击/超时重试安全）。

    同名的人**不是同一个人**：不同操作编号 = 不同的人，各有唯一 actor_id。
    要复用已有的某个员工，必须显式传 `reuse_actor_id` 选定他。
    """
    return _run(request, setup_mod.register_employee, body.client_key, body.name, body.kind,
                body.capability, body.login_name, body.temp_password, body.browser_admin,
                body.reuse_actor_id,
                authorization=authorization)


@router.post("/setup/workstations")
def setup_apply_workstations(request: Request, body: SetupWorkstationsIn,
                              authorization: str | None = Header(default=None)):
    """确认采用的工位模板并落库。**同一个 template_key 只会建一次**。

    2026-11-27 改：`items` 为空时**默认建齐全部标准工位**。
    原先 items 默认空数组，调用方不传就一条都不建——现役的「知识管理员」
    就是这么漏掉的（代码里有模板，库里没建出来）。
    这不是给接口加行为，是把「标准工位」从「调用方记得传」变成「初始化就该有」。
    传了 items 时仍按传的建，语义不变。
    """
    items = [i.model_dump() for i in body.items]
    if not items:
        return _run(request, setup_mod.ensure_standard_workstations,
                    authorization=authorization)
    return _run(request, setup_mod.apply_workstation_templates, items,
                authorization=authorization)


@router.put("/setup/lead")
def setup_set_lead(request: Request, body: SetupLeadIn,
                   authorization: str | None = Header(default=None)):
    """指定当前总控。唯一当前；换人时旧记录撤销保留，历史不丢。"""
    return _run(request, setup_mod.set_lead, body.actor_id, body.note,
                authorization=authorization)

# ============================================================ v1.3 §10.12.6 N1—N3 新增端点
# 保留既有端点/工具；新写操作统一 query idempotency_key；同一业务函数、同一事务。


class ReviewerIn(BaseModel):
    reviewer_actor_id: str
    expected_version: int
    # 幂等编号原来根本没往下传：HTTP 侧「响应丢了用原编号重试」会真的改派第二次。
    idempotency_key: str | None = None


class PlanReviewIn(BaseModel):
    expected_version: int
    expected_hash: str
    decision: str = Field(pattern="^(accept|reject)$")
    reason: str | None = None
    idempotency_key: str | None = None
    # 2026-12-25：对风险任务逐项留下前置/必需输入核对依据
    task_basis: list[dict[str, Any]] | None = None


class ReviewQueryIn(BaseModel):
    source_type: str = Field(pattern="^(project_draft|task_change)$")


class ChangeIn(BaseModel):
    reason: str
    reviewer_actor_id: str | None = None
    # B 组：`changes` 语义与返回字段原样保留；`new_tasks` 与它并列。
    # 两者至少给一项（服务端判定），纯新增时 changes 可以不给。
    changes: list[dict[str, Any]] | None = None
    new_tasks: list[dict[str, Any]] | None = None
    # P1-1 §28：项目级变更（目前只有 expected_end_date，调整预计结束日期）。
    # 传了就是重大变更，服务端自动判定并强制老板重新授权。
    project_patch: dict[str, Any] | None = None


class ChangePatchIn(BaseModel):
    expected_version: int
    reason: str | None = None
    reviewer_actor_id: str | None = None
    # 不传＝保留原组；显式空数组＝清空该组（两组都空则服务端拒绝）。
    changes: list[dict[str, Any]] | None = None
    new_tasks: list[dict[str, Any]] | None = None
    # 不传＝保留；显式空对象＝清空项目级变更。
    project_patch: dict[str, Any] | None = None
    idempotency_key: str | None = None


class ChangeApplyIn(BaseModel):
    expected_version: int
    idempotency_key: str | None = None


class ChangeReviewIn(BaseModel):
    expected_version: int
    expected_hash: str
    decision: str = Field(pattern="^(accept|reject)$")
    reason: str | None = None
    idempotency_key: str | None = None
    task_basis: list[dict[str, Any]] | None = None


class VoidIn(BaseModel):
    """作废草案的入参。原因必填，版本必填。"""
    reason: str
    expected_version: int
    idempotency_key: str | None = None


class ArchiveIn(BaseModel):
    """归档项目的入参。原因必填。"""
    reason: str
    idempotency_key: str | None = None


class RestoreIn(BaseModel):
    """恢复项目的入参。原因可选（写进审计）。"""
    reason: str | None = None
    idempotency_key: str | None = None


@router.post("/drafts/{draft_id}/reviewer")
def set_draft_reviewer(draft_id: str, request: Request, body: ReviewerIn,
                        authorization: str | None = Header(default=None)):
    return _run(request, planning_mod.set_draft_reviewer, draft_id,
                body.reviewer_actor_id, body.expected_version,
                idempotency_key=body.idempotency_key, authorization=authorization)


@router.post("/drafts/{draft_id}/reviews")
def review_draft(draft_id: str, request: Request, body: PlanReviewIn,
                 authorization: str | None = Header(default=None)):
    return _run(request, planning_mod.review_plan, "project_draft", draft_id,
                body.expected_version, body.expected_hash, body.decision, body.reason,
                idempotency_key=body.idempotency_key,
                task_basis=body.task_basis, authorization=authorization)


@router.get("/drafts/{draft_id}/reviews")
def list_draft_reviews(draft_id: str, request: Request,
                       authorization: str | None = Header(default=None)):
    return _run(request, planning_mod.list_plan_reviews, "project_draft", draft_id,
                authorization=authorization)


@router.get("/changes/{change_id}/reviews")
def list_change_reviews(change_id: str, request: Request,
                         authorization: str | None = Header(default=None)):
    """读变更草案的**审核依据**：current.version / current.content_hash 就是
    POST /v1/changes/{id}/reviews 要带的 expected_version / expected_hash。

    原来只有草案有这条读路由（GET /v1/drafts/{id}/reviews），变更没有：
    HTTP 侧只能靠 GET /v1/changes/{id} 里混着的一堆字段去凑，
    而 MCP 的 list_plan_reviews 对两类对象都有 —— 补齐这处不对称。
    """
    return _run(request, planning_mod.list_plan_reviews, "task_change", change_id,
                authorization=authorization)


@router.post("/projects/{project_id}/changes")
def create_change(project_id: str, request: Request, body: ChangeIn,
                  idempotency_key: str | None = None,
                  authorization: str | None = Header(default=None)):
    return _run(request, changes_mod.create_project_change, project_id, body.reason,
                body.reviewer_actor_id, body.changes,
                idempotency_key=idempotency_key, authorization=authorization,
                new_tasks=body.new_tasks, project_patch=body.project_patch)


@router.get("/changes/{change_id}")
def get_change(change_id: str, request: Request,
               authorization: str | None = Header(default=None)):
    return _run(request, changes_mod.get_project_change, change_id,
                authorization=authorization)


@router.patch("/changes/{change_id}")
def patch_change(change_id: str, request: Request, body: ChangePatchIn,
                 authorization: str | None = Header(default=None)):
    return _run(request, changes_mod.edit_project_change, change_id, body.expected_version,
                body.reason, body.reviewer_actor_id, body.changes,
                idempotency_key=body.idempotency_key, authorization=authorization,
                new_tasks=body.new_tasks, project_patch=body.project_patch)


@router.post("/changes/{change_id}/reviews")
def review_change(change_id: str, request: Request, body: ChangeReviewIn,
                  authorization: str | None = Header(default=None)):
    return _run(request, planning_mod.review_plan, "task_change", change_id,
                body.expected_version, body.expected_hash, body.decision, body.reason,
                idempotency_key=body.idempotency_key,
                task_basis=body.task_basis, authorization=authorization)


@router.post("/changes/{change_id}/reauthorize")
def reauthorize_change(change_id: str, request: Request, expected_version: int,
                       authorization: str | None = Header(default=None)):
    """老板对改变已授权目标／人员分工／资源投入／预计结束日期的变更重新授权。

    与独立审核互相独立：审核通过不能代替，重授权也不能代替审核，应用时两者都要有。
    只有项目授权方（老板）或本公司管理员能做；绑定当前版本，改稿后旧授权失效。
    """
    return _run(request, changes_mod.reauthorize_project_change, change_id,
                expected_version, authorization=authorization)


@router.post("/changes/{change_id}/apply")
def apply_change(change_id: str, request: Request, body: ChangeApplyIn,
                 authorization: str | None = Header(default=None)):
    return _run(request, changes_mod.apply_project_change, change_id, body.expected_version,
                idempotency_key=body.idempotency_key, authorization=authorization)


# ============================================================ v1.2.8 §10.17.1 A 组
# 作废草案、归档／恢复项目。与 MCP 四个新工具**共用 service.py 同一业务实现**，
# 不出现「只有网页能用、AI 没有入口」的分叉。


@router.post("/drafts/{draft_id}/void")
def void_draft(draft_id: str, request: Request, body: VoidIn,
               authorization: str | None = Header(default=None)):
    """作废项目计划草案。

    作废**不是**退回：退回是让作者改；作废是这条草案不再走发布流程。
    正文、旧版本、审核历史与审计全部保留，按原权限仍可读。
    作废后不得再指定审核人、审核、发布。
    """
    return _run(request, service.void_draft, draft_id, body.expected_version, body.reason,
                idempotency_key=body.idempotency_key, authorization=authorization)


@router.post("/changes/{change_id}/void")
def void_change(change_id: str, request: Request, body: VoidIn,
                authorization: str | None = Header(default=None)):
    """作废尚未应用的任务要求变更草案。

    作废后这份变更不再出现在待审队列，也不能再编辑／应用；
    原内容与审核历史按原权限仍可读。
    """
    return _run(request, service.void_project_change, change_id, body.expected_version,
                body.reason, idempotency_key=body.idempotency_key, authorization=authorization)


@router.post("/projects/{project_id}/archive")
def archive_project(project_id: str, request: Request, body: ArchiveIn,
                    authorization: str | None = Header(default=None)):
    """归档项目：**挡写不挡读**。

    前置条件：全部任务已验收或已取消，且没有待生效的变更草案（空项目允许）。
    归档不取消任务、不删原件／成员／知识。归档后所有写操作被拒，
    拒绝码是 INVALID_TRANSITION（「项目已归档」），不是 403。
    """
    return _run(request, service.archive_project, project_id, body.reason,
                idempotency_key=body.idempotency_key, authorization=authorization)


@router.post("/projects/{project_id}/restore")
def restore_project(project_id: str, request: Request, body: RestoreIn,
                    authorization: str | None = Header(default=None)):
    """恢复项目：只打开写入口。

    不复活已取消任务、不撤销连接、不恢复旧执行权。
    """
    return _run(request, service.restore_project, project_id, body.reason,
                idempotency_key=body.idempotency_key, authorization=authorization)


@router.get("/receipts/{idempotency_key}")
def get_receipt(idempotency_key: str, request: Request, action: str,
                authorization: str | None = Header(default=None)):
    """N3：超时先查这里，再按**原编号**接着干。查询本身不重做任何写动作。"""
    return _run(request, receipts_mod.get_my_operation_receipt, idempotency_key, action,
                authorization=authorization)


class ReviewClaimIn(BaseModel):
    review_type: str
    subject_id: str
    subject_version: int | None = None
    idempotency_key: str | None = None


@router.get("/review-work")
def list_review_work(request: Request, scope: str = "mine", state: str | None = None,
                     project_id: str | None = None, limit: int = 100,
                     authorization: str | None = Header(default=None)):
    """统一评审承接查询（成果/计划/变更/知识候选）：待领取/评审中/已作结、真实承接人、时间与版本。"""
    from . import review_work as _rw
    return _run(request, _rw.list_review_work, scope, state, project_id, limit,
                authorization=authorization)


@router.post("/review-work/claim")
def claim_review(request: Request, body: ReviewClaimIn,
                 authorization: str | None = Header(default=None)):
    """显式领取评审（幂等、并发唯一、审计）；只读/已读不触发领取。"""
    from . import review_work as _rw
    return _run(request, _rw.claim_review, body.review_type, body.subject_id,
                body.subject_version, body.idempotency_key, authorization=authorization)


@router.get("/review-work/{review_type}/{subject_id}")
def get_review_state(review_type: str, subject_id: str, request: Request,
                     authorization: str | None = Header(default=None)):
    from . import review_work as _rw
    return _run(request, _rw.review_state, review_type, subject_id, authorization=authorization)


@router.get("/my/review-queue")
def my_review_queue(request: Request, authorization: str | None = Header(default=None)):
    """待我审核的计划与变更聚合；不要求猜 draft_id / change_id。"""

    def _fn(conn, principal):
        from . import planning as _p

        return _p.my_pending_reviews(conn, principal)

    return _run(request, _fn, authorization=authorization)


# ============================================================ v1.1.0 人类指引与 AI 工作指南


@router.get("/help/guide")
def help_guide(request: Request, authorization: str | None = Header(default=None)):
    """按**当前身份**返回该看的那一段指引。

    成功响应：{"ok": true, "version": str, "audience": "human"|"ai", "content": str}
    - AI 身份 → audience="ai"（AI 工作指南）
    - 真人 → audience="human"；管理员与普通员工拿到不同的正文，
      普通员工看不到公司配置与签发连接这类越权入口。

    guide_version / product_version 是**两个版本对象**（指南自己的版本 vs 产品版本），
    写清免得把「指南 1.1.3 / 产品 1.1.0」当成不一致。旧字段 version 保留不变。
    """
    def _fn(conn, principal):
        audience, content = guides_mod.guide_for(principal.kind, is_org_admin(principal))
        roles: list[dict] = []
        if audience == "ai":
            # P2：AI 身份拿到「通用规则 + 本人工位的角色 SOP」同一份正文，
            # 与 MCP read_work_guide 同源；真人段不追加角色 SOP。
            roles, extra = guides_mod.role_sops_for(conn, principal)
            content = content + extra
        return {"version": guides_mod.GUIDE_VERSION, "audience": audience, "content": content,
                "guide_version": guides_mod.GUIDE_VERSION,
                "product_version": guides_mod.PRODUCT_VERSION,
                "roles": roles}

    return _run(request, _fn, authorization=authorization)

# ============================================================ 模板（v1.3.x）
#
# 四个入口对应第二步四件事：列清单 / 提交 / 确认 / 停用。
# 套用不在这里（那是第三步，改的是草案）。


@router.get("/templates")
def list_templates(request: Request, authorization: str | None = Header(default=None),
                   include_unconfirmed: bool = False,
                   include_disabled: bool = False):
    """列出本公司模板。**一个模板一行**（按 stable_key 归并，显示当前有效那一版）。

    默认**只有已确认的**（AI 起草时看的清单就是这一份，口径不变）。

    网页看板用它，多传两个开关：
      · include_unconfirmed=true —— 管理员看得到「待确认」的（待审稿）；
      · include_disabled=true    —— 管理员看得到「已停用」的。

    **停用默认不显示**：停用 = 不再用来干活，留在库里只为回答
    「当初某某项目套的是哪一版」。混进可用清单，人分不清哪个能用。

    两个开关都不扩大权限：非管理员传了也只拿到已确认的。
    """
    return _run(request, templates.list_available_templates,
                include_unconfirmed=include_unconfirmed,
                include_disabled=include_disabled,
                authorization=authorization)


@router.get("/templates/{template_id}")
def template_detail(request: Request, template_id: str,
                    authorization: str | None = Header(default=None)):
    """一条模板的完整内容（阶段、任务、每条任务的要求/验收/检查项）。

    给网页看板用：模板机制上线后，人打开网页要能看见模板长什么样。
    可见范围：已确认的全体成员可读；候选与停用的只有管理员可读。
    """
    return _run(request, templates.get_template_detail, template_id,
                authorization=authorization)


@router.post("/templates")
def submit_template(request: Request, body: TemplateIn,
                    authorization: str | None = Header(default=None)):
    """提交一条模板候选。校验不过整批拒绝，不落地。

    五件事一次全查：结构能解析成任务、能力键本地都能找到、
    检查项都带 details、依赖不成环、scenario 至少 20 字。
    """
    return _run(request, templates.submit_template,
                stable_key=body.stable_key, title=body.title, scenario=body.scenario,
                structure=body.structure, deliverable_kind=body.deliverable_kind,
                scale_hint=body.scale_hint, ext_version=body.ext_version,
                platform_code=body.platform_code, authorization=authorization)


@router.post("/templates/{template_id}/confirm")
def confirm_template(request: Request, template_id: str,
                     from_platform: bool = False,
                     authorization: str | None = Header(default=None)):
    """确认一条模板，确认即从骨架建引用关系并核对一致。

    from_platform=true 表示平台兑换来的（管理员写入即生效）；
    否则是公司自建（必须独立评审，不能自己确认自己的）。
    """
    return _run(request, templates.confirm_template, template_id,
                from_platform=from_platform, authorization=authorization)


@router.post("/templates/{template_id}/disable")
def disable_template(request: Request, template_id: str,
                     authorization: str | None = Header(default=None)):
    """停用一条模板。不物理删除，只置 disabled。"""
    return _run(request, templates.disable_template, template_id,
                authorization=authorization)
