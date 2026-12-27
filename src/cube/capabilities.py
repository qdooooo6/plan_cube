"""维护同企业的能力件，复用工位挂载、知识权限和不可变审计。"""
from __future__ import annotations

import datetime as dt
import re
from hashlib import sha256
from typing import Any

from sqlalchemy import text

from . import knowledge
from .auth import CubeError, Principal, audit, is_org_admin, new_id, require_org_admin


PLATFORM_PREFIX = "cube."
_STABLE_KEY = re.compile(r"[a-z0-9][a-z0-9._-]{0,95}")
_SNAPSHOT_FIELDS = ("capability_type", "title", "body", "notes", "knowledge_item_id", "active")
_COLUMNS = "capability_id, capability_type, title, body, notes, knowledge_item_id, active, version, stable_key, platform_code"
_VERSION_ACTIONS = ("create_capability", "update_capability", "restore_capability", "seed_common_capability")


def lock_organization(conn: Any, organization_id: str) -> None:
    """初始化与管理写共用一把锁，稳定键检查与写入不可分割。"""
    conn.execute(text("SELECT organization_id FROM organizations WHERE organization_id=:o FOR UPDATE"),
                 {"o": organization_id}).one()


def key_in_use(conn: Any, organization_id: str, stable_key: str) -> bool:
    return conn.execute(text(
        "SELECT 1 FROM capabilities WHERE organization_id=:o AND stable_key=:key LIMIT 1"
    ), {"o": organization_id, "key": stable_key}).first() is not None


def _enterprise_key(value: str) -> str:
    if not _STABLE_KEY.fullmatch(value) or value.startswith(PLATFORM_PREFIX):
        raise CubeError("INVALID_ARGUMENT", "用小写字母、数字、点、短横线或下划线作为稳定键；cube. 由平台预置保留")
    return value


def _parse_expires_at(value: str | None) -> dt.datetime | None:
    if value is None or not str(value).strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise CubeError("INVALID_ARGUMENT", "expires_at 必须是带时区的 ISO 时间，例如 2026-12-28T00:00:00+08:00") from exc
    if parsed.tzinfo is None:
        raise CubeError("INVALID_ARGUMENT", "expires_at 必须带时区")
    if parsed <= dt.datetime.now(dt.timezone.utc):
        raise CubeError("INVALID_ARGUMENT", "expires_at 必须晚于当前时间")
    return parsed


def _capability_grant_row(conn: Any, organization_id: str, actor_id: str):
    return conn.execute(text("""SELECT g.grant_id, g.organization_id, g.actor_id, g.granted_by, g.granted_at,
        g.expires_at, g.revoked_at, g.revoked_by, g.reason, g.revoke_reason
        FROM capability_management_grants g JOIN actors a ON a.actor_id=g.actor_id
        WHERE g.organization_id=:o AND g.actor_id=:a AND g.revoked_at IS NULL
          AND (g.expires_at IS NULL OR g.expires_at > now()) AND a.active=TRUE AND a.organization_id=:o
        ORDER BY g.granted_at DESC LIMIT 1"""), {"o": organization_id, "a": actor_id}).mappings().one_or_none()


def require_capability_management(conn: Any, principal: Principal, what: str = "管理能力件") -> None:
    """公司管理员全权；或持有当前有效、未撤销、未过期的能力管理专责授权的启用身份。
    该授权只在这些能力管理服务中生效，不进入 is_org_admin，不获得员工/凭据/项目等全权。
    """
    if is_org_admin(principal):
        return
    if _capability_grant_row(conn, principal.organization_id, principal.actor_id) is not None:
        return
    raise CubeError("FORBIDDEN", f"只有公司管理员或被明确授权且未撤销/未过期的能力管理员能{what}")


def grant_management(conn: Any, principal: Principal, target_actor: str,
                     expires_at: str | None = None, reason: str | None = None) -> dict:
    """由现有公司管理员一次性明确授予能力管理专责（可设过期）；不签发凭据、不升为全权管理员。"""
    require_org_admin(principal, "授予能力管理专责")
    lock_organization(conn, principal.organization_id)
    target = conn.execute(text("SELECT active, organization_id FROM actors WHERE actor_id=:a"),
                          {"a": target_actor}).one_or_none()
    if target is None or target.organization_id != principal.organization_id:
        raise CubeError("NOT_FOUND", "目标身份不属于本企业")
    if not target.active:
        raise CubeError("FORBIDDEN", "目标身份已停用，不能授予能力管理职责")
    exp = _parse_expires_at(expires_at)
    now = dt.datetime.now(dt.timezone.utc)
    existing = _capability_grant_row(conn, principal.organization_id, target_actor)
    if existing is not None:
        if (existing.get("expires_at") == exp) or (existing.get("expires_at") is None and exp is None):
            row = dict(existing)
            for _k in ("granted_at", "expires_at", "revoked_at"):
                if row.get(_k) is not None: row[_k] = row[_k].isoformat()
            return row | {"created": False, "already": True}
        raise CubeError("CONFLICT", "该身份已有有效的能力管理授权；请先撤销再重新授予（避免静默延长/改变范围）")
    conn.execute(text("""UPDATE capability_management_grants SET revoked_at=now(), revoked_by=:b, revoke_reason='expired_replaced'
        WHERE organization_id=:o AND actor_id=:a AND revoked_at IS NULL"""), {"b": principal.actor_id, "o": principal.organization_id, "a": target_actor})
    grant_id = new_id("capgrant")
    conn.execute(text("""INSERT INTO capability_management_grants (grant_id, organization_id, actor_id,
        granted_by, granted_at, expires_at, reason) VALUES (:g,:o,:a,:b,:at,:e,:r)"""),
        {"g": grant_id, "o": principal.organization_id, "a": target_actor, "b": principal.actor_id,
         "at": now, "e": exp, "r": (reason or "").strip() or None})
    audit(conn, principal, "grant_capability_management", target_actor,
          {"grant_id": grant_id, "scope": "capability_management_only", "expires_at": exp.isoformat() if exp else None, "reason": reason})
    return {"grant_id": grant_id, "organization_id": principal.organization_id, "actor_id": target_actor,
            "granted_by": principal.actor_id, "granted_at": now.isoformat(),
            "expires_at": exp.isoformat() if exp else None, "scope": "capability_management_only",
            "created": True, "already": False, "reason": reason}


