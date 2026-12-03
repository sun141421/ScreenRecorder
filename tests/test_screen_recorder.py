from __future__ import annotations

import contextlib
import datetime as dt
import io
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import screen_recorder as sr  # noqa: E402


# 测试默认用系统临时目录；在受限沙箱里可通过环境变量指向可写目录。
TEST_BASE = Path(
    os.environ.get("SCREEN_RECORDER_TEST_TMP") or tempfile.gettempdir()
)


@contextlib.contextmanager
def temp_output():
    TEST_BASE.mkdir(parents=True, exist_ok=True)
    path = TEST_BASE / f"screen_recorder_test_{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)



class ParseIntervalTests(unittest.TestCase):
    def test_valid_intervals(self) -> None:
        cases = {
            "60": 60.0,
            "1.5": 1.5,
            "30s": 30.0,
            "5m": 300.0,
            "1h": 3600.0,
            " 2 m ": 120.0,
            "0.1": 0.1,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertAlmostEqual(sr.parse_interval(text), expected)

    def test_invalid_intervals(self) -> None:
        for text in ["0", "0.01", "-1", "", "abc", "10x", "1.2.3", "ms"]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    sr.parse_interval(text)


class PrepareOutputTests(unittest.TestCase):
    def test_creates_output_and_partial(self) -> None:
        with temp_output() as tmp:
            output = tmp / "captures"
            sr.prepare_output_dir(output)
            self.assertTrue(output.is_dir())
            self.assertTrue((output / sr.PARTIAL_DIR_NAME).is_dir())

    def test_rejects_file_path(self) -> None:
        with temp_output() as tmp:
            target = tmp / "not_a_dir"
            target.write_text("x", encoding="utf-8")
            with self.assertRaises(NotADirectoryError):
                sr.prepare_output_dir(target)

    def test_resolve_output_is_absolute(self) -> None:
        resolved = sr.resolve_output("some_relative_dir")
        self.assertTrue(resolved.is_absolute())
        self.assertEqual(resolved, resolved.resolve())


class SaveScreenshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = temp_output()
        self.output = self._tmp_ctx.__enter__()
        sr.prepare_output_dir(self.output)

    def tearDown(self) -> None:
        self._tmp_ctx.__exit__(None, None, None)

    def test_filename_format(self) -> None:
        now = dt.datetime(2026, 12, 3, 14, 52, 1, 123456)
        self.assertEqual(sr.screenshot_filename(now), "14-52-01-123.png")
        now = dt.datetime(2026, 12, 3, 14, 52, 1, 7000)
        self.assertEqual(sr.screenshot_filename(now), "14-52-01-007.png")

    def test_save_png_and_clean_partial(self) -> None:
        from PIL import Image

        now = dt.datetime(2026, 12, 3, 14, 52, 1, 123456)
        image = Image.new("RGB", (4, 4), (255, 0, 0))
        saved = sr.save_screenshot(image, self.output, now)

        self.assertEqual(
            saved, self.output / "2026-12-03" / "14-52-01-123.png"
        )
        self.assertTrue(saved.is_file())
        self.assertEqual(list((self.output / sr.PARTIAL_DIR_NAME).iterdir()), [])
        with Image.open(saved) as loaded:
            self.assertEqual(loaded.format, "PNG")
            self.assertEqual(loaded.size, (4, 4))

    def test_collision_adds_suffix(self) -> None:
        from PIL import Image

        now = dt.datetime(2026, 12, 3, 14, 52, 1, 123456)
        day_dir = self.output / "2026-12-03"
        day_dir.mkdir(parents=True)
        (day_dir / "14-52-01-123.png").write_bytes(b"x")

        saved = sr.save_screenshot(
            Image.new("RGB", (2, 2), (0, 255, 0)), self.output, now
        )
        self.assertEqual(saved.name, "14-52-01-123-1.png")
        self.assertTrue(saved.is_file())

    def test_cleanup_partial_removes_leftovers(self) -> None:
        partial = self.output / sr.PARTIAL_DIR_NAME
        (partial / "leftover.png").write_bytes(b"x")
        (partial / "nested").mkdir()
        (partial / "nested" / "a.png").write_bytes(b"x")

        sr.cleanup_partial(self.output)

        self.assertEqual(list(partial.iterdir()), [])


class RetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = temp_output()
        self.output = self._tmp_ctx.__enter__()
        self.today = dt.date(2026, 12, 3)

    def tearDown(self) -> None:
        self._tmp_ctx.__exit__(None, None, None)

    def _make_day(self, name: str) -> Path:
        day = self.output / name
        day.mkdir()
        (day / "shot.png").write_bytes(b"x")
        return day

    def test_boundary_and_safety(self) -> None:
        keep_old = self._make_day("2026-11-27")  # age 6, keep
        delete_old = self._make_day("2026-11-26")  # age 7, delete
        today_dir = self._make_day("2026-12-03")
        future = self._make_day("2026-12-04")
        invalid_date = self._make_day("2026-13-01")
        plain_dir = self.output / "backup"
        plain_dir.mkdir()
        plain_file = self.output / "2026-01-01"
        plain_file.write_bytes(b"x")
        partial = self.output / sr.PARTIAL_DIR_NAME
        partial.mkdir()

        deleted = sr.cleanup_old_days(self.output, 7, today=self.today)

        self.assertEqual(deleted, [delete_old])
        self.assertFalse(delete_old.exists())
        for path in (
            keep_old,
            today_dir,
            future,
            invalid_date,
            plain_dir,
            plain_file,
            partial,
        ):
            self.assertTrue(path.exists(), path)

    def test_retention_one_keeps_only_today(self) -> None:
        today_dir = self._make_day("2026-12-03")
        yesterday = self._make_day("2026-12-02")
        older = self._make_day("2026-11-01")

        deleted = sr.cleanup_old_days(self.output, 1, today=self.today)

        self.assertCountEqual(deleted, [yesterday, older])
        self.assertTrue(today_dir.exists())
        self.assertFalse(yesterday.exists())
        self.assertFalse(older.exists())

    def test_readonly_file_can_be_removed(self) -> None:
        day = self._make_day("2025-01-01")
        target = day / "shot.png"
        os.chmod(target, stat.S_IREAD)
        try:
            deleted = sr.cleanup_old_days(self.output, 7, today=self.today)
            self.assertEqual(deleted, [day])
            self.assertFalse(day.exists())
        finally:
            if target.exists():
                os.chmod(target, stat.S_IWRITE)


class LockTests(unittest.TestCase):
    def test_lock_is_exclusive_and_reusable(self) -> None:
        with temp_output() as tmp:
            lock_path = tmp / sr.LOCK_NAME
            first = sr.InstanceLock(lock_path)
            self.assertTrue(first.acquire())
            second = sr.InstanceLock(lock_path)
            try:
                self.assertFalse(second.acquire())
            finally:
                second.release()
                first.release()

            third = sr.InstanceLock(lock_path)
            self.assertTrue(third.acquire())
            third.release()


class StopRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = temp_output()
        self.output = self._tmp_ctx.__enter__()
        sr.prepare_output_dir(self.output)
        self.stop_path = self.output / sr.STOP_NAME

    def tearDown(self) -> None:
        self._tmp_ctx.__exit__(None, None, None)

    def test_stale_stop_file_is_removed(self) -> None:
        self.stop_path.write_text("old", encoding="utf-8")
        old = time.time() - 30
        os.utime(self.stop_path, (old, old))

        self.assertTrue(sr.cleanup_stale_stop(self.stop_path, time.time()))
        self.assertFalse(self.stop_path.exists())

    def test_recent_stop_file_is_kept(self) -> None:
        self.stop_path.write_text("new", encoding="utf-8")
        self.assertFalse(
            sr.cleanup_stale_stop(self.stop_path, time.time() - 30)
        )
        self.assertTrue(self.stop_path.exists())

    def test_stop_requested_uses_start_time(self) -> None:
        self.stop_path.write_text("new", encoding="utf-8")
        now = time.time()
        self.assertTrue(sr.stop_requested(self.stop_path, now - 5))
        self.assertFalse(sr.stop_requested(self.stop_path, now + 5))

    def test_request_stop_without_instance(self) -> None:
        status = sr.request_stop(self.output, wait_seconds=0)
        self.assertEqual(status, "not_running")
        self.assertFalse(self.stop_path.exists())

    def test_request_stop_while_locked_then_released(self) -> None:
        lock = sr.InstanceLock(self.output / sr.LOCK_NAME)
        self.assertTrue(lock.acquire())
        result: dict[str, str] = {}

        def stop_worker() -> None:
            result["status"] = sr.request_stop(self.output, wait_seconds=3.0)

        worker = threading.Thread(target=stop_worker)
        worker.start()
        deadline = time.monotonic() + 3.0
        while not self.stop_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.stop_path.exists())
        lock.release()
        worker.join(timeout=5.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(result.get("status"), "stopped")
        self.assertFalse(self.stop_path.exists())

    def test_no_request_created_when_not_running(self) -> None:
        status = sr.request_stop(self.output, wait_seconds=0)
        self.assertEqual(status, "not_running")
        self.assertFalse(self.stop_path.exists())


class CliTests(unittest.TestCase):
    def test_defaults(self) -> None:
        args = sr.build_parser().parse_args([])
        self.assertFalse(args.stop)
        self.assertIsNone(args.output)
        self.assertIsNone(args.interval)
        self.assertIsNone(args.retention_days)
        self.assertIsNone(args.max_shots)
        self.assertIsNone(args.quiet)

    def test_record_values(self) -> None:
        args = sr.build_parser().parse_args(
            ["-i", "30s", "-r", "3", "-n", "2", "-q"]
        )
        self.assertAlmostEqual(args.interval, 30.0)
        self.assertEqual(args.retention_days, 3)
        self.assertEqual(args.max_shots, 2)
        self.assertTrue(args.quiet)

    def test_invalid_values_exit_2(self) -> None:
        parser = sr.build_parser()
        for argv in (["-i", "0"], ["-r", "0"], ["-n", "0"], ["-i", "abc"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        parser.parse_args(argv)
                self.assertEqual(raised.exception.code, 2)

    def test_stop_rejects_recording_options(self) -> None:
        for argv in (
            ["--stop", "-i", "30"],
            ["--stop", "-r", "3"],
            ["--stop", "-n", "2"],
            ["--stop", "-q"],
        ):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        sr.main(argv)
                self.assertEqual(raised.exception.code, 2)

    def test_stop_without_instance_returns_zero(self) -> None:
        with temp_output() as output:
            with contextlib.redirect_stdout(io.StringIO()) as captured:
                code = sr.main(["--stop", "-o", str(output)])
            self.assertEqual(code, 0)
            self.assertIn("没有正在运行的记录器", captured.getvalue())

    def test_stop_with_missing_output_returns_zero(self) -> None:
        with temp_output() as base:
            missing = base / "missing"
            with contextlib.redirect_stdout(io.StringIO()) as captured:
                code = sr.main(["--stop", "-o", str(missing)])
            self.assertEqual(code, 0)
            self.assertIn("输出目录不存在", captured.getvalue())
            self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
