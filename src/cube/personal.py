"""本人空间。复用私有便签和真人身份，个人待办独立于项目任务。"""
from __future__ import annotations

from typing import Any

from sqlalchemy import text

from .auth import CubeError, Principal, audit, new_id


def _require_human(principal: Principal) -> None:
    if principal.kind != "human":
        raise CubeError("FORBIDDEN", "个人空间归真人本人，请用他本人已授权的连接访问")


def lock_owner(conn: Any, principal: Principal) -> None:
    _require_human(principal)
    active = conn.execute(text(
        "SELECT active FROM actors WHERE actor_id=:a AND organization_id=:o "
        "AND deleted_at IS NULL FOR UPDATE"
    ), {"a": principal.actor_id, "o": principal.organization_id}).scalar_one_or_none()
    if not active:
        raise CubeError("FORBIDDEN", "当前真人身份已停用或删除")


def _space(conn: Any, principal: Principal) -> dict | None:
    row = conn.execute(text(
        "SELECT space_id, space_type, name, owner_actor_id, project_id FROM knowledge_spaces "
        "WHERE organization_id=:o AND owner_actor_id=:a AND space_type='personal' "
        "ORDER BY created_at, space_id LIMIT 1"
    ), {"a": principal.actor_id, "o": principal.organization_id}).mappings().one_or_none()
    return dict(row) if row else None


def ensure_space(conn: Any, principal: Principal, name: str = "个人空间") -> dict:
    lock_owner(conn, principal)
    current = _space(conn, principal)
    if current is not None:
        return current | {"created": False}
    space_id = new_id("kspace")
    conn.execute(text(
        "INSERT INTO knowledge_spaces (space_id, organization_id, space_type, owner_actor_id, name) "
        "VALUES (:s,:o,'personal',:a,:n)"
    ), {"s": space_id, "o": principal.organization_id, "a": principal.actor_id, "n": name})
    audit(conn, principal, "create_personal_space", space_id)
    return {"space_id": space_id, "space_type": "personal", "name": name,
            "owner_actor_id": principal.actor_id, "project_id": None, "created": True}


def read_space(conn: Any, principal: Principal, query: str = "") -> dict:
    _require_human(principal)
    space = _space(conn, principal)
    params = {"a": principal.actor_id, "q": query.strip()}
    notes = conn.execute(text(
        "SELECT note_id, title, content, version FROM personal_notes "
        "WHERE owner_actor_id=:a AND (strpos(lower(title),lower(:q)) > 0 "
        "OR strpos(lower(content),lower(:q)) > 0 OR :q='') "
        "ORDER BY updated_at DESC NULLS LAST, created_at DESC, note_id"
    ), params).mappings().all()
    todos = conn.execute(text(
        "SELECT todo_id, title, done, version FROM personal_todos "
        "WHERE space_id=:s ORDER BY done, created_at DESC, todo_id"
    ), {"s": space["space_id"] if space else None}).mappings().all()
    return {"space": space, "knowledge": [dict(n) for n in notes], "todos": [dict(t) for t in todos]}


def _note(conn: Any, principal: Principal, note_id: str) -> Any:
    row = conn.execute(text(
        "SELECT note_id, title, content, version FROM personal_notes "
        "WHERE note_id=:n AND owner_actor_id=:a"
    ), {"n": note_id, "a": principal.actor_id}).mappings().one_or_none()
    if row is None:
        raise CubeError("NOT_FOUND", "个人知识不存在")
    return row


def read_knowledge(conn: Any, principal: Principal, note_id: str) -> dict:
    _require_human(principal)
    return dict(_note(conn, principal, note_id))


def save_knowledge(conn: Any, principal: Principal, title: str, content: str,
                   note_id: str | None = None, expected_version: int | None = None) -> dict:
    from .service import save_my_note

    _require_human(principal)
    if len(content) > 64000:
        raise CubeError("INVALID_ARGUMENT", "个人知识正文最多 64000 字")
    return save_my_note(conn, principal, content, note_id, title, expected_version)


def delete_knowledge(conn: Any, principal: Principal, note_id: str) -> dict:
    from .service import delete_my_note

    _require_human(principal)
    return delete_my_note(conn, principal, note_id)


def save_todo(conn: Any, principal: Principal, title: str, todo_id: str | None = None,
              done: bool | None = None, expected_version: int | None = None) -> dict:
    title = title.strip()
    if not title or len(title) > 200:
        raise CubeError("INVALID_ARGUMENT", "个人待办标题应为 1–200 字")
    space = ensure_space(conn, principal)
    params = {"s": space["space_id"], "t": todo_id or new_id("ptodo"), "title": title, "done": done}
    if todo_id:
        version = conn.execute(text(
            "SELECT version FROM personal_todos WHERE todo_id=:t AND space_id=:s"
        ), params).scalar_one_or_none()
        if version is None:
            raise CubeError("NOT_FOUND", "个人待办不存在")
        if expected_version is not None and version != expected_version:
            raise CubeError("VERSION_CONFLICT", "待办已有更新，请重新读取后再保存")
        version, done = conn.execute(text(
            "UPDATE personal_todos SET title=:title, done=COALESCE(:done, done), "
            "version=version+1, updated_at=now() "
            "WHERE todo_id=:t AND space_id=:s RETURNING version, done"
        ), params).one()
    else:
        done = params["done"] = bool(done)
        conn.execute(text(
            "INSERT INTO personal_todos (todo_id, space_id, title, done) VALUES (:t,:s,:title,:done)"
        ), params)
        version = 1
    audit(conn, principal, "save_personal_todo", params["t"], {"version": version})
    return {"todo_id": params["t"], "title": title, "done": done, "version": version}


def delete_todo(conn: Any, principal: Principal, todo_id: str) -> dict:
    lock_owner(conn, principal)
    space = _space(conn, principal)
    deleted = conn.execute(text(
        "DELETE FROM personal_todos WHERE todo_id=:t AND space_id=:s RETURNING todo_id"
    ), {"t": todo_id, "s": space["space_id"] if space else None}).scalar_one_or_none()
    if deleted is None:
        raise CubeError("NOT_FOUND", "个人待办不存在")
    audit(conn, principal, "delete_personal_todo", todo_id)
    return {"todo_id": todo_id, "deleted": True}


def propose_from_personal(conn: Any, principal: Principal, note_id: str, space_id: str,
                          source: str, idempotency_key: str | None = None) -> dict:
    from . import knowledge

    lock_owner(conn, principal)
    note = _note(conn, principal, note_id)
    source = source.strip()
    if not source:
        raise CubeError("INVALID_ARGUMENT", "请填写供知识审核者核对的公开来源")
    # 选定公开去向后，只把当前内容用既有流程提交成候选。
    # 个人条目 ID 及私有版本仍只由本人系统追溯。
    result = knowledge.propose_candidate(
        conn, principal, space_id, note["title"], note["content"], source,
        idempotency_key=idempotency_key, shared_destination_only=True,
    )
    audit(conn, principal, "submit_personal_knowledge", note_id,
          {"private_version": note["version"], "proposal_id": result["version_id"]})
    return result


def delete_employee_space(conn: Any, organization_id: str, actor_id: str) -> int:
    """随既有员工软删除清理私有数据。公司/项目知识和身份审计仍保留。"""
    return conn.execute(text(
        "DELETE FROM knowledge_spaces WHERE organization_id=:o AND owner_actor_id=:a "
        "AND space_type='personal'"
    ), {"o": organization_id, "a": actor_id}).rowcount
