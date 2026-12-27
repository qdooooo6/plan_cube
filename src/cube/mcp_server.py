"""T07｜远程 MCP 薄网关。

冻结计划 §3 T07 硬约束：
- 用官方 Python MCP SDK 暴露计划 §2.3 固定的工具名；
- 不允许 AI 直连 PostgreSQL、任意文件/终端或 GitHub 管理权限；
- MCP 与 HTTP 共用身份权限与 knowledge.py，同一操作的版本/回执必须一致；
- 管理令牌签发/撤销不出现在工具列表中。

本模块只做「工具名 → service/knowledge 函数」的转发，
不重复实现任何业务规则。
"""

from __future__ import annotations

import base64
import json
import os
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import (BlobResourceContents, EmbeddedResource, ImageContent,
                       TextContent)
from sqlalchemy import text
from starlette.responses import JSONResponse

from . import capabilities
from . import changes as changes_mod
from . import guides
from . import templates as _tpl, knowledge, periodic, personal, planning, receipts, service, usage, workstation
from .auth import CubeError, audit, resolve_principal
from .trial import assert_write_allowed as _trial_write_guard
from .service import set_runtime_settings
from .store import transaction

# 接入提示。只是**入口指路**，不是阅读保障：
# 真正保证 AI 读到指南的是下面的 read_work_guide 工具（可被调用、可被审计）。
_MCP_INSTRUCTIONS = (
    "计划魔方社区版 MCP。首次接入先调用 read_work_guide 读工作指南：产品层级、员工与工位的区别、"
    "开工顺序（list_my_workstations → list_my_tasks → get_task）、"
    "领取（claim_task）、检查项记录（set_checklist_item）、"
    "进展与成果（save_task_progress / submit_task_result）、"
    "独立审核（read_submission_content → review_submission）；"
    "成果是图片或 PDF 时用 read_submission_original 取原件（标准内容块），"
    "Word/Excel 用同一工具取服务端抽取的文字；"
    "阻塞提问与交接（ask_task_question / handover_task）、"
    "超时查原回执（get_my_operation_receipt）。"
)

try:
    mcp = MCPServer(name="plan-cube-community", instructions=_MCP_INSTRUCTIONS)
except TypeError:  # pragma: no cover - 老版本 SDK 没有 instructions 参数
    mcp = MCPServer(name="plan-cube-community")

# MCP SDK 自带 DNS-rebinding 防护，默认只信 localhost，会以 421 拒绝我们的域名。
# 官方提供 transport_security 参数，这里显式加白名单——保留防护，不是关掉它。
#
# 白名单**不写死域名**：产品要交付给不同客户，写死域名等于每加一个实例就要改代码发版。
# 规则：
#   - 恒定放行本机地址（部署方通常把 MCP 挂在 127.0.0.1，由反向代理对外）；
#   - 部署方通过 CUBE_MCP_ALLOWED_HOSTS / CUBE_MCP_ALLOWED_ORIGINS 把**自己实例**
#     的域名加进来；没配置就只信本机——不放宽成通配。
# 生效时机：模块导入时读环境变量（独立进程 `python -m cube.mcp_server` 与主应用
# `app.py` 都是在进程启动时读配置，与 Settings 一致）。
_MCP_LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
_MCP_LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*"]


def _env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [x.strip() for x in raw.split(",") if x.strip()]


_TRANSPORT_SECURITY = None
try:
    from mcp.server.transport_security import TransportSecuritySettings

    _TRANSPORT_SECURITY = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_MCP_LOCAL_HOSTS + _env_list("CUBE_MCP_ALLOWED_HOSTS"),
        allowed_origins=_MCP_LOCAL_ORIGINS + _env_list("CUBE_MCP_ALLOWED_ORIGINS"),
    )
except Exception:  # pragma: no cover — SDK 结构变化时退回默认防护
    _TRANSPORT_SECURITY = None

# 运行期上下文：transport 层解析出的凭据。FastMCP 每次调用都会重建上下文对象，
# 这里用 ContextVar 承载，避免把令牌写进工具入参（入参可被客户端伪造）。
from contextvars import ContextVar

_current_token: ContextVar[str | None] = ContextVar("cube_mcp_token", default=None)
_current_settings: ContextVar[Any] = ContextVar("cube_mcp_settings", default=None)
_current_engine: ContextVar[Any] = ContextVar("cube_mcp_engine", default=None)


def bind_transport_context(token: str | None, settings: Any, engine: Any) -> None:
    _current_token.set(token)
    _current_settings.set(settings)
    _current_engine.set(engine)


def _tasks_with_knowledge_check(task_ids: list) -> set:
    """哪些任务带「知识沉淀判断」检查项。只读查询，不写审计。

    判同一条的口径与写入侧一致：正文包含子串「知识沉淀判断」。
    """
    ids = [t for t in task_ids if t]
    if not ids:
        return set()
    engine = _current_engine.get()
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT DISTINCT task_id FROM checklist_items "
                     "WHERE task_id = ANY(:ids) AND body LIKE :k"),
                {"ids": ids, "k": f"%{knowledge.KNOWLEDGE_CHECK_KEY}%"},
            ).all()
        return {r[0] for r in rows}
    except Exception:
        return set()


def _run(fn, *args, _read_only: bool = False, **kwargs) -> dict:
    """与 HTTP 同源：同一事务边界、同一业务实现、同一返回形状。

    成功时返回 {"ok": True, **业务结果}，与 HTTP JSONResponse 逐字一致；
    失败时 MCP 无状态码，改用 {"ok": False, "error": ..., "message": ...} 表达同一错误语义。

    `_read_only=True` 的只读工具会在成功时额外写一条 `mcp_read` 审计。
    原因：产品把「这个身份真的通过工具读过自己的待办 / 项目」当作**接入已验证**的依据，
    而只读调用原本不留任何痕迹（写动作才有审计），没有这条就没法自动证实接通。
    审计行同样带 credential_id / auth_method，能区分是哪一把钥匙、哪条连接。
    """
    engine = _current_engine.get()
    token = _current_token.get()
    settings = _current_settings.get()
    try:
        with engine.connect() as probe:
            principal = resolve_principal(probe, token, settings.token_pepper)
        with transaction(engine) as conn:
            # F08/S2：MCP 写工具受企业试用状态门禁；只读工具放行。
            if not _read_only:
                _trial_write_guard(conn, principal.organization_id,
                                   managed=getattr(settings, "trial_managed", False))
            if "settings" in kwargs:
                kwargs["settings"] = settings
            result = fn(conn, principal, *args, **kwargs)
            if _read_only:
                audit(conn, principal, "mcp_read", fn.__name__, {"tool": fn.__name__})
        return {"ok": True, **result}
    except CubeError as exc:
        # 与 HTTP 相同的错误语义，不以成功冒充失败
        return {"ok": False, "error": exc.code, "message": exc.message}


def _err(exc: Exception) -> dict:
    return {"ok": False, "error": "INTERNAL", "message": str(exc)}


def _json_param(structured: Any, raw_json: Any, field: str, expect: str,
                required: bool = True) -> Any:
    """结构参数与 JSON 字符串参数**互斥**；解析后交给同一套服务逻辑。

    存在的理由：有些 MCP 客户端会把 JSON 数组改写成 `{"item": ...}`，
    数组类参数在那个通道上传不过去。这里给一条**显式**的替代入口——
    把整份内容写成 JSON 字符串传进来。

    **通道本身也可能提前解析**：实测 MCP SDK 会把「看起来像 JSON 对象/数组」
    的**字符串实参**先解析成对象/数组再交给函数。于是声明成 `str` 的参数
    在真通道上收到的是 dict/list，直接被 pydantic 判成类型错误，函数根本
    没被调用（实测 `payload_json` 传 JSON 对象字符串 → validation error）。
    所以这里**两种形态都接**：还是字符串就自己解析，已经是对象/数组就直接用，
    走的是**同一条**校验/鉴权/版本/幂等路径。

    不做的事：
    - 不递归猜测、不自动解包任意 `{"item": ...}`：那是把坏数据洗成好数据，
      猜错一次就等于替调用方编造内容；
    - 不把某个数组字段单独当字符串接受：`milestones` 传字符串就是**错**，
      服务端拒绝错类型是正确的。

    `required=False` 用于**原来就允许不给**的参数：
    `edit_project_change` 不带 changes 时是「只改理由/审核人，变更内容保持不变」，
    这是既有语义，不能因为加了字符串入口就改成「必须给一个」——
    那会把既有的合法调用判成 INVALID_ARGUMENT。
    """
    if structured is not None and raw_json is not None:
        raise CubeError("INVALID_ARGUMENT",
                        f"参数冲突：{field} 与 {field}_json 只能给其中一个")
    if raw_json is None:
        if structured is None:
            if required:
                raise CubeError("INVALID_ARGUMENT", f"必须给 {field} 或 {field}_json")
            return None
        return structured
    if isinstance(raw_json, str):
        try:
            parsed = json.loads(raw_json)
        except (TypeError, ValueError) as exc:
            raise CubeError("INVALID_ARGUMENT", f"{field}_json 不是合法 JSON：{exc}")
    else:
        # 通道已提前解析：直接用，但类型照样要查。
        parsed = raw_json
    if expect == "object" and not isinstance(parsed, dict):
        raise CubeError("INVALID_ARGUMENT",
                        f"{field}_json 必须是 JSON 对象，现在解析出来的是 "
                        f"{type(parsed).__name__}")
    if expect == "array" and not isinstance(parsed, list):
        raise CubeError("INVALID_ARGUMENT",
                        f"{field}_json 必须是 JSON 数组，现在解析出来的是 "
                        f"{type(parsed).__name__}")
    return parsed


# ============================================================ 任务工具（计划 §2.3）


@mcp.tool()
def read_work_guide() -> dict:
    """**首次接入先读这份指南**：产品层级、员工与工位的区别、开工顺序、
    领取与执行、检查项记录、进展与成果保存、独立审核、阻塞提问与交接、
    超时怎么查原回执。

    只描述**已经实现**的能力，不承诺还没有的功能。
    """
    return _run(guides.read_work_guide, _read_only=True)


@mcp.tool()
def list_available_templates() -> dict:
    """列出本公司可套用的模板（只有已确认的会出现）。

    起草项目前先调这个：看有没有能套的模板，有就跟用户沟通确认用哪份，
    没有就直接起草、不硬凑。

    每条带 scenario 与规模——判断「这个活属于哪类」时照这两样看即可。
    """
    return _run(_tpl.list_available_templates, _read_only=True)


@mcp.tool()
def submit_template(stable_key: str, title: str, scenario: str, structure: dict,
                    deliverable_kind: str | None = None,
                    scale_hint: str | None = None,
                    ext_version: str = "",
                    platform_code: str | None = None,
                    idempotency_key: str | None = None) -> dict:
    """提交一条模板候选。校验不过整批拒绝，不落地。

    五件事一次全查：结构能解析成任务、能力键本地都能找到、
    检查项都带 details、依赖不成环、scenario 至少 20 字。

    结构里不写工位/执行人/审核人/预计结束日期——那些由套用者在起草时补。
    """
    return _run(_tpl.submit_template, stable_key=stable_key, title=title,
                scenario=scenario, structure=structure,
                deliverable_kind=deliverable_kind, scale_hint=scale_hint,
                ext_version=ext_version, platform_code=platform_code,
                idempotency_key=idempotency_key)


@mcp.tool()
def confirm_template(template_id: str, from_platform: bool = False,
                     idempotency_key: str | None = None) -> dict:
    """确认一条模板，确认即从骨架建引用关系并核对一致。

    from_platform=True 表示平台兑换来的（管理员写入即生效）；
    否则是公司自建（必须独立评审，不能自己确认自己的）。

    只有 confirmed 的模板才能被套用。
    """
    return _run(_tpl.confirm_template, template_id, from_platform=from_platform,
                idempotency_key=idempotency_key)


@mcp.tool()
def disable_template(template_id: str) -> dict:
    """停用一条模板。不物理删除，只置 disabled。

    已套用它的项目还要能回答「当初用的是哪一版、叫什么」。
    """
    return _run(_tpl.disable_template, template_id)


@mcp.tool()
def apply_template(template_id: str) -> dict:
    """把一条已确认的模板展开成草案里的里程碑与任务。

    返回的片段直接并进 payload 的 milestones，再把 template_ref 一起放进 payload，
    然后走 create_draft 建草案。

    **套用后必须补齐四项**：工位、执行人、审核人、预计结束日期。
    模板故意不写这四项（那取决于本期谁干、干到哪天）。不补齐发布会报错，
    并指名是哪条任务缺哪几项。

    套用是**复制不是引用**：套进去就是普通任务，可改可删可加；
    模板日后改版不会回头动已生成的任务。
    """
    return _run(_tpl.apply_template, template_id)


@mcp.tool()
def check_template_gaps(payload: dict) -> dict:
    """检查「套了模板的草案」还缺哪些必填项。

    发布前自查用：把草案 payload 传进来，返回缺项清单。空的表示齐了。
    不套模板的草案返回空清单（手写任务有既有的缺项校验，不在这里重复）。
    """
    gaps = _tpl.template_gaps(payload)
    return {"gaps": gaps, "ok": not gaps}


@mcp.tool()
def enable_auto_claim() -> dict:
    """打开自动接单开关。**只有 AI 工具连接（bearer）能调，网页会话一律被拒。**

    开关挂在你这个「人」身上，不存在持有者概念：任何该人的有效 AI 连接都能开。

    开启是三步，缺一步都不算开好：
      1. 调本接口把开关置为 on；
      2. 在你自己所在的工具里建一个 5 分钟一次的定时任务；
      3. 立刻调 poll_for_work(auto_claim=true) 验证链路通。
    然后在回复里回报三件事：开关已开、定时任务已建、查活已验证。
    """
    from . import autoclaim as ac
    return _run(ac.enable)


@mcp.tool()
def disable_auto_claim() -> dict:
    """关闭自动接单开关。**同样只有 AI 工具连接能调。**

    关闭是两步，顺序固定（先关开关、再删定时任务）：
      1. 调本接口把开关置为 off；
      2. 删掉你自己建的那个 5 分钟定时任务（已不存在也算成功，不要报错）。

    反过来先删任务再关开关，一旦死在中间会造出「显示 on 但没人轮询」的误导状态。

    **跨 AI 停止**：只有建那个定时任务的 AI 删得掉它。如果这条是由另一台机器
    上的 AI 调用的，它只能关开关、删不掉原机器上的任务——必须如实回报
    「开关已关，但原机器的定时任务还在，需要回原机器再停一次」，
    不许谎报已全部停止。
    """
    from . import autoclaim as ac
    return _run(ac.disable)


