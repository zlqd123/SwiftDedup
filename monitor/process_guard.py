# -*- coding: utf-8 -*-

"""启动/进程级守卫：崩溃日志、端口预检、关窗口快速退出、日志初始化。"""

import asyncio
import faulthandler
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from loguru import logger

# 启动前端口预检
PORT_WAIT_TRIES = 4
PORT_WAIT_INTERVAL = 5

# 进程级崩溃日志：超过上限轮转
CRASH_LOG_MAX_BYTES = 2 * 1024 * 1024


def install_crash_hooks(data_root: Path) -> None:
    """把 hub.log 覆盖不到的进程级死亡全部留档到 <data_root>/logs/crash.log。

    覆盖三类死亡：
    1. 主线程未捕获异常（traceback 默认打到 stderr，窗口一关就没了）
    2. 子线程未捕获异常（threading 默认只打到 stderr，同样会丢）
    3. 硬崩溃（faulthandler：段错误/abort/被强杀时 dump 所有线程栈）
    """
    crash_log = Path(data_root) / "logs" / "crash.log"
    try:
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        if crash_log.exists() and crash_log.stat().st_size > CRASH_LOG_MAX_BYTES:
            crash_prev = crash_log.with_suffix(".log.1")
            if crash_prev.exists():
                crash_prev.unlink()
            crash_log.rename(crash_prev)
    except Exception:
        pass  # 轮转失败不拦截启动，crash.log 大点也能用

    def _append(text: str) -> None:
        try:
            with open(crash_log, "a", encoding="utf-8", errors="replace") as f:
                f.write(text)
        except Exception:
            pass  # 崩溃路径上写日志失败只能放弃，绝不再抛

    def _fmt(header: str, exc: BaseException) -> str:
        body = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        return (f"\n{'=' * 60}\n"
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {header}\n"
                f"pid={os.getpid()} argv={' '.join(sys.argv)}\n"
                f"{'=' * 60}\n{body}\n")

    # 1. 主线程未捕获异常
    prev_hook = sys.excepthook

    def _sys_hook(t, v, tb):
        _append(_fmt("UNCAUGHT EXCEPTION (main thread)", v))
        try:
            prev_hook(t, v, tb)   # 保留默认行为：stderr 照打
        except Exception:
            pass

    sys.excepthook = _sys_hook

    # 2. 子线程未捕获异常（Python 3.8+）
    if hasattr(threading, "excepthook"):
        prev_thread_hook = threading.excepthook

        def _thread_hook(args):
            exc = args.exc_value
            name = args.thread.name if args.thread else "unknown"
            if isinstance(exc, SystemExit):
                pass  # 线程里主动 SystemExit 是正常退出手段，不算崩溃
            elif isinstance(exc, BaseException):
                _append(_fmt(f"UNCAUGHT EXCEPTION (thread '{name}')", exc))
            else:
                _append(f"\n[crash] thread '{name}' exception, no exc_value: {args}\n")
            try:
                prev_thread_hook(args)
            except Exception:
                pass

        threading.excepthook = _thread_hook

    # 3. 硬崩溃（段错误/abort）：无法格式化，只能 dump 原生栈
    try:
        fh = open(crash_log, "a", encoding="utf-8", errors="replace")
        faulthandler.enable(fh)
        # 不 close：faulthandler 需要句柄在进程生命周期内保持可用
    except Exception:
        pass  # faulthandler 不可用就退化为只抓 Python 层异常


def can_bind(host: str, port: int) -> bool:
    """能 bind 就说明端口空闲。

    Windows 的坑：已有 0.0.0.0:port 在监听时，再 bind 127.0.0.1:port
    仍然会成功（实测），所以两个地址都要试——0.0.0.0 覆盖通配监听，
    具体地址覆盖「别人只绑了 127.0.0.1」的情况。
    """
    for addr in dict.fromkeys([host, '0.0.0.0']):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):     # Windows：独占，避免假空闲
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind((addr, port))
        except OSError:
            return False
        finally:
            s.close()
    return True


def port_owner(port: int) -> str:
    """端口占用者描述，形如 `PID 21516 (python.exe)`；拿不到就返回空串"""
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'TCP'],
                             capture_output=True, timeout=6)
        text = out.stdout.decode('gbk', 'ignore')
        pids = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3].upper() == 'LISTENING' \
                    and parts[1].endswith(f':{port}'):
                if parts[4] not in pids:
                    pids.append(parts[4])
        if not pids:
            return ''
        desc = []
        for pid in pids:
            name = ''
            try:
                q = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/NH', '/FO', 'CSV'],
                                   capture_output=True, timeout=6)
                first = q.stdout.decode('gbk', 'ignore').strip().splitlines()[0]
                if first.startswith('"'):
                    name = first.split('","')[0].strip('"')
            except Exception:
                pass
            desc.append(f"PID {pid}{f' ({name})' if name else ''}")
        return '、'.join(desc)
    except Exception:
        return ''


