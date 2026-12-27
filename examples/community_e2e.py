#!/usr/bin/env python3
"""计划魔方社区版 真实运行闭环示例（干净环境、虚构组织、无生产数据）。
需先设置 CUBE_DATABASE_URL / CUBE_TOKEN_PEPPER / CUBE_EVIDENCE_ROOT 指向独立测试库。
从零创建组织、工位、能力、任务、独立评审、知识确认；经 HTTP + 真实 MCP 完成并打印 COMMUNITY_E2E_PASS。
"""
from __future__ import annotations
import asyncio, hashlib, io, json, os, re, secrets, subprocess, sys, tempfile, time, uuid
from contextlib import redirect_stdout
from pathlib import Path
import httpx2
from mcp.client.streamable_http import streamable_http_client
from mcp.client.session import ClientSession
ROOT = Path(__file__).resolve().parents[1]
for _l in (ROOT / '.env').read_text(encoding='utf-8').splitlines():
    if '=' in _l and not _l.lstrip().startswith('#'):
        _k, _v = _l.split('=', 1); os.environ.setdefault(_k.strip(), _v.strip())
sys.path.insert(0, str(ROOT / "src"))
PORT = int(os.environ.get("COMMUNITY_E2E_PORT", "18961"))
MCP_PORT = int(os.environ.get("COMMUNITY_E2E_MCP_PORT", "18962"))
BASE = f"http://127.0.0.1:{PORT}"
OUT = []
def log(name, value):
    OUT.append({"step": name, "value": value}); print("STEP", name, str(value)[:240], flush=True)
def admin_token():
    from cube.cli import bootstrap_admin
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = bootstrap_admin(os.environ["COMMUNITY_ADMIN_ACTOR"], os.environ["COMMUNITY_ORG_ID"])
    assert rc == 0, buf.getvalue()
    m = re.search(r"^[A-Za-z0-9_-]{30,}$", buf.getvalue(), re.M)
    assert m, buf.getvalue()
    return m.group(0)
async def mcp_call(token, tool, args):
    hc = httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, timeout=60)
    async with streamable_http_client(BASE + "/mcp", http_client=hc) as (rd, wr):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            res = await s.call_tool(tool, args)
            if getattr(res, "structured_content", None): return res.structured_content
            if getattr(res, "content", None):
                try: return json.loads(res.content[0].text)
                except Exception: return {"raw": res.content[0].text}
            return {}