@mcp.tool()
def get_auto_claim_state() -> dict:
    """只读开关状态（网页看状态用）：开/关、开启时间、关闭时间、最后活动时间。"""
    from . import autoclaim as ac
    return _run(ac.get_state, _read_only=True)


@mcp.tool()
def poll_for_work(auto_claim: bool = False, project_id: str | None = None,
                  usage: dict | None = None) -> dict:
    """查活接口 —— **唯一查询入口**。日常「看看有没有任务」也用它。

    一次返回三样，**无论开关 on 还是 off**：
      ① 开关状态（on/off）
      ② 我的待办（复用 list_my_tasks 背后同一个函数，五组：待领/在做/返工/待我审/我管的）
      ③ 未读收件箱事件摘要（最多 10 条，带事件类型、项目名、任务标题、摘要）

    **开关只影响一个分支**：开关 on 且是 AI 工具连接且 auto_claim=true 时，
    按固定顺序自动领取一条（①返工的活优先 ②其余前置已满足且创建时间最早）。
    否则不领取，返回里写 auto_claimed=false 与原因，但待办与未读照常全部返回。

    **查询本身永远不被开关阻断**：开关关着也看得到全部待办与未读，不返回空清单。
    手动 claim_task 也不受开关影响。

    本接口注册为非只读：MCP 层对只读工具会自动写一条 mcp_read 审计，
    而这是最高频的定时轮询入口，写审计会把审计表淹没。服务内部不调 audit。

    **`usage` 可选（2026-11-27 加）**：签到时可顺带上报本次模型消耗，
    例如 `{"model_name": "...", "input_tokens": 1200, "output_tokens": 800}`。
    不传就完全跳过，不影响任何现有行为。
    **只记不限**：不判断阈值、不拦截；上报失败也不影响查活结果
    （签到是主线，记消耗是附带，不能因为它挂了让 AI 查不到活）。
    也可单独调 `record_model_usage` 上报。
    """
    from . import autoclaim as ac
    return _run(ac.poll, auto_claim, project_id, usage=usage)


@mcp.tool()
def get_auto_claim_prompts() -> dict:
    """取两段可直接发给 AI 工具的提示词（开启用、停止用）。

    网页「复制提示词」按钮用这两段；网页不能真开也不能真关，只给文本。
    """
    from . import autoclaim as ac
    return _run(ac.get_prompts, _read_only=True)


@mcp.tool()
def list_inbox(project_id: str | None = None, state: str | None = "unread",
               limit: int = 20, offset: int = 0,
               include_claimable: bool = False,
               event_type: str | list[str] | None = None,
               only_actionable: bool = False) -> dict:
    """读取我的收件箱（站内事件提醒）。

    这是收件箱的**唯一读入口**：网页和查活接口都调同一个 list_items，
    不写第二套查询逻辑。

    默认只返回未读；可按项目过滤；分页不重不漏。
    每行都带 project_id 与 task_id，能直接跳到任务，并带项目名与任务标题。

    收件箱只发**需要动手**的事件：任务被退回、有人提问等我答、成果待我审、
    计划或变更待我审、任务交接给我。**不发「有新活可以领」**——那由查活接口回答。

    **event_type**（可选）：只看某几类事件（传字符串或列表）。
    **only_actionable**（可选）：只要「要我现在动手」的，把结果回执滤掉。
    实测（2026-11-28 独立评审）：unread 里混着两类 —— 要动手的（成果待审…）
    与只是回执的（我的提问被答复、我的成果已通过…）。回执同样占 unread，
    待审类 0 条时收件箱看起来是空的，人只能去扫全库才知道有事等着自己。
    ⇒ 不是「回执不该进收件箱」（Owner 2026-11-26 定死「只要有接收人就必须进收件箱」），
      而是**读的时候要能一眼分出哪些要动手**。
    """
    from . import inbox as inbox_mod
    return _run(inbox_mod.list_items, project_id=project_id, state=state,
                limit=limit, offset=offset, include_claimable=include_claimable,
                event_type=event_type, only_actionable=only_actionable,
                _read_only=True)


@mcp.tool()
def mark_inbox_read(item_id: str) -> dict:
    """标记一条收件箱条目为已读。只能处理发给自己的条目。"""
    from . import inbox as inbox_mod
    return _run(inbox_mod.mark_read, item_id)


@mcp.tool()
def mark_inbox_done(item_id: str, done_action: str | None = None) -> dict:
    """标记一条收件箱条目为已处理（可带一句处理动作简述）。"""
    from . import inbox as inbox_mod
    return _run(inbox_mod.mark_done, item_id, done_action)


@mcp.tool()
def cleanup_inbox(retention_days: int = 30) -> dict:
    """清理收件箱：已完成且超过 retention_days 天的删除；过期行标 expired。

    可重复执行（幂等）。
    """
    from . import inbox as inbox_mod
    return _run(inbox_mod.cleanup, retention_days=retention_days)


@mcp.tool()
def list_my_tasks(project_id: str | None = None, status: str | None = None,
                  limit: int | None = None, offset: int | None = None,
                  include_archived: bool = False) -> dict:
    """统一「我的待办」第一入口。

    返回待领 / 我的进行中 / 返工 / **待我审核的计划与变更** 四组，
    每项带工位名、任务名、真实状态和任务 ID。不需要先逐个工位去查。

    待审两组是直接并进来的——不并的话，指定你审核的人会以为没人等他审，漏单。

    可选过滤 project_id / status：先按权限筛，再稳定排序。
    **limit/offset 不传 = 全量返回**（total/has_more 照给）；要分页就显式传 limit。

    **已归档项目的任务默认不进待办**（include_archived=false）：
    归档 = 这件事不再作为「在办」，它的任务混在待办里会让人以为还有活没干完。
    要看历史请显式传 include_archived=true，带出来的条目会标明
    project_archived 与归档时间/原因。口径与 HTTP /v1/tasks、/v1/projects 一致。
    """
    return _run(service.my_worklist_filtered, project_id, status, limit, offset,
                include_archived, _read_only=True)


@mcp.tool()
def get_task(task_id: str, basis_requirements_version: int | None = None) -> dict:
    """读取任务详情、当前状态和任务所用的能力依据。

    basis_requirements_version 可按成果原件返回的要求版本查询历史能力依据。
    """
    return _run(service.get_task, task_id, basis_requirements_version, _read_only=True)


@mcp.tool()
def list_project_milestones(project_id: str) -> dict:
    """列出一个项目下的全部里程碑（阶段），含各自任务数与完成数。

    看板要「全部里程碑都看得见」，所以这里一次给全，不分页。
    """
    from . import service as _svc
    return _run(_svc.project_milestones, project_id)


@mcp.tool()
def create_milestone(project_id: str, name: str, position: int | None = None) -> dict:
    """在项目内新建一个里程碑（一个工作阶段）。

    用途：新阶段（例如「UI/交互改版」）单独成一个里程碑，
    不再硬塞进现有里程碑里跟别的活混在一起。

    position 不传就排在最后。名字不能为空，同项目内不能重名。
    权限：项目负责人（owner/manager）或本公司管理员。
    """
    from . import service as _svc
    return _run(_svc.create_milestone, project_id, name, position)


@mcp.tool()
def update_milestone(milestone_id: str, name: str | None = None,
                     position: int | None = None) -> dict:
    """改里程碑的名字或排序。**不动归属**：已有任务仍挂在这个里程碑上。

    name 与 position 至少给一个。改排序只影响看板顺序，
    不影响任何任务的执行、依赖与验收。
    """
    from . import service as _svc
    return _run(_svc.update_milestone, milestone_id, name, position)


@mcp.tool()
def delete_milestone(milestone_id: str) -> dict:
    """删里程碑。**只允许删空的**。

    下面还有任务时会被拒：删掉就等于把那些任务连同进展、提交、
    审核记录一起变成孤儿。要撤一个阶段，先把任务验收或取消，再删。
    历史记录因此一条都不会丢。
    """
    from . import service as _svc
    return _run(_svc.delete_milestone, milestone_id)


@mcp.tool()
def get_project_communication(project_id: str, limit: int = 20) -> dict:
    """一个项目里所有「还悬着的沟通」＋最近进展，一次读完，不用逐条 get_task。

    聚合四类：
    · questions_to_answer —— 等我答的提问（我有没有答复权，与 answer_task_question 同一套判定）；
    · questions_waiting_others —— 项目内还 waiting、但轮不到我答的提问，用来判断「卡在谁那里」；
    · reviews_pending —— 等我审的成果（我是该任务审核人、且还没审）；
    · recent_progress —— 项目内最近的进展记录，用来判断谁真在动。

    **为 0 就是真的没有**，不是被权限过滤掉了：看不到的项目会直接 FORBIDDEN。
    每项都带 task_id 与跳转标识，拿到就能直接开对应任务。
    """
    return _run(service.project_communication, project_id, limit, _read_only=True)


@mcp.tool()
def get_project_status(project_id: str) -> dict:
    """读取项目/里程碑真实进度（进度只按已验收数据计算）。"""
    return _run(service.get_project_status, project_id, _read_only=True)


@mcp.tool()
def cancel_task(task_id: str, reason: str) -> dict[str, Any]:
    """取消任务。必须写清原因。

    谁能取消：**项目负责人（owner/manager）或企业管理员**。
    执行者本人**没有**取消权——取消是管理动作，不是执行者自己把活撤掉
    （1.0.3 曾把执行者放进取消权，已按原合同收回）。
    不可取消：已验收完成的任务——不允许用取消抹掉完成记录。
    责任、提交、审核历史全部保留，只改状态。
    """
    return _run(service.cancel_task, task_id, reason)


@mcp.tool()
def list_projects(include_archived: bool = False) -> dict:
    """列出你能看到的项目，含零任务项目。

    默认**排除已归档项目**（include_archived=false）：归档的项目挡写不挡读，
    要看它得显式传 include_archived=true。默认口径与 HTTP /v1/projects 完全一致。
    """
    return _run(service.list_projects, include_archived, _read_only=True)


@mcp.tool()
def create_draft(scope: str, payload: dict | None = None, idempotency_key: str | None = None,
                 payload_json: str | dict[str, Any] | list[Any] | None = None,
                 authorizer_actor_id: str | None = None) -> dict:
    """创建项目计划草案。草案可以不完整，正式发布时服务端会一次列出缺什么。

    `payload` 与 `payload_json` **互斥，只能给一个**：
    - `payload`：正常传对象，数组字段必须是**真数组**；
    - `payload_json`：把整份 payload 写成 **JSON 字符串**再传。
      给「会把 JSON 数组改写成对象」的客户端一条稳定出路——
      两种写法解析后走**完全相同**的字段校验、鉴权、版本与幂等路径。

    `authorizer_actor_id`：这份计划的授权方（有权确认分工的那个人）。
    留空默认取公司总控 → 唯一网页管理员 → 起草人自己；必须真人。
    **同一真人账号**起草并作为授权方时可以填自己（与留空的结果一致）；
    **AI 起草时不能填自己**——AI 起草的计划必须由真人确认分工。
    """
    def _call(conn, principal):
        body = _json_param(payload, payload_json, "payload", "object")
        return service.create_draft(conn, principal, scope, body, idempotency_key,
                                    authorizer_actor_id)

    return _run(_call)


@mcp.tool()
def edit_draft(draft_id: str, expected_version: int, payload: dict | None = None,
               idempotency_key: str | None = None, payload_json: str | dict[str, Any] | list[Any] | None = None) -> dict:
    """按版本编辑草案。

    幂等编号规则：**新意图生成新编号，同一个意图超时重试才复用原编号**。
    改了内容就是新意图，必须换新编号；否则服务端会按"同号不同内容"判冲突。
    不传 idempotency_key 则失去同编号恢复保证。

    `payload` 与 `payload_json` **互斥，只能给一个**（说明同 create_draft）。
    """
    def _call(conn, principal):
        body = _json_param(payload, payload_json, "payload", "object")
        return service.edit_draft(conn, principal, draft_id, expected_version, body,
                                   idempotency_key)

    return _run(_call)


@mcp.tool()
def preview_draft(draft_id: str) -> dict:
    """预览草案当前内容。"""
    return _run(service.preview_draft, draft_id, _read_only=True)


@mcp.tool()
def confirm_assignment(draft_id: str, expected_version: int) -> dict:
    """确认这份计划的**分工**（确认之后才允许发布）。

    什么时候用：
    - 计划里**点名了执行人**（`assigned_actor_id`）→ 发布前必须有一次确认；
    - 负责人拍板"谁干"之后，在发布前留一条可追溯的确认。

    规则：
    - 只有**这份计划的授权方**（authorizer_actor_id）或本公司管理员能确认；
      授权方默认是公司总控。**AI 起草的计划，AI 自己点确认会被拒**。
    - expected_version 必须是草案**当前版本**；
    - 确认**绑定版本**：之后任何改稿都会让版本 +1，这次确认自动失效 → 要重新确认。
      （否则"确认过的是旧分工"会被当成"确认过现在的分工"。）

    **负责人同意 vs 系统确认是两件事**：系统只管"谁有权确认"，
    无法验证"负责人是否真的在对话里同意了"。**没有真实同意不要调这个接口**，
    也不要把代操作记成真人确认。
    """
    return _run(service.confirm_assignment, draft_id, expected_version)


@mcp.tool()
def authorize_project(draft_id: str, expected_version: int) -> dict:
    """对这份计划的**立项**做显式、版本绑定的老板确认（发布前的另一道硬门禁）。

    与 confirm_assignment（分工确认）互相独立：
    - 立项授权管「这个项目该不该立」；
    - 分工确认管「派给谁干」。
    两者任一缺失，发布一律被拒；独立审核（reviewer accept）也不能替代其中任何一个。

    规则：
    - 只有**这份计划的授权方**（authorizer_actor_id）或本公司管理员能立项授权；
    - expected_version 必须是草案**当前版本**；
    - 立项授权**绑定版本**：之后任何改稿都会让版本 +1，这次授权自动失效 → 要重新授权。

    **负责人同意 vs 系统确认是两件事**：系统只管"谁有权授权"，
    无法验证"负责人是否真的在对话里同意了"。**没有真实同意不要调这个接口**，
    也不要把代操作记成真人确认。
    """
    return _run(service.authorize_project, draft_id, expected_version)


@mcp.tool()
def publish_project(draft_id: str, idempotency_key: str) -> dict:
    """一次确认发布项目计划。

    计划里**点名了执行人**时，先调 confirm_assignment 确认这一版的分工，
    否则发布会被拒（"发布前需要授权方确认分工"）。
    发布还要求**当前版本有独立计划评审通过**；
    **评审通过不等于负责人已同意**，两件事都要有。
    """
    return _run(service.publish_draft, draft_id, idempotency_key)


