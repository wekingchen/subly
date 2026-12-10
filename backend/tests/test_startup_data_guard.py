"""启动自检：已声明「已有数据」的实例在数据库文件缺失时拒绝启动。

防护的故障：容器启动时数据目录是空的（如宿主机重启后存储晚于容器就绪、
bind mount 挂到空目录），应用把它当成全新部署建库并重建管理员，用户改过的
密码随即登录失败。该机制可在本机复现（空目录 + 环境变量密码可登录、原密码
401）。DATA_INITIALIZED 是用户在部署配置里的一次性声明；核心用例用子进程
真实启动 uvicorn，验证「进程以非零码退出、没有建出数据库文件、引擎没有被
初始化」这个意图，而不是复述实现。
"""
import ntpath
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote_from_bytes, unquote

import pytest
from sqlalchemy.exc import OperationalError

BACKEND = Path(__file__).parent.parent
STARTUP_FAILURE = 3  # uvicorn.main.STARTUP_FAILURE：lifespan 启动失败时的退出码
DATA_DIR_REL = "data"  # 容器内 /app/data；DB_PATH 用默认相对路径 data/subly.db
REFUSAL_TIMEOUT = 20  # 被拒的启动在导入 + 配置校验后立刻退出，不需要等就绪超时
READY_TIMEOUT = 30
GROUP_TERM_TIMEOUT = 5  # 进程组收到 SIGTERM 后的等待上限，超时改发 SIGKILL
_RUNNING = re.compile(r"Uvicorn running on http://127\.0\.0\.1:(\d+)")
# 拒启记录：lifespan 抛出的异常行。uvicorn 给这类行加「ERROR:    」之类的级别
# 前缀，所以不做行首锚定；但只认「RuntimeError: DATA_INITIALIZED」这一种行——
# 不用 "DATA_INITIALIZED" 子串（同一段回溯里它可能出现多次，会重复计数）。
_REFUSED = re.compile(r"RuntimeError: DATA_INITIALIZED")
# uvicorn 监督进程在拉起替补之前记下的行；初始 worker 由 init_processes() 直接启动、没有
# 这一行，所以它的条数 = 已经死掉并被替换的 worker 数。
_WORKER_DIED = re.compile(r"Child process \[\d+\] died")
# 多 worker 用例（UVICORN_WORKERS=2 + 空目录）。两个初始 worker 各拒启一次；之后监督进程
# 每一轮巡检把已死的 worker 换成替补，替补冷启动后同样拒启。所以：
#   拒启记录 ≥ 6  ⇒ 至少有 4 个替补拒启过（初始 worker 只有 2 个，多出来的只能来自替补）。
#     这不等于「恰好两轮成对替换」：每一轮巡检里哪些槽位会被替换取决于各自的时序。
#   之后再看游标（阶段二达标那一刻的位置）：游标时刻已经启动、但还没写出拒启的替补
#     最多只有 2 个（worker 槽位只有两个）。所以游标之后的第 3 条拒启，只能来自游标之后
#     才被拉起的替补 ⇒ 监督进程在游标之后确实又做过替换。
# 只看「≥3 次 + 观察 3 秒」不够：两个初始 worker 加一轮替补就有 4 条，第 2 秒就齐了，
# 此后监督进程卡死也能通过。
MULTI_WORKER_MIN_REFUSALS = 6
MULTI_WORKER_TAIL_REFUSALS = 3
# 期限。下面的数值是经验预算，不是从源码推出来的上界，也不是在 CI 上实测出来的耗时。
# 本机（macOS）实测：不注入延迟时 2.8 秒内攒到 6 条拒启（序列 RRDDRRDDRR）。
#
# 用例成立的前提（uvicorn 0.34.0，supervisors/multiprocess.py）：
# - worker 的应答线程在子进程里、导入应用之前启动。监督进程每一轮巡检按槽位逐个调用
#   is_alive()：子进程还活着就发一次管道探测，这一次探测自发出起最多等
#   SUPERVISOR_PING_TIMEOUT（5 秒）。
# - 应答线程若赶在自己那次探测超时之前起来，worker 就不会被判死。它起得慢有两种后果：
#   起得比探测超时还慢（本机实测把解释器启动拖到 6.5 秒时）→ worker 在写出拒启之前就被
#   判死、kill、再重拉，日志里 worker 死亡记录多、拒启记录少（45 秒内 3～4 条拒启）；
#   赶上了但整体偏慢（本机实测拖到 4.5 秒）→ 不被判死，只是用例变慢。
#   前一种情况用例多半会失败（实测每次都是）；但如果只是偶尔误杀一两个 worker、后面的
#   替补及时拒启，用例照样能达标。后一种情况只有慢到超出下面的预算才失败。两者失败时
#   日志形态不同，失败文案会把两种记录的条数都报出来。
# - 只拖慢「导入应用」不会让 worker 在写出拒启之前被判死（应答线程已经起来了）。本机实测
#   导入延迟 6.5 秒时拒启与死亡记录的条数之比不变（6 : 4），只是整体变慢。下面的秒数
#   都是实验脚本的口径（从拉起进程起，到攒够 6 条拒启为止）：用 sleep 拖慢时 22.4～22.6 秒
#   （4 次），没有出现下一条说的 5 秒停顿；用忙等拖慢时 21.9～31.8 秒（14 次），停顿时有时无。
#   延迟 20 秒（忙等）时 45 秒内只写出 2 条拒启、没有多余的死亡记录。
#   也就是说它只影响耗时——慢到超出下面的预算时用例同样会失败，但失败的原因是「太慢」，
#   日志形态与上面那种不同。
# - 一轮巡检没有固定时长，也没有上界：显式等待是 0.5 秒 + 每个槽位最多 5 秒，此外还有
#   信号处理与 kill / join / start 的耗时。下面的预算只按显式等待估，给得比较宽。
#   那个 5 秒不一定只落在「worker 冷启动慢」上，也可能落在正在退出的 worker 身上：
#   worker 写出拒启后马上开始退出，但进程还要再活 0.14～0.17 秒（本机实测 56 个 worker，
#   有无延迟都一样）；巡检若恰好落在这段时间里，is_alive() 看到进程还在，就发管道探测；
#   worker 随后退出、不再应答，探测便一直等到超时——管道的另一端握在监督进程自己手里
#   （kill() 不关它），读端不会因为 worker 退出而收到文件结束。监督进程因此空等，但它没有停：等满
#   之后照常记死亡、拉起替补。撞不撞得上取决于巡检与 worker 退出的相对时刻：本机无延迟
#   （72 个 worker）与 sleep 延迟（32 个）一次都没有；忙等延迟下两个 worker 往往同时拒启、
#   同时退出，14 次运行里每次 0～4 处不等。阶段三的失败文案因此只陈述观察到的条数，
#   不下「监督进程停下了」的结论。
SUPERVISOR_CYCLE_WAIT = 0.5
SUPERVISOR_PING_TIMEOUT = 5.0
MULTI_WORKER_WORKERS = 2
SUPERVISOR_CYCLE_BUDGET = SUPERVISOR_CYCLE_WAIT + MULTI_WORKER_WORKERS * SUPERVISOR_PING_TIMEOUT  # 只计显式等待：10.5
WORKER_START_BUDGET = 10.0
MULTI_WORKER_FIRST_REFUSAL_TIMEOUT = WORKER_START_BUDGET + 2.0
# 阶段二要攒到 6 条拒启，阶段三要在游标之后再等到 3 条。两个预算都按「若干个
# （一轮巡检的显式等待 + 一次替补冷启动）」给，倍数（4 与 2）是拍出来的余量，不是
# 按轮数推出来的：源码不保证一轮巡检换掉几个槽位，也不保证两个槽位何时各自轮到。
# 实测参考（本机）。带延迟的秒数都是实验脚本的口径，不是这个用例的计时：
# - 解释器启动延迟 4.5 秒：从拉起进程到攒够 6 条拒启 21.0～21.2 秒（3 次）。
# - 导入延迟 6.5 秒：到攒够 6 条，sleep 延迟 22.4～22.6 秒（4 次），忙等延迟 21.9～31.8 秒（14 次）。
# - 忙等延迟、目标 9 条的 10 次运行里，同一次运行内「第 6 条拒启落盘 → 第 9 条拒启落盘」
#   是 14.6～24.5 秒。注意它量的不是阶段三：阶段三从「攒够 6 条之后的一次轮询取游标」
#   起算，而不是从第 6 条落盘起算，所以这个数只能当量级的参考，不是实测的阶段三耗时。
#   它离 TAIL_BUDGET（41 秒）不到两倍，是两个预算里余量较小的那个；注入的延迟越大它越
#   接近预算——游标之后至少还要有一个替补走完整个冷启动（两个在途的替补加一个游标后的
#   替补就够 3 条），撞上 5 秒停顿时更久。
# - 真实用例带着 6.5 秒的忙等延迟跑过 6 次，全部通过，pytest 的 call 耗时 36.88～56.47 秒
#   （无延迟时约 5 秒）。实验里相邻两对拒启的间隔只有 7.3～7.4 秒与 12.2～12.3 秒两种
#   （上面那 10 次运行，40 个间隔）；拿它来解释真实用例的耗时是推断，不是量出来的。
# 无延迟时有两个口径，别混：上面的 2.8 秒是实验脚本从拉起进程到攒够第 6 条就停的用时；
# 真实用例还要走完阶段三（游标之后再 3 条），本机实测约 5 秒。
MULTI_WORKER_MAX_WATCH = 4 * (SUPERVISOR_CYCLE_BUDGET + WORKER_START_BUDGET)  # 82.0
MULTI_WORKER_TAIL_BUDGET = 2 * (SUPERVISOR_CYCLE_BUDGET + WORKER_START_BUDGET)  # 41.0
# 探活直连，不走系统代理：环境里若设了 http_proxy / HTTP_PROXY（含 no_proxy 未覆盖
# 127.0.0.1 的情况），urlopen 默认会把本机请求发给代理，探活失败 → 用例误报超时。
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# 这组用例守护的是 Linux 容器里「存储晚就绪」的防护。生产环境是 Linux 容器、CI 只在
# Ubuntu 上跑；依赖特定平台能力的用例在别的平台上跳过，而不是留下一套无法验证的代码。
# 平台无关的用例（URL 构造、预检逻辑、连接是否建库）不受影响，照常运行。
# Windows 上的跳过与通过情况是按代码推出来的，没有在 Windows 实机上跑过。

# 起真实 uvicorn 子进程的用例：用进程组回收子进程（os.killpg / start_new_session，
# POSIX only）。多 worker 下监督进程与 worker 各自处理信号，只杀直接子进程会留下孤儿。
process_group_only = pytest.mark.skipif(os.name != "posix", reason="依赖 POSIX 进程组回收（os.killpg / start_new_session）")
# 路径写法与解析语义按 POSIX 写的用例（"//" 开头的路径、不带反斜杠的绝对路径等）。
# 其中符号链接相关的另见 symlink 夹具：能不能建链接取决于所在的卷，不只是平台。
posix_paths_only = pytest.mark.skipif(os.name != "posix", reason="路径写法与解析语义按 POSIX 写，其他平台上未验证")
# Windows 文件名里不允许出现 ? 和 "（保留字符），这些文件建不出来
_windows_reserved_name = pytest.mark.skipif(os.name == "nt", reason="文件名含 Windows 保留字符（? 或 \"）")


@pytest.fixture
def symlink(tmp_path: Path):
    """返回一个「在这个用例的临时目录里建符号链接」的函数；建不了就让用例跳过。

    能不能建符号链接取决于所在卷与权限（Windows 上需要开发者模式或管理员权限；
    不是一律不行），所以探测就在用例自己的 tmp_path 上做，而不是导入时在系统临时
    目录里做一次全局判断——两者可能落在不同的文件系统上。
    target_is_directory 按目标的实际情况传给 symlink_to：Windows 上它决定建出来的
    是文件链接还是目录链接。
    """

    def make(link: Path, target) -> None:
        link.symlink_to(target, target_is_directory=Path(target).is_dir())

    probe = tmp_path / "probe-link"
    try:
        make(probe, tmp_path)
    except (OSError, NotImplementedError, AttributeError) as e:
        pytest.skip(f"本用例的临时目录所在卷无法创建符号链接：{type(e).__name__}: {e}")
    probe.unlink()
    return make

_ENV_BASE = {
    "PYTHONPATH": str(BACKEND),
    "PYTHONUTF8": "1",  # 子进程用 UTF-8 写日志（含中文的拒启行），与 _read_log 的读取编码一致。
    # 子进程的环境里没有 LC_* / LANG，本机实测这种情况下 Python 自己就会切到 UTF-8 模式；
    # 这里写死是为了不依赖它。父进程读日志时必须自己指定编码（见 _read_log）：父进程的
    # locale 不传给子进程，两者各自决定用什么编码。
    "JWT_SECRET": "test-jwt-secret-0123456789abcdef0123456789abcdef",
    "ADMIN_USERNAME": "t-admin",
    "ADMIN_EMAIL": "t@example.com",
    "ADMIN_PASSWORD": "t-password-123",
    "AUTH_COOKIE_SECURE": "false",
    "ALLOW_INSECURE_DEFAULTS": "false",
}


