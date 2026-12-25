"""電腦上留有兩個微信帳號、或資料不在預設位置時，要能照常查詢和匯出。"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import fakes
import find_key_probe
import wechat_account
import wechat_key
import wechat_reader
from wechat_sweep import WeChatSweeper


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with fakes.fake_keys(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        wechat_reader.main(argv)
    return out.getvalue(), err.getvalue()


class AccountTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / "xwechat_files"
        self.out = Path(temp.name) / "out"
        fakes.make_account(self.data, "acct_old", ["舊帳號一", "舊帳號二", "舊帳號三"], fakes.T0)

    def add_new_account(self):
        fakes.make_account(self.data, "acct_new", ["新帳號一"], fakes.T0 + 999)

    def sweep(self, account=None):
        with fakes.fake_keys(), wechat_reader.open_default(account, self.data) as reader:
            return WeChatSweeper(reader, self.out).sweep()

    def exported(self, folder):
        return "".join(p.read_text(encoding="utf-8") for p in folder.glob("*.md"))

    def test_defaults_to_most_recent_account_and_says_so(self):
        self.add_new_account()
        out, err = run_cli("--data-dir", str(self.data), "rows", fakes.FRIEND)
        self.assertIn("新帳號一", out)
        self.assertNotIn("舊帳號", out)
        self.assertIn("acct_new", err)
        self.assertIn("acct_old", err)

    def test_account_option_works_before_and_after_subcommand(self):
        self.add_new_account()
        before, _ = run_cli("--data-dir", str(self.data), "--account", "acct_old", "rows", fakes.FRIEND)
        after, _ = run_cli("rows", fakes.FRIEND, "--account", "acct_old", "--data-dir", str(self.data))
        self.assertIn("舊帳號一", before)
        self.assertEqual(before, after)

    def test_unknown_account_lists_choices_but_log_text_does_not(self):
        with self.assertRaises(wechat_account.AccountError) as caught:
            wechat_account.pick_account(self.data, "nobody")
        self.assertIn("acct_old", str(caught.exception))
        self.assertNotIn("acct_old", caught.exception.log_text)

    def test_second_account_does_not_reuse_progress(self):
        self.sweep()  # 舊帳號進度到第 3 則
        self.add_new_account()
        stats = self.sweep()
        self.assertEqual(stats["messages_written"], 1)
        self.assertIn("新帳號一", self.exported(self.out / "acct_new"))
        self.assertNotIn("新帳號", self.exported(self.out))
        self.assertEqual(self.sweep()["messages_written"], 0)
        self.assertEqual(self.sweep("acct_old")["messages_written"], 0)

    def test_progress_without_account_continues_when_only_one_account(self):
        self.out.mkdir()
        (self.out / ".sweep_state.json").write_text(json.dumps({fakes.FRIEND: 2}), encoding="utf-8")
        self.assertEqual(self.sweep()["messages_written"], 1)

    def test_progress_without_account_is_not_guessed_when_ambiguous(self):
        self.out.mkdir()
        (self.out / ".sweep_state.json").write_text(json.dumps({fakes.FRIEND: 3}), encoding="utf-8")
        self.add_new_account()
        self.assertEqual(self.sweep()["messages_written"], 1)
        self.assertIn("新帳號一", self.exported(self.out / "acct_new"))

    def test_key_search_uses_the_account_being_read_and_keeps_other_keys(self):
        self.add_new_account()
        folder = self.data / "acct_new"
        path = folder / "db_storage" / "message" / "message_0.db"
        self.assertEqual(wechat_key._any_db_path(folder), str(path))
        self.assertEqual(len(find_key_probe.find_dbs(folder)), 3)
        salt, other = path.read_bytes()[:16].hex(), "ab" * 16
        with mock.patch.object(wechat_key, "load_keys", return_value=({other: b"x" * 32}, wechat_key._NO_IMG)), \
                mock.patch.object(wechat_key, "find_keys", return_value=({salt: fakes.KEY}, None)) as find, \
                mock.patch.object(wechat_key, "store_keys") as store:
            self.assertEqual(wechat_key.get_db_key(path), fakes.KEY)
        self.assertEqual(find.call_args.args[0], folder.resolve())
        self.assertEqual(set(store.call_args.args[0]), {salt, other})


if __name__ == "__main__":
    unittest.main()
