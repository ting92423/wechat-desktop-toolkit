"""照說明的方式（python -I）啟動每日匯出，失敗時要留下看得懂、又不含私人資料的原因。"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import fakes
import wechat_reader
import wechat_sweep


class SweepCliTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.data = self.temp / "xwechat_files"
        patcher = mock.patch.object(wechat_sweep, "ERROR_FILE", self.temp / "sweep-error.txt")
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, *argv):
        with fakes.fake_keys(), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            wechat_sweep.main(["--data-dir", str(self.data), "--out", str(self.temp / "out"), *argv])
        return out.getvalue()

    def test_isolated_start_finds_its_modules_and_leaves_a_reason(self):
        # 複製一份程式到暫存區跑，家目錄也換成空的，確定碰不到真正的微信資料。
        app = self.temp / "app"
        app.mkdir()
        for path in fakes.ROOT.glob("*.py"):
            shutil.copy(path, app)
        self.data.mkdir()
        env = {**os.environ, "USERPROFILE": str(self.temp), "HOME": str(self.temp)}
        done = subprocess.run(
            [sys.executable, "-I", "-B", str(app / "wechat_sweep.py"),
             "--data-dir", str(self.data), "--out", str(self.temp / "out")],
            cwd=self.temp, env=env, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("ModuleNotFoundError", done.stderr)
        self.assertIn("找不到微信帳號資料夾", done.stderr)
        self.assertIn("找不到微信帳號資料夾", next(app.glob("sweep-error-*.txt")).read_text(encoding="utf-8"))

    def test_error_file_has_no_private_names_and_goes_away_after_success(self):
        fakes.make_account(self.data, "acct_private", ["哈囉"])
        leak = PermissionError(13, "Permission denied", "測試聯絡人_0123.md")
        for error in (leak, KeyError("測試聯絡人"), RuntimeError("acct_private")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(wechat_reader.WeChatReader, "chats", side_effect=error), \
                    self.assertRaises(SystemExit):
                self.run_main()
            text = self.logs()[0].read_text(encoding="utf-8")
            self.assertNotIn("測試聯絡人", text)
            self.assertNotIn("acct_private", text)
        self.run_main()
        self.assertEqual(self.logs(), [])

    def test_known_reason_is_kept(self):
        fakes.make_account(self.data, "acct", ["哈囉"])
        (self.data / "acct" / "db_storage" / "session" / "session.db").unlink()
        with self.assertRaises(SystemExit):
            self.run_main()
        self.assertIn("找不到 session/session.db", self.logs()[0].read_text(encoding="utf-8"))

    def logs(self):
        return sorted(self.temp.glob("sweep-error*.txt"))

    def two_accounts(self):
        fakes.make_account(self.data, "acct_a", ["甲的訊息"], fakes.T0)
        fakes.make_account(self.data, "acct_b", ["乙的訊息"], fakes.T0 + 999)

    def test_success_of_one_job_keeps_the_error_of_another(self):
        self.two_accounts()
        broken = self.data / "acct_a" / "db_storage" / "message" / "message_1.db"
        broken.touch()
        with self.assertRaises(SystemExit):
            self.run_main("--account", "acct_a")
        self.run_main("--account", "acct_b")
        self.assertEqual(len(self.logs()), 1)
        self.assertIn("message_1.db", self.logs()[0].read_text(encoding="utf-8"))
        broken.unlink()
        self.run_main("--account", "acct_a")
        self.assertEqual(self.logs(), [])

    def test_other_accounts_left_out_are_recorded_without_names(self):
        self.two_accounts()
        with self.assertRaises(SystemExit) as stopped:
            self.run_main()
        self.assertEqual(stopped.exception.code, 1)
        text = self.logs()[0].read_text(encoding="utf-8")
        self.assertIn("還有 1 個微信帳號這次沒有匯出", text)
        self.assertNotIn("acct_", text)
        exported = "".join(p.read_text(encoding="utf-8") for p in (self.temp / "out").glob("*.md"))
        self.assertIn("乙的訊息", exported)  # 最近使用的那個照樣匯出

    def test_bad_arguments_stay_recorded_when_another_job_succeeds(self):
        self.two_accounts()
        with self.assertRaises(SystemExit):
            self.run_main("--acount", "acct_a")
        self.run_main("--account", "acct_b")
        self.assertIn("參數不對", self.logs()[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