def revoke_management(conn: Any, principal: Principal, target_actor: str | None = None,
                      grant_id: str | None = None, reason: str | None = None) -> dict:
    require_org_admin(principal, "撤销能力管理专责")
    if not target_actor and not grant_id:
        raise CubeError("INVALID_ARGUMENT", "target_actor 与 grant_id 至少给一个")
    lock_organization(conn, principal.organization_id)
    where = "organization_id=:o AND revoked_at IS NULL"
    params = {"o": principal.organization_id, "b": principal.actor_id, "r": (reason or "").strip() or None}
    if target_actor:
        where += " AND actor_id=:a"; params["a"] = target_actor
    if grant_id:
        where += " AND grant_id=:g"; params["g"] = grant_id
    rows = conn.execute(text(f"SELECT grant_id, actor_id FROM capability_management_grants WHERE {where}"), params).mappings().all()
    if rows:
        conn.execute(text(f"UPDATE capability_management_grants SET revoked_at=now(), revoked_by=:b, revoke_reason=:r WHERE {where}"), params)
    for r in rows:
        audit(conn, principal, "revoke_capability_management", r["actor_id"],
              {"grant_id": r["grant_id"], "reason": reason, "scope": "capability_management_only"})
    return {"revoked": len(rows), "grant_ids": [r["grant_id"] for r in rows],
            "target_actor": target_actor, "grant_id": grant_id}


def list_management_grants(conn: Any, principal: Principal, target_actor: str | None = None,
                           include_revoked: bool = False) -> dict:
    require_org_admin(principal, "查看能力管理专责授权")
    sql = """SELECT grant_id, organization_id, actor_id, granted_by, granted_at, expires_at, revoked_at,
             revoked_by, reason, revoke_reason FROM capability_management_grants WHERE organization_id=:o"""
    params = {"o": principal.organization_id}
    if target_actor:
        sql += " AND actor_id=:a"; params["a"] = target_actor
    if not include_revoked:
        sql += " AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())"
    sql += " ORDER BY granted_at DESC"
    rows = conn.execute(text(sql), params).mappings().all()
    out = []
    for r in rows:
        row = dict(r)
        for _k in ("granted_at", "expires_at", "revoked_at"):
            if row.get(_k) is not None: row[_k] = row[_k].isoformat()
        row["active"] = r["revoked_at"] is None and (r["expires_at"] is None or r["expires_at"] > dt.datetime.now(dt.timezone.utc))
        out.append(row)
    return {"scope": "capability_management_only", "grants": out, "count": len(out)}


def _load(conn: Any, principal: Principal, capability_id: str) -> Any:
    row = conn.execute(text(
        f"SELECT {_COLUMNS} FROM capabilities WHERE capability_id=:id AND organization_id=:o"
    ), {"id": capability_id, "o": principal.organization_id}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "本企业不存在该能力件")
    return row


def _snapshot(row: Any) -> dict:
    return {field: getattr(row, field) for field in _SNAPSHOT_FIELDS} | {"version": row.version}


def _describe(row: Any) -> dict:
    return dict(row._mapping) | {"source": "platform" if row.platform_code else "enterprise"}


def _record(conn: Any, principal: Principal, action: str, row: Any, before: Any = None) -> None:
    detail = {"stable_key": row.stable_key, "platform_code": row.platform_code, "after": _snapshot(row)}
    if before is not None:
        detail["before"] = _snapshot(before)
    audit(conn, principal, action, row.capability_id, detail)


def _assert_content(conn: Any, principal: Principal, values: dict[str, Any]) -> None:
    if not values["title"].strip() or not values["capability_type"].strip():
        raise CubeError("INVALID_ARGUMENT", "能力名称和类型不能为空")
    item_id = values["knowledge_item_id"]
    if not item_id:
        if not values["body"].strip():
            raise CubeError("INVALID_ARGUMENT", "请给出能力正文，或引用一份已确认的知识")
        return
    if values["body"].strip():
        raise CubeError("INVALID_ARGUMENT", "引用知识时，正文由知识维护；能力件正文请留空")
    knowledge.read_current(conn, principal, item_id)


def list_managed(conn: Any, principal: Principal) -> dict:
    require_capability_management(conn, principal, "管理能力件")
    rows = conn.execute(text(
        f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o "
        "ORDER BY active DESC, title, capability_id"
    ), {"o": principal.organization_id})
    return {"capabilities": [_describe(row) for row in rows]}


def create(conn: Any, principal: Principal, values: dict[str, Any]) -> dict:
    require_capability_management(conn, principal, "新增企业能力件")
    stable_key = _enterprise_key(values["stable_key"])
    organization_id = principal.organization_id
    lock_organization(conn, organization_id)
    if key_in_use(conn, organization_id, stable_key):
        raise CubeError("CONFLICT", "本企业已有同一稳定键的能力件")
    _assert_content(conn, principal, values)
    capability_id = new_id("cap")
    conn.execute(text(
        "INSERT INTO capabilities (capability_id, organization_id, stable_key, capability_type, "
        "title, body, notes, knowledge_item_id) "
        "VALUES (:id, :o, :stable_key, :capability_type, :title, :body, :notes, :knowledge_item_id)"
    ), {**values, "id": capability_id, "o": organization_id})
    row = _load(conn, principal, capability_id)
    _record(conn, principal, "create_capability", row)
    return _describe(row)


def _check_version(row: Any, expected_version: int) -> None:
    if row.version != expected_version:
        raise CubeError("CONFLICT", f"当前能力件版本是 {row.version}，请重新读取后再改")


