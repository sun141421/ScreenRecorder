#!/usr/bin/env python3
"""按固定间隔截取整个屏幕，按天保存，并支持 --stop 安全退出。

用法示例:
    python screen_recorder.py -i 30 -o D:\\ScreenShots -r 7
    python screen_recorder.py --stop -o D:\\ScreenShots
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import logging
import os
import re
import shutil
import signal
import stat
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

__version__ = "0.1.0"

DEFAULT_INTERVAL = 60.0
DEFAULT_RETENTION_DAYS = 7
DEFAULT_OUTPUT = "screenshots"
MIN_INTERVAL = 0.1
MAX_CONSECUTIVE_FAILURES = 10
STOP_WAIT_SECONDS = 5.0
POLL_INTERVAL = 1.0

LOCK_NAME = ".recorder.lock"
STOP_NAME = ".recorder.stop"
PARTIAL_DIR_NAME = ".partial"

DAY_DIR_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
INTERVAL_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhSMH]?)\s*$")
INTERVAL_FACTORS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}

logger = logging.getLogger("screen_recorder")


def _configure_stdio() -> None:
    """避免非控制台编码环境因路径字符导致打印崩溃。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            pass


def parse_interval(text: str) -> float:
    """把 "60" / "1.5" / "30s" / "5m" / "1h" 解析成秒数。"""
    if text is None:
        raise ValueError("时间间隔不能为空")
    match = INTERVAL_PATTERN.match(str(text))
    if not match:
        raise ValueError(
            f"无效的时间间隔: {text!r}（示例: 60、1.5、30s、5m、1h）"
        )
    value = float(match.group(1)) * INTERVAL_FACTORS[match.group(2).lower()]
    if value < MIN_INTERVAL:
        raise ValueError(
            f"时间间隔必须至少为 {MIN_INTERVAL:g} 秒，当前为 {value:g} 秒"
        )
    return value


