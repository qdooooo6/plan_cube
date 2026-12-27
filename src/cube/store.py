"""PostgreSQL 持久层：连接、事务与 B01 最小实体结构。

设计约束（来自冻结计划 §2.4）：
- 单企业实例，不做多租户 SaaS；
- submissions / reviews / audit_events 只允许 INSERT；
- 幂等键唯一回执；
- 对象归属 organization_id 校验。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

_ENGINES: dict[str, Engine] = {}

# B01 最小实体结构。执行顺序即建表顺序。
# 注意：submissions / reviews / audit_events 的不可变性由下方触发器强制，不靠应用层自觉。
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS organizations (
    organization_id   TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS actors (
    actor_id          TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    kind              TEXT NOT NULL CHECK (kind IN ('human', 'agent')),
    name              TEXT NOT NULL,
    active            BOOLEAN NOT NULL DEFAULT TRUE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS external_identities (
    identity_id       TEXT PRIMARY KEY,
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    channel           TEXT NOT NULL,
    external_subject  TEXT NOT NULL,
    UNIQUE (channel, external_subject)
);

-- AI/MCP 接入令牌只存安全哈希；明文只在签发时提供一次。
CREATE TABLE IF NOT EXISTS credentials (
    id                TEXT PRIMARY KEY,
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    token_hash        TEXT NOT NULL UNIQUE,
    is_admin          BOOLEAN NOT NULL DEFAULT FALSE,
    issued_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at        TIMESTAMPTZ,
    revoked_at        TIMESTAMPTZ
);

-- 个人 AI 代表哪位真人，以及能代做什么；独立 AI 不冒充人。
CREATE TABLE IF NOT EXISTS agent_delegations (
    delegation_id     TEXT PRIMARY KEY,
    agent_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    human_actor_id    TEXT REFERENCES actors(actor_id),
    scope             TEXT NOT NULL DEFAULT '[]',
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at        TIMESTAMPTZ,
    revoked_at        TIMESTAMPTZ
);

-- 身份/项目授权。与 knowledge_grants 是两套不同实体，不合并。
CREATE TABLE IF NOT EXISTS access_grants (
    grant_id          TEXT PRIMARY KEY,
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    project_id        TEXT,
    role              TEXT NOT NULL,
    granted_by        TEXT NOT NULL REFERENCES actors(actor_id),
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS project_memberships (
    project_id        TEXT NOT NULL,
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    role              TEXT NOT NULL CHECK (role IN ('owner', 'manager', 'member', 'viewer')),
    granted_by        TEXT NOT NULL REFERENCES actors(actor_id),
    revoked_at        TIMESTAMPTZ,
    PRIMARY KEY (project_id, actor_id)
);

CREATE TABLE IF NOT EXISTS projects (
    project_id        TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    owner_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    name              TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 1,
    external_authority TEXT,             -- NULL=本企业原生; 'github'=GitHub 唯一权威，只读
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS project_drafts (
    draft_id          TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    owner_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    scope             TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 1,
    payload           JSONB NOT NULL,
    status            TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published')),
    confirmed_at      TIMESTAMPTZ,
    -- 「谁起草」与「谁授权」：**独立两列，不进 payload**（进 payload 会改内容哈希，
    -- 把已通过的评审推翻）。起草人 = 实际动笔的那个身份；授权方 = 有权确认分工的人。
    -- owner_actor_id 仍是草案所有者（= 发布后自动成为项目 owner），不因这两列改变。
    drafted_by        TEXT,
    authorizer_actor_id TEXT,
    -- 「立项授权」：老板（授权方）对**项目本身立项**的显式、版本绑定确认。
    -- 与「分工确认」(assignment_confirmed_*) 是**两个互相独立**的硬门禁：
    -- 立项授权管「这个项目该不该立」，分工确认管「派给谁干」。
    -- 两者都存成独立列、不进 payload（进 payload 会改内容哈希、推翻已通过评审）。
    -- 版本绑定：立项授权的是当时那一版；改稿后版本 +1，授权自动失效，要重新授权。
    project_authorized_by TEXT,
    project_authorized_at TIMESTAMPTZ,
    project_authorized_version INTEGER,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS milestones (
    milestone_id      TEXT PRIMARY KEY,
    project_id        TEXT NOT NULL REFERENCES projects(project_id),
    name              TEXT NOT NULL,
    position          INTEGER NOT NULL DEFAULT 0
);

-- ============================================================ 工位（公司的长期职责与工作能力）
-- 工位不是「真人的岗位」也不是「AI 的角色」，而是公司的一份工作标准。
-- 真人和 AI 用同一套工位事实，不拆成两个系统。

CREATE TABLE IF NOT EXISTS workstations (
    workstation_id    TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    name              TEXT NOT NULL,          -- 工位名称
    responsibility    TEXT NOT NULL,          -- 这个工位负责什么
    work_standard     TEXT,                   -- 做到什么程度算合格
    skills            JSONB,                  -- 相关 Skills
    knowledge_entry   TEXT,                   -- 授权知识入口（读哪里）
    template_key      TEXT,                   -- 由哪个工位模板落库而来（可空）
    active            BOOLEAN NOT NULL DEFAULT TRUE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 一个员工可承担多个工位；一个工位可由多名员工承担，也可更换。
CREATE TABLE IF NOT EXISTS workstation_assignments (
    assignment_id     TEXT PRIMARY KEY,
    workstation_id    TEXT NOT NULL REFERENCES workstations(workstation_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    granted_by        TEXT NOT NULL REFERENCES actors(actor_id),
    note              TEXT,
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_ws_assign_actor ON workstation_assignments (actor_id, revoked_at);
CREATE INDEX IF NOT EXISTS ix_ws_assign_ws    ON workstation_assignments (workstation_id, revoked_at);

CREATE TABLE IF NOT EXISTS tasks (
    task_id           TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    milestone_id      TEXT NOT NULL REFERENCES milestones(milestone_id),
    title             TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'ready'
                      CHECK (status IN ('ready', 'in_progress', 'review', 'accepted', 'blocked', 'cancelled')),
    version           INTEGER NOT NULL DEFAULT 1,
    external_task_ref TEXT,             -- GitHub 权威任务只读引用
    -- ── 执行上下文：AI 接单时必须拿到的结构化信息 ──
    objective         TEXT,              -- 目标：这件事要达成什么
    context           TEXT,              -- 背景：为什么做、给谁看
    requirements      JSONB,             -- 要求：具体要满足的条件
    inputs            JSONB,             -- 输入资料：可用资料与其授权入口
    acceptance        JSONB,             -- 交付标准：怎样算做完
    workstation_id    TEXT REFERENCES workstations(workstation_id),  -- 需要哪个工位
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS checklist_items (
    checklist_id      TEXT PRIMARY KEY,
    task_id           TEXT NOT NULL REFERENCES tasks(task_id),
    body              TEXT NOT NULL,
    done              BOOLEAN NOT NULL DEFAULT FALSE,
    position          INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id           TEXT NOT NULL REFERENCES tasks(task_id),
    depends_on        TEXT NOT NULL REFERENCES tasks(task_id),
    PRIMARY KEY (task_id, depends_on)
);

-- 一个任务只有一名当前主负责人（按未撤销有效责任关系唯一）。
CREATE TABLE IF NOT EXISTS task_assignments (
    task_id           TEXT NOT NULL REFERENCES tasks(task_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    role              TEXT NOT NULL CHECK (role IN ('responsible', 'collaborator', 'reviewer')),
    granted_by        TEXT NOT NULL REFERENCES actors(actor_id),
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_task_single_responsible
    ON task_assignments (task_id, role)
    WHERE role = 'responsible' AND revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS task_questions (
    question_id      TEXT PRIMARY KEY,
    task_id          TEXT NOT NULL REFERENCES tasks(task_id),
    organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),
    asked_by         TEXT NOT NULL REFERENCES actors(actor_id),
    question         TEXT NOT NULL,
    answer           TEXT,
    answered_by      TEXT REFERENCES actors(actor_id),
    status           TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'answered', 'withdrawn')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    answered_at      TIMESTAMPTZ
);

-- 任务进展正文。看板要显示「员工做到哪一步」，不能只剩审计里的前 200 字。
CREATE TABLE IF NOT EXISTS task_progress_notes (
    note_id          TEXT PRIMARY KEY,
    task_id          TEXT NOT NULL REFERENCES tasks(task_id),
    organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),
    actor_id         TEXT NOT NULL REFERENCES actors(actor_id),
    delegation_id    TEXT REFERENCES agent_delegations(delegation_id),
    note             TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_task_progress_notes_task
    ON task_progress_notes (task_id, created_at DESC);

CREATE TABLE IF NOT EXISTS personal_notes (
    note_id           TEXT PRIMARY KEY,
    owner_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    content           TEXT NOT NULL,
    version           INTEGER NOT NULL DEFAULT 1,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS evidence_objects (
    evidence_id       TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    uploaded_by       TEXT NOT NULL REFERENCES actors(actor_id),
    content_hash      TEXT NOT NULL,
    byte_size         INTEGER NOT NULL,
    storage_path      TEXT NOT NULL,
    original_filename TEXT,
    mime_type         TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS idempotency_receipts (
    idempotency_key   TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    action            TEXT NOT NULL,
    result_id         TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================================ 知识层（T05）

CREATE TABLE IF NOT EXISTS knowledge_spaces (
    space_id          TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    space_type        TEXT NOT NULL CHECK (space_type IN ('personal', 'company', 'project')),
    owner_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    project_id        TEXT,
    name              TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 空间归档（2026-11-16 P3-2）：只读冻结，不删任何条目与版本。
ALTER TABLE knowledge_spaces ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS knowledge_items (
    item_id           TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    space_id          TEXT NOT NULL REFERENCES knowledge_spaces(space_id),
    owner_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    title             TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 版本状态机：candidate -> confirmed -> superseded / revoked
CREATE TABLE IF NOT EXISTS knowledge_versions (
    version_id        TEXT PRIMARY KEY,
    item_id           TEXT NOT NULL REFERENCES knowledge_items(item_id),
    version_no        INTEGER NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('candidate', 'confirmed', 'superseded', 'revoked')),
    body              TEXT NOT NULL,
    source            TEXT NOT NULL,
    task_id           TEXT,
    proposed_by       TEXT NOT NULL REFERENCES actors(actor_id),
    delegation_id     TEXT REFERENCES agent_delegations(delegation_id),
    content_hash      TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ,
    UNIQUE (item_id, version_no)
);
-- 同一 item 至多一个当前有效版本，由数据库强制而不是靠应用层自觉
CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_single_confirmed
    ON knowledge_versions (item_id) WHERE status = 'confirmed';
-- 同一条目至多一个待确认候选（2026-11-16 P3-2 并发加固）：
-- 只靠应用层「先查后插」在并发下会漏——两个新版候选可能同时插进来互相覆盖。
-- 由数据库强制，应用层把唯一冲突翻译成业务错误。
CREATE UNIQUE INDEX IF NOT EXISTS ux_knowledge_single_candidate
    ON knowledge_versions (item_id) WHERE status = 'candidate';

-- 提案的**请求编号**（2026-11-16 P3 最终收口）：
-- 超时重试要能查回上一次的真实结果，就得把客户端给的编号落下来。
-- 作用域与既有收据一致：编号属于「某个身份的某个动作」，不是全局字符串。
-- 只加可空列，不回填旧行、不改旧行语义；旧行一律 NULL（= 无编号）。
ALTER TABLE knowledge_versions ADD COLUMN IF NOT EXISTS idempotency_key TEXT;

CREATE TABLE IF NOT EXISTS knowledge_grants (
    grant_id          TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    space_id          TEXT REFERENCES knowledge_spaces(space_id),
    item_id           TEXT REFERENCES knowledge_items(item_id),
    can_confirm       BOOLEAN NOT NULL DEFAULT FALSE,
    can_revoke        BOOLEAN NOT NULL DEFAULT FALSE,
    can_grant         BOOLEAN NOT NULL DEFAULT FALSE,
    granted_by        TEXT NOT NULL REFERENCES actors(actor_id),
    granted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS knowledge_reviews (
    review_id         TEXT PRIMARY KEY,
    version_id        TEXT NOT NULL REFERENCES knowledge_versions(version_id),
    item_id           TEXT NOT NULL REFERENCES knowledge_items(item_id),
    reviewer_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
    delegation_id     TEXT REFERENCES agent_delegations(delegation_id),
    decision          TEXT NOT NULL CHECK (decision IN ('confirm', 'revoke')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS knowledge_links (
    link_id           TEXT PRIMARY KEY,
    from_item_id      TEXT NOT NULL REFERENCES knowledge_items(item_id),
    to_item_id        TEXT NOT NULL REFERENCES knowledge_items(item_id),
    relation          TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 不可变表：只允许 INSERT
CREATE TABLE IF NOT EXISTS submissions (
    submission_id     TEXT PRIMARY KEY,
    task_id           TEXT NOT NULL REFERENCES tasks(task_id),
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    submitted_by      TEXT NOT NULL REFERENCES actors(actor_id),
    delegation_id     TEXT REFERENCES agent_delegations(delegation_id),
    evidence_id       TEXT NOT NULL REFERENCES evidence_objects(evidence_id),
    evidence_hash     TEXT NOT NULL,
    evidence_version  INTEGER NOT NULL DEFAULT 1,
    summary           TEXT NOT NULL,
    -- P1-1 §29（2026-11-14）已验收成果更正链路：
    -- 一条「更正提交」通过本列指向它要更正的**已验收**原成果。
    -- submissions 表只增不改（触发器锁写），所以更正只新增一条待审提交并关联原成果，
    -- 原 accepted 行、旧审计与原件一律不覆盖，历史可查、可追。
    corrects_submission_id TEXT REFERENCES submissions(submission_id),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- P1-1（2026-11-13）成果撤回：**撤回是独立事件，不是改旧行**。
-- submissions 表在数据库层被触发器锁成只增不改（cube_block_mutation），
-- 这正是「已验收历史不覆盖」的架构级保证 —— 撤回不能去 UPDATE 那张表，
-- 否则一改就把「历史不可篡改」这条防线拆了。所以撤回另起一张事件表：
-- 一条撤回 = 一行 INSERT；被撤回的那条提交原样保留，历史可查、可追。
-- superseded_by 记「撤回后重新提交的那一条」，构成更正链路。
CREATE TABLE IF NOT EXISTS submission_withdrawals (
    withdrawal_id     TEXT PRIMARY KEY,
    submission_id     TEXT NOT NULL REFERENCES submissions(submission_id),
    task_id           TEXT NOT NULL REFERENCES tasks(task_id),
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    withdrawn_by      TEXT NOT NULL REFERENCES actors(actor_id),
    reason            TEXT,
    superseded_by     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS reviews (
    review_id         TEXT PRIMARY KEY,
    submission_id     TEXT NOT NULL REFERENCES submissions(submission_id),
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    reviewer_actor_id TEXT NOT NULL REFERENCES actors(actor_id),
    acting_for        TEXT REFERENCES actors(actor_id),
    delegation_id     TEXT REFERENCES agent_delegations(delegation_id),
    review_mode       TEXT NOT NULL CHECK (review_mode IN ('independent', 'delegated', 'self')),
    decision          TEXT NOT NULL CHECK (decision IN ('accept', 'reject')),
    reason            TEXT,
    evidence_hash     TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_events (
    audit_id          TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    delegation_id     TEXT REFERENCES agent_delegations(delegation_id),
    action            TEXT NOT NULL,
    target_id         TEXT,
    detail            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 不可变性由数据库强制，而不是靠应用层自觉。
CREATE OR REPLACE FUNCTION cube_block_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'TABLE % IS IMMUTABLE: only INSERT is allowed', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_submissions_immutable ON submissions;
CREATE TRIGGER trg_submissions_immutable
    BEFORE UPDATE OR DELETE ON submissions
    FOR EACH ROW EXECUTE FUNCTION cube_block_mutation();

DROP TRIGGER IF EXISTS trg_reviews_immutable ON reviews;
CREATE TRIGGER trg_reviews_immutable
    BEFORE UPDATE OR DELETE ON reviews
    FOR EACH ROW EXECUTE FUNCTION cube_block_mutation();

DROP TRIGGER IF EXISTS trg_audit_events_immutable ON audit_events;
CREATE TRIGGER trg_audit_events_immutable
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION cube_block_mutation();

-- ============================================================ 公司初始化（v1.0.7）
--
-- 只为「公司第一次启用」补两张最小表，不动既有事实表。
-- 数量、准备情况一律由真实记录统计，不在这里维护第二份员工/工位名单。

-- 初始化进度：一公司一行，可保存、可刷新后续、可回头改。
-- steps 里存的是「向导自己的草稿与幂等台账」，不是业务事实。
CREATE TABLE IF NOT EXISTS company_setup (
    setup_id          TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL UNIQUE REFERENCES organizations(organization_id),
    current_step      TEXT NOT NULL DEFAULT 'company',
    steps             JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by        TEXT REFERENCES actors(actor_id)
);

-- 当前总控负责人：唯一当前 + 换人保留历史（撤销旧行、插入新行）。
-- 「总控」不是选一个工具厂商品牌就自动成立，是明确的工作职责与当前负责人。
CREATE TABLE IF NOT EXISTS org_leads (
    lead_id           TEXT PRIMARY KEY,
    organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    appointed_by      TEXT REFERENCES actors(actor_id),
    source            TEXT NOT NULL DEFAULT 'setup_wizard',
    appointed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at        TIMESTAMPTZ,
    note              TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_org_leads_active
    ON org_leads (organization_id) WHERE revoked_at IS NULL;
"""