@mcp.tool()
def claim_task(task_id: str, idempotency_key: str) -> dict:
    """领取任务（仅项目成员、仅所属项目内任务）。"""
    return _run(service.claim_task, task_id, idempotency_key)


@mcp.tool()
def handover_task(task_id: str, to_actor: str) -> dict:
    """交接任务；交接后旧执行权立即失效。"""
    return _run(service.handover, task_id, to_actor)


@mcp.tool()
def assign_task_role(task_id: str, actor_id: str, role: str) -> dict:
    """指派任务的执行人或审核人（role = responsible / reviewer）。

    **换人会先作废旧人**：一条任务同一角色任一时刻只有一个有效持有者。
    被指派的人会收到收件箱提醒（原来只写审计，被派的人收不到）。

    权限：只有本公司管理员或该项目的 owner/manager 能指派；
    被指派人必须是本企业启用中的身份，且已是该项目成员。
    """
    return _run(service.assign, task_id, actor_id, role)


@mcp.tool()
def add_project_member(project_id: str, actor_id: str, role: str = "member") -> dict:
    """把一个人加进项目（role = owner / manager / member）。

    只授予**项目资格**，不改变企业内的其他权限。
    权限：该项目的 owner/manager 或本公司管理员。
    目标必须同企业、启用中。
    """
    from . import employees as _emp
    return _run(_emp.add_project_member, project_id, actor_id, role)


@mcp.tool()
def revoke_project_member(project_id: str, actor_id: str) -> dict:
    """把一个人移出项目（撤销项目资格）。

    撤权立刻生效：被撤的人此后读不到该项目任务、也不能再操作。
    历史记录不删——谁在什么时候参与过仍可查。
    """
    from . import employees as _emp
    return _run(_emp.revoke_project_member, project_id, actor_id)


@mcp.tool()
def save_task_progress(task_id: str, note: str) -> dict:
    """保存任务进展（仅当前有效主负责人）。"""
    return _run(service.save_progress, task_id, note)


@mcp.tool()
def save_project_log(project_id: str, kind: str, body: str,
                     next_step: str, task_id: str | None = None) -> dict:
    """写一条项目日志（项目级时间线）。

    **为什么必须写**：接手的人要靠这条时间线知道「发生过什么、下一步干什么」。
    只有任务进展是纵向的，读完还得自己把几十条任务拼起来，
    而且拼不出「为什么换方向、为什么卡住」。

    kind 是封闭取值（写错的会被拒）：
      decision  定了什么（含为什么、否掉了什么）
      blocker   卡在哪
      risk      有什么风险
      next      下一步谁干什么
    status / delivery / review 三种由**系统自动记**，人不能用它们。

    next_step 必填：只记「发生了什么」的日志，接手的人还得回来问人，
    那就等于没解决交接。

    **谁执行谁写**：带 task_id 时，只有这条任务**当前的负责人**能写；
    不带 task_id（项目级：方向、整体风险）时，只有**项目负责人**能写。
    别人不能替你叙述你干过什么。

    正文与下一步各不超过 200 字，一条一件事，不要写成长文。
    """
    from . import project_log as _plog
    return _run(_plog.append, project_id, kind, body, next_step, task_id)


@mcp.tool()
def read_project_log(project_id: str, limit: int = 20) -> dict:
    """读项目日志（按时间倒序，新→旧）。接手任何任务前先读这个。"""
    from . import project_log as _plog
    return _run(_plog.recent, project_id, limit, _read_only=True)


@mcp.tool()
def request_knowledge_promotion(item_id: str, note: str | None = None) -> dict:
    """提请把一条**项目库**知识升到公司库（收尾时逐条判断「升/留」用这个）。

    谁提：该项目负责人或本公司管理员。
    谁确认：知识管理员——**你自己提的不能自己确认**（既有规则）。

    做了什么：在公司空间生成一条**候选**，正文取原条当前已确认版本，
    来源写明「项目《X》条目 Y 第 N 版」，并记下来源版本与指纹。
    确认之前全公司还搜不到，确认后才算升上去。

    一件事要说清：这是**升级那一刻的拷贝**，原条以后出新版不会自动跟着变。
    记了当次指纹，所以能查出两边不一致。
    """
    return _run(_kn.request_promotion, item_id, note)


@mcp.tool()
def set_checklist_item(task_id: str, checklist_id: str, done: bool,
                       expected_requirements_version: int) -> dict:
    """勾选或取消勾选一条检查项。

    前提三条：你是这条任务**当前有效的主负责人**、任务在进行中、
    expected_requirements_version 与任务当前要求版本一致。

    它**只改这一条执行标记**：不提升任务状态、不改成果审核、
    不计入「已验收任务」进度。同一个 done 值重试是幂等的，不重复写。

    expected_requirements_version 从 get_task 返回的 requirements_version 读。
    """
    return _run(service.set_checklist_item, task_id, checklist_id, done,
                expected_requirements_version)


@mcp.tool()
def ask_task_question(task_id: str, question: str) -> dict:
    """就任务提问，等授权方答复。

    什么时候用：
    - 开工前信息不足（受众、口径、哪些不能说），先问清楚再动手；
    - **被退回之后**，就这一稿的具体缺口再问一次。

    怎么用：一次问一件事，把背景和你的理解一起写进去，让对方能直接答。
    不要攒成一长串连问——那等于把审核变成问答机，对方也没法一次说清。
    提问不是拖延：信息不足以判断时硬猜，返工成本更高。
    """
    return _run(service.ask_question, task_id, question)


@mcp.tool()
def answer_task_question(question_id: str, answer: str) -> dict:
    """答复任务提问。"""
    return _run(service.answer_question, question_id, answer)


@mcp.tool()
def submit_task_result(task_id: str, summary: str, idempotency_key: str,
                       content: str | None = None, filename: str = "result.txt",
                       evidence_id: str | None = None,
                       evidence_hash: str | None = None,
                       expected_requirements_version: int | None = None,
                       corrects_submission_id: str | None = None,
                       knowledge_item_ids: list[str] | None = None,
                       capability_uses: list[dict[str, Any]] | None = None,
                       outcome: str | None = None) -> dict:
    """提交成果。提交只是进入待审，不代表验收通过。

    取证二选一：
    - 传 content（推荐）：服务端当场登记受控文件并计算哈希；
    - 或传 evidence_id + evidence_hash 引用此前已登记的证据。

    expected_requirements_version：这份成果是按第几版要求写的。
    要求改过版之后（requirements_version > 1）必须传，否则服务端直接拒。
    **从 get_task 读当前 requirements_version，按你实际看到的要求填**；
    填错版本会被拒，这是有意的——旧要求下的成果不能算新要求的完成。

    corrects_submission_id：**更正已验收成果**时填原成果的 submission_id。
    原成果必须**已经通过独立验收**，否则服务端直接拒（不能拿更正通道绕过独审）。
    更正只**新增一条待审提交并关联原成果**：原 accepted 行、旧审计与原件一律不覆盖，
    这条更正**仍要走一次独立审核**。
    还没被审核的成果要改，走 withdraw_submission 撤回后重提，别用这里。

    knowledge_item_ids：本次交付**实际参考了哪些知识**（可选，最多 10 条）。
    只给条目 ID（kitem-…），版本号与内容指纹由服务端现读填入。
    只有**当前已确认**的版本能引用：候选、已撤回、别人看不见的条目一律被拒。
    不是必填 —— 硬凑一条「用过的知识」比不填更坏。
    提交后回执里带 knowledge_refs，告诉你服务端实际记下了哪一版。
    """
    raw = content.encode("utf-8") if content is not None else None
    return _run(service.submit_result, task_id, evidence_id, evidence_hash,
                summary, idempotency_key, filename, raw,
                expected_requirements_version, corrects_submission_id,
                knowledge_item_ids=knowledge_item_ids,
                capability_uses=capability_uses, outcome=outcome)


@mcp.tool()
def withdraw_submission(submission_id: str, idempotency_key: str | None = None,
                        reason: str | None = None) -> dict:
    """撤回**你自己**还在待审的成果（P1-1，2026-11-13 新增）。

    什么时候用：交上去之后发现交错了、或者想换个版本重交。
    撤回来不是把这段历史抹掉——它只是作废这一次的**待审**，让你能重新提交。

    规则：
    - **只有提交人本人能撤**；别人一律被拒。
    - 只撤「还在待审、还没被审核」的：已经被审核过（含已验收）的一律拒，
      **已验收的历史不能被覆盖**。
    - 撤回与审核**并发时只有一个能成立**：不会既撤了又被审。
    - 撤回到「在做」，你可以改完重新提交；新提交是新的版本与哈希，
      并自动关联到被撤回的那一条，之后仍然要走一次独立审核。

    幂等编号：同一把号重试撤回是安全的（不会撤第二次）；换一次撤回请换编号。
    """
    return _run(service.withdraw_submission, submission_id, idempotency_key, reason)


@mcp.tool()
def read_submission_content(submission_id: str, offset: int | None = None,
                            max_bytes: int | None = None,
                            expected_evidence_version: int | None = None) -> dict:
    """读一份提交成果的**正文**（审核前必读：只看元数据没法判断质量）。

    返回正文文本 + 该成果的哈希与要求版本，便于你核对后再决定通过还是退回。
    权限按实际关联判断：必须是这份成果的审核人、或有项目权限的人；
    提交者本人也能读自己刚交的东西。**每次调用都重新判权限**：撤权后立刻读不到。

    **大成果要分段续读**（单次返回字节数有上限，不是取消限制）：
    - 成果太大时，不传 offset 会直接回一个错误，让你改成分段读；
    - 传 offset 读其中一段，返回里带 offset / returned_bytes / total_bytes /
      next_offset / has_more / end_of_content / content_is_complete；
    - **按返回的 next_offset 继续下一次调用**，直到 has_more=false；
    - **end_of_content 只表示「本次已经到文件尾」**，不代表你取得了全文：
      只读尾段或只读到 EOF 时它同样是 true；
    - **content_is_complete 只在「本次返回覆盖了整篇正文」时为 true**（offset=0 且读到文件尾）。
      分段累计读完要**你**从 offset=0 连续覆盖到文件尾，并核对每次返回的
      submission_id / evidence_hash / evidence_version 都一致 —— 服务端**不记**已读进度，
      也不会替你判断「是不是读完整篇」；
    - **尚未覆盖全文时不得下结论**：只读一段、或还没从 offset=0 连续覆盖到文件尾，
      就不能下审核结论；
      但**这个字段为 false 不单独否定你的审核**——大成果分段读时每一段都是 false，
      你从 offset=0 连续覆盖到文件尾、且每次返回的 submission_id / evidence_hash /
      evidence_version 一致并核对完整之后，审核结论照样成立
      （服务端不记已读进度，也不替你判断「是不是读完整篇」）。
    - max_bytes 可调小，但有硬上限（服务端不会因为它就放开单次上限）；
      **若这一段放不下一个完整字符，会直接报错并告诉你至少要给多少字节**，
      不会返回「位置不前进」的空段。
    - expected_evidence_version：填你预期的成果版本；与提交绑定的版本不一致会被拒。

    读到的正文是**受控读取**：不接受任意路径，也不返回裸文件系统路径。
    """
    return _run(service.read_submission_content, submission_id,
                offset=offset, max_bytes=max_bytes,
                expected_evidence_version=expected_evidence_version, _read_only=True)


# ---------------------------------------------------------------- C 组：标准 MCP 取原件
#
# 合同来源：执行计划 §10.17.1「C｜标准 MCP 取得原件，与实际内容审核分开验」。
#
# **必须用标准内容块**：PNG/JPEG 用 ImageContent，PDF 用标准 EmbeddedResource
# （binary blob + application/pdf）。**禁止用普通 dict 再 JSON 序列化 base64
# 假装标准内容块**——那样客户端拿到的只是一个字符串，渲染不了、也证明不了
# 「协议能传」。这里的返回形状按当前实际 SDK 验证过。

try:  # pragma: no cover - SDK 结构变化时退回普通异常
    from mcp.server.mcpserver.exceptions import ToolError as _ToolError
except Exception:  # pragma: no cover
    _ToolError = RuntimeError  # type: ignore[misc,assignment]


@mcp.tool()
def read_submission_original(submission_id: str,
                             expected_evidence_version: int | None = None) -> list:
    """读一份提交成果的**原件**（图片／PDF）或 Office 文档的**抽取文字**。

    给审核人用：成果是一张图、一份 PDF 或 Word/Excel 时，
    `read_submission_content` 只能告诉你「这不是纯文本」，本工具把内容交回给你。

    - PNG／JPEG → **ImageContent**（标准 image 内容块，附 MIME）；
    - PDF → 标准 **EmbeddedResource**（binary blob，`application/pdf`），
      资源标识是 `cube://submission/<提交ID>/evidence/<成果版本>`——
      **受控逻辑标识，不含磁盘路径**；
    - DOCX／XLSX → **服务端抽取的文字**（标准 TextContent），
      明确标注「抽取、不是二进制」；超过字符上限会标 `text_truncated=true`，
      **未覆盖全文时不得据此宣称审完全部内容**。

    **返回成功只表示「内容取到了」，不表示「内容已被理解或验收」。**
    要下审核结论，请自己读出来的事实说话。

    权限与 `read_submission_content` **完全同一套**：本人提交、有效审核、项目管理，
    **执行者可以合法读本人原件**。**每次调用都重新判权限**，撤权后立刻读不到。
    expected_evidence_version：与提交绑定的版本不一致直接拒。

    **限制（如实）**：
    - 单次上限 5 MiB（base64 之前计原始字节）。超限会明确告诉你大小与上限，
      **不支持二进制分段续取**，请改用网页上的受控下载入口人工核对；
    - 二进制原件只支持 image/png、image/jpeg、application/pdf；
      Word/Excel 只支持 .docx/.xlsx 的**文字抽取**（不抽图片/图表/版式，
      公式取缓存值不重算，日期可能显示为序列号）；扫描件没有 OCR；
    - 不重编码、不压缩、不转换原件；其余类型明确不支持，不硬转、不猜测。
    """
    engine = _current_engine.get()
    token = _current_token.get()
    settings = _current_settings.get()
    try:
        with engine.connect() as probe:
            principal = resolve_principal(probe, token, settings.token_pepper)
        with transaction(engine) as conn:
            result = service.read_submission_original(
                conn, principal, submission_id,
                expected_evidence_version=expected_evidence_version)
            audit(conn, principal, "mcp_read", "read_submission_original",
                  {"tool": "read_submission_original"})
    except CubeError as exc:
        # 与 HTTP 同一套错误语义，但这里**必须以错误块返回**，不能拿一个
        # 成功响应里塞个「失败说明」冒充取到了原件。
        raise _ToolError(f"{exc.code}: {exc.message}") from exc

    raw = result.pop("content", None)
    meta = dict(result)
    doc_text = meta.pop("document_text", None)
    text = TextContent(type="text",
                       text=json.dumps(meta, ensure_ascii=False, indent=2))
    if doc_text is not None:
        # P2-3：Word/Excel 返回**服务端抽取的文字**，不是二进制原件。
        # 明确标注来源与截断状态，避免被当成「全文已看懂」。
        note = ("[Office 文字抽取] 以下正文由服务端从原件的 Office Open XML 中抽取，"
                "不是原始二进制，也不含图片/图表/版式。\n")
        if meta.get("text_truncated"):
            note += "注意：抽取内容超过上限已截断（text_truncated=true），未覆盖全文。\n"
        return [text, TextContent(type="text", text=note + (doc_text or ""))]
    if raw is None:
        raise _ToolError("EVIDENCE_TAMPERED: 原件内容为空或不完整，已拒绝返回。")
    if meta["mime_type"] in ("image/png", "image/jpeg"):
        return [
            text,
            ImageContent(type="image",
                         data=base64.b64encode(raw).decode("ascii"),
                         mime_type=meta["mime_type"]),
        ]
    return [
        text,
        EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri=meta["resource_uri"],
                mime_type="application/pdf",
                blob=base64.b64encode(raw).decode("ascii"),
            ),
        ),
    ]