def _update(conn: Any, principal: Principal, row: Any, values: dict[str, Any], action: str) -> dict:
    unchanged = all(getattr(row, field) == value for field, value in values.items())
    if unchanged:
        return _describe(row)
    conn.execute(text(
        "UPDATE capabilities SET capability_type=:capability_type, title=:title, body=:body, "
        "notes=:notes, knowledge_item_id=:knowledge_item_id, active=:active, stable_key=:stable_key, "
        "version=version+1, updated_at=now() WHERE capability_id=:id AND organization_id=:o"
    ), {**values, "id": row.capability_id, "o": principal.organization_id})
    latest = _load(conn, principal, row.capability_id)
    _record(conn, principal, action, latest, before=row)
    return _describe(latest)


def update(conn: Any, principal: Principal, capability_id: str,
           expected_version: int, patch: dict[str, Any]) -> dict:
    require_capability_management(conn, principal, "修改能力件")
    lock_organization(conn, principal.organization_id)
    row = _load(conn, principal, capability_id)
    _check_version(row, expected_version)
    values = {field: patch.get(field, getattr(row, field)) for field in _SNAPSHOT_FIELDS}
    stable_key = patch.get("stable_key", row.stable_key)
    if stable_key != row.stable_key:
        if row.stable_key:
            raise CubeError("INVALID_ARGUMENT", "能力件已有的稳定键不可改，已使用的引用需保持有效")
        _enterprise_key(stable_key)
        if key_in_use(conn, principal.organization_id, stable_key):
            raise CubeError("CONFLICT", "本企业已有同一稳定键的能力件")
    if any(values[field] is None for field in ("capability_type", "title", "body", "active")):
        raise CubeError("INVALID_ARGUMENT", "能力类型、名称、正文和启用状态不能设为空值")
    if any(values[field] != getattr(row, field) for field in ("knowledge_item_id", "body", "title", "capability_type")) or (values["active"] and not row.active):
        _assert_content(conn, principal, values)
    return _update(conn, principal, row, values | {"stable_key": stable_key}, "update_capability")


def _history(conn: Any, principal: Principal, capability_id: str) -> Any:
    return conn.execute(text(
        "SELECT audit_id, action, detail, created_at FROM audit_events "
        "WHERE organization_id=:o AND target_id=:id "
        "AND action=ANY(:actions) ORDER BY created_at, audit_id"
    ), {"o": principal.organization_id, "id": capability_id, "actions": list(_VERSION_ACTIONS)})


def list_versions(conn: Any, principal: Principal, capability_id: str) -> dict:
    require_capability_management(conn, principal, "查看能力件版本记录")
    row = _load(conn, principal, capability_id)
    versions = {}
    for entry in _history(conn, principal, capability_id):
        for snapshot in (entry.detail.get("before"), entry.detail.get("after")):
            if snapshot is not None:
                version = snapshot["version"]
                versions.setdefault(version, {"version": version, "active": snapshot["active"],
                                              "audit_id": entry.audit_id,
                                              "recorded_at": entry.created_at.isoformat()})
    return {"capability_id": capability_id, "current_version": row.version,
            "versions": [versions[v] for v in sorted(versions, reverse=True)]}


def restore(conn: Any, principal: Principal, capability_id: str, expected_version: int,
            restore_version: int) -> dict:
    require_capability_management(conn, principal, "回退能力件")
    lock_organization(conn, principal.organization_id)
    row = _load(conn, principal, capability_id)
    _check_version(row, expected_version)
    if restore_version == row.version:
        return _describe(row)
    for entry in _history(conn, principal, capability_id):
        for snapshot in (entry.detail.get("before"), entry.detail.get("after")):
            if snapshot is not None and snapshot.get("version") == restore_version:
                values = {field: snapshot[field] for field in _SNAPSHOT_FIELDS}
                if values["active"]:
                    _assert_content(conn, principal, values)
                return _update(conn, principal, row, values | {"stable_key": row.stable_key}, "restore_capability")
    raise CubeError("NOT_FOUND", "这版正文没有留存的快照，无法回退")


def mount(conn: Any, principal: Principal, workstation_id: str,
          capability_id: str, position: Any) -> dict:
    require_capability_management(conn, principal, "为工位挂载能力件")
    lock_organization(conn, principal.organization_id)
    row = _load(conn, principal, capability_id)
    workstation = conn.execute(text(
        "SELECT 1 FROM workstations WHERE workstation_id=:w AND organization_id=:o AND active=TRUE"
    ), {"w": workstation_id, "o": principal.organization_id}).first()
    if workstation is None:
        raise CubeError("NOT_FOUND", "本企业不存在该启用工位")
    if not row.active:
        raise CubeError("INVALID_TRANSITION", "能力件已停用，启用后才能挂载")
    result = conn.execute(text(
        "INSERT INTO workstation_capabilities (workstation_id, capability_id, position) "
        "VALUES (:w, :id, :position) ON CONFLICT (workstation_id, capability_id) "
        "DO UPDATE SET position=EXCLUDED.position "
        "WHERE workstation_capabilities.position IS DISTINCT FROM EXCLUDED.position"
    ), {"w": workstation_id, "id": capability_id, "position": position})
    if result.rowcount:
        audit(conn, principal, "mount_workstation_capability", capability_id,
              {"workstation_id": workstation_id, "position": str(position), "version": row.version})
    return {"workstation_id": workstation_id, "capability_id": capability_id,
            "position": float(position), "changed": bool(result.rowcount)}


def resolve_capability(conn: Any, principal: Principal, capability_id: str | None = None,
                        stable_key: str | None = None) -> Any:
    """按 capability_id 或 stable_key 定位本企业能力件；仅能力管理调用者使用。"""
    require_capability_management(conn, principal, "查看能力件")
    if capability_id:
        return _load(conn, principal, capability_id)
    if not stable_key:
        raise CubeError("INVALID_ARGUMENT", "capability_id 与 stable_key 至少给一个")
    row = conn.execute(text(f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o AND stable_key=:key"),
                       {"o": principal.organization_id, "key": stable_key}).one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "本企业不存在该稳定键的能力件")
    return row