def _signal_group(pgid: int, sig: int) -> bool:
    """给整个进程组发信号；组里已经没有进程时返回 False。

    PermissionError 不吞：这个组是 start_new_session 新建的，成员只可能是本用例
    的后代进程，发信号被拒说明出了别的问题，应当让用例响亮地失败。
    """
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return False
    return True


def _group_alive(pgid: int) -> bool:
    """探测进程组里是否还有进程（信号 0 不送达，只做检查）。

    macOS 上组里最后一个进程正在退出时，killpg 返回 EPERM 而不是 ESRCH
    （实测：收到 SIGTERM 约 1.5 秒后先出现 EPERM，之后才是 ESRCH）。这时信号
    已经送不到任何进程，所以与「组已消失」同等对待；否则回收逻辑会在这里
    抛 PermissionError，盖掉用例自己的失败信息。
    """
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _terminate_group(proc) -> None:
    """回收整个进程组：SIGTERM → 有界等待 → 仍在则 SIGKILL。

    多 worker 下 uvicorn 的监督进程与 worker 各自处理 SIGTERM，所以对组发信号；
    监督进程已退出、worker 成了孤儿时也一样能清掉。

    等待期间不断回收直接子进程（proc.poll()）：Linux 上父进程退出后、被 wait
    之前仍是僵尸，killpg(pgid, 0) 照样找得到这个组；不先收掉它，会误以为组里
    还有活着的进程而白等到超时。
    """
    pgid = proc.pid  # start_new_session=True，pgid 就是子进程 pid
    try:
        if not _signal_group(pgid, signal.SIGTERM):
            return
        deadline = time.monotonic() + GROUP_TERM_TIMEOUT
        while time.monotonic() < deadline:
            proc.poll()
            if not _group_alive(pgid):
                return
            time.sleep(0.05)
        _signal_group(pgid, signal.SIGKILL)
        deadline = time.monotonic() + GROUP_TERM_TIMEOUT
        while time.monotonic() < deadline:
            proc.poll()
            if not _group_alive(pgid):
                return
            time.sleep(0.05)
    except PermissionError:  # pragma: no cover - macOS 上组正在消失时可能抛出
        # 组里的最后一个进程正在退出：按已回收处理，不让它盖掉用例自己的结果。
        pass


