"""讀到的資料可能不完整時，一定要讓使用者知道。"""

import contextlib
import io
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests import fakes
import wechat_db
import wechat_reader
import wechat_sweep


class IncompleteTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.data = self.temp / "xwechat_files"
        self.messages = fakes.make_account(self.data, "acct", ["哈囉"]) / "db_storage" / "message"

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with fakes.fake_keys(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            wechat_reader.main(["--data-dir", str(self.data), *argv])
        return out.getvalue(), err.getvalue()

    def test_reader_warns_only_when_there_are_more_message_files(self):
        (self.messages / "message_fts.db").touch()  # 不是分檔，不該警告
        self.assertNotIn("不完整", self.cli("find", "沒有這個詞")[1])
        (self.messages / "message_1.db").touch()
        out, err = self.cli("find", "沒有這個詞")
        self.assertIn("message_1.db", err)
        self.assertNotIn("message_1.db", out)

    def test_reader_tells_how_fresh_the_data_is_while_wechat_is_open(self):
        self.assertNotIn("更新到", self.cli("rows", fakes.FRIEND)[1])
        (self.messages / "message_0.db-wal").write_bytes(b"x" * 32)
        out, err = self.cli("rows", fakes.FRIEND)
        self.assertIn(f"更新到 {datetime.fromtimestamp(fakes.T0):%Y-%m-%d %H:%M}", err)
        self.assertNotIn("更新到", out)

    def read_while_file_changes(self, times):
        """每次讀完最後一頁前，模擬微信寫回主檔（大小不變、修改時間變）。"""
        path = self.messages / "message_0.db"
        last_page = path.stat().st_size // 4096
        original, left = wechat_db._authenticate, [times]

        def authenticate(page, number, mac_key):
            original(page, number, mac_key)
            if number == last_page and left[0]:
                left[0] -= 1
                os.utime(path, (fakes.T0 + 10 + left[0],) * 2)

        with mock.patch.object(wechat_db, "_authenticate", authenticate), \
                wechat_db.WeChatDB(path, fakes.KEY) as db:
            return db.data_time

    def test_file_changed_during_read_is_read_again(self):
        self.assertEqual(self.read_while_file_changes(1), fakes.T0 + 10)

    def test_file_that_keeps_changing_is_not_used(self):
        with self.assertRaises(ValueError):
            self.read_while_file_changes(99)

    def test_sweep_exports_what_it_can_but_reports_failure(self):
        (self.messages / "message_1.db").touch()
        error_file, out = self.temp / "sweep-error.txt", self.temp / "out"
        with fakes.fake_keys(), mock.patch.object(wechat_sweep, "ERROR_FILE", error_file), \
                contextlib.redirect_stdout(io.StringIO()) as printed, self.assertRaises(SystemExit) as stopped:
            wechat_sweep.main(["--data-dir", str(self.data), "--out", str(out)])
        self.assertEqual(stopped.exception.code, 1)
        (log,) = self.temp.glob("sweep-error-*.txt")
        self.assertIn(log.name, printed.getvalue())
        self.assertIn("message_1.db", log.read_text(encoding="utf-8"))
        self.assertIn("哈囉", "".join(p.read_text(encoding="utf-8") for p in out.glob("*.md")))


if __name__ == "__main__":
    unittest.main()
