"""运行配置。只从环境变量读取，绝不在仓库内写入真实凭据。"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"缺少必需环境变量：{name}")
    return value


@dataclass(frozen=True)
class Settings:
    # 非生产本地隔离 PostgreSQL。生产部署时换成企业实例自身的连接串。
    database_url: str
    # 令牌哈希 pepper：只存在于运行环境，不进仓库、不进前端。
    token_pepper: str
    evidence_root: str
    # 真人 Web 会话 Cookie 名。host-only，不加 Domain。
    session_cookie: str = "cube_session"
    # 会话绝对有效期（小时）。v1.2 §10.9.2-4：默认 8 小时，无「记住我」。
    session_ttl_hours: int = 8
    # Cookie 是否带 Secure。仅显式的本机隔离 HTTP 开发模式可关闭。
    cookie_secure: bool = True
    # Cookie 路径，对齐部署前缀（nginx 反代在 /cube/ 时应为 /cube/）。
    cookie_path: str = "/"
    # 允许提交 Cookie 写请求的 Origin 列表（逗号分隔）。空表示未配置，
    # 此时所有 Cookie 写请求一律拒绝——不做「没配就放行」。
    allowed_origins: tuple[str, ...] = ()
    # MCP 传输层的 DNS-rebinding 防护白名单（Host / Origin）。
    # 产品要交付给不同客户，域名不能写死在代码里：默认只放行本机地址，
    # 部署方通过环境变量把**自己实例**的域名加进来。
    mcp_allowed_hosts: tuple[str, ...] = ()
    mcp_allowed_origins: tuple[str, ...] = ()
    # F08/S2：是否受线上试用生命周期管理（仅线上试用实例显式开启；独立部署默认关闭）。
    trial_managed: bool = False
    # **迁移专用连接串**（2026-11-27 最小权限改造）。
    #
    # 为什么要两个连接：
    #   运行时只需要读写业务数据（SELECT/INSERT/UPDATE/DELETE）。
    #   但建表改表是 DDL，需要更高权限 —— 而那个权限**不该给运行时**。
    #
    # 「操作数据库的权限应该只有接口，任何人不能直接操作数据库」
    # （老大 2026-11-27）—— 靠人的自觉守不住：AI 绕开接口直接改库，
    # 不报错、不留痕、没人发现。必须靠**数据库自己的权限**来守：
    # 运行时账号连 DROP TABLE 都执行不了，那才是真的守住。
    #
    # 留空 = 不启用（向后兼容：老部署什么都不用改，迁移与运行时用同一个连接）。
    migrate_database_url: str = ""


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _origins_env(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    return tuple(x.strip().rstrip("/") for x in raw.split(",") if x.strip())


def load_settings() -> Settings:
    evidence_root = os.environ.get("CUBE_EVIDENCE_ROOT", "").strip()
    if not evidence_root:
        raise RuntimeError("缺少必需环境变量：CUBE_EVIDENCE_ROOT")
    cookie_secure = _bool_env("CUBE_COOKIE_SECURE", True)
    allowed_origins = _origins_env("CUBE_ALLOWED_ORIGINS")
    if not cookie_secure:
        # Secure=False 只允许显式的本机隔离开发模式，不能在真实域名上裸奔。
        host_is_localhost = os.environ.get("CUBE_DEV_INSECURE_COOKIE", "").strip().lower() in (
            "1", "true", "yes", "on")
        if not host_is_localhost:
            raise RuntimeError(
                "关闭 Cookie Secure 必须同时显式设置 CUBE_DEV_INSECURE_COOKIE=1（仅限本机隔离开发）")
    return Settings(
        database_url=_require("CUBE_DATABASE_URL"),
        # 迁移专用连接（2026-11-27 最小权限改造）。留空则不启用，
        # 迁移与运行时用同一个连接 —— 老部署什么都不用改。
        migrate_database_url=os.environ.get("CUBE_MIGRATE_DATABASE_URL", "").strip(),
        token_pepper=_require("CUBE_TOKEN_PEPPER"),
        trial_managed=_bool_env("CUBE_TRIAL_MANAGED", False),
        evidence_root=evidence_root,
        session_cookie=os.environ.get("CUBE_SESSION_COOKIE", "cube_session").strip() or "cube_session",
        session_ttl_hours=int(os.environ.get("CUBE_SESSION_TTL_HOURS", "8") or 8),
        cookie_secure=cookie_secure,
        cookie_path=os.environ.get("CUBE_COOKIE_PATH", "/").strip() or "/",
        allowed_origins=allowed_origins,
        mcp_allowed_hosts=_origins_env("CUBE_MCP_ALLOWED_HOSTS"),
        mcp_allowed_origins=_origins_env("CUBE_MCP_ALLOWED_ORIGINS"),
    )
