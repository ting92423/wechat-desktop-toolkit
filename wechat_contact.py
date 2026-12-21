"""從聯絡人資料庫建立唯讀查詢用的記憶體快照。"""

from __future__ import annotations


class WeChatContacts:
    def __init__(self, contact_db, session_db=None):
        """透過 query(sql) 載入三張表。保留 session_db 參數供日後使用。"""
        self._contacts = {}
        self._members = {}
        for cid, username, remark, nick, alias, md5 in contact_db.query(
            "SELECT id, username, remark, nick_name, alias, head_img_md5 FROM contact"
        ):
            self._contacts[cid] = {
                "username": username,
                "remark": remark,
                "nick_name": nick,
                "alias": alias,
                "head_img_md5": md5,
            }

        self._owners = dict(contact_db.query("SELECT username, owner FROM chat_room"))
        # room_id 對應群組的 contact.id，與 chat_room.id 無關。
        for room_id, member_id in contact_db.query(
            "SELECT room_id, member_id FROM chatroom_member"
        ):
            room = self.username(room_id)
            if self.is_chatroom(room):
                self._members.setdefault(room, []).append(member_id)

    def info(self, sender_id: int) -> dict | None:
        """回傳聯絡人欄位的副本，避免呼叫端修改快取。"""
        if type(sender_id) is not int or sender_id < 0:
            return None
        contact = self._contacts.get(sender_id)
        return contact.copy() if contact else None

    def display_name(self, sender_id: int) -> str:
        """依序選用備註、暱稱、微信號、使用者識別碼或寄件者編號。"""
        contact = self.info(sender_id)
        if contact:
            for field in ("remark", "nick_name", "alias", "username"):
                value = contact[field]
                if isinstance(value, str) and value.strip():
                    return value
        try:
            return str(sender_id).strip() or "未知"
        except Exception:
            # 非法輸入的自訂字串轉換也可能失敗。
            return "未知"

    def username(self, sender_id: int) -> str | None:
        contact = self.info(sender_id)
        return contact["username"] if contact else None

    @staticmethod
    def is_chatroom(username: str) -> bool:
        return isinstance(username, str) and username.endswith("@chatroom")

    def chatroom_owner(self, room_username: str) -> str | None:
        if not self.is_chatroom(room_username):
            return None
        return self._owners.get(room_username) or None

    def chatroom_members(self, room_username: str) -> list[int]:
        if not self.is_chatroom(room_username):
            return []
        return list(self._members.get(room_username, ()))
