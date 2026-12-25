"""語音轉文字：缺模型要講清楚怎麼補，匯出時沒轉成功的之後要補得回來。"""

import contextlib
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests import fakes
import asr_worker
import download_asr_model
import line_asr
import wechat_reader
import wechat_sweep

NOT_READY = {"text": None, "seconds": None, "error": "還沒下載語音模型", "setup_error": True}
FAILED = {"text": None, "seconds": None, "error": "解不開"}


class ModelTest(unittest.TestCase):
    def test_missing_model_tells_which_command_to_run(self):
        class LocalEntryNotFoundError(FileNotFoundError):
            pass

        with mock.patch.object(asr_worker, "WhisperModel", create=True,
                               side_effect=LocalEntryNotFoundError("offline")) as model, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(RuntimeError) as caught:
            asr_worker.Engine("small", "cpu", 1)
        self.assertTrue(model.call_args.kwargs["local_files_only"])  # 轉文字一律離線
        self.assertIn("python -I download_asr_model.py --model small", str(caught.exception))

    def test_missing_package_is_marked_as_setup_problem(self):
        with tempfile.TemporaryDirectory() as temp:
            worker = Path(temp) / "worker.py"  # 不管這台電腦有沒有裝，都當成沒裝
            worker.write_text(
                f"import sys\nsys.path.insert(0, {str(fakes.ROOT)!r})\n"
                "sys.modules['faster_whisper'] = None\nsys.dont_write_bytecode = True\n"
                "import asr_worker\nsys.exit(asr_worker.main())\n", encoding="utf-8")
            audio = Path(temp) / "a.wav"
            audio.write_bytes(b"x")
            with mock.patch.object(line_asr, "WORKER", str(worker)):
                result = line_asr.transcribe([audio], python=sys.executable)[0]
        self.assertTrue(result["error"])
        self.assertTrue(result["setup_error"])

    def test_download_command_downloads_the_model_the_worker_uses(self):
        package = types.ModuleType("faster_whisper")
        package.download_model = mock.Mock()
        with mock.patch.dict(sys.modules, faster_whisper=package), \
                contextlib.redirect_stdout(io.StringIO()):
            download_asr_model.main([])
        package.download_model.assert_called_once_with(asr_worker.MODEL_IDS[asr_worker.DEFAULT_MODEL])


class SweepVoiceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data, self.out = Path(temp.name) / "xwechat_files", Path(temp.name) / "out"
        fakes.make_account(self.data, "acct", [None, "中間的文字", None])

    def sweep(self, day, **result):
        """在指定的日子跑一次 --voice；回傳 (統計, 這次叫了幾次轉文字)。"""
        with fakes.fake_keys(), mock.patch.object(wechat_sweep, "_today", return_value=day), \
                mock.patch.object(wechat_reader.WeChatReader, "transcribe_voice", **result) as transcribe, \
                wechat_reader.open_default(data_dir=self.data) as reader:
            stats = wechat_sweep.WeChatSweeper(reader, self.out).sweep(voice=True)
        return stats, transcribe.call_count

    def text(self):
        return "".join(p.read_text(encoding="utf-8") for p in self.out.glob("*.md"))

    def test_not_ready_stops_after_one_try_and_recovers_the_same_day(self):
        stats, calls = self.sweep("2026-01-01", return_value=NOT_READY)
        self.assertEqual((stats["messages_written"], stats["voices_waiting"], calls), (3, 2, 1))
        for day in range(2, 8):  # 環境一直沒裝好，也不能把語音放棄掉
            self.sweep(f"2026-01-{day:02}", return_value=NOT_READY)
        stats, _ = self.sweep("2026-01-07", return_value={"text": "補好了", "seconds": 1, "error": None})
        self.assertEqual((stats["messages_written"], stats["voices_waiting"]), (0, 0))
        self.assertEqual(self.text().count("（補轉語音）補好了"), 2)
        self.assertEqual(self.text().count("中間的文字"), 1)  # 不能倒退進度、重寫舊訊息

    def test_bad_voice_is_tried_once_a_day_then_given_up(self):
        self.assertEqual(self.sweep("2026-01-01", return_value=FAILED)[1], 2)
        self.assertEqual(self.sweep("2026-01-01", return_value=FAILED)[1], 0)
        self.assertEqual(self.sweep("2026-01-02", return_value=FAILED)[1], 2)
        stats, _ = self.sweep("2026-01-03", return_value=FAILED)
        self.assertEqual((stats["voices_waiting"], stats["voices_given_up"]), (0, 2))
        self.assertEqual(self.sweep("2026-01-04", return_value=FAILED)[1], 0)

    def test_one_broken_voice_does_not_stop_the_export(self):
        stats, _ = self.sweep("2026-01-01", side_effect=OSError("壞掉的語音"))
        self.assertEqual(stats["messages_written"], 3)
        self.assertIn("中間的文字", self.text())

    def test_missing_pilk_is_reported_not_raised(self):
        with fakes.fake_keys(), wechat_reader.open_default(data_dir=self.data) as reader, \
                mock.patch.dict(sys.modules, wechat_asr=None):
            reader._media = object()
            result = reader.transcribe_voice(fakes.FRIEND, 1)
        self.assertTrue(result["setup_error"])
        self.assertIn("pip install", result["error"])


if __name__ == "__main__":
    unittest.main()