@contextmanager
def _spawn_app(app_root: Path, extra_env: dict | None, log_dir: Path, *, uvicorn_args: tuple[str, ...] = ()):
    """在 app_root 下真实启动 uvicorn，产出 (Popen, 日志路径)。

    布局照生产：cwd 是应用根目录，DB_PATH 用默认的相对路径 data/subly.db，
    数据目录是根目录下的 data/。日志写文件而不是 PIPE（管道缓冲会丢行）；
    文件放在 pytest 的临时目录里，随用例清理。

    端口交给内核分配（--port 0），就绪后从子进程自己的日志里读出端口号。
    不预先挑一个「空闲」端口：从挑中到 uvicorn 真正监听之间要经过导入应用
    和 lifespan，这段时间端口可能被并行任务抢走。

    start_new_session=True 让子进程成为新进程组/会话的组长，退出上下文时对
    整组回收（见 _terminate_group）——多 worker 下只杀直接子进程会留下 worker。
    pgid 等于子进程 pid，必须在 Popen 之后立刻记下：子进程一旦退出，就不能再
    用 os.getpgid(pid) 去查了。

    子进程带 -B（不写字节码）：它的 PYTHONPATH 指向仓库源码，缺这个参数时会把
    __pycache__ 写回仓库。
    """
    app_root.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "uvicorn.log"
    with open(log_path, "w") as log_file:
        proc = subprocess.Popen(
            [
                sys.executable, "-B", "-u", "-m", "uvicorn", "app.main:app",
                "--host", "127.0.0.1", "--port", "0",
                *uvicorn_args,
            ],
            cwd=str(app_root), env={**_ENV_BASE, **(extra_env or {})},
            stdout=log_file, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        yield proc, log_path
    finally:
        # 无论上面怎么结束都回收：先清进程组（含监督进程已退出时的孤儿 worker），
        # 再 wait 直接子进程，避免留下僵尸或孤儿进程。
        try:
            _terminate_group(proc)
        finally:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL 后不应发生
                proc.kill()
                proc.wait()


def _read_log(log_path: Path) -> str:
    """子进程的日志（utf-8；子进程带 PYTHONUTF8=1）。显式指定编码，不用父进程的默认编码：
    父进程的默认编码是 ASCII 时（C locale 下跑 pytest），默认解码 + errors="replace" 不报错，
    而是把中文全部换成替换符——用例照样「读到了日志」，排障要看的中文却没了；不指定 errors
    则直接抛 UnicodeDecodeError，盖掉用例本来要报的失败信息。errors="replace" 是同一个目的：
    即便出现读不了的字节，也是带着（略有残缺的）日志去失败，而不是在读日志这一步崩掉。"""
    return log_path.read_text(encoding="utf-8", errors="replace")


def test_read_log_decodes_as_utf8_even_when_the_default_encoding_is_ascii(monkeypatch, tmp_path):
    """读子进程日志时不依赖父进程的默认编码，也不因为个别坏字节而读不出来。

    为什么要锁这个：父进程的默认编码是 UTF-8 时（CI 与常见开发机），_read_log 写不写
    encoding="utf-8" 结果都一样——去掉它，现有用例照样全绿。默认编码是 ASCII 时（C locale
    下跑 pytest）才出问题，而那时去掉 encoding 也不报错：中文被逐字节换成替换符，日志
    「读到了」，排障要看的中文却没了。去掉 errors 则会抛 UnicodeDecodeError，盖掉用例
    本来要报的失败信息。两种改法在 CI 上都发现不了，所以这里把「默认编码是 ASCII」
    这个前提造出来。

    做法：包一层 Path.read_text——调用方没给编码时按 ASCII 解（模拟默认编码是 ASCII 的
    父进程），给了就原样用；errors 原样转发。不起子进程，也不改 CI 的 locale。
    文件内容是「拒启」的 UTF-8 字节加一个非法字节（0xff）。"""
    log_path = tmp_path / "uvicorn.log"
    payload = "拒启".encode("utf-8") + b"\xff"
    log_path.write_bytes(payload)
    read_text = Path.read_text

    def read_text_with_ascii_default(self, encoding=None, errors=None):
        return read_text(self, encoding="ascii" if encoding is None else encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_text_with_ascii_default)

    # 前提自检，两件事一起证明：这份文件按 ASCII 解，每个字节都变成替换符、中文全丢（否则下面的断言
    # 什么都没证明）；并且这个结果是不指定编码时拿到的——说明替身的「默认编码 = ASCII」真的生效了
    # （否则被测的那次调用即便不带编码，也会按真实默认编码 UTF-8 解开，断言照样通过）。
    assert log_path.read_text(errors="replace") == "\ufffd" * len(payload)
    # 中文原样读出来；非法字节被替换成一个替换符，没有抛异常
    assert _read_log(log_path) == "拒启\ufffd"


# 上面那个用例只管得住「经 Path.read_text 读、且没指定编码」的写法：换成 encoding="locale"、Path.open()
# 或内置 open()，替身就管不到了——默认编码是 UTF-8 时这些写法照样读对。所以另起一个默认编码确实是
# ASCII 的解释器，不替换任何读取 API，直接调真实的 _read_log。
#
# 怎么拿到「默认编码是 ASCII」的解释器：环境清空后只留 LC_ALL=C 与 PYTHONUTF8=0。两个都要给——
# 本机实测只给 LC_ALL=C 时解释器会自动切到 UTF-8 模式（默认编码又变回 UTF-8），PYTHONUTF8=0 才把它
# 按住。别的平台/解释器未必如此，所以子解释器先把「默认编码是什么」报回来，前提不成立时用例跳过
# （不是通过）：那样它什么都没证明，不能算数。
_ISOLATED_READER = r"""
import codecs
import importlib.util
import os
import sys
from pathlib import Path

with open(os.devnull, "r") as probe:
    default_encoding = probe.encoding
if not default_encoding or codecs.lookup(default_encoding).name != "ascii":
    print("PRECONDITION_NOT_MET", default_encoding)
    sys.exit(3)

spec = importlib.util.spec_from_file_location("guard_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    text = module._read_log(Path(sys.argv[2]))
except BaseException as error:
    print("RAISED", type(error).__name__)
    sys.exit(2)
print("OK", " ".join(format(ord(char), "04x") for char in text))
"""


@pytest.mark.skipif(os.name != "posix", reason="此用例依赖 POSIX 的 C locale；替身用例仍跨平台运行")
def test_read_log_does_not_depend_on_the_default_encoding_in_a_real_ascii_interpreter(tmp_path):
    """_read_log 在默认编码真的是 ASCII 的解释器里也按 UTF-8 读（不替换任何读取 API）。

    与上一个用例的区别：这里是真的进程、真的默认编码，_read_log 不管用哪种方式打开文件都逃不掉。
    期望结果写成码点，不用汉字：父进程这边若正好也是 ASCII 环境，比较本身不受影响，但把实际值
    打印出来会抛 UnicodeEncodeError——所以子解释器只回传码点。
    """
    log_path = tmp_path / "uvicorn.log"
    log_path.write_bytes("拒启".encode("utf-8") + b"\xff")  # 同一份载荷：两个汉字 + 1 个非法字节
    # Linux 的 ASCII 子解释器会在执行前解码 -c 参数，连注释都不能含非 ASCII 字符。
    assert _ISOLATED_READER.isascii(), "传给 ASCII 子解释器的 -c 脚本必须是纯 ASCII"
    result = subprocess.run(
        [sys.executable, "-B", "-c", _ISOLATED_READER, str(Path(__file__).resolve()), str(log_path)],
        env={"PYTHONPATH": str(BACKEND), "LC_ALL": "C", "PYTHONUTF8": "0"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    stdout = result.stdout.strip()
    if result.returncode == 3 and stdout.startswith("PRECONDITION_NOT_MET"):
        pytest.skip(f"本机拿不到默认编码是 ASCII 的解释器（子解释器的默认编码：{stdout.split()[-1]}）；本用例未验证任何东西")
    # 其余情况都不该发生：解释器起不来、模块导入失败（回溯在 stderr 里）、_read_log 抛了异常
    assert result.returncode == 0, f"隔离子解释器异常退出（码 {result.returncode}）：{stdout}；stderr：\n{result.stderr[-2000:]}"
    assert stdout == "OK 62d2 542f fffd", f"按码点比较：实际 {stdout or '（空）'}；stderr：\n{result.stderr[-2000:]}"


def _fail_with_log(message: str, log_path: Path):
    pytest.fail(f"{message}；日志：\n{_read_log(log_path)[-3000:]}")


def _supervisor_counts(log: str) -> tuple[int, int]:
    """日志里（拒启记录，worker 死亡记录）的条数。日志只追加，所以读一次快照即可。"""
    return len(_REFUSED.findall(log)), len(_WORKER_DIED.findall(log))


def _slow_start_hint(r: int, d: int) -> str:
    """多 worker 用例的失败提示：按日志形态给排查线索，只陈述「看到了什么」。

    拒启记录与 worker 死亡记录不是一一对应：worker 也可能在写出拒启之前就被判死（见常量处的说明）。
    所以 worker 死亡记录多于拒启记录时，只能说明「至少有一个 worker 没留下可计数的拒启记录」。
    原因这里不下结论：uvicorn 对「worker 自己退出」和「存活探测失败后被 kill」记的是同一条 died
    日志，光看条数分不出来。这里只把已知的一种可能列出来。拒启回溯自身不带 PID（只有启动、等待、
    死亡这些 uvicorn 的记录带），所以没法按 worker 去对：是哪一个、有几个，从日志里分不出来。"""
    if d > r:
        return (
            f"。worker 死亡记录（{d}）多于拒启记录（{r}）：有 worker 没写出拒启就没了。"
            f"可能的原因之一是解释器启动超过 {SUPERVISOR_PING_TIMEOUT:.0f} 秒、在应答线程起来之前"
            f"被存活探测判死"
        )
    return ""


def _multi_worker_log(refusals: int, died: int, filler_lines: int = 0) -> str:
    """多 worker 场景的日志样本：前面若干行无关的启动日志，之后拒启记录与 worker 死亡记录
    交替出现。

    只给「超时诊断」用例用：那里日志里有什么由用例指定，不去凑真实进程的时序。"""
    lines = [f"INFO:     Started parent process [{9000 + i}]" for i in range(filler_lines)]
    for i in range(max(refusals, died)):
        if i < refusals:
            lines.append(f"ERROR:    RuntimeError: DATA_INITIALIZED 已设置但找不到数据库文件：/srv/app/data/subly.db（样本 {i + 1}）")
        if i < died:
            lines.append(f"INFO:     Child process [{1000 + i}] died")
    return "".join(line + "\n" for line in lines)


def _run_app(
    app_root: Path,
    extra_env: dict | None = None,
    *,
    expect_exit: bool,
    log_dir: Path,
    uvicorn_args: tuple[str, ...] = (),
) -> tuple[int, str]:
    """真实启动 uvicorn 直到结束，返回 (退出码, 合并后的 stdout/stderr)。

    expect_exit=True：等进程自行退出（启动被拒绝）。expect_exit=False：等到
    health 就绪后 SIGTERM。"""
    with _spawn_app(app_root, extra_env, log_dir, uvicorn_args=uvicorn_args) as (proc, log_path):
        if expect_exit:
            try:
                proc.wait(timeout=REFUSAL_TIMEOUT)
            except subprocess.TimeoutExpired:
                _fail_with_log(
                    f"带 DATA_INITIALIZED 的启动 {REFUSAL_TIMEOUT}s 内没有退出"
                    "（自检未生效，或进程以多 worker / 自动重载方式运行）",
                    log_path,
                )
        else:
            _wait_ready(proc, log_path)
            _signal_group(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
    return proc.returncode, _read_log(log_path)


def _wait_ready(proc, log_path: Path) -> int:
    """等 health 可用，返回子进程监听的端口（供用例在停进程前发请求）。"""
    deadline = time.monotonic() + READY_TIMEOUT
    port = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _fail_with_log(f"uvicorn 提前退出（退出码 {proc.returncode}）", log_path)
        if port is None:
            match = _RUNNING.search(_read_log(log_path))
            if match:
                port = int(match.group(1))
            else:
                time.sleep(0.1)
                continue
        try:
            with _opener.open(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
                response.read()
            return port
        except Exception:
            time.sleep(0.25)
    _fail_with_log(f"uvicorn {READY_TIMEOUT} 秒内未就绪", log_path)


def _login_status(port: int, username: str, password: str) -> int:
    """对运行中的实例发起一次表单登录，返回 HTTP 状态码（200 = 凭据被接受）。

    被限流（429）时直接失败：用例验证的是凭据被接受还是被拒绝，429 只是
    「请求太多」，把它当成 401 会得到假通过。
    """
    body = urllib.parse.urlencode({"username": username, "password": password}).encode()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/auth/login",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with _opener.open(request, timeout=5) as response:
            response.read()
            return response.status
    except urllib.error.HTTPError as e:
        assert e.code != 429, "登录被限流，用例发出的请求太多"
        return e.code


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path_factory, monkeypatch):
    """每个用例都从临时目录里跑：app.main 在导入期就会 os.makedirs("data/icons")，
    而本文件里所有用例都会导入它——cwd 留在 backend/ 的话，单跑这个文件会在仓库里
    建出 data/icons。切到临时目录后这些落盘随用例清理。"""
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture
def app_root(tmp_path):
    """应用根目录（对应容器的 /app）；其下的 data/ 一开始不存在。"""
    return tmp_path / "app"


@pytest.fixture
def logs(tmp_path):
    """子进程 uvicorn 的日志目录。"""
    return tmp_path / "logs"


def _data_dir(app_root: Path) -> Path:
    return app_root / DATA_DIR_REL


def _db_file(app_root: Path) -> Path:
    return _data_dir(app_root) / "subly.db"


def _refusal(app_root: Path, logs: Path) -> tuple[int, str]:
    """带 DATA_INITIALIZED=true 启动，断言被拒，返回 (退出码, 日志)。"""
    logs.mkdir(parents=True, exist_ok=True)
    code, log = _run_app(app_root, {"DATA_INITIALIZED": "true"}, expect_exit=True, log_dir=logs)
    assert code == STARTUP_FAILURE, f"应以 uvicorn 启动失败码退出；日志：\n{log[-2000:]}"
    assert "DATA_INITIALIZED" in log, f"应输出拒绝原因；日志：\n{log[-2000:]}"
    return code, log


@process_group_only
def test_declared_initialized_but_db_missing_refuses_to_start(app_root, logs):
    """DATA_INITIALIZED=true 且库文件缺失：拒绝启动、以非零码退出、绝不建库。

    这是宿主机重启故障的机制防护——只要进程在此情况下建出了数据库文件，
    管理员账号就会被环境变量里的密码重置。"""
    _refusal(app_root, logs)

    assert not _db_file(app_root).exists(), "拒绝启动时绝不能创建数据库文件"


@process_group_only
def test_real_startup_refuses_before_the_engine_is_initialized(app_root, logs):
    """真实 uvicorn 子进程里，被拒的启动不能出现引擎初始化日志。

    只断言「没有 db 文件」拦不住自检被挪到 init_engine() 之后——引擎是惰性
    建文件的（首次连接才创建），挪过去之后文件照样不存在，但此时引擎已经
    就绪，离「在空目录里建库」只差一次连接。

    这条断言依赖初始化日志的文案与级别（INFO），强度有限；顺序本身由
    test_refusal_raises_before_the_engine_is_initialized 用探针直接锁定。
    保留它是为了覆盖真实启动路径（uvicorn 导入 app → lifespan）。"""
    _, log = _refusal(app_root, logs)

    assert "event=database_engine_initialized" not in log, f"自检晚于引擎初始化；日志：\n{log[-2000:]}"


@process_group_only
def test_fresh_deployment_without_flag_still_auto_initializes(app_root, logs):
    """不设 DATA_INITIALIZED（全新部署 / CI e2e）：保持零配置，照常建库。"""
    logs.mkdir(parents=True)
    _, log = _run_app(app_root, None, expect_exit=False, log_dir=logs)

    assert _db_file(app_root).exists()
    assert "event=startup" in log


_CHANGED_PASSWORD = "another-password-456"


def _start_and_login(app_root: Path, log_dir: Path, extra_env: dict | None, expectations: list[tuple[str, int]]) -> str:
    """启动实例、逐个验证「密码 → 登录状态码」，然后停掉实例；返回日志。"""
    with _spawn_app(app_root, extra_env, log_dir) as (proc, log_path):
        port = _wait_ready(proc, log_path)
        for password, expected in expectations:
            status = _login_status(port, _ENV_BASE["ADMIN_USERNAME"], password)
            assert status == expected, (
                f"登录状态码应为 {expected}，实际 {status}；日志：\n{_read_log(log_path)[-2000:]}"
            )
        _signal_group(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    return _read_log(log_path)


@process_group_only
def test_declared_initialized_with_existing_db_starts_normally(app_root, logs):
    """DATA_INITIALIZED=true 且库文件存在（老用户升级 / 存储已就绪）：正常启动，
    读到的是原来的库——库里的管理员密码没有被环境变量覆盖。

    第二次启动特意换一个 ADMIN_PASSWORD，然后两个方向都验：
    - 旧密码 200：库还是原来那个。若带标记的启动没有读到旧库（而是新建空库），
      管理员会按新密码重建，旧密码就会 401——这正是要防的故障。
    - 新密码 401：库里的凭据来自第一次启动，不是第二次启动时按环境变量重新写入。"""
    _start_and_login(app_root, logs, None, [(_ENV_BASE["ADMIN_PASSWORD"], 200)])

    log = _start_and_login(
        app_root,
        logs / "second",
        {"DATA_INITIALIZED": "true", "ADMIN_PASSWORD": _CHANGED_PASSWORD},
        [(_ENV_BASE["ADMIN_PASSWORD"], 200), (_CHANGED_PASSWORD, 401)],
    )
    assert "event=startup" in log
    assert "Application startup failed" not in log
    # 精确匹配：mode=rw 后面不能再跟字符。子串匹配会让 mode=rwc（会创建文件）也通过。
    assert re.search(r"mode=rw(?![_a-z])", log), "带标记启动时引擎应以「只打开已存在的库」的方式连接"
    assert "mode=rwc" not in log, "带标记启动时不得使用会创建文件的 mode=rwc"


@process_group_only
def test_refusal_leaves_an_existing_empty_mount_without_database(app_root, logs):
    """存储未就绪时挂进来的是已存在的空目录：同样拒绝，且不在其中建库。

    已知且无害的副作用：main.py 导入期的 os.makedirs("data/icons") 会先于
    lifespan 执行；本用例与生产一致用相对路径 DB_PATH，所以目录里会多出一个
    空的 icons/（静态图标目录，非数据）。本用例保护的是「没有任何文件落盘」
    ——包括 subly.db 及其 WAL/SHM 伴生文件。"""
    _data_dir(app_root).mkdir(parents=True)
    _refusal(app_root, logs)

    leftovers = {p.name for p in _data_dir(app_root).rglob("*") if p.is_file()}
    assert leftovers == set(), f"拒绝启动后不应留下任何文件，实际有：{leftovers}"


def _set_flag(monkeypatch, value: str) -> None:
    """设置 DATA_INITIALIZED。配置经 Settings 读取（.env 文件或进程环境都走它），
    settings 是模块级单例，所以直接 patch 它而不是 os.environ。"""
    from app import main

    monkeypatch.setattr(main.settings, "data_initialized", value)


def _point_db_at(monkeypatch, db_path: str) -> None:
    from app import main

    monkeypatch.setattr(main.settings, "db_path", db_path)


def test_refuses_before_creating_the_database_directory(app_root, monkeypatch):
    """自检不依赖目录存在：data/ 尚不存在时同样被拒（判定在 build_url 的
    makedirs 之前）。"""
    from app import main

    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, str(_db_file(app_root)))
    with pytest.raises(RuntimeError, match="DATA_INITIALIZED"):
        main._refuse_stale_data_dir()
    assert not _data_dir(app_root).exists()


def test_flag_values(monkeypatch, tmp_path):
    """DATA_INITIALIZED 的真值写法（大小写、空白、1/yes/on）都生效。"""
    from app import main

    _point_db_at(monkeypatch, str(tmp_path / "subly.db"))  # 不存在
    for value in ("true", "TRUE", " True ", "1", "yes", "on"):
        _set_flag(monkeypatch, value)
        with pytest.raises(RuntimeError, match="DATA_INITIALIZED"):
            main._refuse_stale_data_dir()


def test_flag_values_falsy(monkeypatch, tmp_path):
    """未设置 / 空串 / false / no / off / 0：不设防，照常初始化（全新部署）。
    空串必须放行——.env.example 里的默认写法就是 DATA_INITIALIZED=（空值）。"""
    from app import main

    _point_db_at(monkeypatch, str(tmp_path / "subly.db"))  # 不存在
    for value in ("", "  ", "false", "FALSE", "no", "off", "0"):
        _set_flag(monkeypatch, value)
        main._refuse_stale_data_dir()  # 不抛


def test_memory_db_skips_guard(monkeypatch):
    """DB_PATH=:memory:（本地测试 / 临时实例）：不涉及磁盘文件，自检跳过；
    「只打开已存在的库」也不该改坏内存库——真实引擎照常可用。"""
    from app import database, main

    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, ":memory:")
    main._refuse_stale_data_dir()  # 不抛

    engine = database.init_engine(require_existing=True)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT 1").scalar() == 1
        assert "mode=rw" not in str(engine.url), "内存库没有文件可丢，连接方式不应被改写"
    finally:
        database.reset_engine()


def test_db_path_with_query_params_checks_the_file_the_engine_opens(monkeypatch, tmp_path):
    """DB_PATH 带 SQLAlchemy 查询参数（?timeout=10）时，检查的是剥离参数后的
    文件——也就是引擎真正打开的那个。回归：最初按原始字符串判断存在性，这种
    写法下即使库文件在也会被误拒，且每次重试都失败、无法自愈。"""
    from app import main

    db_file = tmp_path / "subly.db"
    db_file.write_bytes(b"")  # 只需要文件存在
    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, f"{db_file}?timeout=10")
    main._refuse_stale_data_dir()  # 不抛：文件存在

    db_file.unlink()
    with pytest.raises(RuntimeError, match="DATA_INITIALIZED") as excinfo:
        main._refuse_stale_data_dir()
    assert str(db_file) in str(excinfo.value), "拒绝原因应指向引擎实际打开的文件，而不是带参数的原始字符串"
    assert f"{db_file}?timeout=10" not in str(excinfo.value)


def test_padded_memory_name_is_treated_as_a_disk_file(monkeypatch):
    """DB_PATH=" :memory: "（带空格）不是内存库：引擎会创建一个名字就叫
    " :memory: " 的磁盘文件。自检必须跟随引擎的这个判断，否则会在空目录里
    放行建库。"""
    from app import main

    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, " :memory: ")
    with pytest.raises(RuntimeError, match="DATA_INITIALIZED"):
        main._refuse_stale_data_dir()


def test_sqlite_uri_db_path_is_rejected_when_flag_is_set(monkeypatch):
    """DB_PATH 是真正的 SQLite URI（以 file: 开头）且设了 DATA_INITIALIZED：
    明确拒绝启动并说明原因。URI 的路径规则由 SQLite 自己解释，自检不复刻。
    没设标记时不受影响。"""
    from app import main

    _point_db_at(monkeypatch, "file:/app/data/subly.db?uri=true")
    _set_flag(monkeypatch, "")
    main._refuse_stale_data_dir()  # 不抛：未声明「已有数据」，保持原行为

    _set_flag(monkeypatch, "true")
    with pytest.raises(ValueError, match="file:"):
        main._refuse_stale_data_dir()

    # 第二道防线：即使绕过自检、显式要求「只打开已存在的库」，也不替用户改写
    # SQLite URI（它的路径规则由 SQLite 解释，百分号编码会改变其含义）。
    # 被拒的调用不留半初始化的全局引擎。
    from app import database

    database.reset_engine()
    with pytest.raises(ValueError, match="file:"):
        database.init_engine("sqlite:///file:/app/data/subly.db?mode=rwc&uri=true", require_existing=True)
    assert database.engine is None and database.SessionLocal is None


def test_nul_byte_in_db_path_is_rejected_with_a_clear_message(monkeypatch, tmp_path):
    """DB_PATH 含 NUL 字节：任何模式下都无法作为文件路径。带标记启动时两道防线
    都给出同一条中文说明，而不是各报各的——更不能留到 sqlite3 才报 embedded null byte。

    为什么必须在校验层统一：各平台对含 NUL 的路径处理不一样。Windows 上
    ntpath.realpath 的非严格模式遇到 _getfinalpathname 因 NUL 抛出的 ValueError 时
    原样返回路径（CPython gh-106242），isfile 随后判为不存在——若只在 realpath 处
    拦截，Windows 上会落到「找不到数据库文件」的 RuntimeError，报的是另一件事。
    校验放在两道防线共用的入口上，各平台的结果才一致；本用例断言的就是同一条错误。
    被拒的调用不留半初始化的全局引擎，也不创建任何文件。"""
    from app import database, main

    db_dir = tmp_path / "nul-probe"
    db_dir.mkdir()
    database.reset_engine()

    # 真实启动路径：预检先拒绝，并说明原因（与平台无关）
    _point_db_at(monkeypatch, "data/x\x00y/subly.db")
    _set_flag(monkeypatch, "true")
    with pytest.raises(ValueError, match="NUL") as guard:
        main._refuse_stale_data_dir()
    assert "找不到数据库文件" not in str(guard.value), "NUL 是配置错误，不该被报成「数据目录未就绪」"

    with pytest.raises(ValueError, match="NUL") as caught:
        database.init_engine(f"sqlite:///{db_dir}/x\x00y/subly.db", require_existing=True)
    assert "embedded null byte" not in str(caught.value), "应是这里给出的中文说明，而不是 sqlite3 的原始报错"
    assert str(caught.value) == str(guard.value), "两道防线应给出同一条说明"
    assert database.engine is None and database.SessionLocal is None
    assert _files(db_dir) == [], "被拒的调用不得创建任何文件"


def test_nul_byte_folded_away_by_dotdot_is_still_rejected(monkeypatch, tmp_path):
    """NUL 所在的那段路径正好被 ".." 折叠掉（data/x<NUL>y/../subly.db）：方言先做
    abspath，交给 sqlite3 的文件名里已经没有 NUL 了。

    只检查方言给出的文件名会漏掉它——两道防线都放行一个用户写错的配置（折叠后的
    那个文件若存在，带标记的启动会照常打开它）。所以校验要先看 URL 里写的路径
    本身。折叠后的文件在这里故意建出来，证明放行的原因只会是「没查到 NUL」，
    而不是「文件不存在」。"""
    from app import database, main

    folded_dir = tmp_path / "folded" / "data"
    folded_dir.mkdir(parents=True)
    (folded_dir / "subly.db").write_bytes(b"")  # 折叠后的那个文件存在
    database.reset_engine()
    monkeypatch.chdir(tmp_path / "folded")

    raw = "data/x\x00y/../subly.db"
    assert "\x00" not in database._sqlite_connect_target(f"sqlite:///{raw}")[0], "前提：方言的文件名里确实已经没有 NUL"

    _point_db_at(monkeypatch, raw)
    _set_flag(monkeypatch, "true")
    with pytest.raises(ValueError, match="NUL") as guard:
        main._refuse_stale_data_dir()
    assert "找不到数据库文件" not in str(guard.value)

    with pytest.raises(ValueError, match="NUL") as caught:
        database.init_engine(f"sqlite:///{raw}", require_existing=True)
    assert str(caught.value) == str(guard.value), "两道防线应给出同一条说明"
    assert database.engine is None and database.SessionLocal is None
    assert _files(tmp_path / "folded") == ["data/subly.db"], "被拒的调用不得创建任何文件（只多出前提里那一个）"


def _isolated_db_cwd(monkeypatch, tmp_path: Path):
    """把 cwd 切到 tmp_path，导入 app.main，然后清空 tmp_path。

    app.main 在导入期就会 os.makedirs("data/icons")，落盘位置取决于当时的 cwd。若让这次
    导入发生在被测动作中间（如经 _point_db_at 触发），建出的 data/icons 会混进「被测代码
    创建了什么」的断言里，而且结果取决于本用例之前有没有别的用例导入过 app.main——同一个
    用例单跑失败、跟着全文件跑却通过。所以这里先把导入做完、再清场，之后的落盘只能来自
    被测代码，调用方可以放心断言「tmp_path 里没有东西」。"""
    monkeypatch.chdir(tmp_path)
    import app.main  # noqa: F401  触发导入期的建目录

    shutil.rmtree(tmp_path / DATA_DIR_REL, ignore_errors=True)


def test_nul_byte_in_configured_db_path_is_rejected_without_creating_directories(monkeypatch, tmp_path):
    """不传 url（lifespan 的调用方式）、DB_PATH 含 NUL：同样给出那条中文说明，不建任何东西。

    回归：init_engine(url=None, require_existing=True) 原先经 build_url() 取 URL，而它会
    先 os.makedirs 父目录。于是留下两处毛病：父目录含 NUL 时 makedirs 先建出 NUL 之前
    的那几级（这里是 data/），再抛自己的英文异常（mkdir: embedded null character in
    path）——既留下半成品目录，统一的中文说明也到不了；父目录不含 NUL、只是不存在时，
    它会凭空建出一个空目录（见下一个用例）。库必须已经存在、父目录理应已在，所以带
    标记时不该经过 build_url()。

    两条断言各自把关，变异验证过（旧实现下分别放松/删除其中一条）：诊断断言
    （match="NUL"）拦住「报的是 makedirs 的英文异常」；「tmp_path 为空」拦住「建出了
    建到一半的 data/」——即使诊断断言被放松成接受任意 ValueError，它也能独立抓到回归。

    这里不动真实启动路径（正常启动有预检在前，轮不到 init_engine 做这件事），锁的是
    init_engine 自己的行为。"""
    from app import database

    _isolated_db_cwd(monkeypatch, tmp_path)
    database.reset_engine()
    _point_db_at(monkeypatch, "data/x\x00y/subly.db")

    with pytest.raises(ValueError, match="NUL"):
        database.init_engine(require_existing=True)
    assert database.engine is None and database.SessionLocal is None
    assert _entries(tmp_path) == [], "被拒的调用不得创建任何文件或目录"


def test_guarded_init_engine_does_not_create_a_missing_parent_directory(monkeypatch, tmp_path):
    """对照另一半：路径没有问题、只是库的父目录不存在时，带标记的 init_engine() 不建目录。

    init_engine() 是惰性的（create_engine 不打开文件），所以调用本身会成功；「不创建」
    由首次连接执行——SQLite 报 unable to open database file，目录仍然不存在。不设标记时
    行为不变：build_url() 照旧把父目录建出来（全新部署的零配置，见
    test_unguarded_startup_keeps_default_connection_behaviour）。"""
    from sqlalchemy import text

    from app import database

    _isolated_db_cwd(monkeypatch, tmp_path)
    database.reset_engine()
    _point_db_at(monkeypatch, "missing/deeper/subly.db")

    guarded = database.init_engine(require_existing=True)
    assert _entries(tmp_path) == [], "带标记时不得建出库的父目录（此刻应什么都不创建）"
    with pytest.raises(OperationalError, match="unable to open database file"):
        with guarded.connect() as conn:
            conn.execute(text("SELECT 1"))
    database.reset_engine()
    assert _entries(tmp_path) == [], "连接被拒后同样不得留下任何文件或目录"

    unguarded = database.init_engine()
    with unguarded.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    database.reset_engine()
    assert (tmp_path / "missing" / "deeper" / "subly.db").exists(), "不设标记时保持零配置：建目录并新建库"


def test_guarded_init_engine_with_an_explicit_empty_url_still_skips_build_url(monkeypatch, tmp_path):
    """显式传空串（init_engine("", require_existing=True)）同样不得经过 build_url()。

    回归：第十一轮复审发现「不经 build_url()」只堵了 url is None 这一个分支，空串落到
    「url or build_url()」上照旧把父目录建了出来。空串在这里按「没给」处理；库文件本身
    不会被建出，问题只在凭空多出一个目录。
    应用内没有这样的调用（lifespan 不传 url），锁的是 init_engine 自己的行为。"""
    from sqlalchemy import text

    from app import database

    _isolated_db_cwd(monkeypatch, tmp_path)
    database.reset_engine()
    _point_db_at(monkeypatch, "missing/deeper/subly.db")

    guarded = database.init_engine("", require_existing=True)
    assert _entries(tmp_path) == [], "带标记时传空串也不得建出库的父目录"
    with pytest.raises(OperationalError, match="unable to open database file"):
        with guarded.connect():
            pass
    database.reset_engine()
    assert _entries(tmp_path) == [], "空串的连接被拒后也不得留下任何文件或目录"

    # 不设标记时行为不变：空串照旧回退到 build_url()（建目录并新建库），与 HEAD 一致。
    # 这一段同时守住 init_engine 的「不带标记」分支不被后面的改动碰坏：本轮就有一版改写
    # 让它不再建父目录，被这里和 test_unguarded_startup_keeps_default_connection_behaviour 抓到。
    unguarded = database.init_engine("")
    with unguarded.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1
    database.reset_engine()
    assert (tmp_path / "missing" / "deeper" / "subly.db").exists(), "不设标记时空串仍等于「没给」"


def test_empty_db_path_is_refused_when_flag_is_set(in_process_app, monkeypatch):
    """DB_PATH 留空（如堆栈里写 DB_PATH=）且设了 DATA_INITIALIZED：方言把空 database
    段当作 :memory:，只看连接目标分不出「没填」与「显式写 :memory:」。但「没填」
    不是有意的内存库——声明了已有数据的实例若照此启动，会运行在内存数据库里、
    读不到原来的库，而两道防线都以为自己面对的是内存库而放行。

    回归：第五轮复审发现这一写法让已初始化实例绕过防护。未设标记时行为不变
    （空值照旧等于内存库）；显式写 :memory: 也照旧放行（见 test_memory_db_skips_guard）。"""
    from app import database, main

    settings, probes = in_process_app
    settings.db_path = ""
    database.reset_engine()

    settings.data_initialized = ""
    main._refuse_stale_data_dir()  # 不抛：未声明「已有数据」，保持原行为

    settings.data_initialized = "true"
    # 第一道：预检给出中文说明，而不是把空值当成内存库放行
    with pytest.raises(ValueError, match="DB_PATH 是空值"):
        main._refuse_stale_data_dir()

    # 第二道：绕过预检、显式要求「只打开已存在的库」时同样拒绝，不留半初始化的引擎
    database.reset_engine()
    with pytest.raises(ValueError, match="DB_PATH 是空值"):
        database.init_engine("sqlite:///", require_existing=True)
    assert database.engine is None and database.SessionLocal is None

    # 走真实 lifespan：启动必须失败，不得进入种子与调度（此前实测会成功跑在内存库里）
    probes.update(seed=0, scheduler=0)
    database.reset_engine()
    with pytest.raises(ValueError, match="DB_PATH 是空值"):
        _run_startup()
    assert probes == {"seed": 0, "scheduler": 0}, "被拒的启动不得进入种子与调度"
    assert database.engine is None, "被拒的启动不得留下指向内存库的全局引擎"


def test_explicit_memory_db_is_still_allowed_when_flag_is_set(monkeypatch):
    """方案约定：只拒绝「留空」，显式写 :memory: 是有意的内存库，照旧放行。
    两者在方言给出的连接目标上无法区分，区分靠的是 URL 的 database 段。"""
    from app import database

    _point_db_at(monkeypatch, ":memory:")
    _set_flag(monkeypatch, "true")
    assert database.sqlite_file_path() is None, "显式内存库没有文件可检查，预检应跳过"

    database.reset_engine()
    try:
        database.init_engine("sqlite:///:memory:", require_existing=True)
        assert str(database.engine.url) == "sqlite:///:memory:", "内存库的 URL 不应被改写"
    finally:
        database.reset_engine()


@contextmanager
def _as_windows_paths(monkeypatch, *, abspath=ntpath.abspath):
    """让路径处理按 Windows 的规则运行（任何平台上都能跑）。

    替换的是方言（create_connect_args 里的 os.path.abspath）与 _existing_file_url
    实际读取的四个值：os.sep / os.altsep / os.path.isabs / os.path.abspath。少了
    abspath，像 \\data\\x.db 这样的「当前盘根」路径会被本机的 POSIX 实现当成相对
    路径、接到 cwd 上，喂给被测代码的就不是 Windows 上会出现的输入。

    abspath 默认是 ntpath.abspath。注意它在非 Windows 平台上是回退实现（没有
    nt._getfullpathname）：已经是绝对路径的就原样返回，不补盘符。需要模拟原生
    Windows「补当前盘符」的用例，通过 abspath 参数传入自己的实现。

    这是对 Windows 的模拟，不是 Windows 实机：它验证的是「URI 是怎么构造的」，
    验证不了「Windows 上的 SQLite 最后打开了哪个文件」。
    用 context() 而不是用例级的 monkeypatch：改动在退出时撤销，不漏到后续代码。
    """
    with monkeypatch.context() as patch:
        patch.setattr(os, "sep", "\\")
        patch.setattr(os, "altsep", "/")
        patch.setattr(os.path, "isabs", ntpath.isabs)
        patch.setattr(os.path, "abspath", abspath)
        yield


def _sqlite_uri_authority(database_name: str) -> str:
    """按 sqlite3ParseUri（未定义 SQLITE_ALLOW_URI_AUTHORITY）的规则取 URI 的 authority：
    "file:" 后若紧跟 "//"，则到下一个 "/" 之前的字符是 authority；非空且不是
    "localhost" 时 SQLite 报 invalid uri authority。"""
    rest = database_name[len("file:") :]
    if not rest.startswith("//"):
        return ""
    end = rest.find("/", 2)
    return rest[2:end] if end >= 0 else rest[2:]


def test_guarded_url_keeps_drive_letter_paths_out_of_the_uri_authority(monkeypatch):
    """SQLite 的 file: URI 里 "file://" 之后到下一个 "/" 之前是 authority（只允许为空
    或 localhost）。盘符路径（C:\\a\\b.db）若直接接在 file:// 后面，盘符会被当成
    authority，SQLite 报 invalid uri authority——设了标记的实例因此启动失败，而不设
    标记时一切正常。

    这里只验证 URI 的构造规则（不以分隔符开头的路径补一个前导 "/"，使 authority 为
    空），与平台无关：SQLite 对 authority 的判定在各平台一致。Windows 实机上 SQLite
    最后打开了哪个文件，本机无法验证，所以断言只到「交给 SQLite 的 URI 字节」。"""
    from app import database
    from sqlalchemy.engine import make_url

    # 盘符路径，也就是默认配置 DB_PATH=data/subly.db 在 Windows 上的形态：方言先用
    # abspath 补成绝对路径（原生 Windows 上是 C:\app\data\subly.db 这样），以盘符开头、
    # 不以分隔符开头。这里直接给绝对路径，不依赖 abspath 怎么补相对路径。
    win_path = r"C:\app\data\subly.db"
    with _as_windows_paths(monkeypatch):
        rewritten = database._existing_file_url(make_url(f"sqlite:///{win_path}"))

    assert rewritten.database.startswith("file:///"), "authority 段必须为空（file:// 之后直接是 /）"
    assert _sqlite_uri_authority(rewritten.database) == ""
    # 精确断言：前导 "/" 之后是原路径的百分号编码，路径字节没有被改写（反斜杠仍是反斜杠）
    assert rewritten.database[len("file:///") :] == quote_from_bytes(os.fsencode(win_path), safe="/")
    assert rewritten.query == {"uri": "true", "mode": "rw"}


@pytest.mark.parametrize(
    ("win_path", "expected_path"),
    [
        (r"\\server\share\subly.db", "//server/share/subly.db"),
        (r"\\server\share\data\sub ly.db", "//server/share/data/sub%20ly.db"),
        (r"\data\subly.db", "/data/subly.db"),
    ],
    ids=["unc", "unc-with-space", "root-of-current-drive"],
)
def test_guarded_url_keeps_leading_separators_in_the_uri_path(monkeypatch, win_path, expected_path):
    """Windows 上以分隔符开头的路径（UNC 的 \\\\server\\share、当前盘根下的 \\data）：
    前导分隔符是路径的一部分，必须原样留在 URI 的 path 段里。

    SQLite 的 Windows VFS 在 "/X:"（盘符）与 "/\\\\?\\"（长路径前缀）两种形态下剥掉 path
    多出的那个前导 "/"，其余 path 原样交给 Win32。对这类路径也补一个 "/" 的话，UNC 会
    变成 "/\\server\\share"——多出的分隔符 SQLite 不会替我们去掉。分隔符统一成 "/"
    是因为 SQLite 的 Windows VFS 把两种斜杠都当作分隔符（winIsDirSep）。

    输入带 uri=true：这时方言原样返回路径，不做 abspath，路径以什么形态写、就以什么
    形态到达改写层。不带 uri=true 时方言会先调 abspath，见下一个用例。

    期望形态 file:////server/share/x.db 取自 SQLite 源码注释（sqlite3ParseUri：UNC 的
    正确写法是 file://host/path 或 file:////host/path，后者的 authority 为空）。当前盘根
    \\data 的 file:///data/x.db 没有同样直接的依据，是按「Win32 把以分隔符开头的路径
    解析成当前盘的根」推出来的。这里验证的是 URI 的构造规则，在模拟的 Windows 路径
    规则下运行；没有在 Windows 实机上打开过共享目录或当前盘根下的库，所以「多补一个
    分隔符时 Win32 最终解析成什么」也未经实证。"""
    from app import database
    from sqlalchemy.engine import make_url

    with _as_windows_paths(monkeypatch):
        rewritten = database._existing_file_url(make_url(f"sqlite:///{win_path}?uri=true"))

    assert _sqlite_uri_authority(rewritten.database) == "", "服务器名不能落进 authority（默认构建会报 invalid uri authority）"
    assert rewritten.database.startswith("file://")
    assert rewritten.database[len("file://") :] == expected_path, "前导分隔符应原样留在 path 段，分隔符统一为 /"
    assert rewritten.query == {"uri": "true", "mode": "rw"}


def test_guarded_url_treats_drive_less_root_as_a_drive_path_after_abspath(monkeypatch):
    """同一条配置在真实 Windows 上的另一种走法：DB_PATH=\\data\\subly.db 不带 uri=true。

    方言先调 abspath。原生 Windows 上 abspath 走 GetFullPathNameW，会给这种「有根、
    没有盘符」的路径补上当前盘，得到 C:\\data\\subly.db——以盘符开头，于是按盘符规则
    编码。也就是说：不带 uri=true 时，当前盘根的路径到不了「以分隔符开头」的分支。

    为什么需要这个用例：非 Windows 平台上的 ntpath.abspath 是回退实现（没有
    _getfullpathname），对 \\data\\subly.db 原样返回、不补盘符。只靠上一条用例，
    等于在 macOS/Linux 上验证了一条真实 Windows 上走不到的路径。这里把 abspath 换成
    显式补盘符的模拟（当前盘按 C: 计），断言结果与盘符用例一致。
    模拟的是「补盘符」这一步，不是 GetFullPathNameW 的全部行为。"""
    from app import database
    from sqlalchemy.engine import make_url

    def abspath_with_current_drive(path: str) -> str:
        # 只实现这个用例需要的那一种情况：有根、没有盘符 → 补当前盘符
        if ntpath.isabs(path) and not ntpath.splitdrive(path)[0] and not path.startswith("\\\\"):
            return "C:" + path
        return ntpath.abspath(path)

    with _as_windows_paths(monkeypatch, abspath=abspath_with_current_drive):
        rewritten = database._existing_file_url(make_url(r"sqlite:///\data\subly.db"))

    assert rewritten.database == "file:///C%3A%5Cdata%5Csubly.db", "补上盘符后应按盘符规则编码"
    assert _sqlite_uri_authority(rewritten.database) == ""
    assert rewritten.query == {"uri": "true", "mode": "rw"}


@posix_paths_only
def test_guarded_url_does_not_add_a_leading_slash_to_posix_paths():
    """对照：POSIX 上以 "/" 开头的路径不需要、也不能再补前导 "/"——补了会变成
    "//srv/x"：SQLite 接受这种形态（authority 为空），但开头两个 "/" 在 POSIX 里是由
    实现定义的路径，不该由这里引入。与盘符用例合起来才完整：「不以分隔符开头才补」
    的两个分支各有一条断言。"""
    from app import database
    from sqlalchemy.engine import make_url

    posix = database._existing_file_url(make_url("sqlite:////srv/subly/data/sub ly.db"))
    assert posix.database == "file:///srv/subly/data/sub%20ly.db"


@posix_paths_only
def test_guarded_url_keeps_a_backslash_as_a_posix_filename_byte():
    """POSIX 上 "\\" 是合法的文件名字节，不是分隔符：不能因为「Windows 上它是分隔符」
    就把它换成 "/"——那样会指向另一个文件。"""
    from app import database
    from sqlalchemy.engine import make_url

    rewritten = database._existing_file_url(make_url("sqlite:////srv/sub\\ly.db"))
    assert rewritten.database == "file:///srv/sub%5Cly.db"


def test_plain_path_with_uri_flag_is_not_mistaken_for_a_sqlite_uri(monkeypatch, tmp_path):
    """DB_PATH=data/subly.db?uri=true 是普通路径，不是 SQLite URI：SQLite 只把
    以小写 file: 开头的名字当 URI，这种写法照常按文件打开。自检必须跟着文件
    走——库在就放行，不在才拒绝。

    回归：有一版实现只看 uri 参数就报「不支持 URI」，已有实例因此被拒且
    重试也不会恢复。"""
    from app import main

    db_file = tmp_path / "subly.db"
    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, f"{db_file}?uri=true&timeout=10")

    db_file.write_bytes(b"")
    main._refuse_stale_data_dir()  # 不抛：文件在

    db_file.unlink()
    with pytest.raises(RuntimeError, match="DATA_INITIALIZED") as excinfo:
        main._refuse_stale_data_dir()
    assert str(db_file) in str(excinfo.value)


