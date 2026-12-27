"""HTTP 入口。只做装配；业务规则在 service.py。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from .api import router
from .config import load_settings, Settings
from .service import set_runtime_settings
from .store import get_engine, init_schema


def _expose_api_docs() -> bool:
    """默认不暴露 OpenAPI 文档。

    FastAPI 默认把 /docs 和 /openapi.json 无认证公开，那等于把**全部接口签名
    连同错误语义一起发出去**，凭据入口也在里面。这个服务是公网可达的
    （nginx 反代 /cube/），所以默认关掉；本地开发要调接口时显式打开。
    """
    return os.environ.get("CUBE_EXPOSE_API_DOCS", "").strip().lower() in ("1", "true", "yes")


def _locate_web_dir():
    """定位前端资源目录。

    原先固定用 `parents[2] / "web"`，那只在「源码目录布局」下成立：
    wheel / pip 安装后 cube 包在 site-packages 里，parents[2] 指到
    根本不是 web 目录，页面直接 404。实测踩到过。

    现在按顺序找，先用打包进 wheel 的包内资源，找不到再回退源码目录：

    1. cube/web            —— wheel 安装后的正常位置
    2. <src>/../web        —— 源码目录直接跑（开发机、原服务器部署）
    3. CUBE_WEB_DIR 显式指定 —— 非标准布局时的兜底
    """
    from pathlib import Path

    here = Path(__file__).resolve().parent

    # 1. 包内资源（wheel 安装）
    if (here / "web").is_dir():
        return here / "web"

    # 2. 源码目录布局
    src_layout = here.parents[1] / "web"
    if src_layout.is_dir():
        return src_layout

    # 3. 显式指定
    env_dir = os.environ.get("CUBE_WEB_DIR", "").strip()
    if env_dir:
        p = Path(env_dir).expanduser().resolve()
        if p.is_dir():
            return p

    # 都找不到：返回包内路径，让挂载判断走 is_dir() 为假的分支，
    # 服务照常起 API（健康检查可用），但页面会 404 而不是启动就崩。
    return here / "web"


def create_app(settings: "Settings | None" = None) -> FastAPI:
    settings = settings or load_settings()
    engine = get_engine(settings.database_url)
    # 迁移用独立连接（2026-11-27 最小权限改造）：
    # 运行时账号可以只有 DML 权限，DDL 交给有权限的迁移账号。
    # 没配 CUBE_MIGRATE_DATABASE_URL 时行为与以前完全一样。
    migrate_engine = None
    if settings.migrate_database_url:
        migrate_engine = get_engine(settings.migrate_database_url)
    init_schema(engine, migrate_engine)
    # 供「客户端内联成果时服务端代为登记证据」使用
    set_runtime_settings(settings)

    # ── MCP 端点：同一个服务自己的 /mcp 路径 ─────────────────────────
    # 接入指令里的地址是「看板地址 + /mcp」。**有反代的部署**由 nginx 把
    # /cube/mcp 转到独立 MCP 端口（既有合同，不动、也不写死端口）；
    # **没有反代的部署**（直接开端口访问）原来会 405——
    # 主应用只挂了业务路由和静态资源，根本没有 /mcp。
    # 这里把**同一份** MCP 端点挂到主应用的 /mcp 上：
    # 两种部署下「页面生成的原样完整指令」都能直接用同一套协议与同一套鉴权。
    # 不新造网关、不做厂商适配：独立 MCP 进程照旧照常跑。
    mcp_endpoint = None
    try:
        from . import mcp_server

        mcp_server.configure(settings, engine)
        mcp_endpoint = mcp_server.create_mcp_endpoint()
    except Exception as exc:  # pragma: no cover - MCP 依赖缺失时不拖垮看板
        print(f"[cube] MCP 端点未挂载到主应用：{exc!r}", flush=True)

    expose = _expose_api_docs()
    # 版本号同样从包内读，不写死——写死的那次出现过「代码已是 1.0.10、
    # /health 还报 1.0.9」，复测方无法凭这个判断线上跑的是哪一版。
    from . import __version__

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        # MCP SDK 的会话管理器是在 lifespan 里启动的：
        # 主应用挂了 /mcp 就必须自己进入它，否则 MCP 请求会失败。
        if mcp_endpoint is None:
            yield
            return
        async with mcp_endpoint.lifespan():
            yield

    app = FastAPI(
        title="计划魔方社区版 B01 服务端",
        version=__version__,
        docs_url="/docs" if expose else None,
        redoc_url="/redoc" if expose else None,
        openapi_url="/openapi.json" if expose else None,
        lifespan=_lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine

    # ── 压缩（2026-11-27 加）────────────────────────────────────
    # 实测：外网下载 413KB 的 app.js 要约 1 秒、161KB 的 style.css 约 1.5 秒，
    # 而且服务端一个字节都没压（响应头里没有 content-encoding）。
    # 老板感受到的"切页慢、刷新慢"，很大一块就是这个。
    # 文本资源 gzip 后通常只剩 1/4 左右，这里开 FastAPI 自带的 GZip。
    # 只压文本类（json/js/css/html/svg），不压图片视频——那些本来就压过了，
    # 再压一遍只是白烧 CPU。
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(
        GZipMiddleware,
        minimum_size=1024,      # 小于 1KB 的不值得压（头开销比省下的还多）
        compresslevel=6,        # 6 是速度与压缩率的常用折中，再高收益很小
    )

    # ── 静态资源的版本化 + 不缓存 ────────────────────────────────
    # 实测踩到过两次同一个坑：服务端已部署新版本、服务器文件与公网返回都是新的，
    # 页面却仍在跑旧 app.js，新加的功能死活不出现。
    # 只加 Cache-Control 不够——浏览器仍可能用内存缓存，得靠用户手动强刷。
    # 根治办法是让 URL 随文件内容变：内容改了，URL 就不同，缓存自然失效。
    from pathlib import Path as _P

    _web_dir = _locate_web_dir()

    def _stamp(name: str) -> str:
        f = _web_dir / name
        try:
            return str(int(f.stat().st_mtime))
        except OSError:
            return "0"

    _asset_ver = _stamp("app.js")

    @app.middleware("http")
    async def versioned_static(request, call_next):
        """静态资源的缓存策略（2026-11-27 修）。

        原来的做法自相矛盾：index.html 里给 app.js / style.css 加了
        ?v=<mtime> 版本号（内容一变 URL 就变，这是标准做法），
        但这里又给所有 .js/.css/.html 强塞 no-cache,no-store，
        等于每次切页、每次刷新都重新下载 413KB —— 版本号白加了。
        实测外网 app.js 首字节 0.93s、style.css 1.5s，老板感受到的
        "导航很慢"主要就是这个 + 没有压缩。

        现在按「带版本号就可长缓存」的标准做法分两类：
        - 带 ?v= 的静态资源：一年强缓存 + immutable（URL 变了自然会重取）
        - 入口 HTML 与无版本号的资源：no-cache（保证拿到最新版本号）
        """
        response = await call_next(request)
        path = request.url.path
        has_ver = "v=" in (request.url.query or "")
        if path.endswith((".js", ".css")):
            if has_ver:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        elif path.endswith(".html") or path in ("/", ""):
            # 入口必须每次校验：不然拿到旧 HTML，里面的版本号也旧了
            response.headers["Cache-Control"] = "no-cache"
        return response

    async def _version_index():
        """把 index.html 里的静态引用换成带版本号的 URL。"""
        from fastapi.responses import HTMLResponse

        idx = _web_dir / "index.html"
        if not idx.is_file():
            return None
        html = idx.read_text(encoding="utf-8")
        html = html.replace("app.js", f"app.js?v={_asset_ver}")
        html = html.replace("style.css", f"style.css?v={_stamp('style.css')}")
        return HTMLResponse(html, headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
        })

    @app.get("/")
    async def index():
        resp = await _version_index()
        if resp is None:
            from fastapi.responses import PlainTextResponse

            return PlainTextResponse("看板静态资源缺失", status_code=404)
        return resp

    @app.get("/health")
    def health() -> dict:
        """T01 可复现技术基线：无需业务数据即可验证服务与数据库连通。

        版本号从包内读取，不写死：写死的那次就出现过「代码已是 1.0.10、
        /health 还报 1.0.9」，复测方无法凭这个判断线上跑的是哪一版。

        运行构建 commit / 内容哈希：只读**部署时**由 scripts/stamp_build.py 落好的
        `_build_stamp.json`，**不在运行时调 `git rev-parse`** —— 运行时工作树可能
        被热修/手工改过，那样会伪标一个和线上代码不一致的 commit（合同硬要求：
        「不伪标 commit 从可变工作树」）。没落戳则如实返回 null + 说明。
        """
        from sqlalchemy import text

        from . import __version__

        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        resp = {"status": "ok", "service": "plan-cube-community", "version": __version__}
        # 落戳文件位于产品根：src/cube/app.py → src/cube → src → 产品根
        stamp_path = Path(__file__).resolve().parent.parent.parent / "_build_stamp.json"
        build_info = None
        if stamp_path.is_file():
            try:
                import json as _json

                build_info = _json.loads(stamp_path.read_text(encoding="utf-8"))
            except Exception:
                build_info = None
        if build_info:
            resp["build_commit"] = build_info.get("commit")
            resp["build_version"] = build_info.get("version")
            resp["build_tree_sha256"] = build_info.get("tree_sha256")
            resp["build_files"] = build_info.get("files")
            resp["build_stamped_at"] = build_info.get("stamped_at")
            # 2026-11-27：落戳可能已经**过期**——手工改文件 + systemctl restart
            # 会绕过 install_instance.sh，落戳就停在更早那次部署。
            # 实际发生过：落戳写着 2026-11-21 的 commit，而那个 commit 在任何 git
            # 仓库里都已不存在（被 force-push / rebase 掉了），服务却在报这个号。
            # ⇒ 报一个解析不出来的 commit，等于报假版本。
            #
            # 这里做**轻量校验**：只问 git HEAD 一句（一次 git 调用，几毫秒），
            # 不重算整棵树（那要读 182 个文件）。
            # 查不到 git 或出任何岔子都不报错——只是不谎报。
            try:
                import subprocess as _sp

                _head = _sp.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=Path(__file__).resolve().parent.parent.parent,
                    capture_output=True, text=True, timeout=5,
                ).stdout.strip()
                _stamped = (build_info.get("commit") or "").strip()
                if _head and _stamped and not _stamped.startswith(_head[:12]) and not _head.startswith(_stamped[:12]):
                    resp["build_stale"] = True
                    resp["build_note"] = (
                        f"落戳已过期：落戳记的是 {_stamped[:12]}，当前代码是 {_head[:12]}。"
                        "重新部署后跑 scripts/stamp_build.py 更新（build_commit 不可信）"
                    )
            except Exception:
                pass
        else:
            # 没落戳：如实说，不伪标。部署时由 scripts/stamp_build.py 写入。
            resp["build_commit"] = None
            resp["build_version"] = None
            resp["build_note"] = "未部署落戳：运行 scripts/stamp_build.py 写入实际构建 commit/hash"
        return resp

    # 业务路由必须先注册：StaticFiles 挂在 "/" 会吞掉之后注册的路由
    app.include_router(router)
    # F08/S3：公开注册 / 渠道运营端点（同样必须在静态挂载之前）
    from .public_api import router as public_router
    app.include_router(public_router)

    # /mcp 也要在静态资源挂载**之前**注册（原因同上：挂在 "/" 的静态资源
    # 会吞掉之后的所有路径）。这是一个 ASGI 端点，不是 JSON 接口，
    # 所以不走 FastAPI 的 request/response 那一套。
    if mcp_endpoint is not None:
        from starlette.routing import Route

        app.router.routes.append(
            Route(
                "/mcp",
                endpoint=mcp_endpoint.asgi,
                methods=["GET", "POST", "DELETE", "OPTIONS", "HEAD"],
                include_in_schema=False,
            )
        )

    # 看板静态资源。看板只读，不做任何写入操作。
    web_dir = _web_dir
    if web_dir.is_dir():
        from fastapi.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")

    return app


app = create_app()