def interval_arg(text: str) -> float:
    try:
        return parse_interval(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def positive_int(text: str) -> int:
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"必须是正整数: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"必须大于等于 1: {value}")
    return value


def resolve_output(value: str | os.PathLike[str] | None) -> Path:
    """把输出目录解析成绝对路径。"""
    if value is None:
        value = DEFAULT_OUTPUT
    raw = str(value).strip()
    if not raw:
        raise ValueError("输出目录不能为空")
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法解析输出目录 {raw!r}: {exc}") from exc


def prepare_output_dir(output: Path) -> None:
    if output.exists() and not output.is_dir():
        raise NotADirectoryError(f"输出路径不是目录: {output}")
    output.mkdir(parents=True, exist_ok=True)
    (output / PARTIAL_DIR_NAME).mkdir(parents=True, exist_ok=True)


class InstanceLock:
    """基于操作系统文件锁的实例锁。

    Windows 使用 msvcrt.locking，POSIX 使用 fcntl.flock。
    锁在文件对象关闭时释放；进程崩溃也不会留下"永久占用"。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file: Optional[Any] = None

    def acquire(self) -> bool:
        if self._file is not None:
            return True

        self.path.parent.mkdir(parents=True, exist_ok=True)
        file_obj = open(self.path, "a+b")
        try:
            # 保证至少有一个字节可供加锁。
            file_obj.seek(0, os.SEEK_END)
            if file_obj.tell() == 0:
                file_obj.write(b"\0")
                file_obj.flush()
            file_obj.seek(0)

            if sys.platform == "win32":
                import msvcrt

                try:
                    msvcrt.locking(file_obj.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    file_obj.close()
                    return False
            else:
                import fcntl

                try:
                    fcntl.flock(
                        file_obj.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                    )
                except OSError:
                    file_obj.close()
                    return False
        except BaseException:
            file_obj.close()
            raise

        self._file = file_obj
        return True

    def release(self) -> None:
        file_obj = self._file
        if file_obj is None:
            return
        self._file = None
        try:
            if sys.platform == "win32":
                import msvcrt

                try:
                    file_obj.seek(0)
                    msvcrt.locking(file_obj.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                try:
                    fcntl.flock(file_obj.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            file_obj.close()


def write_stop_request(stop_path: Path) -> None:
    """以原子方式创建停止请求文件。"""
    stop_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = stop_path.with_name(f"{stop_path.name}.{os.getpid()}.tmp")
    try:
        tmp_path.write_text(
            dt.datetime.now().isoformat(timespec="seconds"), encoding="utf-8"
        )
        os.replace(tmp_path, stop_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def cleanup_stale_stop(stop_path: Path, started_at: float) -> bool:
    """删除早于本次启动的停止请求，返回是否删除。"""
    try:
        mtime = stop_path.stat().st_mtime
    except FileNotFoundError:
        return False
    if mtime >= started_at:
        return False
    try:
        stop_path.unlink()
    except FileNotFoundError:
        return False
    return True


def stop_requested(stop_path: Path, started_at: float) -> bool:
    """本次启动之后创建的停止请求才有效。"""
    try:
        return stop_path.stat().st_mtime >= started_at
    except FileNotFoundError:
        return False


def request_stop(output: Path, wait_seconds: float = STOP_WAIT_SECONDS) -> str:
    """向指定输出目录的录制器发送停止请求。

    返回:
        "not_running"  没有运行中的实例
        "stopped"      实例已退出
        "unconfirmed"  请求已写入，但等待超时
    """
    lock_path = output / LOCK_NAME
    stop_path = output / STOP_NAME

    if not output.is_dir() or not lock_path.is_file():
        return "not_running"

    probe = InstanceLock(lock_path)
    try:
        if probe.acquire():
            try:
                stop_path.unlink(missing_ok=True)
            except OSError:
                pass
            return "not_running"
    finally:
        probe.release()

    write_stop_request(stop_path)

    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        probe = InstanceLock(lock_path)
        if probe.acquire():
            try:
                stop_path.unlink(missing_ok=True)
            except OSError:
                pass
            probe.release()
            return "stopped"
        if time.monotonic() >= deadline:
            return "unconfirmed"
        time.sleep(0.1)


def handle_stop(output: Path) -> int:
    if not output.is_dir():
        print(f"没有正在运行的记录器（输出目录不存在）: {output}")
        return 0
    if not (output / LOCK_NAME).is_file():
        print(f"没有正在运行的记录器: {output}")
        return 0

    try:
        status = request_stop(output)
    except OSError as exc:
        print(f"停止失败: {exc}", file=sys.stderr)
        return 1

    if status == "stopped":
        print(f"记录器已退出: {output}")
        return 0
    if status == "not_running":
        print(f"没有正在运行的记录器: {output}")
        return 0

    print(
        f"已向 {output} 的记录器发送停止请求，"
        f"但 {STOP_WAIT_SECONDS:g} 秒内未确认退出。",
        file=sys.stderr,
    )
    return 1


def enable_dpi_awareness() -> None:
    """让截图使用物理像素，避免高分屏下截出缩放后的模糊图。"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def ensure_capture_available() -> None:
    try:
        from PIL import ImageGrab  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "缺少 Pillow，请先执行: python -m pip install -r requirements.txt"
        ) from exc


def grab_full_screen() -> Any:
    try:
        from PIL import ImageGrab
    except ImportError as exc:
        raise RuntimeError(
            "缺少 Pillow，请先执行: python -m pip install -r requirements.txt"
        ) from exc
    return ImageGrab.grab(all_screens=True)


def screenshot_filename(now: dt.datetime) -> str:
    """例如 14-52-01-123.png（毫秒减少重名）。"""
    return now.strftime("%H-%M-%S-") + f"{now.microsecond // 1000:03d}.png"


