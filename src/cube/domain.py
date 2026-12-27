"""任务状态机与领域常量。

硬约束（冻结计划 §2 T04）：状态机在本模块唯一定义，
service.py 唯一调用，MCP/HTTP 不得重复实现业务规则。
"""

from __future__ import annotations

# Task.status 全集
READY = "ready"
IN_PROGRESS = "in_progress"
REVIEW = "review"
ACCEPTED = "accepted"
BLOCKED = "blocked"
CANCELLED = "cancelled"

ALL_STATUSES = frozenset({READY, IN_PROGRESS, REVIEW, ACCEPTED, BLOCKED, CANCELLED})

# 合法迁移：提交不等于验收通过，必须经审核才进 accepted。
TRANSITIONS: dict[str, frozenset[str]] = {
    READY: frozenset({IN_PROGRESS, BLOCKED, CANCELLED}),
    IN_PROGRESS: frozenset({REVIEW, BLOCKED, CANCELLED}),
    # REVIEW → IN_PROGRESS 是**撤回专用**（P1-1，2026-11-13）：提交人把自己
    # 还在待审的成果撤回后，任务回到「在做」而不是「待领」——活儿他已经在做了，
    # 撤回来是为了改完重交，不能让他重新排队领取。
    REVIEW: frozenset({ACCEPTED, READY, BLOCKED, CANCELLED, IN_PROGRESS}),
    ACCEPTED: frozenset(),
    BLOCKED: frozenset({READY, CANCELLED}),
    CANCELLED: frozenset(),
}

# 审核独立性三值（冻结计划 §2 T04）
REVIEW_MODE_INDEPENDENT = "independent"
REVIEW_MODE_DELEGATED = "delegated"
REVIEW_MODE_SELF = "self"

# 项目类型（v1.1.0）。
# one_off    一次性项目：做完就结束，必须有预计结束日期。
# recurring  长期反复做的项目：预计结束日期可以留空（明确表示不限）。
# NULL       历史项目未登记——保持原样，不替历史项目编一个类型。
PROJECT_KIND_ONE_OFF = "one_off"
PROJECT_KIND_RECURRING = "recurring"
PROJECT_KINDS = (PROJECT_KIND_ONE_OFF, PROJECT_KIND_RECURRING)


def can_transition(current: str, target: str) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def is_task_complete(status: str) -> bool:
    """里程碑完成只按真实验收结果计算，不由 AI 自报。"""
    return status == ACCEPTED
