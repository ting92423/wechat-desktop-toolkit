"""將微信各聊天室的新訊息附加到 Markdown 檔案。"""

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import traceback

if __name__ == "__main__" and sys.flags.isolated:  # -I 不會自動加入程式所在的資料夾
    sys.path.insert(0, str(Path(__file__).resolve().parent))

# 排程用 pythonw 跑時沒有畫面，沒匯出成功的原因寫成紀錄檔。每個工作各有一份（見 _error_file），
# 成功時只刪自己的；這個檔名本身只用在參數看不懂、還分不出是哪個工作的時候。
ERROR_FILE = Path(__file__).resolve().with_name("sweep-error.txt")
# 這幾支程式丟出的訊息都是固定文字，可以寫進紀錄檔。
_SAFE_SOURCES = {"wechat_db.py", "wechat_key.py", "wechat_reader.py", "wechat_sweep.py"}


def _line(value):
    return " ".join(str(value or "").splitlines())


def _filename(name, username):
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]', "", name)
    clean = clean[:100].strip(" .") or "聊天室"
    suffix = hashlib.sha256(username.encode()).hexdigest()[:16]
    return f"{clean}_{suffix}.md"


def _save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            json.dump(state, temp, ensure_ascii=False, indent=2)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _load_state(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


_VOICE_DAYS = 3  # 同一則語音最多試幾天（一天一次），之後不再重試
_ACCOUNT = "__account__"  # 進度檔裡記「這是哪個微信帳號的進度」；聊天室識別碼不會長這樣


def _today():
    return f"{datetime.now():%Y-%m-%d}"


def _entry(timestamp, sender, content):
    when = datetime.fromtimestamp(timestamp)
    return f"- {when:%Y-%m-%d %H:%M:%S} {_line(sender)}：{_line(content)}\n"


class WeChatSweeper:
    def __init__(self, reader, out_dir, state_path=None):
        self.reader = reader
        self.out_dir = Path(out_dir)
        self.state_path = (Path(state_path) if state_path is not None
                           else self.out_dir / ".sweep_state.json")
        self.account = getattr(reader, "account", None)
        self.moved = False  # 改放帳號子資料夾時為 True
        if self.account:
            self._separate_account(custom_state=state_path is not None)

    def _separate_account(self, custom_state):
        """訊息編號每個帳號各自從頭算，共用進度會漏掉訊息，所以第二個帳號改放自己的子資料夾。"""
        own_dir = self.out_dir / self.account
        own_state = (self.state_path.with_name(
            f"{self.state_path.stem}-{self.account}{self.state_path.suffix}")
            if custom_state else own_dir / ".sweep_state.json")
        if self.state_path.exists():
            owner = _load_state(self.state_path).get(_ACCOUNT)
            if owner == self.account:
                return
            # 舊版進度檔沒記帳號。只有一個帳號時就是它的，否則無法確定，寧可另外從頭匯出。
            if owner is None and self.reader.sole_account and not own_state.exists():
                return
        elif not own_state.exists():
            return
        self.out_dir, self.state_path, self.moved = own_dir, own_state, True

    def _transcribe(self, username, local_id):
        if self._voice_stopped:
            return {"error": self._voice_stopped}
        try:
            result = self.reader.transcribe_voice(username, local_id)
        except Exception as exc:  # 一則壞掉的語音不能讓整批匯出停住
            return {"error": type(exc).__name__}
        if result.get("setup_error"):  # 缺套件或模型，後面每一則都會失敗，這次不再試
            self._voice_stopped = result["error"]
        return result

    def _remember_voice(self, username, name, msg):
        """記下沒轉成功的語音。進度照樣往前走，所以要靠這份清單下次補轉。"""
        self._voices[f"{username}#{msg['local_id']}"] = {
            "username": username, "name": name, "local_id": msg["local_id"], "time": msg["time"],
            "sender": str(msg.get("sender_name") or msg.get("sender_id")),
            "days": 0 if self._voice_stopped else 1,  # 環境沒裝好不算在天數裡
            "tried": "" if self._voice_stopped else _today(),
        }

    def _retry_voices(self):
        """補轉之前失敗的語音，成功就附加在檔案最後。回傳這次放棄幾則。"""
        given_up = 0
        for key, item in list(self._voices.items()):
            if item["tried"] == _today():
                continue
            result = self._transcribe(item["username"], item["local_id"])
            if self._voice_stopped:
                break
            if result.get("error"):
                item.update(days=item["days"] + 1, tried=_today())
                if item["days"] >= _VOICE_DAYS:
                    del self._voices[key]
                    given_up += 1
            else:
                text = (result.get("text") or "").strip()
                if text:
                    self._append(item["username"], item["name"], [
                        _entry(item["time"], item["sender"], f"（補轉語音）{text}")])
                del self._voices[key]
            _save_state(self.voice_path, self._voices)
        return given_up

    def _append(self, username, name, lines):
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / _filename(name, username)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            if stream.tell() == 0:
                stream.write(f"# {_line(name)}（{_line(username)}）\n\n")
            stream.writelines(lines)

    def _content(self, username, name, msg, voice):
        kind = msg["type"]
        if kind in ("text", "app"):
            return msg.get("text")
        if kind == "system":
            return msg.get("text") or "[系統訊息]"
        if kind == "voice":
            if voice:
                result = self._transcribe(username, msg["local_id"])
                if result.get("error"):
                    self._remember_voice(username, name, msg)
                if not result.get("error") and (result.get("text") or "").strip():
                    return result["text"]
                if result.get("seconds") is not None:
                    return f"[語音 {result['seconds']}秒]"
            return "[語音]"
        labels = {"image": "[圖片]", "video": "[影片]", "sticker": "[貼圖]", "file": "[檔案]"}
        return labels.get(kind, f"[未支援類型 {msg.get('raw_type')}]")

    def _pages(self, username, cursor):
        while True:
            rows = self.reader.messages_after(username, cursor)
            if not rows:
                return
            # 只以最大編號推進，避免重複頁造成無限迴圈或重寫舊訊息。
            newest = max(row["local_id"] for row in rows)
            if newest <= cursor:
                raise RuntimeError("聊天室的分頁編號未前進")
            yield newest, [row for row in rows if row["local_id"] > cursor]
            cursor = newest

    def sweep(self, voice=False) -> dict:
        """逐頁附加新訊息，回傳更新的聊天室數、訊息數，以及語音補轉的狀況。"""
        self.voice_path = self.state_path.with_name(
            f"{self.state_path.stem}_voice{self.state_path.suffix}")
        self._voices = _load_state(self.voice_path)
        self._voice_stopped = None
        given_up = self._retry_voices() if voice else 0
        state = _load_state(self.state_path)
        if self.account:
            state[_ACCOUNT] = self.account
        updated = written = 0
        for chat in self.reader.chats():
            username = chat["username"]
            name = chat.get("display_name") or username
            start = state.get(username, 0)
            for newest, rows in self._pages(username, start):
                lines = []
                for msg in rows:
                    sender = msg.get("sender_name") or msg.get("sender_id")
                    lines.append(_entry(msg["time"], sender, self._content(username, name, msg, voice)))
                self._append(username, name, lines)
                if voice and self._voices:  # 要在進度往前之前存好，中斷時才不會漏掉
                    _save_state(self.voice_path, self._voices)
                state[username] = newest
                _save_state(self.state_path, state)
                written += len(rows)
            if state.get(username, 0) > start:
                updated += 1
        return {"chats_updated": updated, "messages_written": written,
                "voices_waiting": len(self._voices) if voice else 0,
                "voices_given_up": given_up, "voice_problem": self._voice_stopped}


def _safe_reason(exc):
    """給紀錄檔用的原因。一般錯誤訊息可能帶路徑、檔名（含聊天室名稱）或帳號，只留種類和位置。"""
    frames = traceback.extract_tb(exc.__traceback__)
    source = Path(frames[-1].filename).name if frames else ""
    where = f"（{source}:{frames[-1].lineno}）" if frames else ""
    if getattr(exc, "log_text", None):
        return exc.log_text
    if isinstance(exc, ModuleNotFoundError):
        return f"缺少套件或程式檔 {exc.name}，請重新執行 setup.cmd。"
    if isinstance(exc, OSError) and exc.strerror:
        return f"{exc.strerror}{where}"
    if source in _SAFE_SOURCES and type(exc) in (RuntimeError, ValueError, FileNotFoundError):
        return str(exc)
    return f"{type(exc).__name__}{where}"


def _error_file(args):
    """同一組參數固定用同一個紀錄檔。檔名只放短代碼，不露出帳號或路徑。"""
    job = dict(vars(args))
    for name in ("out", "state", "data_dir"):  # 相對路徑和完整路徑算同一個工作
        if job[name]:
            job[name] = os.path.normcase(os.path.abspath(job[name]))
    code = hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest()[:8]
    return ERROR_FILE.with_name(f"{ERROR_FILE.stem}-{code}{ERROR_FILE.suffix}")


def _write_error(path, reason):
    text = (f"{datetime.now():%Y-%m-%d %H:%M:%S} 匯出沒有完整成功\n{reason}\n"
            "想看完整訊息，請在終端機手動執行一次同樣的匯出指令。\n")
    if path == ERROR_FILE:
        text += "這個檔不會自動刪除，處理好之後請自己刪掉。\n"
    try:
        path.write_text(text, encoding="utf-8")
    except OSError:
        return  # 連紀錄都寫不進去時，仍以結束碼回報失敗
    print(f"原因記在 {path.name}")


def main(argv=None):
    """執行一次匯出。失敗時除了結束碼，也把原因留在這個工作的紀錄檔。"""
    error_file = ERROR_FILE
    try:
        args = _parse(argv)
        error_file = _error_file(args)
        problems = _run(args)
    except SystemExit as exc:
        if exc.code:
            _write_error(error_file, "指令的參數不對，請對照說明檢查。")
        raise
    except Exception as exc:
        _write_error(error_file, _safe_reason(exc))
        sys.exit(f"匯出失敗：{exc}")
    if problems:  # 能匯出的都匯出了，但仍有缺漏，不能當成正常完成
        _write_error(error_file, "\n".join(problems))
        sys.exit(1)
    error_file.unlink(missing_ok=True)


def _parse(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="./微信匯出", help="Markdown 輸出資料夾")
    parser.add_argument("--voice", action="store_true", help="語音轉文字（較慢）")
    parser.add_argument("--state", help="指定 JSON 進度檔")
    from wechat_account import add_arguments
    add_arguments(parser)
    return parser.parse_args(argv)


def _run(args):
    """匯出一次，回傳還有哪些缺漏（不含私人資料）；沒有就是空清單。"""
    from wechat_reader import open_default

    with open_default(args.account, args.data_dir) as reader:
        for notice in reader.notices:
            print(notice)
        sweeper = WeChatSweeper(reader, args.out, args.state)
        if sweeper.moved:
            print(f"這個資料夾已有別的帳號（或分不出帳號）的匯出，這次改存到：{sweeper.out_dir}")
        stats = sweeper.sweep(voice=args.voice)
    print(f"更新 {stats['chats_updated']} 個聊天室，寫入 {stats['messages_written']} 則訊息。")
    problems = []
    if stats["voices_waiting"]:
        reason = stats["voice_problem"] or "這次沒轉成功"
        problems.append(f"有 {stats['voices_waiting']} 則語音還沒轉成文字：{reason}。之後加 --voice 匯出時會自動再試。")
    if stats["voices_given_up"]:
        problems.append(f"有 {stats['voices_given_up']} 則語音試了 {_VOICE_DAYS} 天都轉不出來，不再重試。")
    for problem in problems:
        print(problem)
    if reader.other_accounts:  # 畫面上已列出名稱；紀錄檔只寫數量
        problems.append(
            f"還有 {reader.other_accounts} 個微信帳號這次沒有匯出，只匯出了最近使用的那一個。"
            "請每個要匯出的帳號各排一個工作，引數加 --account <帳號資料夾名稱>；"
            "只要匯出一個帳號，也請用 --account 指定它，就不會再提醒。")
    return ([reader.incomplete] if reader.incomplete else []) + problems


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):  # pythonw 沒有這兩個
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    main()