def save_screenshot(
    image: Any, output: Path, now: Optional[dt.datetime] = None
) -> Path:
    """原子保存一张截图：先写 .partial，再替换到日期目录。"""
    if now is None:
        now = dt.datetime.now()

    day_dir = output / now.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    partial_dir = output / PARTIAL_DIR_NAME
    partial_dir.mkdir(parents=True, exist_ok=True)

    stem = now.strftime("%H-%M-%S-") + f"{now.microsecond // 1000:03d}"
    final_path = day_dir / f"{stem}.png"
    suffix = 1
    while final_path.exists():
        final_path = day_dir / f"{stem}-{suffix}.png"
        suffix += 1

    partial_path = partial_dir / f"{uuid.uuid4().hex}.png"
    try:
        image.save(partial_path, format="PNG")
        os.replace(partial_path, final_path)
    except BaseException:
        try:
            partial_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final_path


def _on_rm_error(func: Callable[[str], None], path: str, exc: BaseException) -> None:
    # Windows 下只读文件需要先去掉只读属性再重试。
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_rm_error)
    else:

        def onerror(
            func: Callable[[str], None], p: str, exc_info: Any
        ) -> None:
            _on_rm_error(func, p, exc_info[1])

        shutil.rmtree(path, onerror=onerror)


def cleanup_partial(output: Path) -> None:
    """清空 .partial 临时目录。"""
    partial_dir = output / PARTIAL_DIR_NAME
    if not partial_dir.is_dir():
        return
    try:
        entries = list(partial_dir.iterdir())
    except OSError as exc:
        logger.warning("读取临时目录失败 %s: %s", partial_dir, exc)
        return

    for entry in entries:
        try:
            if entry.is_symlink() or entry.is_file():
                entry.unlink()
            elif entry.is_dir():
                _rmtree(entry)
            else:
                entry.unlink()
        except OSError as exc:
            logger.warning("清理临时文件失败 %s: %s", entry, exc)


