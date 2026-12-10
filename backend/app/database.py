"""SQLite 数据库引擎：零配置，启动时自动在 data/ 目录下创建/打开数据库文件。"""
import logging
import os
from urllib.parse import quote_from_bytes

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

# 自带的 SQLite URI 在 DATA_INITIALIZED 为真值时不受支持：URI 的路径规则由 SQLite
# 解释，预检与「不创建」的改写都不复刻它。
_SQLITE_URI_UNSUPPORTED = "DATA_INITIALIZED 不支持 SQLite URI 形式的 DB_PATH（以 file: 开头），请改用文件路径"
# DB_PATH 留空（如 DB_PATH=）时方言把它当作 :memory:，与显式写 :memory: 无法在连接层面
# 区分；但「没填」不是「有意用内存库」，声明了已有数据的实例不应因此静默跑进内存库。
_EMPTY_DB_PATH = (
    "DATA_INITIALIZED 已设置但 DB_PATH 是空值：这会让 Subly 运行在内存数据库里、读不到原来的数据。"
    "请删除 DB_PATH 这一项（使用默认的 data/subly.db）或填写数据库文件路径"
)


class Base(DeclarativeBase):
    pass


logger = logging.getLogger(__name__)
engine = None
SessionLocal = None


def build_url() -> str:
    """根据配置的文件路径构建 SQLite SQLAlchemy URL，并确保父目录存在。"""
    path = settings.db_path
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    return f"sqlite:///{path}"


def _sqlite_connect_target(url: str | URL) -> tuple[str, dict]:
    """方言对该 URL 实际使用的连接目标：交给 sqlite3.connect 的文件名和驱动参数。

    直接复用方言的 create_connect_args，与引擎共用同一套路径解析：不带 uri
    参数时相对路径被补成绝对路径、查询参数（如 ?timeout=10）被剥离成驱动参数。
    """
    (filename,), opts = sqlite.dialect().create_connect_args(make_url(url))
    return filename, opts


_NUL_IN_DB_PATH = "DB_PATH 含有 NUL 字符，无法作为文件路径"


def _disk_connect_target(url: str | URL) -> tuple[str, dict]:
    """两道防线共用的入口：预检（sqlite_file_path）与「不创建」的改写
    （_existing_file_url）都从这里取连接目标。

    含 NUL 字节的路径任何模式下都不能作为文件路径使用，在这里统一拒绝。查两处：
    先查 URL 里写的路径（归一化之前），再查方言给出的文件名。只查后者不够——不带
    uri 参数时方言会先做 abspath，路径里带 NUL 的那一段若正好被 ".." 折叠掉
    （如 data/x<NUL>y/../subly.db），归一化后的文件名就不含 NUL 了，两道防线会
    放行一个用户写错的配置。再往后各平台的处理也不一样——Windows 上
    ntpath.realpath 的非严格模式遇到这种路径时原样返回，isfile 判为不存在，
    最后走「找不到数据库文件」的 RuntimeError，报的是另一件事。
    """
    if "\x00" in (make_url(url).database or ""):
        raise ValueError(_NUL_IN_DB_PATH)
    filename, opts = _sqlite_connect_target(url)
    if "\x00" in filename:
        raise ValueError(_NUL_IN_DB_PATH)
    return filename, opts


def _refuse_empty_db_path(url: str | URL) -> None:
    """DATA_INITIALIZED 场景下拒绝留空的 DB_PATH（sqlite:/// 或 DB_PATH=）。

    方言把空 database 段当作 :memory:，只看连接目标分不出「没填」与「显式写
    :memory:」（后者保持可用，见 sqlite_file_path）；这里看 URL 本身。
    """
    if not make_url(url).database:
        raise ValueError(_EMPTY_DB_PATH)


