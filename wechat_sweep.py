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

# 排程用 pythonw 跑時沒有畫面，沒匯出成功的原因寫在這裡；下次成功就刪掉。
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


_ACCOUNT = "__account__"  # 進度檔裡記「這是哪個微信帳號的進度」；聊天室識別碼不會長這樣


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

    def _content(self, username, msg, voice):
        kind = msg["type"]
        if kind in ("text", "app"):
            return msg.get("text")
        if kind == "system":
            return msg.get("text") or "[系統訊息]"
        if kind == "voice":
            if voice:
                result = self.reader.transcribe_voice(username, msg["local_id"])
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
        """逐頁附加新訊息，回傳更新的聊天室數與訊息數。"""
        state = _load_state(self.state_path)
        if self.account:
            state[_ACCOUNT] = self.account
        updated = written = 0
        for chat in self.reader.chats():
            username = chat["username"]
            name = chat.get("display_name") or username
            path = self.out_dir / _filename(name, username)
            start = state.get(username, 0)
            for newest, rows in self._pages(username, start):
                lines = []
                for msg in rows:
                    when = datetime.fromtimestamp(msg["time"])
                    sender = msg.get("sender_name") or msg.get("sender_id")
                    content = self._content(username, msg, voice)
                    lines.append(f"- {when:%Y-%m-%d %H:%M:%S} {_line(sender)}：{_line(content)}\n")
                self.out_dir.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8", newline="\n") as stream:
                    if stream.tell() == 0:
                        stream.write(f"# {_line(name)}（{_line(username)}）\n\n")
                    stream.writelines(lines)
                state[username] = newest
                _save_state(self.state_path, state)
                written += len(rows)
            if state.get(username, 0) > start:
                updated += 1
        return {"chats_updated": updated, "messages_written": written}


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


def _write_error(reason):
    text = (f"{datetime.now():%Y-%m-%d %H:%M:%S} 匯出沒有完整成功\n{reason}\n"
            "想看完整訊息，請在終端機手動執行一次同樣的匯出指令。\n")
    try:
        ERROR_FILE.write_text(text, encoding="utf-8")
    except OSError:
        pass  # 連紀錄都寫不進去時，仍以結束碼回報失敗


def main(argv=None):
    """執行一次匯出。失敗時除了結束碼，也把原因留在 ERROR_FILE。"""
    try:
        problems = _run(argv)
    except SystemExit as exc:
        if exc.code:
            _write_error("指令的參數不對，請對照說明檢查。")
        raise
    except Exception as exc:
        _write_error(_safe_reason(exc))
        sys.exit(f"匯出失敗：{exc}")
    if problems:  # 能匯出的都匯出了，但仍有缺漏，不能當成正常完成
        _write_error("\n".join(problems))
        sys.exit(1)
    ERROR_FILE.unlink(missing_ok=True)


def _run(argv):
    """匯出一次，回傳還有哪些缺漏（不含私人資料）；沒有就是空清單。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="./微信匯出", help="Markdown 輸出資料夾")
    parser.add_argument("--voice", action="store_true", help="語音轉文字（較慢）")
    parser.add_argument("--state", help="指定 JSON 進度檔")
    from wechat_account import add_arguments
    from wechat_reader import open_default
    add_arguments(parser)
    args = parser.parse_args(argv)

    with open_default(args.account, args.data_dir) as reader:
        for notice in reader.notices:
            print(notice)
        sweeper = WeChatSweeper(reader, args.out, args.state)
        if sweeper.moved:
            print(f"這個資料夾已有別的帳號（或分不出帳號）的匯出，這次改存到：{sweeper.out_dir}")
        stats = sweeper.sweep(voice=args.voice)
    print(f"更新 {stats['chats_updated']} 個聊天室，寫入 {stats['messages_written']} 則訊息。")
    return [reader.incomplete] if reader.incomplete else []


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):  # pythonw 沒有這兩個
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    main()
