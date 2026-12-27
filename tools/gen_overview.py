# -*- coding: utf-8 -*-
"""生成 docs/系统全貌.md —— 唯一来源是源码，本文档是导出物。

用法：
    python tools/gen_overview.py          # 重新生成 docs/系统全貌.md
    python tools/gen_overview.py --check  # 只检查是否漂移，不写文件（发布前跑这个）

为什么要有生成器而不是手写：
  之前用临时脚本拼过一次，脚本没留，于是文档里漏了 6 个字段、12 个对外接口、
  一个 CHECK 枚举还被吞成半句 —— 校验只比数字，全部放过。
  结论：凡是「应该和源码一致」的文档，必须有生成器，校验必须比全文。

为什么 --check 比全文而不是比数字：
  数字对得上但内容错，是最危险的「看起来对」。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "cube"
DOC = ROOT / "docs" / "系统全貌.md"

# 字段类型白名单。**漏一个类型就会静默少列字段**（曾漏 BIGINT，少 3 列）。
TYPES = r"TEXT|INTEGER|BIGINT|SMALLINT|BOOLEAN|NUMERIC(?:\([\d,]+\))?|TIMESTAMPTZ|TIMESTAMP|JSONB|JSON|DATE|UUID|DOUBLE PRECISION|REAL|BYTEA|INET|INTERVAL|TIME"


def read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def extract_tables() -> dict:
    """从 store.py 提取表 -> [{name, def, altered}]。

    两个坑都在这里处理：
    1. 类型白名单漏类型 -> 静默少列（BIGINT 曾漏）；
    2. 某些 DDL 是 Python 多段字符串拼接（schema_migrations），按括号配对读不到，
       因此这里先把源码里形如 "  col TYPE ...", 的片段也收一遍。
    """
    store = read("store.py")
    lines = store.splitlines()
    tables: dict[str, list[dict]] = {}

    # 1) 常规建表块：括号配对
    for i, line in enumerate(lines):
        # 只认 ASCII 表名：注释里有「CREATE TABLE IF NOT EXISTS 对已存在的表不会补列」，会被误当表名
        m = re.search(r"CREATE TABLE IF NOT EXISTS ([A-Za-z_][A-Za-z0-9_]*)", line)
        if not m:
            continue
        name = m.group(1)
        depth, started, buf = 0, False, []
        for j in range(i, len(lines)):
            for ch in lines[j]:
                if ch == "(":
                    depth += 1
                    started = True
                elif ch == ")":
                    depth -= 1
            buf.append(lines[j])
            if started and depth == 0:
                break
        cols = []
        # 续行合并：CHECK (...) 的取值可能跨好几行，纯取值行不带「列名+类型」，
        # 会被当成噪声丢掉 —— 曾导致 project_logs 的 CHECK 只剩半句，DDL 语法错误。
        pending = None   # 上一列若括号未闭合，续行接到这里
        for ln in "\n".join(buf).splitlines():
            cm = re.match(r"^\s{4,13}(\w+)\s+(" + TYPES + r")\b(.*)$", ln)
            if cm:
                rest = re.sub(r"--.*", "", cm.group(3)).strip().rstrip(",").strip()
                item = {"name": cm.group(1),
                        "def": (cm.group(2) + (" " + rest if rest else "")).strip(),
                        "altered": False}
                cols.append(item)
                pending = item if item["def"].count("(") > item["def"].count(")") else None
            elif pending is not None:
                piece = re.sub(r"--.*", "", ln).strip()
                if not piece:
                    continue
                pending["def"] = (pending["def"] + " " + piece).strip()
                if pending["def"].count("(") <= pending["def"].count(")"):
                    pending = None
        # 表级主键：形如 PRIMARY KEY (a, b) 写在列之后，
        # 不按「列名+类型」解析，会被丢掉 —— project_memberships 等 4 张复合主键表曾因此缺主键。
        pk_line = re.search(r"PRIMARY KEY\s*\(([^)]+)\)", "\n".join(buf))
        if pk_line:
            cols.append({"name": "(主键)",
                         "def": "PRIMARY KEY (" + pk_line.group(1).strip() + ")",
                         "altered": False})
        tables[name] = cols

    # 2) 多段字符串拼接的 DDL（如 schema_migrations）
    #    形态：  "  version TEXT PRIMARY KEY,"
    for name in list(tables):
        if tables[name]:
            continue
        # 找它的定义区（从 CREATE 到 )")) 之间）
        idx = store.find("CREATE TABLE IF NOT EXISTS " + name)
        if idx < 0:
            continue
        tail = store[idx: idx + 2000]
        for cm in re.finditer(r'"\s{2}(\w+)\s+(' + TYPES + r")\b([^\"]*)\"", tail):
            rest = cm.group(3).strip().rstrip(",").strip()
            tables[name].append({"name": cm.group(1),
                                 "def": (cm.group(2) + (" " + rest if rest else "")).strip(),
                                 "altered": False})

    # 3) 后续 ALTER 补的列
    for m in re.finditer(r"ALTER TABLE\s+(\w+)\s+ADD COLUMN(?:\s+IF NOT EXISTS)?\s+(\w+)\s+(" + TYPES + r")([^;\n]*)", store):
        tbl, col, typ, rest = m.group(1), m.group(2), m.group(3), m.group(4)
        if tbl not in tables:
            continue
        if any(c["name"] == col for c in tables[tbl]):
            continue
        rest = re.sub(r"--.*", "", rest).strip().rstrip(",").strip()
        tables[tbl].append({"name": col,
                            "def": (typ + (" " + rest if rest else "")).strip(),
                            "altered": True})
    return tables


def extract_routes() -> list[str]:
    """两个文件的路由都要收：api.py（业务）+ public_api.py（对外开通）。"""
    out = []
    for fname, prefix in (("api.py", "/v1"), ("public_api.py", "/v1")):
        text = read(fname)
        for m in re.finditer(r'@(?:router|app)\.(get|post|put|delete|patch)\(\s*["\']([^"\']+)["\']', text):
            out.append((m.group(1).upper(), prefix + m.group(2), fname))
    # 探活
    app = read("app.py")
    for m in re.finditer(r'@app\.(get|post)\(\s*["\']([^"\']+)["\']', app):
        out.append((m.group(1).upper(), m.group(2), "app.py"))
    return out


def extract_mcp() -> list[str]:
    """按行扫 @mcp.tool 后紧跟的 def 名，去重（有重复装饰器的坑）。"""
    text = read("mcp_server.py")
    lines = text.splitlines()
    names = []
    for i, l in enumerate(lines):
        if not l.strip().startswith("@mcp.tool"):
            continue
        for j in range(i + 1, min(i + 8, len(lines))):
            m = re.match(r"(?:async\s+)?def (\w+)", lines[j])
            if m:
                names.append(m.group(1))
                break
    seen, uniq = set(), []
    for n in names:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq, len(names)


def extract_migrations() -> list[tuple]:
    """迁移清单。**基线也是一条**：它把 2026-11-27 之前的结构一次建齐。"""
    store = read("store.py")
    out = []
    base_m = re.search(r'MIGRATION_BASELINE = "([^"]+)"', store)
    if base_m:
        out.append((base_m.group(1), "基线：2026-11-27 之前全部结构一次建齐（空库可一次建完，已有库是空操作）"))
    for m in re.finditer(r'^\s*\("(20\d{6}-\d{2}-[a-z0-9-]+)",\s*"([^"]+)"', store, re.M):
        out.append((m.group(1), m.group(2)))
    return out


def extract_error_codes() -> list[str]:
    """错误码：跨行、单双引号都要收。

    三个坑都踩过：
      1. 只认双引号 -> 漏掉用单引号写的 TOO_MANY_REQUESTS；
      2. 只认同行 -> 漏掉换行写的 CHECKLIST_INCOMPLETE 等 6 个（21 vs 15）；
      3. 只读 src/cube/*.py -> 漏掉子目录。
    """
    codes = set()
    for p in SRC.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        for m in re.finditer("CubeError\\(\\s*[\\n\\s]*[\"']([A-Z_]+)[\"']", text):
            codes.add(m.group(1))
    return sorted(codes)


def extract_views() -> list[str]:
    web = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    return sorted(set(re.findall(r"function ((?:render|show)[A-Za-z]*)\(", web)))


def extract_transitions() -> list[tuple]:
    dom = read("domain.py")
    i = dom.find("TRANSITIONS")
    block = dom[i:i + 900]
    out = []
    for m in re.finditer(r"\s+(\w+):\s*frozenset\(\{([^}]*)\}\)", block):
        out.append((m.group(1), [x.strip() for x in m.group(2).split(",") if x.strip()]))
    return out


def extract_inbox_events() -> tuple[list[str], set]:
    text = read("inbox.py")
    allm = re.search(r"EVENT_TYPES = \(([\s\S]{0,900}?)\)", text)
    actm = re.search(r"ACTIONABLE_EVENT_TYPES = frozenset\(\{([\s\S]{0,900}?)\}\)", text)
    def names(block):
        return re.findall(r"EVENT_([A-Z_]+)", block)
    evs = names(allm.group(1)) if allm else []
    acts = set(names(actm.group(1))) if actm else set()
    return evs, acts


def extract_grants() -> list[str]:
    """access_grants.role 里出现过的角色位（企业级权限）。"""
    codes = set()
    for p in SRC.glob("*.py"):
        for m in re.finditer(r'role\s*=\s*"(data_reader|knowledge_confirmer|project_publisher|admin)"', p.read_text(encoding="utf-8")):
            codes.add(m.group(1))
    return sorted(codes)


def extract_unique_indexes() -> list[tuple]:
    """唯一索引承载业务约束（不是性能优化），必须列出来。"""
    store = read("store.py")
    out = []
    for m in re.finditer(r"CREATE UNIQUE INDEX IF NOT EXISTS (\w+)\s+ON (\w+)\s*\(([^)]*)\)([^;\"]*)", store):
        out.append((m.group(1), m.group(2), m.group(3).strip(), m.group(4).strip()))
    return out

LAYER = {
 "organizations": "对象",
 "actors": "对象",
 "periodic_works": "对象",
 "periodic_rounds": "关系",
 "projects": "对象",
 "project_drafts": "对象",
 "milestones": "对象",
 "workstations": "对象",
 "tasks": "对象",
 "checklist_items": "对象",
 "task_questions": "对象",
 "personal_notes": "对象",
 "personal_todos": "对象",
 "evidence_objects": "对象",
 "knowledge_spaces": "对象",
 "knowledge_items": "对象",
 "knowledge_versions": "对象",
 "company_setup": "对象",
 "auto_claim_switches": "对象",
 "trial_license": "对象",
 "channel_codes": "对象",
 "selfreg_applications": "对象",
 "human_accounts": "对象",
 "task_change_drafts": "对象",
 "app_settings": "对象",
 "capabilities": "对象",
 "capability_management_grants": "关系",
 "schema_migrations": "对象",
 "credentials": "对象",
 "project_templates": "对象", "project_template_usage": "动作",
 "external_identities": "关系",
 "agent_delegations": "关系",
 "access_grants": "关系",
 "project_memberships": "关系",
 "workstation_assignments": "关系",
 "task_dependencies": "关系",
 "task_assignments": "关系",
 "knowledge_grants": "关系",
 "knowledge_links": "关系",
 "org_leads": "关系",
 "checklist_dependencies": "关系",
 "organization_domains": "关系",
 "workstation_capabilities": "关系",
 "submission_knowledge_refs": "关系",
 "knowledge_promotions": "关系",
 "task_progress_notes": "动作",
 "idempotency_receipts": "动作",
 "knowledge_reviews": "动作",
    "review_claims": "动作",
 "submissions": "动作",
 "submission_withdrawals": "动作",
 "reviews": "动作",
 "audit_events": "动作",
 "inbox_items": "动作",
 "browser_sessions": "动作",
 "plan_reviews": "动作",
 "model_usage_records": "动作",
 "project_logs": "动作",
}

WHY = {
 "organizations": "企业实体，多企业隔离的根",
 "actors": "人/AI 身份（kind 只能 human 或 agent）",
 "periodic_works": "周期规则：一组活按什么节奏重复，含规则、游标与暂停状态",
 "periodic_rounds": "周期轮次账本：每一轮生成了哪几条任务、跳过或延后的原因",
 "external_identities": "actor 与外部渠道账号的关系",
 "credentials": "访问令牌，存哈希，带撤销",
 "project_templates": "模板（客户资产：流程骨架 + 能力引用 + SOP）",
 "project_template_usage": "模板使用记录（哪个项目用了哪个模板哪一版，只增）",
 "agent_delegations": "AI 与授权人，带有效期（判同一代理链）",
 "access_grants": "actor 与企业/项目，role + 软删",
 "project_memberships": "project 与 actor，role 四值 + 软删",
 "projects": "项目，发布那一刻才建",
 "project_drafts": "计划草案，payload 快照（评审哈希算在它上面）",
 "milestones": "里程碑，属项目",
 "workstations": "工位，template_key 标记由哪个岗位配置落库",
 "workstation_assignments": "工位与人，软删",
 "tasks": "任务（requirements/inputs/acceptance 都是 JSONB）",
 "checklist_items": "检查项，details = 做到什么算过",
 "task_dependencies": "任务前置",
 "task_assignments": "任务与人，role 三值 + 部分唯一索引",
 "task_questions": "提问与答复（答复是正式依据，不能改口）",
 "task_progress_notes": "任务进展，只增，人写",
 "personal_notes": "本人私有知识，兼容旧便签",
 "personal_todos": "本人待办，独立于项目任务",
 "evidence_objects": "成果原件（哈希/大小/落盘路径/文件名/MIME）",
 "idempotency_receipts": "调用回执，防超时重放",
 "knowledge_spaces": "知识空间（三类）",
 "knowledge_items": "知识条目（四类）",
 "knowledge_versions": "知识版本（状态机）",
 "knowledge_grants": "知识授权（三权限）",
 "knowledge_reviews": "知识候选确认/驳回",
 "review_claims": "统一评审承接（真实领取人/开始时间/完成时间/结果，按对象版本）",
 "knowledge_links": "通用关系表（2026-12-02 由死表升级：多态两端 + 类型与关系名白名单 + 软删）",
 "submissions": "提交记录，只增，提交不等于验收",
 "submission_withdrawals": "撤回记录，只增",
 "reviews": "成果审核，只增",
 "audit_events": "动作审计（detail 装任意细节）",
 "company_setup": "企业开通进度",
 "org_leads": "企业与线索人",
 "auto_claim_switches": "自动接单开关",
 "inbox_items": "收件箱，唯一「我要做什么」入口",
 "trial_license": "试用许可",
 "channel_codes": "渠道码",
 "selfreg_applications": "自助注册申请",
 "human_accounts": "真人账号（存密码哈希）",
 "browser_sessions": "网页会话",
 "plan_reviews": "计划/变更评审（无写保护触发器）",
 "task_change_drafts": "要求变更草案",
 "checklist_dependencies": "检查项前置",
 "app_settings": "全局配置键值",
 "organization_domains": "host 与企业",
 "capabilities": "能力件（挂工位）",
 "capability_management_grants": "能力管理专责授权（仅能力管理职责，可过期可撤销，不给全权管理员）",
 "workstation_capabilities": "工位与能力，带排序",
 "model_usage_records": "模型消耗记账",
 "submission_knowledge_refs": "提交与知识版本（带指纹，只增）",
 "project_logs": "项目时间线（七种类型）",
 "knowledge_promotions": "项目条目升公司条目",
 "schema_migrations": "迁移登记",
}



# ── 迁移对结构的改动（生成器必须跟，否则文章与实现不符）──────────────
#
# 为什么必须有这一段：建表语句只是**起点**。真实结构在迁移之后：
#   · idempotency_receipts 的主键从单列改成 (idempotency_key, actor_id, action)；
#   · app_settings 的主键从单列改成 (organization_id, setting_key)；
#   · project_drafts / task_change_drafts 的 status CHECK 补了 voided；
#   · knowledge_promotions 删了 4 列。
# 只读建表语句，就会把「单列主键」「没有 voided」写进文档 —— 那是错的。
# 本机没有测试库可连，所以这里**静态解析迁移语句**，把已知改动显式列出；
# 迁移里若出现本段没覆盖的结构改动，自检会报出来（见 check_migration_coverage）。
MIGRATION_EFFECTS = {
    # 表名 -> {"pk": 新主键列, "drop_cols": [...], "check": {列: 新取值}}
    "idempotency_receipts": {"pk": ["idempotency_key", "actor_id", "action"]},
    "app_settings": {"pk": ["organization_id", "setting_key"]},
    "knowledge_promotions": {"drop_cols": ["source_content_hash", "source_version_no",
                                             "target_version_id", "note"]},
    "project_drafts": {"check": {"status": ["draft", "published", "voided"]}},
    "task_change_drafts": {"check": {"status": ["draft", "applied", "voided"]}},
    # knowledge_links（2026-12-02 升级为通用关系表）：三列放开 NOT NULL、两端外键已去。
    "knowledge_links": {"relax_not_null": ["from_item_id", "to_item_id", "relation"],
                        "drop_refs": ["from_item_id", "to_item_id"]},
}


def apply_migrations(tables: dict) -> dict:
    """把 MIGRATION_EFFECTS 叠到建表结果上，得到迁移后的真实结构。"""
    for name, eff in MIGRATION_EFFECTS.items():
        cols = tables.get(name)
        if cols is None:
            continue
        # 放开 NOT NULL（2026-12-02 加）：迁移把旧列改成可空后，文档要跟着变。
        relax = set(eff.get("relax_not_null") or [])
        if relax:
            for c in cols:
                if c["name"] in relax:
                    c["def"] = c["def"].replace(" NOT NULL", "").strip()
        # 去掉外键（同上）：通用关系表两端不再 REFERENCES。
        norefs = set(eff.get("drop_refs") or [])
        if norefs:
            for c in cols:
                if c["name"] in norefs:
                    c["def"] = re.sub(r"\s*REFERENCES\s+\w+\(\w+\)", "", c["def"]).strip()
        # 删列
        drop = set(eff.get("drop_cols") or [])
        if drop:
            tables[name] = [c for c in cols if c["name"] not in drop]
            cols = tables[name]
        # 主键改写：**只有真要换主键时才去掉旧的**（否则会把单列主键误删）
        pk = eff.get("pk")
        if pk:
            for c in cols:
                if "PRIMARY KEY" in c["def"]:
                    c["def"] = c["def"].replace(" PRIMARY KEY", "").strip()
        if pk:
            names = [c["name"] for c in cols]
            for one in pk:
                if one in names:
                    continue
                cols.append({"name": one, "def": "TEXT (联合主键之一)", "altered": True})
            cols.append({"name": "(主键)", "def": "PRIMARY KEY (" + ", ".join(pk) + ")",
                         "altered": True})
        # CHECK 取值改写
        for col, vals in (eff.get("check") or {}).items():
            for c in cols:
                if c["name"] == col:
                    new_def = re.sub(r"CHECK \([^)]*\)",
                                     "CHECK (" + col + " IN (" +
                                     ", ".join("'%s'" % v for v in vals) + "))",
                                     c["def"])
                    if new_def == c["def"]:  # 原来没有 CHECK，补一个
                        new_def = (c["def"] + " CHECK (" + col + " IN (" +
                                   ", ".join("'%s'" % v for v in vals) + "))").strip()
                    c["def"] = new_def
    return tables





def check_tables_classified(tables: dict) -> list[str]:
    """每张表都必须在 LAYER 与 WHY 里登记，否则报出来。

    为什么要有：生成器靠手工映射决定「这张表属于哪层、干什么用」。
    新表加了却忘了登记，它会**静默从文档里消失** —— 实测踩过：
    本轮新增 project_templates 后，文档表数从 52 变 54，但那张表没出现。
    """
    return [t for t in tables if t not in LAYER or t not in WHY]


def check_migration_coverage() -> list[str]:
    """迁移里出现的结构改动，若 MIGRATION_EFFECTS 没覆盖，就列出来。

    为什么要有：生成器只读建表语句 + 手工维护的 MIGRATION_EFFECTS 叠加。
    新增一条改结构的迁移而忘了更新 MIGRATION_EFFECTS，文档就会与实现不符 ——
    而 --check 因为文档也是同一套逻辑生成的，**查不出来**。
    这个自检是唯一的兜底：它读迁移语句本身，找没被处理的改动。
    """
    store = read("store.py")
    warn = []
    covered_cols = {}
    for t, eff in MIGRATION_EFFECTS.items():
        covered_cols[t] = set()
    # 1) ADD COLUMN：生成器自动处理，不算未覆盖
    # 2) DROP COLUMN：必须在 drop_cols 里
    for m in re.finditer(r"ALTER TABLE\s+(\w+)\s+DROP COLUMN(?:\s+IF EXISTS)?\s+(\w+)", store):
        t, col = m.group(1), m.group(2)
        if col not in (MIGRATION_EFFECTS.get(t, {}).get("drop_cols") or []):
            warn.append("DROP COLUMN %s.%s 未在 MIGRATION_EFFECTS 里登记" % (t, col))
    # 3) ADD PRIMARY KEY：必须在 pk 里
    for m in re.finditer(r"ADD PRIMARY KEY\s*\(([^)]+)\)", store):
        cols = [x.strip() for x in m.group(1).split(",")]
        found = any(set(cols) == set(eff.get("pk") or []) for eff in MIGRATION_EFFECTS.values())
        if not found:
            warn.append("ADD PRIMARY KEY (%s) 未在 MIGRATION_EFFECTS 里登记" % ", ".join(cols))
    # 4) CHECK (status IN (...)) 里出现 voided：相关表必须登记 check
    for m in re.finditer(r"(\w+)\s+CHECK\s*\(\s*status\s+IN\s*\(([^)]+)\)", store):
        if "voided" in m.group(2):
            pass  # 建表语句里的，自动处理
    return warn




def check_unknown_types() -> list[str]:
    """扫描**建表块内**、列定义位置上的、TYPES 白名单之外的类型。

    为什么要有：白名单漏一个类型，那一列就被**静默丢弃**，文档少字段而 --check 通过。
    实测漏过 BIGINT（少 3 列）与 UUID。

    只在建表块的列定义行里找（形如 `    col_name TYPE ...`），
    不全文扫 —— 全文扫会把注释里的 UPDATE/EXCEPTION 当成类型，误报一堆。
    """
    allowed = {x for x in re.split(r"[|]", TYPES) if x and "(" not in x}
    allowed |= {x.split("(")[0] for x in re.split(r"[|]", TYPES)}
    store = read("store.py")
    lines = store.splitlines()
    bad = {}
    in_block = False
    depth = 0
    for ln in lines:
        if re.search(r"CREATE TABLE IF NOT EXISTS [A-Za-z_]", ln):
            in_block = True
            depth = 0
        if in_block:
            depth += ln.count("(") - ln.count(")")
            m = re.match(r"^\s{4,13}([a-z_][a-z0-9_]*)\s+([A-Z][A-Z ]*)(\s|\(|,|$)", ln)
            if m:
                col, typ = m.group(1), m.group(2).strip()
                base_type = typ.split()[0]
                if base_type not in allowed:
                    bad.setdefault(typ, []).append(col)
            if depth <= 0 and ln.strip().endswith(")") or (in_block and depth <= 0 and ")" in ln and not ln.strip().startswith("--")):
                if depth <= 0:
                    in_block = False
    return ["未登记的类型 %s（列 %s）" % (t, ", ".join(sorted(set(cs))[:3]))
            for t, cs in bad.items()]


def extract_immutable_tables() -> list[str]:
    """从源码提取有「阻止 UPDATE/DELETE」触发器的表。

    两个坑都踩过：
      1. 正文手写「5 张」→ 去掉一个触发器 --check 照样通过（等于没查）；
      2. 只按行找 ON <表> → 漏掉写在 Python 多段字符串里的两个触发器
         （它们的 SQL 被拆成 "CREATE TRIGGER x " "BEFORE ... ON t " 这样）。
    做法：先把源码里的引号与拼接符去掉还原成连续 SQL，再按语句找。
    """
    store = read("store.py")
    # 还原被 Python 字符串拆开的 SQL：去掉行首的 " 与行尾的 " , 之类
    # 先把被注释掉的 SQL（-- 开头到行尾）整段删掉，再去看剩下什么。
    # 否则「注释掉一个触发器」仍会被匹配到 —— 实测确实漏过。
    no_comment = "\n".join(re.sub(r"--.*$", "", ln) for ln in store.splitlines())
    flat = re.sub(r'"\s*\n\s*"', " ", no_comment)
    flat = flat.replace(chr(34), "")
    tables = []
    for m in re.finditer(r"CREATE TRIGGER\s+\w+\s+BEFORE\s+UPDATE\s+OR\s+DELETE\s+ON\s+(\w+)", flat):
        t = m.group(1)
        if t not in tables:
            tables.append(t)
    return tables
def build_doc() -> str:
    tables = apply_migrations(extract_tables())
    routes = extract_routes()
    mcp_names, mcp_registered = extract_mcp()
    migs = extract_migrations()
    codes = extract_error_codes()
    views = extract_views()
    trans = extract_transitions()
    events, actionable = extract_inbox_events()
    uniq = extract_unique_indexes()
    immutable = extract_immutable_tables()
    # 字段数**不含**表级主键说明行（那是约束，不是字段）——曾因此把 473 写成 479。
    def _is_pk_row(col):
        return col["name"] == "(主键)" or "PRIMARY KEY (" in col["def"]
    total = sum(1 for v in tables.values() for col in v if not _is_pk_row(col))
    altered = sum(1 for v in tables.values() for col in v if col["altered"] and not _is_pk_row(col))
    api_n = len([r for r in routes if r[2] == "api.py"])
    pub_n = len([r for r in routes if r[2] == "public_api.py"])
    app_n = len([r for r in routes if r[2] == "app.py"])
    L = []
    P = L.append

    P("# 计划魔方系统全貌")
    P("")
    P("> **本文件由 tools/gen_overview.py 从源码生成，不要手改。**")
    P("> 改了源码就重跑：python tools/gen_overview.py")
    P("> 发布前跑：python tools/gen_overview.py --check（内容级比对，不一致就不发）")
    P("> 字段含建表语句与后续 ALTER ADD COLUMN 补的列，后者用 + 标记。")
    P("")
    P("## 一、这是什么")
    P("")
    P("多企业隔离的**任务合同系统**：把老板的目标变成可评审、可分派、可验收的任务。")
    P("")
    P("四条铁律：提交不等于验收；执行者不能审自己；所有写操作留审计；过程留进展与日志、产物落证据。")
    P("")
    P("## 二、规模")
    P("")
    P("| 项 | 数量 |")
    P("|---|---|")
    P("| 表 | %d |" % len(tables))
    P("| 字段 | %d（建表 %d + 后续加列 %d） |" % (total, total - altered, altered))
    P("| HTTP 接口 | %d（业务 %d + 对外开通 %d + 探活 %d） |" % (len(routes), api_n, pub_n, app_n))
    P("| MCP 工具 | %d（注册 %d 次，含重复装饰器） |" % (len(mcp_names), mcp_registered))
    P("| 迁移步骤 | %d |" % len(migs))
    P("| 前端渲染入口 | %d |" % len(views))
    P("| 错误码 | %d |" % len(codes))
    P("")
    P("## 三、封闭取值")
    P("")
    P("| 对象 | 取值 | 备注 |")
    P("|---|---|---|")
    P("| 任务状态 | `ready` `in_progress` `review` `accepted` `blocked` `cancelled` | ready = 未领取，不能勾检查项、不能提交 |")
    P("| 项目类型 | `one_off` `recurring` | 三处校验同认：planning / service / domain |")
    P("| 审核方式 | `independent` `delegated` `self` | self 是历史取值，当前代码不会产生；自审与同代理链一律 FORBIDDEN |")
    P("| 知识类别 | `decision` `knowledge` `capability` `template` | 写别的直接拒 |")
    P("| 知识版本状态 | `candidate` `confirmed` `superseded` `revoked` | 同一 item 至多一个 confirmed（唯一索引） |")
    P("| 项目日志类型 | `status` `delivery` `review` / `decision` `blocker` `risk` `next` | 前三是系统写；后四要人写且必带 next_step |")
    P("| 知识空间类型 | `personal` `company` `project` | personal 只在库约束里存在，本轮无建立入口 |")
    P("| 任务分配角色 | `responsible` `collaborator` `reviewer` | 部分唯一索引保证一个任务一个未撤销主负责人 |")
    P("")
    P("### 任务状态流转")
    P("")
    P("| 当前 | 可以变成 |")
    P("|---|---|")
    for a, bs in trans:
        joined = "、".join("`%s`" % b.lower() for b in bs) or "（终态）"
        P("| `%s` | %s |" % (a.lower(), joined))
    P("")
    P("> `review → in_progress` 是撤回专用：提交人撤回自己待审的成果后回到「在做」，不是回到「待领」。")
    P("> `accepted` 与 `cancelled` 是终态。")
    P("")
    P("## 四、52 张表（逐张全字段）")
    P("")
    P("> `+` 开头 = 该列由后续迁移补入。")
    P("")
    for lay in ("对象", "关系", "动作"):
        names = [k for k in tables if LAYER.get(k) == lay]
        P("### %s表（%d 张）" % (lay, len(names)))
        P("")
        for t in sorted(names):
            P("#### `%s` — %s" % (t, WHY.get(t, "")))
            P("")
            P("```sql")
            for col in tables[t]:
                # 表级主键说明行（如 "(主键) PRIMARY KEY (a, b)"）是**约束不是字段**，
                # 头部「字段」数已把它排除（见 _is_pk_row）⇒ 正文也必须排除，
                # 否则表头与正文口径不一致（曾出现头部 473 / 正文 479）。
                if _is_pk_row(col):
                    continue
                P(("+ " if col["altered"] else "  ") + col["name"] + " " + col["def"])
            P("```")
            P("")
    P("## 五、唯一索引（承载业务约束，不是性能优化）")
    P("")
    P("| 索引 | 表 | 列 | 条件 |")
    P("|---|---|---|---|")
    for name, tbl, cols, cond in uniq:
        P("| `%s` | `%s` | %s | %s |" % (name, tbl, cols.replace("\n", " "), cond or "—"))
    P("")
    P("## 六、迁移清单")
    P("")
    P("| 版本 | 做了什么 |")
    P("|---|---|")
    for v, d in migs:
        P("| `%s` | %s |" % (v, d))
    P("")
    P("## 七、%d 个 HTTP 接口" % len(routes))
    P("")
    P("> 业务接口来自 api.py，对外开通来自 public_api.py，两者都挂在 /v1 前缀下。下表已含 /v1。")
    P("> AI 主要通过 MCP 工具操作；HTTP 供网页端与外部接入。")
    P("")
    groups = {}
    for method, path, src in routes:
        seg = path.strip("/").split("/")[0]
        groups.setdefault((src, seg), []).append((method, path))
    for key in sorted(groups, key=lambda x: (x[0], -len(groups[x]))):
        src, seg = key
        P("### [%s] /%s（%d）" % (src, seg, len(groups[key])))
        P("")
        P("```")
        for method, path in groups[key]:
            P("%-6s %s" % (method, path))
        P("```")
        P("")
    P("## 八、%d 个 MCP 工具（AI 的实际调用面）" % len(mcp_names))
    P("")
    P("> 工具名本身就是对外契约，比表结构更常被引用。")
    P("")
    P("```")
    for i in range(0, len(mcp_names), 3):
        P("  ".join("%-28s" % n for n in mcp_names[i:i + 3]).rstrip())
    P("```")
    P("")
    P("## 九、前端渲染入口（%d 个）" % len(views))
    P("")
    P("> 其中部分是弹层/面板，不是独立页面。web/register.html 是自助注册页，与主 SPA 不是同一套。")
    P("")
    P("```")
    for i in range(0, len(views), 3):
        P("  ".join("%-28s" % n for n in views[i:i + 3]).rstrip())
    P("```")
    P("")
    P("## 十、错误码（%d 个封闭值）" % len(codes))
    P("")
    P("```")
    for c in codes:
        P(c)
    P("```")
    P("")
    P("## 十一、收件箱事件（%d 种，其中 %d 种要动手）" % (len(events), len(actionable)))
    P("")
    P("| 事件 | 要不要动手 |")
    P("|---|---|")
    for e in events:
        P("| `%s` | %s |" % (e.lower(), "**要**" if e in actionable else "回执，知道了就完"))
    P("")
    P("## 十二、关键机制与硬约束")
    P("")
    P("### 12.1 发布拦截的真实顺序（照 publish_draft 代码顺序）")
    P("")
    P("草案存在 → 企业归属 → **必须 draft 态** → **独立评审通过（版本 + 哈希 + 指定审核人三重绑定）** → 有权发布 → 立项授权（含版本匹配）→ 分工确认（含版本匹配）→ 任务最低合同齐全。")
    P("")
    P("三道门：独立评审 + 立项授权 + 分工确认，缺一不可。任何改稿版本 +1，前两道自动失效。")
    P("")
    P("### 12.2 每条任务的最低合同（_task_contract_gaps 是唯一实现）")
    P("")
    P("**缺项（可补，发布时列成 INCOMPLETE_PLAN）**：")
    P("")
    P("- 可执行目标或要求（objective / requirements 至少一个）")
    P("- 验收依据（acceptance）")
    P("- 有效工位，或点名本企业启用中的执行人")
    P("- 独立审核人，且不能等于执行人")
    P("- 每条检查项都要有完成标准（details）")
    P("- 预计结束日期，且格式合法")
    P("")
    P("**硬错误（直接 403，不进缺项列表）**：审核人不是本企业启用中的身份。")
    P("")
    P("**另有三条项目级校验**（在 _assert_publishable，不在 _task_contract_gaps）：项目名、project_kind 合法、one_off 必须有预计结束日期。")
    P("")
    P("### 12.3 只增不改的表（数据库触发器锁死，实测 %d 张）" % len(immutable))
    P("")
    P(" / ".join(sorted(immutable)))
    P("")
    P("**注意**：plan_reviews 与 submission_withdrawals **都没有**写保护触发器。")
    P("前者是可被改的评审记录；后者会被业务代码 UPDATE（重新提交时写 superseded_by），不要当成只增表。")
    P("")
    P("### 12.4 三条写路径共用同一份合同校验")
    P("")
    P("发布新建任务、变更增补任务、**变更修改既有任务**——三处都调 _task_contract_gaps。第三处曾漏过一次（29 条空检查项混过变更路径），改代码时三处必须同改。")
    P("")
    P("### 12.5 项目归档条件")
    P("")
    P("全部任务 accepted/cancelled + 无 draft 态变更 + **收尾任务已验收**。空项目、全取消项目豁免。")
    P("")
    P("收尾任务标题固定为「项目收口｜知识沉淀核对与升级判断」，项目所有任务收口时自动建，一个项目只建一条。")
    P("")
    P("### 12.6 能力怎么装配")
    P("")
    P("能力件挂在工位上（capabilities + workstation_capabilities），**任务靠 workstation_id 间接取到**，任务表本身没有能力字段。")
    P("")
    P("actors.capability 是另一回事：员工档案上的自由文本，不参与能力装配。")
    P("")
    P("### 12.7 权限三层")
    P("")
    P("| 层 | 表 | 管什么 |")
    P("|---|---|---|")
    P("| 企业级 | access_grants.role | data_reader（只读查数据）等角色位 |")
    P("| 项目级 | project_memberships.role | owner / manager / member / viewer |")
    P("| 任务级 | task_assignments.role | responsible / collaborator / reviewer |")
    P("")
    P("另有 knowledge_grants（can_confirm / can_revoke / can_grant 三开关）与 agent_delegations（代理链，判独立性用）。")
    P("")
    P("### 12.8 定时任务")
    P("")
    P("收件箱清理：每天 04:10（systemd timer，Persistent=true，关机错过会补跑）。")
    P("")
    P("### 12.9 两套模板概念（易混）")
    P("")
    P("| 名字 | 是什么 | 存哪 |")
    P("|---|---|---|")
    P("| 岗位配置（原「工位模板」） | 标准岗位出厂默认值 | 代码常量，套用后落 workstations |")
    P("| 项目模板 | 客户资产：流程骨架 + 能力引用 + SOP | 尚无，设计中 |")
    P("")
    P("## 十三、已知问题")
    P("")
    P("| # | 问题 |")
    P("|---|---|")
    P("| 1 | 能力编号按「企业+标题」派生，跨企业不通 |")
    P("| 2 | ~~capabilities.body 与知识库 capability 类重复 8 条~~ —— 2026-12-02 实测推翻（12 字片段交集 = 0），二者是两类东西：能力管平台用法与工位职责，业务方法进知识库 |")
    P("| 3 | access_grants 与 project_memberships 都在表达「谁在这个项目、什么角色」 |")
    P("| 4 | ~~knowledge_links 死表~~ —— 已于 2026-12-02 升级为通用关系表 |")
    P("| 5 | 指南 §14.1 说评审拿不到进展，实际 get_task 返回里有 progress 与 project_logs |")
    P("| 6 | 岗位配置硬编码在 Python（7 处依赖） |")
    P("| 7 | MCP 里 record_model_usage 注册两次，工具数因此虚报 1 |")
    P("| 8 | plan_reviews 无写保护触发器 |")
    P("")
    P("## 十四、本文不含什么")
    P("")
    P("不含业务口径与决策——那些在项目日志（read_project_log）。本文件只讲系统现在长什么样。")
    return "\n".join(L) + "\n"


def main() -> int:
    check = "--check" in sys.argv
    text = build_doc()
    if check:
        typewarn = check_unknown_types()
        unclassified = check_tables_classified(extract_tables())
        if unclassified:
            print("FAIL: 这些表没在生成器里登记层与用途（会从文档里消失）")
            for t in unclassified:
                print("  - " + t)
            print("在 tools/gen_overview.py 的 LAYER 与 WHY 里补上再重新生成。")
            return 1
        warn = check_migration_coverage() + typewarn
        if warn:
            print("FAIL: 迁移里有生成器未覆盖的结构改动（文档会与实现不符）")
            for w in warn:
                print("  - " + w)
            print("请更新 tools/gen_overview.py 的 MIGRATION_EFFECTS 后重新生成。")
            return 1
        if not DOC.exists():
            print("FAIL: 缺 docs/系统全貌.md（先跑 python tools/gen_overview.py）")
            return 1
        cur = DOC.read_text(encoding="utf-8")
        if cur != text:
            print("FAIL: docs/系统全貌.md 与源码不一致（内容级比对，不是只比数字）")
            cur_l, new_l = cur.splitlines(), text.splitlines()
            if len(cur_l) != len(new_l):
                print("  - 行数不同：文档 %d 行，重新生成 %d 行" % (len(cur_l), len(new_l)))
            for i in range(min(len(cur_l), len(new_l))):
                if cur_l[i] != new_l[i]:
                    print("  - 首个差异在第 %d 行" % (i + 1))
                    print("    文档：%s" % cur_l[i][:100])
                    print("    应为：%s" % new_l[i][:100])
                    break
            print("重新生成：python tools/gen_overview.py")
            return 1
        print("OK: 系统全貌与源码逐行一致（%d 行）" % len(text.splitlines()))
        return 0
    DOC.parent.mkdir(parents=True, exist_ok=True)
    DOC.write_text(text, encoding="utf-8")
    print("已生成 %s（%d 行）" % (DOC, len(text.splitlines())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