def sqlite_file_path(url: str | None = None) -> str | None:
    """启动预检用的文件路径；内存库返回 None。不创建任何文件或目录。

    取的是方言交给 sqlite3.connect 的文件名，所以预检看的就是引擎要打开的
    那个文件。其中相对路径已被方言补成绝对路径、查询参数（如 ?timeout=10）
    已被剥离成驱动参数；" :memory: " 这种带空格的写法按引擎的真实行为算作
    磁盘文件（引擎确实会创建它）。

    DB_PATH 是真正的 SQLite URI（以 file: 开头）时抛 ValueError：URI 的路径
    规则由 SQLite 自己解释，这里不复刻。只看文件名而不看 uri 参数——带
    ?uri=true 的普通路径（如 data/subly.db?uri=true）SQLite 仍按普通文件打开。

    DB_PATH 留空时抛 ValueError：它不是内存库的显式选择，声明了已有数据的实例
    不应静默跑进内存库（见 _refuse_empty_db_path）。

    返回的路径经过 realpath，但这只是**存在性预检**的候选路径，不替 SQLite
    决定路径能否打开。用 realpath 的原因：方言在带 uri 参数时原样返回路径，
    路径里夹着一段尚不存在的中间目录（如 data/old/../subly.db）时直接拿去判断会
    得出「不存在」——而引擎要打开的是消掉 ".." 之后的那个文件（本机实测：old/
    不存在时 SQLite 照样打开到 data/subly.db）；只用 abspath 做词法折叠也不行——
    路径里有符号链接时，"链接/../x" 的 ".." 回到的是链接目标的父目录，词法折叠会
    算错位置。不存在的那部分路径会被原样保留，所以不存在的文件解析后仍然不存在。

    已知偏差（realpath 非严格模式忽略解析途中的错误）：符号链接的目标里夹着
    「普通文件/..」时（如 link.db -> marker/sub/../../subly.db），这里会判为
    存在，而 SQLite 打不开。这种情况以 SQLite 的报错为准，且不会建库——
    真正的保证来自 init_engine(require_existing=True) 的「不创建」打开方式。
    """
    url = url or f"sqlite:///{settings.db_path}"
    _refuse_empty_db_path(url)
    filename, _opts = _disk_connect_target(url)
    if filename == ":memory:":
        return None
    if filename.startswith("file:"):
        raise ValueError(_SQLITE_URI_UNSUPPORTED)
    return os.path.realpath(filename)


def _existing_file_url(url: URL) -> URL:
    """把磁盘库的 URL 改写成「只打开已存在的文件，不存在就报错」。

    SQLite 的 URI 带 mode=rw（不带 c）时不会创建文件。预检只约束「检查那一刻」，
    检查通过后、首次连接前文件若恰好消失，默认的打开方式会在原路径新建空库；
    这里把「不创建」交给 SQLite 对每一个新连接执行（包括运行期的新连接）。

    连接目标用方言给出的文件名，不用 sqlite_file_path() 的 realpath 结果：
    预检与打开是两件事，打开时该由内核解析路径，与不设 DATA_INITIALIZED 时一致。
    内存库没有文件可丢，原样返回；但留空的 DB_PATH 不算内存库的显式选择，拒绝。
    """
    _refuse_empty_db_path(url)
    filename, dbapi_options = _disk_connect_target(url)
    if filename == ":memory:":
        return url
    if filename.startswith("file:"):
        raise ValueError(_SQLITE_URI_UNSUPPORTED)
    absolute = filename if os.path.isabs(filename) else os.path.join(os.getcwd(), filename)
    database_name = "file://" + _sqlite_uri_path(absolute)
    # 只保留 URL 里本来就有的驱动参数（如 ?timeout=10）；uri 与 mode 由这里固定，
    # 不沿用调用方的值——带 mode=rwc 的 URL 在 DATA_INITIALIZED 为真值时同样必须不创建。
    driver_query = {k: v for k, v in url.query.items() if k in dbapi_options}
    return url.set(database=database_name, query={**driver_query, "uri": "true", "mode": "rw"})


