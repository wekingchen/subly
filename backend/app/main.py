import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import database, migrate
from app.config import settings, validate_startup_security
from app.routers import (
    admin,
    admin_diagnostics,
    auth,
    backup,
    bundles,
    calendar_feed,
    categories,
    credit_cards,
    currencies,
    dashboard,
    icons,
    icon_admin,
    imap,
    logs,
    notifications,
    payment_methods,
    reports,
    subscriptions,
    system,
    users,
)
from app.seed import seed_all
from app.services import scheduler

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
    stream=sys.stdout,
    force=True,
)
# httpx 的 INFO 日志会包含完整请求 URL/query；避免 EXCHANGE_API_KEY 等敏感参数进入 docker logs。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# Feed Token 位于 query；禁止 Uvicorn 默认 access log 输出完整请求目标。
logging.getLogger("uvicorn.access").disabled = True
logger = logging.getLogger(__name__)

_DATA_INITIALIZED_TRUTHY = ("true", "1", "yes", "on")
_DATA_INITIALIZED_FALSY = ("", "false", "0", "no", "off")


def _data_declared_initialized() -> bool:
    """解析 DATA_INITIALIZED，忽略大小写与首尾空白，拒绝无效值。"""
    value = settings.data_initialized.strip().lower()
    if value in _DATA_INITIALIZED_TRUTHY:
        return True
    if value in _DATA_INITIALIZED_FALSY:
        return False
    raise RuntimeError("DATA_INITIALIZED 的值无效：请留空，或填写 true/1/yes/on（开启）、false/0/no/off（关闭）。")


def _refuse_stale_data_dir() -> None:
    """已声明「已有数据」的实例在找不到数据库文件时拒绝启动（建库之前）。

    宿主机重启时数据目录可能尚未挂载就绪，容器读到的是空目录：此时若照常
    初始化，会在空目录里建库并按环境变量重建管理员，用户在界面改过的密码
    随即登录失败。DATA_INITIALIZED 由用户在部署配置里声明「本实例已有数据」，
    不设则保持全新部署的零配置行为。判定依据是路径上有没有一个文件，而不是
    文件内容——所以它认不出「文件在但不是原库」。要检查的文件取自方言交给
    sqlite3.connect 的文件名（database.sqlite_file_path），查询参数被剥离、
    符号链接与 ".." 按 realpath 解析。

    这一步只是预检，作用是给出清晰的中文诊断；它只约束「检查那一刻」。真正的
    保证在 lifespan 随后的 init_engine(require_existing=True)：连接只打开已存在
    的库，不新建。
    """
    if not _data_declared_initialized():
        return
    db_file = database.sqlite_file_path()
    # isfile 而不是 exists：路径上是一个目录时（误建、或把目录挂到了文件
    # 路径上）SQLite 同样打不开，应当在这里就明确拒绝，而不是留到后面报
    # 一个含义模糊的 SQLite 错误。指向文件的符号链接仍然算数。
    if db_file is None or os.path.isfile(db_file):
        return
    raise RuntimeError(
        "DATA_INITIALIZED 已设置但找不到数据库文件："
        f"path={db_file}。这可能表示数据目录尚未挂载就绪（例如宿主机"
        "重启后存储晚于容器启动），为避免在空目录里新建数据库、按环境变量"
        "创建管理员，Subly 拒绝启动。Subly 以单个 worker、关闭自动重载的方式"
        "运行且容器带自动重启策略时，进程会退出并由重启策略重试；若持续失败，"
        "请检查数据卷挂载与 DB_PATH 配置。"
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 安全配置必须先于建库和调度器启动失败，避免危险默认值进入运行态。
    validate_startup_security()
    _refuse_stale_data_dir()
    # 内置 SQLite，零配置：直接建库 / 建表 / 跑迁移 / 写预置数据 / 启动定时任务。
    # 已声明「已有数据」时连接只打开已存在的库：预检通过后文件若恰好不在，
    # 默认的打开方式会在原路径新建空库，这里把「不创建」交给 SQLite 执行。
    database.init_engine(require_existing=_data_declared_initialized())
    database.Base.metadata.create_all(bind=database.engine)
    migrate.run_migrations(database.engine)
    db = database.SessionLocal()
    try:
        seed_all(db)
    finally:
        db.close()
    scheduler.start_scheduler()
    # 打印引擎实际使用的 URL（设了 DATA_INITIALIZED 时可见 mode=rw），不再为打
    # 日志去调用 build_url()——它有建目录的副作用，且此刻已无必要。
    logger.info("event=startup db_url=%s", database.engine.url)
    yield
    scheduler.shutdown_scheduler()


app = FastAPI(title="Subly API", version="2.1.0", lifespan=lifespan)

_SPA_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "style-src-elem 'self'; "
    "style-src-attr 'none'; "
    "img-src 'self' data: blob: https: http:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "manifest-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)
