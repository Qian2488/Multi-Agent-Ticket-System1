import datetime
import logging
import os
import sys
import threading
import time
from logging.handlers import TimedRotatingFileHandler

#以脚本方式直接运行本文件时，sys.path[0] 是 utils 目录而不是项目根目录，
#顶层包名 utils 会解析不到，这里显式把项目根目录补进搜索路径
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from utils.path_tools import get_abs_path

#日志保存根目录
LOG_ROOT = get_abs_path("logs")
#确保日志的目录存在，如果不存在就去进行创建一个
os.makedirs(LOG_ROOT,exist_ok=True)

#默认保留 14 天；可用环境变量 LOG_RETENTION_DAYS 覆盖
DEFAULT_LOG_RETENTION_DAYS = 14
LOG_ROTATE_WHEN = "midnight"

#启动清理的进程内/跨进程保护：同一进程只跑一次，多进程用锁文件避免并发删除
_PRUNE_MUTEX = threading.Lock()
_PRUNE_DONE = False
_PRUNE_LOCK_NAME = ".prune.lock"
_PRUNE_LOCK_STALE_SECONDS = 3600

#日志的格式配置  error info debug
DEFAULT_LOG_FORMAT = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s'
)


def get_log_retention_days(default: int = DEFAULT_LOG_RETENTION_DAYS) -> int:
    """读取保留天数；非法或非正数回退到默认值，避免误删或永不清理。"""
    raw = os.environ.get("LOG_RETENTION_DAYS")
    if raw is None or not str(raw).strip():
        return default
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return days if days > 0 else default


def _is_log_artifact(name: str) -> bool:
    """只清理本项目生成的 *.log 以及轮转后的 *.log.<suffix>，不碰其他文件。"""
    lower = name.lower()
    return lower.endswith(".log") or ".log." in lower


def prune_old_logs(
    log_dir: str = LOG_ROOT,
    retention_days: int | None = None,
    now: float | None = None,
) -> list[str]:
    """删除 log_dir 中超过保留期的日志文件，返回被删除的路径列表。

    仅处理 *.log / *.log.* 文件；当前正在写入的日志只要最近有更新就不会被删除。
    这是底层清理函数，手动入口为 `python -m utils.logger_handler --prune-logs`。
    启动清理默认关闭，只有 CS_LOG_PRUNE_ON_STARTUP 显式为真值时才会在导入时执行一次。
    """
    days = get_log_retention_days() if retention_days is None else int(retention_days)
    if days <= 0:
        return []
    cutoff = (time.time() if now is None else now) - days * 86400
    removed: list[str] = []
    try:
        entries = list(os.scandir(log_dir))
    except OSError:
        return removed
    for entry in entries:
        try:
            if not entry.is_file() or not _is_log_artifact(entry.name):
                continue
            if entry.stat().st_mtime < cutoff:
                os.remove(entry.path)
                removed.append(entry.path)
        except OSError:
            #单个文件被占用或权限不足时跳过，不影响其他日志清理
            continue
    return removed


def _prune_enabled() -> bool:
    """启动清理是显式 opt-in：仅 CS_LOG_PRUNE_ON_STARTUP 为真值时才执行。

    默认不清理，避免部署/测试时因误设 LOG_RETENTION_DAYS 删除历史日志；
    手动清理仍可随时执行 `python -m utils.logger_handler --prune-logs`。
    """
    return str(os.environ.get("CS_LOG_PRUNE_ON_STARTUP", "0") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _acquire_prune_lock(log_dir: str) -> tuple[int, str] | tuple[None, str]:
    """创建跨进程锁文件；返回 (fd, path)，拿不到锁时 fd 为 None。"""
    lock_path = os.path.join(log_dir, _PRUNE_LOCK_NAME)
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode("ascii", "ignore"))
            except OSError:
                pass
            return fd, lock_path
        except FileExistsError:
            # 上次进程崩溃可能留下锁文件；超过 1 小时后视为陈旧锁并重试一次
            try:
                if time.time() - os.path.getmtime(lock_path) <= _PRUNE_LOCK_STALE_SECONDS:
                    return None, lock_path
                os.remove(lock_path)
            except OSError:
                return None, lock_path
        except OSError:
            return None, lock_path
    return None, lock_path


def prune_old_logs_once(
    log_dir: str = LOG_ROOT,
    retention_days: int | None = None,
    now: float | None = None,
) -> list[str]:
    """启动时清理一次过期日志：显式 opt-in，进程内幂等，多进程用锁文件互斥。

    只有 CS_LOG_PRUNE_ON_STARTUP 为真值时才会真正清理；其他 worker 正在清理时
    直接返回 []（说明清理已在推进），不阻塞启动。
    """
    global _PRUNE_DONE

    if _PRUNE_DONE or not _prune_enabled():
        return []
    with _PRUNE_MUTEX:
        if _PRUNE_DONE or not _prune_enabled():
            return []
        fd, lock_path = _acquire_prune_lock(log_dir)
        if fd is None:
            _PRUNE_DONE = True
            return []
        try:
            return prune_old_logs(log_dir=log_dir, retention_days=retention_days, now=now)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.remove(lock_path)
            except OSError:
                pass
            _PRUNE_DONE = True


def get_logger(
    name: str = "agent",
    console_level: int = logging.INFO,
    file_level: int = logging.DEBUG,
    log_file = None,
    retention_days: int | None = None,
) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(logging.DEBUG)

    #避免重复添加Handler
    if logger.handlers:
        return logger
    
    #控制台Handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(DEFAULT_LOG_FORMAT)

    logger.addHandler(console_handler)

    #文件Handler
    if not log_file:   #日志文件的存放路径
        log_file = os.path.join(LOG_ROOT,f"{name}_{datetime.datetime.now().strftime('%y%m%d')}.log")

    #按天轮转，backupCount 控制保留份数，避免单个日志无限增长
    days = get_log_retention_days() if retention_days is None else int(retention_days)
    file_handler = TimedRotatingFileHandler(
        log_file,
        when=LOG_ROTATE_WHEN,
        interval=1,
        backupCount=max(1, days),
        encoding='utf-8',
    )
    file_handler.setLevel(file_level)
    file_handler.setFormatter(DEFAULT_LOG_FORMAT)

    logger.addHandler(file_handler)

    return logger

#快捷获得日志器
logger = get_logger()

#启动清理默认关闭；仅 CS_LOG_PRUNE_ON_STARTUP=1/true/yes/on 时按 LOG_RETENTION_DAYS
#清理过期 *.log（只处理日志文件，不碰 *.sql / *.dump）。测试进程始终跳过。
try:
    _removed_on_startup = [] if "pytest" in sys.modules else prune_old_logs_once()
    if _removed_on_startup:
        logger.info("启动清理过期日志 %d 个（保留 %d 天）",
                    len(_removed_on_startup), get_log_retention_days())
except Exception:  # noqa: BLE001 - 清理失败不能阻断服务启动
    logger.warning("启动清理过期日志失败")

#测试 / 手动清理：python -m utils.logger_handler --prune-logs
if __name__ == '__main__':
    if "--prune-logs" in sys.argv:
        removed_files = prune_old_logs()
        print(f"已清理 {len(removed_files)} 个超过 {get_log_retention_days()} 天的日志文件")
        for removed_file in removed_files:
            print(removed_file)
    else:
        logger.info("信息日志")
        logger.error("错误日志")
        logger.warning("警告日志")
        logger.debug("调试日志")