def register(conn: Any, principal: Principal, values: dict[str, Any]) -> dict:
    """按 stable_key 幂等登记：首建落 create_capability 审计；同键同内容重试返回现有件；同键不同内容要求 update。"""
    require_capability_management(conn, principal, "新增企业能力件")
    stable_key = _enterprise_key(str(values.get("stable_key") or "").strip())
    lock_organization(conn, principal.organization_id)
    existing = conn.execute(text(f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o AND stable_key=:key"),
                            {"o": principal.organization_id, "key": stable_key}).one_or_none()
    norm = {"stable_key": stable_key, "capability_type": values.get("capability_type") or "",
            "title": values.get("title") or "", "body": values.get("body") or "",
            "notes": values.get("notes"), "knowledge_item_id": values.get("knowledge_item_id")}
    if existing is not None:
        same = (existing.capability_type == norm["capability_type"] and existing.title == norm["title"]
                and existing.body == norm["body"] and existing.notes == norm["notes"]
                and existing.knowledge_item_id == norm["knowledge_item_id"])
        if same:
            return _describe(existing) | {"created": False, "idempotent": True}
        raise CubeError("CONFLICT", "本企业已有同一稳定键但内容不同；请用 update_capability 带 expected_version 更新，不重复登记")
    created = create(conn, principal, norm)
    return dict(created) | {"created": True, "idempotent": False}


def list_mounts(conn: Any, principal: Principal, capability_id: str | None = None,
                workstation_id: str | None = None) -> list[dict]:
    require_capability_management(conn, principal, "查看能力件挂载")
    sql = """SELECT wc.workstation_id, w.name AS workstation_name, w.active AS workstation_active,
             wc.capability_id, c.stable_key, c.title, c.version, wc.position
             FROM workstation_capabilities wc JOIN workstations w ON w.workstation_id=wc.workstation_id
             JOIN capabilities c ON c.capability_id=wc.capability_id
             WHERE w.organization_id=:o AND c.organization_id=:o"""
    params = {"o": principal.organization_id}
    if capability_id:
        sql += " AND wc.capability_id=:c"; params["c"] = capability_id
    if workstation_id:
        sql += " AND wc.workstation_id=:w"; params["w"] = workstation_id
    sql += " ORDER BY wc.workstation_id, wc.position, c.stable_key NULLS LAST, c.title"
    return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]


def query_managed(conn: Any, principal: Principal, query: str | None = None,
                  stable_key: str | None = None, workstation_id: str | None = None,
                  include_body: bool = False, include_mounts: bool = True) -> dict:
    require_capability_management(conn, principal, "查询能力件")
    sql = f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o"
    params = {"o": principal.organization_id}
    if stable_key:
        sql += " AND stable_key=:key"; params["key"] = stable_key
    if query:
        sql += " AND (title ILIKE :q OR COALESCE(notes,'') ILIKE :q OR COALESCE(stable_key,'') ILIKE :q OR COALESCE(body,'') ILIKE :q)"
        params["q"] = f"%{query}%"
    sql += " ORDER BY active DESC, title, capability_id"
    rows = conn.execute(text(sql), params).fetchall()
    out = []
    for row in rows:
        d = _describe(row)
        mounts = list_mounts(conn, principal, capability_id=row.capability_id) if include_mounts else []
        if workstation_id:
            mounts = [m for m in mounts if m["workstation_id"] == workstation_id]
            if include_mounts and not mounts:
                continue
        item = {k: v for k, v in d.items() if k != "body"}
        item.update({"has_body": bool(row.body), "body_length": len(row.body or ""),
                     "mounts": mounts, "mounted_workstations": [m["workstation_id"] for m in mounts],
                     "active_mount_count": len(mounts)})
        if include_body:
            item["body"] = row.body
        out.append(item)
    return {"ok": True, "capabilities": out, "count": len(out),
            "scope": "capability_management_only" if not is_org_admin(principal) else "organization_admin"}


def get_managed_detail(conn: Any, principal: Principal, capability_id: str | None = None,
                       stable_key: str | None = None, include_body: bool = True) -> dict:
    row = resolve_capability(conn, principal, capability_id, stable_key)
    d = _describe(row)
    if not include_body:
        d = {k: v for k, v in d.items() if k != "body"}
    d["mounts"] = list_mounts(conn, principal, capability_id=row.capability_id)
    d["versions"] = list_versions(conn, principal, row.capability_id)["versions"]
    return {"ok": True, **d}


def unmount(conn: Any, principal: Principal, workstation_id: str, capability_id: str) -> dict:
    require_capability_management(conn, principal, "解除工位能力挂载")
    lock_organization(conn, principal.organization_id)
    row = _load(conn, principal, capability_id)
    ws = conn.execute(text("SELECT 1 FROM workstations WHERE workstation_id=:w AND organization_id=:o"),
                      {"w": workstation_id, "o": principal.organization_id}).one_or_none()
    if ws is None:
        raise CubeError("NOT_FOUND", "本企业不存在该工位")
    res = conn.execute(text("DELETE FROM workstation_capabilities WHERE workstation_id=:w AND capability_id=:id"),
                       {"w": workstation_id, "id": capability_id})
    if res.rowcount:
        audit(conn, principal, "unmount_workstation_capability", capability_id,
              {"workstation_id": workstation_id, "version": row.version})
    return {"workstation_id": workstation_id, "capability_id": capability_id,
            "stable_key": row.stable_key, "version": row.version, "unmounted": bool(res.rowcount),
            "changed": bool(res.rowcount)}