async def main():
    org = os.environ.get("COMMUNITY_ORG_ID", "demo-community-" + uuid.uuid4().hex[:6])
    admin_actor = os.environ.get("COMMUNITY_ADMIN_ACTOR", "demo-admin-" + uuid.uuid4().hex[:6])
    os.environ["COMMUNITY_ORG_ID"] = org; os.environ["COMMUNITY_ADMIN_ACTOR"] = admin_actor
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), CUBE_MCP_PORT=str(MCP_PORT),
               CUBE_ALLOWED_ORIGINS=BASE, CUBE_MCP_ALLOWED_ORIGINS=BASE,
               CUBE_MCP_ALLOWED_HOSTS="127.0.0.1,localhost", CUBE_COOKIE_SECURE="false",
               CUBE_DEV_INSECURE_COOKIE="1")
    init = [sys.executable, str(ROOT / "scripts/init_instance.py"), "--org-id", org,
            "--org-name", "Demo Org", "--admin-actor", admin_actor, "--admin-name", "Demo Admin"]
    r = subprocess.run(init, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
    log("init_instance", r.stdout.strip())
    tok_admin = admin_token()
    log("bootstrap_admin", {"actor": admin_actor, "org": org, "token_len": len(tok_admin)})
    HA = {"Authorization": "Bearer " + tok_admin}
    _tmp = Path(tempfile.gettempdir())
    _server_log = _tmp / "community-e2e-server.log"
    logf = open(_server_log, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "cube.app:app", "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=str(ROOT), env=env, stdout=logf, stderr=logf)
    try:
        for _ in range(60):
            try:
                rr = httpx2.get(BASE + "/health", timeout=2)
                if rr.status_code == 200: break
            except Exception: pass
            time.sleep(1)
        else: raise RuntimeError("server not healthy: " + _server_log.read_text(encoding="utf-8", errors="replace")[-800:])
        log("health", rr.json())
        c = httpx2.Client(base_url=BASE, timeout=30, headers={"Origin": BASE})
        # 临时网页管理员账号（随机强口令，首次登录强制改密；示例不打印口令）
        from cube.accounts import create_human_account, validate_password
        from cube.auth import Principal
        from cube.store import get_engine, transaction
        admin_login = 'community-admin-' + uuid.uuid4().hex[:6]
        pw1 = secrets.token_urlsafe(18) + 'A1!'
        pw2 = secrets.token_urlsafe(18) + 'B2!'
        validate_password(pw1); validate_password(pw2)
        with transaction(get_engine(os.environ['CUBE_DATABASE_URL'])) as conn:
            create_human_account(conn, Principal(actor_id='cli-bootstrap', organization_id=org, kind='system',
                is_admin=True), admin_actor, admin_login, pw1, browser_admin=True, must_change_pw=True)
        web = httpx2.Client(base_url=BASE, timeout=30, headers={"Origin": BASE})
        lg = web.post('/v1/auth/login', json={'login_name': admin_login, 'password': pw1})
        assert lg.status_code == 200, lg.text
        ch = web.post('/v1/auth/password', json={'old_password': pw1, 'new_password': pw2})
        assert ch.status_code == 200, ch.text
        lg2 = web.post('/v1/auth/login', json={'login_name': admin_login, 'password': pw2})
        assert lg2.status_code == 200, lg2.text
        web.cookies.update(lg2.cookies)
        log('web_admin_forced_change', {'must_change_pw': True, 'changed': True})
        # 创建虚构 AI 员工与非管理员令牌
        people = {}
        for name in ("planner", "executor", "reviewer", "knowledge_admin", "outsider"):
            e = web.post("/v1/setup/employees", json={"client_key": "e2e-" + name, "name": name, "kind": "agent"})
            assert e.status_code == 200, e.text
            aid = e.json()["actor_id"]; people[name] = aid
            cr = c.post("/v1/credentials", headers=HA, json={"actor_id": aid, "connection_name": "community-e2e"})
            assert cr.status_code == 200, cr.text
            people[name + "_token"] = cr.json()["token"]
        log("employees", {k: v for k, v in people.items() if not k.endswith("_token")})
        # 权限隔离：外部无凭据 / 错组织不得访问
        assert c.get("/v1/my/identity").status_code == 401
        assert c.get("/v1/capabilities", headers={"Authorization": "Bearer " + people["outsider_token"]}).status_code == 403
        log("unauthorized_denied", True)
        # 工位与挂能力
        ws = web.post("/v1/workstations", json={"name": "Demo Workstation", "responsibility": "示例执行", "work_standard": "按合同执行"})
        assert ws.status_code == 200, ws.text; wsid = ws.json()["workstation_id"]
        for name in ("planner", "executor", "reviewer", "knowledge_admin"):
            a = web.post(f"/v1/workstations/{wsid}/assign", json={"actor_id": people[name]})
            assert a.status_code == 200, a.text
        cap = await mcp_call(tok_admin, "register_capability", {"stable_key": "demo.method",
            "capability_type": "method", "title": "示例专业方法", "body": "按示例合同逐条核对事实与验收标准后交付。"})
        assert cap.get("ok") is True and cap.get("created") is True, cap
        mount = await mcp_call(tok_admin, "mount_capability", {"workstation_id": wsid, "stable_key": "demo.method", "position": 10})
        assert mount.get("ok") is True and mount.get("changed") is True, mount
        capq = await mcp_call(tok_admin, "list_capabilities", {"stable_key": "demo.method"})
        assert capq["count"] == 1 and wsid in capq["capabilities"][0]["mounted_workstations"]
        log("capability_register_mount", {"capability_id": cap["capability_id"], "version": cap["version"], "workstation": wsid})
        # 计划草案 → 独立评审 → 授权确认 → 发布
        task = {"title": "示例任务：写一条可核验说明", "objective": "按合同交付 short memo",
                "requirements": ["使用 demo.method 能力", "事实与观点分开"], "acceptance": ["有正文与检查项结论"],
                "checklist": [{"body": "正文完成", "details": "正文完整可核对"}],
                "planned_end_date": "2026-12-31", "workstation_id": wsid,
                "assigned_actor_id": people["executor"], "reviewer_actor_id": people["reviewer"],
                "inputs": [{"kind": "capability", "stable_key": "demo.method", "required": True}]}
        payload = {"project_name": "Community Demo Project", "project_kind": "one_off",
                   "expected_end_date": "2026-12-31", "milestones": [{"name": "M1", "tasks": [task]}]}
        d = await mcp_call(people["planner_token"], "create_draft", {"scope": "s", "payload": payload})
        assert d.get("ok") is True and d.get("draft_id"), d; did = d["draft_id"]
        sr = await mcp_call(people["planner_token"], "set_draft_reviewer", {"draft_id": did, "reviewer_actor_id": people["reviewer"], "expected_version": 1})
        assert sr.get("ok") is True, sr
        lpr = await mcp_call(people["reviewer_token"], "list_plan_reviews", {"source_type": "project_draft", "source_id": did})
        cur = lpr["current"]; assert cur.get("version") and cur.get("content_hash")
        rp = await mcp_call(people["reviewer_token"], "review_plan", {"source_type": "project_draft", "source_id": did,
            "expected_version": cur["version"], "expected_hash": cur["content_hash"], "decision": "accept", "task_basis": [{"client_ref": "auto-1", "dependencies": "无前置依赖，独立执行", "inputs": "能力 demo.method v1 已登记并挂到示例工位，当前可读；执行人领取时冻结版本"}]})
        assert rp.get("ok") is True and rp.get("decision") == "accept", rp
        au = c.post(f"/v1/drafts/{did}/authorize", params={"expected_version": cur["version"]}, headers=HA); assert au.status_code == 200, au.text
        cf = c.post(f"/v1/drafts/{did}/confirm-assignment", params={"expected_version": cur["version"]}, headers=HA); assert cf.status_code == 200, cf.text
        pub = await mcp_call(people["planner_token"], "publish_project", {"draft_id": did, "idempotency_key": "e2e-pub-" + uuid.uuid4().hex[:8]})
        assert pub.get("ok") is True and pub.get("task_ids"), pub; tid = pub["task_ids"][0]
        log("plan_review_publish", {"draft_id": did, "project_id": pub.get("project_id"), "task_id": tid})
        # 领取 → 提交 → 能力依据 → 独立评审
        cl = await mcp_call(people["executor_token"], "claim_task", {"task_id": tid, "idempotency_key": "e2e-claim-" + uuid.uuid4().hex[:8]})
        assert cl.get("ok") is True and cl.get("status") == "in_progress", cl
        gt = await mcp_call(people["executor_token"], "get_task", {"task_id": tid})
        use = next((x for x in gt.get("inputs", []) if isinstance(x, dict) and x.get("stable_key") == "demo.method"), None)
        assert use and use.get("capability_use", {}).get("version") == 1 and "示例合同" in use["capability_use"].get("body", ""), use
        for item in gt.get('checklist', []):
            ck = await mcp_call(people['executor_token'], 'set_checklist_item', {'task_id': tid, 'checklist_id': item['checklist_id'], 'done': True, 'expected_requirements_version': 1})
            assert ck.get('ok') is True, ck
        pr = await mcp_call(people['executor_token'], 'save_task_progress', {'task_id': tid, 'note': '无沉淀：示例任务仅验证社区安装闭环；按示例专业方法逐条核对并交付说明。'})
        assert pr.get('ok') is True, pr
        ev = c.post("/v1/evidence", params={"filename": "demo.md"}, content="示例专业方法结论：按合同逐条核对，事实与观点分开。".encode(), headers={"Authorization": "Bearer " + people["executor_token"]})
        assert ev.status_code == 200, ev.text
        sub = await mcp_call(people["executor_token"], "submit_task_result", {"task_id": tid,
            "evidence_id": ev.json()["evidence_id"], "evidence_hash": ev.json()["content_hash"],
            "summary": "交付示例说明", "idempotency_key": "e2e-sub-" + uuid.uuid4().hex[:8], "capability_uses": [{"stable_key": "demo.method", "status": "used", "version": use["capability_use"]["version"], "content_hash": (use["capability_use"].get("content_hash") or next((x.get("content_hash") for x in gt.get("capability_readiness", []) if x.get("stable_key") == "demo.method"), None)), "summary": "按示例合同核对事实与验收标准"}]})
        assert sub.get("ok") is True and sub.get("submission_id"), sub
        sid = sub["submission_id"]
        content = await mcp_call(people["reviewer_token"], "read_submission_content", {"submission_id": sid})
        assert content.get("capability_uses") and content["capability_uses"][0]["stable_key"] == "demo.method", content
        assert content.get("capability_use_records")
        # 同链自审负例：执行人不能审自己的提交
        bad = await mcp_call(people["executor_token"], "review_submission", {"submission_id": sid, "decision": "accept",
            "expected_hash": content["evidence_hash"], "expected_version": content["evidence_version"]})
        assert bad.get("ok") is False and bad.get("error") == "FORBIDDEN", bad
        rev = await mcp_call(people["reviewer_token"], "review_submission", {"submission_id": sid, "decision": "accept",
            "expected_hash": content["evidence_hash"], "expected_version": content["evidence_version"], "reason": "按示例专业方法与合同核对通过"})
        assert rev.get("ok") is True and rev.get("decision") == "accept", rev
        log("task_mcp_closed_loop", {"submission_id": sid, "capability_version": content["capability_uses"][0]["version"], "review": rev["decision"]})
        # 知识空间与候选确认
        sp = await mcp_call(tok_admin, "create_knowledge_space", {"space_type": "company", "name": "Demo Company Knowledge"})
        assert sp.get("ok") is True and sp.get("space_id"), sp; spid = sp["space_id"]
        kg = await mcp_call(tok_admin, "grant_knowledge", {"target_actor": people["knowledge_admin"], "can_confirm": True, "space_id": spid})
        assert kg.get("ok") is True, kg
        kp = await mcp_call(people["planner_token"], "propose_task_learning", {"space_id": spid, "title": "示例经验",
            "body": "结论：先核合同再交付，示例经验待按实际场景复用。", "source": "示例任务 " + tid})
        assert kp.get("ok") is True and kp.get("version_id"), kp
        kid = kp["version_id"]
        kc = await mcp_call(people["knowledge_admin_token"], "confirm_task_learning", {"version_id": kid, "reason": "独立核对来源与合同一致，确认入库。"})
        assert kc.get("ok") is True and kc.get("status") == "confirmed", kc
        ks = await mcp_call(people["executor_token"], "search_authorized_knowledge", {"query": "示例经验"})
        assert any(h["item_id"] == kp["item_id"] for h in ks.get("hits", [])), ks
        log("knowledge_confirm_search", {"item_id": kp["item_id"], "version_id": kid})
        # 能力管理专责授权与撤销（不签新凭据）
        g = await mcp_call(tok_admin, "grant_capability_management", {"target_actor": people["knowledge_admin"], "reason": "community e2e scoped"})
        assert g.get("ok") is True and g.get("scope") == "capability_management_only", g
        scoped_list = await mcp_call(people["knowledge_admin_token"], "list_capabilities", {"stable_key": "demo.method"})
        assert scoped_list.get("ok") is True and scoped_list["count"] == 1
        self_grant = await mcp_call(people["knowledge_admin_token"], "grant_capability_management", {"target_actor": people["outsider"]})
        assert self_grant.get("ok") is False and self_grant.get("error") == "FORBIDDEN", self_grant
        rvk = await mcp_call(tok_admin, "revoke_capability_management", {"target_actor": people["knowledge_admin"], "reason": "community e2e revoke"})
        assert rvk.get("ok") is True and rvk["revoked"] >= 1, rvk
        after = await mcp_call(people["knowledge_admin_token"], "list_capabilities", {"stable_key": "demo.method"})
        assert after.get("ok") is False and after.get("error") == "FORBIDDEN", after
        log("scoped_grant_revoke", {"grant_id": g["grant_id"], "denied_after_revoke": True})
        # 合法周期调度与真实到期生成：建规则 → 宿主 runner 到期生成 → 新任务能力依据非空
        ms_list = await mcp_call(people["planner_token"], "list_project_milestones", {"project_id": pub["project_id"]})
        msid = (ms_list.get("milestones") or ms_list.get("items") or [])[0].get("milestone_id")
        assert msid, ms_list
        from datetime import datetime, timezone, timedelta
        due = datetime.now(timezone.utc) + timedelta(seconds=65)
        pspec = {"tasks": [{"client_ref": "nt-community-demo", "title": "周期示例任务：到期生成并核能力依据",
            "objective": "按周期合同交付可核验示例说明", "requirements": ["使用 demo.method 能力", "事实与观点分开"],
            "inputs": [{"kind": "capability", "stable_key": "demo.method", "required": True}],
            "acceptance": ["交付可核验示例说明"], "checklist": [{"body": "示例交付完成", "details": "正文可核对"}],
            "workstation_id": wsid, "responsible_actor_id": people["executor"], "reviewer_actor_id": people["reviewer"]}]}
        pw = await mcp_call(people["planner_token"], "create_periodic_work", {"project_id": pub["project_id"], "milestone_id": msid,
            "stable_key": "community-demo-periodic", "name": "社区示例周期规则", "rule": {"kind": "interval", "minutes": 60},
            "first_slot_at": due.isoformat(), "spec": pspec, "round_due_hours": 24})
        assert pw.get("ok") is True and pw.get("created") is True, pw
        # 到期前 runner 不得提前生成（真实时钟）
        pre = subprocess.run([sys.executable, str(ROOT / "scripts/periodic_runner.py")], env={**os.environ, "CUBE_PERIODIC_ORG": org}, capture_output=True, text=True)
        assert pre.returncode == 0 and "GEN" not in pre.stdout, pre.stdout + pre.stderr
        while True:
            left = due.timestamp() - time.time()
            if left <= 0: break
            time.sleep(min(max(left, 0.2), 5))
        post = subprocess.run([sys.executable, str(ROOT / "scripts/periodic_runner.py")], env={**os.environ, "CUBE_PERIODIC_ORG": org}, capture_output=True, text=True)
        assert post.returncode == 0 and "GEN" in post.stdout, post.stdout + post.stderr
        lt = await mcp_call(people["executor_token"], "list_my_tasks", {})
        def find_tasks(o):
            found = []
            if isinstance(o, dict):
                if o.get("task_id") and o.get("project_id") == pub["project_id"]:
                    found.append(o)
                for v in o.values(): found += find_tasks(v)
            elif isinstance(o, list):
                for v in o: found += find_tasks(v)
            return found
        generated = [x for x in {t["task_id"]: t for t in find_tasks(lt)}.values() if x.get("title", "").startswith("周期示例任务")]
        assert generated, lt
        gt2 = await mcp_call(people["executor_token"], "get_task", {"task_id": generated[0]["task_id"]})
        use2 = next((x for x in gt2.get("inputs", []) if isinstance(x, dict) and x.get("stable_key") == "demo.method"), None)
        assert use2 and use2.get("capability_use", {}).get("version") == 1 and "示例合同" in use2["capability_use"].get("body", ""), use2
        log("periodic_due_generation", {"work_id": pw["work_id"], "slot": due.isoformat(), "generated_task": generated[0]["task_id"],
            "capability_version": use2["capability_use"]["version"], "runner": post.stdout.strip().splitlines()[:2]})
        print("COMMUNITY_E2E_PASS", flush=True)
        Path(tempfile.gettempdir(), "community-e2e-result.json").write_text(json.dumps({"result": "COMMUNITY_E2E_PASS", "steps": OUT}, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except Exception: proc.kill()
        logf.close()
if __name__ == "__main__": asyncio.run(main())