def get_engine(database_url: str) -> Engine:
    """按连接串缓存 engine。

    这里曾经是进程级单例：同一进程内第二次传入不同的 DB URL 会静默返回
    第一个 engine，实测指向副本库的第二个 URL 悄悄连回了原库。
    后果不是「连接池没复用」这种小事——是**「把验证指向独立数据库」在同一
    进程内根本做不到**，独立复核会看起来做过了、实际连的还是同一个库。

    按 URL 分开缓存：同一 URL 复用连接池，不同 URL 各连各的。
    """
    eng = _ENGINES.get(database_url)
    if eng is None:
        eng = create_engine(
            database_url,
            pool_pre_ping=True,
            future=True,
        )
        _ENGINES[database_url] = eng
    return eng


def dispose_engines() -> None:
    """丢弃全部 engine 并关连接。用于测试里重建库后重连。"""
    for eng in list(_ENGINES.values()):
        eng.dispose()
    _ENGINES.clear()


# 增量迁移。CREATE TABLE IF NOT EXISTS 对已存在的表不会补列，
# 新增字段必须在这里显式 ALTER，否则老库会一直报 UndefinedColumn。
MIGRATIONS_SQL = """
-- 自动接单开关（Owner 2026-11-26 定稿）：挂在人（actor）身上，一个 actor 一行。
-- 不设任何 holder 类字段——不存在独占持有：任何该 actor 的有效 AI 连接都能开、能关、能查、能领。
-- 开关只决定「定时轮询要不要自动领活」，不控制能不能查、也不控制查得到什么。
CREATE TABLE IF NOT EXISTS auto_claim_switches (
    actor_id                TEXT PRIMARY KEY REFERENCES actors(actor_id),
    organization_id         TEXT NOT NULL REFERENCES organizations(organization_id),
    state                   TEXT NOT NULL DEFAULT 'off',
    enabled_at              TIMESTAMPTZ,
    disabled_at             TIMESTAMPTZ,
    disabled_by_actor_id    TEXT,
    last_seen_at            TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_auto_claim_org_state ON auto_claim_switches (organization_id, state);

-- 收件箱流转表（Owner 2026-11-26 定稿）：站内事件提醒，不是状态存储。
-- 收件人是 actor，不区分人/机；唯一索引建在 dedupe_key 上防重复。
-- 任务状态只存任务表一处，本表不存副本。不做任何站外外发。
CREATE TABLE IF NOT EXISTS inbox_items (
    item_id             TEXT PRIMARY KEY,
    organization_id     TEXT NOT NULL REFERENCES organizations(organization_id),
    recipient_actor_id  TEXT NOT NULL REFERENCES actors(actor_id),
    event_type          TEXT NOT NULL,
    project_id          TEXT,
    milestone_id        TEXT,
    task_id             TEXT,
    subject_type        TEXT,
    subject_id          TEXT,
    summary             TEXT NOT NULL,
    state               TEXT NOT NULL DEFAULT 'unread',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at             TIMESTAMPTZ,
    done_at             TIMESTAMPTZ,
    done_by             TEXT,
    done_action         TEXT,
    dedupe_key          TEXT NOT NULL,
    expires_at          TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_inbox_dedupe ON inbox_items (dedupe_key);
CREATE INDEX IF NOT EXISTS ix_inbox_recipient_state ON inbox_items (recipient_actor_id, state, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_inbox_org_project ON inbox_items (organization_id, project_id);

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS objective TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS context TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS requirements JSONB;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS inputs JSONB;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS acceptance JSONB;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS workstation_id TEXT REFERENCES workstations(workstation_id);
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS assigned_actor_id TEXT REFERENCES actors(actor_id);
CREATE INDEX IF NOT EXISTS ix_tasks_workstation ON tasks (workstation_id);
ALTER TABLE knowledge_items ADD COLUMN IF NOT EXISTS aliases JSONB;
ALTER TABLE knowledge_reviews ADD COLUMN IF NOT EXISTS reason TEXT;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS quoted JSONB;

-- 「老板确认分工」的记录：**独立三列，不进 payload**。
-- 进 payload 会改内容哈希 → 把已经通过的评审推翻，所以必须分开存。
-- 版本绑定：确认的是当时那一版；改稿后版本 +1，确认自动失效，要重新确认。
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS assignment_confirmed_by TEXT;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS assignment_confirmed_at TIMESTAMPTZ;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS assignment_confirmed_version INTEGER;

-- 「谁起草」与「谁授权」：同样**独立两列，不进 payload**。
-- 起草人 = 实际动笔的身份；授权方 = 有权确认分工的那个身份（默认公司总控）。
-- 确认权判给授权方后：AI 起草的草案，AI 自己点确认会被拒（FORBIDDEN）。
-- 旧数据没有这两列时回退到 owner_actor_id，行为与改动前一致。
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS drafted_by TEXT;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS authorizer_actor_id TEXT;

-- 「立项授权」：与「分工确认」互相独立、版本绑定的第二个硬门禁。
-- 立项授权管「项目该不该立」，分工确认管「派给谁干」。两者任一缺失都禁止发布。
-- 独立三列、不进 payload：进 payload 会改内容哈希，把已通过的评审推翻。
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS project_authorized_by TEXT;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS project_authorized_at TIMESTAMPTZ;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS project_authorized_version INTEGER;

-- P1-1（2026-11-13）成果撤回：撤回另起事件表，不改 submissions。
-- F08/S2：企业试用许可（每企业一行；仅服务端/运营侧可写；企业库内独立）。
-- status: trial=试用中（到期禁写），formal=已转正式（恢复写）。起止由真实开通成功事件写入。
CREATE TABLE IF NOT EXISTS trial_license (
    organization_id   TEXT PRIMARY KEY REFERENCES organizations(organization_id),
    status            TEXT NOT NULL DEFAULT 'trial',
    trial_start       TIMESTAMPTZ NOT NULL DEFAULT now(),
    trial_end         TIMESTAMPTZ NOT NULL,
    activated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by        TEXT,
    expired_flag      BOOLEAN NOT NULL DEFAULT FALSE
);
-- 既有库要能升上去，所以这里同样是 ALTER ... IF NOT EXISTS（新建库走上面的 CREATE TABLE）。
ALTER TABLE trial_license ADD COLUMN IF NOT EXISTS expired_flag BOOLEAN NOT NULL DEFAULT FALSE;
-- F08/S3：渠道码（运营侧受控创建/停用；只做识别与统计，不含佣金/钱包/客户数据权限）。
CREATE TABLE IF NOT EXISTS channel_codes (
    code              TEXT PRIMARY KEY,
    label             TEXT NOT NULL,
    active            BOOLEAN NOT NULL DEFAULT TRUE,
    created_by        TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    disabled_at       TIMESTAMPTZ
);
-- F08/S3：企业自注册申请（不含任何企业业务知识/任务；渠道归属只在 verified+ready 时固化）。
CREATE TABLE IF NOT EXISTS selfreg_applications (
    application_id    TEXT PRIMARY KEY,
    org_name          TEXT NOT NULL,
    admin_name        TEXT NOT NULL,
    email             TEXT NOT NULL,
    email_hash        TEXT NOT NULL,
    slug              TEXT NOT NULL,
    host              TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'pending',
    channel_candidate TEXT,
    channel_code      TEXT,
    verification_hash TEXT,
    verification_attempts INTEGER NOT NULL DEFAULT 0,
    verified_at       TIMESTAMPTZ,
    claim_hash        TEXT,
    claim_expires_at  TIMESTAMPTZ,
    claim_used_at     TIMESTAMPTZ,
    org_id            TEXT,
    activated_at      TIMESTAMPTZ,
    ready_at          TIMESTAMPTZ,
    install_resources JSONB,
    failure_reason    TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- F08/S3 安全修复：验证码过期时间与来源键（防换邮箱打满配额）。
ALTER TABLE selfreg_applications ADD COLUMN IF NOT EXISTS verification_expires_at TIMESTAMPTZ;
ALTER TABLE selfreg_applications ADD COLUMN IF NOT EXISTS client_key TEXT;
CREATE INDEX IF NOT EXISTS ix_selfreg_client_key ON selfreg_applications (client_key, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS ix_selfreg_email_hash ON selfreg_applications (email_hash);
CREATE UNIQUE INDEX IF NOT EXISTS ix_selfreg_slug ON selfreg_applications (slug);
CREATE UNIQUE INDEX IF NOT EXISTS ix_selfreg_host ON selfreg_applications (host);
CREATE INDEX IF NOT EXISTS ix_selfreg_channel ON selfreg_applications (channel_code);
ALTER TABLE submission_withdrawals ADD COLUMN IF NOT EXISTS reason TEXT;
ALTER TABLE submission_withdrawals ADD COLUMN IF NOT EXISTS superseded_by TEXT;

CREATE TABLE IF NOT EXISTS human_accounts (
    account_id        TEXT PRIMARY KEY,
    actor_id          TEXT NOT NULL UNIQUE REFERENCES actors(actor_id),
    login_name        TEXT NOT NULL UNIQUE,      -- 企业实例内唯一的规范化登录名
    password_hash     TEXT NOT NULL,             -- Argon2id 编码串，绝不返显
    enabled           BOOLEAN NOT NULL DEFAULT TRUE,
    must_change_pw    BOOLEAN NOT NULL DEFAULT FALSE,
    browser_admin     BOOLEAN NOT NULL DEFAULT FALSE,
    failed_attempts   INTEGER NOT NULL DEFAULT 0,
    locked_until      TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 可撤销的 Web 会话。存的是高熵随机值的哈希，明文只写 HttpOnly Cookie。
CREATE TABLE IF NOT EXISTS browser_sessions (
    session_id        TEXT PRIMARY KEY,
    account_id        TEXT NOT NULL REFERENCES human_accounts(account_id),
    actor_id          TEXT NOT NULL REFERENCES actors(actor_id),
    session_hash      TEXT NOT NULL UNIQUE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at        TIMESTAMPTZ NOT NULL,
    revoked_at        TIMESTAMPTZ
);

-- 真人工具连接标记。挂在 human Actor 的 credentials 上，不写 agent_delegations：
-- 一个真人可以有多把工具令牌，责任 actor_id 始终是他本人。
ALTER TABLE credentials ADD COLUMN IF NOT EXISTS connection_name TEXT;
ALTER TABLE credentials ADD COLUMN IF NOT EXISTS connection_kind TEXT;

-- 审计：记录请求的真实认证来源。历史行允许为空，新请求不得漏填。
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS credential_id TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS session_id TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS auth_method TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS connection_name TEXT;

-- 员工登记：能力/擅长是可选的自由文本，不另建 HR 表。
ALTER TABLE actors ADD COLUMN IF NOT EXISTS capability TEXT;

CREATE INDEX IF NOT EXISTS ix_browser_sessions_actor ON browser_sessions (actor_id);
CREATE INDEX IF NOT EXISTS ix_credentials_actor ON credentials (actor_id);
CREATE INDEX IF NOT EXISTS ix_audit_events_auth_source ON audit_events (auth_method, actor_id);

-- ============================================================ v1.3 §10.12.2 N1—N3 数据合同
-- M1 不可变历史：只用 ADD COLUMN ... NOT NULL DEFAULT 让历史行**读取为**新值，
-- 绝不 UPDATE submissions/reviews/audit_events 回填，也不动不可变触发器。

-- A. 计划草案的指定审核人（可空，旧草案默认未指定）
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS reviewer_actor_id TEXT;

-- B. 计划/变更审核，只追加，不往成果 reviews 表塞
CREATE TABLE IF NOT EXISTS plan_reviews (
    review_id          TEXT PRIMARY KEY,
    organization_id    TEXT NOT NULL REFERENCES organizations(organization_id),
    source_type        TEXT NOT NULL CHECK (source_type IN ('project_draft', 'task_change')),
    source_id          TEXT NOT NULL,
    source_version     INTEGER NOT NULL,
    content_hash       TEXT NOT NULL,
    content_snapshot   JSONB NOT NULL,
    reviewer_actor_id  TEXT NOT NULL REFERENCES actors(actor_id),
    acting_for         TEXT,
    decision           TEXT NOT NULL CHECK (decision IN ('accept', 'reject')),
    reason             TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source_type, source_id, source_version, reviewer_actor_id)
);
CREATE INDEX IF NOT EXISTS ix_plan_reviews_source
    ON plan_reviews (source_type, source_id, source_version);

-- C. 任务要求变更草案
CREATE TABLE IF NOT EXISTS task_change_drafts (
    change_id          TEXT PRIMARY KEY,
    organization_id    TEXT NOT NULL REFERENCES organizations(organization_id),
    project_id         TEXT NOT NULL REFERENCES projects(project_id),
    author_actor_id    TEXT NOT NULL REFERENCES actors(actor_id),
    reviewer_actor_id  TEXT REFERENCES actors(actor_id),
    version            INTEGER NOT NULL DEFAULT 1,
    status             TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'applied')),
    reason             TEXT NOT NULL,
    payload            JSONB NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_at         TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_task_change_project ON task_change_drafts (project_id);

-- D. 要求版本；历史行由 DEFAULT 在读取时生效，不回填
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS requirements_version INTEGER NOT NULL DEFAULT 1;

-- 任务顺序：同一里程碑内的先后。0 = 可以最早开工；数值越大越靠后。
-- 同一个 position 表示可以并行开工。**每个任务都必须有这一列**（默认 0 兼容存量）。
-- 为什么用 NUMERIC 而不是整数：已发布的顺序是定稿，后来要插一条任务时
-- 给个 0.5 就能插在 0 和 1 之间，已有任务的位置一个都不用动。
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS position NUMERIC(12,3) NOT NULL DEFAULT 0;
ALTER TABLE submissions ADD COLUMN IF NOT EXISTS requirements_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE submissions ADD COLUMN IF NOT EXISTS corrects_submission_id TEXT REFERENCES submissions(submission_id);

-- E. 只为固定 10 个有收据动作统一支持请求指纹，落在现收据表
ALTER TABLE idempotency_receipts ADD COLUMN IF NOT EXISTS request_fingerprint TEXT;

-- E2. 回执里存**首次结果原文**（总控 #6269455311 §1）。
-- 没有它，回放只能现读对象当前状态：对象后来被编辑/应用过时，
-- 回放会把「当前 version/hash」冒充成那一次操作的结果。
-- 只加可空列，不回填旧行、不改旧行语义。
ALTER TABLE idempotency_receipts ADD COLUMN IF NOT EXISTS result_payload JSONB;

-- 幂等键的作用域是「某个身份的某个动作」，不是全局字符串。
-- 原来 idempotency_key 是全局主键，于是别的 Actor 复用同一个键就能
-- 直接拿到原执行者的 result_id（独立复测报告 A F-04 / B E3f、E3g）。
-- 这里把主键改成 (idempotency_key, actor_id, action)：
-- 同键不同身份各自成立，互不回放；同身份同动作重试仍然只写一次。
DO $$
BEGIN
  IF EXISTS (
         SELECT 1 FROM pg_constraint
         WHERE conrelid = 'idempotency_receipts'::regclass AND contype = 'p'
       )
     AND NOT EXISTS (
         SELECT 1 FROM pg_constraint c
         WHERE c.conrelid = 'idempotency_receipts'::regclass AND c.contype = 'p'
           AND (SELECT count(*) FROM unnest(c.conkey)) = 3
       )
  THEN
    ALTER TABLE idempotency_receipts DROP CONSTRAINT idempotency_receipts_pkey;
    ALTER TABLE idempotency_receipts
      ADD PRIMARY KEY (idempotency_key, actor_id, action);
  END IF;
END $$;

-- ============================================================ v1.0.7 公司初始化
--
-- 工位模板标记：靠它保证「反复打开/刷新/重试不得重复建同名模板」。
-- 同一个公司里同一个模板键只能落一个工位。
ALTER TABLE workstations ADD COLUMN IF NOT EXISTS template_key TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS ux_workstations_template
    ON workstations (organization_id, template_key) WHERE template_key IS NOT NULL;

-- ============================================================ v1.1.0 增量列
--
-- 三组都是**可空**增量列，老行读出来就是 NULL：
-- 不回填、不改历史值、不批量补今天、不替历史项目编一个「不限」。
-- 迁移可重复执行（ADD COLUMN IF NOT EXISTS），不清库、不重建表。

-- ① 项目周期登记。
--    project_kind：one_off=一次性项目；recurring=长期反复做的项目；
--                  NULL=历史项目未登记（保持原样，不回填）。
--    expected_end_date：预计结束日期。one_off 必填；recurring 可以留空表示不限。
ALTER TABLE projects ADD COLUMN IF NOT EXISTS project_kind TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS expected_end_date DATE;

-- 类型只能是这两个值（NULL 允许）。约束用可重复执行的 DO 块加，
-- 不用裸 ADD CONSTRAINT——裸写法第二次执行会因重名直接失败。
DO $$
BEGIN
  IF NOT EXISTS (
         SELECT 1 FROM pg_constraint
         WHERE conrelid = 'projects'::regclass AND conname = 'ck_projects_project_kind'
       )
  THEN
    ALTER TABLE projects
      ADD CONSTRAINT ck_projects_project_kind
      CHECK (project_kind IS NULL OR project_kind IN ('one_off', 'recurring'));
  END IF;
END $$;

-- ② 检查项补充说明。历史检查项没有这一段内容，
--    显示时用已有的 body，不编造检查内容。
ALTER TABLE checklist_items ADD COLUMN IF NOT EXISTS details TEXT;

-- ④ 检查项前置依赖（Owner 2026-11-25：与 task_dependencies 对称）。
--    无前置的检查项可并行；有前置的必须先勾完前置。
CREATE TABLE IF NOT EXISTS checklist_dependencies (
    checklist_id TEXT NOT NULL REFERENCES checklist_items(checklist_id) ON DELETE CASCADE,
    depends_on   TEXT NOT NULL REFERENCES checklist_items(checklist_id) ON DELETE CASCADE,
    PRIMARY KEY (checklist_id, depends_on)
);

-- ③ 员工软删标记。删除**不**物理删成果/审核/审计：
--    只置 active=FALSE + deleted_at，保留最小身份墓碑与操作审计。
ALTER TABLE actors ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

-- ============================================================ v1.2.8 §10.17.1 A 组：作废草案、归档／恢复项目
--
-- 迁移纪律（合同原文）：
--   · **只定位本表本 status 约束**：按 pg_constraint 动态查名再 DROP/ADD，
--     约束名是 PG 自动生成的，不能硬编码；不宽泛删除 pg_constraint；
--   · **幂等**：约束里已经含 voided 就整段跳过，重复执行不报错、不动旧行；
--   · **保留其他约束与旧行**：只换这一条 CHECK，不重建表、不回填、不改旧行；
--   · **不关不可变保护**：submissions/reviews/audit_events 的触发器一个都不动。

-- ① 两张草案表：status 的 CHECK 扩一个取值 'voided'。
--    为什么落在 status 而不是另加一列：待审队列的四处 SQL 都按 status='draft' 过滤
--    （planning.my_pending_reviews），作废态一旦落在 status 上就**自动退出待审**，
--    不会出现「废掉的草案还挂在待审队列里」。
DO $$
DECLARE
    cname text;
BEGIN
    SELECT conname INTO cname
      FROM pg_constraint
     WHERE conrelid = 'project_drafts'::regclass
       AND contype = 'c'
       AND pg_get_constraintdef(oid) ILIKE '%status%'
       AND pg_get_constraintdef(oid) ILIKE '%draft%'
       AND pg_get_constraintdef(oid) NOT ILIKE '%voided%'
     LIMIT 1;
    IF cname IS NOT NULL THEN
        EXECUTE format('ALTER TABLE project_drafts DROP CONSTRAINT %I', cname);
        EXECUTE 'ALTER TABLE project_drafts ADD CONSTRAINT ck_project_drafts_status '
                || 'CHECK (status IN (''draft'', ''published'', ''voided''))';
    END IF;
END $$;

DO $$
DECLARE
    cname text;
BEGIN
    SELECT conname INTO cname
      FROM pg_constraint
     WHERE conrelid = 'task_change_drafts'::regclass
       AND contype = 'c'
       AND pg_get_constraintdef(oid) ILIKE '%status%'
       AND pg_get_constraintdef(oid) ILIKE '%applied%'
       AND pg_get_constraintdef(oid) NOT ILIKE '%voided%'
     LIMIT 1;
    IF cname IS NOT NULL THEN
        EXECUTE format('ALTER TABLE task_change_drafts DROP CONSTRAINT %I', cname);
        EXECUTE 'ALTER TABLE task_change_drafts ADD CONSTRAINT ck_task_change_drafts_status '
                || 'CHECK (status IN (''draft'', ''applied'', ''voided''))';
    END IF;
END $$;

-- ② 作废事实留痕：谁在什么时候作废了它、为什么。
--    status 表达「现在处于什么状态」，这三列表达「这一次作废是谁做的、为什么」。
--    历史行允许为 NULL（老草案本来就没被作废过），不回填、不伪造。
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS voided_at TIMESTAMPTZ;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS voided_by TEXT;
ALTER TABLE project_drafts ADD COLUMN IF NOT EXISTS void_reason TEXT;

ALTER TABLE task_change_drafts ADD COLUMN IF NOT EXISTS voided_at TIMESTAMPTZ;
ALTER TABLE task_change_drafts ADD COLUMN IF NOT EXISTS voided_by TEXT;
ALTER TABLE task_change_drafts ADD COLUMN IF NOT EXISTS void_reason TEXT;

-- P1-1 §28（2026-11-13 冻结）：已授权目标/人员/资源/结束日期的**重大变更**
-- 必须重新获得老板确认，独立审核不能替代。三列与草案的立项授权同构：
-- 独立于 payload（不污染内容哈希），版本绑定（改稿后旧确认自动失效）。
-- 历史在途变更三列均为 NULL：按「无重大变更维度」兼容，不把老单据卡死。
ALTER TABLE task_change_drafts ADD COLUMN IF NOT EXISTS major_reauthorized_by TEXT;
ALTER TABLE task_change_drafts ADD COLUMN IF NOT EXISTS major_reauthorized_at TIMESTAMPTZ;
ALTER TABLE task_change_drafts ADD COLUMN IF NOT EXISTS major_reauthorized_version INTEGER;
-- ③ 项目归档：**新增列**，不新建 status 列。
--    projects 本来就没有状态列；看板上的「进行中/已完成」是按任务数派生的标签，
--    把它当存储状态就等于把派生值固化成事实。归档用三列表达：
--    archived_at 是**唯一的归档判据**（非空＝已归档），
--    archived_by / archived_reason 记录「谁归档的、为什么」。
ALTER TABLE projects ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS archived_by TEXT;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS archived_reason TEXT;

-- §28 边界判定的**可信已批准版本**（总控 #6887892018 A）：项目发布所依据的草案。
-- 没有它，就只能拿「当前项目成员 / 已有权限 / 任一历史任务」猜边界，
-- 而总控明确禁止把这些当授权证明。历史项目此列为 NULL → 保守重授权，不回写。
ALTER TABLE projects ADD COLUMN IF NOT EXISTS source_draft_id TEXT;

-- ============================================================ v1.2.8 §10.17.1 C 组：原件登记
--
-- 两条**可空**增量列，历史行读出来就是 NULL：
--   · **不回填、不伪造**：老成果本来就没登记过原名与 MIME，
--     这里不回填一个「看起来像当时就登记过」的值；
--   · 读的时候可以按**文件签名**做**标注来源**的类型识别（`mime_source=signature`），
--     但那**不叫「原已登记」**，接口会如实说明来源。
-- 原件本身、哈希、提交、审核一律不动。
ALTER TABLE evidence_objects ADD COLUMN IF NOT EXISTS original_filename TEXT;
-- 2026-11-11：撤回与追加补充（Owner 批准）。
-- kind：question=提问本体；addition=针对某条提问的追加答复（原答复不覆盖）。
-- parent_question_id：追加答复指向它补充的那条提问。
ALTER TABLE task_questions ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'question';
ALTER TABLE task_questions ADD COLUMN IF NOT EXISTS parent_question_id TEXT;
-- 2026-11-11：撤回（Owner 批准）需要第三个状态 'withdrawn'。
-- 既有库上 CREATE TABLE IF NOT EXISTS 不会改约束，必须显式换掉。
DO $$
DECLARE cname TEXT;
BEGIN
  SELECT conname INTO cname FROM pg_constraint
   WHERE conrelid = 'task_questions'::regclass AND contype = 'c'
     AND conname LIKE 'task_questions_status_check%';
  IF cname IS NOT NULL THEN
    EXECUTE format('ALTER TABLE task_questions DROP CONSTRAINT %I', cname);
    EXECUTE 'ALTER TABLE task_questions ADD CONSTRAINT task_questions_status_check '
            'CHECK (status IN (''waiting'',''answered'',''withdrawn''))';
  END IF;
END $$;
ALTER TABLE evidence_objects ADD COLUMN IF NOT EXISTS mime_type TEXT;
"""