def cleanup_old_days(
    output: Path, retention_days: int, today: Optional[dt.date] = None
) -> list[Path]:
    """删除超过保留天数的日期目录，返回已删除目录列表。

    保留含今天在内的最近 retention_days 天：
    目录日期 (today - date).days >= retention_days 时删除。
    """
    if today is None:
        today = dt.date.today()
    if retention_days < 1:
        raise ValueError("retention_days 必须大于等于 1")

    cutoff = today - dt.timedelta(days=retention_days - 1)
    deleted: list[Path] = []

    for entry in sorted(output.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            continue
        # Python 3.12+ 才有 is_junction；避免误删目录联接指向的内容。
        if getattr(entry, "is_junction", lambda: False)():
            continue
        if not entry.is_dir():
            continue
        if not DAY_DIR_PATTERN.fullmatch(entry.name):
            continue
        try:
            folder_date = dt.date.fromisoformat(entry.name)
        except ValueError:
            continue
        if folder_date > today or folder_date >= cutoff:
            continue

        try:
            _rmtree(entry)
        except OSError as exc:
            logger.warning("删除过期目录失败 %s: %s", entry, exc)
            continue
        deleted.append(entry)

    return deleted


class StopController:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.reason: Optional[str] = None

    def stop(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
        self.event.set()

    def install_signal_handlers(self) -> None:
        def handler(signum: int, frame: Any) -> None:
            try:
                name = signal.Signals(signum).name
            except (ValueError, AttributeError):
                name = f"signal {signum}"
            self.stop(f"信号 {name}")

        for attr in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, attr, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError, RuntimeError):
                pass


def wait_until(
    deadline: float,
    stop_event: threading.Event,
    should_stop: Optional[Callable[[], bool]] = None,
    poll_interval: float = POLL_INTERVAL,
) -> None:
    """等待到 deadline，期间最多每 poll_interval 秒检查一次停止条件。"""
    while not stop_event.is_set():
        if should_stop is not None and should_stop():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        stop_event.wait(min(remaining, poll_interval))


@dataclass
class RecordResult:
    exit_code: int
    shots: int
    elapsed: float


def record_loop(
    output: Path,
    interval: float,
    retention_days: int,
    max_shots: Optional[int],
    stop_path: Path,
    started_at: float,
    controller: StopController,
) -> RecordResult:
    started_mono = time.monotonic()
    deadline = started_mono
    shots = 0
    failures = 0
    last_cleanup_date = dt.date.today()

    def is_stop_requested() -> bool:
        return stop_requested(stop_path, started_at)

    while True:
        if controller.event.is_set():
            break
        if is_stop_requested():
            controller.stop("--stop 请求")
            break
        if max_shots is not None and shots >= max_shots:
            logger.info("已达到最大截图张数 %d，停止记录", max_shots)
            break

        try:
            image = grab_full_screen()
            now = dt.datetime.now()
            saved_path = save_screenshot(image, output, now)
            shots += 1
            failures = 0
            logger.info("已保存 %s（第 %d 张）", saved_path, shots)

            if now.date() != last_cleanup_date:
                last_cleanup_date = now.date()
                try:
                    deleted = cleanup_old_days(
                        output, retention_days, today=now.date()
                    )
                except OSError as exc:
                    logger.warning("跨天清理过期目录失败: %s", exc)
                else:
                    if deleted:
                        logger.info(
                            "跨天清理：删除 %d 个过期目录（%s）",
                            len(deleted),
                            ", ".join(p.name for p in deleted),
                        )

            if max_shots is not None and shots >= max_shots:
                logger.info("已达到最大截图张数 %d，停止记录", max_shots)
                break
        except Exception as exc:
            failures += 1
            logger.warning(
                "截图失败（连续 %d/%d 次）：%s",
                failures,
                MAX_CONSECUTIVE_FAILURES,
                exc,
            )
            if failures >= MAX_CONSECUTIVE_FAILURES:
                logger.error("连续截图失败达到上限，退出记录器")
                return RecordResult(
                    exit_code=1,
                    shots=shots,
                    elapsed=time.monotonic() - started_mono,
                )

        deadline += interval
        now_mono = time.monotonic()
        if deadline <= now_mono:
            skipped = int((now_mono - deadline) // interval) + 1
            deadline += skipped * interval
            logger.warning("截图耗时超过间隔，跳过 %d 个节拍", skipped)

        wait_until(deadline, controller.event, is_stop_requested)

    if controller.event.is_set():
        logger.info("收到 %s，正在安全退出", controller.reason or "停止信号")
    return RecordResult(
        exit_code=0,
        shots=shots,
        elapsed=time.monotonic() - started_mono,
    )


def run_record(
    output: Path,
    interval: float,
    retention_days: int,
    max_shots: Optional[int],
) -> int:
    try:
        ensure_capture_available()
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1

    try:
        prepare_output_dir(output)
    except OSError as exc:
        logger.error("无法准备输出目录 %s：%s", output, exc)
        return 1

    lock = InstanceLock(output / LOCK_NAME)
    try:
        if not lock.acquire():
            logger.error("该输出目录已有记录器在运行：%s", output)
            return 1
    except OSError as exc:
        logger.error("无法获取实例锁 %s：%s", output / LOCK_NAME, exc)
        return 1

    stop_path = output / STOP_NAME
    started_at = time.time()
    started_mono = time.monotonic()
    controller = StopController()
    result = RecordResult(exit_code=1, shots=0, elapsed=0.0)

    try:
        try:
            if cleanup_stale_stop(stop_path, started_at):
                logger.debug("已清理上次运行残留的停止请求")
        except OSError as exc:
            logger.warning("清理残留停止请求失败：%s", exc)

        cleanup_partial(output)
        try:
            deleted = cleanup_old_days(
                output, retention_days, today=dt.date.today()
            )
        except OSError as exc:
            logger.warning("启动清理过期目录失败：%s", exc)
        else:
            if deleted:
                logger.info(
                    "启动清理：删除 %d 个过期目录（%s）",
                    len(deleted),
                    ", ".join(p.name for p in deleted),
                )

        enable_dpi_awareness()
        controller.install_signal_handlers()
        logger.info(
            "开始记录：间隔 %g 秒，输出 %s，保留 %d 天",
            interval,
            output,
            retention_days,
        )
        logger.info(
            '停止方式：python %s --stop -o "%s"，或按 Ctrl+C',
            Path(sys.argv[0]).name,
            output,
        )

        result = record_loop(
            output=output,
            interval=interval,
            retention_days=retention_days,
            max_shots=max_shots,
            stop_path=stop_path,
            started_at=started_at,
            controller=controller,
        )
    except Exception as exc:
        logger.error("记录器异常终止：%s", exc)
        result = RecordResult(
            exit_code=1,
            shots=0,
            elapsed=time.monotonic() - started_mono,
        )
    finally:
        try:
            stop_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("删除停止请求失败：%s", exc)
        cleanup_partial(output)
        lock.release()

    logger.info(
        "记录结束：共 %d 张，用时 %.1f 秒", result.shots, result.elapsed
    )
    return result.exit_code


def setup_logging(quiet: bool) -> None:
    logging.basicConfig(
        level=logging.WARNING if quiet else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
        force=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="screen_recorder.py",
        description=(
            "按固定间隔截取整个屏幕，按天保存并自动清理过期目录；"
            "使用 --stop 让正在运行的实例安全退出。"
        ),
        epilog=(
            "示例:\n"
            "  python screen_recorder.py -i 30 -o D:\\ScreenShots -r 7\n"
            "  python screen_recorder.py --stop -o D:\\ScreenShots"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--stop",
        "--exit",
        dest="stop",
        action="store_true",
        help=(
            "停止指定输出目录下正在运行的记录器；"
            "没有实例时也安全返回（需与录制时使用相同的 -o）"
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        metavar="DIR",
        default=None,
        help=f"截图保存根目录（默认: {DEFAULT_OUTPUT}）",
    )
    parser.add_argument(
        "-i",
        "--interval",
        metavar="SECONDS",
        type=interval_arg,
        default=None,
        help=f"截图间隔（默认: {DEFAULT_INTERVAL:g} 秒；支持 30s/5m/1h）",
    )
    parser.add_argument(
        "-r",
        "--retention-days",
        metavar="DAYS",
        type=positive_int,
        default=None,
        help=f"保留天数，含今天（默认: {DEFAULT_RETENTION_DAYS}）",
    )
    parser.add_argument(
        "-n",
        "--max-shots",
        metavar="N",
        type=positive_int,
        default=None,
        help="成功截图 N 张后停止（默认: 不限）",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=None,
        help="只输出警告和错误",
    )
    return parser


def _resolve_or_error(
    parser: argparse.ArgumentParser, value: Optional[str]
) -> Path:
    try:
        return resolve_output(value)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
        raise AssertionError("unreachable")  # pragma: no cover


def main(argv: Optional[list[str]] = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.stop:
        if any(
            value is not None
            for value in (
                args.interval,
                args.retention_days,
                args.max_shots,
                args.quiet,
            )
        ):
            parser.error("--stop 仅支持 -o/--output")
        output = _resolve_or_error(parser, args.output)
        return handle_stop(output)

    output = _resolve_or_error(parser, args.output)
    setup_logging(bool(args.quiet))

    interval = (
        args.interval if args.interval is not None else DEFAULT_INTERVAL
    )
    retention_days = (
        args.retention_days
        if args.retention_days is not None
        else DEFAULT_RETENTION_DAYS
    )
    return run_record(
        output=output,
        interval=interval,
        retention_days=retention_days,
        max_shots=args.max_shots,
    )


if __name__ == "__main__":
    raise SystemExit(main())