def seed_common(conn: Any, principal: Principal, capability_id: str,
                stable_key: str, seed: dict) -> tuple[str, bool]:
    """优先按平台稳定键复用，也兼容旧的按标题派生 ID。"""
    organization_id = principal.organization_id
    by_key = conn.execute(text(
        f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o AND stable_key=:key"
    ), {"o": organization_id, "key": stable_key}).fetchmany(2)
    if len(by_key) == 1 and by_key[0].platform_code == stable_key:
        return by_key[0].capability_id, False
    if by_key and (len(by_key) != 1 or by_key[0].capability_id != capability_id):
        raise CubeError("CONFLICT", f"平台预置键 {stable_key} 已被其他能力占用，请核对现有配置")

    row = conn.execute(text(
        f"SELECT {_COLUMNS} FROM capabilities WHERE capability_id=:id AND organization_id=:o"
    ), {"id": capability_id, "o": organization_id}).one_or_none()
    if row is not None and row.stable_key and row.platform_code:
        return capability_id, False
    params = {"id": capability_id, "o": organization_id, "key": stable_key,
              "kind": seed["capability_type"], "title": seed["title"], "body": seed["body"]}
    if row is None:
        conn.execute(text(
            "INSERT INTO capabilities (capability_id, organization_id, stable_key, platform_code, "
            "capability_type, title, body, notes) "
            "VALUES (:id, :o, :key, :key, :kind, :title, :body, '公司初始化通用能力')"
        ), params)
    else:
        conn.execute(text(
            "UPDATE capabilities SET stable_key=COALESCE(stable_key,:key), platform_code=COALESCE(platform_code,:key) "
            "WHERE capability_id=:id AND organization_id=:o"
        ), params)
    _record(conn, principal, "seed_common_capability", _load(conn, principal, capability_id))
    return capability_id, row is None


def workstation_content(conn: Any, principal: Principal, item_id: str) -> dict:
    """只按当前读取人的权限解析知识；挂载关系本身不授予知识读权。"""
    try:
        item = knowledge.read_current(conn, principal, item_id)
    except CubeError as exc:
        if exc.code not in ("FORBIDDEN", "NOT_FOUND"):
            raise
        return {"body": "", "knowledge_status": "unavailable"}
    return {"body": item["body"], "knowledge_status": "confirmed",
            "knowledge_ref": {k: item[k] for k in ("item_id", "version_id", "version_no", "content_hash")}}

def _task_input_key(value: Any) -> str | None:
    if not isinstance(value, dict) or value.get("kind") != "capability":
        return None
    key = value.get("stable_key") or value.get("id")
    return key.strip() if isinstance(key, str) else ""


def resolve_for_task(conn: Any, principal: Principal, stable_key: str,
                     *, lock: bool = False) -> dict:
    """校验同企业当前可用能力，保留可复核的任务依据。"""
    rows = conn.execute(text(
        f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o AND stable_key=:key"
        + (" FOR SHARE" if lock else "")
    ), {"o": principal.organization_id, "key": stable_key}).fetchmany(2)
    legacy_by_id = False
    if not rows and stable_key:
        # 老能力件 stable_key 可能为空：允许按 capability_id 兼容引用（任意原 ID），
        # 仅认本企业、stable_key IS NULL 的旧行；不重建、不批量回填、不改原 ID/正文。
        legacy = conn.execute(text(
            f"SELECT {_COLUMNS} FROM capabilities WHERE organization_id=:o "
            "AND capability_id=:id AND stable_key IS NULL"
            + (" FOR SHARE" if lock else "")
        ), {"o": principal.organization_id, "id": stable_key}).one_or_none()
        if legacy is not None:
            rows = [legacy]
            legacy_by_id = True
    if not rows:
        raise CubeError("NOT_FOUND", f"任务引用的能力件 {stable_key or '（空键）'} 不存在")
    if len(rows) > 1:
        raise CubeError("CONFLICT", f"任务引用的能力键 {stable_key} 在本企业不唯一")
    row = rows[0]
    if not row.active:
        raise CubeError("INVALID_TRANSITION", f"任务引用的能力件 {stable_key} 已停用")
    result = {"stable_key": stable_key, "source": "platform" if row.platform_code else "enterprise",
              "capability_id": row.capability_id, "title": row.title, "version": row.version}
    if legacy_by_id:
        result["legacy_stable_key_null"] = True
    if row.knowledge_item_id:
        item = knowledge.read_current(conn, principal, row.knowledge_item_id)
        return result | {"knowledge_ref": {
            key: item[key] for key in ("item_id", "version_id", "version_no", "content_hash")
        }}
    return result | {"body": row.body, "content_hash": sha256(row.body.encode()).hexdigest()}


def _task_bindings(conn: Any, principal: Principal, task_id: str,
                   requirements_version: int) -> dict:
    detail = conn.execute(text(
        "SELECT detail FROM audit_events WHERE organization_id=:o AND target_id=:t "
        "AND action='bind_task_capabilities' AND (detail->>'requirements_version')::int <= :v "
        "ORDER BY (detail->>'requirements_version')::int DESC LIMIT 1"
    ), {"o": principal.organization_id, "t": task_id, "v": requirements_version}).scalar_one_or_none()
    return detail["bindings"] if detail else {}


def freeze_task_inputs(conn: Any, principal: Principal, task_id: str,
                       inputs: list, requirements_version: int = 1) -> None:
    """已有任务版本审计记录用途，草案和模板仍只保留能力引用键。"""
    # required 是业务显式声明的「必要能力」；旧任务/未声明的一律不升级为硬门禁。
    keys: dict[str, bool] = {}
    for item in inputs:
        key = _task_input_key(item)
        if key is None:
            continue
        keys.setdefault(key, False)
        if isinstance(item, dict) and item.get("required") is True:
            keys[key] = True
    previous = (_task_bindings(conn, principal, task_id, requirements_version - 1)
                if requirements_version > 1 else {})
    if not keys and not previous:
        return
    bindings = {}
    for key in sorted(keys):
        base = dict(previous[key]) if key in previous else resolve_for_task(conn, principal, key, lock=True)
        if keys[key]:
            base["required"] = True
        else:
            base.pop("required", None)
        bindings[key] = base
    audit(conn, principal, "bind_task_capabilities", task_id,
          {"requirements_version": requirements_version, "bindings": bindings})