def test_directory_at_the_db_path_is_rejected(app_root, monkeypatch):
    """数据库路径上是一个目录（误建，或把目录挂到了文件路径上）：SQLite 打不开
    它，自检要在这里明确拒绝，而不是放行后留下一个含义模糊的 SQLite 错误。"""
    from app import main

    _db_file(app_root).mkdir(parents=True)
    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, str(_db_file(app_root)))
    with pytest.raises(RuntimeError, match="DATA_INITIALIZED"):
        main._refuse_stale_data_dir()


def _refusal_or_pass(monkeypatch, db_path: str):
    """带 DATA_INITIALIZED=true 对给定 DB_PATH 跑自检；返回拒绝原因，放行时返回 None。"""
    from app import main

    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, db_path)
    try:
        main._refuse_stale_data_dir()
    except RuntimeError as e:
        return str(e)
    return None


@posix_paths_only
def test_missing_parent_in_db_path_does_not_cause_false_refusal(monkeypatch, tmp_path):
    """DB_PATH 带一段尚不存在的中间目录（data/old/../subly.db）：按引擎最终打开的
    文件判断，不被字面上的 "data/old" 误导。

    方言在带 uri 参数时原样返回路径，中间目录还不存在时 isfile() 对字面路径必然为假
    ——而引擎打开的是消掉 "old/.." 之后的 data/subly.db，SQLite 自己就能解析这种路径，
    不需要 old/ 存在（本机实测，见下面的连接）。回归：有一版实现因此拒绝了一个数据库
    完好的实例，且每次重试都失败。

    两个方向都锁：库在则放行，库不在则照常拒绝。放行之后再把真实的「只打开已存在的库」
    连接走一遍：打开到的就是那个文件，old/ 没有被建出来。带标记的启动路径不经过
    build_url()，不会有谁来补建这段目录。"""
    from sqlalchemy import text

    from app import database

    db_file = tmp_path / "data" / "subly.db"
    db_file.parent.mkdir()
    db_path = f"{tmp_path}/data/old/../subly.db?uri=true&timeout=10"

    db_file.write_bytes(b"")
    assert _refusal_or_pass(monkeypatch, db_path) is None, "库文件在，不该被拒"

    database.reset_engine()
    guarded = database.init_engine(require_existing=True)  # lifespan 的调用方式：URL 由 settings.db_path 拼出
    try:
        with guarded.connect() as conn:
            conn.execute(text("CREATE TABLE probe(x)"))
            conn.commit()
        assert _files(tmp_path / "data") == ["subly.db", "subly.db-shm", "subly.db-wal"], "应打开到 old/.. 之后的那个库，且不另建文件"
        assert not (tmp_path / "data" / "old").exists(), "old/ 不存在时不得被建出来"
    finally:
        database.reset_engine()

    db_file.unlink()
    for leftover in db_file.parent.iterdir():  # WAL / SHM 伴生文件；下面的断言要看库文件本身在不在
        leftover.unlink()
    reason = _refusal_or_pass(monkeypatch, db_path)
    assert reason is not None and "DATA_INITIALIZED" in reason, "库文件不在，仍须拒绝"
    # 拒绝原因里的 path= 就是引擎真正会打开的文件，"old/.." 已被消掉
    assert f"path={db_file}。" in reason


