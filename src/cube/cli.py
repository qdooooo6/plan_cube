"""运维 CLI：只在服务器上跑，需要 shell 权限。

`bootstrap-admin` 用于首次部署产出一个管理员令牌。
有了它，Owner 才能通过 HTTP 给各个 AI 员工签发令牌，不必每次找人改库。

安全边界：
- 需要服务器 shell 权限，这是物理信任边界，HTTP 接口拿不到这个能力；
- 管理员令牌只在这里产生，普通签发入口永远发不出管理员令牌；
- 明文打印一次，之后无法取回。
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import text

from .auth import issue_token, new_id
from .config import load_settings
from .store import get_engine, transaction


def bootstrap_admin(actor_id: str, org_id: str | None) -> int:
    settings = load_settings()
    engine = get_engine(settings.database_url)

    plain, hashed = issue_token(settings.token_pepper)
    with transaction(engine) as conn:
        org = org_id or conn.execute(text("SELECT organization_id FROM organizations LIMIT 1")).scalar()
        if org is None:
            print("库里还没有任何组织，先导入种子数据或用 draft 流程建企业。", file=sys.stderr)
            return 2

        actor = conn.execute(
            text("SELECT organization_id, active FROM actors WHERE actor_id = :a"),
            {"a": actor_id},
        ).one_or_none()
        if actor is None:
            conn.execute(
                text(
                    "INSERT INTO actors (actor_id, organization_id, kind, name) "
                    "VALUES (:a, :o, 'human', :n)"
                ),
                {"a": actor_id, "o": org, "n": actor_id},
            )
        else:
            if not actor.active:
                print(f"身份 {actor_id} 已停用，请先恢复再用。", file=sys.stderr)
                return 2
            # 显式给的 org 与身份实际组织不符时必须报错。
            # 静默按 --org-id 建授权、发令牌，操作者会以为建的是那个组织的，
            # 实际令牌数据域仍是身份原本的组织——以为就绪、实际发不出去。
            if org_id is not None and actor.organization_id != org_id:
                print(
                    f"身份 {actor_id} 实际属于 {actor.organization_id}，"
                    f"与 --org-id {org_id} 不符。已中止，避免建出错的授权。",
                    file=sys.stderr,
                )
                return 2

        # 轮换语义：先撤掉这个身份现有的未撤销管理员凭据，再发新的。
        # 早期版本只插不撤，重跑一次库里就多一条有效管理员令牌，
        # 泄露的旧令牌再也收不回来——那不是轮换，是堆叠。
        stale = conn.execute(
            text("SELECT id FROM credentials "
                 "WHERE actor_id = :a AND is_admin = TRUE AND revoked_at IS NULL"),
            {"a": actor_id},
        ).fetchall()
        for s in stale:
            conn.execute(text("UPDATE credentials SET revoked_at = now() WHERE id = :i"),
                         {"i": s.id})
        if stale:
            print(f"已撤销该身份 {len(stale)} 条旧管理员凭据（轮换语义）")

        # 用随机 ID：固定 ID 会让「第二次 bootstrap」撞主键。
        conn.execute(
            text(
                "INSERT INTO credentials (id, actor_id, token_hash, is_admin, issued_at) "
                "VALUES (:i, :a, :h, TRUE, now())"
            ),
            {"i": new_id("cred"), "a": actor_id, "h": hashed},
        )
        # grant_id 必须带组织：不含组织时跨企业重复 bootstrap 会静默命中
        # 上一个组织的授权行，ON CONFLICT DO NOTHING 也不看冲突原因，
        # 结果是新组织一行授权都没写，却照样打印「已就绪」。
        conn.execute(
            text(
                "INSERT INTO access_grants (grant_id, actor_id, organization_id, role, granted_by) "
                "VALUES (:g, :a, :o, 'credential_issuer', :a) ON CONFLICT DO NOTHING"
            ),
            {"g": f"grant-{actor_id}-{org}-credential_issuer", "a": actor_id, "o": org},
        )

    print("管理员令牌（只显示这一次，请立刻存到安全位置）：")
    print(plain)
    print(f"\n身份：{actor_id}   组织：{org}")
    print("下一步：用它调 POST /v1/credentials 给各个 AI 员工签发令牌。")
    return 0


def bootstrap_web_admin(actor_id: str, org_id: str | None, login_name: str | None) -> int:
    """为既有人类身份建初始**网页管理员账号**（v1.2 §10.9.2-6 / §10.10 C7）。

    与 bootstrap-admin 的区别必须讲清楚：
    - bootstrap-admin 产**机器管理员令牌**（Bearer），保留原有语义；
    - 本命令建**网页登录账号**（Cookie 会话 + browser_admin）。

    两者互不推导：网页管理员不会因此得到机器管理员令牌，
    机器管理员凭据也不会因此获得网页员工管理权。

    密码**交互式无回显输入**，不放命令行、不放仓库、不写日志、不打印。
    本阶段只在隔离夹具演示；实际服务器设置按权限另行执行。
    """
    import getpass

    settings = load_settings()
    engine = get_engine(settings.database_url)

    actor = None
    with transaction(engine) as conn:
        org = org_id or conn.execute(text("SELECT organization_id FROM organizations LIMIT 1")).scalar()
        if org is None:
            print("库里还没有任何组织，先导入种子数据或用 draft 流程建企业。", file=sys.stderr)
            return 2
        actor = conn.execute(
            text("SELECT organization_id, kind, active FROM actors WHERE actor_id = :a"),
            {"a": actor_id},
        ).one_or_none()
        if actor is None:
            print(f"身份 {actor_id} 不存在。请先登记该真人身份再开通账号。", file=sys.stderr)
            return 2
        if actor.kind != "human":
            print(f"身份 {actor_id} 不是真人。独立 AI 用机器凭据，不设密码。", file=sys.stderr)
            return 2
        if not actor.active:
            print(f"身份 {actor_id} 已停用，请先恢复再用。", file=sys.stderr)
            return 2
        if org_id is not None and actor.organization_id != org_id:
            print(f"身份 {actor_id} 实际属于 {actor.organization_id}，与 --org-id {org_id} 不符。已中止。",
                  file=sys.stderr)
            return 2

    name = login_name or input(f"为 {actor_id} 设置登录名（企业内唯一）：").strip()
    from . import accounts as accounts_mod

    try:
        accounts_mod.normalize_login_name(name)
    except accounts_mod.CubeError as exc:
        print(exc.message, file=sys.stderr)
        return 2

    print("设置初始密码（输入不回显，12—128 位，允许中文与空格）：")
    pw = getpass.getpass("密码：")
    again = getpass.getpass("再输一次：")
    if pw != again:
        print("两次输入不一致，已中止。", file=sys.stderr)
        return 2
    try:
        accounts_mod.validate_password(pw)
    except accounts_mod.CubeError as exc:
        print(exc.message, file=sys.stderr)
        return 2

    with transaction(engine) as conn:
        existing = conn.execute(
            text("SELECT account_id FROM human_accounts WHERE actor_id = :a"), {"a": actor_id}
        ).one_or_none()
        if existing is not None:
            print(f"身份 {actor_id} 已有账号，如需改密码请用重置入口。", file=sys.stderr)
            return 2
        accounts_mod.create_human_account(
            conn, _SystemPrincipal(actor.organization_id), actor_id, name, pw,
            browser_admin=True, must_change_pw=True,
        )

    print(f"已为 {actor_id} 建立网页管理员账号，登录名 {name}。")
    print("首次登录会要求先改密。密码未打印、未记录。")
    return 0


class _SystemPrincipal:
    """CLI 内部用的最小 Principal：只带组织，不带任何认证来源。

    它**不是**一个可被 HTTP 使用的身份——`audit()` 记下的 auth_method 为空，
    明确区别于任何真实请求，避免把 CLI 动作伪装成某个人的操作。
    """

    def __init__(self, organization_id: str) -> None:
        self.actor_id = f"cli-bootstrap:{organization_id}"
        self.organization_id = organization_id
        self.kind = "system"
        self.is_admin = True
        self.delegation_id = None
        self.acting_for = None
        self.auth_method = "cli"
        self.credential_id = None
        self.session_id = None
        self.connection_name = None
        self.browser_admin = True
        self.account_id = None
        self.must_change_pw = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cube.cli", description="计划魔方社区版运维命令")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("bootstrap-admin", help="产出一个管理员令牌（需要 shell 权限）")
    p.add_argument("--actor-id", default="actor-boss", help="管理员身份 ID")
    p.add_argument("--org-id", default=None, help="组织 ID；不给则取库中第一个组织")

    q = sub.add_parser("bootstrap-web-admin", help="为既有人类身份建初始网页管理员账号")
    q.add_argument("--actor-id", default="actor-boss", help="真人身份 ID，必须已存在")
    q.add_argument("--org-id", default=None, help="组织 ID；不给则取库中第一个组织")
    q.add_argument("--login-name", default=None, help="登录名；不给则交互询问")

    args = parser.parse_args(argv)
    if args.command == "bootstrap-admin":
        return bootstrap_admin(args.actor_id, args.org_id)
    if args.command == "bootstrap-web-admin":
        return bootstrap_web_admin(args.actor_id, args.org_id, args.login_name)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