def _split_statements(sql: str) -> list[str]:
    """按分号切分语句，同时躲开两类假分号：

    1. 行注释里的分号（`--` 到行尾）；
    2. PL/pgSQL 函数体内的分号（`$$ ... $$` 之间）。

    单趟扫描即可：处于 dollar-quote 体内时不切分、也不剥注释。
    """
    statements: list[str] = []
    buf: list[str] = []
    in_dollar = False
    in_line_comment = False

    for line in sql.splitlines():
        i = 0
        while i < len(line):
            if in_line_comment:
                break
            if line.startswith("--", i) and not in_dollar:
                in_line_comment = True
                break
            if line.startswith("$$", i):
                in_dollar = not in_dollar
                buf.append("$$")
                i += 2
                continue
            ch = line[i]
            if ch == ";" and not in_dollar:
                statement = "".join(buf).strip()
                if statement:
                    statements.append(statement)
                buf = []
            else:
                buf.append(ch)
            i += 1
        in_line_comment = False
        buf.append("\n")

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


# ======================================================== 迁移执行机制（2026-11-27）
# 为什么要有这段：以前每次启动都把这 125 条语句全跑一遍。
# 后果有三：① 不知道哪台机器跑到哪一版；② 某条失败时后面的照样跑，
# 可能留下「一半新一半旧」的结构；③ 要搬数据（拆表、合字段）时没有可回退的版本点。
#
# 现在的规矩：
#   · 每个版本有编号、说明、语句列表；跑过的记进 schema_migrations，不再跑。
#   · 任一版本报错 → 整个启动失败，报出「哪个版本 + 什么错」，不继续往下跑。
#   · 新库与老库走同一条路：从「没跑过任何版本」开始一个个跑。
#   · 多进程同时启动用连接级 advisory lock 串行化，不会并发跑同一批迁移。