def _visible_basis(conn: Any, principal: Principal, snapshot: dict) -> dict:
    knowledge_ref = snapshot.get("knowledge_ref")
    if not knowledge_ref:
        return snapshot | {"status": "recorded"}
    try:
        body = knowledge.read_task_basis(
            conn, principal, knowledge_ref["item_id"], knowledge_ref["version_id"],
            knowledge_ref["content_hash"],
        )
    except CubeError as exc:
        if exc.code not in ("FORBIDDEN", "NOT_FOUND"):
            raise
        return {"status": "unavailable", "stable_key": snapshot["stable_key"],
                "version": snapshot["version"], "source": snapshot["source"]}
    return snapshot | {"body": body, "status": "recorded"}


def task_capability_uses(conn: Any, principal: Principal, task_id: str,
                         requirements_version: int, *, include_body: bool = True) -> list[dict]:
    bindings = _task_bindings(conn, principal, task_id, requirements_version)
    uses = [_visible_basis(conn, principal, bindings[key]) for key in sorted(bindings)]
    if include_body:
        return uses
    return [{key: value for key, value in use.items() if key != "body"} for use in uses]


def task_inputs(conn: Any, principal: Principal, task_id: str,
                inputs: list, requirements_version: int) -> list:
    if not any(_task_input_key(item) is not None for item in inputs):
        return inputs
    bindings = _task_bindings(conn, principal, task_id, requirements_version)
    required_now = {_task_input_key(item) for item in inputs
                    if _task_input_key(item) is not None
                    and isinstance(item, dict) and item.get("required") is True}
    readiness = {x["stable_key"]: x for x in task_capability_readiness(
        conn, principal, task_id, requirements_version, inputs=inputs, include_body=False)}
    result = []
    for item in inputs:
        key = _task_input_key(item)
        if key is None:
            result.append(item)
            continue
        use = (_visible_basis(conn, principal, bindings[key]) if key in bindings
               else {"status": "unrecorded", "stable_key": key})
        if key in required_now and key in bindings and not bindings[key].get("required"):
            use = dict(use) | {"required": True}
        result.append(item | {"capability_use": use,
                              "capability_readiness": readiness.get(key)})
    return result


# ---------------------------------------------------------------- 能力可用性与实际使用依据

def _binding_fingerprint(binding: dict) -> str | None:
    ref = binding.get("knowledge_ref")
    if isinstance(ref, dict) and ref.get("content_hash"):
        return ref["content_hash"]
    return binding.get("content_hash")


def _availability(conn: Any, principal: Principal, key: str, binding: dict) -> dict:
    """按当前状态实时核能力是否可读可用；不能拿旧快照冒充仍可用。"""
    row = None
    capability_id = binding.get("capability_id")
    if capability_id:
        row = conn.execute(text(
            "SELECT capability_id, title, active, version, stable_key FROM capabilities "
            "WHERE organization_id=:o AND capability_id=:id"
        ), {"o": principal.organization_id, "id": capability_id}).one_or_none()
    if row is None:
        row = conn.execute(text(
            "SELECT capability_id, title, active, version, stable_key FROM capabilities "
            "WHERE organization_id=:o AND stable_key=:key"
        ), {"o": principal.organization_id, "key": key}).one_or_none()
    if row is None:
        return {"status": "missing", "available": False,
                "reason": f"能力件 {key} 在当前企业已不存在"}
    if not row.active:
        return {"status": "disabled", "available": False,
                "reason": f"能力件《{row.title}》已停用"}
    ref = binding.get("knowledge_ref")
    if isinstance(ref, dict):
        try:
            knowledge.read_task_basis(conn, principal, ref["item_id"],
                                      ref["version_id"], ref["content_hash"])
        except CubeError as exc:
            if exc.code in ("FORBIDDEN", "NOT_FOUND"):
                return {"status": "knowledge_unavailable", "available": False,
                        "reason": f"能力件《{row.title}》引用的知识当前不可读（{exc.code}）"}
            raise
    return {"status": "available", "available": True, "reason": None,
            "current_version": row.version, "active": True}


def task_capability_readiness(conn: Any, principal: Principal, task_id: str,
                              requirements_version: int, *, inputs: list | None = None,
                              include_body: bool = False) -> list[dict]:
    """领取/提交/审核读同一份：绑定快照 + 当前可读可用状态。"""
    bindings = _task_bindings(conn, principal, task_id, requirements_version)
    required_now = {
        _task_input_key(item) for item in (inputs or [])
        if _task_input_key(item) is not None and isinstance(item, dict)
        and item.get("required") is True
    }
    entries: list[dict] = []
    for key in sorted(set(bindings) | required_now):
        binding = dict(bindings.get(key) or {"stable_key": key})
        required = bool(binding.get("required")) or key in required_now
        if binding.get("version") is None:
            entry = binding | {"stable_key": key, "required": required, "status": "unrecorded",
                               "available": False, "reason": "任务缺少该能力的冻结绑定记录"}
        else:
            visible = _visible_basis(conn, principal, binding)
            entry = (dict(visible) if isinstance(visible, dict) else {}) | _availability(
                conn, principal, key, binding)
            entry["required"] = required
            entry.setdefault("stable_key", key)
        if not include_body:
            entry.pop("body", None)
        entries.append(entry)
    return entries


def assert_required_capabilities_ready(conn: Any, principal: Principal, task_id: str,
                                       requirements_version: int, inputs: list) -> list[dict]:
    entries = task_capability_readiness(conn, principal, task_id, requirements_version,
                                        inputs=inputs, include_body=False)
    bad = [e for e in entries if e.get("required") and not e.get("available")]
    if bad:
        listed = "；".join(
            f"{e.get('stable_key')}《{e.get('title') or ''}》：{e.get('reason') or e.get('status')}"
            for e in bad
        )
        raise CubeError(
            "CAPABILITY_UNAVAILABLE",
            "必要能力当前不可用，不能领取或提交：" + listed +
            "。请先请管理员恢复启用/授权，或在任务上提问、申请变更；处理准备项期间不要交付最终成果。",
        )
    return entries


_USAGE_STATUSES = ("used", "not_used", "blocked")


