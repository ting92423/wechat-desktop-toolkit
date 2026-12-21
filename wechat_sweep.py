"""將微信各聊天室的新訊息附加到 Markdown 檔案。"""

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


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


class WeChatSweeper:
    def __init__(self, reader, out_dir, state_path=None):
        self.reader = reader
        self.out_dir = Path(out_dir)
        self.state_path = (Path(state_path) if state_path is not None
                           else self.out_dir / ".sweep_state.json")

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
                raise RuntimeError(f"聊天室 {username} 的分頁編號未前進")
            yield newest, [row for row in rows if row["local_id"] > cursor]
            cursor = newest

    def sweep(self, voice=False) -> dict:
        """逐頁附加新訊息，回傳更新的聊天室數與訊息數。"""
        state = {}
        if self.state_path.exists():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="./微信匯出", help="Markdown 輸出資料夾")
    parser.add_argument("--voice", action="store_true", help="語音轉文字（較慢）")
    parser.add_argument("--state", help="指定 JSON 進度檔")
    args = parser.parse_args()
    from wechat_reader import open_default

    with open_default() as reader:
        stats = WeChatSweeper(reader, args.out, args.state).sweep(voice=args.voice)
    print(f"更新 {stats['chats_updated']} 個聊天室，寫入 {stats['messages_written']} 則訊息。")


if __name__ == "__main__":
    main()