MIGRATION_LOCK_KEY = 0x63756265  # "cube"

# 基线版本：2026-11-27 之前的所有结构变更，已由旧的「全量重跑」实际建好。
# 它的语句就是 SCHEMA_SQL + MIGRATIONS_SQL 全量——对空库能把结构一次建齐，
# 对已有结构的库因为每条都带 IF NOT EXISTS 所以也是安全的空操作。
MIGRATION_BASELINE = "20261127-00-baseline"

# 之后的新版本按顺序加在这里。格式：(版本号, 说明, [语句, ...])
MIGRATION_STEPS: list[tuple[str, str, list[str]]] = [
    # 业务配置表。**为什么必须在这里**：这张表原先只靠一次性脚本建在现役库上，
    # 代码里没有建表语句——换台机器部署或重建库时它不会出现，
    # ensure_seed 会失败，全站静默退回兜底默认值，「数据驱动」换个环境就断。
    ("20261127-01-app-settings", "业务配置表 app_settings（键值对 + 品牌项标记）",
     [
         """
         CREATE TABLE IF NOT EXISTS app_settings (
             setting_key   TEXT PRIMARY KEY,
             setting_value TEXT NOT NULL,
             value_type    TEXT NOT NULL DEFAULT 'string',
             description   TEXT NOT NULL DEFAULT '',
             is_brand      BOOLEAN NOT NULL DEFAULT FALSE,
             updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
             updated_by    TEXT
         )
         """,
         "CREATE INDEX IF NOT EXISTS ix_app_settings_brand ON app_settings (is_brand)",
     ]),
    # 域名 → 企业映射（2026-11-27）。**为什么单独一张表**：
    # 「哪个域名属于哪家企业」是部署级事实，不是业务数据；
    # selfreg_applications.host 只覆盖「通过自注册建的」企业，
    # 手工建的企业查不到，所以需要这张正式登记表。
    ("20261127-02-org-domains", "域名与企业映射表 organization_domains",
     [
         """
         CREATE TABLE IF NOT EXISTS organization_domains (
             host            TEXT PRIMARY KEY,
             organization_id TEXT NOT NULL REFERENCES organizations(organization_id),
             is_primary      BOOLEAN NOT NULL DEFAULT FALSE,
             notes           TEXT,
             created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         "CREATE INDEX IF NOT EXISTS ix_org_domains_org ON organization_domains (organization_id)",
     ]),
    # app_settings 加企业隔离（2026-11-27）。
    # 背景：系统是一库多企业，organization_id 是真隔离字段。
    # 原 app_settings 没有这个字段 → A 企业改品牌名，B 企业跟着变。
    # 这里用 IF NOT EXISTS 保证现役（已手工改过）重跑无副作用。
    ("20261127-03-app-settings-tenant", "配置表加企业隔离字段 organization_id",
     [
         "ALTER TABLE app_settings ADD COLUMN IF NOT EXISTS organization_id TEXT",
         # 回填：存量配置归到最早建的那个企业（现役是 org-owner）
         """
         UPDATE app_settings SET organization_id = (
             SELECT organization_id FROM organizations ORDER BY created_at LIMIT 1
         ) WHERE organization_id IS NULL
         """,
         # 有值之后才能设 NOT NULL
         """
         DO $$
         BEGIN
             IF NOT EXISTS (
                 SELECT 1 FROM information_schema.columns
                 WHERE table_schema='public' AND table_name='app_settings'
                   AND column_name='organization_id' AND is_nullable='NO'
             ) THEN
                 ALTER TABLE app_settings ALTER COLUMN organization_id SET NOT NULL;
             END IF;
         END $$
         """,
         # 主键从 (setting_key) 换成 (organization_id, setting_key)
         """
         DO $$
         BEGIN
             IF EXISTS (
                 SELECT 1 FROM information_schema.table_constraints
                 WHERE table_name='app_settings' AND constraint_name='app_settings_pkey'
                   AND constraint_type='PRIMARY KEY'
             ) AND (
                 SELECT count(*) FROM information_schema.key_column_usage
                 WHERE table_name='app_settings' AND constraint_name='app_settings_pkey'
             ) = 1 THEN
                 ALTER TABLE app_settings DROP CONSTRAINT app_settings_pkey;
                 ALTER TABLE app_settings ADD CONSTRAINT app_settings_pkey
                     PRIMARY KEY (organization_id, setting_key);
             END IF;
         END $$
         """,
         """
         DO $$
         BEGIN
             IF NOT EXISTS (
                 SELECT 1 FROM information_schema.table_constraints
                 WHERE constraint_name='app_settings_organization_id_fkey'
             ) THEN
                 ALTER TABLE app_settings ADD CONSTRAINT app_settings_organization_id_fkey
                     FOREIGN KEY (organization_id) REFERENCES organizations(organization_id);
             END IF;
         END $$
         """,
         "CREATE INDEX IF NOT EXISTS ix_app_settings_org ON app_settings (organization_id)",
         "CREATE INDEX IF NOT EXISTS ix_app_settings_org_brand ON app_settings (organization_id, is_brand)",
     ]),
    # 能力件库（2026-11-27 补进迁移）。
    # **这说明的问题**：上一张卡（工位能力体系）是用一次性脚本在现役库建的表，
    # 代码里没有 DDL。空库跑 init_schema 时暴露出来这两张表不存在。
    # 教训与 20261127-01 完全一样：手工建的表必须在迁移里也有一份。
    ("20261127-04-capabilities", "能力件库与工位挂载关系表",
     [
         """
         CREATE TABLE IF NOT EXISTS capabilities (
             capability_id   TEXT PRIMARY KEY,
             organization_id TEXT NOT NULL REFERENCES organizations(organization_id),
             capability_type TEXT NOT NULL,
             title           TEXT NOT NULL,
             body            TEXT NOT NULL,
             version         INTEGER NOT NULL DEFAULT 1,
             active          BOOLEAN NOT NULL DEFAULT TRUE,
             notes           TEXT,
             created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
             updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         "CREATE INDEX IF NOT EXISTS ix_capabilities_org_type ON capabilities (organization_id, capability_type)",
         "CREATE INDEX IF NOT EXISTS ix_capabilities_active ON capabilities (active)",
         """
         CREATE TABLE IF NOT EXISTS workstation_capabilities (
             workstation_id TEXT NOT NULL REFERENCES workstations(workstation_id),
             capability_id  TEXT NOT NULL REFERENCES capabilities(capability_id),
             position       NUMERIC(12,3) NOT NULL DEFAULT 0,
             created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
             PRIMARY KEY (workstation_id, capability_id)
         )
         """,
         "CREATE INDEX IF NOT EXISTS ix_wscap_ws ON workstation_capabilities (workstation_id, position)",
         "CREATE INDEX IF NOT EXISTS ix_fk_wscap_capability ON workstation_capabilities (capability_id)",
     ]),
    # 提问撤回必须写原因（2026-11-27）。
    # 为什么加：一条 withdrawn 的提问，事后分不清是「问题问错了作废」
    # 还是「没人理所以撤掉」——两者含义完全不同，对复盘是两回事。
    # **只加这一列**：撤回人与时间在 audit_events 里已有，重复存会出现两个事实源。
    # 老数据（11 条已撤回）为 NULL，不回填——那 11 条当时确实没要求写原因，
    # 编一个进去等于伪造记录。
    ("20261127-05-question-withdraw-reason", "提问撤回加必填原因字段",
     [
         "ALTER TABLE task_questions ADD COLUMN IF NOT EXISTS withdraw_reason TEXT",
     ]),
    # 模型消耗记录（2026-11-27）。
    # 设计取舍：
    #   · **只记不限** —— 任何写入都不做阈值判断、不拦截、不报警。
    #     字段留好，将来加限额不用改表。
    #   · **缺字段允许** —— AI 工具可能拿不到 token 数，但至少要能记下
    #     「谁、什么时候、哪次触发」。所以只有 record_id / organization_id /
    #     actor_id / source / recorded_at 是 NOT NULL，其余全可空。
    #   · **不写 audit_events** —— 消耗记录本身就是数据；
    #     它是高频写入，写审计会把审计表淹没。
    ("20261127-06-model-usage", "模型消耗记录表（只记不限）",
     [
         """
         CREATE TABLE IF NOT EXISTS model_usage_records (
             record_id        TEXT PRIMARY KEY,
             organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),
             actor_id         TEXT NOT NULL REFERENCES actors(actor_id),
             credential_id    TEXT,
             task_id          TEXT,
             source           TEXT NOT NULL DEFAULT 'manual',
             model_name       TEXT,
             input_tokens     BIGINT,
             output_tokens    BIGINT,
             total_tokens     BIGINT,
             cost_amount      NUMERIC(16,6),
             cost_currency    TEXT DEFAULT 'CNY',
             note             TEXT,
             recorded_at      TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         "CREATE INDEX IF NOT EXISTS ix_usage_org_time ON model_usage_records (organization_id, recorded_at DESC)",
         "CREATE INDEX IF NOT EXISTS ix_usage_actor_time ON model_usage_records (actor_id, recorded_at DESC)",
         "CREATE INDEX IF NOT EXISTS ix_usage_task ON model_usage_records (task_id)",
         "CREATE INDEX IF NOT EXISTS ix_usage_source ON model_usage_records (source)",
     ]),
    # 20261128-01-avatar：个人头像（Owner 2026-11-27 定的口径：只有本人能改自己的）。
    #
    # ★ 为什么只加**一个引用字段**，不建新表：
    #   头像是「一张受控存下来的图片」——落盘、类型判定、哈希、路径边界、
    #   企业隔离全部复用现成的 evidence_objects + 证据根目录。
    #   ⇒ 这里只存「这个人的头像是哪份原件」的引用，**不重复实现上传通道**。
    #
    # ★ 为什么允许为空（NULL）：
    #   没上传头像的人走**首字 + 固定色号**的回落方案（11-27 已上线的临时方案）。
    #   ⇒ 存量行不需要回填，迁移后立即可用。
    ("20261128-01-avatar", "个人头像引用字段（复用 evidence_objects，不新建上传通道）",
     [
         "ALTER TABLE actors ADD COLUMN IF NOT EXISTS avatar_evidence_id TEXT",
         # 刻意**不加外键约束**：evidence_objects 可能被归档清理（原件保留期），
         # 那时头像引用要能指向「已不在库里但文件还在」的证据。
         # ⇒ 读头像时先查 evidence_objects，查不到就当「没有头像」回落首字+色号。
     ]),
    # 成果 → 知识引用（2026-11-29）。
    # **为什么单独一张表、为什么不是任务上的字段**：
    #   「用了哪条知识」是对**某一份具体交付**的说明，不是对整个任务的说明。
    #   同一任务返工三次、交三版，每版用了什么可以不同；挂在任务上就只能记一份，
    #   第二版一改就把第一版的记录覆盖掉，历史立刻失真。
    # **为什么存 content_hash**：knowledge_versions 表**没有**不可变触发器
    #   （只有 submissions / reviews / audit_events 有）。也就是说，直接改库可以
    #   把某一版的正文改掉、版本号却不变，事后看不出来。记下引用那一刻的指纹，
    #   就是把这道缺口补在最省事的地方：对不上就说明这一版被动过。
    # **正文不抄**：正文在 knowledge_versions 里，抄一份就是两个事实源。
    # **只增不改**：与 submissions 同一口径，引用是历史事实，不允许改也不允许删。
    ("20261129-01-submission-knowledge-refs",
     "成果引用知识（哪次交付用了哪条知识的哪一版 + 当时指纹）",
     [
         """
         CREATE TABLE IF NOT EXISTS submission_knowledge_refs (
             ref_id            TEXT PRIMARY KEY,
             organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
             submission_id     TEXT NOT NULL REFERENCES submissions(submission_id),
             task_id           TEXT NOT NULL REFERENCES tasks(task_id),
             item_id           TEXT NOT NULL REFERENCES knowledge_items(item_id),
             version_id        TEXT NOT NULL REFERENCES knowledge_versions(version_id),
             version_no        INTEGER NOT NULL,
             content_hash      TEXT NOT NULL,
             created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         # 同一成果不重复引用同一个版本（重复提交同一份引用不产生第二行）。
         "CREATE UNIQUE INDEX IF NOT EXISTS ux_sub_kref_once "
         "ON submission_knowledge_refs (submission_id, version_id)",
         # 反向视图要用：哪条知识被哪些任务用过。没有这个索引，反向查询会全表扫。
         "CREATE INDEX IF NOT EXISTS ix_sub_kref_item "
         "ON submission_knowledge_refs (item_id, created_at DESC)",
         "CREATE INDEX IF NOT EXISTS ix_sub_kref_sub "
         "ON submission_knowledge_refs (submission_id)",
         # 引用是历史事实：只许 INSERT，UPDATE/DELETE 由数据库直接拒绝。
         # 不靠应用层自觉（与 submissions/reviews/audit_events 同一做法）。
         "DROP TRIGGER IF EXISTS trg_submission_knowledge_refs_immutable "
         "ON submission_knowledge_refs",
         "CREATE TRIGGER trg_submission_knowledge_refs_immutable "
         "BEFORE UPDATE OR DELETE ON submission_knowledge_refs "
         "FOR EACH ROW EXECUTE FUNCTION cube_block_mutation()",
     ]),
    # 2026-11-29 项目日志（项目级时间线）。
    # **为什么必须新增这张表**（实测缺口）：
    #   现在只有「按任务纵向」的进展（task_progress_notes）和「谁点了什么按钮」的审计
    #   （audit_events）。项目这一层没有一条按时间排的流水，接手的 AI 只能把几十条
    #   任务挨个点开自己拼；而「为什么换方向、为什么卡住」根本不在任何表里。
    # **为什么不能靠拼现有数据**：拼得出来的只有「开始了/完成了」，
    #   拼不出原因；而原因恰好是接手的人最需要的东西。
    # **与审计的分工**：审计记「谁对系统做了什么动作」（机器事实，不可改）；
    #   日志记「这件事的经过与下一步」（人和系统都写，只增不改）。
    # **只增不改**：与 submissions / reviews / audit_events 同一口径，
    #   由数据库触发器强制，不靠应用层自觉。
    ("20261129-02-project-logs",
     "项目日志：项目级时间线（系统自动记状态与交付，人写决定/阻塞/风险/下一步）",
     [
         """
         CREATE TABLE IF NOT EXISTS project_logs (
             log_id           TEXT PRIMARY KEY,
             organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),
             project_id       TEXT NOT NULL REFERENCES projects(project_id),
             task_id          TEXT REFERENCES tasks(task_id),
             actor_id         TEXT NOT NULL REFERENCES actors(actor_id),
             kind             TEXT NOT NULL CHECK (kind IN (
                                  'status', 'delivery', 'review',
                                  'decision', 'blocker', 'risk', 'next')),
             body             TEXT NOT NULL,
             next_step        TEXT,
             by_system        BOOLEAN NOT NULL DEFAULT FALSE,
             created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         # 读的时候永远是「某个项目 + 按时间倒序最近 N 条」，这个索引就是给它的。
         "CREATE INDEX IF NOT EXISTS ix_project_logs_project "
         "ON project_logs (project_id, created_at DESC)",
         "CREATE INDEX IF NOT EXISTS ix_project_logs_task "
         "ON project_logs (task_id, created_at DESC)",
         "DROP TRIGGER IF EXISTS trg_project_logs_immutable ON project_logs",
         "CREATE TRIGGER trg_project_logs_immutable "
         "BEFORE UPDATE OR DELETE ON project_logs "
         "FOR EACH ROW EXECUTE FUNCTION cube_block_mutation()",
     ]),
    # 2026-11-29 知识升级（项目库 → 公司库）。
    # **为什么只需要这一列**：升级必须能回答两件事 ——
    #   ① 这条是从哪个项目的哪一条升上来的（查得到来源，也能反查）；
    #   ② 同一版不许升两次（唯一约束，靠数据库挡，不靠应用层自觉）。
    # **刻意不存的东西**（2026-11-29 砍掉，原来是过度设计）：
    #   · 内容指纹 source_content_hash —— 来源说明里已经写了「第 N 版」，
    #     而且全仓没有任何代码读它，存了就是让人误以为「有地方会比对」；
    #   · 「只增不改」触发器 —— 这张表只是防重复的索引，不是审计；
    #   · 两个用不上的索引 —— 现在没有任何查询按 target_item_id 或按项目列表。
    #     真需要的时候用一条迁移补上，成本一样。
    ("20261129-03-knowledge-promotions",
     "知识升级：项目库条目提请升到公司库（记来源项目与原条目，防重复升级）",
     [
         """
         CREATE TABLE IF NOT EXISTS knowledge_promotions (
             promotion_id      TEXT PRIMARY KEY,
             organization_id   TEXT NOT NULL REFERENCES organizations(organization_id),
             project_id        TEXT NOT NULL REFERENCES projects(project_id),
             source_item_id    TEXT NOT NULL REFERENCES knowledge_items(item_id),
             source_version_id TEXT NOT NULL REFERENCES knowledge_versions(version_id),
             target_item_id    TEXT NOT NULL REFERENCES knowledge_items(item_id),
             requested_by      TEXT NOT NULL REFERENCES actors(actor_id),
             created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         # 同一个源版本只升一次：重复点不产生第二条（幂等靠数据库，不靠应用层）。
         "CREATE UNIQUE INDEX IF NOT EXISTS ux_kpromo_once "
         "ON knowledge_promotions (source_version_id)",
     ]),
    # 2026-11-29 收口：上一版建表时多存了几列没用上的东西，这里清掉。
    # 为什么必须单独一步、不能改上一版：那一步在现役库上**已经跑过**，
    # 改它不会重跑，只会让「新库」和「老库」结构不一样 —— 那比多几列更糟。
    # 删的这三样都确认过：表里 0 行、全仓没有任何代码读它们。
    ("20261129-04-kpromo-slim",
     "知识升级表瘦身：删掉没人读的指纹列、审计触发器与两个多余索引",
     [
         "DROP TRIGGER IF EXISTS trg_knowledge_promotions_immutable ON knowledge_promotions",
         "DROP INDEX IF EXISTS ix_kpromo_target",
         "DROP INDEX IF EXISTS ix_kpromo_project",
         "ALTER TABLE knowledge_promotions DROP COLUMN IF EXISTS source_content_hash",
         "ALTER TABLE knowledge_promotions DROP COLUMN IF EXISTS source_version_no",
         "ALTER TABLE knowledge_promotions DROP COLUMN IF EXISTS target_version_id",
         "ALTER TABLE knowledge_promotions DROP COLUMN IF EXISTS note",
     ]),
    # 2026-11-30：知识条目加「类别」维度（决策 / 知识 / 能力 / 模板）。
    # 为什么加：知识库里四类东西混在一起 —— 「定了什么」（决策）、「是什么」（知识）、
    # 「怎么做」（能力）、「拿什么套」（模板）。不分类，检索只能靠关键词碰运气，
    # 读的人也不知道手里这条能不能照着做、能不能直接套。
    #
    # ★ 类别写在**条目**上，不随版本改：同一条提新版时类别不变，
    #   项目库升公司库时类别也不变 —— 类别是「这条东西是什么」，不是「这一版写了什么」。
    #
    # 顺序不能反：**先加可空列 → 回填存量 → 再收紧 NOT NULL/DEFAULT/CHECK → 最后建索引**。
    #   反过来（先设 NOT NULL 再回填）在存量库上会直接失败。
    #   回填规则已用现役库数据验过（150 条 → 决策 12 / 能力 8 / 知识 130）。
    ("20261130-01-knowledge-kind",
     "知识条目加类别维度 kind（decision/knowledge/capability/template，条目级、不随版本改）",
     [
         # ① 先加可空列
         "ALTER TABLE knowledge_items ADD COLUMN IF NOT EXISTS kind TEXT",
         # ② 回填存量：先剥标题前缀，再按关键词归类；其余（含没命中）一律归「知识」
         r"""
         UPDATE knowledge_items
         SET kind = CASE
             WHEN regexp_replace(title, '^\s*(产品资料中心|产品介绍与使用指南)\s*·\s*', '')
                  ~ '(原则|工作规则|正式事实源|定位与工作方式|最终架构|机制$|方向$)'
                 THEN 'decision'
             WHEN regexp_replace(title, '^\s*(产品资料中心|产品介绍与使用指南)\s*·\s*', '')
                  ~ '(方法|做法|范式|怎么判断|怎么用|六步|三步|步骤)'
                 THEN 'capability'
             ELSE 'knowledge'
         END
         WHERE kind IS NULL
         """,
         # ③ 回填完了才收紧约束
         "ALTER TABLE knowledge_items ALTER COLUMN kind SET DEFAULT 'knowledge'",
         "ALTER TABLE knowledge_items ALTER COLUMN kind SET NOT NULL",
         """
         DO $$
         BEGIN
             IF NOT EXISTS (
                 SELECT 1 FROM information_schema.table_constraints
                 WHERE constraint_name = 'ck_knowledge_items_kind'
                   AND table_name = 'knowledge_items'
             ) THEN
                 ALTER TABLE knowledge_items ADD CONSTRAINT ck_knowledge_items_kind
                     CHECK (kind IN ('decision', 'knowledge', 'capability', 'template'));
             END IF;
         END $$
         """,
         # ④ 按空间 + 类别过滤检索要用
         "CREATE INDEX IF NOT EXISTS ix_knowledge_items_space_kind "
         "ON knowledge_items (space_id, kind)",
     ]),
    # ── 任务三个时间字段（Owner 2026-12-01 定）────────────────────────────
    # 目的：让每条任务都能回答「什么时候开工、答应什么时候做完、实际什么时候做完」，
    # 从而判断进度有没有失控、有没有超期。
    #
    # ★ 三个字段都落在 tasks 上，不从别的表 join 出来。
    #   Owner 明确要求「不是只加一列」——他要的是任务本身带完整三个时间。
    #
    # ★ 三列都可空，这不是偷懒：
    #   · started_at 只有领取后才会有值（还没人领的任务就是空，这是事实不是缺失）；
    #   · actual_end_at 只有审核通过后才有值（在做、待审的任务为空）；
    #   · planned_end_date 对**新任务**必填，但那个「必填」由业务门禁保证
    #     （做计划发布、增补任务应用两处），不是数据库 NOT NULL。
    #     若在这里加 NOT NULL，存量任务迁移会直接失败——所以列可空、门禁在业务层。
    ("20261201-01-task-time-fields",
     "任务加三个时间字段：started_at / planned_end_date / actual_end_at",
     [
         "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ",
         "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS planned_end_date DATE",
         "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS actual_end_at TIMESTAMPTZ",
         # 超期扫描要按「未完成 且 已过预计结束」查，走这条索引。
         "CREATE INDEX IF NOT EXISTS ix_tasks_planned_end "
         "ON tasks (organization_id, planned_end_date) "
         "WHERE planned_end_date IS NOT NULL",
     ]),
    # ============================================================ v1.3.0 模板机制第一步
    #
    # 建模板与使用记录两张表、能力表加两个键、把死表 knowledge_links 升级成通用关系表。
    # 本步**不做任何业务逻辑**：不写入库流程、不写套用，只让「模板」这个对象在库里存在。
    ("20261202-01-template-tables",
     "模板表 + 使用记录表 + 能力稳定键 + 通用关系表升级",
     [
         # ── ① 模板表 ──
         # ext_version 为什么用 NOT NULL DEFAULT '' 而不是允许 NULL：
         # PG 唯一索引默认 NULLS DISTINCT，两行 NULL 不算重复；
         # 公司自建模板的外部版本为空，用 NULL 会让「同一版重复入库」拦不住。
         """
         CREATE TABLE IF NOT EXISTS project_templates (
             template_id      TEXT PRIMARY KEY,
             organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),
             platform_code    TEXT,
             stable_key       TEXT NOT NULL,
             title            TEXT NOT NULL,
             scenario         TEXT NOT NULL,
             deliverable_kind TEXT CHECK (deliverable_kind IN
                                        ('code', 'doc', 'video', 'design', 'other')),
             scale_hint       TEXT CHECK (scale_hint IN ('days', 'weeks', 'months')),
             structure        JSONB NOT NULL DEFAULT '{}'::jsonb,
             ext_version      TEXT NOT NULL DEFAULT '',
             int_revision     INTEGER NOT NULL DEFAULT 0,
             version_seq      INTEGER NOT NULL DEFAULT 0,
             status           TEXT NOT NULL DEFAULT 'candidate'
                              CHECK (status IN ('candidate', 'confirmed', 'disabled')),
             created_by       TEXT NOT NULL REFERENCES actors(actor_id),
             confirmed_by     TEXT REFERENCES actors(actor_id),
             created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
             updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         "CREATE UNIQUE INDEX IF NOT EXISTS ux_templates_version "
         "ON project_templates (organization_id, stable_key, ext_version, int_revision)",
         "CREATE INDEX IF NOT EXISTS ix_templates_org_status "
         "ON project_templates (organization_id, status)",
         "CREATE INDEX IF NOT EXISTS ix_templates_org_kind "
         "ON project_templates (organization_id, deliverable_kind)",
         # ── ② 使用记录表（只增）──
         """
         CREATE TABLE IF NOT EXISTS project_template_usage (
             usage_id         TEXT PRIMARY KEY,
             organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),
             project_id       TEXT NOT NULL REFERENCES projects(project_id),
             template_id      TEXT NOT NULL REFERENCES project_templates(template_id),
             ext_version      TEXT NOT NULL DEFAULT '',
             int_revision     INTEGER NOT NULL DEFAULT 0,
             template_title   TEXT NOT NULL,
             selected_by      TEXT NOT NULL REFERENCES actors(actor_id),
             selected_at      TIMESTAMPTZ NOT NULL DEFAULT now()
         )
         """,
         # 只增不靠应用层自觉：照 submission_knowledge_refs 的现成做法加触发器。
         "DROP TRIGGER IF EXISTS trg_project_template_usage_immutable "
         "ON project_template_usage",
         "CREATE TRIGGER trg_project_template_usage_immutable "
         "BEFORE UPDATE OR DELETE ON project_template_usage "
         "FOR EACH ROW EXECUTE FUNCTION cube_block_mutation()",
         "CREATE INDEX IF NOT EXISTS ix_ptu_project "
         "ON project_template_usage (project_id)",
         "CREATE INDEX IF NOT EXISTS ix_ptu_template "
         "ON project_template_usage (template_id)",
         # ── ③ 能力加两个键 ──
         # 现有能力编号是按「企业 + 标题」派生的，跨企业完全不同，
         # 所以跨企业引用必须靠 stable_key，平台升级对齐靠 platform_code。
         "ALTER TABLE capabilities ADD COLUMN IF NOT EXISTS platform_code TEXT",
         "ALTER TABLE capabilities ADD COLUMN IF NOT EXISTS stable_key TEXT",
         # ── ④ 死表升级为通用关系表 ──
         # 原表两端被 REFERENCES knowledge_items 限死，只能连知识；
         # 升级要真的去掉外键（老库上外键存在，只改建表语句不生效）。
         "ALTER TABLE knowledge_links DROP CONSTRAINT IF EXISTS knowledge_links_from_item_id_fkey",
         "ALTER TABLE knowledge_links DROP CONSTRAINT IF EXISTS knowledge_links_to_item_id_fkey",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS organization_id TEXT",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS from_type TEXT",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS to_type TEXT",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS from_id TEXT",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS to_id TEXT",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS created_by TEXT",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ",
         "ALTER TABLE knowledge_links ADD COLUMN IF NOT EXISTS revoked_by TEXT",
         # 四列放开 NOT NULL：原表是「只连知识」的专用形态，四列都必填。
         # 升级成通用关系表后，from_item_id/to_item_id 不再必填（改用 from_id/to_id），
         # 不放开的话**新用法根本写不进去** —— 实测老库上插一条
         # (template, references, capability) 直接被 not-null 拦掉。
         # 类型与关系名白名单：写别的一律被数据库拒，不靠应用层记得检查。
         "ALTER TABLE knowledge_links DROP CONSTRAINT IF EXISTS ck_links_from_type",
         "ALTER TABLE knowledge_links ADD CONSTRAINT ck_links_from_type "
         "CHECK (from_type IS NULL OR from_type IN "
         "('knowledge_item', 'capability', 'template', 'task', 'project', 'workstation'))",
         "ALTER TABLE knowledge_links DROP CONSTRAINT IF EXISTS ck_links_to_type",
         "ALTER TABLE knowledge_links ADD CONSTRAINT ck_links_to_type "
         "CHECK (to_type IS NULL OR to_type IN "
         "('knowledge_item', 'capability', 'template', 'task', 'project', 'workstation'))",
         "ALTER TABLE knowledge_links DROP CONSTRAINT IF EXISTS ck_links_relation",
         "ALTER TABLE knowledge_links ADD CONSTRAINT ck_links_relation "
         "CHECK (relation IN ('references', 'derived_from', 'supersedes', 'blocks', 'uses') "
         "OR relation IS NULL)",
         # 防重复边：撤销过的不再占用唯一性。
         "CREATE UNIQUE INDEX IF NOT EXISTS ux_links_edge "
         "ON knowledge_links (organization_id, from_type, from_id, relation, to_type, to_id) "
         "WHERE revoked_at IS NULL AND from_id IS NOT NULL AND to_id IS NOT NULL",
         "CREATE INDEX IF NOT EXISTS ix_links_from "
         "ON knowledge_links (from_type, from_id) WHERE revoked_at IS NULL",
         "CREATE INDEX IF NOT EXISTS ix_links_to "
         "ON knowledge_links (to_type, to_id) WHERE revoked_at IS NULL",
     ]),
    # 放开通用关系表的四个旧列（单独一步，幂等）。
    # 为什么单独一步：上面那步若已在某个库跑过，再改它的语句不会重跑；
    # 新开的这一步在所有库都会执行一次，把漏掉的 NOT NULL 补上。
    ("20261202-02-links-relax-null",
     "通用关系表：放开 from_item_id / to_item_id / relation 的 NOT NULL",
     [
         "ALTER TABLE knowledge_links ALTER COLUMN from_item_id DROP NOT NULL",
         "ALTER TABLE knowledge_links ALTER COLUMN to_item_id DROP NOT NULL",
         "ALTER TABLE knowledge_links ALTER COLUMN relation DROP NOT NULL",
     ]),
    # 通用关系表形态约束（2026-12-02 补，独立一步）。
    #
    # 为什么单独一步：上面 20261202-01 若已在某个库跑过，改它的语句不会重跑。
    #
    # 为什么需要这条约束：ux_links_edge 首列是 organization_id，from_type/relation/to_type 也都可空。
    # PG 唯一索引默认 NULLS DISTINCT —— 任一列为 NULL，两条完全相同的边互不视为重复，
    # 第二条静默入库、不报错。这跟 ext_version 那个坑同源，区别是 '' 是合法业务值，
    # 而「企业归属为空」不是合法值，不该让它悄悄通过。
    #
    # 老行（from_item_id 非空）零改动保留；新行必须六列齐全，漏填当场被拒。
    ("20261202-03-links-shape",
     "通用关系表：补形态约束，防止企业归属为空让防重索引失效",
     [
         "ALTER TABLE knowledge_links DROP CONSTRAINT IF EXISTS ck_links_new_shape",
         # 整条写成一个字符串：拆成多个字符串时 Python 会隐式拼接，
         # 但漏了逗号就变成 "…to_id IS NOT NULL" 后面什么都没有，SQL 语法错误。
         "ALTER TABLE knowledge_links ADD CONSTRAINT ck_links_new_shape CHECK ("
         "from_item_id IS NOT NULL OR (organization_id IS NOT NULL "
         "AND from_type IS NOT NULL AND from_id IS NOT NULL "
         "AND relation IS NOT NULL AND to_type IS NOT NULL AND to_id IS NOT NULL))",
     ]),
    # ── 2026-12-03：同一个模板只能有一个在用版本 ────────────────────────
    #
    # 为什么要有（Owner 提出「同一个模板有一个版本就好了」）：
    # 模板按 (组织, stable_key, 外部版本, 内部改版) 存成多行，一个模板改几版就有几行。
    # 而「确认」原来是单行动作：确认 v3 不会动 v2 —— 于是理论上能出现
    # 同一个 stable_key 两条 confirmed。那意味着 AI 起草时**看到两条同名模板**，
    # 挑一条套，另一条的改进永远用不上，还查不出为什么。
    #
    # 现在用**部分唯一索引**由数据库强制，不靠应用层自觉（照
    # ux_knowledge_single_confirmed 的现成做法）。应用层在确认时先把同键的旧版停用，
    # 索引作为最后一道兜底：真漏了，写入直接失败，而不是静默出现两条在用。
    ("20261203-01-template-single-confirmed",
     "同一个模板（stable_key）只允许一个在用版本",
     [
         # 先给现存数据归位：同一个 stable_key 若有多个 confirmed，
         # 只留 version_seq 最大的那条在用，其余转 disabled 并留痕。
         # **不删任何行**：停用留存才能回答「当初某某项目套的是哪一版」。
         "UPDATE project_templates t SET status = 'disabled', updated_at = now() "
         "WHERE t.status = 'confirmed' AND EXISTS ("
         "  SELECT 1 FROM project_templates t2 "
         "   WHERE t2.organization_id = t.organization_id "
         "     AND t2.stable_key = t.stable_key "
         "     AND t2.status = 'confirmed' "
         "     AND t2.version_seq > t.version_seq)",
         "CREATE UNIQUE INDEX IF NOT EXISTS ux_templates_single_confirmed "
         "ON project_templates (organization_id, stable_key) "
         "WHERE status = 'confirmed'",
     ]),
    # 例：( "20261127-07-xxx", "说明", ["ALTER TABLE ..."] ),
    ("20261203-02-capability-knowledge-source", "能力件可引用唯一的知识正文",
     ["ALTER TABLE capabilities ADD COLUMN IF NOT EXISTS knowledge_item_id TEXT "
      "REFERENCES knowledge_items(item_id)"]),
    ("20261203-03-task-capability-lookup", "按任务快速查询能力依据审计",
     ["CREATE INDEX IF NOT EXISTS ix_audit_task_capability "
      "ON audit_events (organization_id, target_id) WHERE action='bind_task_capabilities'"]),
    # ── 周期工作（2026-12-03，COMMUNITY-EXAMPLE）──────────────────
    # 为什么是一张新表而不是往 tasks 加字段：
    #   周期定义属于「一组重复工作的规则」，不是某一条任务的属性。
    #   一条规则会生成很多轮任务，把规则写在任务上就得每轮复制一遍，
    #   改一次规则要改历史上所有轮次——那是错的。
    #   任务表保持原语义，周期只是「谁在什么时间生成它」的上游。
    ("20261203-04-periodic-work",
     "周期工作定义与轮次账本（到点自动生成下一轮任务组）",
     [
         "CREATE TABLE IF NOT EXISTS periodic_works ("
         "  work_id          TEXT PRIMARY KEY,"
         "  organization_id  TEXT NOT NULL REFERENCES organizations(organization_id),"
         "  project_id       TEXT NOT NULL REFERENCES projects(project_id),"
         "  milestone_id     TEXT NOT NULL REFERENCES milestones(milestone_id),"
         # 稳定键：同项目内唯一。改了名字不影响，键不变就不会长出新规则。
         "  stable_key       TEXT NOT NULL,"
         "  name             TEXT NOT NULL,"
         # 周期规则：{"kind":"interval","minutes":N} 或
         # {"kind":"daily","time":"09:00","tz":"Asia/Shanghai"} /
         # {"kind":"weekly","time":"09:00","tz":"...","weekdays":[1,3,5]}
         "  rule             JSONB NOT NULL,"
         "  first_slot_at    TIMESTAMPTZ NOT NULL,"
         # 每轮任务组的合同模板：一组任务，组内可用 deps 互指
         "  spec             JSONB NOT NULL,"
         # 每轮完成时限（小时）：超了不影响下一轮生成，仅供状态显示
         "  round_due_hours  INTEGER,"
         # 结束条件：NULL=长期有效；ends_at 到期后不再生成
         "  ends_at          TIMESTAMPTZ,"
         # active / paused / stopped —— 三态互斥，见 periodic.py 的口径说明
         "  state            TEXT NOT NULL DEFAULT 'active'"
         "                   CHECK (state IN ('active','paused','stopped')),"
         # 游标：最后一个已处理的逻辑时间槽。按槽推进，不按完成时间漂移。
         "  cursor_slot      TIMESTAMPTZ,"
         "  created_by       TEXT NOT NULL REFERENCES actors(actor_id),"
         "  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),"
         "  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()"
         ")",
         "CREATE UNIQUE INDEX IF NOT EXISTS ux_periodic_work_key "
         "ON periodic_works (project_id, stable_key)",
         # 轮次账本。**唯一约束是去重的唯一实现**：
         #   同一条规则同一个逻辑时间槽只能有一轮，靠数据库挡并发与重试，
         #   不靠应用层「先查再插」（那在并发下必然漏）。
         "CREATE TABLE IF NOT EXISTS periodic_rounds ("
         "  round_id         TEXT PRIMARY KEY,"
         "  work_id          TEXT NOT NULL REFERENCES periodic_works(work_id),"
         "  round_no         INTEGER NOT NULL,"
         "  slot_at          TIMESTAMPTZ NOT NULL,"
         "  status           TEXT NOT NULL DEFAULT 'generated'"
         "                   CHECK (status IN ('generated','closed')),"
         # 本轮实际生成了哪几条任务（按 spec 里的 client_ref 对应）
         "  task_ids         JSONB NOT NULL DEFAULT '[]'::jsonb,"
         # 延后/跳过的原因。空表示正常生成。
         "  note             TEXT,"
         "  generated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),"
         "  generated_by     TEXT REFERENCES actors(actor_id),"
         "  UNIQUE (work_id, slot_at)"
         ")",
         "CREATE INDEX IF NOT EXISTS ix_periodic_rounds_work "
         "ON periodic_rounds (work_id, slot_at DESC)",
     ]),
    # ── 系统调度员（2026-12-03，COMMUNITY-EXAMPLE）──────────────────
    # 老实例升级补建内置调度身份。新实例走 setup.ensure_system_scheduler，
    # 但老实例不会重跑初始化，所以迁移里补一次。
    #
    # 幂等靠 ON CONFLICT DO NOTHING：重复迁移不产生第二条，
    # 也不覆盖企业做过的调整（改名、停用）。
    #
    # actor_id 按组织派生（sys-scheduler-<org_id>），因为 actor_id 是全局主键而
    # organization_id 是 NOT NULL —— 固定一个 id 在多企业模式下会主键冲突。
    ("20261203-05-system-scheduler",
     "老实例补建内置的系统调度员身份（周期生成定时器的主体）",
     [
         "INSERT INTO actors (actor_id, organization_id, kind, name, active) "
         "SELECT 'sys-scheduler-' || o.organization_id, o.organization_id, 'agent', "
         "       '系统调度员', TRUE "
         "FROM organizations o "
         "ON CONFLICT (actor_id) DO NOTHING",
         # 组织普通成员授权。granted_by 有外键，取本企业最早的真人；
         # 没有真人的组织不建授权（否则会插 NULL 撞外键）。
         "INSERT INTO access_grants (grant_id, actor_id, organization_id, role, granted_by) "
         "SELECT 'grant-sys-scheduler-' || o.organization_id, "
         "       'sys-scheduler-' || o.organization_id, o.organization_id, 'member', "
         "       (SELECT a.actor_id FROM actors a "
         "         WHERE a.organization_id = o.organization_id AND a.kind = 'human' "
         "         ORDER BY a.created_at LIMIT 1) "
         "FROM organizations o "
         "WHERE EXISTS (SELECT 1 FROM actors a "
         "              WHERE a.organization_id = o.organization_id AND a.kind = 'human') "
         "ON CONFLICT (grant_id) DO NOTHING",
     ]),
    ("20261204-01-personal-space", "归入本人空间的历史便签及独立个人待办", [
        "ALTER TABLE personal_notes ADD COLUMN IF NOT EXISTS space_id TEXT "
        "REFERENCES knowledge_spaces(space_id) ON DELETE CASCADE",
        "ALTER TABLE personal_notes ADD COLUMN IF NOT EXISTS title TEXT NOT NULL DEFAULT '便签'",
        "ALTER TABLE personal_notes ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ",
        "CREATE INDEX IF NOT EXISTS ix_personal_spaces_owner "
        "ON knowledge_spaces (organization_id, owner_actor_id) WHERE space_type='personal'",
        "INSERT INTO knowledge_spaces (space_id, organization_id, owner_actor_id, space_type, name) "
        "SELECT 'kspace-private-' || md5(a.actor_id), a.organization_id, a.actor_id, 'personal', '个人空间' "
        "FROM actors a WHERE a.kind='human' AND a.deleted_at IS NULL "
        "AND EXISTS (SELECT 1 FROM personal_notes pn WHERE pn.owner_actor_id=a.actor_id) "
        "AND NOT EXISTS (SELECT 1 FROM knowledge_spaces s WHERE s.owner_actor_id=a.actor_id "
        "AND s.space_type='personal') ON CONFLICT (space_id) DO NOTHING",
        "UPDATE personal_notes pn SET space_id=(SELECT s.space_id FROM knowledge_spaces s "
        "JOIN actors a ON a.actor_id=s.owner_actor_id AND a.kind='human' AND a.deleted_at IS NULL "
        "AND a.organization_id=s.organization_id WHERE s.owner_actor_id=pn.owner_actor_id "
        "AND s.space_type='personal' ORDER BY s.created_at,s.space_id LIMIT 1) WHERE pn.space_id IS NULL",
        "CREATE INDEX IF NOT EXISTS ix_personal_notes_space ON personal_notes (space_id)",
        "CREATE TABLE IF NOT EXISTS personal_todos ("
        "todo_id TEXT PRIMARY KEY, space_id TEXT NOT NULL REFERENCES knowledge_spaces(space_id) ON DELETE CASCADE, "
        "title TEXT NOT NULL, done BOOLEAN NOT NULL DEFAULT FALSE, version INTEGER NOT NULL DEFAULT 1, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now())",
        "CREATE INDEX IF NOT EXISTS ix_personal_todos_space ON personal_todos (space_id)",
    ]),
    # 2026-12-25：真实使用缺陷整改（计划评审依据 / 能力实际使用 / 交付目标区分）。
    # 只加可空列或纯加法，不改历史行；旧任务/旧成果按 NULL 保持原行为。
    ("20261225-01-real-use-upgrade", "任务交付目标、提交结果声明、计划评审逐项依据", [
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS goal_type TEXT",
        "ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_goal_type_check",
        "ALTER TABLE tasks ADD CONSTRAINT tasks_goal_type_check "
        "CHECK (goal_type IS NULL OR goal_type IN ('delivery','diagnosis'))",
        "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS outcome TEXT",
        "ALTER TABLE submissions DROP CONSTRAINT IF EXISTS submissions_outcome_check",
        "ALTER TABLE submissions ADD CONSTRAINT submissions_outcome_check "
        "CHECK (outcome IS NULL OR outcome IN ('delivered','diagnosis_only','failed'))",
        "ALTER TABLE plan_reviews ADD COLUMN IF NOT EXISTS review_basis JSONB",
    ]),
    # 2026-12-26：知识确认职责/权限/待办闭环（Owner 2026-12-25 裁决）。
    # 只加可空列与索引，不改历史行；确认作用域授权用 knowledge_grants.scope 表示企业级
    # （space_id/item_id 均空），既有空间/条目授权与历史确认记录原样可读。
    ("20261225-02-knowledge-confirmer-scope", "知识候选实际确认人、审核分支与企业级确认作用域", [
        "ALTER TABLE knowledge_versions ADD COLUMN IF NOT EXISTS confirmer_actor_id TEXT REFERENCES actors(actor_id)",
        "ALTER TABLE knowledge_versions ADD COLUMN IF NOT EXISTS review_branch TEXT",
        "ALTER TABLE knowledge_reviews ADD COLUMN IF NOT EXISTS review_branch TEXT",
        "ALTER TABLE knowledge_grants ADD COLUMN IF NOT EXISTS scope TEXT",
        "ALTER TABLE knowledge_grants DROP CONSTRAINT IF EXISTS knowledge_grants_scope_check",
        "ALTER TABLE knowledge_grants ADD CONSTRAINT knowledge_grants_scope_check "
        "CHECK (scope IS NULL OR scope IN ('company','project'))",
        "CREATE INDEX IF NOT EXISTS ix_knowledge_confirmer_pending "
        "ON knowledge_versions (confirmer_actor_id, status)",
    ]),
    # 2026-12-26：受限项目知识范围标记（总控 HOLD：企业级确认作用域不得穿透受限项目）。
    # 默认 false 保留普通项目路由；仅项目知识空间可标记受限，受限时只认显式空间/条目授权与项目负责人。
    ("20261226-01-knowledge-restricted-scope", "项目知识空间受限标记（不继承企业级确认作用域）", [
        "ALTER TABLE knowledge_spaces ADD COLUMN IF NOT EXISTS restricted BOOLEAN NOT NULL DEFAULT FALSE",
    ]),
    # 2026-12-26：知识候选评审非通过结论区分（不新增状态/表；旧评审行 NULL 按最终不采纳兼容）。
    # decision 仍为既有 revoke；resolution: supplement=退回补充（可同条补正重提）/ reject=不予采纳（结束）。
    ("20261226-02-knowledge-review-resolution", "知识评审非通过结论区分（退回补充/不予采纳）", [
        "ALTER TABLE knowledge_reviews ADD COLUMN IF NOT EXISTS resolution TEXT",
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_knowledge_reviews_resolution') THEN "
        "ALTER TABLE knowledge_reviews ADD CONSTRAINT ck_knowledge_reviews_resolution CHECK (resolution IS NULL OR resolution IN ('supplement','reject')); END IF; END $$",
    ]),
    # 2026-12-27：能力管理专责授权（只限能力管理职责，不给全权管理员；可过期/可撤销）。
    ("20261227-01-capability-management-grants", "能力管理专责授权（独立于全权管理员，可过期可撤销）", [
        "CREATE TABLE IF NOT EXISTS capability_management_grants ("
        " grant_id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(organization_id),"
        " actor_id TEXT NOT NULL REFERENCES actors(actor_id), granted_by TEXT NOT NULL REFERENCES actors(actor_id),"
        " granted_at TIMESTAMPTZ NOT NULL DEFAULT now(), expires_at TIMESTAMPTZ, reason TEXT,"
        " revoked_at TIMESTAMPTZ, revoked_by TEXT REFERENCES actors(actor_id), revoke_reason TEXT)",
        "CREATE INDEX IF NOT EXISTS ix_capability_mgmt_grants_org_actor ON capability_management_grants (organization_id, actor_id)",
    ]),
    # 2026-12-26：统一评审承接（成果/计划/变更/知识候选）——只加通用承接事实，不改原业务表/状态机。
    ("20261226-03-unified-review-claims", "统一评审承接：真实领取人/开始时间/完成时间/结果（兼容旧历史）", [
        "CREATE TABLE IF NOT EXISTS review_claims ("
        " claim_id TEXT PRIMARY KEY, organization_id TEXT NOT NULL REFERENCES organizations(organization_id),"
        " subject_type TEXT NOT NULL CHECK (subject_type IN ('submission','project_draft','task_change','knowledge_candidate')),"
        " subject_id TEXT NOT NULL, subject_version INTEGER NOT NULL,"
        " claimed_by TEXT NOT NULL REFERENCES actors(actor_id), claimed_at TIMESTAMPTZ,"
        " completed_by TEXT REFERENCES actors(actor_id), completed_at TIMESTAMPTZ, result TEXT,"
        " released_at TIMESTAMPTZ, release_reason TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now())",
        "CREATE INDEX IF NOT EXISTS ix_review_claims_subject ON review_claims (subject_type, subject_id, subject_version)",
        "CREATE INDEX IF NOT EXISTS ix_review_claims_actor ON review_claims (organization_id, claimed_by)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_review_claims_active ON review_claims (subject_type, subject_id, subject_version) "
        "WHERE completed_at IS NULL AND released_at IS NULL",
    ]),
]


def _applied_versions(conn) -> set[str]:
    rows = conn.execute(text(
        "SELECT version FROM schema_migrations")).all()
    return {r.version for r in rows}


def _ensure_migrations_table(conn) -> None:
    conn.execute(text(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "  version TEXT PRIMARY KEY,"
        "  description TEXT NOT NULL,"
        "  applied_at TIMESTAMPTZ NOT NULL DEFAULT now()"
        ")"))


def _run_version(conn, version: str, description: str,
                 statements: list[str]) -> int:
    """执行一个版本的全部语句，成功后登记。失败抛错，由调用方中止启动。"""
    for statement in statements:
        conn.execute(text(statement))
    conn.execute(text(
        "INSERT INTO schema_migrations (version, description) VALUES (:v, :d) "
        "ON CONFLICT (version) DO NOTHING"), {"v": version, "d": description})
    return len(statements)


def init_schema(engine: Engine, migrate_engine: Engine | None = None) -> None:
    """建表与迁移。**按版本执行、记录已执行、失败即停。**

    与旧实现的区别只有一处但很关键：旧的是「每次都全跑」，
    新的是「跑过的不再跑，失败立刻停」。对外行为不变——正常启动后结构是一样的。

    **migrate_engine（2026-11-27 加，最小权限改造）**：
    运行时用的账号可能只有 DML 权限（不能建表改表）。
    迁移是 DDL 活，要用**另一个**有 DDL 权限的连接来做。

    · 给了 migrate_engine → 迁移走它，运行时连接保持原样（只有 DML）
    · 没给 → 全部走 engine（向后兼容，老部署什么都不用改）

    为什么这样切：老大 2026-11-27 提「操作数据库的权限应该只有接口，
    任何人不能直接操作数据库」。靠人的自觉守不住 —— 我自己今天就多次
    直接改库（补检查项 details、删收件箱条目），全都绕过了接口、
    也没留痕。**必须靠数据库自己的权限来守**：
    应用账号连 DROP TABLE 都执行不了，那才是真的守住了。
    """
    target = migrate_engine if migrate_engine is not None else engine
    with target.begin() as conn:
        # 多进程（web / mcp / 定时任务）同时启动时串行化，避免并发跑同一批迁移
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                     {"k": MIGRATION_LOCK_KEY})
        _ensure_migrations_table(conn)

        applied = _applied_versions(conn)

        # 基线：把「旧机制已经建好的结构」登记成一个版本，只跑一次。
        if MIGRATION_BASELINE not in applied:
            statements = _split_statements(SCHEMA_SQL) + _split_statements(MIGRATIONS_SQL)
            try:
                _run_version(conn, MIGRATION_BASELINE,
                             "基线：旧机制下的全部结构（%d 条语句）" % len(statements),
                             statements)
            except Exception as exc:
                raise RuntimeError(
                    "迁移失败，启动中止。版本=%s（基线），语句数=%d，错误=%s: %s"
                    % (MIGRATION_BASELINE, len(statements),
                       type(exc).__name__, exc)) from exc

        # 后续版本：只跑没跑过的，任一失败立刻停。
        for version, description, statements in MIGRATION_STEPS:
            if version in applied:
                continue
            try:
                _run_version(conn, version, description, statements)
            except Exception as exc:
                raise RuntimeError(
                    "迁移失败，启动中止。版本=%s（%s），错误=%s: %s"
                    % (version, description, type(exc).__name__, exc)) from exc


@contextmanager
def transaction(engine: Engine) -> Iterator[object]:
    """一个业务动作 = 一个事务。失败整单回滚，不留半成功。"""
    with engine.begin() as conn:
        yield conn
