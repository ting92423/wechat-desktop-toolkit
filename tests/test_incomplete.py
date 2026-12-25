"""讀到的資料可能不完整時，一定要讓使用者知道。"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import fakes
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

    def test_sweep_exports_what_it_can_but_reports_failure(self):
        (self.messages / "message_1.db").touch()
        error_file, out = self.temp / "sweep-error.txt", self.temp / "out"
        with fakes.fake_keys(), mock.patch.object(wechat_sweep, "ERROR_FILE", error_file), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            wechat_sweep.main(["--data-dir", str(self.data), "--out", str(out)])
        self.assertEqual(stopped.exception.code, 1)
        self.assertIn("message_1.db", error_file.read_text(encoding="utf-8"))
        self.assertIn("哈囉", "".join(p.read_text(encoding="utf-8") for p in out.glob("*.md")))


if __name__ == "__main__":
    unittest.main()
