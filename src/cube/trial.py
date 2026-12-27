"""F08/S2｜线上版 14 天试用生命周期（单一服务端写门禁）。

方案 A：仅「受试用管理的线上实例」（settings.trial_managed=True）启用本门禁；
现有独立部署默认关闭，业务行为完全不变。每企业独立库内 trial_license 表。
- ensure_trial：以真实 ready 的 activated_at 锚定起点；幂等，重试不重置/延长。
- assert_write_allowed：业务写统一门禁；未知/缺许可/时钟异常失败关闭；
  一旦观察到到期即持久化 expired_flag，时钟回拨也不能解锁。
- set_formal：仅运营侧调用，恢复写，不换库不删数据。
到期只禁业务写；历史读/下载/导出走原有权限接口；安全撤权由 API 层豁免。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from .auth import CubeError

TRIAL_DAYS = 14
STATUS_TRIAL = "trial"
STATUS_FORMAL = "formal"


def ensure_trial(conn: Any, organization_id: str, *, activated_at: datetime | None = None) -> dict:
    """以真实 ready 的 activated_at 建许可；幂等，已有记录一律不改动起止/状态/标记。"""
    row = conn.execute(text("SELECT * FROM trial_license WHERE organization_id=:o"),
                       {"o": organization_id}).fetchone()
    if row is not None:
        return _view(row)
    start = activated_at or datetime.now(timezone.utc)
    if start.tzinfo is None: start = start.replace(tzinfo=timezone.utc)
    end = start + timedelta(days=TRIAL_DAYS)
    conn.execute(text(
        "INSERT INTO trial_license (organization_id,status,trial_start,trial_end,activated_at) "
        "VALUES (:o,:s,:st,:en,:at)"),
        {"o": organization_id, "s": STATUS_TRIAL, "st": start, "en": end, "at": start})
    return _view(conn.execute(text("SELECT * FROM trial_license WHERE organization_id=:o"),
                              {"o": organization_id}).fetchone())


def get_trial(conn: Any, organization_id: str) -> dict | None:
    row = conn.execute(text("SELECT * FROM trial_license WHERE organization_id=:o"),
                       {"o": organization_id}).fetchone()
    return _view(row) if row is not None else None


# 用独立事务持久化过期标记，避免被业务失败事务回滚。
def _persist_expired(conn: Any, organization_id: str) -> None:
    engine = getattr(conn, "engine", None)
    if engine is None:
        conn.execute(text("UPDATE trial_license SET expired_flag=TRUE, updated_at=now() WHERE organization_id=:o"),
                     {"o": organization_id})
        return
    with engine.begin() as c:
        c.execute(text("UPDATE trial_license SET expired_flag=TRUE, updated_at=now() WHERE organization_id=:o"),
                  {"o": organization_id})


def assert_write_allowed(conn: Any, organization_id: str, *, now: datetime | None = None,
                         managed: bool = True) -> None:
    """业务写门禁。非试用管理实例直接放行（独立部署保持原行为）。
    managed 下：无记录/未知状态/时钟异常/已观察到到期 均失败关闭。"""
    if not managed:
        return
    if not organization_id:
        raise CubeError("FORBIDDEN", "无法确定企业试用状态，拒绝业务写入")
    row = conn.execute(text(
        "SELECT status,trial_start,trial_end,expired_flag FROM trial_license WHERE organization_id=:o"),
        {"o": organization_id}).fetchone()
    if row is None:
        raise CubeError("FORBIDDEN", "企业试用状态不存在，拒绝业务写入")
    status = (row.status or "").strip()
    if status not in (STATUS_TRIAL, STATUS_FORMAL):
        raise CubeError("FORBIDDEN", "企业试用状态未知，拒绝业务写入")
    if status == STATUS_FORMAL:
        return
    if bool(row.expired_flag):
        raise CubeError("TRIAL_EXPIRED", "试用已到期，业务写入已停止；历史数据保留")
    cur = now or datetime.now(timezone.utc)
    start, end = row.trial_start, row.trial_end
    if start is None or end is None:
        raise CubeError("FORBIDDEN", "企业试用时间缺失，拒绝业务写入")
    if cur.tzinfo is None: cur = cur.replace(tzinfo=timezone.utc)
    if start.tzinfo is None: start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None: end = end.replace(tzinfo=timezone.utc)
    if end < start:
        raise CubeError("FORBIDDEN", "试用时间异常，拒绝业务写入")
    if cur >= end:
        # 首次观察到到期即持久化（独立事务），业务事务回滚不影响已落地的标记。
        _persist_expired(conn, organization_id)
        raise CubeError("TRIAL_EXPIRED", "试用已到期，业务写入已停止；历史数据保留")
    # cur 早于 start 视为时钟异常（回拨到激活前），失败关闭但不置 expired_flag。
    if cur < start:
        raise CubeError("FORBIDDEN", "时钟异常，拒绝业务写入")


def set_formal(conn: Any, organization_id: str, *, actor_id: str | None = None) -> dict:
    """仅有权运营侧调用：合法转正式，保留实例/库/附件与试用历史，恢复业务写入。"""
    row = conn.execute(text("SELECT 1 FROM trial_license WHERE organization_id=:o"),
                       {"o": organization_id}).fetchone()
    if row is None:
        raise CubeError("NOT_FOUND", "企业试用记录不存在，不能转正式")
    conn.execute(text(
        "UPDATE trial_license SET status=:s,expired_flag=FALSE,updated_at=now(),updated_by=:by "
        "WHERE organization_id=:o"),
        {"s": STATUS_FORMAL, "by": actor_id, "o": organization_id})
    return get_trial(conn, organization_id) or {}


def _view(row: Any) -> dict:
    if row is None: return {}
    return {
        "organization_id": row.organization_id,
        "status": row.status,
        "trial_start": _iso(row.trial_start),
        "trial_end": _iso(row.trial_end),
        "activated_at": _iso(row.activated_at),
        "expired_flag": bool(row.expired_flag) if hasattr(row, "expired_flag") else None,
    }


def _iso(v: Any) -> str | None:
    return v.isoformat() if isinstance(v, datetime) else (str(v) if v is not None else None)