@posix_paths_only
def test_dotdot_after_a_symlink_follows_the_link_target(monkeypatch, tmp_path, symlink):
    """路径里有符号链接时，"链接/../x" 跟着链接目标走——这正是内核打开文件的方式。

    real/link -> ../outside/dir，于是 real/link/../subly.db 实际是 outside/subly.db，
    而不是词法折叠出来的 real/subly.db。只用 abspath 折叠 ".." 的实现在这两种
    布局下判断都是反的：库在目标位置时误拒，库只在词法位置时误放行。"""
    outside = tmp_path / "outside" / "dir"
    outside.mkdir(parents=True)
    real = tmp_path / "real"
    real.mkdir()
    symlink(real / "link", "../outside/dir")
    db_path = f"{real}/link/../subly.db?uri=true"
    # 不带 uri 参数时方言会先做 abspath，"链接/.." 被词法折叠掉，引擎打开的是
    # real/subly.db——那是另一种配置，这里只验证 uri=true 分支的内核语义。

    opened_file = outside.parent / "subly.db"  # 内核真正解析到的位置
    opened_file.write_bytes(b"")
    assert _refusal_or_pass(monkeypatch, db_path) is None, "库在链接目标处，不该被拒"

    opened_file.unlink()
    (real / "subly.db").write_bytes(b"")  # 只在词法位置放一个文件
    try:
        reason = _refusal_or_pass(monkeypatch, db_path)
        assert reason is not None and "DATA_INITIALIZED" in reason, "内核打开不到这个文件，必须拒绝"
        assert str(opened_file) in reason, "拒绝原因应指向内核真正会打开的位置"
    finally:
        (real / "subly.db").unlink()


