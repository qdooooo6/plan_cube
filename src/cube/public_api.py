"""F08/S3｜公开注册与受控运营接口（独立 Router）。

公开端点**不调用 _run/_principal**：它们在 _run 内会要求会话，未登录必然 401。
这里显式只做 Origin 校验（复用 api._assert_write_origin 的同一事实口径）+ 事务，
与 /v1/auth/login 同一模式；运营端点仍走 _run 要求 browser_session 管理员。
"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import accounts as accounts_mod, selfregister as sr
from .auth import CubeError, require_browser_admin, require_org_admin
from .store import transaction

router = APIRouter(prefix="/v1")


class RegisterIn(BaseModel):
    org_name: str
    admin_name: str
    email: str
    channel_code: str | None = None


class VerifyIn(BaseModel):
    application_id: str
    code: str


class ClaimIn(BaseModel):
    application_id: str
    claim_token: str
    login_name: str
    new_password: str


class ChannelIn(BaseModel):
    code: str
    label: str


class AllocateIn(BaseModel):
    # 真实实例的健康证据：由有权运维执行 post_install_check.sh 后提供；
    # 合成路径不需要也不接受伪造证据。
    health_evidence: str | None = None


def _err(exc: CubeError) -> JSONResponse:
    status = {'UNAUTHORIZED': 401, 'FORBIDDEN': 403, 'NOT_FOUND': 404,
              'INVALID_ARGUMENT': 400, 'CONFLICT': 409, 'TOO_MANY_REQUESTS': 429,
              'NOT_IMPLEMENTED': 501, 'INVALID_TRANSITION': 409,
              'PROVISION_FAILED': 502}.get(exc.code, 400)
    return JSONResponse({'ok': False, 'error': exc.code, 'message': exc.message},
                        status_code=status)


def _public_settings(request: Request):
    from .api import _assert_write_origin
    s = request.app.state.settings
    _assert_write_origin(request)   # fail-closed：未配 Origin 一律拒绝
    return s


def _test_mode() -> bool:
    return os.environ.get('CUBE_SELFREG_TEST_MODE', '').strip().lower() in ('1', 'true', 'yes')


def _trusted_client_key(request: Request) -> str:
    """限流来源键：只取 ASGI 层可信对端的 IP，**不计 TCP 临时端口**
    （源端口每次连接都变，算进去会让同一个人换端口绕过限流）。
    不读客户端可伪造的 Forwarded/X-Forwarded-For。

    反代限制（如实）：若部署在反代后、代理未把真实用户 IP 规范化写入
    scope['client']，这里拿到的是代理 IP，多个真实用户会共用同一来源键
    → 限流偏严；此时不能声称已完成公网防刷，需由可信代理层正确传递
    真实来源并另行评估。本函数只保证「同一可信 IP 的不同临时端口同键」。"""
    import hashlib
    client = request.scope.get('client') or ()
    # 只取 IP；端口（client[1]）刻意丢弃。空/异常时统一 'unknown'，失败关闭到同一桶。
    peer_ip = str(client[0]).strip() if len(client) >= 1 and client[0] else 'unknown'
    return hashlib.sha256(peer_ip.encode('utf-8')).hexdigest()[:32]


@router.post('/public/register')
def public_register(request: Request, body: RegisterIn):
    """公开注册：只建申请记录，不开通资源、不返回凭据。"""
    try:
        s = _public_settings(request)
        trial_domain = getattr(s, 'trial_domain', 'trial.example.internal')
        with transaction(request.app.state.engine) as conn:
            result = sr.submit_application(conn, s.token_pepper,
                                           org_name=body.org_name, admin_name=body.admin_name,
                                           email=body.email, channel_code=body.channel_code,
                                           trial_domain=trial_domain,
                                           client_key=_trusted_client_key(request))
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


@router.post('/public/verify/start')
def public_verify_start(request: Request, body: dict):
    """仅 R2 合成环境：生成一次性验证码（返回明文仅供测试）。"""
    try:
        s = _public_settings(request)
        with transaction(request.app.state.engine) as conn:
            result = sr.start_verification(conn, body.get('application_id', ''),
                                           s.token_pepper, test_mode=_test_mode())
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


@router.post('/public/verify/confirm')
def public_verify_confirm(request: Request, body: VerifyIn):
    try:
        s = _public_settings(request)
        with transaction(request.app.state.engine) as conn:
            result = sr.verify_application(conn, body.application_id, body.code, s.token_pepper)
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


@router.post('/public/claim')
def public_claim(request: Request, body: ClaimIn):
    """一次性首登凭据换管理员账号；密码 Argon2id，强制改密。"""
    try:
        s = _public_settings(request)
        with transaction(request.app.state.engine) as conn:
            result = sr.set_admin_password(conn, body.application_id, body.claim_token,
                                           s.token_pepper, login_name=body.login_name,
                                           password=body.new_password)
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


# ---- 有权运营端点：与网页管理权同口径（require_browser_admin） ----

def _admin_request(request: Request, authorization: str | None):
    """沿用 api._principal 与 _assert_write_origin 的同一权限事实。"""
    from .api import _principal, _assert_write_origin
    s = request.app.state.settings
    principal = _principal(request, authorization)
    _assert_write_origin(request)
    # 与 api._run 同口径：未改初始密码不得执行特权运营操作。
    if getattr(principal, 'must_change_pw', False):
        raise CubeError('FORBIDDEN', '请先修改初始密码，再执行运营操作')
    require_browser_admin(principal)
    return principal


@router.post('/public/channels')
def create_channel(request: Request, body: ChannelIn,
                   authorization: str | None = Header(default=None)):
    try:
        principal = _admin_request(request, authorization)
        with transaction(request.app.state.engine) as conn:
            result = sr.create_channel(conn, body.code, body.label, principal.actor_id)
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


@router.post('/public/channels/{code}/disable')
def disable_channel(code: str, request: Request,
                    authorization: str | None = Header(default=None)):
    try:
        _admin_request(request, authorization)
        with transaction(request.app.state.engine) as conn:
            result = sr.disable_channel(conn, code)
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


# ============================================================ 本文件里自行开事务的几处
# 2026-11-27 逐个看过，不统一收口（收口要重设计自注册流程，风险大于收益）。
# 各处的判定：
#
#   本文件第 187 / 215 行 —— 只读查询（渠道统计、查申请是否存在）。
#      用 engine.connect() 是对的：只读不需要事务。
#   第 232 行 —— transaction(engine)：主业务事务，统一入口。
#   第 254 行 —— engine.begin()：**失败补偿必须另开连接**。
#      业务事务已回滚，不另开一个连接就写不进 FAILED 状态，
#      运维永远查不到这条申请为什么失败。这处不是绕开事务，是事务回滚后必须的落库。
#   第 228 行 —— engine.begin()：**已知边界**。
#      _seed 在正式分配前先建 organization 行并单独提交；
#      若后续主事务失败回滚，这一行已经提交，会留下没有应用的孤儿组织。
#      为什么不改：改它要重设计整个自注册安装的补偿流程，
#      而现状有失败落库（第 254 行）可对账；
#      孤儿组织行不影响任何业务（没有成员、没有项目）。
#      若将来要收拾：按 selfreg_applications.status='failed' 反查孤儿组织，人工清理。
#
# 以后要动这块，先读这段，别以为没人想过。


@router.get('/public/channels/stats')
def channel_stats(request: Request, authorization: str | None = Header(default=None)):
    try:
        _admin_request(request, authorization)
        with request.app.state.engine.connect() as conn:
            result = sr.channel_stats(conn)
        return JSONResponse({'ok': True, 'channels': result})
    except CubeError as exc:
        return _err(exc)


@router.post('/public/applications/{application_id}/allocate')
def allocate_application(application_id: str, request: Request,
                         body: AllocateIn | None = None,
                         authorization: str | None = Header(default=None)):
    """G1-4：受控开通编排。R2 默认合成适配器；只有显式 R3 授权开关 +
    合法隔离资源时才可构造真实安装适配器（复用既有 install_instance.sh）。"""
    try:
        principal = _admin_request(request, authorization)
        s = request.app.state.settings
        cfg = getattr(s, 'selfreg', None) or {}
        health_evidence = (body.health_evidence if body else None) or None
        adapter = sr.SyntheticInstallAdapter()
        if cfg.get('real_install_enabled'):
            # R3：真实安装需 Owner 具体授权；基础设施参数来自 cfg，
            # 但每企业的身份由申请 slug 派生（工厂），杜绝固定配置串用。
            required = ('installer','postcheck','install_root','db_pass')
            missing = [k for k in required if not cfg.get(k)]
            if missing:
                raise sr.CubeError('FORBIDDEN',
                    f'R3 真实安装授权参数缺失：{missing}；拒绝以合成态冒充真实 ready')
            from sqlalchemy import text as _text2
            with request.app.state.engine.connect() as _c:
                _row = _c.execute(_text2(
                    'SELECT slug FROM selfreg_applications WHERE application_id=:id'),
                    {'id': application_id}).one_or_none()
            if _row is None:
                raise sr.CubeError('NOT_FOUND', '申请不存在')
            adapter = sr.RealInstallAdapter.for_application(
                base_cfg=cfg, slug=_row.slug, app_id=application_id,
                state_file=cfg.get('state_file', '/tmp/f08-selfreg-state.json'),
                trial_domain=cfg.get('trial_domain', 'trial.example.internal'))
        from sqlalchemy import text as _text
        from .auth import new_id as _new_id
        def _seed(org_id: str, slug: str) -> None:
            with request.app.state.engine.begin() as c:
                c.execute(_text('INSERT INTO organizations (organization_id,name) '
                                'VALUES (:o,:n) ON CONFLICT DO NOTHING'),
                          {'o': org_id, 'n': slug})
        with transaction(request.app.state.engine) as conn:
            result = sr.allocate_application(conn, application_id, s.token_pepper,
                                             install_adapter=adapter,
                                             trial_domain=cfg.get('trial_domain', 'trial.example.internal'),
                                             trial_database_url=cfg.get('database_url', s.database_url),
                                             evidence_root=cfg.get('evidence_root', s.evidence_root),
                                             install_root=cfg.get('install_root', '/tmp/f08-selfreg-installs'),
                                             state_file=cfg.get('state_file', '/tmp/f08-selfreg-state.json'),
                                             web_base=int(cfg.get('web_base', 19000)),
                                             mcp_base=int(cfg.get('mcp_base', 19100)),
                                             db_port=int(cfg.get('db_port', 5432)),
                                             org_row_inserter=_seed,
                                             health_evidence=health_evidence)
        return JSONResponse({'ok': True, 'slug': result.slug, 'host': result.host,
                             'status': result.status, 'activated_at': result.activated_at,
                             'synthetic': result.synthetic})
    except sr.ProvisionFailed as exc:
        # 业务事务已回滚：用新连接单独落 FAILED + 资源清单，供定点对账/补偿。
        # 不盲删任何 DB/目录/unit；只记录本申请实际创建的资源。
        import json as _json
        from sqlalchemy import text as _text
        try:
            with request.app.state.engine.begin() as _c:
                _c.execute(_text(
                    'UPDATE selfreg_applications SET status=:st, failure_reason=:f, '
                    'install_resources=CAST(:r AS jsonb), updated_at=now() WHERE application_id=:id'),
                    {'st': sr.STATUS_FAILED, 'f': exc.reason[:800],
                     'r': _json.dumps(exc.resources, ensure_ascii=False),
                     'id': application_id})
        except Exception:
            import logging
            logging.getLogger(__name__).exception('persist selfreg failure receipt failed')
        return _err(exc)
    except CubeError as exc:
        return _err(exc)


@router.post('/public/claim/issue')
def issue_claim(request: Request, body: dict,
                authorization: str | None = Header(default=None)):
    """运营侧触发管理员首登凭据领取（仅 R2 合成）。"""
    try:
        _admin_request(request, authorization)
        s = request.app.state.settings
        with transaction(request.app.state.engine) as conn:
            result = sr.issue_admin_claim(conn, body.get('application_id', ''),
                                          s.token_pepper, test_mode=_test_mode())
        return JSONResponse({'ok': True, **result})
    except CubeError as exc:
        return _err(exc)


# ======================================================== 业务配置（2026-11-26）
# 数据驱动的配置：前端读一个公开接口拿品牌项，后台写接口只给管理员。
# 为什么放在 public_api：公开读必须不登录也能调，而 _run 里会强制要会话。

@router.get("/public/brand")
def public_brand(request: Request):
    """前端启动时读一次：返回**当前这家企业**的品牌与展示项。

    不需要登录。返回里**只有**白名单的品牌键，不返回整张配置表。

    **企业怎么识别**（2026-11-27 修多租户隔离时补；2026-11-28 再补一条）：
    1. 已登录会话 → 该账号所属企业（最准）；
    2. **本实例自己的企业**（`.env` 的 `CUBE_ORG_ID`）→ 见下面为什么放第二位；
    3. 未登录 → 用请求 Host 去 organization_domains / selfreg_applications.host 找；
    4. 都识别不出 → 库里只有一家企业就用它；**不止一家时不猜**，
       返回兜底默认值并记日志。

    第 4 步刻意不随便挑一个：猜错等于把 A 企业的品牌显示给 B 企业的访客，
    比显示一份中性的默认值更糟。

    **为什么加第 2 步（2026-11-28 实测发现）**：
      organization_domains 表是**部署时手工登记**的——迁移只建表，
      整个产品代码里**没有任何地方往里写**，安装脚本也不写。
      结果：一台机器上装了多家企业（自用版 org-owner + org-pwtest，
      大服务器 10 家），但域名没登记 → Host 查不到 → 识别不出企业 →
      公开配置接口回落默认值，**这台机器自己的品牌名/主题/文案全部读不出来**。
      而 `.env` 的 `CUBE_ORG_ID` 正是"这台实例属于哪家企业"的**权威事实**
      （安装脚本写的，自注册流程也写）。它比 Host 查表更准：Host 可能没配、
      可能被别人共用；`.env` 是这台机器自己的配置。
    """
    from sqlalchemy import text as _t

    from . import config_store
    from .auth import CubeError

    engine = request.app.state.engine
    org_id = None
    # 企业到底是**怎么**被认出来的。返回给前端，让「命中」与「兜底」外部可区分。
    # 为什么必须有这个字段（2026-11-29 实测）：兜底默认值与 org-owner 的真实值
    # 恰好相同（都是「计划魔方社区版」/#17202E），只比品牌值的话，从外部完全看不出
    # 走的是「识别成功」还是「识别失败退回兜底」—— 一个不可判的接口，
    # 等于无法证明隔离生效。
    resolved_from = "fallback"

    # ① 已登录：从会话拿
    try:
        from .api import _principal
        pr = _principal(request, None)
        org_id = pr.organization_id
        resolved_from = "session"
    except CubeError:
        org_id = None
    except Exception:
        org_id = None

    # ② 本实例自己的企业（.env 的 CUBE_ORG_ID）。
    #    放在 Host 查表前面：它是这台机器的事实，不依赖域名有没有登记。
    #    但在 ① 之后 —— 已登录时以会话为准（同一台机器可能有多个账号）。
    if not org_id:
        _own = (os.environ.get("CUBE_ORG_ID") or "").strip()
        if _own:
            try:
                with transaction(engine) as _c2:
                    _ok = _c2.execute(_t(
                        "SELECT 1 FROM organizations WHERE organization_id = :o LIMIT 1"),
                        {"o": _own}).scalar()
                if _ok:
                    org_id = _own
                    resolved_from = "instance"
            except Exception:
                pass

    with transaction(engine) as conn:
        # ③ 未登录：按 Host 找。**两道来源都查**，因为：
        #    - organization_domains 是部署时登记的正式域名（现役走这条）
        #    - selfreg_applications 是自注册时自动写的域名绑定（兼容将来自注册的企业）
        if not org_id:
            host = (request.headers.get("host") or "").strip().lower()
            if host:
                # ③a 正式域名表
                row = conn.execute(_t(
                    "SELECT organization_id FROM organization_domains "
                    "WHERE lower(host) = :h LIMIT 1"), {"h": host}).one_or_none()
                if row is not None:
                    org_id = row.organization_id
                    resolved_from = "domain"
            if not org_id and host:
                # ③b 自注册表（兼容）
                row = conn.execute(_t(
                    "SELECT org_id FROM selfreg_applications "
                    "WHERE lower(host) = :h AND org_id IS NOT NULL LIMIT 1"),
                    {"h": host}).one_or_none()
                if row is not None:
                    org_id = row.org_id
                    resolved_from = "selfreg"

        # ④ 还是识别不出：只有一家企业才用它
        if not org_id:
            orgs = conn.execute(_t(
                "SELECT organization_id FROM organizations LIMIT 2")).all()
            if len(orgs) == 1:
                org_id = orgs[0].organization_id
                resolved_from = "sole_org"
            else:
                # 多企业且识别不出：不猜，返回兜底并留日志
                import logging
                logging.getLogger(__name__).warning(
                    "公开品牌接口无法识别企业（host=%r，库里有 %d 家企业），"
                    "本次返回兜底默认值",
                    request.headers.get("host"), len(orgs))

        data = config_store.brand_for_public(conn, org_id) if org_id else {
            k: config_store.FALLBACK[k] for k in config_store.BRAND_KEYS
        }

    return JSONResponse({"ok": True, "resolved_from": resolved_from, **data})


class SettingIn(BaseModel):
    value: str


@router.get("/settings")
def list_settings(request: Request, authorization: str | None = Header(default=None)):
    """管理侧读：全部业务配置的键、值、来源（配置表 / 代码兜底）。

    只有本公司管理员能调。普通成员被拒。
    """
    def _fn(conn, principal):
        # 按卡片要求沿用 require_org_admin：本公司管理员（网页管理员会话或机器管理员）都可读
        require_org_admin(principal, "读业务配置")
        from . import config_store

        return config_store.read_all_with_source(conn, principal)

    return _run_settings(request, _fn, authorization=authorization)


@router.put("/settings/{setting_key}")
def update_setting(setting_key: str, request: Request, body: SettingIn,
                   authorization: str | None = Header(default=None)):
    """管理侧改一个配置项。不认识的键拒写、超范围数值拒写。

    改完最多 30 秒生效（短缓存）；颜色与字体要刷新页面才看得到。
    """
    def _fn(conn, principal):
        require_org_admin(principal, "改业务配置")
        from . import config_store

        return config_store.write(conn, principal, setting_key, body.value)

    return _run_settings(request, _fn, authorization=authorization)


def _run_settings(request: Request, fn, *, authorization: str | None):
    """与 api._run 同构的薄包装：这里不引 api._run 是为了避免循环导入。"""
    from .api import _principal, _assert_write_origin

    engine = request.app.state.engine
    try:
        principal = _principal(request, authorization)
        if principal.must_change_pw and principal.auth_method == "browser_session" \
                and request.method not in ("GET", "HEAD"):
            raise CubeError("FORBIDDEN", "请先修改初始密码，再执行其他操作")
        if principal.auth_method == "browser_session" and request.method not in ("GET", "HEAD"):
            _assert_write_origin(request)
        with transaction(engine) as conn:
            result = fn(conn, principal)
        return JSONResponse({"ok": True, **result})
    except CubeError as exc:
        status = {
            "UNAUTHORIZED": 401, "FORBIDDEN": 403, "NOT_FOUND": 404,
            "VERSION_CONFLICT": 409, "INVALID_TRANSITION": 409,
            "INVALID_ARGUMENT": 400, "CONFLICT": 409,
        }.get(exc.code, 400)
        return JSONResponse({"ok": False, "error": exc.code, "message": exc.message},
                            status_code=status)