def normalize_usage_declarations(declarations: Any) -> list[dict]:
    """校验调用方声明的实际使用依据。声明是宿主自报，平台不把它冒充成已证实。"""
    if declarations is None:
        return []
    if not isinstance(declarations, list):
        raise CubeError("INVALID_ARGUMENT", "capability_uses 必须是数组")
    if len(declarations) > 50:
        raise CubeError("INVALID_ARGUMENT", "capability_uses 一次最多 50 项")
    out: list[dict] = []
    seen: set[str] = set()
    for idx, raw in enumerate(declarations):
        where = f"capability_uses[{idx}]"
        if not isinstance(raw, dict):
            raise CubeError("INVALID_ARGUMENT", f"{where} 必须是对象")
        key = str(raw.get("stable_key") or "").strip()
        if not key:
            raise CubeError("INVALID_ARGUMENT", f"{where} 缺 stable_key（能力稳定键）")
        if key in seen:
            raise CubeError("CONFLICT", f"{where} 重复声明能力 {key}；同一能力一次提交只记一条")
        seen.add(key)
        status = str(raw.get("status") or "").strip()
        if status not in _USAGE_STATUSES:
            raise CubeError("INVALID_ARGUMENT",
                            f"{where} 的 status 只能是 used（已实际使用）/ not_used（可选未用）/ blocked（受阻），收到「{status}」")
        summary = str(raw.get("summary") or "").strip()
        reason = str(raw.get("reason") or "").strip()
        if status == "used" and not summary:
            raise CubeError("INVALID_ARGUMENT",
                            f"{where} 标为 used 时必须在 summary 写明成果里哪一处体现了这项能力，不能只写「我用了」")
        if status in ("not_used", "blocked") and not (reason or summary):
            raise CubeError("INVALID_ARGUMENT",
                            f"{where} 标为 {status} 时必须写明原因（可选能力为何没用、或受什么阻塞）")
        ev = raw.get("evidence_ids") or []
        if isinstance(ev, str):
            ev = [ev]
        if not isinstance(ev, list) or any(not isinstance(x, str) or not x.strip() for x in ev):
            raise CubeError("INVALID_ARGUMENT", f"{where} 的 evidence_ids 必须是字符串数组")
        ev = list(dict.fromkeys(x.strip() for x in ev))
        if len(ev) > 20:
            raise CubeError("INVALID_ARGUMENT", f"{where} 的 evidence_ids 最多 20 个")
        version = raw.get("version")
        if version is not None:
            try:
                version = int(version)
            except (TypeError, ValueError):
                raise CubeError("INVALID_ARGUMENT", f"{where} 的 version 必须是整数")
        content_hash = raw.get("content_hash")
        if content_hash is not None and not isinstance(content_hash, str):
            raise CubeError("INVALID_ARGUMENT", f"{where} 的 content_hash 必须是字符串")
        if status == "used":
            # 「用了哪个版本/哪份正文」由执行人显式声明并核，不能省掉后由服务端回填绑定值冒充用版证据。
            if version is None:
                raise CubeError("INVALID_ARGUMENT",
                                f"{where} 标为 used 必须写实际使用的 version（该能力的绑定版本号，从 get_task.capability_readiness 读）")
            if not content_hash or not content_hash.strip():
                raise CubeError("INVALID_ARGUMENT",
                                f"{where} 标为 used 必须写实际使用的 content_hash（该绑定版本的正文/知识指纹，从 get_task.capability_readiness 读）")
            content_hash = content_hash.strip()
        out.append({"stable_key": key, "status": status, "summary": summary,
                    "reason": reason, "evidence_ids": ev, "version": version,
                    "content_hash": content_hash})
    return out


def preflight_capability_usage(conn: Any, principal: Principal, task_id: str,
                               requirements_version: int, inputs: list,
                               declarations: Any) -> list[dict]:
    """提交前核：必需能力可用且声明实际使用；反例在落库/写文件前拦住。"""
    items = normalize_usage_declarations(declarations)
    bindings = _task_bindings(conn, principal, task_id, requirements_version)
    required_now = {
        _task_input_key(item) for item in (inputs or [])
        if _task_input_key(item) is not None and isinstance(item, dict)
        and item.get("required") is True
    }
    required_keys = {k for k, b in bindings.items() if b.get("required")} | (required_now - set(bindings))
    by_key = {item["stable_key"]: item for item in items}
    for item in items:
        key = item["stable_key"]
        if key not in bindings:
            raise CubeError(
                "INVALID_ARGUMENT",
                f"能力 {key} 不在本任务已冻结的能力绑定中，不能记为已使用；"
                "普通文本输入或未绑定的能力不会被当作已装配。",
            )
        binding = bindings[key]
        bound_version = binding.get("version")
        bound_hash = _binding_fingerprint(binding)
        if item["status"] == "used":
            if bound_version is None or not bound_hash:
                raise CubeError("CAPABILITY_UNAVAILABLE",
                                f"能力 {key} 缺少可核的冻结版本或正文指纹，不能声明已实际使用。")
            if item["version"] is None or int(item["version"]) != int(bound_version):
                raise CubeError(
                    "VERSION_CONFLICT",
                    f"能力 {key} 的使用版本 v{item['version']} 与任务绑定的 v{bound_version} 不一致；"
                    "请按任务冻结的版本使用，不能拿其他版本或自报版本充数。",
                )
            if not item["content_hash"] or item["content_hash"] != bound_hash:
                raise CubeError(
                    "VERSION_CONFLICT",
                    f"能力 {key} 的正文指纹与任务绑定版本不一致，不能记为已使用。",
                )
        for eid in item["evidence_ids"]:
            row = conn.execute(text(
                "SELECT e.evidence_id, e.organization_id, e.uploaded_by, "
                "(SELECT 1 FROM submissions s WHERE s.task_id=:t AND s.evidence_id=e.evidence_id LIMIT 1) AS same_task "
                "FROM evidence_objects e WHERE e.evidence_id=:e"
            ), {"e": eid, "t": task_id}).one_or_none()
            if row is None or row.organization_id != principal.organization_id:
                raise CubeError("FORBIDDEN", f"使用依据证据 {eid} 不存在或不属于本企业")
            # 附加引用只认本任务已提交过的原件；本次成果原件由服务端在落库时自动绑定 primary_evidence_id。
            # 这样不能拿本人其他项目的上传件或别人材料冒充本次使用依据。
            if row.same_task is None:
                raise CubeError("FORBIDDEN",
                                f"使用依据证据 {eid} 不是本任务已提交的原件；请只提交本次成果，或引用本任务历史提交的原件")
        if item["status"] == "used":
            av = _availability(conn, principal, key, binding)
            if not av.get("available"):
                raise CubeError("CAPABILITY_UNAVAILABLE",
                                f"能力 {key} 当前不可用（{av.get('reason')}），不能声明已实际使用；"
                                "请先处理启用/授权/可读性，或如实标为 blocked 并说明原因")
    missing: list[str] = []
    not_used: list[str] = []
    for key in sorted(required_keys):
        item = by_key.get(key)
        title = bindings.get(key, {}).get("title") or key
        if item is None:
            missing.append(f"{key}《{title}》")
        elif item["status"] != "used":
            not_used.append(f"{key}《{title}》({item['status']})")
    if missing or not_used:
        parts = []
        if missing:
            parts.append("缺少实际使用声明：" + "、".join(missing))
        if not_used:
            parts.append("必要能力却未标为 actual used：" + "、".join(not_used))
        raise CubeError(
            "CAPABILITY_USE_MISSING",
            "本任务绑定了必要能力，提交前必须提交每项必要能力的实际使用依据。"
            + "；".join(parts) + "。请在 capability_uses 里为每项写明 status=used、summary（成果里怎么体现）及可核的成果引用。"
            "只是读过版本、工位挂载或绑定快照都不等于实际应用。",
        )
    assert_required_capabilities_ready(conn, principal, task_id, requirements_version, inputs)
    return items