_DOCS_CSP = (
    "default-src 'self' https://cdn.jsdelivr.net; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data: https:; "
    "font-src 'self' data: https://cdn.jsdelivr.net; "
    "connect-src 'self'; "
    "worker-src 'self'; "
    "manifest-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


def _content_security_policy(path: str) -> str:
    return _DOCS_CSP if path in {"/docs", "/redoc"} else _SPA_CSP


def _apply_security_headers(request: Request, response) -> None:
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if "text/html" in response.headers.get("content-type", "").lower():
        response.headers["Content-Security-Policy"] = _content_security_policy(request.url.path)


def _apply_cache_headers(request: Request, response) -> None:
    if "Cache-Control" in response.headers:
        return
    path = request.url.path
    content_type = response.headers.get("content-type", "").lower()
    if path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
    elif path == "/sw.js" or "text/html" in content_type:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    elif path in {"/manifest.webmanifest", "/offline.html", "/offline.css", "/theme-bootstrap.js"}:
        response.headers["Cache-Control"] = "no-cache"


def _client_host(request: Request) -> str:
    return request.client.host if request.client else "-"


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    """记录请求耗时、慢请求与未处理异常；不记录 body/query/header。"""
    request_id = uuid4().hex[:12]
    request.state.request_id = request_id
    path = request.url.path
    start = time.perf_counter()

    try:
        response = await call_next(request)
    except Exception as e:  # noqa: BLE001
        duration_ms = int((time.perf_counter() - start) * 1000)
        logger.exception(
            "event=request_exception request_id=%s method=%s path=%s duration_ms=%s "
            "user_id=%s client=%s error_type=%s",
            request_id,
            request.method,
            path,
            duration_ms,
            getattr(request.state, "user_id", "-"),
            _client_host(request),
            type(e).__name__,
        )
        raise

    response.headers["X-Request-ID"] = request_id
    _apply_security_headers(request, response)
    _apply_cache_headers(request, response)
    duration_ms = int((time.perf_counter() - start) * 1000)
    if path == "/api/health":
        logger.debug(
            "event=request_done request_id=%s method=%s path=%s status_code=%s "
            "duration_ms=%s user_id=%s client=%s",
            request_id,
            request.method,
            path,
            response.status_code,
            duration_ms,
            getattr(request.state, "user_id", "-"),
            _client_host(request),
        )
        return response

    level = logging.ERROR if response.status_code >= 500 else logging.INFO
    logger.log(
        level,
        "event=request_done request_id=%s method=%s path=%s status_code=%s "
        "duration_ms=%s user_id=%s client=%s",
        request_id,
        request.method,
        path,
        response.status_code,
        duration_ms,
        getattr(request.state, "user_id", "-"),
        _client_host(request),
    )
    if duration_ms >= settings.slow_request_ms:
        logger.warning(
            "event=slow_request request_id=%s method=%s path=%s status_code=%s "
            "duration_ms=%s threshold_ms=%s user_id=%s client=%s",
            request_id,
            request.method,
            path,
            response.status_code,
            duration_ms,
            settings.slow_request_ms,
            getattr(request.state, "user_id", "-"),
            _client_host(request),
        )
    return response


for r in (
    auth.router,
    users.router,
    categories.router,
    payment_methods.router,
    currencies.router,
    calendar_feed.router,
    credit_cards.router,
    subscriptions.router,
    bundles.router,
    dashboard.router,
    reports.router,
    notifications.router,
    imap.router,
    icons.router,
    icon_admin.router,
    admin.router,
    admin_diagnostics.router,
    logs.router,
    system.router,
    backup.router,
):
    app.include_router(r)


@app.get("/api/health")
def health():
    return {"status": "ok", "configured": database.is_configured()}


# 静态资源（上传的图标）
os.makedirs(os.path.join("data", "icons"), exist_ok=True)
app.mount("/static/icons", StaticFiles(directory=os.path.join("data", "icons")), name="icons")

# 前端构建产物（若存在则托管，实现单服务部署 + SPA history 路由兜底）
_frontend_dist = os.path.join("frontend_dist")
if os.path.isdir(_frontend_dist):
    _assets = os.path.join(_frontend_dist, "assets")
    if os.path.isdir(_assets):
        app.mount("/assets", StaticFiles(directory=_assets), name="assets")

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str):
        candidate = os.path.join(_frontend_dist, full_path)
        if full_path and os.path.isfile(candidate):
            return FileResponse(candidate)
        return FileResponse(os.path.join(_frontend_dist, "index.html"))
