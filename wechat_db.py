"""以呼叫端提供的 32 位元組金鑰，唯讀查詢獨立的 SQLCipher 4 主檔。"""

import hashlib
import hmac
import os
import sqlite3
import struct
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


_PAGE = 4096
_RESERVE = 80
_HEADER = b"SQLite format 3\0"
_ATTEMPTS = 3


class _ChangedWhileReading(ValueError):
    pass


def _read_page(source):
    page = source.read(_PAGE)
    if len(page) != _PAGE:
        raise ValueError("資料庫為空或頁面不完整。")
    return page


def _mac_key(db_key, salt):
    if not isinstance(db_key, bytes) or len(db_key) != 32:
        raise ValueError("資料庫金鑰必須是 32 位元組。")
    mac_salt = bytes(value ^ 0x3A for value in salt)
    return hashlib.pbkdf2_hmac("sha512", db_key, mac_salt, 2, 32)


def _authenticate(page, number, mac_key):
    start = 16 if number == 1 else 0
    signed = page[start:-64] + struct.pack("<I", number)
    if not hmac.compare_digest(hmac.digest(mac_key, signed, "sha512"), page[-64:]):
        raise ValueError(f"第 {number} 頁 HMAC 驗證失敗，請檢查金鑰與檔案完整性。")


def verify_first_page(path, db_key):
    """驗證指定資料庫的第一頁，失敗時拋出例外。"""
    with Path(path).open("rb") as source:
        page = _read_page(source)
    _authenticate(page, 1, _mac_key(db_key, page[:16]))


def _decrypt_snapshot(path, db_key):
    # 微信正常使用時主檔旁常有 -wal（尚未 checkpoint 的新變更）。
    # 我們只讀主檔這個一致的快照（忽略 WAL 裡最新那幾頁，對讀歷史對話可接受），
    # 所以不因為有 WAL 就拒絕開啟；逐頁 HMAC 仍會擋住真正損壞或錯金鑰。
    with path.open("rb") as source:
        before = os.fstat(source.fileno())
        if before.st_size % _PAGE:
            raise ValueError("資料庫長度不是整頁。")
        page = _read_page(source)
        mac_key = _mac_key(db_key, page[:16])
        _authenticate(page, 1, mac_key)
        aes = algorithms.AES(db_key)
        data = bytearray(before.st_size)
        data[:16] = _HEADER
        for offset in range(0, before.st_size, _PAGE):
            if offset:
                page = _read_page(source)
                _authenticate(page, offset // _PAGE + 1, mac_key)
            start = 0 if offset else 16
            decoder = Cipher(aes, modes.CBC(page[-_RESERVE:-64])).decryptor()
            data[offset + start : offset + _PAGE - _RESERVE] = (
                decoder.update(page[start:-_RESERVE]) + decoder.finalize()
            )
        after = os.fstat(source.fileno())
        # 大小沒變也可能剛好被寫回新內容，那樣會讀到新舊混在一起的頁，所以連修改時間一起比。
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise _ChangedWhileReading("讀取期間微信剛好更新了資料庫，請重試。")
    if data[16:18] != _PAGE.to_bytes(2, "big") or data[20] != _RESERVE:
        raise ValueError("不支援此資料庫的頁面格式。")
    # deserialize 無法開啟 WAL 模式。只在記憶體副本調整讀寫格式版本。
    if data[18:20] == b"\x02\x02":
        data[18:20] = b"\x01\x01"
    return data, before.st_mtime


def _has_wal(path):
    """旁邊有非空的 -wal：可能有還沒併回主檔的最新變更。"""
    try:
        return path.with_name(path.name + "-wal").stat().st_size > 0
    except OSError:
        return False


def _authorize(action, arg1, arg2, database, trigger):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and arg2.lower() not in (
        "load_extension", "readfile", "writefile",
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class WeChatDB:
    """每個實例只解密一次。可用 with 自動關閉，僅接受唯讀查詢。"""

    def __init__(self, path, db_key):
        # 逐頁驗證與解密，讓 SQLite 在記憶體內重用快照，免寫明文暫存檔。
        # deserialize 會複製一份資料，載入時需預留約兩倍檔案大小的記憶體。
        # data_time：主檔最後更新的時間；may_be_behind：更新的訊息可能還沒寫進主檔。
        path = Path(path)
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                snapshot, self.data_time = _decrypt_snapshot(path, db_key)
                break
            except _ChangedWhileReading:
                if attempt == _ATTEMPTS:
                    raise
        self.may_be_behind = _has_wal(path)
        self._conn = sqlite3.connect(":memory:")
        try:
            self._conn.deserialize(snapshot)
            del snapshot
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA trusted_schema=OFF")
            self._conn.execute("PRAGMA query_only=ON")
            # 限制 PRAGMA、ATTACH 等可改變連線狀態的操作。
            self._conn.set_authorizer(_authorize)
        except BaseException:
            self.close()
            raise

    def tables(self) -> list[str]:
        rows = self.query("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return [name for (name,) in rows]

    def query(self, sql, params=()) -> list[tuple]:
        return self._conn.execute(sql, params).fetchall()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