async def wait_port_free(host: str, port: int):
    """启动前检查端口；被占用就每 5s 重试一次，最终仍被占则明确报错退出。

    所有状态同时打到 stdout（print）：端口避让发生在 loguru 初始化之前
    的场景（历史问题：曾把这条链路全部吞进隐藏窗口，用户只看到「全黑」），
    print 能保证即使 loguru 尚未就绪，窗口里也有可见的过程输出。
    """
    def _echo(msg: str):
        ts = time.strftime('%H:%M:%S')
        print(f"[{ts}] [端口] {msg}", flush=True)

    for i in range(1, PORT_WAIT_TRIES + 1):
        if can_bind(host, port):
            if i > 1:
                msg = f"端口 {port} 已释放，继续启动"
                _echo(msg)
                logger.info(msg)
            else:
                _echo(f"端口 {port} 空闲")
            return
        owner = port_owner(port)
        tip = f"（占用者：{owner}）" if owner else ""
        if i < PORT_WAIT_TRIES:
            msg = (f"端口 {port} 被占用{tip}，"
                   f"{PORT_WAIT_INTERVAL}s 后重试 [{i}/{PORT_WAIT_TRIES}]")
            _echo(msg)
            logger.warning(msg)
            await asyncio.sleep(PORT_WAIT_INTERVAL)
        else:
            msg = (f"端口 {port} 仍被占用{tip}，启动中止。"
                   f"可执行 netstat -ano | findstr :{port} 查看后 "
                   f"taskkill /F /PID <PID>")
            _echo(msg)
            logger.error(msg)
    raise SystemExit(1)


def install_console_close_handler(app):
    if os.name != 'nt':
        return
    try:
        import ctypes
        from ctypes import wintypes

        def _on_event(event: int) -> bool:
            # 2=CTRL_CLOSE_EVENT  5=CTRL_LOGOFF  6=CTRL_SHUTDOWN
            if event not in (2, 5, 6):
                return False          # Ctrl+C / Ctrl+Break 交回 Python 正常处理
            quick_exit(app, event)
            return False

        app._console_handler = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(_on_event)
        if not ctypes.windll.kernel32.SetConsoleCtrlHandler(app._console_handler, True):
            logger.debug("SetConsoleCtrlHandler 返回 0（关窗口仍走系统默认流程）")
        else:
            logger.debug("已注册控制台关闭快速退出")
    except Exception as e:
        logger.debug(f"注册控制台关闭处理失败（不影响运行）: {e}")


def quick_exit(app, event: int = 0):
    """关窗口专用：落账 → 立即终止进程（不做 asyncio 收尾，Windows 只给 5s）"""
    try:
        logger.warning(f"收到控制台关闭事件({event})，立即退出")
    except Exception:
        pass
    try:
        if app.ledger:
            app.ledger.flush(force=True)
    except Exception:
        pass
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), 0)
    finally:
        os._exit(0)          # TerminateProcess 万一失败，也在这一句走掉


def setup_logging(config):
    # Windows 控制台默认 GBK，emoji/生僻字会让 print 与 loguru 抛
    # UnicodeEncodeError（曾直接把二维码登录流程打挂）—— 统一转 UTF-8 且
    # 无法编码的字符以 ? 代替，不让编码问题打断业务。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    log_cfg = config.logging

    # [来源] 前缀：按 loguru record 的调用模块归属框架或平台
    # （插件加载后的模块名形如 sdplat.<平台名>.service，见 core/platform.py）
    def _source(record) -> str:
        parts = (record.get('name') or '').split('.')
        if parts and parts[0] in ('sdplat', 'platform') and len(parts) > 1:
            key = parts[1]
            from monitor.core.platform import display_name
            return display_name(key) or key or '框架'
        return '框架'

    def _fmt_console(record):
        return ("<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
                "<level>{level: <8}</level> | "
                f"<cyan>[{_source(record)}]</cyan> "
                "<level>{message}</level>\n{exception}")

    def _fmt_file(record):
        return ("{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | "
                f"[{_source(record)}] {{message}}\n{{exception}}")

    logger.remove()
    logger.add(sys.stdout, level=log_cfg.get('console_level', 'INFO'), colorize=True,
               format=_fmt_console)
    log_file = Path(log_cfg.get('file')
                    or config.data_root / 'logs' / 'hub.log')
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger.add(log_file, level=log_cfg.get('file_level', 'DEBUG'), encoding="utf-8",
               format=_fmt_file,
               rotation="00:00",
               retention=f"{log_cfg.get('backup_days', 7)} days")
    logger.info("日志系统初始化完成")

