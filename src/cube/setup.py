"""公司首次使用初始化（v1.0.7｜总控 #463/#issuecomment-6281451747）。

**产品口径（Owner 明确，写死在这里免得实现时又漂移）：**

- **员工**＝实际负责的人或独立 AI 身份；**工位**＝可长期承担的职责；**工具连接**＝这个身份使用的客户端。
  人的 Codex/WorkBuddy 等多个工具**仍是同一个人**，不能每装一个工具就造一个 AI 员工；
  真正独立工作的服务器 AI 才按独立 AI 登记。
- 默认提供 **总控 / 执行 / 独立评审** 三个工位模板，职责与最低工作标准给出**可编辑初值**。
  这是推荐起步方案，可复用、改名、增减，**不是强制所有公司固定 3 工位**。
- **不预填「员工总数/工位总数」再造对应空记录。** 用户登记真实参与者并选择承担的工位，
  系统按**真实有效记录**统计数量；一个员工可兼岗，一个工位可多人承担。
  **不能规定 3 工位就必须 3 员工。**
- **总控**是明确的工作职责与**当前负责人**，不是选一个工具厂商品牌就自动成立。
  唯一当前总控，可合法换人并保留历史，不新造调度中心。
- 审核独立性沿现有服务端规则：评审人不得与作者/执行者同身份或同代理链。
  岗位可以兼任，**不允许同一实际执行 AI 换账号/工具冒充独立评审**。

**三条硬约束（都在本模块里落实，不靠前端自觉）：**

1. 模板**只有确认后才落库**；反复打开/刷新/重试**不得**重复建同名模板或重复关系。
2. 进度可保存、刷新/退出后可继续、允许回头改；已完成的资料和合法分工**不能被重新初始化覆盖**。
3. 「已签发连接 / 复制了指令 / tools 列表可见」**不等于**业务接通。
   只有该身份**真的通过工具**做过真实动作（读自己的待办、领任务、提交成果…）才算验证。
   没有自动可证记录时**诚实显示待验证**并给出操作方法，不建心跳监控平台，不伪造已连接。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from . import accounts as accounts_mod
from . import employees as emp_mod
from . import workstation as ws_mod
from .auth import (
    CubeError,
    Principal,
    audit,
    new_id,
    require_browser_admin,
    require_org_admin,
)

# ---------------------------------------------------------------- 工位模板

# 内置常量，**不是数据库记录**。只有管理员在向导里确认后才落库成真实工位。
# 职责与工作标准是「可编辑初值」：确认前可以改，确认后仍可按现有工位编辑接口修订。
WORKSTATION_TEMPLATES: list[dict[str, Any]] = [
    {
        "key": "lead",
        "name": "总控",
        "responsibility": (
            "把老板的一个工作目标变成可评审、可分派、可验收的任务合同，并盯到闭环："
            "定方向、拆任务、派工、把关验收、盯住进度与依赖。"
        ),
        "work_standard": (
            "1. 先把目标写清楚再派工：谁做、做成什么样算合格、依据是什么。"
            "缺一项就去问授权方，别自己替人决定。\n"
            "2. 派工必须指定一个**真正独立**的审核人；执行的人不能审自己的成果。\n"
            "3. 需求变了走变更，只重审受影响的部分，不推翻重做。\n"
            "4. 汇报只说真实结果：做了什么、证据在哪、还差什么。\n"
            "5. 负责人已经明确同意后，可以用负责人绑定的工具连接把谈定的内容"
            "录入系统并推进；**没有真实同意不要代做，也不要把代做说成负责人本人确认**。"
        ),
        "skills": [],
    },
    {
        "key": "executor",
        "name": "执行",
        "responsibility": (
            "按任务要求产出成果并提交原件：写稿、编码、调研、交付文档等具体工作。"
        ),
        "work_standard": (
            "1. 开工前把任务要求读完，验收依据逐条对照；要求没写全的先提问，别猜着做。\n"
            "2. 干活过程在外部工具里做；计划魔方社区版里只存进展、提问和成果原件。\n"
            "3. 提交前自检两条：逐条对照验收依据；全文再扫一遍有无敏感信息。\n"
            "4. 信息不足就提问，不要用「先做着」掩盖不确定。"
        ),
        "skills": [],
    },
    {
        "key": "reviewer",
        "name": "独立评审",
        "responsibility": (
            "按证据独立判定成果是否达标：通过，或给出可执行地退回。"
        ),
        "work_standard": (
            "1. 只看提交上来的原件和依据，不采信执行者的口头说明。\n"
            "2. 不合格就写清楚哪一条不达标、怎么改才能过，别只说「不行」。\n"
            "3. 你是独立评审：执行过这份成果的人不能审它。\n"
            "4. 通过与退回都要留下可复核的判断依据。"
        ),
        "skills": [],
    },
    {
        "key": "knowledge_admin",
        "name": "知识管理员",
        "responsibility": (
            "维护公司知识库的有效版本与来源：发现写错、过期与重复，提出更正候选，"
            "把权威来源说清楚；不替公司做经营决策。"
        ),
        "work_standard": (
            "1. 按变化或反馈发现缺口 → 定位条目与权威来源 → 判定重复/过期/冲突。\n"
            "2. 低风险可自主做：分类整理、补充检索词、补充可核实来源；这些都不改变知识的实际含义，也不扩大访问权限。\n"
            "3. 含义变更走提案：同条提新版候选并写清来源，由**另一位独立有权身份**确认；不覆盖历史版本，不删除原件。\n"
            "4. 你不能确认自己提出的候选；同一代理链也不行。\n"
            "5. 确认后回读检索验证：新人用正常问法能不能搜到、能不能拿到当前有效正文。\n"
            "6. 权威来源冲突、证据不足、超出授权、新经营决策，或没有独立确认人时，整理成一份问题清单交真人裁决，不要逐条空问。\n"
            "7. 岗位标准权限（Owner 2026-12-26）：经合法管理员授予本岗位且在岗时，按现有服务端规则获得公司知识确认及普通项目负责人本人/同链提案的独立转办确认权；离岗/停用立即失效，不派生撤回、转授权、企业管理，不穿透受限/私人空间，不撤销独立显式授权。"
        ),
        "skills": [],
    },
    {
        # 2026-11-27 补：这个工位原先只在 guides.ROLE_SOPS 里有，代码模板里没有。
        # 后果是「代码模板」与「角色 SOP」两套不同源：库里能建出来（靠手工/旧数据），
        # 但新企业初始化时不会自动建，读工位时也读不到它的 SOP。
        "key": "product_experience",
        "name": "内部产品体验官",
        "responsibility": (
            "系统地试用计划魔方社区版本身：按真实用户的方式走一遍（建计划、派活、干活、交成果、"
            "审核、查知识），发现哪里用着别扭、哪里会让人误解、哪里缺功能，并写成可执行的任务。"
            "这是**我们自用的内部岗位**，不是对外的客户岗位。"
        ),
        "work_standard": (
            "1. 按真实用户身份走完整流程，不用管理员视角抄近路。\n"
            "2. 每个问题写成可复现的记录：在哪个页面、做了什么操作、期望看到什么、实际看到什么、影响什么判断。\n"
            "3. 不写「我觉得这里不好」这类意见——那不是可执行的输入。\n"
            "4. 发现的问题按影响排序：会让用户做错事的优先，只是不好看的靠后。\n"
            "5. 自己不是修的人：把问题写成任务，交总控安排；不直接改代码。\n"
            "6. 该岗位当前尚未真正发挥作用（挂着但没人在按它做事），在它能产生价值前如实标注这一点。"
        ),
        "skills": [],
    },
]

TEMPLATE_KEYS = tuple(t["key"] for t in WORKSTATION_TEMPLATES)

# 向导步骤顺序。进度按步骤存，可回头改。
SETUP_STEPS = ("company", "employees", "workstations", "lead", "verify", "finish")

STEP_LABELS = {
    "company": "公司信息",
    "employees": "登记员工",
    "workstations": "安排工位",
    "lead": "指定总控与工具接入",
    "verify": "检查准备情况",
    "finish": "完成并继续",
}

# 「这个身份真的通过工具动过手」的可证动作。
# 只读调用由 MCP 层记 mcp_read 审计（见 mcp_server._run），
# 写动作本来就有审计。两者都带 auth_method='bearer'，网页会话不算。
BEARER_ACTIVITY_ACTIONS = (
    "mcp_read",
    "claim_review", "claim_task", "save_progress", "submit_result", "review_submission",
    "grant_capability_management", "revoke_capability_management",
    "ask_question", "answer_question", "handover", "resume_task", "assign",
    "cancel_task", "review_plan", "publish_draft", "create_draft",
    "propose_knowledge_candidate", "confirm_knowledge_candidate",
    "reject_knowledge_candidate", "save_personal_note", "upload_evidence",
    "view_evidence", "create_employee", "update_employee", "create_workstation",
    "update_workstation", "assign_workstation", "revoke_workstation",
    "handover_workstation", "issue_credential", "revoke_credential",
    "revoke_connection", "add_project_member", "revoke_project_member",
    "create_project_change", "edit_project_change", "apply_project_change",
    "set_draft_reviewer", "edit_draft", "grant_knowledge", "revoke_knowledge",
    "set_knowledge_aliases", "change_password", "logout",
    # v1.1.3：新增 MCP 写工具 create_knowledge_space。
    # 它是真实写动作（建了知识空间），与既有写动作同口径计入「已验证」。
    "create_knowledge_space",
)


# ---------------------------------------------------------------- 内部工具


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _steps_of(conn: Any, org_id: str) -> dict:
    row = conn.execute(
        text("SELECT steps FROM company_setup WHERE organization_id = :o"), {"o": org_id}
    ).one_or_none()
    if row is None:
        return {}
    return row.steps or {}


def _ensure_setup(conn: Any, principal: Principal) -> str:
    """首次进入时建一行进度记录。已存在就原样返回，不重置。"""
    row = conn.execute(
        text("SELECT setup_id FROM company_setup WHERE organization_id = :o"),
        {"o": principal.organization_id},
    ).one_or_none()
    if row is not None:
        return row.setup_id
    setup_id = new_id("setup")
    conn.execute(
        text(
            "INSERT INTO company_setup (setup_id, organization_id, current_step, steps, updated_by) "
            "VALUES (:s, :o, 'company', CAST(:st AS jsonb), :by) "
            "ON CONFLICT (organization_id) DO NOTHING"
        ),
        {"s": setup_id, "o": principal.organization_id,
         "st": json.dumps({}, ensure_ascii=False), "by": principal.actor_id},
    )
    row = conn.execute(
        text("SELECT setup_id FROM company_setup WHERE organization_id = :o"),
        {"o": principal.organization_id},
    ).one_or_none()
    return row.setup_id if row is not None else setup_id


def _write_steps(conn: Any, principal: Principal, steps: dict, current_step: str | None = None) -> None:
    conn.execute(
        text(
            "UPDATE company_setup SET steps = CAST(:st AS jsonb), "
            "current_step = COALESCE(:cs, current_step), updated_at = now(), updated_by = :by "
            "WHERE organization_id = :o"
        ),
        {"st": json.dumps(steps, ensure_ascii=False), "cs": current_step,
         "by": principal.actor_id, "o": principal.organization_id},
    )


# ---------------------------------------------------------------- 总控


def get_lead(conn: Any, org_id: str) -> dict | None:
    """当前总控负责人。唯一活跃那一条就是「当前总控」。"""
    row = conn.execute(
        text(
            "SELECT l.lead_id, l.actor_id, l.appointed_at, l.source, l.note, a.name "
            "FROM org_leads l JOIN actors a ON a.actor_id = l.actor_id "
            "WHERE l.organization_id = :o AND l.revoked_at IS NULL "
            "ORDER BY l.appointed_at DESC LIMIT 1"
        ),
        {"o": org_id},
    ).one_or_none()
    if row is None:
        return None
    return {
        "lead_id": row.lead_id,
        "actor_id": row.actor_id,
        "name": row.name,
        "appointed_at": row.appointed_at.isoformat() if row.appointed_at else None,
        "source": row.source,
        "note": row.note,
    }


def lead_history(conn: Any, org_id: str, limit: int = 20) -> list[dict]:
    """换人保留历史：历任总控都在这里，只是不再是「当前」。"""
    rows = conn.execute(
        text(
            "SELECT l.lead_id, l.actor_id, l.appointed_at, l.revoked_at, l.source, l.note, a.name "
            "FROM org_leads l JOIN actors a ON a.actor_id = l.actor_id "
            "WHERE l.organization_id = :o ORDER BY l.appointed_at DESC LIMIT :lim"
        ),
        {"o": org_id, "lim": limit},
    ).all()
    return [
        {
            "lead_id": r.lead_id, "actor_id": r.actor_id, "name": r.name,
            "appointed_at": r.appointed_at.isoformat() if r.appointed_at else None,
            "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
            "source": r.source, "note": r.note,
        }
        for r in rows
    ]


def set_lead(conn: Any, principal: Principal, actor_id: str, note: str | None = None) -> dict:
    """指定当前总控。唯一当前；换人时旧行撤销保留，不删历史。"""
    require_org_admin(principal, "指定总控")

    target = conn.execute(
        text("SELECT organization_id, kind, active, name FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if target is None:
        raise CubeError("NOT_FOUND", "该员工不存在")
    if target.organization_id != principal.organization_id:
        raise CubeError("FORBIDDEN", "该员工不属本公司")
    if not target.active:
        raise CubeError("FORBIDDEN", "该员工已停用，不能当总控")

    previous = get_lead(conn, principal.organization_id)
    if previous and previous["actor_id"] == actor_id:
        # 重复点「设为总控」不产生第二条历史，也不动数据
        return {"actor_id": actor_id, "name": target.name, "changed": False,
                "previous": previous}

    conn.execute(
        text("UPDATE org_leads SET revoked_at = now() "
             "WHERE organization_id = :o AND revoked_at IS NULL"),
        {"o": principal.organization_id},
    )
    lead_id = new_id("lead")
    conn.execute(
        text(
            "INSERT INTO org_leads (lead_id, organization_id, actor_id, appointed_by, source, note) "
            "VALUES (:l, :o, :a, :by, 'setup_wizard', :n)"
        ),
        {"l": lead_id, "o": principal.organization_id, "a": actor_id,
         "by": principal.actor_id, "n": (note or "").strip() or None},
    )
    audit(conn, principal, "set_lead", lead_id,
          {"actor_id": actor_id,
           "previous": previous["actor_id"] if previous else None})
    return {
        "actor_id": actor_id, "name": target.name, "changed": True,
        "previous": previous["actor_id"] if previous else None,
        "lead_id": lead_id,
    }


# ---------------------------------------------------------------- 员工登记（幂等）


def register_employee(
    conn: Any,
    principal: Principal,
    client_key: str,
    name: str,
    kind: str,
    capability: str | None = None,
    login_name: str | None = None,
    temp_password: str | None = None,
    browser_admin: bool = False,
    reuse_actor_id: str | None = None,
) -> dict:
    """登记一个员工，**同一个 client_key 只会建一次**。

    幂等台账放在 company_setup.steps 里（向导自己的账），不是第二份员工名单：
    事实仍然只有 actors 一份，这里只记「这个操作编号建出来的是哪个 actor」。

    为什么必须有：向导的「重复点击 / 请求超时后重试」会重复发同一个操作编号。
    没有台账就会造出一批登不进去的影子员工（真人不带登录名时尤其明显）。

    **同名的人不是同一个人。**
    真实公司里同名员工是常态（两个「张伟」），所以服务端**不再按姓名静默合并**。
    幂等只由「同一个操作编号」保证；不同操作编号 = 不同的人，各有唯一 actor_id。
    要复用**已有的某个员工**，必须由调用方**明确指定** `reuse_actor_id`，
    服务端再校验它确实属于本公司、启用中、且姓名与类型对得上——不猜、不按名字挑一个。

    权限口径与既有员工管理保持一致：登记员工属于**账号管理**，
    只认网页登录的管理员会话（`require_browser_admin`），不因为新端点而放宽。
    工位与总控属于组织管理，走 `require_org_admin`。
    """
    require_browser_admin(principal)

    key = (client_key or "").strip()
    if not key:
        raise CubeError("INVALID_ARGUMENT", "缺少操作编号（client_key）")
    if len(key) > 64:
        raise CubeError("INVALID_ARGUMENT", "操作编号过长")

    _ensure_setup(conn, principal)
    steps = _steps_of(conn, principal.organization_id)
    employees_step = steps.setdefault("employees", {})
    entries = employees_step.setdefault("entries", {})

    existing = entries.get(key)
    if existing:
        row = conn.execute(
            text("SELECT actor_id, name, kind, active FROM actors WHERE actor_id = :a"),
            {"a": existing},
        ).one_or_none()
        if row is not None:
            return {"actor_id": row.actor_id, "name": row.name, "kind": row.kind,
                    "active": row.active, "created": False, "client_key": key}
        # 员工已被物理删（不该发生），清掉台账重建
        entries.pop(key, None)

    clean_name = (name or "").strip()
    if not clean_name:
        raise CubeError("INVALID_ARGUMENT", "姓名不能为空")

    if reuse_actor_id:
        # 明确复用某个已有员工：不建新的，只补账号。
        target = conn.execute(
            text("SELECT actor_id, name, kind, active FROM actors "
                 "WHERE actor_id = :a AND organization_id = :o"),
            {"a": reuse_actor_id, "o": principal.organization_id},
        ).one_or_none()
        if target is None:
            raise CubeError("NOT_FOUND", "要复用的员工不存在或不属于本公司")
        if not target.active:
            raise CubeError("FORBIDDEN", "要复用的员工已停用")
        if target.name != clean_name or target.kind != kind:
            raise CubeError(
                "INVALID_ARGUMENT",
                "要复用的员工与这次填写的姓名或类型不一致，请核对后再选",
            )
        entries[key] = target.actor_id
        employees_step["entries"] = entries
        steps["employees"] = employees_step
        _write_steps(conn, principal, steps)
        # 这次带了登录信息、但这个人还没有账号 → 给他补开。
        # 「登记了人却登不进去」比「没开账号」更糟。
        account_created = False
        if kind == "human" and login_name and temp_password:
            has_account = conn.execute(
                text("SELECT 1 FROM human_accounts WHERE actor_id = :a"),
                {"a": target.actor_id},
            ).one_or_none()
            if has_account is None:
                accounts_mod.create_human_account(
                    conn, principal, target.actor_id, login_name, temp_password,
                    browser_admin=False, must_change_pw=True,
                )
                account_created = True
        return {"actor_id": target.actor_id, "name": target.name, "kind": target.kind,
                "active": target.active, "created": False, "reused": True,
                "reused_by_choice": True, "account_created": account_created,
                "client_key": key}

    # 同名的人在库里（可能是另一个人）：**照建不误**，各自唯一 actor_id。
    # 想复用哪一个由用户明确选择（reuse_actor_id），不按名字替用户做决定。
    same_name = conn.execute(
        text("SELECT actor_id FROM actors "
             "WHERE organization_id = :o AND name = :n AND kind = :k AND active = TRUE "
             "ORDER BY created_at"),
        {"o": principal.organization_id, "n": clean_name, "k": kind},
    ).all()

    res = emp_mod.create_employee(
        conn, principal, name, kind, capability, login_name, temp_password, browser_admin
    )
    entries[key] = res["actor_id"]
    employees_step["entries"] = entries
    steps["employees"] = employees_step
    _write_steps(conn, principal, steps)
    res = dict(res)
    res["created"] = True
    res["client_key"] = key
    # 同名但没有明确选择复用 → 告诉前端「库里有同名的人」，让用户自己选，
    # 而不是静默合并或静默新建成影子员工。
    if same_name:
        res["same_name_actors"] = [r.actor_id for r in same_name]
    return res


# ---------------------------------------------------------------- 工位模板落库（幂等）


def ensure_org_config(conn: Any, principal: Principal) -> dict:
    """把业务配置默认值播种到**这个企业**（幂等）。

    为什么要这个（2026-11-27 加）：
      app_settings 原先是全局一张表、不分企业，改配置会串企业。
      加了 organization_id 之后，**每个企业都要有自己的那一份**，
      否则新企业的配置是空的（虽然读的时候有 FALLBACK 兜底，但后台看不到"来源是配置表"）。

    与 ensure_standard_workstations 分开是因为职责不同：
    一个是岗位，一个是配置。分开之后各自能单独重跑。
    """
    from . import config_store

    return config_store.ensure_seed(conn, principal.organization_id)

# ── 系统调度员（2026-12-03，COMMUNITY-EXAMPLE）──────────────────────
#
# 为什么要有这个内置身份：
#   周期生成定时器要替公司建任务（派工）。派工是管理动作，管理动作不能没人负责。
#   原来这个身份只在隔离库里手工建过，现役 actors 表里是 0 行 ⇒ 部署后定时器
#   每 tick 都被 _require_assignable_actor 拒绝，周期工作一轮都生成不出来。
#   根因不是某次部署漏了步骤，是产品没有「运行必需的身份自动存在」这个机制：
#   setup.py 全文没有任何 INSERT INTO actors，安装器也只建表。
#
# 为什么不叫它「员工」：
#   它与现役 ops-cli 同理：只做系统动作，不承担工位、不领任务、不发凭据。
#   权限是组织普通成员 —— 够它按已批准的规则生成任务，不够它建规则或改规则。
#
# actor_id 为什么按组织派生：
#   actors.actor_id 是全局主键，而 organization_id 是 NOT NULL。
#   多企业模式下固定一个 id 会主键冲突（ops-cli 就是这样，只能单组织用）。
#   派生规则稳定、不含随机与时间，所以定时器能自己算出该用哪个身份。
SCHEDULER_ID_PREFIX = "sys-scheduler-"
SCHEDULER_NAME = "系统调度员"


def scheduler_actor_id(organization_id: str) -> str:
    """内置调度身份的 actor_id。稳定可预测，定时器按组织算出它。"""
    return SCHEDULER_ID_PREFIX + organization_id


def ensure_system_scheduler(conn: Any, principal: Principal) -> dict:
    """幂等建出本企业的内置调度身份。

    三条硬约束：
    1. **幂等**：重复初始化不产生第二条；已存在则原样返回，不覆盖企业做过的调整
       （比如企业把它改名或停用了，初始化不该把它改回去）。
    2. **只给组织普通成员**：不建 admin、不建 project_publisher。
       它要的是「读得到能力引用」，不是「能改规则」。
    3. **不是管理员、不是项目负责人**：所以它建不了规则、改不了规则、停不了规则。
       派工权在项目负责人建规则那一刻就授权完了，定时器只是执行。
    """
    org = principal.organization_id
    actor_id = scheduler_actor_id(org)
    existing = conn.execute(
        text("SELECT actor_id, active, name FROM actors WHERE actor_id = :a"),
        {"a": actor_id},
    ).one_or_none()
    if existing is not None:
        return {"actor_id": actor_id, "created": False, "active": existing.active,
                "name": existing.name}
    conn.execute(
        text("INSERT INTO actors (actor_id, organization_id, kind, name, active) "
             "VALUES (:a, :o, 'agent', :n, TRUE) ON CONFLICT (actor_id) DO NOTHING"),
        {"a": actor_id, "o": org, "n": SCHEDULER_NAME},
    )
    # 组织普通成员授权。granted_by 必须指向一个真实 actor（外键），
    # 用本企业最早的真人；没有真人的组织不建授权 —— 宁可不建，也不要插 NULL 撞外键。
    granter = conn.execute(
        text("SELECT actor_id FROM actors WHERE organization_id = :o AND kind = 'human' "
             "ORDER BY created_at LIMIT 1"),
        {"o": org},
    ).scalar()
    if granter is not None:
        conn.execute(
            text("INSERT INTO access_grants (grant_id, actor_id, organization_id, role, granted_by) "
                 "VALUES (:g, :a, :o, 'member', :by) ON CONFLICT (grant_id) DO NOTHING"),
            {"g": "grant-" + actor_id, "a": actor_id, "o": org, "by": granter},
        )
    return {"actor_id": actor_id, "created": True, "active": True, "name": SCHEDULER_NAME}



def ensure_standard_workstations(conn: Any, principal: Principal) -> dict:
    """把全部标准工位一次建齐（幂等）。**新企业初始化时应当调它。**

    为什么要有这个（2026-11-27 修的根）：
      原先 `apply_workstation_templates` 只建「调用方传进来的」那几个模板。
      于是新企业初始化时建几个工位，完全取决于调用方记得传几个——
      现役就是这样漏掉了「知识管理员」：代码里有模板，库里没建出来。

    这条把「标准工位」从「调用方记得传」变成「初始化就该有」。
    幂等：已存在的（同 organization_id + template_key）跳过，不覆盖已有档案。
    """
    from .capabilities import lock_organization

    require_org_admin(principal, "安排标准工位")
    lock_organization(conn, principal.organization_id)
    items = [{"template_key": t["key"]} for t in WORKSTATION_TEMPLATES]
    result = apply_workstation_templates(conn, principal, items)

    # 2026-11-27 加：建完工位，顺手把**通用层能力件**挂上。
    #
    # 为什么必须步骤：新企业开通后有工位但没能力件（实测 org-pwtest 是 0 条），
    # 上岗第③步「读工位」只能读到职责几个字、读不到方法 —— 写文档解决不了，
    # 得让内容先存在。
    #
    # 幂等：按本企业平台稳定键复用，兼容历史按标题派生的编号；
    # 挂载按 (workstation_id, capability_id) 主键查重。
    attached = _attach_common_capabilities(conn, principal)
    result["capabilities"] = attached

    # 2026-11-27 加：顺手建一个公司知识空间。
    # 为什么：实测新企业有 0 个知识空间，上岗第⑤步「搜知识」搜出来一片空白，
    # 用户会以为是权限问题或系统坏了。有一个空空间至少能区分
    # 「空间在但没内容」与「根本没权限」。
    # **只建空空间，不预置任何内容** —— 塞假知识比没有更糟。
    result["knowledge_space"] = _ensure_company_space(conn, principal)

    # 2026-12-03 加：顺手建内置的系统调度身份。
    #
    # 为什么挂在这里而不是另开一个接口：这条函数的定位就是「新企业初始化时应当调它」，
    # 而周期生成定时器需要一个主体身份才能跑。没有它，部署后定时器每 tick 被拒、
    # 周期工作一轮都生成不出来（实测踩过）。
    #
    # 为什么迁移不够：迁移只在 init_schema 时跑，抓得到「升级前已存在的组织」，
    # 抓不到「之后才建的新组织」（自助注册、安装器都是先建组织再跑业务）。
    # 所以这里补上，迁移负责老实例，两层都不用手工。
    result["system_scheduler"] = ensure_system_scheduler(conn, principal)
    return result


def _ensure_company_space(conn: Any, principal: Principal) -> dict:
    """建一个公司知识空间（幂等）。返回 space_id。

    **不预置内容**：新企业的知识库应该是空的，等他们自己写。
    预置别人的经验进去，会把「别人怎么做的」当成「我们的规定」，那更糟。
    """
    org = principal.organization_id
    name = "公司知识"

    exists = conn.execute(
        text("SELECT space_id FROM knowledge_spaces "
             "WHERE organization_id = :o AND space_type = 'company' AND name = :n"),
        {"o": org, "n": name},
    ).one_or_none()
    if exists is not None:
        return {"space_id": exists.space_id, "created": False}

    from .auth import new_id

    sid = new_id("kspace")
    conn.execute(
        text(
            """
            INSERT INTO knowledge_spaces
                (space_id, organization_id, name, space_type, owner_actor_id)
            VALUES (:s, :o, :n, 'company', :a)
            """
        ),
        {"s": sid, "o": org, "n": name, "a": principal.actor_id},
    )
    return {"space_id": sid, "created": True}


def _attach_common_capabilities(conn: Any, principal: Principal) -> dict:
    """把通用层 5 条挂到这个企业的每个标准工位上。幂等。

    返回：{'created': n, 'reused': n, 'links': n}
    """
    import hashlib

    from . import capabilities
    from .capability_templates import COMMON_CAPABILITIES

    org = principal.organization_id
    created = 0
    reused = 0

    # 这个企业现有的工位（标准工位 + 自定义工位都挂 —— 通用能力就是「所有工位都要会」）
    wss = conn.execute(
        text("SELECT workstation_id FROM workstations "
             "WHERE organization_id = :o AND active = TRUE"), {"o": org},
    ).all()

    for order, cap in enumerate(COMMON_CAPABILITIES, 1):
        title = cap["title"]
        # capability_id 用「企业 + 标题」派生：同一企业重复调用得到同一个 id，
        # 天然幂等；不同企业各自独立。
        cid = "cap-" + hashlib.sha256(
            ("%s|%s" % (org, title)).encode("utf-8")).hexdigest()[:16]

        cid, was_created = capabilities.seed_common(conn, principal, cid, cap["stable_key"], cap)
        if was_created:
            created += 1
        else:
            reused += 1

        # 挂到每个工位：position 用 0.1、0.2… 排在最前（通用层先于岗位层）
        for w in wss:
            conn.execute(
                text(
                    "INSERT INTO workstation_capabilities "
                        "(workstation_id, capability_id, position) "
                    "VALUES (:w, :c, :p) ON CONFLICT DO NOTHING"
                ),
                {"w": w.workstation_id, "c": cid, "p": float(order) / 10.0},
            )

    links = conn.execute(
        text("SELECT count(*) FROM workstation_capabilities wc "
             "JOIN capabilities c ON c.capability_id = wc.capability_id "
             "WHERE c.organization_id = :o"), {"o": org},
    ).scalar()

    return {"created": created, "reused": reused, "links": int(links or 0),
            "workstations": len(wss)}


def apply_workstation_templates(
    conn: Any, principal: Principal, items: list[dict]
) -> dict:
    """确认采用的工位模板并落库。**同一个 template_key 只会建一次**。

    防重复靠 workstations.template_key 的唯一索引（库级），不靠应用层先查——
    先查在并发下会漏。

    **「用户明确编辑保存」必须真的落库。**
    已存在的工位：这次提交的名称/职责/工作标准按**用户保存的值**写回
    （与旧档案不同才写，没改就不动），承担人按本次勾选做差异：
    该加的加、**该撤的撤**——只动这个工位的承担关系，不连带撤这个人在
    其他项目/工位上的资格。

    「初始化重试不自动覆盖历史」与「用户明确编辑保存」是**两件事**：
    模板落库本身幂等（不重复建工位），但**已采用工位上的编辑是真编辑**，要生效。
    """
    require_org_admin(principal, "安排工位")

    created: list[dict] = []
    reused: list[dict] = []
    updated: list[dict] = []
    assigned: list[dict] = []
    already: list[dict] = []
    revoked: list[dict] = []

    for item in items or []:
        tkey = (item.get("template_key") or "").strip()
        if tkey not in TEMPLATE_KEYS:
            raise CubeError("INVALID_ARGUMENT", f"未知的工位模板：{tkey or '(空)'}")
        tpl = next(t for t in WORKSTATION_TEMPLATES if t["key"] == tkey)

        # 「调用方明确给了什么」与「模板初值」必须分开：
        # 没给（None）= 这次不碰这个字段；给了 = 用户明确保存的值，写回。
        raw_name = item.get("name")
        raw_resp = item.get("responsibility")
        raw_std = item.get("work_standard")
        name = (raw_name or tpl["name"]).strip() or tpl["name"]
        responsibility = (raw_resp or tpl["responsibility"]).strip()
        work_standard = raw_std if raw_std is not None else tpl["work_standard"]
        skills = item.get("skills")
        if skills is None:
            skills = list(tpl["skills"])

        row = conn.execute(
            text("SELECT workstation_id, name FROM workstations "
                 "WHERE organization_id = :o AND template_key = :k"),
            {"o": principal.organization_id, "k": tkey},
        ).one_or_none()

        if row is None:
            ws = ws_mod.create_workstation(
                conn, principal, name, responsibility, work_standard, skills, None,
                template_key=tkey,
            )
            wid = ws["workstation_id"]
            if ws.get("created"):
                created.append({"template_key": tkey, "workstation_id": wid,
                                "name": ws["name"]})
            else:
                # 并发下另一个请求已经建好了同一个模板：复用，不重复建
                reused.append({"template_key": tkey, "workstation_id": wid,
                               "name": ws["name"]})
        else:
            wid = row.workstation_id
            reused.append({"template_key": tkey, "workstation_id": wid, "name": row.name})
            # 已采用工位：把用户**明确保存**的档案写回。
            # 只写**调用方明确给了**且与当前不同的字段：
            # 没给的字段不碰（重试不覆盖已被合法修订过的档案），
            # 给了且不同才写（用户明确编辑保存必须生效）。
            cur = conn.execute(
                text("SELECT name, responsibility, work_standard FROM workstations "
                     "WHERE workstation_id = :w"),
                {"w": wid},
            ).one_or_none()
            patch: dict[str, str] = {}
            if cur is not None:
                if raw_name is not None and raw_name.strip() and raw_name.strip() != cur.name:
                    patch["name"] = raw_name.strip()
                if raw_resp is not None and raw_resp.strip() and raw_resp.strip() != cur.responsibility:
                    patch["responsibility"] = raw_resp.strip()
                if raw_std is not None and raw_std != (cur.work_standard or ""):
                    patch["work_standard"] = raw_std
            if patch:
                ws_mod.update_workstation(
                    conn, principal, wid,
                    name=patch.get("name"),
                    responsibility=patch.get("responsibility"),
                    work_standard=patch.get("work_standard"),
                )
                updated.append({"template_key": tkey, "workstation_id": wid,
                                "fields": sorted(patch.keys())})

        # 承担人差异：勾选的加上，**取消勾选的撤掉**（只动这个工位的关系）
        holders = item.get("holders")
        if holders is not None:
            wanted = {h for h in (holders or []) if h}
            cur_holders = {
                h.actor_id for h in conn.execute(
                    text("SELECT actor_id FROM workstation_assignments "
                         "WHERE workstation_id = :w AND revoked_at IS NULL"),
                    {"w": wid},
                ).all()
            }
            for actor_id in sorted(wanted - cur_holders):
                res = ws_mod.assign_workstation(conn, principal, wid, actor_id,
                                                note="公司初始化向导")
                if res.get("already"):
                    already.append({"workstation_id": wid, "actor_id": actor_id})
                else:
                    assigned.append({"workstation_id": wid, "actor_id": actor_id})
            # 本来就在承担、这次又勾着的 → 记 already（没动它）。
            # 这个字段在 1.0.8 就是「已有关系」的意思，前端按它区分
            # 「新增了几个人」和「本来就有的」，口径不能凭空变。
            for actor_id in sorted(wanted & cur_holders):
                already.append({"workstation_id": wid, "actor_id": actor_id})
            for actor_id in sorted(cur_holders - wanted):
                ws_mod.revoke_workstation(conn, principal, wid, actor_id)
                revoked.append({"workstation_id": wid, "actor_id": actor_id})

    return {"created": created, "reused": reused, "updated": updated,
            "assigned": assigned, "already": already, "revoked": revoked}


# ---------------------------------------------------------------- 进度


def save_progress(
    conn: Any, principal: Principal, step: str,
    payload: dict | None = None, done: bool = False,
) -> dict:
    """保存某一步的进度。可回头改；已完成的资料不会被覆盖。"""
    require_org_admin(principal, "保存初始化进度")
    if step not in SETUP_STEPS:
        raise CubeError("INVALID_ARGUMENT", "未知的初始化步骤")

    _ensure_setup(conn, principal)
    steps = _steps_of(conn, principal.organization_id)
    cur = dict(steps.get(step) or {})
    cur["done"] = bool(done)
    if payload is not None:
        cur["payload"] = payload
    cur["updated_at"] = _now_iso()
    steps[step] = cur
    _write_steps(conn, principal, steps, current_step=step)
    audit(conn, principal, "save_setup_progress", step, {"done": bool(done)})
    return {"step": step, "done": cur["done"], "steps": steps}


# ---------------------------------------------------------------- 统计与准备情况


def _company_counts(conn: Any, org_id: str) -> dict:
    """全部按**真实有效记录**统计，不接受用户预填的数量。"""
    employees = conn.execute(
        text("SELECT count(*) FROM actors WHERE organization_id = :o AND active = TRUE"),
        {"o": org_id},
    ).scalar_one()
    workstations = conn.execute(
        text("SELECT count(*) FROM workstations WHERE organization_id = :o AND active = TRUE"),
        {"o": org_id},
    ).scalar_one()
    unstaffed = conn.execute(
        text(
            "SELECT count(*) FROM workstations w WHERE w.organization_id = :o AND w.active = TRUE "
            "AND NOT EXISTS (SELECT 1 FROM workstation_assignments a "
            "                WHERE a.workstation_id = w.workstation_id AND a.revoked_at IS NULL)"
        ),
        {"o": org_id},
    ).scalar_one()
    multi = conn.execute(
        text(
            "SELECT count(*) FROM (SELECT a.actor_id FROM workstation_assignments a "
            " JOIN actors ac ON ac.actor_id = a.actor_id AND ac.active = TRUE "
            " WHERE a.organization_id = :o AND a.revoked_at IS NULL "
            " GROUP BY a.actor_id HAVING count(*) >= 2) x"
        ),
        {"o": org_id},
    ).scalar_one()
    return {
        "employees": employees,
        "workstations": workstations,
        "workstations_without_holder": unstaffed,
        "employees_with_multiple_workstations": multi,
    }


def _workstations_view(conn: Any, org_id: str) -> list[dict]:
    rows = conn.execute(
        text(
            "SELECT w.workstation_id, w.name, w.responsibility, w.work_standard, "
            "       w.skills, w.knowledge_entry, w.template_key, w.active, "
            "       (SELECT count(*) FROM workstation_assignments a "
            "         WHERE a.workstation_id = w.workstation_id AND a.revoked_at IS NULL) AS holder_count "
            "FROM workstations w WHERE w.organization_id = :o ORDER BY w.created_at"
        ),
        {"o": org_id},
    ).all()
    out = []
    for r in rows:
        holders = conn.execute(
            text("SELECT actor_id FROM workstation_assignments "
                 "WHERE workstation_id = :w AND revoked_at IS NULL ORDER BY granted_at"),
            {"w": r.workstation_id},
        ).all()
        out.append({
            "workstation_id": r.workstation_id, "name": r.name,
            "responsibility": r.responsibility, "work_standard": r.work_standard,
            "skills": r.skills or [], "knowledge_entry": r.knowledge_entry,
            "template_key": r.template_key, "active": r.active,
            "holder_count": r.holder_count,
            "holders": [h.actor_id for h in holders],
        })
    return out


def _connection_status(conn: Any, org_id: str) -> list[dict]:
    """每个身份的工具连接与**每一条连接各自的**真实验证状态。

    「已签发 / 复制了指令 / tools 列表可见」**不算接通**。
    只有**这一条凭据自己**真的通过工具动过手（audit_events 里按 credential_id
    记下的 auth_method='bearer' 活动）才算「已验证」。

    **不能一把钥匙动过手替同一身份的其他连接背书。**
    原来按 actor 聚合 mcp_read：老板名下 5 条连接，只要有一条读过，
    整个身份就显示「已接通」，另外 4 条从没被用过的连接看起来也是通的。
    现在按 credential_id 逐条判，身份级只做归纳（几条已验证、几条待验证），
    不再归纳成「全部接通」。

    **只认工具连接**（connection_kind = human_tool / agent）：
    机器管理员凭据是运维身份，不是「某个人或某个 AI 的工具接入」，
    不能因为管理员用后台令牌调过接口就算「这个身份已接通」。
    """
    rows = conn.execute(
        text(
            "SELECT a.actor_id, a.name, a.kind, a.active "
            "FROM actors a WHERE a.organization_id = :o AND a.deleted_at IS NULL "
            "ORDER BY a.kind, a.name"
        ),
        {"o": org_id},
    ).all()

    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        creds = conn.execute(
            text("SELECT c.id, c.connection_name, c.connection_kind, c.issued_at, "
                 "         c.expires_at, c.revoked_at, "
                 "  (SELECT count(*) FROM audit_events e "
                 "     WHERE e.credential_id = c.id AND e.auth_method = 'bearer' "
                 "       AND e.action = ANY(:acts)) AS activity "
                 "FROM credentials c WHERE c.actor_id = :a ORDER BY c.issued_at DESC"),
            {"a": r.actor_id, "acts": list(BEARER_ACTIVITY_ACTIONS)},
        ).all()

        connections: list[dict] = []
        live = 0
        verified = 0
        for c in creds:
            if c.connection_kind not in ("human_tool", "agent"):
                # 机器管理员凭据不是「工具接入」，不混进这份清单。
                continue
            revoked = c.revoked_at is not None
            expired = (not revoked) and c.expires_at is not None and c.expires_at <= now
            if revoked:
                cstatus = "revoked"
            elif expired:
                cstatus = "expired"
            elif c.activity > 0:
                cstatus = "verified"
            else:
                cstatus = "issued_unverified"
            if cstatus in ("verified", "issued_unverified"):
                live += 1
                if cstatus == "verified":
                    verified += 1
            connections.append({
                "credential_id": c.id, "connection_name": c.connection_name,
                "connection_kind": c.connection_kind,
                "status": cstatus,
                "activity": int(c.activity or 0),
                "issued_at": c.issued_at.isoformat() if c.issued_at else None,
                "revoked_at": c.revoked_at.isoformat() if c.revoked_at else None,
                "expires_at": c.expires_at.isoformat() if c.expires_at else None,
            })

        if not live:
            status = "not_connected"
        elif verified == live:
            status = "verified"
        else:
            status = "issued_unverified"

        out.append({
            "actor_id": r.actor_id, "name": r.name, "kind": r.kind, "active": r.active,
            "live_connections": live,
            "verified_connections": verified,
            "unverified_connections": live - verified,
            "bearer_activity": sum(c["activity"] for c in connections),
            "status": status,
            "connections": connections,
        })
    return out


def _gaps(counts: dict, lead: dict | None, connections: list[dict],
          workstations: list[dict], steps: dict | None = None) -> list[dict]:
    """还缺什么。全部由真实数据算出。

    「还没登记员工」这条要分清两种情况：
    - 全新公司：库里只有安装时建的那一个管理员（老板自己），一个人干不了活，
      应当先去登记团队；
    - 已经在用的公司：员工早就有了，只是没用向导登记过，不该反复催。

    所以判据是「除了当前操作人以外还没有别人」**且**「向导没登记过」**且**
    「这一步还没被明确标记完成」。老板明确点过「下一步」就算他决定了，
    不再拿这条催他。
    """
    gaps: list[dict] = []
    steps = steps or {}
    emp_step = steps.get("employees") or {}
    registered = emp_step.get("entries") or {}
    if (
        counts["employees"] <= 1
        and not registered
        and not emp_step.get("done")
    ):
        gaps.append({"code": "no_employees",
                     "text": "这家公司现在只有你一个，还没登记其他员工",
                     "step": "employees"})
    if counts["workstations"] == 0:
        gaps.append({"code": "no_workstations", "text": "还没有安排任何工位",
                     "step": "workstations"})
    if lead is None:
        gaps.append({"code": "no_lead", "text": "还没有指定当前总控负责人",
                     "step": "lead"})
    # 判据是「**有**一条工具连接真的被用过」，不是「某个身份的所有连接都通」。
    # 一条连接动过手就算这家公司在工具上跑通了；剩下的连接各自在清单里显示自己的状态。
    if not any(c.get("verified_connections", 0) > 0 for c in connections):
        gaps.append({"code": "no_verified_connection",
                     "text": "还没有任何身份完成工具接入验证（签发连接不等于接通）",
                     "step": "verify"})
    # **AI 员工是否就位**：启用中的 AI 身份（kind='agent'）各自都要有
    # 一条**验证过**的工具连接。
    # 原来只判「这家公司的任何一条连接动过手」就算跑通 —— 结果可以是
    # 「AI 员工一个都没接通」也算初始化完成，之后每个项目都要人工补连接、
    # 补项目成员，员工与 AI 的接续就断在初始化之外。
    # 真人走网页会话，不按 bearer 判；这里只看 AI 身份。
    for c in connections:
        if c.get("kind") != "agent" or not c.get("active"):
            continue
        if c.get("verified_connections", 0) == 0:
            gaps.append({
                "code": "agent_not_connected",
                "text": f"AI 员工「{c.get('name') or c.get('actor_id')}」"
                        "还没有验证过的工具连接（签发连接不等于接通："
                        "要让这条连接真的动过一次手）",
                "step": "verify",
                "actor_id": c.get("actor_id"),
            })
    by_tpl = {w["template_key"]: w for w in workstations if w.get("template_key")}
    for key, label in (("executor", "执行"), ("reviewer", "独立评审")):
        w = by_tpl.get(key)
        if w is None:
            gaps.append({"code": f"no_{key}_workstation",
                         "text": f"还没有采用「{label}」工位", "step": "workstations"})
        elif w["holder_count"] == 0:
            gaps.append({"code": f"no_{key}_holder",
                         "text": f"「{label}」工位还没有承担人", "step": "workstations"})
    return gaps


def get_setup_state(conn: Any, principal: Principal) -> dict:
    """初始化向导的一次性状态快照。

    - 网页管理员/机器管理员：看全量（公司、员工、工位、总控、连接、缺项、下一步）。
    - **普通员工**：只看自己的入职/接入部分，**看不到全员名单、不能给别人签连接**。
    """
    org_id = principal.organization_id
    is_admin = bool(principal.browser_admin or principal.is_admin)

    org = conn.execute(
        text("SELECT organization_id, name FROM organizations WHERE organization_id = :o"),
        {"o": org_id},
    ).one_or_none()
    counts = _company_counts(conn, org_id)
    workstations = _workstations_view(conn, org_id)
    lead = get_lead(conn, org_id)
    connections = _connection_status(conn, org_id)
    steps = _steps_of(conn, org_id)

    templates = []
    for tpl in WORKSTATION_TEMPLATES:
        existing = next((w for w in workstations if w.get("template_key") == tpl["key"]), None)
        templates.append({
            "key": tpl["key"], "name": tpl["name"],
            "responsibility": tpl["responsibility"],
            "work_standard": tpl["work_standard"],
            "skills": list(tpl["skills"]),
            "adopted": existing is not None,
            "workstation_id": existing["workstation_id"] if existing else None,
            "current_name": existing["name"] if existing else None,
            "current_responsibility": existing["responsibility"] if existing else None,
            "current_work_standard": existing["work_standard"] if existing else None,
            "holders": existing["holders"] if existing else [],
        })

    state: dict[str, Any] = {
        "organization": {
            "organization_id": org_id,
            "name": org.name if org else None,
            "viewer_actor_id": principal.actor_id,
            "viewer_name": principal.actor_id,
        },
        "is_admin": is_admin,
        "steps": [
            {"step": s, "label": STEP_LABELS[s],
             "done": bool((steps.get(s) or {}).get("done")),
             "payload": (steps.get(s) or {}).get("payload"),
             "updated_at": (steps.get(s) or {}).get("updated_at")}
            for s in SETUP_STEPS
        ],
        "templates": templates,
        "workstations": workstations,
        "lead": lead,
        "counts": counts,
        "gaps": _gaps(counts, lead, connections, workstations, steps),
    }

    if is_admin:
        state["connections"] = connections
        state["lead_history"] = lead_history(conn, org_id)
        state["employees"] = [
            {"actor_id": c["actor_id"], "name": c["name"], "kind": c["kind"],
             "active": c["active"], "status": c["status"]}
            for c in connections
        ]
    else:
        # 普通员工：只给本人的接入情况，不给全员名单
        mine = next((c for c in connections if c["actor_id"] == principal.actor_id), None)
        state["connections"] = [mine] if mine else []
        state["employees"] = []
        state["lead"] = lead  # 「谁是总控」是可以公开的
        state["gaps"] = _gaps(counts, lead, connections, workstations) if is_admin else []
        state["my_workstations"] = [
            w for w in workstations if principal.actor_id in w["holders"]
        ]

    first_gap = state["gaps"][0]["step"] if state["gaps"] else "finish"
    state["next_step"] = first_gap
    state["next_action"] = _next_action(state)
    return state


def _next_action(state: dict) -> str:
    if not state.get("is_admin"):
        c = (state.get("connections") or [{}])[0]
        if c.get("status") == "verified":
            return "你已通过工具完成接入验证，可以在待办里领任务了。"
        if c.get("status") == "issued_unverified":
            return "连接已签发，但还没验证过：在你的 AI 工具里让它读一次「我的待办」，回来点「重新检查」。"
        return "还没有有效工具连接：让管理员为你的身份签发一条，或在「我的」页自助签发。"
    gaps = state.get("gaps") or []
    if not gaps:
        return "准备完成。下一步：让总控拟定第一项工作计划（草案 → 独立评审 → 确认发布）。"
    return gaps[0]["text"]


__all__ = [
    "WORKSTATION_TEMPLATES", "TEMPLATE_KEYS", "SETUP_STEPS", "STEP_LABELS",
    "get_lead", "lead_history", "set_lead", "register_employee",
    "apply_workstation_templates", "ensure_standard_workstations", "ensure_org_config", "save_progress", "get_setup_state",
]