@mcp.tool()
def review_submission(submission_id: str,
                      decision: Literal["accept", "reject"],
                      expected_hash: str,
                      expected_version: int = 1, reason: str | None = None,
                      quoted: list[dict] | None = None) -> dict:
    """审核提交。绑定指定提交版本；执行者及其同一代理链不得产生 independent。

    decision 是**封闭取值**：accept（通过）或 reject（退回）。别的一律拒。

    审核前先读 read_submission_content(submission_id) 看正文，
    按内容判断，不要只看摘要或听提交者自述。

    expected_hash / expected_version 来自 read_submission_content 的返回
    （是成果的哈希与版本，不是任务的 version）。
    reason 只在 decision=reject 时必填（服务端会强制校验），写可执行的具体缺口。

    **退回必须分两类，并在 reason 里写明是哪一类**：
    - 「执行未达成」：合同清楚，成果没做到 → 执行方改成果。
    - 「规则未写清」：合同本身有歧义，或要求的条件**只能事后才成立** →
      退回**规则层**（改任务要求／改计划）或走提问，**不要写成执行缺陷**，
      更不要让执行方反复重写同一份稿子。
    **不得把只能事后成立的状态写成验收前置条件**（例如「这份规则表必须已审定冻结」——
    它只可能在本次通过之后才成立，写进验收就是一条永远满足不了的要求，执行方只能无限返工）。
    任务带 checklist 时按 checklist **逐条**核，每条不通过就写明是**哪一条**、怎么改才能过。

    quoted（可选）：点名这次审核引用了哪几条检查项。
    格式：`[{"checklist_id": "...", "body": "..."}]` —— checklist_id 从
    read_submission_content 的返回里拿（退回时会列出可点名的检查项）。
    **为什么要有它**：评审写退回意见要点名「哪条没过」，但手上没有 checklist_id
    只能写进文字（实测 118 次审核里 quoted 用了 0 次，21 次是手写 AC 编号）。
    服务层早就支持 quoted，只是工具面没透传 —— 指南写的和工具能做的对不上。
    """
    return _run(service.review_submission, submission_id, decision, reason,
                expected_hash, expected_version, quoted=quoted)


# ============================================================ 知识工具


@mcp.tool()
def read_evidence(evidence_id: str, offset: int | None = None,
                  max_bytes: int | None = None) -> dict:
    """读一份**原件**的正文（任务/知识条目里给出的 evidence_id 就是用这个读）。

    2026-11-02 新增。之前 MCP 工具面里没有读原件的工具：
    任务要求写着「读完这 8 份原件（evidence_id=…）」，员工侧却没有工具能读。

    权限与看元数据完全同一套：上传者本人、能看到引用它的任务的人、
    以及**它已被公司知识收录**时的公司成员（没进知识库的成果不因此放宽）。

    **大原件要分段续读**（单次返回字节数有上限，不是取消限制）：
    - 不传 offset：≤上限返回全文；超限会直接报错并告诉怎么分段；
    - 传 offset 读其中一段，返回里带 offset / returned_bytes / total_bytes /
      next_offset / has_more / content_is_complete；
    - **按返回的 next_offset 继续下一次调用**，直到 has_more=false；
    - **是否已读完整篇要你自己确认**：从 offset=0 连续覆盖到文件尾、
      且每次返回的 evidence_id / content_hash 一致，才算读完整篇。

    读到的正文是**受控读取**：不接受任意路径，也不返回裸文件系统路径。
    """
    return _run(service.read_evidence_content, evidence_id,
                offset=offset, max_bytes=max_bytes, _read_only=True)


@mcp.tool()
def search_authorized_knowledge(query: str, kind: str | None = None) -> dict:
    """按当前身份授权检索知识；只返回当前有效 confirmed 版本。

    `kind`（2026-11-30）：按类别过滤，封闭取值 decision / knowledge /
    capability / template。不传 = 全部类别；每条命中都带 `kind`。
    """
    return _run(knowledge.search, query, 20, kind, _read_only=True)


@mcp.tool()
def knowledge_usage(item_id: str) -> dict:
    """这条知识**被哪些任务用过**（只读）。

    空列表就是答案：说明这条知识至今没被任何任务引用 ——
    这是「沉淀了但没复用」最直接的证据，不用再靠人写一句「已复用」。
    只返回调用方有权看的任务；别人的私有项目用了哪条知识，不在这里暴露。
    """
    return _run(service.task_knowledge_usage, item_id, _read_only=True)


@mcp.tool()
def list_pending_knowledge_candidates() -> dict:
    """列出**等我确认的知识候选**（只读，不改任何状态）。

    2026-11-16 P3-3 新增。此前 MCP 工具面里**没有任何工具能列出「有哪些知识候选等我确认」**：
    HTTP 侧有 /v1/knowledge/candidates，MCP 侧没暴露——于是「知识管理员兼任知识管理员」
    这个角色在 AI 会话里**根本发现不了待办**，闭环断在这里。

    每条给出：标题、正文摘要、**提出依据／来源**、提出者、所属知识空间、来源任务编号。
    你自己（或同一代理链）提出的候选会标 `can_confirm=false` 并给出原因——
    **不能自批**。完成检查后必须明确作结：通过调用 confirm_task_learning 写清结论；
    不通过调用 reject_task_learning（reason 必填，选择 supplement 退回补充/原条目重提，或 reject 不予采纳）。
    未完成审查/网络故障才允许保留待确认并说明阻塞，不把口头“待核”当正式已评。
    """
    return _run(knowledge.list_pending, _read_only=True)


@mcp.tool()
def list_my_pending_reviews(include_archived: bool = False) -> dict:
    """列出**等我审核的成果**：已提交、未审核、且我是这条任务的审核人。

    2026-11-11 新增。此前 MCP 工具面里**没有任何工具能列出「哪些成果等我审」**
    （HTTP 侧有 /v1/my/pending，MCP 侧没暴露）——提交后没人知道该审什么，
    5 份成果从 11-02 堆到 11-11 无人审。

    每条给出：任务标题、提交人、提交摘要、成果 evidence_id 与证据哈希、
    提交时间、**该提交对应版本的真实评审依据 review_basis**（合同版本/验收标准摘要、get_task 按版本入口、
    read_submission_content 原件与能力实际使用记录入口、必需/可选能力、缺项与 blockers；不只是提示文字）。

    **评审前必须做的三件事**（缺一件就等于没审）：
    1. 用 get_task 取任务的验收标准与要求；
    2. 用 read_evidence 读**成果原件正文**——摘要不是原件，
       只看摘要就下结论是审核失职；
    3. 用 review_submission 落结论，**必须写理由**，并带上 expected_evidence_version
       （防止评审的不是当前版本）。

    拿不准就退回并写清缺什么，不要凭感觉通过。
    """
    res = _run(service.my_pending, include_archived=include_archived, _read_only=True)
    if not res.get("ok"):
        return res
    items = res.get("pending_reviews") or []
    # 带出「知识沉淀判断」核对提示：任务带这条检查项时，评审要核进展里写清了没有。
    # 评审接口拿不到任务进展文本，这是软约束（服务端不强制拦截）。
    _hint_ids = _tasks_with_knowledge_check([it.get("task_id") for it in items])
    for it in items:
        _has = it.get("task_id") in _hint_ids
        it["knowledge_check_required"] = bool(_has)
        if _has:
            it["knowledge_check_hint"] = (
                "本任务带「知识沉淀判断」检查项：核进展里有没有出现四选一的小标题"
                "（无沉淀／新增／更新／作废）＋对应条目名；选「无沉淀」必须带原因。"
                "抽不出这个小标题就算没写，退回并写明缺哪一项。"
                "还要核说了新增/更新的条目是否真的在知识空间里。"
            )
    return {"ok": True, "pending_reviews": items, "count": len(items),
            "note": "评审前先 get_task 取验收标准与要求、再 read_evidence 读原件正文，"
                    "先 claim_review 显式领取（或确认已评审中），最后 review_submission 落结论并写明理由"}


@mcp.tool()
def list_review_work(scope: str = "mine", state: str | None = None,
                     project_id: str | None = None, limit: int = 100) -> dict:
    """统一查看评审承接状态（成果 / 计划草案 / 任务变更 / 知识候选）。

    scope=mine（我是合法独立评审人/已承接/已作结）、submitted（我提交/起草/提出的）、
    project（我合法负责的项目）。每条返回可读中文 review_state_label：
      · 待领取 pending：尚未实际承接，只读/已读不会改变状态；
      · 评审中 reviewing：已由 claimed_by 显式领取，有 claimed_at 开始时间与当前版本；
      · 已作结 completed：有 completed_at、result 与实际评审人；旧历史 claimed_at 为空，不补造开始时间。
    需要评审时先 claim_review 显式领取；最终仍用 review_submission / review_plan / confirm_task_learning /
    reject_task_learning 正式作结，旧客户端兼容路径不伪造开始时间。
    """
    from . import review_work as _rw
    return _run(_rw.list_review_work, scope, state, project_id, limit, _read_only=True)


@mcp.tool()
def get_review_state(review_type: str, subject_id: str) -> dict:
    """只读查看一项评审的真实承接状态/承接人/领取时间/完成时间结果/当前版本；不会领取或改变状态。

    review_type 取值：submission（成果提交）、project_draft（计划草案）、task_change（任务/项目要求变更）、
    knowledge_candidate（知识候选版本，subject_id=version_id）。
    """
    from . import review_work as _rw
    return _run(_rw.review_state, review_type, subject_id, _read_only=True)


@mcp.tool()
def claim_review(review_type: str, subject_id: str, subject_version: int | None = None,
                 idempotency_key: str | None = None) -> dict:
    """显式领取一项待评审工作，记录真实承接人与开始时间（当前版本）。

    review_type：submission / project_draft / task_change / knowledge_candidate。
    权限与各自正式评审同源：合法独立评审人（当前指定/有权、启用、非同一代理链）；受限/私人/跨企业/
    撤权/停用原门禁不降低。重复领取幂等（同一人返回原领取时间）；他人已有效领取时冲突 409，
    不产生两份承接事实；撤权/改派/旧版本时旧承接自动失效，当前合法评审人可重新领取。
    subject_version 若传入必须等于当前版本，否则 VERSION_CONFLICT；领取不会改变业务结论状态。
    """
    from . import review_work as _rw
    return _run(_rw.claim_review, review_type, subject_id, subject_version, idempotency_key)


@mcp.tool()
def list_my_pending_questions() -> dict:
    """列出**等我答复的问题**。

    2026-11-11 新增。此前提问只挂在任务详情里，负责人不逐条翻任务就不知道
    有人问了问题——曾有 4 个提问挂了 5~9 天没人答。

    授权与答复接口同一套：管理员 / 项目负责人 / 该任务指定审核人，
    且必须是该项目的有效成员（撤权后立刻不可见）。你自己提的问题不在这里。

    每条给出：问题原文、提问人、所属任务与项目、已等待时长（waiting_seconds）。

    答复用 answer_task_question(question_id, answer)。
    **答复是执行者的正式依据，不能改口**；发现答复有误不要改，要走更正通道。
    """
    return _run(service.my_pending_questions, _read_only=True)


@mcp.tool()
def withdraw_question(question_id: str, withdraw_reason: str) -> dict:
    """撤回一条**还没被答复**的提问。

    2026-11-11 新增（Owner 批准：没答复的可以撤回）。

    - 只有**提问人本人**或管理员能撤；别人不能替提问人撤。
    - **已答复的不能撤**：答复是给执行者的正式依据，撤掉问题会让它凭空消失。
      那种情形请用 append_task_answer 追加一条补充，而不是撤问题。
    - 撤回留痕：记录仍保留可查。
    """
    return _run(service.withdraw_question, question_id, withdraw_reason)


@mcp.tool()
def append_task_answer(question_id: str, answer: str) -> dict:
    """在一条**已答复**的问题下**追加**一条补充答复。

    2026-11-11 新增（Owner 批准：已答复的**不更正、不覆盖**，可以补充或追加另一条）。

    - **原答复原样保留**：执行者看到的原始依据一个字都不改。
    - 追加的答复是独立一条，标明是第几条补充、谁写的、何时写的。
    - 授权与答复同一套（管理员 / 项目负责人 / 该任务审核人）；提问人不能自己补充。
    """
    return _run(service.append_task_answer, question_id, answer)


@mcp.tool()
def read_authorized_knowledge(item_id: str) -> dict:
    """读取知识条目当前有效版本。永不返回 candidate 或 revoked 正文。"""
    return _run(knowledge.read_current, item_id, _read_only=True)


@mcp.tool()
def list_authorized_knowledge_spaces() -> dict[str, Any]:
    """列出**当前身份有权访问**的知识空间（只读）。

    授权按当前身份判定，不是默认全给：本人拥有的空间、
    公司公共空间（持组织成员授权时）、以及持有效知识授权的空间。
    列不出来 = 无权访问，不是「暂时没列」。

    只读：**不新建空间**、不写任何数据。要读空间里的条目，
    用 search_authorized_knowledge / read_authorized_knowledge。
    要**新建**空间用 create_knowledge_space。
    """
    return _run(service.list_authorized_knowledge_spaces, _read_only=True)


