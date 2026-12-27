#!/usr/bin/env python3
"""周期工作的宿主定时入口（系统定时器调它，不由人手工 tick）。

为什么单独一个脚本、不走 MCP：
  定时器不该持有一把长期有效的 AI 凭据。它要的只是「按服务端时钟判定到期并生成」，
  而鉴权与派工权在规则建立时就已经由项目负责人在 MCP 侧授权过了。
  所以这里用**服务身份**跑服务层函数，不冒用 Owner、不新开 API。

脚本确实持有数据库连接串——这一点如实说明，不含糊：
  它需要连库才能在工作线程里跑，且不走 HTTP（服务端 API 没有对应的内部调用入口，
  临时加一个就是给「定时器」开第二个写入口，权限与审计要再写一遍）。
  但它**不自己拼 SQL**：所有判定与落库都调 cube.periodic.generate_due，
  也就是 MCP 路径调的同一个函数。门禁（合同校验、成员补授、能力用版、
  独立审核、试用到期）全在那一层，脚本改坏了也绕过不了。

  鉴权上它用**服务身份**（CUBE_PERIODIC_ACTOR，组织内的一个 agent 身份，
  非管理员、非 Owner）。派工权在**建规则那一刻**已经由项目负责人在 MCP 侧授权过；
  定时器只是执行已批准的规则，不新授予任何权限。

用法（由 systemd timer 每 30 秒调用）：
    python scripts/periodic_runner.py

退出码：
    0  正常（无论是否生成了轮次）
    1  有规则出错（原因已写进轮次 note，这里只报数量）

设计取舍：**一次失败不影响其它规则**。某条规则合同不完整，只让它自己停，
不让整个企业的周期工作跟着停。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _load_env() -> None:
    """读 .env（与 deploy 脚本同一套口径，不另造配置源）。"""
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _check_actor(engine, actor_id: str, org: str) -> str | None:
    """定时器主体是否可用。返回 None 表示可用，否则返回可读的原因。

    三条都查，缺一条都会导致「跑不起来但看不出为什么」：
    - 身份存在（不存在：内置身份没建出来，或覆盖变量写错了）
    - 属于本组织（跨组织身份不能替本企业派工）
    - 处于启用状态（被停用就该停止生成）

    停用后周期生成停止、在途任务不受影响 —— 这里只拦新生成，不动已有任务。
    """
    from sqlalchemy import text
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT actor_id, organization_id, kind, name, active "
                 "FROM actors WHERE actor_id = :a"),
            {"a": actor_id},
        ).one_or_none()
    if row is None:
        return ("身份不存在（%s）。内置调度身份应随初始化自动创建；"
                "若是覆盖变量写错，请核对 CUBE_PERIODIC_ACTOR。" % actor_id)
    if row.organization_id != org:
        return ("身份不属于本企业（该身份属于 %s，本定时器服务 %s）。"
                % (row.organization_id, org))
    if not row.active:
        return "身份已停用（%s / %s）。恢复启用后周期生成从未来规则继续。" % (row.actor_id, row.name)
    return None


def main() -> int:
    _load_env()
    from cube.auth import Principal
    from cube.periodic import generate_due
    from cube.store import get_engine, init_schema, transaction

    url = os.environ.get("CUBE_DATABASE_URL")
    if not url:
        print("CUBE_DATABASE_URL 未配置", file=sys.stderr)
        return 1
    engine = get_engine(url)
    init_schema(engine)

    org = os.environ.get("CUBE_PERIODIC_ORG")
    if not org:
        print("CUBE_PERIODIC_ORG 未配置（定时器要知道服务哪个企业）", file=sys.stderr)
        return 1

    # 主体身份：默认用随实例自动创建的内置调度身份，
    # CUBE_PERIODIC_ACTOR 只作为显式覆盖入口（应急用）。
    #
    # 为什么默认不再要求人工配：原来两个环境变量都必须手工填一个需要人先去建的身份，
    # 现役就是这样缺了身份、定时器每 tick 被拒。内置身份随初始化自动存在，
    # 定时器按组织算出它的 id，不需要谁记得建。
    from cube.setup import scheduler_actor_id
    actor = os.environ.get("CUBE_PERIODIC_ACTOR") or scheduler_actor_id(org)

    # 兜底：内置身份该由初始化（ensure_standard_workstations）与迁移建出来，
    # 但这两条都可能没跑到（例如组织是自助注册刚建的、还没走初始化）。
    # 所以这里幂等补一次 —— 建的是**它自己**，不是规则、不是任务、不是权限，
    # 不属于「决定权」。补完仍然要过下面那道校验。
    with transaction(engine) as conn:
        from cube.setup import ensure_system_scheduler
        from cube.auth import Principal as _P
        # 用一个只带组织信息的最小主体去建；ensure_system_scheduler 只读 organization_id，
        # 不看也不写调用者权限，所以这里不冒用任何人的身份。
        ensure_system_scheduler(conn, _P(actor_id="", organization_id=org,
                                         kind="agent", is_admin=False))

    # ★ 构造主体前必须显式校验（2026-12-03 评审核出）：
    #   原来这里直接拿环境变量构造 Principal，全文没有任何 actors 查询。
    #   _require_assignable_actor 校验的是「被指派的任务执行人/审核人」，
    #   不覆盖定时器自身主体。所以身份不存在、不属本组织或已停用时，
    #   真正拦住它的只有 periodic_rounds.generated_by 的外键违例 ——
    #   fail-closed 但没有可读原因，人看不出发生了什么。
    #   这里把校验显式做在前面，退出原因可读。
    problem = _check_actor(engine, actor, org)
    if problem:
        print("定时器主体不可用：%s" % problem, file=sys.stderr)
        print("  主体 actor_id=%s  企业=%s" % (actor, org), file=sys.stderr)
        print("  不降级为管理员或 Owner —— 主体无效就是不能生成。", file=sys.stderr)
        return 1

    # 服务身份：组织内一个专用的系统执行体。
    # 它不是 Owner、不是管理员，权限只在「按已批准规则生成」这一件事上，
    # 具体能不能生成由规则本身的授权、项目权限与合同校验决定。
    principal = Principal(actor_id=actor, organization_id=org,
                          kind="agent", is_admin=False, auth_method="bearer")

    errors = 0
    with transaction(engine) as conn:
        # ★ 试用到期实例上不得写业务数据（2026-12-03 评审核出）。
        #   MCP 路径每个写工具都过 trial.assert_write_allowed，runner 这条路没有 ——
        #   不一致就是漏洞：试用到期后定时器照样在建任务。
        #   门禁要跟写入口同源，不能因为「这是脚本」就松一档。
        from cube.trial import assert_write_allowed
        assert_write_allowed(conn, org, managed=os.environ.get("CUBE_TRIAL_MANAGED", "false").strip().lower() in ("1", "true", "yes", "on"))
        result = generate_due(conn, principal)
        for item in result.get("works", []):
            if item.get("error"):
                errors += 1
                print("ERR  %s  %s" % (item.get("name"), item["error"]),
                      file=sys.stderr)
            elif item.get("generated"):
                print("GEN  %s  第 %s 轮  %s 条任务"
                      % (item.get("name"), item.get("round_no"),
                         len(item.get("task_ids") or [])))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
