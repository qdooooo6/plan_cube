"""F08/S3｜企业自助注册、受控开通编排、管理员安全首登与渠道归因（单一 R2 结果包）。

边界：
- 只编排**已存在**的 trial_provision / install_instance / trial / accounts 底座，不重造。
- R2 只在本机隔离合成环境运行；真实公网/邮箱/HTTPS/资金属 R3，另经 Owner 批准。
- 验证替身只有在显式 CUBE_SELFREG_TEST_MODE=1 时可用，其它配置一律失败关闭。
- 安装器是唯一破坏性组件：本模块**从不**调用它，只调用 trial_provision 的
  provision/activate（真实路径）和一个可注入的 install 适配器（R2 用合成实现）。
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text

from . import accounts as accounts_mod
from .auth import CubeError, new_id

# ── 状态机（pending 候选 → 验证 → 分配 → ready；渠道归属只在 verified+ready 固化） ──
STATUS_PENDING = "pending"
STATUS_VERIFICATION = "verification"
STATUS_ALLOCATING = "allocating"
STATUS_FAILED = "failed"
STATUS_READY = "ready"
# 合成环境未证明真实健康/隔离：不冒充 ready，不开始 14 天计时。
STATUS_SYNTHETIC = "synthetic_unverified"
ACTIVE_STATUSES = {STATUS_PENDING, STATUS_VERIFICATION, STATUS_ALLOCATING, STATUS_SYNTHETIC}

CLAIM_TTL_MINUTES = 30
VERIFICATION_TTL_MINUTES = 20
MAX_VERIFY_ATTEMPTS = 5
RATE_WINDOW_SECONDS = 3600
DEFAULT_MAX_PER_WINDOW = 5
DEFAULT_TOTAL_QUOTA = 50

_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ── 纯逻辑（无 DB、无副作用，可独立单测） ────────────────────────────────
def normalize_email(raw: str) -> str:
    value = unicodedata.normalize("NFKC", raw or "").strip().lower()
    if not _EMAIL_RE.match(value):
        raise CubeError("INVALID_ARGUMENT", "联系邮箱格式不正确")
    return value


def validate_org_name(raw: str) -> str:
    value = (raw or "").strip()
    if len(value) < 2 or len(value) > 80:
        raise CubeError("INVALID_ARGUMENT", "企业名称长度须为 2—80 字符")
    return value


def validate_admin_name(raw: str) -> str:
    value = (raw or "").strip()
    if not (1 <= len(value) <= 40):
        raise CubeError("INVALID_ARGUMENT", "管理员称呼长度须为 1—40 字符")
    return value


def validate_channel_code(raw: str | None) -> str | None:
    if raw is None or not (raw or "").strip():
        return None
    value = unicodedata.normalize("NFKC", raw).strip().upper()
    if not re.match(r"^[A-Z0-9][A-Z0-9-]{2,31}$", value):
        raise CubeError("INVALID_ARGUMENT", "渠道邀请码格式不正确")
    return value


def derive_slug(org_name: str, *, salt: str | None = None) -> str:
    """企业名称 → trial_provision 合法 slug（[a-z0-9-]，首尾非连字符）。
    中文/非法字符回退为 org-<随机>，保证合法且不泄露原文。"""
    normalized = unicodedata.normalize("NFKD", org_name or "")
    ascii_part = "".join(c for c in normalized if ord(c) < 128).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_part).strip("-")[:40].strip("-")
    if not slug or not _SLUG_RE.match(slug):
        slug = "org"
    suffix = (salt or secrets.token_hex(3)).lower()
    candidate = f"{slug}-{suffix}"
    if not _SLUG_RE.match(candidate):
        candidate = f"org-{secrets.token_hex(4)}"
    return candidate


def derive_host(slug: str, trial_domain: str) -> str:
    """与 trial_provision 一致：纯域名，含至少一个点，不含 scheme/端口/通配。"""
    domain = (trial_domain or "").strip().lower().rstrip(".")
    if not domain or not re.match(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$", domain):
        raise CubeError("INVALID_ARGUMENT", "试用域名配置非法，拒绝开通")
    host = f"{slug}.{domain}"
    if len(host) > 253:
        raise CubeError("INVALID_ARGUMENT", "生成的企业 Host 过长，拒绝开通")
    return host


def _token_hash(token: str, pepper: str) -> str:
    return hmac.new(pepper.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def new_verification_code() -> str:
    return secrets.token_urlsafe(12)


def hash_verification_code(code: str, pepper: str) -> str:
    return _token_hash(code, pepper)


def new_claim_token() -> str:
    return secrets.token_urlsafe(32)


def hash_claim_token(token: str, pepper: str) -> str:
    return _token_hash(token, pepper)


def new_temp_password() -> str:
    """高熵临时密码；只在一次性交付响应出现，随后仅存 Argon2id 哈希。"""
    return secrets.token_urlsafe(18)


def can_fix_attribution(status: str, verified_at: Any, ready_at: Any) -> bool:
    """渠道归属只在『申请人身份已核验 且 企业真实 ready』时一次性固化。"""
    return status == STATUS_READY and verified_at is not None and ready_at is not None


def within_rate_limit(event_times: list[datetime], now: datetime,
                      window_seconds: int = RATE_WINDOW_SECONDS,
                      max_count: int = DEFAULT_MAX_PER_WINDOW) -> bool:
    cutoff = now - timedelta(seconds=window_seconds)
    recent = [t for t in event_times if t >= cutoff]
    return len(recent) < max_count


def is_test_mode(enabled: bool) -> bool:
    """验证替身的唯一开关。非测试模式调用方必须失败关闭。"""
    return enabled is True


@dataclass
class ProvisionResult:
    slug: str
    host: str
    org_id: str
    status: str
    activated_at: str | None
    synthetic: bool


class ProvisionFailed(CubeError):
    """开通失败：携带只属于本申请的资源清单，由 API 层在事务回滚后持久化。

    不在业务事务内写 FAILED —— 异常退出会把留痕一起回滚，且会被外层行锁阻塞。
    """

    def __init__(self, resources: dict, reason: str) -> None:
        super().__init__('PROVISION_FAILED', f'企业开通失败：{reason}')
        self.resources = resources
        self.reason = reason


# ── 安装适配器：R2 永不调用真实破坏性安装器 ────────────────────────────────
class InstallAdapter:
    """把『安装』抽象成可注入步骤；真实安装器只在 R3 由有权运维执行。"""

    def prepare_env(self, install_dir: str, *, database_url: str, pepper: str,
                    evidence_root: str, org_id: str, public_url: str) -> None:
        raise NotImplementedError

    @property
    def synthetic(self) -> bool:
        raise NotImplementedError

    @property
    def health_ready(self) -> bool:
        """是否已有真实实例健康 + 数据库物理隔离的证据。默认否。"""
        return False


class SyntheticInstallAdapter(InstallAdapter):
    """R2 合成实例：只写受控 .env，供 activate 的 CUBE_TRIAL_MANAGED 校验与许可初始化。
    不建库、不起服务、不碰 systemd、不改现役。"""

    def __init__(self) -> None:
        self._synthetic = True

    @property
    def synthetic(self) -> bool:
        return self._synthetic

    @property
    def health_ready(self) -> bool:
        # 只写 .env，不建库/不起服务，不能证明真实健康与隔离。
        return False

    def prepare_env(self, install_dir: str, *, database_url: str, pepper: str,
                    evidence_root: str, org_id: str, public_url: str) -> None:
        d = Path(install_dir)
        d.mkdir(parents=True, exist_ok=True)
        env = d / ".env"
        env.write_text(
            "\n".join([
                f"CUBE_DATABASE_URL={database_url}",
                f"CUBE_TOKEN_PEPPER={pepper}",
                f"CUBE_EVIDENCE_ROOT={evidence_root}",
                "CUBE_TRIAL_MANAGED=1",
                f"CUBE_ORG_ID={org_id}",
                f"CUBE_PUBLIC_URL={public_url}",
            ]) + "\n",
            encoding="utf-8",
        )
        try:
            env.chmod(0o600)
        except OSError:
            pass


class RealInstallAdapter(InstallAdapter):
    """真实安装适配器：复用既有 ops/install_instance.sh + post_install_check.sh。

    **默认禁用**：只有显式提供 R3 授权开关（enabled=True）且由有权运维在合法
    隔离资源上执行时才可调用。R2 代码路径存在，但实际新建/部署/重启/回收的
    授权与资源由 R3 Owner 定点核准；本适配器不会自行触碰现役/共享 PG。
    health_ready 只由真实健康检查证据驱动，绝不硬置状态。"""

    def __init__(self, *, enabled: bool, installer: str, postcheck: str,
                 install_root: str, instance_id: str, db_name: str, db_user: str,
                 org_id: str, unit_prefix: str, public_url: str, web_port: int,
                 mcp_port: int, db_port: int, db_pass: str, evidence_root: str) -> None:
        self.enabled = bool(enabled)
        self.installer = str(installer)
        self.postcheck = str(postcheck)
        self.install_root = str(install_root)
        self.instance_id = str(instance_id)
        self.db_name = str(db_name)
        self.db_user = str(db_user)
        self.org_id = str(org_id)
        self.unit_prefix = str(unit_prefix)
        self.public_url = str(public_url)
        self.web_port = int(web_port)
        self.mcp_port = int(mcp_port)
        self.db_port = int(db_port)
        self.db_pass = str(db_pass)
        self.evidence_root = str(evidence_root)
        self._health = False
        if not self.enabled:
            raise CubeError('FORBIDDEN',
                '真实实例安装需 R3 Owner 明确授权（enabled=True + 合法隔离资源）；R2 默认禁用')

    @classmethod
    def for_application(cls, *, base_cfg: dict, slug: str, app_id: str,
                        state_file: str, trial_domain: str) -> "RealInstallAdapter":
        """按**本申请**派生的 slug 生成独占资源身份，杜绝固定配置串用。
        instance_id / db_name / db_user / org_id / unit_prefix / install_dir 全部由
        slug 重新派生，不使用 cfg 里的固定值；不同申请必得不同身份。"""
        from pathlib import Path as _P
        # 与 trial_provision.db_ident 相同的确定性规则（短 f08s_<safe>，长 f08l_<trunc>_<hash>）；
        # 在这里内联，避免工厂依赖 ops 目录是否在 sys.path（独立调用也要可用）。
        import hashlib as _hl, re as _re
        safe = _re.sub(r'[^a-z0-9_]', '_', slug.lower()).strip('_') or 't'
        short = 'f08s_' + safe
        if len(short.encode('utf-8')) <= 63:
            ident = short
        else:
            digest = _hl.sha256(slug.encode('utf-8')).hexdigest()[:10]
            room = 63 - len('f08l_') - len(digest) - 1
            ident = f'f08l_{safe[:max(1, room)]}_{digest}'
        derived = {
            'instance_id': f'f08-{slug}',
            'org_id': f'org-{ident}',
            'db_name': ident,
            'db_user': ident,
            'unit_prefix': f'{ident}-cube',
            'install_root': str(_P(base_cfg['install_root'])),
            'install_dir': str(_P(base_cfg['install_root']) / ident),
            'evidence_root': str(_P(base_cfg.get('evidence_root', '/tmp/f08-ev')) / ident),
        }
        return cls(
            enabled=True, installer=base_cfg['installer'], postcheck=base_cfg['postcheck'],
            install_root=derived['install_root'], instance_id=derived['instance_id'],
            db_name=derived['db_name'], db_user=derived['db_user'],
            org_id=derived['org_id'], unit_prefix=derived['unit_prefix'],
            public_url=f'https://{slug}.{trial_domain}/',
            web_port=int(base_cfg.get('web_port', 8944)),
            mcp_port=int(base_cfg.get('mcp_port', 8943)),
            db_port=int(base_cfg.get('db_port', 5432)),
            db_pass=base_cfg['db_pass'], evidence_root=derived['evidence_root'],
        )

    def assert_application_identity(self, *, org_id: str, db_name: str,
                                    unit_prefix: str) -> None:
        """防串用硬校验：适配器身份必须等于本申请派生身份，否则拒绝。"""
        actual = (self.org_id, self.db_name, self.unit_prefix)
        expected = (org_id, db_name, unit_prefix)
        if actual != expected:
            raise CubeError('CONFLICT',
                f'真实安装适配器资源身份与申请不一致（串用风险）：{actual} != {expected}')

    @property
    def synthetic(self) -> bool:
        return False

    @property
    def health_ready(self) -> bool:
        # 只有真实 post_install_check 全通过后才 True，绝不硬置。
        return self._health is True

    def preflight(self) -> str:
        """只读预检：调用既有 install_instance.sh --preflight-only，不写任何资源。"""
        import subprocess
        cmd = ['bash', self.installer, '--preflight-only',
               '--instance-id', self.instance_id, '--install-dir', self.install_root,
               '--db-name', self.db_name, '--db-user', self.db_user,
               '--db-port', str(self.db_port), '--db-pass', 'PREFLIGHT-DUMMY-NOT-A-SECRET',
               '--org-id', self.org_id, '--unit-prefix', self.unit_prefix,
               '--public-url', self.public_url, '--web-port', str(self.web_port),
               '--mcp-port', str(self.mcp_port), '--evidence-root', self.evidence_root,
               '--cookie-secure', 'true']
        p = subprocess.run(cmd, capture_output=True, timeout=120)
        out = (p.stdout or b'') + (p.stderr or b'')
        text = out.decode('utf-8', errors='replace') if isinstance(out, bytes) else out
        if p.returncode != 0 or 'PREFLIGHT_PASS' not in text:
            raise CubeError('PROVISION_FAILED', f'安装器只读预检未通过：{text[-500:]}')
        return text

    def prepare_env(self, install_dir: str, *, database_url: str, pepper: str,
                    evidence_root: str, org_id: str, public_url: str) -> None:
        """实际安装由有权运维按 R3 授权执行真实安装器（含建库/角色/服务/健康检查）。
        本方法不代为执行破坏性步骤，仅校验该实例目录身份，防止误触现役。"""
        import os
        root = Path(install_dir)
        env = root / '.env'
        if env.is_file():
            txt = env.read_text(encoding='utf-8')
            if f'CUBE_ORG_ID={org_id}' not in txt:
                raise CubeError('CONFLICT', '实例目录已属于其它组织，拒绝复用（防误触现役）')
        # 真实安装后由 verify_health() 读取 post_install_check 证据决定 health_ready。

    def verify_health(self, check_output: str) -> bool:
        """依据真实 post_install_check.sh 输出判定健康；证据不足一律 False。"""
        text = check_output or ''
        required = ('本机 health = 200', 'MCP')
        ok = all(token in text for token in required) and 'FAIL' not in text
        self._health = bool(ok)
        return self._health

# ── DB 服务：申请 / 验证 / 分配 / 首登领取 / 渠道 ────────────────────────────
def _email_hash(email: str, pepper: str) -> str:
    return _token_hash(email, pepper)


def submit_application(conn: Any, pepper: str, *, org_name: str, admin_name: str,
                       email: str, channel_code: str | None, trial_domain: str,
                       default_max_per_window: int = DEFAULT_MAX_PER_WINDOW,
                       default_total_quota: int = DEFAULT_TOTAL_QUOTA,
                       client_key: str | None = None) -> dict:
    """G1：受理注册申请，只记 pending 候选，不开通任何资源。"""
    org_name = validate_org_name(org_name)
    admin_name = validate_admin_name(admin_name)
    email = normalize_email(email)
    channel = validate_channel_code(channel_code)
    eh = _email_hash(email, pepper)
    now = datetime.now(timezone.utc)

    candidate = None
    if channel:
        row = conn.execute(text('SELECT active FROM channel_codes WHERE code=:c'),
                           {'c': channel}).one_or_none()
        if row is not None and bool(row.active):
            candidate = channel

    # 重复邮箱先判：幂等重试不能被限流/配额误伤（同一申请只回报现有状态）。
    dup = conn.execute(text(
        'SELECT application_id,status,slug,host FROM selfreg_applications WHERE email_hash=:h'),
        {'h': eh}).one_or_none()
    if dup is not None:
        return {'application_id': dup.application_id, 'status': dup.status,
                'slug': dup.slug, 'host': dup.host, 'idempotent': True}

    # 限流/配额按服务端来源键，换邮箱不能绕过；无来源键退回 email_hash。
    rate_key = client_key or eh
    cutoff = now - timedelta(seconds=RATE_WINDOW_SECONDS)
    recent = conn.execute(text(
        'SELECT count(*) FROM selfreg_applications '
        'WHERE (client_key=:k OR (client_key IS NULL AND email_hash=:k)) AND created_at>=:c'),
        {'k': rate_key, 'c': cutoff}).scalar_one()
    if int(recent) >= default_max_per_window:
        raise CubeError('TOO_MANY_REQUESTS', '申请过于频繁，请稍后再试')
    total = conn.execute(text('SELECT count(*) FROM selfreg_applications')).scalar_one()
    if int(total) >= default_total_quota:
        raise CubeError('FORBIDDEN', '本轮合成环境开通配额已用尽')

    slug = derive_slug(org_name, salt=secrets.token_hex(3))
    for _ in range(12):
        exists = conn.execute(text(
            'SELECT 1 FROM selfreg_applications WHERE slug=:s OR host=:h'),
            {'s': slug, 'h': derive_host(slug, trial_domain)}).one_or_none()
        if exists is None:
            break
        slug = derive_slug(org_name, salt=secrets.token_hex(3))
    else:
        raise CubeError('CONFLICT', '无法分配唯一企业标识，请重试')
    host = derive_host(slug, trial_domain)
    app_id = new_id('apply')
    conn.execute(text(
        'INSERT INTO selfreg_applications '
        '(application_id,org_name,admin_name,email,email_hash,slug,host,status,channel_candidate,client_key) '
        'VALUES (:id,:n,:an,:e,:eh,:s,:h,:st,:c,:ck)'),
        {'id': app_id, 'n': org_name, 'an': admin_name, 'e': email, 'eh': eh,
         's': slug, 'h': host, 'st': STATUS_PENDING, 'c': candidate, 'ck': client_key})
    return {'application_id': app_id, 'status': STATUS_PENDING,
            'slug': slug, 'host': host, 'idempotent': False}


def start_verification(conn: Any, application_id: str, pepper: str, *, test_mode: bool) -> dict:
    """G1：一次性验证码（仅存哈希）。R2 合成替身返回明文；非测试模式属 R3，失败关闭。"""
    if not is_test_mode(test_mode):
        raise CubeError('NOT_IMPLEMENTED', '真实邮箱验证属 R3，当前仅支持隔离合成验证')
    row = conn.execute(text('SELECT status FROM selfreg_applications WHERE application_id=:id'),
                       {'id': application_id}).one_or_none()
    if row is None:
        raise CubeError('NOT_FOUND', '申请不存在')
    if row.status not in (STATUS_PENDING, STATUS_VERIFICATION):
        raise CubeError('INVALID_TRANSITION', '当前状态不允许重新验证')
    code = new_verification_code()
    conn.execute(text(
        'UPDATE selfreg_applications SET status=:st, verification_hash=:vh, '
        'verification_expires_at=:ve, verification_attempts=0, updated_at=now() WHERE application_id=:id'),
        {'st': STATUS_VERIFICATION, 'vh': hash_verification_code(code, pepper),
         've': datetime.now(timezone.utc) + timedelta(minutes=VERIFICATION_TTL_MINUTES),
         'id': application_id})
    return {'application_id': application_id, 'test_code': code,
            'note': '仅 R2 合成环境返回；真实投递属 R3'}


def verify_application(conn: Any, application_id: str, code: str, pepper: str) -> dict:
    """核验通过才允许 allocate；次数与验证码错误失败关闭。"""
    row = conn.execute(text(
        'SELECT status,verification_hash,verification_attempts,verification_expires_at '
        'FROM selfreg_applications WHERE application_id=:id'), {'id': application_id}).one_or_none()
    if row is None or row.status != STATUS_VERIFICATION:
        raise CubeError('INVALID_TRANSITION', '当前状态不接受验证码')
    if int(row.verification_attempts or 0) >= MAX_VERIFY_ATTEMPTS:
        raise CubeError('FORBIDDEN', '验证码尝试次数超限')
    if row.verification_expires_at is None or datetime.now(timezone.utc) > row.verification_expires_at:
        raise CubeError('FORBIDDEN', '验证码已过期，请重新获取')
    if not row.verification_hash or not hmac.compare_digest(
            row.verification_hash, hash_verification_code(code or '', pepper)):
        # 失败计数必须跨业务事务落库：本函数抛错后外围 transaction() 整单回滚，
        # 写在同一 conn 上会被撤销。用独立连接提交，无法取得则保守拒绝。
        engine = getattr(getattr(conn, 'engine', None), 'engine', None) or getattr(conn, 'engine', None)
        if engine is None:
            raise CubeError('INTERNAL', '无法持久化验证码失败计数，安全拒绝')
        with engine.begin() as _c:
            _c.execute(text(
                'UPDATE selfreg_applications SET verification_attempts=verification_attempts+1, '
                'updated_at=now() WHERE application_id=:id'), {'id': application_id})
        raise CubeError('INVALID_ARGUMENT', '验证码不正确')
    conn.execute(text(
        'UPDATE selfreg_applications SET status=:st, verified_at=now(), '
        'verification_attempts=0, updated_at=now() WHERE application_id=:id'),
        {'st': STATUS_PENDING, 'id': application_id})
    return {'application_id': application_id, 'verified': True, 'status': STATUS_PENDING}



def allocate_application(conn: Any, application_id: str, pepper: str, *,
                         install_adapter: InstallAdapter,
                         trial_domain: str, trial_database_url: str,
                         evidence_root: str, install_root: str,
                         state_file: str, web_base: int, mcp_base: int,
                         db_port: int, org_row_inserter: Callable[[str, str], None],
                         health_evidence: str | None = None) -> ProvisionResult:
    """G1/G2：受控开通主链。复用真实 trial_provision.provision/activate，
    安装步骤交给可注入适配器（R2 合成，从不调用破坏性真实安装器）。
    失败只记录本申请资源清单与原因，供定点对账/补偿，不盲删任何库/目录/unit。"""
    import json, sys, types, importlib.util
    from pathlib import Path as _Path
    # __file__ = <product>/src/cube/selfregister.py → ops 在 <product>/ops（上两级）。
    ops_dir = _Path(__file__).resolve().parent.parent.parent / 'ops'
    if not (ops_dir / 'trial_provision.py').is_file():
        # 兼容打包布局：cube/web 同目录时 ops 可能位于 parent.parent/ops。
        alt = _Path(__file__).resolve().parent.parent / 'ops'
        if (alt / 'trial_provision.py').is_file():
            ops_dir = alt
    if str(ops_dir) not in sys.path:
        sys.path.insert(0, str(ops_dir))
    try:
        import trial_provision as tp
    except ModuleNotFoundError:
        # 服务进程 sys.path 可能与命令行不同：直接从文件路径加载，确保 ops 下的真实模块可用。
        _spec = importlib.util.spec_from_file_location('trial_provision', str(ops_dir / 'trial_provision.py'))
        tp = importlib.util.module_from_spec(_spec)
        sys.modules['trial_provision'] = tp
        _spec.loader.exec_module(tp)

    row = conn.execute(text(
        'SELECT * FROM selfreg_applications WHERE application_id=:id'),
        {'id': application_id}).one_or_none()
    if row is None:
        raise CubeError('NOT_FOUND', '申请不存在')
    if row.verified_at is None:
        raise CubeError('FORBIDDEN', '申请未核验，拒绝开通')
    if row.status == STATUS_READY:
        return ProvisionResult(row.slug, row.host, row.org_id or '', STATUS_READY,
                               (row.activated_at.isoformat() if row.activated_at else None),
                               install_adapter.synthetic)
    if row.status not in (STATUS_PENDING, STATUS_ALLOCATING, STATUS_FAILED):
        raise CubeError('INVALID_TRANSITION', '当前状态不允许开通')

    slug, host = row.slug, row.host
    ident = tp.db_ident(slug)
    org_id = f'org-{ident}'
    install_dir = str(_Path(install_root) / ident)
    resources = {'slug': slug, 'host': host, 'org_id': org_id,
                 'db_name': ident, 'db_user': ident, 'install_dir': install_dir,
                 'unit_prefix': f'{ident}-cube',
                 'evidence_root': str(_Path(evidence_root) / ident),
                 'state_file': state_file}
    conn.execute(text(
        'UPDATE selfreg_applications SET status=:st, install_resources=CAST(:r AS jsonb), '
        'updated_at=now() WHERE application_id=:id'),
        {'st': STATUS_ALLOCATING, 'r': json.dumps(resources, ensure_ascii=False),
         'id': application_id})

    try:
        org_row_inserter(org_id, slug)  # trial_license FK 前置，隔离库内插入
        NS = types.SimpleNamespace
        pepper_dir = str(_Path(state_file).parent / 'peppers')
        tp.provision(NS(slug=slug, host=host, trial_domain=trial_domain,
                        state_file=state_file, pepper_dir=pepper_dir,
                        install_root=install_root, evidence_root=evidence_root,
                        db_port=db_port, web_base=web_base, mcp_base=mcp_base,
                        no_preflight=True))
        install_adapter.prepare_env(install_dir, database_url=trial_database_url,
                                    pepper=pepper, evidence_root=resources['evidence_root'],
                                    org_id=org_id, public_url=f'https://{host}/')
        # 真实适配器：必须在判定前走真实只读预检 + 用运维提供的真实健康检查证据判定健康。
        # 证据由有权运维执行 post_install_check.sh 后提供；缺失/失败一律 NOT_TESTED，绝不硬置。
        if isinstance(install_adapter, RealInstallAdapter):
            install_adapter.assert_application_identity(
                org_id=org_id, db_name=ident, unit_prefix=resources['unit_prefix'])
            install_adapter.preflight()  # 真实调用既有安装器 --preflight-only（只读）
            if not health_evidence:
                raise CubeError('NOT_TESTED',
                    '真实实例健康检查证据缺失：需有权运维执行 post_install_check.sh 并提供输出')
            install_adapter.verify_health(health_evidence)
        # 只有适配器能证明真实实例健康 + 数据库物理隔离时才允许 activate ready；
        # 合成环境只生成配置，不得把未启动/不健康的企业标 ready，也不得开始 14 天计时。
        if not install_adapter.health_ready:
            evidence = {'synthetic': True, 'health_ready': False,
                        'note': '仅生成受控 .env；无真实库隔离/服务健康证据，NOT_TESTED'}
            conn.execute(text(
                'UPDATE selfreg_applications SET status=:st, org_id=:o, '
                'install_resources=CAST(:r AS jsonb), updated_at=now() WHERE application_id=:id'),
                {'st': STATUS_SYNTHETIC, 'o': org_id,
                 'r': json.dumps({**resources, **evidence}, ensure_ascii=False),
                 'id': application_id})
            return ProvisionResult(slug, host, org_id, STATUS_SYNTHETIC, None, True)
        tp.activate(NS(slug=slug, state_file=state_file, pepper_dir=pepper_dir,
                       installed=True, db_initialized=True, admin_ready=True,
                       web_ready=True, mcp_ready=True, trial_managed=True))
        state = json.loads(_Path(state_file).read_text(encoding='utf-8'))
        activated_at = state['instances'][slug]['activated_at']
        channel = row.channel_candidate if can_fix_attribution(
            STATUS_READY, row.verified_at, datetime.now(timezone.utc)) else None
        conn.execute(text(
            'UPDATE selfreg_applications SET status=:st, org_id=:o, activated_at=:at, '
            'ready_at=now(), channel_code=:ch, updated_at=now() WHERE application_id=:id'),
            {'st': STATUS_READY, 'o': org_id, 'at': activated_at, 'ch': channel,
             'id': application_id})
        return ProvisionResult(slug, host, org_id, STATUS_READY, activated_at,
                               install_adapter.synthetic)
    except Exception as exc:
        # 不在本事务写 FAILED：异常退出 transaction() 会回滚留痕，且外层已持有该行锁，
        # 独立连接写同一行会阻塞。抛带资源清单的异常，由 API 层在回滚后用新连接持久化。
        raise ProvisionFailed(resources, f'{exc.__class__.__name__}: {exc}') from exc

def issue_admin_claim(conn: Any, application_id: str, pepper: str, *, test_mode: bool) -> dict:
    """G2：绑定已核验申请的一次性管理员首登凭据领取链。
    明文令牌只在返回出现一次，库内仅存哈希；非测试模式属 R3 安全投递。"""
    if not is_test_mode(test_mode):
        raise CubeError('NOT_IMPLEMENTED', '真实凭据安全投递属 R3，当前仅支持隔离合成领取')
    row = conn.execute(text(
        'SELECT status,verified_at,claim_used_at FROM selfreg_applications WHERE application_id=:id'),
        {'id': application_id}).one_or_none()
    if row is None or row.verified_at is None or row.status != STATUS_READY:
        raise CubeError('INVALID_TRANSITION', '仅已核验且 ready 的申请可领取首登凭据')
    if row.claim_used_at is not None:
        raise CubeError('CONFLICT', '首登凭据已被领取，不可重放')
    token = new_claim_token()
    expires = datetime.now(timezone.utc) + timedelta(minutes=CLAIM_TTL_MINUTES)
    conn.execute(text(
        'UPDATE selfreg_applications SET claim_hash=:h, claim_expires_at=:e, updated_at=now() '
        'WHERE application_id=:id'),
        {'h': hash_claim_token(token, pepper), 'e': expires, 'id': application_id})
    return {'application_id': application_id, 'claim_token': token,
            'expires_at': expires.isoformat(), 'note': '一次性、短有效期；不写入 URL/日志'}


def set_admin_password(conn: Any, application_id: str, claim_token: str, pepper: str, *,
                       login_name: str, password: str) -> dict:
    """用一次性令牌换取管理员账号；密码经 Argon2id，must_change_pw=TRUE。
    成功后令牌置 used，重放被拒。组织从申请的真实 org_id 派生。"""
    row = conn.execute(text(
        'SELECT org_id,status,claim_hash,claim_expires_at,claim_used_at,admin_name '
        'FROM selfreg_applications WHERE application_id=:id'),
        {'id': application_id}).one_or_none()
    if row is None or row.status != STATUS_READY or row.org_id is None:
        raise CubeError('INVALID_TRANSITION', '申请未 ready')
    if row.claim_used_at is not None or not row.claim_hash:
        raise CubeError('CONFLICT', '首登令牌无效或已使用')
    if datetime.now(timezone.utc) > row.claim_expires_at:
        raise CubeError('FORBIDDEN', '首登令牌已过期')
    if not hmac.compare_digest(row.claim_hash, hash_claim_token(claim_token or '', pepper)):
        raise CubeError('UNAUTHORIZED', '首登令牌不正确')
    login = accounts_mod.normalize_login_name(login_name)
    accounts_mod.validate_password(password)
    # 原子领取：只有 claim_used_at 仍为空的那一次 UPDATE 会命中 1 行；
    # 并发第二个请求命中 0 行 → 拒绝，不能生成第二名管理员。
    claimed = conn.execute(text(
        'UPDATE selfreg_applications SET claim_used_at=now(), updated_at=now() '
        'WHERE application_id=:id AND claim_used_at IS NULL '
        'AND claim_hash=:h'),
        {'id': application_id, 'h': row.claim_hash})
    if (claimed.rowcount or 0) != 1:
        raise CubeError('CONFLICT', '首登令牌已被并发领取，拒绝重放')
    actor_id = new_id('actor')
    conn.execute(text(
        'INSERT INTO actors (actor_id,organization_id,kind,name) VALUES (:a,:o,:k,:n)'),
        {'a': actor_id, 'o': row.org_id, 'k': 'human', 'n': row.admin_name})
    class _SystemPrincipal:
        """受控开通内部 Principal：只带真实 org，无 HTTP 认证来源；审计留空来源。"""
        def __init__(self, organization_id: str) -> None:
            self.actor_id = f"selfreg:{organization_id}"
            self.organization_id = organization_id
            self.kind = "system"
            self.is_admin = True
            self.browser_admin = True
            self.must_change_pw = False
            self.auth_method = "system"
            self.credential_id = None
            self.session_id = None
            self.connection_name = None
            self.account_id = None
    accounts_mod.create_human_account(conn, _SystemPrincipal(row.org_id), actor_id, login, password,
                                      browser_admin=True, must_change_pw=True)
    return {'application_id': application_id, 'login_name': login,
            'must_change_password': True}


# ── G3：渠道码管理、归因与最小统计 ──────────────────────────────────────────
def create_channel(conn: Any, code: str, label: str, created_by: str) -> dict:
    code = validate_channel_code(code) or ''
    label = (label or '').strip()
    if not label:
        raise CubeError('INVALID_ARGUMENT', '渠道名称不能为空')
    conn.execute(text(
        'INSERT INTO channel_codes (code,label,created_by) VALUES (:c,:l,:b)'),
        {'c': code, 'l': label, 'b': created_by})
    return {'code': code, 'label': label, 'active': True,
            'link': f'/register.html?ref={code}'}


def disable_channel(conn: Any, code: str) -> dict:
    code = validate_channel_code(code) or ''
    res = conn.execute(text(
        'UPDATE channel_codes SET active=FALSE, disabled_at=now() WHERE code=:c'),
        {'c': code})
    if res.rowcount == 0:
        raise CubeError('NOT_FOUND', '渠道码不存在')
    return {'code': code, 'active': False}


def channel_stats(conn: Any) -> list[dict]:
    """最小有权查询：申请数、ready 开通数、试用中/已到期数；无收入/付费数。"""
    # 申请数从提交时的候选归属统计（pending/验证中/失败也算）；
    # ready/试用指标只用已固化的 channel_code，避免夸大有效开通。
    rows = conn.execute(text(
        'SELECT channel_candidate AS code FROM selfreg_applications '
        'WHERE channel_candidate IS NOT NULL GROUP BY channel_candidate')).fetchall()
    out = []
    for r in rows:
        code = r.code
        counts = conn.execute(text(
            'SELECT count(*) FROM selfreg_applications WHERE channel_candidate=:c'),
            {'c': code}).scalar_one()
        ready = conn.execute(text(
            'SELECT count(*) FROM selfreg_applications WHERE channel_code=:c AND status=:s'),
            {'c': code, 's': STATUS_READY}).scalar_one()
        trialing = conn.execute(text(
            "SELECT count(*) FROM selfreg_applications a JOIN trial_license t "
            "ON t.organization_id=a.org_id WHERE a.channel_code=:c "
            "AND t.status='trial' AND t.expired_flag=FALSE"), {'c': code}).scalar_one()
        expired = conn.execute(text(
            "SELECT count(*) FROM selfreg_applications a JOIN trial_license t "
            "ON t.organization_id=a.org_id WHERE a.channel_code=:c "
            "AND (t.status='trial' AND t.expired_flag=TRUE)"), {'c': code}).scalar_one()
        out.append({'code': code, 'applications': int(counts), 'ready': int(ready),
                    'trialing': int(trialing), 'expired': int(expired)})
    return out


def attempt_channel_takeover(conn: Any, application_id: str, new_code: str) -> dict:
    """负例辅助：改 ref 不能改写已固化归属。"""
    code = validate_channel_code(new_code)
    row = conn.execute(text('SELECT channel_code FROM selfreg_applications WHERE application_id=:id'),
                       {'id': application_id}).one_or_none()
    if row is None:
        raise CubeError('NOT_FOUND', '申请不存在')
    if row.channel_code is not None:
        return {'accepted': False, 'channel_code': row.channel_code,
                'reason': '归属已固化，不可改写'}
    return {'accepted': True, 'candidate': code}