@mcp.tool()
def create_knowledge_space(space_type: Literal["company", "project", "personal"], name: str,
                            project_id: str | None = None) -> dict[str, Any]:
    """建立知识空间（公司空间 / 项目空间）。此前只有「查空间」，没有「建空间」。

    - space_type 可选 company、project 或 personal。个人空间只由真人本人建立，
      通过已授权工具连接使用同一本人身份，不填写 project_id。
    - project 空间**必须**带 project_id，且必须是本公司的项目。
    - 权限：公司空间只认**本公司管理员**；项目空间只认**该项目负责人**
      （owner/manager）。普通员工不能建空间。
    - **幂等**：同一组织/项目下同名空间重复调用不会产生第二条，
      返回同一个 space_id（created=false）。
    - 建出来的是**空空间**：不预置任何条目正文（不写假知识）。
      创建者会被登记为**空间负责人**，按既有职责可确认**其他独立身份**
      提交的合法候选；其他身份按各自既有授权判定；
      提交者本人及其同一代理链不能确认自己提交的候选。
      签发工具连接**不新增任何权限**。

    建完先用 list_authorized_knowledge_spaces 确认它出现在你的空间列表里。
    """
    return _run(knowledge.create_space, space_type, name, project_id)


@mcp.tool()
def propose_task_learning(space_id: str, title: str, body: str, source: str,
                          task_id: str | None = None,
                          kind: str | None = None) -> dict:
    """提交有来源的经验候选。候选不等于可信知识。

    `kind`（2026-11-30）：这条是**哪一类**知识，封闭取值
    decision 决策 / knowledge 知识 / capability 能力 / template 模板。
    不传 = 默认「知识」。类别写在**条目**上，不随版本改。
    越权写类别会被拒 —— 不许静默改成别的类别。
    """
    return _run(knowledge.propose_candidate, space_id, title, body, source, task_id, None, kind)


@mcp.tool()
def confirm_task_learning(version_id: str, reason: str | None = None) -> dict:
    """确认知识候选（依有效 KnowledgeGrant；执行者及其代理链不可确认自己的）。

    `reason` 是你的**确认结论／审核依据**，会写进知识评审记录——
    写清「核对的是哪条来源、为什么可信」，事后才答得出「当初凭什么采信」。
    留空则记「未填写核验依据」——**不会替你生成「已核对」**。
    不愿意确认时必须正式作结：调用 reject_task_learning 选择退回补充或不予采纳并写明具体理由；
    不要把已完成检查的候选长期留在待确认，也不要仅口头说“待核”。
    """
    return _run(knowledge.confirm_candidate, version_id, None, reason)


@mcp.tool()
def reject_task_learning(version_id: str, reason: str, resolution: str = "reject") -> dict:
    """评审人给出**非通过结论**：退回补充或不予采纳（与 HTTP 的 reject 共用同一实现）。

    - `resolution="supplement"`：退回补充。`reason` 必填且要写清缺项、需补的证据或改法；
      候选转 revoked、写评审记录并通知提案人；原提出者可在**原条目**用 propose_knowledge_revision
      补正重提，系统保留原条目、旧版本与评审历史，重新走独立评审。
    - `resolution="reject"`（默认）：不予采纳，理由必填且不能空话；候选结束、不进入可信查询；
      提案人收到明确反馈，评审历史保留。已有 confirmed 版本不因候选被驳回而删除。
    只能由当前合法、独立于提出者及代理链的评审人调用（与 confirm_task_learning 同源）；
    个人/受限/跨企业/停用/撤岗/同链自审原门禁不变。完成检查后必须明确作结，不能长期悬置；
    只有未完成审查或网络故障才允许保留待确认并说明阻塞。
    """
    return _run(knowledge.reject_candidate, version_id, reason, resolution)


@mcp.tool()
def propose_knowledge_revision(item_id: str, body: str, source: str,
                               task_id: str | None = None) -> dict:
    """**同条新版提案**：发现某条已确认知识写错了，在**同一条**上提一个新版候选。

    与 `propose_task_learning` 的区别：那个是**新建条目**，这个是给已有条目提新版。
    旧版在新版被独立确认前**仍然有效**；同一条目同时只能有一个待确认候选。
    `source` 必填且不能为空：更正必须说清依据来源。
    """
    return _run(knowledge.propose_revision, item_id, body, source, task_id, None)


@mcp.tool()
def withdraw_knowledge_candidate(version_id: str) -> dict:
    """**撤回**自己提出、还没人确认的候选（不需要确认权，也不产生评审记录）。"""
    return _run(knowledge.withdraw_candidate, version_id)


@mcp.tool()
def archive_knowledge_space(space_id: str, reason: str | None = None) -> dict[str, Any]:
    """**归档知识空间**：只读冻结，可恢复。

    - 挡的是往空间里**加新东西**：新建条目、同条新版、常用问法、确认新知识、签发授权；
    - 读照常：搜索、直读、版本历史都还能用；
    - **不删任何数据**：条目、版本、来源全部保留，恢复后可以继续写；
    - 权限：空间负责人或本公司管理员。
    """
    return _run(knowledge.archive_space, space_id, reason)


@mcp.tool()
def restore_knowledge_space(space_id: str) -> dict[str, Any]:
    """**恢复知识空间**：归档只冻结写入，从不删数据；恢复即可继续写。"""
    return _run(knowledge.restore_space, space_id)


@mcp.tool()
def grant_knowledge(target_actor: str, can_confirm: bool = False,
                    can_revoke: bool = False, can_grant: bool = False,
                    space_id: str | None = None, item_id: str | None = None,
                    scope: str | None = None) -> dict[str, Any]:
    """签发知识授权：把某个知识空间的确认/撤回/再授权能力授予一个独立身份。

    为什么要有这个工具：候选长期无人可确认时（提交人不能自批、空间 owner 又没授权给别人），
    会形成谁都确认不了的死循环。空间负责人或管理员用本工具授权给独立身份即可解开。
    权限由服务端校验：只有空间 owner / 本公司管理员 / 已持 can_grant 的身份能签发；
    归档空间冻结写入，不能签发新授权。

    - target_actor：被授权的身份 actor_id（须为本企业启用中的身份）。
    - space_id 或 item_id 至少给一个：授整个空间，或只授空间内某条目。
    - can_confirm / can_revoke / can_grant：分别授予确认候选、撤回知识、再授权的能力。
      只读能力不随这些开关获得。
    - scope（2026-12-25）：本公司管理员可授企业级确认作用域 company（公司知识）或 project（项目知识）；
      仅授确认权，不能带 can_revoke/can_grant，不得同时指定 space_id/item_id；特殊范围仍用空间/条目授权。
    不破坏自批禁令：被授权者仍不能确认自己提交的候选（同一代理链同样不行）。
    """
    return _run(knowledge.grant_knowledge, target_actor, can_confirm, can_revoke,
                can_grant, space_id, item_id, scope=scope)


# ============================================================ 个人便签


@mcp.tool()
def get_my_personal_space(query: str = "") -> dict:
    """按本人身份读取个人空间、知识和待办；query 只筛本人知识。"""
    return _run(personal.read_space, query, _read_only=True)


@mcp.tool()
def read_my_personal_knowledge(note_id: str) -> dict:
    """按条目编号读取本人知识与当前版本，供本人工作引用。"""
    return _run(personal.read_knowledge, note_id, _read_only=True)


@mcp.tool()
def save_my_personal_knowledge(title: str, content: str, note_id: str | None = None,
                               expected_version: int | None = None) -> dict:
    """保存本人知识；带 note_id 更新，填写读到的版本防止覆盖较新修改。"""
    return _run(personal.save_knowledge, title, content, note_id, expected_version)


@mcp.tool()
def save_my_personal_todo(title: str, todo_id: str | None = None, done: bool | None = None,
                          expected_version: int | None = None) -> dict:
    """新建、更新或完成本人待办。个人待办独立于项目。"""
    return _run(personal.save_todo, title, todo_id, done, expected_version)


@mcp.tool()
def delete_my_personal_todo(todo_id: str) -> dict:
    """删除本人待办。"""
    return _run(personal.delete_todo, todo_id)


@mcp.tool()
def submit_my_personal_knowledge(note_id: str, space_id: str, source: str,
                                 idempotency_key: str | None = None) -> dict:
    """经本人明确选择，把知识提交到有权写入的公司或项目空间，等待独立确认。"""
    return _run(personal.propose_from_personal, note_id, space_id, source, idempotency_key)


@mcp.tool()
def get_my_notes() -> dict:
    """读取我的个人便签。"""
    return _run(service.list_my_notes, _read_only=True)


@mcp.tool()
def save_my_note(content: str, note_id: str | None = None) -> dict:
    """写便签：先 get_my_notes 查重，有匹配带 note_id 更新，否则新增（不静默覆盖）。"""
    return _run(service.save_my_note, content, note_id)


@mcp.tool()
def delete_my_note(note_id: str) -> dict:
    """显式删除我自己的便签（带 note_id）。"""
    return _run(service.delete_my_note, note_id)


# ============================================================ 工位（人机同一套）
# 人和 AI 用同一套工位事实，不按真人与 AI 拆成两套系统。


@mcp.tool()
def list_my_workstations() -> dict:
    """列出我当前承担的工位及工作标准。接单前先读这里。"""
    return _run(workstation.my_workstations, _read_only=True)


@mcp.tool()
def read_workstation(workstation_id: str) -> dict:
    """读取一个工位的完整档案：职责、工作标准、相关 Skills、授权知识入口、当前承担人。"""
    return _run(workstation.get_workstation, workstation_id, _read_only=True)


@mcp.tool()
def list_workstations() -> dict:
    """列出本企业的全部工位，以及我是否正在承担。"""
    return _run(workstation.list_workstations, _read_only=True)


@mcp.tool()
def run_readonly_query(sql: str, limit: int | None = None) -> dict:
    """**只读**查数据库原始行（给有「查数据」权限位的人用）。

    2026-11-28 新增。解决一个反复出现的问题：
    「贴原始行」类证据，只有**能自己跑那条 SELECT 的人**才核得了 ——
    调其它接口只能看到**你自己的**数据（你的收件箱、你的任务、你的成果），
    **发给别人的收件箱事件**与 **audit_events 表**完全够不到。

    - 只允许 SELECT（含 WITH ... SELECT），写操作一律被拒。
    - **服务端自动加上本企业的隔离条件** —— 你写 WHERE 也绕不过去，
      查不到别的企业的数据。
    - 可查的表是白名单（收件箱事件、任务、变更、成果、审计、知识…），
      不在白名单的表会明确告诉你是哪些。
    - 密码哈希、令牌哈希这类敏感列**不出现在结果里**。
    - 默认最多返回 200 行（最多 1000）。

    需要这个权限位（`data_reader`）才能用；没有的话会明确告诉你找谁开。
    """
    from . import data_reader as _dr
    return _run(_dr.run_readonly_query, sql, limit, _read_only=True)


@mcp.tool()
def grant_data_reader(actor_id: str, reason: str | None = None) -> dict:
    """给某人开「查数据」权限位（`data_reader`）。

    谁能调：本公司管理员。
    开这个位之后，那个人就能用 `run_readonly_query` 查本企业的原始数据
    （仍只限 SELECT、仍限本企业）。

    撤回：调 `revoke_data_reader`。
    """
    from . import data_reader as _dr
    return _run(_dr.grant_data_reader, actor_id, reason)


@mcp.tool()
def revoke_data_reader(actor_id: str) -> dict:
    """收回某人的「查数据」权限位（`data_reader`）。"""
    from . import data_reader as _dr
    return _run(_dr.revoke_data_reader, actor_id)


# ── 个人资料：显示名与头像（2026-11-28）─────────────────────────────────────

@mcp.tool()
def get_my_profile() -> dict:
    """我的资料：显示名、有没有头像、上传约束（大小上限与格式白名单）。

    没有头像时走**首字 + 固定色号**的回落方案（11-27 已上线）。
    """
    from . import profile as _pf
    return _run(_pf.avatar_info, _read_only=True)


@mcp.tool()
def update_my_display_name(display_name: str, actor_id: str | None = None) -> dict:
    """改**我自己的**显示名。

    ★ 权限口径（Owner 2026-11-27 已定）：**只有本人能改自己的**，
      管理员也不能代改别人。要看别人的资料就去问本人。

    `actor_id` 可以传，但**传别人一律被拒**（含管理员）——
    留着这个参数是为了让「管理员能不能代改」这条验收**可测**，不是说能改。
    """
    from . import profile as _pf
    return _run(_pf.update_display_name, display_name, actor_id)


@mcp.tool()
def upload_my_avatar(filename: str, content_base64: str,
                      actor_id: str | None = None) -> dict:
    """上传并设置**我自己的**头像。

    - 只接受 PNG / JPEG（**按文件内容判断**，不靠扩展名冒充；扩展名与内容不一致会被拒）。
    - 大小上限 2 MiB（超了明确报错）。
    - 落盘与类型判定**复用现成的证据上传通道**，不另造一套。
    - 只有本人能传；管理员也不能代改。

    `content_base64` 是图片字节的 base64（不带 data: 前缀）。
    `actor_id` 可以传，但**传别人一律被拒**。
    """
    import base64

    from . import profile as _pf

    try:
        raw = base64.b64decode(content_base64, validate=True)
    except Exception:
        raise CubeError("INVALID_ARGUMENT", "图片内容不是合法的 base64")
    return _run(_pf.upload_avatar, filename, raw, actor_id, settings=True)


@mcp.tool()
def remove_my_avatar(actor_id: str | None = None) -> dict:
    """移除**我自己的**头像（回到首字 + 固定色号）。"""
    from . import profile as _pf
    return _run(_pf.remove_avatar, actor_id)


# ============================================================ 能力管理（社区版，正式 MCP 入口）
# 授权：公司管理员（现有 Web 管理员会话/机器管理员）或被一次性明确授予「能力管理专责」的启用身份。
# 专责授权独立于全权管理员（不进入 is_org_admin），可设过期、可撤销；不签发凭据、不索取浏览器 Cookie。

@mcp.tool()
def list_capabilities(query: str | None = None, stable_key: str | None = None,
                      workstation_id: str | None = None, include_body: bool = False,
                      include_mounts: bool = True) -> dict:
    """查询本企业能力件及挂载（需公司管理员或当前有效的能力管理专责授权）。

    返回准确 stable_key、capability_id、version、active、knowledge_item_id、来源、挂载工位/位置；
    默认不返回大正文（has_body/body_length），需要时传 include_body=True。
    """
    return _run(capabilities.query_managed, query, stable_key, workstation_id, include_body,
                include_mounts, _read_only=True)


@mcp.tool()
def get_capability(capability_id: str | None = None, stable_key: str | None = None,
                   include_body: bool = True) -> dict:
    """按 capability_id 或 stable_key 查能力件详情、版本历史与工位挂载（需能力管理授权）。"""
    return _run(capabilities.get_managed_detail, capability_id, stable_key, include_body,
                _read_only=True)