@posix_paths_only
def test_guard_resolves_paths_without_touching_the_filesystem(monkeypatch, tmp_path):
    """路径解析只读：不存在的中间目录在自检之后依然不存在（建目录是 build_url 的事）。"""
    db_path = f"{tmp_path}/a/b/../c/subly.db?uri=true"
    assert _refusal_or_pass(monkeypatch, db_path) is not None
    assert sorted(p.name for p in tmp_path.iterdir()) == [], "自检不得创建任何文件或目录"


def test_symlink_to_the_db_file_counts_as_present(monkeypatch, tmp_path, symlink):
    """指向数据库文件的符号链接算「文件在」——有的部署用软链接指向实际库。"""
    from app import main

    real = tmp_path / "real" / "subly.db"
    link = tmp_path / "link.db"
    real.parent.mkdir()
    real.write_bytes(b"")
    symlink(link, real)
    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, str(link))
    main._refuse_stale_data_dir()  # 不抛


@pytest.fixture
def in_process_app(monkeypatch, tmp_path):
    """在测试进程内使用真实 lifespan / init_engine 的夹具：隔离 cwd，收尾时还原全局状态。

    产出 (settings, probes)。probes 记录启动流程是否走到了种子/调度——这两步在
    测试进程里不能真的执行（会启动后台调度线程、改写全局数据），所以只记录。
    """
    from app import database, main

    monkeypatch.chdir(tmp_path)  # 相对 DB_PATH 与任何落盘都落在临时目录
    probes = {"seed": 0, "scheduler": 0}
    monkeypatch.setattr(main, "seed_all", lambda db: probes.__setitem__("seed", probes["seed"] + 1))
    monkeypatch.setattr(
        main.scheduler, "start_scheduler", lambda: probes.__setitem__("scheduler", probes["scheduler"] + 1)
    )
    # lifespan 里安全配置校验排在自检之前；测试进程的默认配置过不了它，放行以便走到被测逻辑
    monkeypatch.setattr(main.settings, "allow_insecure_defaults", True)
    yield main.settings, probes
    database.reset_engine()
    main.scheduler.shutdown_scheduler()


def _run_startup():
    """跑真实 lifespan：启动段走到就绪后立即进入关闭段。"""
    import asyncio

    from app import main

    async def run():
        async with main.lifespan(main.app):
            pass

    asyncio.run(run())


def _files(directory: Path) -> list[str]:
    """目录下（递归）的所有普通文件相对路径，排序。不跟踪符号链接。

    分隔符固定为 "/"：断言里写的是字面量（如 "data/subly.db"），Windows 上
    str(relative_to(...)) 会给出反斜杠，同一条断言在那个平台上必然失败。"""
    return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file())


def _entries(directory: Path) -> list[str]:
    """目录下（递归）的所有目录项名字，排序。包含符号链接本身（哪怕是悬空的）。"""
    return sorted(p.name for p in directory.rglob("*"))


def test_db_removed_after_guard_passes_fails_without_creating_a_db(in_process_app, monkeypatch):
    """自检放行后、首次连接前库文件消失：启动必须失败，且绝不新建数据库。

    自检只约束「检查那一刻」。若连接仍带创建标志，会在原路径新建空库，随后种子
    流程在里面按环境变量重建管理员——与「整个目录是空的」是同一种后果。保证来自
    连接方式本身，所以这里用真实的自检、真实的 init_engine 与 create_all，只把
    「文件恰好消失」安插在自检与初始化之间。"""
    from app import database

    settings, probes = in_process_app
    db_file = Path.cwd() / DATA_DIR_REL / "subly.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")  # 自检时文件在
    settings.db_path = str(db_file)
    settings.data_initialized = "true"

    real_init = database.init_engine

    def init_then_vanish(*args, **kwargs):
        db_file.unlink()  # ← 竞态：自检刚放行，文件在首次连接前消失
        return real_init(*args, **kwargs)

    monkeypatch.setattr(database, "init_engine", init_then_vanish)
    with pytest.raises(OperationalError, match="unable to open database file") as excinfo:
        _run_startup()
    assert isinstance(excinfo.value.__cause__, sqlite3.OperationalError), "应保留 SQLite 的原始错误，不翻译、不吞掉"

    assert probes == {"seed": 0, "scheduler": 0}, "启动失败前不得进入种子与调度"
    assert _files(db_file.parent) == [], "库文件消失后不得新建任何文件（含 WAL/SHM）"
    assert db_file.exists() is False


def test_db_removed_after_guard_passes_unguarded_still_creates_a_db(in_process_app, monkeypatch):
    """对照：同一个竞态，不设 DATA_INITIALIZED 时照旧新建空库（全新部署的零配置）。

    证明上一条用例的失败来自「标记 + 只打开已存在的库」，而不是装置让任何启动都失败。"""
    from app import database

    settings, probes = in_process_app
    db_file = Path.cwd() / DATA_DIR_REL / "subly.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")
    settings.db_path = str(db_file)
    settings.data_initialized = ""

    real_init = database.init_engine

    def init_then_vanish(*args, **kwargs):
        db_file.unlink()
        return real_init(*args, **kwargs)

    monkeypatch.setattr(database, "init_engine", init_then_vanish)
    _run_startup()  # 启动成功

    assert probes == {"seed": 1, "scheduler": 1}
    assert db_file.exists(), "不设标记时保持原行为：库不在就新建"
    con = sqlite3.connect(db_file)
    try:
        tables = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    finally:
        con.close()
    assert tables > 0


@pytest.mark.parametrize("fragment", ["plain/subly.db", "with space/sub ly.db", "hash#dir/percent%file.db"])
def test_guarded_url_uses_file_uri_and_preserves_special_path_bytes(in_process_app, fragment):
    """设了标记时的连接方式：file: URI + mode=rw，原有的驱动参数保留。

    路径里的空格、#、% 在 file: URI 中有特殊含义，文件名必须整体百分号编码，
    否则不是打不开，就是在别的名字上建出新文件。这里断言交给 sqlite3 的实际
    参数，并用真实连接确认打开的就是那个文件。"""
    from sqlalchemy.engine import make_url

    from app import database

    db_file = Path.cwd() / fragment
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")
    url = f"sqlite:///{db_file}?timeout=10"

    target = database._existing_file_url(make_url(url))
    assert target.database.startswith("file:"), "database 段必须以 file: 开头，否则 SQLite 不把它当 URI"
    filename, opts = database._sqlite_connect_target(target)
    assert opts["uri"] is True
    assert opts["timeout"] == 10.0, "URL 里原有的驱动参数要保留"
    assert filename.endswith("?mode=rw"), "mode 必须是 rw（不带 c：不创建）"
    decoded = unquote(filename[len("file://") : -len("?mode=rw")])
    assert decoded.startswith("/") and "?" not in decoded, "URI 的 path 段应以 / 开头（authority 为空）且不含查询分隔符"
    # path 段与本地路径的关系随平台而定（Windows 的盘符路径前面多一个 /，UNC 的两个前导
    # 分隔符留在 path 里），所以「解码后等于本地路径」只在 POSIX 上成立；各平台通用的
    # 证据是下面那条：SQLite 实际打开到的文件就是它。
    if os.name == "posix":
        assert decoded == str(db_file), "POSIX 上解码后应还原成原路径"

    engine = database.init_engine(url, require_existing=True)
    with engine.connect() as conn:
        opened = conn.exec_driver_sql("PRAGMA database_list").one()[2]
    database.reset_engine()

    assert opened == str(db_file), "应打开到精确的那个文件"
    assert _files(db_file.parent) == [db_file.name], "不得出现旁路文件"


def test_guarded_url_ignores_create_mode_from_the_caller(in_process_app):
    """调用方 URL 里写了 mode=rwc：标记为真值时它的创建语义必须失效，交给 SQLite 的
    查询串固定是 mode=rw——否则「不新建库」的保证会被一条配置绕开。

    注意方言的行为：带 uri=true 时，URL 里它不认识的查询参数（这里的 mode=rwc）会被
    拼进文件名，所以文件名是 subly.db%3Fmode%3Drwc。这与未设标记时它要找的文件是
    同一个名字，已有实例不会被误拒；本用例只管查询串，文件名由下一条磁盘用例覆盖。
    只断言交给驱动的参数，不碰文件，所以在任何平台上都运行。"""
    from sqlalchemy.engine import make_url

    from app import database

    target = database._existing_file_url(make_url("sqlite:///data/subly.db?mode=rwc&uri=true&timeout=10"))
    filename, opts = database._sqlite_connect_target(target)
    assert opts["uri"] is True
    assert opts["timeout"] == 10.0, "驱动参数保留"
    assert filename.split("?")[1] == "mode=rw", "mode 由这里固定，不沿用调用方的 rwc"


@_windows_reserved_name
def test_caller_create_mode_does_not_create_a_file_on_disk(in_process_app):
    """同一个保证落到真实连接上：未设标记时调用方的 mode=rwc 会创建文件，标记为真值时
    不创建、能打开已存在的那个文件、不产生旁路文件。

    装置前提要用到一个名字里带 ? 的文件（Windows 文件名不允许），所以整条用例在
    Windows 上跳过；驱动参数层面的断言在上一个用例里，各平台都运行。"""
    from app import database

    db_dir = Path.cwd() / "mode"
    db_dir.mkdir()
    literal_name = "subly.db?mode=rwc"  # 带 uri=true 时，未识别的查询参数被拼进文件名
    db_file = db_dir / literal_name
    url = f"sqlite:///{db_dir}/subly.db?mode=rwc&uri=true&timeout=10"

    # 装置自证：未设标记时这条 URL 的 mode=rwc 生效——文件不在就被创建
    unguarded = database.init_engine(url)
    with unguarded.connect():
        pass
    database.reset_engine()
    assert _files(db_dir) == [literal_name], "装置前提：未设标记时 mode=rwc 会创建文件"
    db_file.unlink()

    engine = database.init_engine(url, require_existing=True)
    with pytest.raises(OperationalError, match="unable to open database file"):
        with engine.connect():
            pass
    assert _files(db_dir) == [], "带标记时文件不在就不得创建（哪怕调用方写了 mode=rwc）"

    db_file.write_bytes(b"")  # 文件在：打开的就是这个名字带 ? 的文件
    with engine.connect() as conn:
        opened = conn.exec_driver_sql("PRAGMA database_list").one()[2]
    database.reset_engine()
    assert opened == str(db_file)
    assert _files(db_dir) == [literal_name], "不得出现旁路文件"


@pytest.mark.parametrize(
    "fragment",
    [
        "plain/subly.db",
        "with space/sub ly.db",
        "hash#dir/percent%file.db",
        "literal/sub%3Fmode%3Drwc.db",
        "中文目录/数据库.db",
        # 双引号是 Windows 文件名的保留字符：那里建不出这个文件，只跳过这一个参数
        pytest.param("quote'and\"plus+plus& amp.db", marks=_windows_reserved_name),
    ],
)
def test_guarded_engine_opens_the_exact_file_for_special_paths(in_process_app, fragment):
    """各种特殊字符的路径都打开到精确的那个文件，目录里不出现旁路文件。"""
    from app import database

    db_file = Path.cwd() / fragment
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"")

    engine = database.init_engine(f"sqlite:///{db_file}", require_existing=True)
    with engine.connect() as conn:
        opened = conn.exec_driver_sql("PRAGMA database_list").one()[2]
        conn.exec_driver_sql("CREATE TABLE probe(x)")
        conn.commit()
    database.reset_engine()

    assert opened == str(db_file)
    assert db_file.stat().st_size > 0, "写入应落在那个文件里"
    assert _files(db_file.parent) == [db_file.name], "不得出现旁路文件"


def test_guarded_engine_opens_existing_zero_byte_database(in_process_app):
    """0 字节的已有文件是合法的空库：能打开、能写入（不只是 isfile 判存在）。"""
    from app import database

    db_file = Path.cwd() / "subly.db"
    db_file.write_bytes(b"")

    engine = database.init_engine(f"sqlite:///{db_file}", require_existing=True)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE probe(x)")
    database.reset_engine()

    assert db_file.stat().st_size > 0


@posix_paths_only  # 断言依赖 POSIX realpath 非严格模式的行为（忽略途中的 ENOTDIR）
def test_guarded_open_does_not_use_realpath_as_open_target(in_process_app, tmp_path, symlink):
    """预检与打开是两件事：连接目标用方言给的文件名，不拿 realpath 的结果。

    布局：link.db -> marker/sub/../../subly.db，marker 是普通文件，<cwd>/subly.db
    是另一个文件。realpath 的非严格模式忽略途中的 ENOTDIR，把路径解析到
    <cwd>/subly.db 并判为「存在」，预检因此放行（已知偏差）；而内核打开 link.db
    时同样遇到 ENOTDIR，SQLite 打不开。

    若拿 realpath 的结果当连接目标，会悄悄连到 <cwd>/subly.db——一个用户没有
    配置的文件——并把表建进去。这里锁定：连接失败、报 SQLite 原始错误、
    <cwd>/subly.db 不被改写、不出现别的文件。"""
    from app import main

    settings, probes = in_process_app
    (Path.cwd() / "marker").write_bytes(b"not a directory")
    symlink(Path.cwd() / "link.db", "marker/sub/../../subly.db")
    bystander = Path.cwd() / "subly.db"
    bystander.write_bytes(b"")  # 装置前提：realpath 落到这里且文件存在
    settings.db_path = str(Path.cwd() / "link.db")
    settings.data_initialized = "true"
    assert os.path.realpath(settings.db_path) == str(bystander), "装置前提：realpath 落到旁观文件"

    main._refuse_stale_data_dir()  # 预检放行——已知偏差，不假装预检万能

    with pytest.raises(OperationalError, match="unable to open database file"):
        _run_startup()

    assert probes == {"seed": 0, "scheduler": 0}
    assert bystander.stat().st_size == 0, "不得改写 realpath 落到的那个旁观文件"
    assert _entries(Path.cwd()) == ["link.db", "marker", "subly.db"], "不得新建任何文件或目录"