def attach_submission_capability_usage(conn: Any, principal: Principal, task_id: str,
                                       requirements_version: int, submission_id: str,
                                       evidence_id: str, declarations: list[dict]) -> None:
    """把已校验的声明记到审/审计事件上，与成果关联；不新建第二套事实表。"""
    bindings = _task_bindings(conn, principal, task_id, requirements_version)
    for item in declarations:
        binding = bindings.get(item["stable_key"]) or {}
        detail = {
            "task_id": task_id, "submission_id": submission_id,
            "requirements_version": requirements_version,
            "executed_by": principal.actor_id, "delegation_id": principal.delegation_id,
            "stable_key": item["stable_key"],
            "capability_id": binding.get("capability_id"),
            "title": binding.get("title"),
            "source": binding.get("source"),
            "bound_version": binding.get("version"),
            "bound_fingerprint": _binding_fingerprint(binding),
            "declared_version": item["version"],
            "declared_content_hash": item["content_hash"],
            "status": item["status"],
            "summary": item["summary"], "reason": item["reason"],
            "evidence_ids": list(dict.fromkeys(
                (item["evidence_ids"] + ([evidence_id] if item["status"] == "used" else [])))),
            "primary_evidence_id": evidence_id,
            # 平台看不到外部宿主的实际调用过程；此处仅登记本次执行人自报 + 可核成果引用。
            "evidence_level": "host_reported", "platform_observed": False,
        }
        audit(conn, principal, "use_task_capability", submission_id, detail)


def submission_capability_records(conn: Any, principal: Principal, submission_id: str) -> list[dict]:
    rows = conn.execute(text(
        "SELECT audit_id, actor_id, detail, created_at FROM audit_events "
        "WHERE organization_id=:o AND action='use_task_capability' AND target_id=:s "
        "ORDER BY created_at, audit_id"
    ), {"o": principal.organization_id, "s": submission_id}).all()
    out = []
    for r in rows:
        detail = dict(r.detail or {})
        detail.update({"audit_id": r.audit_id, "recorded_by": r.actor_id,
                       "recorded_at": r.created_at.isoformat() if r.created_at else None})
        out.append(detail)
    return out


def required_usage_gaps(conn: Any, principal: Principal, task_id: str,
                        requirements_version: int, submission_id: str,
                        submitted_by: str, inputs: list | None = None) -> list[str]:
    """审核前复核：必要能力是否都有本人提交、对应该版本的 used 记录。"""
    bindings = _task_bindings(conn, principal, task_id, requirements_version)
    required_now = {
        _task_input_key(item) for item in (inputs or [])
        if _task_input_key(item) is not None and isinstance(item, dict)
        and item.get("required") is True
    }
    required = {k for k, b in bindings.items() if b.get("required")} | (required_now - set(bindings))
    if not required:
        return []
    records = {r.get("stable_key"): r for r in submission_capability_records(conn, principal, submission_id)}
    gaps: list[str] = []
    for key in sorted(required):
        b = bindings.get(key) or {}
        rec = records.get(key)
        if rec is None:
            gaps.append(f"{key}《{b.get('title') or ''}》没有随本次成果提交实际使用依据")
            continue
        if rec.get("status") != "used" or not str(rec.get("summary") or "").strip():
            gaps.append(f"{key} 的使用状态是 {rec.get('status')}，未证明实际使用")
        if rec.get("executed_by") != submitted_by:
            gaps.append(f"{key} 的使用记录不是本次提交人登记，身份不一致")
        if int(rec.get("bound_version") or -1) != int(b.get("version") or -2):
            gaps.append(f"{key} 的使用记录版本与任务绑定版本不一致")
        if rec.get("bound_fingerprint") != _binding_fingerprint(b):
            gaps.append(f"{key} 的使用记录正文指纹与任务绑定版本不一致")
        if rec.get("declared_version") != rec.get("bound_version") or rec.get("declared_content_hash") != rec.get("bound_fingerprint"):
            gaps.append(f"{key} 的使用记录缺少执行人显式声明的版本/正文指纹，或声明值与绑定不一致")
        if rec.get("requirements_version") != requirements_version:
            gaps.append(f"{key} 的使用记录对应了其他要求版本")
        if not rec.get("evidence_ids"):
            gaps.append(f"{key} 的使用记录没有可核的成果引用")
    return gaps