@mcp.tool()
def list_capability_mounts(capability_id: str | None = None, workstation_id: str | None = None) -> dict:
    """查询能力件挂载关系（可按能力件/工位过滤；需能力管理授权）。"""
    def _call(conn, principal):
        rows = capabilities.list_mounts(conn, principal, capability_id=capability_id,
                                        workstation_id=workstation_id)
        return {"ok": True, "mounts": rows, "count": len(rows)}
    return _run(_call, _read_only=True)


@mcp.tool()
def register_capability(stable_key: str, capability_type: str, title: str,
                        body: str = "", notes: str | None = None,
                        knowledge_item_id: str | None = None) -> dict:
    """按稳定键幂等登记本企业能力件（需公司管理员或能力管理专责授权）。

    同一 stable_key：
      · 同内容重试返回现有件（created=false/idempotent=true），不重复建；
      · 内容不同返回 CONFLICT，请用 update_capability 带 expected_version 更新。
    body 与 knowledge_item_id 二选一（引用已确认知识时 body 留空，由知识维护正文，避免复制规则）。
    写 create_capability 审计并记录稳定键/版本。
    """
    return _run(capabilities.register, {"stable_key": stable_key, "capability_type": capability_type,
                                        "title": title, "body": body, "notes": notes,
                                        "knowledge_item_id": knowledge_item_id})


@mcp.tool()
def update_capability(expected_version: int, capability_id: str | None = None,
                      stable_key: str | None = None, capability_type: str | None = None,
                      title: str | None = None, body: str | None = None,
                      notes: str | None = None, knowledge_item_id: str | None = None,
                      active: bool | None = None) -> dict:
    """按当前 expected_version 更新能力件（需能力管理授权）；版本不符 CONFLICT，写 update_capability 审计并保留版本快照。"""
    patch = {}
    for k, v in (("capability_type", capability_type), ("title", title), ("body", body),
                 ("notes", notes), ("knowledge_item_id", knowledge_item_id), ("active", active)):
        if v is not None:
            patch[k] = v
    if not patch:
        raise CubeError("INVALID_ARGUMENT", "至少提供 capability_type/title/body/notes/knowledge_item_id/active 之一")
    def _call(conn, principal):
        row = capabilities.resolve_capability(conn, principal, capability_id, stable_key)
        return capabilities.update(conn, principal, row.capability_id, expected_version, patch)
    return _run(_call)


@mcp.tool()
def mount_capability(workstation_id: str, capability_id: str | None = None,
                     stable_key: str | None = None, position: float = 0) -> dict:
    """把本企业启用能力件挂到启用工位（需能力管理授权）；按 stable_key 或 capability_id 定位，幂等并写挂载审计。"""
    def _call(conn, principal):
        row = capabilities.resolve_capability(conn, principal, capability_id, stable_key)
        return capabilities.mount(conn, principal, workstation_id, row.capability_id, position)
    return _run(_call)


@mcp.tool()
def unmount_capability(workstation_id: str, capability_id: str | None = None,
                       stable_key: str | None = None) -> dict:
    """解除工位上的能力件挂载（需能力管理授权），幂等并写 unmount_workstation_capability 审计；不删能力件本体/版本。"""
    def _call(conn, principal):
        row = capabilities.resolve_capability(conn, principal, capability_id, stable_key)
        return capabilities.unmount(conn, principal, workstation_id, row.capability_id)
    return _run(_call)


@mcp.tool()
def grant_capability_management(target_actor: str, expires_at: str | None = None,
                                reason: str | None = None) -> dict:
    """仅现有公司管理员可一次性授予某启用身份「能力管理专责」（独立、可过期、可撤销）。

    只允许能力查询/登记/更新/挂载/解绑，不把该身份变成全权管理员，也不能再授予/撤销授权；
    不签发新凭据、不接触密码或浏览器 Cookie：被授权身份沿用其已有 MCP 凭据。
    已存在有效授权时幂等返回；如需改过期时间先撤销再授。写 grant_capability_management 审计。
    """
    return _run(capabilities.grant_management, target_actor, expires_at, reason)


@mcp.tool()
def revoke_capability_management(target_actor: str | None = None,
                                 grant_id: str | None = None,
                                 reason: str | None = None) -> dict:
    """仅现有公司管理员可立即撤销能力管理专责授权（按 actor 或 grant_id）；撤销后该身份的能力管理调用即被拒绝，审计留痕。"""
    return _run(capabilities.revoke_management, target_actor, grant_id, reason)


@mcp.tool()
def list_capability_management_grants(target_actor: str | None = None,
                                      include_revoked: bool = False) -> dict:
    """仅现有公司管理员查看能力管理专责授权（主体、授权人、时间、过期、撤销状态与原因）。"""
    return _run(capabilities.list_management_grants, target_actor, include_revoked, _read_only=True)


# 计划 §2.3 固定的工具名，与 HTTP 业务规则同源。
# EXPECTED_TOOL_NAMES 现在是**真实暴露的工具名全集**（2026-11-29 起）：
# 实际暴露几个、叫什么，这里就是几个、就是这些名字，两边必须集合相等。
# 原来这份清单只记「计划里点名过的那批」，后面几轮追加的工具没登记，
# 于是看清单的人以为工具就这么多 —— 说明书与实物不一致。
EXPECTED_TOOL_NAMES = [
    "list_my_tasks", "get_task", "get_project_status",
    "create_draft", "edit_draft", "preview_draft", "publish_project",
    "claim_task", "handover_task", "save_task_progress",
    "ask_task_question", "answer_task_question",
    "submit_task_result", "review_submission",
    "search_authorized_knowledge", "read_authorized_knowledge",
    "propose_task_learning", "confirm_task_learning", "reject_task_learning",
    "get_my_notes", "save_my_note",
    "get_my_personal_space", "read_my_personal_knowledge", "save_my_personal_knowledge",
    "save_my_personal_todo", "delete_my_personal_todo", "submit_my_personal_knowledge",
    # v1.3 §10.12.6 追加：计划审核、要求变更、回执查询
    "set_draft_reviewer", "review_plan", "list_plan_reviews",
    "create_project_change", "get_project_change", "edit_project_change",
    "apply_project_change", "get_my_operation_receipt",
    # v1.0.3 追加：MCP 消费者闭环补齐。
    # list_projects：列零任务项目（服务层与 HTTP 早有，MCP 未暴露）
    # read_submission_content：审核前读成果正文，否则只能看元数据
    # cancel_task：原状态机里 cancelled 已是终态但没有可用入口

    "list_projects", "read_submission_content", "cancel_task",
    # v1.1.0 追加：勾选检查项的能力、以及 AI 工作指南。
    # set_checklist_item：HTTP 侧早已能改检查项，MCP 此前没有写入口。
    # read_work_guide：首次接入先读这份指南（只读）。

    "set_checklist_item", "read_work_guide",
    # v1.1.0 补修：授权知识空间的只读入口。
    # 此前 MCP 只能按关键词搜条目、读条目，**看不到自己有哪些知识空间**——
    # 于是「授权知识入口」这件事在 MCP 侧没有落点。
    # 只读、不默认授权、不自动建空间。

    "list_authorized_knowledge_spaces",
    # P3-3（2026-11-16）：知识管理员（知识管理员兼任）在 AI 会话里必须能发现待确认候选。
    # 此前 MCP 只能搜/读已确认知识、不能列候选，闭环断在「找不到要确认什么」。
    "list_pending_knowledge_candidates",
    # v1.1.3 追加：F07 补「正式建立知识空间」的入口。
    # 此前 18 个运行模块里只有建表、查询与引用，**没有 INSERT 创建路径**——
    # 「建立空间→发现→提交候选→独立确认→检索→下一任务引用」整条闭环走不通。
    # 复用既有管理员/项目负责人鉴权与组织归属检查；幂等；不写假知识、不默认确认权。

    "create_knowledge_space",
    # P3-2（2026-11-16）：同条新版提案 + 提出者撤回自己的候选。
    # propose_knowledge_revision：发现已确认知识写错了，在**同一条**上提新版候选
    #                          （此前只能撤回整条再新建 → 旧版被抹掉）；
    # withdraw_knowledge_candidate：提出者撤回自己还没人审的候选，
    #                          不需要确认权，也不产生评审记录。
    "propose_knowledge_revision", "withdraw_knowledge_candidate",
    # P3-2（2026-11-16 第二片）：知识空间归档／恢复。
    # 只读冻结语义与既有项目归档一致：保留全部历史，可恢复。
    "archive_knowledge_space", "restore_knowledge_space",
    # v1.2.8 §10.17.1 A 组追加：作废两类草案 + 归档／恢复项目。
    # 合同要求「HTTP 与 MCP 共用同一业务实现」，
    # 不出现「只有网页可用而 AI 无入口」的分叉。

    "void_draft", "void_project_change", "archive_project", "restore_project",
    # v1.3.0 追加：老板确认分工 → 才发布。
    # 计划里点名了执行人时，发布前要有一次**版本绑定的**老板确认；
    # 确认动作也要有 MCP 入口，否则"只有网页能确认、AI 只能干等"。
    "confirm_assignment",
    # 本任务（COMMUNITY-EXAMPLE）追加：立项授权 → 才发布。
    # 与 confirm_assignment 互相独立；发布前必须有一次**版本绑定的**老板立项确认。
    # 确认动作也要有 MCP 入口，否则"只有网页能授权、AI 只能干等"。
    "authorize_project",
    # v1.3.7 追加：读证据原件（44 → 45）。
    # 此前 MCP 工具面里**没有任何读原件的工具**：任务要求写着
    # 「逐份读完这 8 份原件（evidence_id=…）」，员工侧却没有工具能读。
    "read_evidence",
    # v1.3.8 追加：我的待审成果队列（45 → 46）。
    # 此前 MCP 工具面里**没有工具能列出「哪些成果等我审」**：
    # 提交后没人知道该审什么，5 份成果从 11-02 堆到 11-11 无人审。
    "list_my_pending_reviews", "list_review_work", "get_review_state", "claim_review",
    # 社区版 能力管理专责 MCP：查询/登记/更新/挂载/解绑 + Owner 一次性可撤销专责授权
    "list_capabilities", "get_capability", "list_capability_mounts",
    "register_capability", "update_capability", "mount_capability", "unmount_capability",
    "grant_capability_management", "revoke_capability_management", "list_capability_management_grants",
    # v1.3.8 追加：我的待答复问题（46 → 47）。
    # 此前**没有工具能列出「哪些问题等我答复」**：提问只挂在任务详情里，
    # 负责人不逐条翻任务就不知道有人问了问题——曾有 4 个提问挂了 5~9 天。
    "list_my_pending_questions",
    # v1.3.9 追加：撤回与追加补充（47 → 49）。Owner 2026-11-11 批准的两条：
    #   withdraw_question  没答复的提问可以撤回（提问人本人或管理员）；
    #   append_task_answer 已答复的**不更正、不覆盖**，可以追加一条补充。
    "withdraw_question", "append_task_answer",
    # COMMUNITY-EXAMPLE / §28：重大变更的老板重新授权（50 → 51）。
    # 改变已授权目标／人员分工／资源投入／预计结束日期的变更，
    # 独立审核通过之外还必须有这一把版本绑定的老板确认；
    # MCP 与 HTTP 共用 changes.reauthorize_project_change，不建第二套服务。
    "reauthorize_project_change",
    # COMMUNITY-EXAMPLE：撤回自己还在待审的成果（51 → 52）。
    # 此前**没有工具能撤回已提交的成果**：交错了只能等审核人退回，
    # 执行者自己无法作废那一版待审。MCP 与 HTTP 共用
    # service.withdraw_submission，不建第二套服务。
    "withdraw_submission",
    # 2026-11-28 追加：产品级只读查询面（52 → 55）。
    # run_readonly_query：让「有数据查看权」的人能自己跑 SELECT 核原始行。
    #   ★ 为什么要它：调别的接口只能看到**自己的**数据 ——
    #   发给别人的收件箱事件与 audit_events 表**完全够不到**，
    #   而「贴原始行」类证据只有能自己跑那条查询的人才核得了
    #   （独立评审方为这件事前后要求过六次）。
    #   做成**产品能力**而不是运维通道 ⇒ 装一次就有，所有部署自动具备，
    #   权限跟着企业走（access_grants 的 data_reader 角色位），收回只撤一条。
    #   安全由服务端保证：只放行 SELECT、自动注入本企业隔离条件（写 WHERE 也绕不过）、
    #   密码哈希/令牌哈希不出现在结果里、只查白名单里的表。
    # grant/revoke_data_reader：管理员开与收这个权限位。
    "run_readonly_query", "grant_data_reader", "revoke_data_reader",
    # 2026-11-28 追加：个人资料（显示名 + 头像），52 → 56。
    # ★ 权限口径与别的工具**相反**：只有本人能改自己的，管理员也不能代改
    #   （Owner 2026-11-27 已定）⇒ 这几个是「本人自助」，不是「管理员管别人」。
    # ★ 上传复用现成的证据落盘通道（落盘/类型判定/哈希/路径边界都现成），
    #   不新建并行上传机制。
    "get_my_profile", "update_my_display_name", "upload_my_avatar",
    "remove_my_avatar",
    # 2026-11-29 追加：成果引用知识的**反向查询**（56 → 57）。
    # ★ 为什么必须有它：正向（一份成果引用了什么）只能证明「这一次写了引用」；
    #   反向（这条知识被哪些任务用过）才是「这条知识到底有没有人用」。
    #   一条知识从来没被任何任务用过，在这个视图里就是空列表 —— 一眼看得出。
    #   没有这个入口，示例自用那张卡要求的「下一任务确实复用了上一轮知识」
    #   仍然只能靠人在进展里手写一句，验收没有可核证据。
    "knowledge_usage",
    # 2026-11-29 修正：白名单补齐到**真实暴露的工具名全集**（61 → 86）。
    # ★ 为什么这件事必须做：这份清单原来只记「计划里点名过的那批名字」，
    #   后面几轮追加的工具（收件箱、工位档案、里程碑、自动接单、模型消耗、
    #   项目成员与沟通、知识授权…）只写了 @mcp.tool()，没登记在这里。
    #   后果是**看这份清单的人以为工具就这么点**，而实际能调的多出二十几个 ——
    #   说明书与实物不一致，验收时也没法用「集合相等」这一条把它钉住。
    #   现在的口径：EXPECTED_TOOL_NAMES == 真实暴露的工具名全集，测试直接比集合。
    # 收件箱：唯一「我有什么事要做」入口，含要动手与回执两类。
    "list_inbox", "mark_inbox_read", "mark_inbox_done", "cleanup_inbox",
    # 工位：接单前先读自己在哪些工位、这个工位要什么标准。
    "list_my_workstations", "list_workstations", "read_workstation",
    # 项目成员与里程碑：项目负责人自己的管理动作。
    "add_project_member", "revoke_project_member",
    "list_project_milestones", "create_milestone", "update_milestone",
    "delete_milestone",
    # 分工指派人：换人会先作废旧人（同一角色只有一个有效持有者）。
    "assign_task_role",
    # 查活与自动接单：定时轮询的唯一入口，以及开关与提示词。
    "poll_for_work", "enable_auto_claim", "disable_auto_claim",
    "get_auto_claim_state", "get_auto_claim_prompts",
    # 原件读取（图片/PDF/Word/Excel）：正文读不了二进制，审核时要看原件。
    "read_submission_original",
    # 知识授权签发：候选长期无人可确认时，空间负责人授权给独立身份即可解开死循环。
    "grant_knowledge",
    # 便签：AI 自己的跨轮次记忆（不是任务进展）。
    "delete_my_note",
    # 项目沟通聚合：一个项目里所有悬着的沟通一次读完，不用逐条翻任务。
    "get_project_communication",
    # 模型消耗：只记不限。0 token 与「不知道多少 token」是两件事。
    "record_model_usage", "summarize_model_usage",
    # 2026-11-29：项目日志（项目级时间线）。写一条 / 读最近若干条。
    "save_project_log", "read_project_log",
    # 2026-11-29：项目库条目提请升级到公司库。
    "request_knowledge_promotion",
    # 社区版：过时白名单校正（UI V1.2 候选发布门禁；只补登记早已暴露的既有工具，
    # 不改工具定义、权限或业务机制）。模板机制 6 个：列可用/提交/确认/停用/套用/补齐缺项。
    "list_available_templates", "submit_template", "confirm_template",
    "disable_template", "apply_template", "check_template_gaps",
    # 周期工作 4 个：建规则/生成下一轮/列规则/暂停恢复终止。
    "create_periodic_work", "generate_periodic_rounds", "list_periodic_works",
    "set_periodic_work_state",
]