def test_guarded_engine_cannot_recreate_db_on_a_new_connection(in_process_app):
    """运行期：已有引擎在库文件被移走后，新建连接失败且不重建。

    「不创建」是对每个新连接生效的，不只是启动那一次——所以存储在运行期掉线
    （库文件消失）时也不会在原路径长出一个空库。"""
    from app import database

    db_file = Path.cwd() / "subly.db"
    db_file.write_bytes(b"")

    engine = database.init_engine(f"sqlite:///{db_file}", require_existing=True)
    with engine.connect() as conn:
        conn.exec_driver_sql("CREATE TABLE probe(x)")
        conn.commit()
    engine.dispose()  # 丢弃池内连接，下一次 connect 一定新建连接
    db_file.unlink()
    with pytest.raises(OperationalError, match="unable to open database file"):
        with engine.connect():
            pass
    database.reset_engine()

    assert _files(Path.cwd()) == [], "运行期新建连接时不得重建数据库文件"


def test_unguarded_startup_keeps_default_connection_behaviour(in_process_app):
    """不设标记时（require_existing=False）连接方式不被改写，库不在就新建——与改动前一致。

    走真实 lifespan：若「只打开已存在的库」被错误地无条件加上，全新部署将永远
    无法建库，这条用例会第一个失败。"""
    from app import database

    settings, probes = in_process_app
    db_file = Path.cwd() / "fresh" / "subly.db"  # 父目录也不存在：交给 build_url 去建
    settings.db_path = str(db_file)
    settings.data_initialized = ""

    _run_startup()  # 启动成功

    assert probes == {"seed": 1, "scheduler": 1}
    assert db_file.exists(), "未设标记时保持零配置：库不在就新建"
    assert "mode=rw" not in str(database.engine.url) and "file:" not in str(database.engine.url), "未设标记时不得改写连接方式"


@pytest.mark.parametrize(
    ("flag", "message"),
    [("true", "DATA_INITIALIZED 已设置但找不到数据库文件"), (" TURE ", "DATA_INITIALIZED 的值无效")],
    ids=["missing-db", "invalid-flag"],
)
def test_refusal_raises_before_the_engine_is_initialized(app_root, monkeypatch, flag, message):
    """自检先于 init_engine()——不依赖日志字符串的直接断言。

    把 init_engine 换成探针后直接跑 lifespan 的启动段：预期拿到拒启错误，
    且探针从未被调用。这样即使初始化日志被移除或降级，顺序仍然被锁住。"""
    import asyncio

    from app import database, main

    calls = []
    monkeypatch.setattr(database, "init_engine", lambda *a, **kw: calls.append("init_engine"))
    # lifespan 里安全配置校验排在自检之前；测试进程用的是默认密钥，会先被它
    # 拦下。这里只在本用例内放行，以便走到要验证的自检。
    monkeypatch.setattr(main.settings, "allow_insecure_defaults", True)
    _set_flag(monkeypatch, flag)
    _point_db_at(monkeypatch, str(_db_file(app_root)))  # 不存在：data/ 尚未创建

    async def run_startup():
        async with main.lifespan(main.app):
            raise AssertionError("启动本应被拒绝，不应进入运行态")

    with pytest.raises(RuntimeError, match=message):
        asyncio.run(run_startup())
    assert calls == [], "自检必须先于 init_engine()，但引擎已被初始化"


def test_refusal_message_contains_db_path(monkeypatch, tmp_path):
    """拒绝原因里带上数据库文件的绝对路径，便于从容器日志直接定位挂载问题。"""
    from app import main

    db_path = str(tmp_path / "missing" / "subly.db")
    _set_flag(monkeypatch, "true")
    _point_db_at(monkeypatch, db_path)
    with pytest.raises(RuntimeError, match="DATA_INITIALIZED") as excinfo:
        main._refuse_stale_data_dir()
    assert db_path in str(excinfo.value)
    assert not (tmp_path / "missing").exists()


@process_group_only
def test_flag_set_in_dotenv_file_is_honored(app_root, logs):
    """DATA_INITIALIZED 写在 cwd 的 .env 文件里（源码部署 / config.py 的 env_file）
    同样生效，不能只在进程环境变量里生效。

    回归用例：最初实现直接读 os.environ，而 pydantic-settings 读 .env 只填充
    Settings、不回写 os.environ，导致 .env 里设了 true 也被静默放行。

    必须直接调 _run_app 且不传 DATA_INITIALIZED：_refusal() 会把它注入进程
    环境，那样即使应用完全不读 .env 也会被拒，用例就成了假的。"""
    app_root.mkdir(parents=True)
    (app_root / ".env").write_text(
        "JWT_SECRET=test-jwt-secret-0123456789abcdef0123456789abcdef\n"
        "DATA_INITIALIZED=true\n",
        encoding="utf-8",
    )
    logs.mkdir(parents=True)
    # 进程环境里确实不带 DATA_INITIALIZED
    code, log = _run_app(app_root, None, expect_exit=True, log_dir=logs)
    assert "DATA_INITIALIZED" not in _ENV_BASE

    assert code == STARTUP_FAILURE, f"只靠 .env 里的 DATA_INITIALIZED 也应拒绝启动；日志：\n{log[-2000:]}"
    assert "DATA_INITIALIZED" in log, f"应输出拒绝原因；日志：\n{log[-2000:]}"
    assert not _db_file(app_root).exists()


@process_group_only
def test_uvicorn_workers_env_keeps_parent_alive_and_restarts_refused_workers(app_root, logs):
    """Subly 以多 worker 运行时，被拒的启动不会让进程退出——容器重启策略因此
    不触发。

    文档对 DATA_INITIALIZED 的承诺是有条件的：「以单个 worker、关闭自动重载
    的方式运行时」启动失败才退出并由重启策略重试。这条用例锁定条件的另一半：
    UVICORN_WORKERS=2 时监督进程在观察窗内不退出、持续把拒启退出的 worker 换成
    替补，每次都再次拒启，但始终不建库。

    用例证明到什么程度：观察窗内拒启记录持续增加，其中至少 1 条来自「攒够 6 条
    之后」才被拉起的替补；窗内父进程没有退出。它不证明「不会自动恢复」——用例
    始终不给数据库；若挂载后来能看到了，替补是可以直接启动成功的，那不需要容器
    退出。窗外的情形见阶段三的注释。"""
    with _spawn_app(app_root, {"DATA_INITIALIZED": "true", "UVICORN_WORKERS": str(MULTI_WORKER_WORKERS)}, logs) as (proc, log_path):
        def parent_exited():
            if proc.poll() is not None:
                _fail_with_log(f"多 worker 下父进程不应退出，却以 {proc.returncode} 退出", log_path)

        def counts() -> tuple[int, int, str]:
            """读一次日志，返回 (拒启条数, worker 死亡条数, 这份日志)。三个值出自同一次读取。"""
            log = _read_log(log_path)
            r, d = _supervisor_counts(log)
            return r, d, log

        last = {}  # wait_for 最后一次读到的日志快照；失败文案里的条数与日志尾部都从这里取

        def wait_for(predicate, budget: float) -> bool:
            """有界轮询：谓词成立返回 True，到上限仍不成立返回 False（由调用方断言）。

            谓词收到的是一份日志快照（拒启条数, 死亡条数, 日志）。超时那一刻的那份快照留在
            last 里：失败文案里的条数和日志尾部必须出自同一份日志，否则会报出「6 条（不足 6）」
            这种自相矛盾的话——判定不成立之后日志还在增长，另读一次就不是判定时看到的了。"""
            deadline = time.monotonic() + budget
            while True:
                snapshot = counts()
                last.clear()
                last.update(r=snapshot[0], d=snapshot[1], log=snapshot[2])
                if predicate(*snapshot):
                    parent_exited()
                    return True
                parent_exited()
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.1)

        def stage_failure(message: str):
            """用 wait_for 超时时的那份快照拼失败文案：条数与日志尾部同源。"""
            pytest.fail(f"{message}；日志：\n{last['log'][-3000:]}")

        # 阶段一：等首条拒启。worker 要先冷启动（解释器启动 + 导入应用）才会失败，慢机器上
        # 这段时间较长，所以单独给期限，不占用后面的观察窗口。
        if not wait_for(lambda r, d, log: r >= 1, MULTI_WORKER_FIRST_REFUSAL_TIMEOUT):
            stage_failure(f"{MULTI_WORKER_FIRST_REFUSAL_TIMEOUT:.0f}s 内没有出现拒启记录（worker 死亡 {last['d']} 条）")

        # 阶段二：攒够拒启记录（至少 6 条 = 至少 4 个替补拒启过，见常量处的说明）。
        # 没达标就带着日志失败：后面的游标以「已经攒够」为前提。
        if not wait_for(lambda r, d, log: r >= MULTI_WORKER_MIN_REFUSALS, MULTI_WORKER_MAX_WATCH):
            stage_failure(
                f"{MULTI_WORKER_MAX_WATCH:.0f}s 内只观察到 {last['r']} 条拒启（不足 {MULTI_WORKER_MIN_REFUSALS}），"
                f"worker 死亡 {last['d']} 条{_slow_start_hint(last['r'], last['d'])}"
            )

        # 阶段三：证明监督进程在游标之后又做过替换。游标取在阶段二达标的那一刻；
        # 日志只追加，所以游标之后的拒启记录都是那之后才落盘的。但其中最多有 2 条
        # 可能来自「游标时刻已经启动、还没冷启动完」的在途替补（worker 槽位只有两个），
        # 算不得游标之后的新动作——所以要求 3 条：第 3 条只能来自游标之后才被拉起的替补。
        # 这里选拒启条数，是因为它只依赖应用自己的日志行，不耦合 uvicorn 的日志文案。
        # 换成「游标之后新出现一条 worker 死亡记录」不够严格：监督进程记下死亡、拉起替补
        # 之前停住时，另一槽位的在途替补随后写出的拒启会让那个判法满足，而它并没有在
        # 游标之后拉起过替补；按拒启条数（≥3）则不会。
        # 这仍证明不了「此刻监督进程活着」：有限的观察窗内，按日志计数只能说明「窗内
        # 发生过什么」——监督进程若在游标之后再替换过、然后才停住，这里区分不出来。
        cursor = last["r"]  # 阶段二达标那一刻读到的拒启条数；日志只追加，所以之后数到的都是新增的
        # 这是用例自身的前提，不是对被测系统的检验：阶段三把「游标之后的记录」当作新证据，
        # 游标若记少了（或被写错成更早的位置），阶段二攒下的记录就会冒充新证据。
        assert cursor >= MULTI_WORKER_MIN_REFUSALS, f"游标记录的拒启数低于阶段二门槛：{cursor}"

        progressed = wait_for(lambda r, d, log: r - cursor >= MULTI_WORKER_TAIL_REFUSALS, MULTI_WORKER_TAIL_BUDGET)
        # 通过路径上的累计证据：uvicorn 自己记的 worker 死亡 = 已经被替换过的次数。初始 worker
        # 没有这一行，所以至少 4 条（与 6 条拒启相对应）；它不依赖应用日志的文案。
        final_died = last["d"]
        final_log = last["log"]

        if not progressed:
            stage_failure(
                f"攒够 {MULTI_WORKER_MIN_REFUSALS} 条拒启记录后 {MULTI_WORKER_TAIL_BUDGET:.0f}s 内只新增 {last['r'] - cursor} 条"
                f"（不足 {MULTI_WORKER_TAIL_REFUSALS}），worker 死亡 {last['d']} 条{_slow_start_hint(last['r'], last['d'])}"
            )
        assert final_died >= 4, f"uvicorn 只记了 {final_died} 条 worker 死亡；日志：\n{final_log[-3000:]}"
        parent_exited()  # 父进程在多次重拉之后必须仍然存活（不退出 = 重启策略不会触发）
        assert "database_engine_initialized" not in _read_log(log_path)
        assert not _db_file(app_root).exists(), "多 worker 反复拒启也不得建库"


@process_group_only
def test_explicit_single_worker_overrides_worker_environment(app_root, logs):
    """显式 --workers 1 时，UVICORN_WORKERS / WEB_CONCURRENCY 都不生效：仍按单个
    worker 运行，启动被拒即以启动失败码退出。

    worker 数的来源有优先级：--workers → UVICORN_WORKERS → WEB_CONCURRENCY
    （仅前两者都没给时才读）。所以环境里残留着多 worker 的变量、而启动命令
    显式写了 --workers 1 时，自动重试照常成立。"""
    code, log = _run_app(
        app_root,
        {"DATA_INITIALIZED": "true", "UVICORN_WORKERS": "2", "WEB_CONCURRENCY": "2"},
        expect_exit=True,
        log_dir=logs,
        uvicorn_args=("--workers", "1"),
    )

    assert code == STARTUP_FAILURE, f"应以 uvicorn 启动失败码退出；日志：\n{log[-2000:]}"
    assert len(_REFUSED.findall(log)) == 1, f"单个 worker 被拒启应当只拒一次；日志：\n{log[-2000:]}"
    assert not _db_file(app_root).exists()


