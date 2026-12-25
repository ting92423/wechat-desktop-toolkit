"""測試用的假微信資料。內容全是編的，不讀這台電腦真正的微信資料夾。"""

import hashlib
import hmac
import os
import sqlite3
import struct
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402

KEY = bytes(range(32))
FRIEND = "wxid_test_friend"
T0 = 1_700_000_000


def _blank_page():
    """一個空的 SQLite 資料庫，每頁尾端留 80 位元組（SQLCipher 放 IV 和 HMAC 的位置）。"""
    page = bytearray(4096)
    page[:16] = b"SQLite format 3\0"
    page[16:24] = struct.pack(">HBBBBBB", 4096, 1, 1, 80, 64, 32, 32)[:8]
    page[24:32] = struct.pack(">II", 1, 1)
    page[44:48] = struct.pack(">I", 4)
    page[56:60] = struct.pack(">I", 1)
    page[92:100] = struct.pack(">II", 1, 3045000)
    page[100:108] = struct.pack(">BHHHB", 13, 0, 0, 4016, 0)
    return bytes(page)


def write_db(path, script, rows=()):
    """照 SQLCipher 4 的頁面格式，用測試金鑰寫出加密資料庫。rows：[(sql, params), ...]。"""
    conn = sqlite3.connect(":memory:")
    conn.deserialize(_blank_page())
    conn.executescript(script)
    for sql, params in rows:
        conn.execute(sql, params)
    conn.commit()
    plain = conn.serialize()
    conn.close()
    salt = os.urandom(16)
    mac_key = hashlib.pbkdf2_hmac("sha512", KEY, bytes(b ^ 0x3A for b in salt), 2, 32)
    out = bytearray()
    for number, offset in enumerate(range(0, len(plain), 4096), 1):
        start = 16 if number == 1 else 0
        iv = os.urandom(16)
        encryptor = Cipher(algorithms.AES(KEY), modes.CBC(iv)).encryptor()
        body = encryptor.update(plain[offset + start:offset + 4016]) + encryptor.finalize() + iv
        mac = hmac.digest(mac_key, body + struct.pack("<I", number), "sha512")
        out += (salt if number == 1 else b"") + body + mac
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(out)


def table(username):
    return "Msg_" + hashlib.md5(username.encode()).hexdigest()


def make_account(data_dir, name, texts, used_at=T0):
    """建一個假帳號；texts 是跟同一位測試聯絡人的訊息，字串＝文字，None＝語音。"""
    storage = Path(data_dir) / name / "db_storage"
    msg = table(FRIEND)
    write_db(
        storage / "message" / "message_0.db",
        f'CREATE TABLE "{msg}" (local_id INTEGER, server_id INTEGER, local_type INTEGER, '
        "real_sender_id INTEGER, create_time INTEGER, message_content);",
        [(f'INSERT INTO "{msg}" VALUES (?,?,?,?,?,?)',
          (i, 1000 + i, 34 if text is None else 1, 1, T0 + i, text or ""))
         for i, text in enumerate(texts, 1)])
    write_db(
        storage / "contact" / "contact.db",
        "CREATE TABLE contact (id INTEGER, username, remark, nick_name, alias, head_img_md5);"
        "CREATE TABLE chat_room (username, owner);"
        "CREATE TABLE chatroom_member (room_id, member_id);"
        f"INSERT INTO contact VALUES (1, '{FRIEND}', '測試聯絡人', '', '', '');")
    write_db(
        storage / "session" / "session.db",
        "CREATE TABLE SessionTable (username, unread_count, last_timestamp, sort_timestamp);"
        f"INSERT INTO SessionTable VALUES ('{FRIEND}', 0, {T0}, {T0});")
    for path in storage.rglob("*.db"):
        os.utime(path, (used_at, used_at))
    return storage.parent


@contextmanager
def fake_keys():
    """一律用測試金鑰，不碰 keys.dat，也不去讀微信的記憶體。"""
    with mock.patch("wechat_key.get_db_key", return_value=KEY):
        yield