def _sqlite_uri_path(absolute: str) -> str:
    r"""绝对路径 → file: URI 的 path 段（已百分号编码，紧接在 "file://" 之后）。

    "file://" 之后到下一个 "/" 之前是 authority，只允许为空或 localhost，所以 path
    必须以 "/" 开头；解码后由 SQLite 原样交给目标平台的 VFS。

    POSIX：path 就是绝对路径本身（已以 "/" 开头；"\" 是合法的文件名字节，不动）。
    Windows：SQLite 的 VFS 在两种形态下剥掉 path 多出的那个前导 "/"——"/X:"
    （盘符）与 "/\\?\"（长路径前缀，且前缀本身仍是反斜杠）；其余 path 原样交给
    Win32（GetFullPathNameW）。所以以分隔符开头的路径（UNC 的 \\server\share、
    当前盘根下的 \data）里，前导分隔符本身就是路径的一部分，不能再补：这类路径把
    分隔符统一成 "/" 后原样放进 path（UNC 是 file:////server/share/x.db，即 SQLite
    源码注释里 UNC 的写法，authority 仍为空；当前盘根是 file:///data/x.db）；
    不以分隔符开头的（盘符 X:\a）才补一个 "/"。统一成 "/" 是因为 SQLite 的
    Windows VFS 把两种斜杠都当分隔符（winIsDirSep）。
    长路径前缀（\\?\）的 DB_PATH 经 SQLAlchemy 的字符串 URL 传不进来——"?"
    被当成查询串的分隔符，路径在那里截断，方言拿到的是另一条路径；带标记时
    预检检查的就是那条被截断的路径。只有代码里直接构造 URL 对象才能把这种路径
    完整送到这里，而应用内没有这样的调用（init_engine 的调用方都传字符串）；
    那种情况下前缀也不会被保留，不支持。
    依据：sqlite3ParseUri（main.c）、winFullPathnameNoMutex、winIsLongPathPrefix
    与 winIsDirSep（os_win.c）。Windows 上的实际打开结果未在实机验证过——包括给
    UNC 多补一个 "/" 时 Win32 最终会把它解析成什么。
    """
    separators = {os.sep, os.altsep} - {None}
    if separators and absolute[0] in separators:
        for sep in separators:
            absolute = absolute.replace(sep, "/")
        return quote_from_bytes(os.fsencode(absolute), safe="/")
    return quote_from_bytes(os.fsencode("/" + absolute), safe="/")


def init_engine(url: str | None = None, *, require_existing: bool = False):
    """初始化全局引擎与会话工厂。不传 url 时使用默认 SQLite 文件。

    require_existing=True：磁盘库只打开已存在的文件，不存在（或打不开）时报错，
    绝不新建。默认 False，保持零配置的「首次启动自动建库」。

    require_existing=True 时 build_url() 不参与：它会先建父目录，而这里库必须已经
    存在、父目录必然已在。URL 是调用方给的（空串按「没给」处理）或按配置的路径拼
    出来。这样有两个效果：父目录不存在时不留下空目录；路径含 NUL 时不留下建到
    一半的目录（makedirs 会先建出 NUL 之前的那几级再报错），由「不创建」的改写
    给出统一的说明。
    """
    global engine, SessionLocal
    if require_existing:
        url = url or f"sqlite:///{settings.db_path}"
    else:
        url = url or build_url()
    target = make_url(url)
    if require_existing:
        target = _existing_file_url(target)
    engine = create_engine(
        target,
        pool_pre_ping=True,
        # SQLAlchemy 数据库异常默认会携带绑定参数（可能含授权码等敏感值），
        # hide_parameters 让异常/日志只显示占位符，防止凭据进入日志。
        hide_parameters=True,
        connect_args={"check_same_thread": False},
    )

    # 每个连接设置 busy_timeout，WAL 尝试启用但失败时保留可见告警
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record):  # pragma: no cover
        cur = dbapi_conn.cursor()
        try:
            try:
                cur.execute("PRAGMA busy_timeout=5000")
            except Exception as e:  # noqa: BLE001
                logger.warning("event=sqlite_busy_timeout_failed error=%s", e)

            try:
                cur.execute("PRAGMA journal_mode=WAL")
            except Exception as e:  # noqa: BLE001
                logger.warning("event=sqlite_wal_failed error=%s", e)
        finally:
            cur.close()

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, expire_on_commit=False)
    logger.info("event=database_engine_initialized db_url=%s", engine.url)
    return engine


def is_configured() -> bool:
    return SessionLocal is not None


def reset_engine():
    global engine, SessionLocal
    if engine is not None:
        engine.dispose()
    engine = None
    SessionLocal = None


def get_db():
    if SessionLocal is None:
        raise HTTPException(status_code=503, detail="数据库尚未初始化")
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