# 不起子进程（见用例里的说明），所以不要求 POSIX 进程组，各个平台都跑
@pytest.mark.parametrize(
    ("budget_name", "log_at_read", "read_at_timeout", "expected_message"),
    [
        pytest.param(
            "MULTI_WORKER_FIRST_REFUSAL_TIMEOUT",
            lambda n: _multi_worker_log(0, 0),
            0,
            "0s 内没有出现拒启记录（worker 死亡 0 条）",
            id="stage1-no-refusal",
        ),
        pytest.param(
            "MULTI_WORKER_MAX_WATCH",
            lambda n: _multi_worker_log(1, 0),
            1,
            f"0s 内只观察到 1 条拒启（不足 {MULTI_WORKER_MIN_REFUSALS}），worker 死亡 0 条",
            id="stage2-too-few-refusals",
        ),
        # 死亡记录多于拒启记录：阶段二的文案要把「慢启动」的线索接在后面
        pytest.param(
            "MULTI_WORKER_MAX_WATCH",
            lambda n: _multi_worker_log(3, 5),
            1,
            f"0s 内只观察到 3 条拒启（不足 {MULTI_WORKER_MIN_REFUSALS}），worker 死亡 5 条{_slow_start_hint(3, 5)}",
            id="stage2-slow-start-hint",
        ),
        # 日志在两次读取之间长了：第 1 次读到 1 条（阶段一达标），第 2 次读到 2 条（阶段二超时）。
        # 失败文案必须报「2 条」、并附上第 2 次读到的那份日志——条数取自一次读取、日志取自
        # 另一次读取的话，这里会失败。
        pytest.param(
            "MULTI_WORKER_MAX_WATCH",
            lambda n: _multi_worker_log(1 + n, 0),
            1,
            f"0s 内只观察到 2 条拒启（不足 {MULTI_WORKER_MIN_REFUSALS}），worker 死亡 0 条",
            id="stage2-log-grows-between-reads",
        ),
        # 日志随读取在长：第 0 次读到 6 条拒启（阶段一达标），第 1 次 8 条（阶段二达标，游标记在 8），
        # 第 2 次 9 条（游标之后新增 1 条，不足 3 → 阶段三超时），第 3 次 11 条。
        # 每次读到的都不一样，下面这些写错才看得出来：游标不是记在达标那一刻（另读一次会拿到 9，
        # 新增就报 2）、拼日志尾部时又读了一次（会附上第 3 次读到的日志）、拼提示时又读了一次（第 3 份的
        # 死亡数 13 多于拒启数 11，会冒出一条提示；判定那一刻是 9 条拒启、7 条死亡，没有提示）。
        # 拒启取成 6、8、9 而不是更大的数：游标若被写错成更早的位置（如阶段一看到的 6），9 − 6 = 3 会让
        # 阶段三反而达标，用例等不到超时分支，同样失败。
        # 样本还带 80 行启动日志（4000 多个字符）：日志尾部只取最后 3000 个字符，开头被截掉。
        pytest.param(
            "MULTI_WORKER_TAIL_BUDGET",
            lambda n: _multi_worker_log(*((6, 4), (8, 6), (9, 7), (11, 13))[min(n, 3)], filler_lines=80),
            2,
            f"攒够 {MULTI_WORKER_MIN_REFUSALS} 条拒启记录后 0s 内只新增 1 条"
            f"（不足 {MULTI_WORKER_TAIL_REFUSALS}），worker 死亡 7 条",
            id="stage3-no-progress-after-cursor",
        ),
        # 下面两个参数的样本同样「每次读取都不一样」（第 0 份 6 条 → 阶段一达标，第 1 份 8 条 → 阶段二达标、
        # 游标记在 8，第 2 份是阶段三的判定依据）：这样游标记错、快照取错在这两个参数上也看得出来。
        # 两个参数的期望文案都写死数字，不引用被测的门槛常量。
        #
        # 门槛的边界：游标之后新增 2 条不算进展，仍然超时；第 3 条才算。用例要求 3 条的理由是「游标时刻
        # 在途的替补最多 2 个」（见多 worker 用例里的说明）；门槛一旦被调低，在途替补写出的拒启就会冒充
        # 游标之后的新证据。期望文案若引用门槛常量，门槛从 3 改成 2 时它会跟着变成「不足 2」——
        # 上面那个参数的期望正是这样写的，所以抓不到这个改法（新增仍只有 1 条，照样超时）。
        pytest.param(
            "MULTI_WORKER_TAIL_BUDGET",
            lambda n: _multi_worker_log(*((6, 4), (8, 6), (10, 8))[min(n, 2)]),
            2,
            "攒够 6 条拒启记录后 0s 内只新增 2 条（不足 3），worker 死亡 8 条",
            id="stage3-two-new-refusals-are-not-progress",
        ),
        # 慢启动提示在阶段三的调用点：死亡数多于拒启数时，文案要把提示接在后面，且提示里的条数取自
        # 「判定超时那一刻」的快照（拒启 9、死亡 11），不是游标（8）。样本让 死亡 11 > 拒启 9 > 游标 8：
        # 提示的第一个参数若错取游标，仍然满足「死亡多于拒启」（11 > 8），只是把 9 报成 8——两种写法
        # 都给出提示，区别只在数字上。
        pytest.param(
            "MULTI_WORKER_TAIL_BUDGET",
            lambda n: _multi_worker_log(*((6, 4), (8, 6), (9, 11))[min(n, 2)]),
            2,
            "攒够 6 条拒启记录后 0s 内只新增 1 条（不足 3），worker 死亡 11 条"
            "。worker 死亡记录（11）多于拒启记录（9）：有 worker 没写出拒启就没了。"
            "可能的原因之一是解释器启动超过 5 秒、在应答线程起来之前被存活探测判死",
            id="stage3-slow-start-hint-uses-the-timeout-snapshot",
        ),
    ],
)
def test_multi_worker_case_reports_its_diagnosis_when_a_stage_times_out(app_root, logs, monkeypatch, budget_name, log_at_read, read_at_timeout, expected_message):
    """多 worker 用例三个阶段的超时分支都必须给出原定的诊断，而不是在拼失败文案时自己崩掉，
    文案里的条数与附上的日志尾部必须出自同一份日志。

    两处回归：
    - 第十一轮复审：阶段二、阶段三的失败文案调用 _slow_start_hint(log_path)，那个函数不接收
      参数——用例通过时不会求值这些文案，所以一直是绿的；一旦超时，看到的是 TypeError，
      原本要报的「拒启几条 / 死亡几条」和日志全都丢了。
    - 第十二轮复审：阶段二的文案先把条数数好，拼日志尾部时又读了一次日志。判定不成立之后
      日志还在增长，第二次读到的比判定时多，会报出「6 条（不足 6）」这种自相矛盾的话。

    做法：把被测阶段的预算设为 0，并把「读日志」换成用例指定的替身（monkeypatch 模块里的
    _read_log）：第 n 次读取返回 log_at_read(n)。日志里有什么、哪几个阶段会达标，都由参数
    决定，不依赖子进程的快慢：
    - stage1：日志里没有拒启 → 阶段一（等首条拒启）到不了。
    - stage2：阶段一达标（读第 0 次），阶段二攒不够 6 条（读第 1 次）。
    - stage3：阶段一、二达标（读第 0、1 次），游标记在达标那一刻看到的 8 条；第 2 次读到的才是阶段三
      的判定依据。三个 stage3 参数分别锁住：新增 1 条 → 超时；新增 2 条 → 仍然超时（门槛的边界）；
      死亡多于拒启时提示取自超时那一刻的快照（而不是游标）。门槛的另一半（新增 3 条 → 通过）由下一个
      用例锁。
    预算是 0 而谓词不成立，wait_for 读一次就到期，所以「判定超时那次」是第 read_at_timeout 次
    读取，不会真等。被测的仍然是真的用例函数、真的 wait_for 与失败文案拼装。（skipif 标记
    不包装函数，所以可以直接调用那个用例函数。）

    不起真实的子进程：_spawn_app 换成一个「父进程一直活着」的替身（poll() 恒为 None）。这
    里要测的是超时分支的文案，子进程活着就行；真起一个的话，它若抢先退出（比如监听端口
    绑定失败），用例会先报「父进程不应退出」，还附上替身日志而不是真正的报错——失败的原因
    与这里要测的东西无关。

    断言的是整条失败信息：该阶段的文案 +「；日志：」+ 判定超时那次读到的日志的最后 3000
    个字符。精确到条数与日志尾部——文案拼错（少一项、换成别的量）、抛了别的异常（回归里
    的 TypeError）、日志尾部取错（取成开头、或另读一次）都会在这里失败。"""
    reads = count()  # _read_log 每被调用一次就取下一个序号：第 n 次读取返回 log_at_read(n)
    monkeypatch.setitem(globals(), budget_name, 0.0)
    monkeypatch.setitem(globals(), "_read_log", lambda log_path: log_at_read(next(reads)))

    @contextmanager
    def parent_that_never_exits(app_root, extra_env, log_dir, **kwargs):
        yield SimpleNamespace(poll=lambda: None), log_dir / "uvicorn.log"

    monkeypatch.setitem(globals(), "_spawn_app", parent_that_never_exits)

    with pytest.raises(pytest.fail.Exception) as excinfo:
        test_uvicorn_workers_env_keeps_parent_alive_and_restarts_refused_workers(app_root, logs)

    expected_log = log_at_read(read_at_timeout)
    assert str(excinfo.value) == f"{expected_message}；日志：\n{expected_log[-3000:]}"


# 同上，不起子进程：各个平台都跑
def test_multi_worker_case_passes_once_three_new_refusals_appear_after_the_cursor(app_root, logs, monkeypatch):
    """门槛的另一半：游标之后新增 3 条就算进展，阶段三不再超时，多 worker 用例正常走完。

    上一个用例锁的是「新增 1、2 条 → 超时」。只锁这一半不够：门槛若被调高（3 → 4，或把 >= 写成 >），
    超时分支的文案照样对得上，只有「新增恰好 3 条时该通过」能把它抓出来。真实的多 worker 用例每次
    运行都走通过路径，但真实日志里新增的条数往往远多于 3，门槛被调高后要等第 4 条才通过，慢机器上
    更容易撞上超时——所以这里做一个确定性的边界样本。

    做法与上一个用例相同（不起子进程）：读日志的替身按次序返回样本，父进程替身的 poll() 恒为 None，
    阶段三的预算设成 0，然后直接调用真实的多 worker 用例函数。读第 0 份 6 条 → 阶段一达标，第 1 份
    8 条 → 阶段二达标、游标记在 8，第 2 份 11 条 → 新增 3 条，恰好达标。这个函数正常返回、不抛任何
    异常，就是断言的全部；之后的四条检查（worker 死亡不少于 4、父进程仍存活、日志里没有初始化成功、
    没有建库）也在这次调用里真的走到了。门槛若被调高，阶段三会超时并抛出 Failed——那就是这个用例
    失败的方式。

    这个样本对下面这些写法没有分辨力，如实列出：游标记少了（如取成阶段一看到的 6 条：11 − 6 = 5，
    照样达标）、门槛调低到 2（3 ≥ 2）——前者由上一个用例的三个阶段三参数锁，后者由其中「新增 2 条」
    那个参数锁。父进程替身恒活着，所以「父进程仍存活」那条检查在这里验证不了，它由真实的多 worker
    用例覆盖。"""
    reads = count()
    monkeypatch.setitem(globals(), "MULTI_WORKER_TAIL_BUDGET", 0.0)
    monkeypatch.setitem(globals(), "_read_log", lambda log_path: _multi_worker_log(*((6, 4), (8, 6), (11, 9))[min(next(reads), 2)]))

    @contextmanager
    def parent_that_never_exits(app_root, extra_env, log_dir, **kwargs):
        yield SimpleNamespace(poll=lambda: None), log_dir / "uvicorn.log"

    monkeypatch.setitem(globals(), "_spawn_app", parent_that_never_exits)

    test_uvicorn_workers_env_keeps_parent_alive_and_restarts_refused_workers(app_root, logs)


def test_slow_start_hint_states_only_what_was_seen():
    """纯函数的两个分支：死亡记录多于拒启记录时给出线索，否则不给。只陈述条数——
    拒启回溯自身不带 PID，所以提示不能让人「按 worker 去对」：那种核对做不了。"""
    assert _slow_start_hint(3, 5) == (
        "。worker 死亡记录（5）多于拒启记录（3）：有 worker 没写出拒启就没了。"
        "可能的原因之一是解释器启动超过 5 秒、在应答线程起来之前被存活探测判死"
    )
    assert _slow_start_hint(6, 4) == ""
    assert _slow_start_hint(0, 0) == ""
    assert _supervisor_counts("x RuntimeError: DATA_INITIALIZED y\nChild process [12] died\nChild process [13] died") == (1, 2)
