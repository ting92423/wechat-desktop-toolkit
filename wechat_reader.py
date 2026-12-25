"""唯讀會話查詢。rows 接受會話的 username（含群組），不接受訊息表名。"""

from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import re
import sqlite3
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import wechat_account
from wechat_contact import WeChatContacts
from wechat_message import decode_message


_COLUMNS = ("local_id", "local_type", "real_sender_id", "create_time", "message_content")
_BATCH_SIZE = 256


def _table_name(username):
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def _snippet(text, start, length):
    left = max(0, start - 20)
    right = start + length + 20
    return ("…" if left else "") + text[left:right] + ("…" if right < len(text) else "")


class WeChatReader:
    """使用呼叫端提供的三份唯讀快照，連線由呼叫端管理。"""

    def __init__(self, message_db, contact_db, session_db, media_db=None):
        self.account = None       # 帳號資料夾名稱，由 open_default 填
        self.sole_account = True  # 這台電腦上只有這一個帳號
        self.other_accounts = 0   # 沒指定帳號時，還有幾個帳號這次沒讀
        self.incomplete = None    # 有訊息檔讀不到時的說明（不含私人資料，可寫進紀錄檔）
        self.unread_media = []    # 讀不到的語音檔
        self.notices = []         # 該讓使用者知道的提醒，由命令列印到 stderr
        self._db = message_db
        self._media = media_db  # media_0.db，語音轉文字用；可為 None
        self._tables = set(message_db.tables())
        self._contacts = WeChatContacts(contact_db, session_db)
        # 聯絡人介面按編號查詢，會話則只提供 username。
        self._ids = {name: cid for cid, name in contact_db.query(
            "SELECT id, username FROM contact"
        )}
        self._sessions = session_db.query(
            "SELECT username, unread_count, last_timestamp, sort_timestamp "
            "FROM SessionTable ORDER BY COALESCE(sort_timestamp, last_timestamp, 0) DESC, username"
        )

    def _name(self, username):
        cid = self._ids.get(username)
        return username if cid is None else self._contacts.display_name(cid)

    def chats(self) -> list[dict]:
        """依會話排序時間由新到舊列出，最後訊息時間另取 last_timestamp。"""
        result = []
        for username, unread, last, sort in self._sessions:
            if not isinstance(username, str) or not username:
                continue
            table = _table_name(username)
            count = 0
            if table in self._tables:
                count = self._db.query(f'SELECT COUNT(*) FROM "{table}"')[0][0]
            result.append({
                "username": username,
                "display_name": self._name(username),
                "is_group": self._contacts.is_chatroom(username),
                "unread": unread if isinstance(unread, int) else 0,
                "last_time": last if isinstance(last, int) else sort,
                "msg_count": count,
            })
        return result

    def messages(self, chat_username, limit=50, before_id=None) -> list[dict]:
        """只接受 username。取小於 before_id 的最新一頁，頁內由舊到新。"""
        if limit <= 0 or not isinstance(chat_username, str) or not chat_username:
            return []
        table = _table_name(chat_username)
        if table not in self._tables:
            return []

        # 表名只由固定前綴和 MD5 十六進位字元組成，分頁值另行綁定。
        sql = f'SELECT {", ".join(_COLUMNS)} FROM "{table}"'
        sql += " WHERE typeof(local_id) = 'integer'"
        params = []
        if before_id is not None:
            sql += " AND local_id < ?"
            params.append(before_id)
        sql += " ORDER BY local_id DESC LIMIT ?"
        params.append(limit)
        result = []
        for row in reversed(self._db.query(sql, tuple(params))):
            msg = decode_message(dict(zip(_COLUMNS, row)))
            msg["sender_name"] = self._contacts.display_name(msg["sender_id"])
            result.append(msg)
        return result

    def messages_after(self, chat_username, after_id=0, limit=1000) -> list[dict]:
        """取 local_id 大於 after_id 的訊息，由舊到新（增量匯出用）。"""
        if not isinstance(chat_username, str) or not chat_username:
            return []
        table = _table_name(chat_username)
        if table not in self._tables:
            return []
        sql = (f'SELECT {", ".join(_COLUMNS)} FROM "{table}" '
               "WHERE typeof(local_id) = 'integer' AND local_id > ? "
               "ORDER BY local_id ASC LIMIT ?")
        result = []
        for row in self._db.query(sql, (after_id or 0, limit)):
            msg = decode_message(dict(zip(_COLUMNS, row)))
            msg["sender_name"] = self._contacts.display_name(msg["sender_id"])
            result.append(msg)
        return result

    def _matches(self, keyword):
        for username, *_ in self._sessions:
            before = None
            while page := self.messages(username, _BATCH_SIZE, before):
                for msg in reversed(page):
                    text = msg["text"]
                    if msg["type"] not in ("text", "app") or not text:
                        continue
                    start = text.find(keyword)
                    if start >= 0:
                        yield {
                            "chat_username": username,
                            "chat_display_name": self._name(username),
                            "time": msg["time"],
                            "sender_name": msg["sender_name"],
                            "type": msg["type"],
                            "snippet": _snippet(text, start, len(keyword)),
                        }
                if len(page) < _BATCH_SIZE:
                    break
                before = page[0]["local_id"]

    def search(self, keyword, limit=50) -> list[dict]:
        """逐批解碼，區分大小寫比對文字與應用程式摘要，跨會話取最新命中。"""
        if not isinstance(keyword, str) or not keyword or limit <= 0:
            return []
        # 會話順序及各表的 local_id 都不能決定跨會話的時間順序。
        return heapq.nlargest(
            limit, self._matches(keyword),
            key=lambda hit: hit["time"] if isinstance(hit["time"], int) else float("-inf"),
        )

    def transcribe_voice(self, chat_username, local_id) -> dict:
        """把某筆語音訊息（type=voice）轉文字，需建構時提供 media_db。
        回 line_asr 單筆結果 dict（text/language/seconds/device/model/error/skipped）。"""
        blank = {"path": None, "text": None, "language": None, "duration": None,
                 "seconds": None, "device": None, "model": None, "skipped": False}
        if self._media is None:
            return {**blank, "error": "未提供 media 資料庫，無法轉語音"}
        if not isinstance(chat_username, str) or not chat_username:
            return {**blank, "error": "會話 username 無效"}
        table = _table_name(chat_username)
        if table not in self._tables:
            return {**blank, "error": "找不到該聊天室"}
        rows = self._db.query(f'SELECT server_id FROM "{table}" WHERE local_id = ?', (local_id,))
        if not rows:
            return {**blank, "error": "找不到該訊息"}
        try:
            import wechat_asr
        except ImportError as exc:
            return {**blank, "setup_error": True, "error": (
                f"缺少語音套件 {exc.name}，請先執行：python -m pip install pilk faster-whisper opencc-python-reimplemented")}
        result = wechat_asr.transcribe_by_server_id(self._media, rows[0][0])
        if result.get("error") and self.unread_media:
            result["error"] += f"；語音也可能在 {'、'.join(self.unread_media)}，這個工具目前讀不到"
        return result