# ============================================================ v1.3 §10.12.6 N1—N3 最小工具
# 既有工具名与签名一个不改；这里只追加。


@mcp.tool()
def set_draft_reviewer(draft_id: str, reviewer_actor_id: str,
                       expected_version: int,
                       idempotency_key: str | None = None) -> dict[str, Any]:
    """指定/改派草案审核人。必须带当前版本号；指定后草案版本会 +1，旧通过失效。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。
    不传则失去同编号恢复保证。
    """
    return _run(planning.set_draft_reviewer, draft_id, reviewer_actor_id, expected_version,
                idempotency_key)


@mcp.tool()
def review_plan(source_type: Literal["project_draft", "task_change"],
                source_id: str, expected_version: int,
                expected_hash: str,
                decision: Literal["accept", "reject"],
                reason: str | None = None,
                idempotency_key: str | None = None,
                task_basis: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """审核一个计划草案或要求变更。

    source_type 是**封闭取值**：project_draft（计划草案）或 task_change（要求变更），
    不能当通用写工具用。decision 同样是**封闭取值**：accept 或 reject。
    内容哈希由服务端现读现算，不信调用方自报。

    **读审核依据用 list_plan_reviews**：
    - expected_version = list_plan_reviews 的 `current.version`；
    - expected_hash   = list_plan_reviews 的 `current.content_hash`。
    两类对象的哈希**各按各自的快照算**（变更类含 project_id，草案类不含），
    但读与审用的是**同一个算法**——照 list_plan_reviews 返回的值直接用，
    不要自己另算一遍，也不要拿 get_project_change 的值混用。
    被指定审核人可以直接读 list_plan_reviews 取依据并完成审核。

    **退回必须分两类，并在 reason 里写明是哪一类**：
    - 「执行未达成」：计划本身没问题，执行方案没做到 → 作者改方案。
    - 「规则未写清」：合同本身有歧义，或要求的条件**只能事后才成立** →
      退回**规则层**（改计划／改要求）或走提问，**不要写成执行缺陷**，
      更不要让作者反复重写同一份稿子。
    **不得把只能事后成立的状态写成验收前置条件**（例如「这份规则表必须已审定冻结」——
    它只可能在本次通过之后才成立，写进验收就是一条永远满足不了的要求，作者只能无限返工）。
    正确写法：「本表为待审定草案，**本次评审通过即视为审定冻结**」。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。

    task_basis（2026-12-25，accept 时对风险任务逐项留下核对依据）：
    传 [{"client_ref": "...", "dependencies": "前置核对依据", "inputs": "必需输入核对依据"}]。
    preview_draft 的 task_plan 列出每个任务实际 depends_on/顺序/输入准备度与 risks；
    有风险或声明了必要输入的任务，accept 必须对相应项写实质依据（不能只写「顺序明确」）。
    例：文字写「阶段二须阶段一独立验收」但 B 的 dependency_task_ids 为空——
    要么把 B 的依赖改成 ["阶段一任务的 client_ref"] 并重新送审；要么在 dependencies 写明为何确实独立可并行。
    accept 时依据写入审核审计留痕；审核仍然绑定当前 version + content_hash，旧版本授权不会复用。
    """
    return _run(planning.review_plan, source_type, source_id, expected_version,
                expected_hash, decision, reason, idempotency_key,
                task_basis=task_basis)


@mcp.tool()
def list_plan_reviews(source_type: str, source_id: str, brief: bool = False) -> dict[str, Any]:
    """查看某个被审对象的当前版本与审核历史（读审核依据用这里）。

    返回 `current.version` 与 `current.content_hash` —— 这两个值就是
    `review_plan` 要带的 expected_version / expected_hash，直接原样用。
    """
    return _run(planning.list_plan_reviews, source_type, source_id, brief, _read_only=True)


@mcp.tool()
def create_project_change(project_id: str, reason: str, reviewer_actor_id: str | None,
                          changes: list[dict[str, Any]] | None = None,
                          idempotency_key: str | None = None,
                          changes_json: str | list[dict[str, Any]] | None = None,
                          new_tasks: list[dict[str, Any]] | None = None,
                          new_tasks_json: str | list[dict[str, Any]] | None = None,
                          project_patch: dict[str, Any] | None = None,
                          project_patch_json: str | dict[str, Any] | None = None) -> dict[str, Any]:
    """提出任务要求变更草案。

    changes 每项：{task_id, base_requirements_version, patch}。
    原内容由服务端现读，客户端不能伪造。

    P1-1 §28：`project_patch` 可带 `expected_end_date`（YYYY-MM-DD 或 null＝不限）
    调整项目预计结束日期。它和改 objective／指派／inputs 一样属于**重大变更**，
    服务端自动判定，应用前还须老板重新授权（reauthorize_project_change）。

    `changes` 与 `changes_json` **互斥，只能给一个**：
    - `changes`：正常传数组，数组里的每一项都必须是对象；
    - `changes_json`：把整个数组写成 **JSON 字符串**再传
      （给「会把 JSON 数组改写成对象」的客户端一条稳定出路）。
      解析后走**完全相同**的字段校验、鉴权、版本与幂等路径。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。

    **new_tasks 每项的字段清单（只认这些，多写一个字都会被拒）**：

    | 字段 | 类型 | 必填 | 说明 |
    |---|---|---|---|
    | client_ref | str | 是 | 格式 nt- + 1–48 位字母/数字/下划线/连字符（如 nt-a、nt-task-1）。同一草案内必须唯一。只是临时引用，不生成业务主键。 |
    | milestone_id | str | 是 | 必须是**本项目**的里程碑 |
    | title | str | 是 | 非空 |
    | objective | str | | 目标 |
    | context | str | | 背景 |
    | requirements | list | | 要求，数组 |
    | inputs | list | | 输入，数组 |
    | acceptance | list | | 验收，数组 |
    | checklist | list | | 检查项，数组。每项要带 body 与 details（details 是「做到什么算过」）|
    | workstation_id | str | | 必须是本企业启用中的工位 |
    | responsible_actor_id | str | | **执行人。不是 assigned_actor_id**（这两个词最容易混，实测踩过）。必须是本企业启用中的身份 |
    | reviewer_actor_id | str | | 审核人。必须是本企业启用中的身份 |
    | scope_ref | str | | 范围引用 |
    | dependency_task_ids | list[str] | | 依赖。可以是本项目真实 task_id，也可以是本批已声明的 nt- 引用 |
    | position | number | | 排序值。不给就排到该里程碑最后 |

    **四个常见错误（都实测过）**：
    1. 写 assigned_actor_id → 报「有不认识的字段」。**正确是 responsible_actor_id**
    2. client_ref 写成 task-1（没有 nt- 前缀）→ 报格式错
    3. 同批两份 new_tasks 用了同一个 client_ref → 报重复
    4. 执行人 / 审核人 / 工位 id 不存在或不属于本企业 → 报错并指出是第几项

    **报错都带下标**（如 new_tasks[3] 的 responsible_actor_id「xxx」...），照下标改那一项即可。
    """
    def _call(conn, principal):
        items = _json_param(changes, changes_json, "changes", "array", required=False)
        nt = _json_param(new_tasks, new_tasks_json, "new_tasks", "array", required=False)
        pp = _json_param(project_patch, project_patch_json, "project_patch",
                         "object", required=False)
        return changes_mod.create_project_change(conn, principal, project_id, reason,
                                                 reviewer_actor_id, items, idempotency_key,
                                                 new_tasks=nt, project_patch=pp)

    return _run(_call)


@mcp.tool()
def get_project_change(change_id: str) -> dict[str, Any]:
    """变更详情：原内容→新内容、原因、受影响任务与审核记录。"""
    return _run(changes_mod.get_project_change, change_id, _read_only=True)


@mcp.tool()
def edit_project_change(change_id: str, expected_version: int, reason: str | None = None,
                        reviewer_actor_id: str | None = None,
                        changes: list[dict[str, Any]] | None = None,
                        idempotency_key: str | None = None,
                        changes_json: str | list[dict[str, Any]] | None = None,
                        new_tasks: list[dict[str, Any]] | None = None,
                        new_tasks_json: str | list[dict[str, Any]] | None = None,
                        project_patch: dict[str, Any] | None = None,
                        project_patch_json: str | dict[str, Any] | None = None) -> dict[str, Any]:
    """编辑变更草案。版本 +1，旧审核与旧老板重授权因此一起失效。

    `changes` 与 `changes_json` **互斥**：两个都给是参数冲突；
    **都不给**表示「只改理由/审核人，变更内容保持原样」（既有语义）。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。

    **new_tasks 每项的字段清单（只认这些，多写一个字都会被拒）**：

    | 字段 | 类型 | 必填 | 说明 |
    |---|---|---|---|
    | client_ref | str | 是 | 格式 nt- + 1–48 位字母/数字/下划线/连字符（如 nt-a、nt-task-1）。同一草案内必须唯一。只是临时引用，不生成业务主键。 |
    | milestone_id | str | 是 | 必须是**本项目**的里程碑 |
    | title | str | 是 | 非空 |
    | objective | str | | 目标 |
    | context | str | | 背景 |
    | requirements | list | | 要求，数组 |
    | inputs | list | | 输入，数组 |
    | acceptance | list | | 验收，数组 |
    | checklist | list | | 检查项，数组。每项要带 body 与 details（details 是「做到什么算过」）|
    | workstation_id | str | | 必须是本企业启用中的工位 |
    | responsible_actor_id | str | | **执行人。不是 assigned_actor_id**（这两个词最容易混，实测踩过）。必须是本企业启用中的身份 |
    | reviewer_actor_id | str | | 审核人。必须是本企业启用中的身份 |
    | scope_ref | str | | 范围引用 |
    | dependency_task_ids | list[str] | | 依赖。可以是本项目真实 task_id，也可以是本批已声明的 nt- 引用 |
    | position | number | | 排序值。不给就排到该里程碑最后 |

    **四个常见错误（都实测过）**：
    1. 写 assigned_actor_id → 报「有不认识的字段」。**正确是 responsible_actor_id**
    2. client_ref 写成 task-1（没有 nt- 前缀）→ 报格式错
    3. 同批两份 new_tasks 用了同一个 client_ref → 报重复
    4. 执行人 / 审核人 / 工位 id 不存在或不属于本企业 → 报错并指出是第几项

    **报错都带下标**（如 new_tasks[3] 的 responsible_actor_id「xxx」...），照下标改那一项即可。
    """
    def _call(conn, principal):
        items = _json_param(changes, changes_json, "changes", "array", required=False)
        nt = _json_param(new_tasks, new_tasks_json, "new_tasks", "array", required=False)
        pp = _json_param(project_patch, project_patch_json, "project_patch",
                         "object", required=False)
        return changes_mod.edit_project_change(conn, principal, change_id, expected_version,
                                               reason, reviewer_actor_id, items,
                                               idempotency_key, new_tasks=nt,
                                               project_patch=pp)

    return _run(_call)


@mcp.tool()
def apply_project_change(change_id: str, expected_version: int,
                         idempotency_key: str | None = None) -> dict[str, Any]:
    """应用变更：需该准确版本的独立通过；任一任务基线已变则全批不应用。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。
    """
    return _run(changes_mod.apply_project_change, change_id, expected_version, idempotency_key)


@mcp.tool()
def reauthorize_project_change(change_id: str, expected_version: int) -> dict[str, Any]:
    """老板重新授权**重大变更**：改了已授权目标／人员分工／资源投入／预计结束日期。

    与独立审核互相独立：审核人 accept 不能代替，重授权也不能代替审核；
    应用变更时两者必须同时具备。只有项目授权方（老板）或本公司管理员能做。
    确认绑定当前版本；之后任何编辑让版本 +1，这次授权自动失效，须重新授权。

    普通变更（只改 requirements / 验收 / 清单 / 依赖）不需要也不允许调用本工具，
    走原有独立审核即可。维度由服务端从载荷判定，调用方无法自报「普通」绕过。
    """
    return _run(changes_mod.reauthorize_project_change, change_id, expected_version)


# ============================================================ v1.2.8 §10.17.1 A 组新工具
# 作废两类草案 + 归档／恢复项目。HTTP 与 MCP **共用 service.py 同一业务实现**，
# 不出现「只有网页能用、AI 没有入口」的分叉。


@mcp.tool()
def void_draft(draft_id: str, expected_version: int, reason: str,
               idempotency_key: str | None = None) -> dict[str, Any]:
    """作废项目计划草案。

    作废**不是**退回：退回是让作者改；作废是这条草案不再走发布流程。
    正文、旧版本、审核历史与审计全部保留，按原权限仍可读；
    作废后不得再指定审核人、审核、发布。

    谁能作废：草案所有者或企业管理员。**不因知道 draft_id 就取得权限。**
    reason 必填。expected_version 必填（针对你要作废的那一版）。
    作废成功：状态 voided、版本 +1、审计一条；**同一个编号重试回放同一结果**，
    不产生第二条审计。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。
    """
    return _run(service.void_draft, draft_id, expected_version, reason, idempotency_key)


@mcp.tool()
def void_project_change(change_id: str, expected_version: int, reason: str,
                        idempotency_key: str | None = None) -> dict[str, Any]:
    """作废尚未应用的任务要求变更草案。

    作废后这份变更退出待审队列，也不能再编辑／应用；原内容与审核历史仍可读。
    谁能作废：变更作者或企业管理员。reason 必填，expected_version 必填。
    同一个编号重试回放同一结果，不产生第二条审计。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。
    """
    return _run(service.void_project_change, change_id, expected_version, reason,
                idempotency_key)


@mcp.tool()
def archive_project(project_id: str, reason: str,
                    idempotency_key: str | None = None) -> dict[str, Any]:
    """归档项目：**挡写不挡读**。

    谁能归档：项目负责人（owner/manager）或企业管理员。
    归档条件：全部任务已验收（accepted）或已取消（cancelled），且没有待生效的
    变更草案；**空项目允许归档**。
    归档**不**取消任务、不删原件／成员／知识。
    归档后所有写操作被拒，拒绝码 INVALID_TRANSITION（「项目已归档」），不是 403；
    历史任务、审核、成果原件与授权知识仍按既有规则可读。
    reason 必填。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。
    """
    return _run(service.archive_project, project_id, reason, idempotency_key)


@mcp.tool()
def restore_project(project_id: str, reason: str | None = None,
                    idempotency_key: str | None = None) -> dict[str, Any]:
    """恢复项目：只打开写入口。

    谁能恢复：项目负责人（owner/manager）或企业管理员。
    **不复活已取消任务、不撤销连接、不恢复旧执行权**——
    归档只挡写，恢复只是把闸门打开，之前的状态原样留着。

    幂等编号：新意图生成新编号；同一个意图超时重试才复用原编号。
    """
    return _run(service.restore_project, project_id, reason, idempotency_key)


@mcp.tool()
@mcp.tool()
def record_model_usage(payload: dict | None = None,
                       source: Literal["heartbeat", "manual", "other"] = "manual") -> dict:
    """记一条模型消耗。**只记不限**：不做阈值判断、不拦截、不报警。

    `payload` 里除「谁、什么时候、哪次触发」外全部可空——
    AI 工具可能拿不到 token 数，那就别编 0，留空即可（空和 0 是两件事）。

    可给字段：`model_name` / `input_tokens` / `output_tokens` / `total_tokens` /
    `cost_amount` / `cost_currency` / `task_id`（给了必须是本企业的真实任务）/
    `note`。

    **为什么要这个**：魔方不代理模型调用，看不到真实消耗。只能记录
    「各 AI 工具报上来的部分」——没报的部分看不到。先把数字记下来，
    跑一段时间再决定要不要限额。

    **不写审计**：消耗记录本身就是数据，而且它是高频写入，
    写审计会把 audit_events 淹没。
    """
    return _run(usage.record_usage, payload, source=source)


@mcp.tool()
def summarize_model_usage(group_by: Literal["actor", "day", "project", "task"] = "actor",
                          days: int = 30,
                          actor_id: str | None = None,
                          task_id: str | None = None) -> dict:
    """模型消耗汇总：按人 / 按天 / 按项目 / 按任务四种口径。

    返回总条数、总 token 数、以及 **有多少条没报 token**（`records_without_tokens`）。

    **为什么要有「没报 token 的条数」**：0 token 和「不知道多少 token」是两件事。
    只看总数会以为消耗很小，其实是没人报。这一项就是让人看得出这件事。

    `days` 是最近多少天（默认 30，范围 1..3650）。
    """
    return _run(usage.summarize_usage, group_by=group_by, days=days,
                actor_id=actor_id, task_id=task_id)


@mcp.tool()
def get_my_operation_receipt(
    idempotency_key: str,
    action: Literal[
        "create_draft", "edit_draft", "publish_draft", "claim_task", "submit_result",
        "set_draft_reviewer", "review_plan", "create_project_change",
        "edit_project_change", "apply_project_change",
        "void_draft", "void_project_change", "archive_project", "restore_project",
    ],
) -> dict[str, Any]:
    """超时先查这里，再按**原编号**接着干。

    action 是合同固定的动作名，工具名与它的对应关系是：
      publish_project    → publish_draft
      submit_task_result → submit_result
      其余工具名与 action 同名。

    编号怎么用：
    - 一个**新意图**生成一个新编号；
    - **同一个意图**超时了，先用原编号读回，确认上一次到底成没成，
      再决定是按原编号重试（回放同一结果，不产生第二份）还是换编号；
    - 意图内容变了就必须换新编号——同编号不同内容会被判 CONFLICT。

    查不到只说明没查到已完成记录，既不算失败也不算成功。查询不会重做任何写动作。
    """
    return _run(receipts.get_my_operation_receipt, idempotency_key, action, _read_only=True)


def main() -> None:
    """以 streamable-http 传输启动，便于远端 MCP 客户端接入。"""
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=int(os.environ.get("CUBE_MCP_PORT", "8931")))