def _unread_files(folder):
    """列出 message_1.db、media_1.db 這類第二個以後的檔；目前只讀 0 號檔。"""
    found = [match for path in folder.glob("*.db")
             if (match := re.fullmatch(r"(message|media)_([1-9]\d*)\.db", path.name))]
    return [match[0] for match in sorted(found, key=lambda m: (m[1], int(m[2])))]


@contextmanager
def open_default(account=None, data_dir=None):
    """以 with open_default() as reader 使用。金鑰由 wechat_key 自動取得
    （優先用 DPAPI 存檔，失效才只讀記憶體重找），不需手動輸入。
    account：帳號資料夾名稱，不給就用最近使用的；data_dir：xwechat_files 的位置。"""
    from wechat_db import WeChatDB
    from wechat_key import get_db_key

    account_dir, accounts = wechat_account.pick_account(data_dir, account)
    store = account_dir / "db_storage"

    with ExitStack() as stack:
        databases = []
        for filename in ("message/message_0.db", "contact/contact.db", "session/session.db"):
            path = store / filename
            if not path.is_file():
                raise FileNotFoundError(f"找不到 {filename}")
            key = get_db_key(str(path))  # 每個 db 一把，自動查存檔或只讀記憶體重掃
            databases.append(stack.enter_context(WeChatDB(path, key)))
        # media_0.db（語音資料）可選：有才開，供語音轉文字
        media_path = store / "message" / "media_0.db"
        media = None
        if media_path.is_file():
            media = stack.enter_context(WeChatDB(media_path, get_db_key(str(media_path))))
        reader = WeChatReader(*databases, media)
        reader.account = account_dir.name
        reader.sole_account = len(accounts) == 1
        if databases[0].may_be_behind:
            reader.notices.append(
                f"對話資料更新到 {_time(databases[0].data_time)[:16]}。"
                "在那之後的訊息，微信可能還沒寫進資料檔，這裡會查不到，請以微信畫面為準。")
        unread = _unread_files(store / "message")
        reader.unread_media = [name for name in unread if name.startswith("media_")]
        messages = [name for name in unread if name.startswith("message_")]
        if messages:
            reader.incomplete = (
                "微信把訊息分存在好幾個檔，這個工具目前只讀得到 message_0.db，"
                f"讀不到 {'、'.join(messages)}。結果不完整，查不到不代表沒有這則訊息。")
            reader.notices.append(reader.incomplete)
        if account is None and len(accounts) > 1:
            reader.other_accounts = len(accounts) - 1
            others = "、".join(path.name for path in accounts if path != account_dir)
            reader.notices.append(
                f"這台電腦有 {len(accounts)} 個微信帳號，這次讀的是最近使用的「{account_dir.name}」。"
                f"要讀別的請加 --account：{others}")
        yield reader


def _time(value):
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError, OverflowError):
        return "時間不詳"


def main(argv=None):
    parser = argparse.ArgumentParser(description="唯讀查詢微信會話，逐庫輸入已有金鑰。")
    commands = parser.add_subparsers(dest="command", required=True)
    chats = commands.add_parser("chats", help="列出會話")
    rows = commands.add_parser("rows", help="閱讀指定會話")
    rows.add_argument("chat_username", help="會話 username，不接受 Msg_ 表名")
    find = commands.add_parser("find", help="跨會話搜尋文字")
    find.add_argument("keyword", help="要搜尋的關鍵字")
    voice = commands.add_parser("voice", help="把語音訊息轉文字")
    voice.add_argument("chat_username", help="會話 username")
    voice.add_argument("local_id", type=int, help="語音訊息的 local_id")
    for command in (rows, find):
        command.add_argument("--limit", type=int, default=50, help="最多回傳筆數，預設 50")
    for command in (parser, chats, rows, find, voice):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                             help="輸出 JSON，時間保留 Unix 秒數")
    wechat_account.add_arguments(parser)
    for command in (chats, rows, find, voice):  # 寫在子指令後面也可以；沒寫就不蓋掉前面的值
        command.add_argument("--account", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        command.add_argument("--data-dir", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        with open_default(args.account, args.data_dir) as reader:
            if args.command == "chats":
                data = reader.chats()
            elif args.command == "rows":
                data = reader.messages(args.chat_username, args.limit)
            elif args.command == "voice":
                data = reader.transcribe_voice(args.chat_username, args.local_id)
            else:
                data = reader.search(args.keyword, args.limit)
    except (OSError, EOFError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"無法讀取微信會話：{exc}\n")
    for notice in reader.notices:  # 走 stderr，不混進 JSON 或匯出的文字
        print(notice, file=sys.stderr)

    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False))
        return
    if args.command == "voice":
        if data.get("error"):
            print("轉文字失敗：" + str(data["error"]))
        else:
            print(f'[語音 {data.get("seconds")}s {data.get("language")} {data.get("device")}]')
            print(data.get("text") or "（無內容）")
        return
    for row in data:
        if args.command == "chats":
            print(row["display_name"], row["username"], _time(row["last_time"]),
                  f'未讀 {row["unread"]}', f'訊息 {row["msg_count"]}', sep="\t")
        elif args.command == "rows":
            print(_time(row["time"]), row["sender_name"], row["type"], row["text"] or "", sep="\t")
        else:
            print(row["chat_display_name"], _time(row["time"]), row["sender_name"],
                  row["snippet"], sep="\t")


if __name__ == "__main__":
    # Windows 重新導向輸出時可能沿用系統碼頁，讓 JSON 和純文字都使用 UTF-8。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    main()