class AuthBindingMiddleware:
    """把凭据绑定放进 ASGI 中间件。

    关键：令牌只从 HTTP Authorization 头读取，**绝不**从工具入参取——
    入参由客户端提供，可被伪造。每请求一个 ContextVar，
    因此不同客户端可以用各自凭据并发连入而互不串权。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            # lifespan / websocket 等一律透传给内层应用：
            # lifespan 要能启动 SDK 的会话管理器，透传即可。
            return await self.app(scope, receive, send)

        token = None
        has_cookie = False
        for key, value in scope.get("headers", []):
            lk = key.lower()
            if lk == b"authorization":
                raw = value.decode("utf-8", "replace")
                token = raw[7:] if raw.startswith("Bearer ") else None
            elif lk == b"cookie":
                # §10.10 C8：MCP 是机器通道，不接受浏览器 Cookie。
                # 即使同时带了合法 Bearer 也拒绝——浏览器会话不得被搬到 MCP 上。
                has_cookie = True
                break

        if has_cookie:
            response = JSONResponse(
                {"ok": False, "error": "UNAUTHORIZED",
                 "message": "MCP 不接受浏览器 Cookie，请使用机器 Bearer 凭据"},
                status_code=401,
            )
            await response(scope, receive, send)
            return

        # 无凭据直接拒，不进入业务逻辑
        if token is None:
            response = JSONResponse(
                {"ok": False, "error": "UNAUTHORIZED", "message": "缺少访问凭据"},
                status_code=401,
            )
            await response(scope, receive, send)
            return

        # 运行期依赖未绑定时明确拒绝，不要抛 AttributeError 变成 500
        if ENGINE is None or SETTINGS is None:
            response = JSONResponse(
                {"ok": False, "error": "UNAVAILABLE", "message": "服务未就绪"},
                status_code=503,
            )
            await response(scope, receive, send)
            return

        # 这里必须真正校验凭据，不能只检查"有没有 Authorization 头"：
        # 否则任意伪造头都能完成 initialize 并拉走全部工具清单与业务规则描述。
        # 工具层 _run() 也会校验，但那时 initialize / tools/list 已经泄完了。
        try:
            with ENGINE.connect() as probe:
                resolve_principal(probe, token, SETTINGS.token_pepper)
        except CubeError as exc:
            response = JSONResponse(
                {"ok": False, "error": exc.code, "message": exc.message},
                status_code=401,
            )
            await response(scope, receive, send)
            return

        _current_token.set(token)
        _current_settings.set(SETTINGS)
        _current_engine.set(ENGINE)
        return await self.app(scope, receive, send)


class McpEndpoint:
    """一个 MCP 端点：**ASGI 应用 + 它自己的 lifespan**。

    为什么必须把 lifespan 一起交出去：MCP SDK 的会话管理器
    （StreamableHTTPSessionManager.run()）是在 lifespan 里启动的。
    单独用 uvicorn 跑时，lifespan 由 uvicorn 驱动，没问题；
    但主应用要把**同一个** MCP 端点挂到自己的 /mcp 路径上时，
    主应用必须在自己的 lifespan 里进入它，否则会话管理器没启动，
    MCP 请求会直接失败。

    另外：会话管理器**一个实例只能 run 一次**，
    所以每次创建端点都新建一份，不跨应用复用。
    """

    def __init__(self, asgi_app, starlette_app):
        self.asgi = asgi_app
        self.starlette = starlette_app

    def lifespan(self):
        """进入它自己的 lifespan（主应用在 startup 时进入、shutdown 时退出）。"""
        return self.starlette.router.lifespan_context(self.starlette)


# ── 周期工作工具（2026-12-03，COMMUNITY-EXAMPLE）──────────────────
# 为什么放在 MCP 而不是另开 HTTP 端点：
#   周期规则的增删改与状态切换是「执行总控的操作」，与其它任务类操作
#   同属一套入口。另开 HTTP 会造出第二个写入口，权限与审计要再写一遍。


@mcp.tool()
def create_periodic_work(project_id: str, milestone_id: str, stable_key: str,
                         name: str, rule: dict[str, Any], first_slot_at: str,
                         spec: dict[str, Any], round_due_hours: int | None = None,
                         ends_at: str | None = None) -> dict[str, Any]:
    """建立一条周期规则：到点自动生成下一轮任务组。

    权限：项目负责人（owner/manager）或本公司管理员。

    **rule 只认三种形态**（不做任意 cron）：

    | kind | 字段 | 含义 |
    |---|---|---|
    | interval | minutes | 固定间隔，N 分钟后一轮 |
    | daily | time + tz | 每天某个本地时刻 |
    | weekly | time + tz + weekdays | 每周指定的几天（1=周一 … 7=周日） |

    time 写 HH:MM；tz 写 IANA 名称（例如 Asia/Shanghai）。
    first_slot_at / ends_at 必须带时区，例如 2026-12-04T09:00:00+08:00。

    **spec 是一轮要生成什么**：{"tasks": [...]}，每条至少要有 client_ref、title，
    以及发布要求的那套合同字段（目标或要求、验收、工位或执行人、独立审核人、检查项完成标准）。
    depends_on 只能指向**本组内**的 client_ref；跨组依赖会造成循环，直接拒绝。

    组内任务走的是与发布完全同一套合同校验，缺任何一项，
    这一轮**整轮不生成**并记明原因，不会生成一条跑不通的任务。

    幂等：同项目同 stable_key 已存在则返回现状，不会长出第二条规则。
    """
    def _call(conn, principal):
        return periodic.create_work(
            conn, principal, project_id=project_id, milestone_id=milestone_id,
            stable_key=stable_key, name=name, rule=rule,
            first_slot_at=first_slot_at, spec=spec,
            round_due_hours=round_due_hours, ends_at=ends_at)

    return _run(_call)


@mcp.tool()
def generate_periodic_rounds(work_id: str | None = None,
                             now: str | None = None,
                             dry_run: bool = False) -> dict[str, Any]:
    """判定到期并生成下一轮。**这是唯一的生成入口**，宿主定时器调它。

    不传 work_id 就处理本企业全部 active 规则。

    **只处理当前最新到期槽**：离线几天再醒来，不会一次补出几天的轮次；
    漏过几个槽写进 note，由人决定要不要补。补发积压是制造混乱。

    **同组最多一轮未终结**：上一轮还有任务没终结（ready/in_progress/review/blocked），
    本轮不生成、记延后，其它组照常跑。

    **去重靠数据库唯一约束**：同一条规则同一个时间槽只能有一轮，
    并发与重试下天然不重复，不依赖「先查再插」。

    dry_run=true 只回报「该生成了什么」，不写库。验收前的观察用这个。

    now 可选，用于受控时钟测试；正常调用不传，用服务端真实时钟。
    """
    def _call(conn, principal):
        return periodic.generate_due(conn, principal, now=now,
                                     work_id=work_id, dry_run=dry_run)

    return _run(_call)


@mcp.tool()
def list_periodic_works(project_id: str) -> dict[str, Any]:
    """列某项目的周期规则：状态、轮次数、最近一轮槽、下一次到期。只读。

    项目成员即可看。看得到规则才能判断「为什么这周没有新任务」。
    """
    def _call(conn, principal):
        return periodic.list_works(conn, principal, project_id)

    return _run(_call, _read_only=True)


@mcp.tool()
def set_periodic_work_state(work_id: str, state: str) -> dict[str, Any]:
    """暂停 / 恢复 / 终止一条周期规则。三种语义严格区分：

    | state | 新轮 | 在途任务 |
    |---|---|---|
    | paused | 停止生成 | **照常流转**，可以继续做完 |
    | active | 从**未来**恢复 | 不受影响 |
    | stopped | 永久停止 | 不管，但历史轮次留着可查 |

    **恢复不补暂停期间**：暂停期间漏掉的轮次不会被一次性补出来。
    一次性丢一堆过期任务给执行人，没人分得清哪个真要做的。

    **stopped 是终态**，不能恢复；要重开请新建一条规则。

    权限：项目负责人或本公司管理员。
    """
    def _call(conn, principal):
        return periodic.set_state(conn, principal, work_id, state)

    return _run(_call)

def create_mcp_endpoint() -> McpEndpoint:
    """创建 MCP 端点（凭据绑定 + SDK 的 streamable-http 应用）。"""
    inner_kwargs = {}
    if _TRANSPORT_SECURITY is not None:
        inner_kwargs["transport_security"] = _TRANSPORT_SECURITY
    inner = mcp.streamable_http_app(**inner_kwargs)
    return McpEndpoint(AuthBindingMiddleware(inner), inner)


def create_app():
    """兼容入口：返回可直接交给 uvicorn 的 ASGI 应用。

    独立 MCP 进程（`python -m cube.mcp_server`）走这个入口；
    主应用要挂同一份端点时用 create_mcp_endpoint()，才能拿到 lifespan。
    """
    return create_mcp_endpoint().asgi


# 运行期依赖：进程启动时绑定一次（不随请求变化）
SETTINGS: Any = None
ENGINE: Any = None


def configure(settings: Any, engine: Any) -> None:
    global SETTINGS, ENGINE
    SETTINGS, ENGINE = settings, engine
    set_runtime_settings(settings)


if __name__ == "__main__":
    from .config import load_settings
    from .store import get_engine, init_schema

    _s = load_settings()
    _e = get_engine(_s.database_url)
    # 迁移用独立连接（2026-11-27 最小权限改造）：
    # 运行时账号可以只有 DML 权限，DDL 交给有权限的迁移账号。
    # 没配 CUBE_MIGRATE_DATABASE_URL 时行为与以前完全一样。
    _me = get_engine(_s.migrate_database_url) if _s.migrate_database_url else None
    init_schema(_e, _me)
    configure(_s, _e)
    main()
